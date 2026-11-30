"""统一传输桥：三条链路常驻发现，一台设备一条会话，各自心跳与重连。

结构：
    bridge 常驻三类发现器——串口候选轮询、UDP 单 socket 多 peer、WS 单监听多连接。
    任一链路完成 Ping/Pong 握手即按设备 id 登记一个 Proto，并把该链路挂到这个
    Proto 上；一条链路失联只影响它自己那条 Proto，别的设备照常收发。
    设备 id 取 0xFE 登记名；重名时追加 transport:地址。久无 Pong 的 Proto 由回收
    线程从 protos 删除（连缓存一起），前端也能经 HTTP 主动删除残留死设备。

底层链路原语（探测 / 收发 / 封帧）在本文件内，语义解析归 Proto；发现层不认识
目录 / 订阅，只认字节和 Pong。
"""

import logging
import socket
import threading
import time
from dataclasses import dataclass

from websockets.sync.server import Server, ServerConnection, serve

from .config import CONFIG
from .protocol import CmdGet, CmdPost, Proto, Status, build_frame

logger = logging.getLogger("vex.bridge")


@dataclass
class PortInfo:
    """一个串口设备的信息（pyserial 原始描述符的裁剪版，/api/ports 直接返回）。"""
    device: str
    description: str
    vid: int | None
    pid: int | None
    serial_number: str
    location: str = ""


import serial
import serial.tools.list_ports

MODE_SERIAL = "serial"
MODE_UDP = "udp"
MODE_WS = "ws"


@dataclass
class _LinkSession:
    """一条链路会话：一个 peer / 串口 / WS 连接 + 它绑定的 Proto。

    一条会话只服务一台设备：握手成功即绑定 Proto，Pong 时间戳、心跳线程、
    失联重连状态都在这里，彼此独立。会话关闭只动自己持有的句柄。
    """
    mode: str
    proto_id: str
    proto: Proto | None = None
    ser: "serial.Serial | None" = None
    dev: str = ""
    addr: tuple[str, int] | None = None
    conn: "ServerConnection | None" = None
    locked: bool = False
    ping_sent: bool = False
    last_pong: float = 0.0
    name: str | None = None
    stop: threading.Event | None = None
    hb_stop: threading.Event | None = None
    rx_thread: "threading.Thread | None" = None
    hb_thread: "threading.Thread | None" = None

    def __post_init__(self) -> None:
        self.stop = threading.Event()
        self.hb_stop = threading.Event()


class TransportBridge:
    """顶层发现器：常驻三条链路，每条握手成功的链路对应一个 Proto 会话。

    bridge.protos 是设备注册表，bridge.sessions 是链路会话表，按 proto_id 一一
    对应。上层按 id 取 Proto，不再有"当前选中谁"。
    """

    def __init__(
        self,
        port: str | None = None,
        baud: int = 115200,
        *,
        bind_host: str = CONFIG.udp_bind_host,
        bind_port: int = CONFIG.udp_bind_port,
        ws_host: str = CONFIG.ws_bind_host,
        ws_port: int = CONFIG.ws_bind_port,
    ) -> None:
        self.port_name = port
        self.baud = baud
        self.bind_host = bind_host
        self.bind_port = bind_port
        self.ws_host = ws_host
        self.ws_port = ws_port

        self.protos: dict[str, Proto] = {}
        self.sessions: dict[str, _LinkSession] = {}
        self._reg_lock = threading.Lock()
        # UDP 候选 peer：还没 Pong 握手，暂不登记 Proto
        self._pending_udp: dict[str, _LinkSession] = {}
        self._device_names: dict[tuple[str, int], str] = {}

        self._tx_lock = threading.Lock()
        self._last_write_at = 0.0

        self._sock: socket.socket | None = None
        self._udp_rx_thread: threading.Thread | None = None
        self._ws_server: Server | None = None
        self._ws_serve_thread: threading.Thread | None = None
        self._serial_scan_thread: threading.Thread | None = None
        self._reap_thread: threading.Thread | None = None

        self._auto_stop = threading.Event()
        # 主事件循环：新登记的 Proto 自动继承，rx 线程靠它投 WS 广播
        self._loop = None

    def set_loop(self, loop) -> None:
        self._loop = loop
        for p in self.protos.values():
            p.life.set_loop(loop)

    # ---------- 对外状态 ----------

    def proto_for(self, proto_id: str) -> Proto:
        """按 id 取设备会话：访问 protos 的唯一入口，不存在就 KeyError。"""
        return self.protos[proto_id]

    def session_connected(self, s: _LinkSession) -> bool:
        if s.mode == MODE_SERIAL:
            return s.ser is not None and s.ser.is_open
        if s.mode == MODE_UDP:
            return self._sock is not None and s.addr is not None and s.locked
        return s.conn is not None

    def connected_of(self, proto_id: str) -> bool:
        s = self.sessions.get(proto_id)
        return self.session_connected(s) if s else False

    def link_of(self, proto_id: str) -> str:
        s = self.sessions.get(proto_id)
        return s.mode if s else "idle"

    def peer_of(self, proto_id: str) -> tuple[str, int] | None:
        s = self.sessions.get(proto_id)
        return s.addr if s else None

    @property
    def connected(self) -> bool:
        return any(self.session_connected(s) for s in self.sessions.values())


    # ---------- 端口枚举 ----------

    @staticmethod
    def _scan_serial_ports() -> list[PortInfo]:
        return [
            PortInfo(p.device, p.description or "", p.vid, p.pid, p.serial_number or "", p.location or "")
            for p in serial.tools.list_ports.comports()
        ]

    def list_ports(self) -> list[PortInfo]:
        out = self._scan_serial_ports()
        out.append(PortInfo(
            f"udp://{self.bind_host}:{self.bind_port}",
            "UDP 监听（WiFi 下位机，对端自动发现）", None, None, "",
        ))
        out.append(PortInfo(
            f"ws://{self.ws_host}:{self.ws_port}",
            "WS 监听（外部设备 / debug/mock_ws_source.py 主动接入）", None, None, "",
        ))
        return out

    def _serial_candidates(self) -> list[PortInfo]:
        ports = self._scan_serial_ports()
        if self.port_name:
            for p in ports:
                if p.device == self.port_name:
                    return [p]
            return [PortInfo(self.port_name, "", None, None, "")]
        vids = [int(v, 16) for v in CONFIG.serial_match_vids]
        if vids:
            return [p for p in ports if p.vid in vids]
        if CONFIG.serial_match_desc:
            return [p for p in ports if any(
                s in (p.description or "").lower() for s in CONFIG.serial_match_desc
            )]
        return ports

    # ---------- 生命周期 ----------

    def connect(self) -> bool:
        """拉起常驻发现器（幂等）：串口轮询 + UDP 监听 + WS 监听 + 死设备回收。"""
        if not self._auto_stop.is_set() and (
            self._serial_scan_thread or self._udp_rx_thread or self._ws_serve_thread
        ):
            return True
        self._auto_stop.clear()
        self._serial_scan_thread = threading.Thread(
            target=self._serial_discovery, name="vex-serial-disc", daemon=True
        )
        self._udp_rx_thread = threading.Thread(
            target=self._udp_discovery, name="vex-udp-disc", daemon=True
        )
        self._ws_serve_thread = threading.Thread(
            target=self._ws_discovery, name="vex-ws-disc", daemon=True
        )
        self._reap_thread = threading.Thread(
            target=self._reap_loop, name="vex-reap", daemon=True
        )
        for t in (self._serial_scan_thread, self._udp_rx_thread,
                  self._ws_serve_thread, self._reap_thread):
            t.start()
        logger.info("常驻发现启动（串口 + UDP %s:%d + WS %s:%d）",
                    self.bind_host, self.bind_port, self.ws_host, self.ws_port)
        return True

    def disconnect(self) -> None:
        """停全部发现线程、会话与各 Proto 写线程，清空注册表并报 offline。"""
        self._auto_stop.set()
        with self._reg_lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for s in sessions:
            self._close_session(s)
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._ws_server is not None:
            try:
                self._ws_server.shutdown()
            except Exception:
                logger.exception("WS 监听停止异常")
            self._ws_server = None
        self._serial_scan_thread = None
        self._udp_rx_thread = None
        self._ws_serve_thread = None
        self._reap_thread = None
        for pid in list(self.protos):
            self.remove_proto(pid)

    # ---------- 设备身份与登记 ----------

    def _derive_id(self, name: str | None, mode: str,
                   addr: tuple[str, int] | None, dev: str) -> str:
        """设备 id：0xFE 名字优先；重名则追加 transport:地址；无名字用地址/串口名。"""
        if name:
            taken = any(s.name == name for s in self.sessions.values())
            if not taken:
                return name
        suffix = f"{mode}:{addr[0]}:{addr[1]}" if addr else f"{mode}:{dev}"
        return f"{name}@{suffix}" if name else suffix

    def _register(self, mode: str, *, dev: str = "",
                  addr: tuple[str, int] | None = None,
                  conn: ServerConnection | None = None,
                  ser: "serial.Serial | None" = None) -> _LinkSession:
        """握手成功后登记一条会话；同一 id 已存在就换绑到新链路（旧链路关闭）。

        Proto 首次登记时创建，重连复用同一实例：订阅意图与记录属于"人"，不随链路丢。
        返回新建的会话对象，调用方据此起各自的 rx 线程。
        """
        name = self._device_names.get(addr) if addr else None
        proto_id = self._derive_id(name, mode, addr, dev)
        with self._reg_lock:
            old = self.sessions.get(proto_id)
            if old is not None:
                self._close_session(old)
            proto = self.protos.get(proto_id)
            if proto is None:
                proto = Proto(self)
                proto.proto_id = proto_id
                if self._loop is not None:
                    proto.life.set_loop(self._loop)
                proto.life.start()
                self.protos[proto_id] = proto
            s = _LinkSession(mode, proto_id, proto=proto, ser=ser, dev=dev, addr=addr, conn=conn)
            if name is not None:
                s.name = name
                proto.store.device_name = name
            self.sessions[proto_id] = s
        s.locked = True
        s.last_pong = time.monotonic()
        proto.store.last_recv_at = s.last_pong
        # 先 resync 清掉旧在途，再对外宣告 connected：否则前端可能在清理前把帧
        # 塞进队列，被紧随其后的 clear_frames 静默吞掉
        proto.life.resync()
        proto.life.on_link_status(Status.connected)
        self._start_heartbeat(s)
        logger.info("[发现] 登记设备 %s（%s）", proto_id, self._describe(s))
        return s

    def _close_session(self, s: _LinkSession) -> None:
        """关闭一条会话的句柄与线程；不删 Proto（重连/回收另行处理）。"""
        s.stop.set()
        s.hb_stop.set()
        if s.ser is not None:
            try:
                s.ser.close()
            except Exception:
                pass
            s.ser = None
        if s.conn is not None:
            try:
                s.conn.close()
            except Exception:
                pass
            s.conn = None
        s.locked = False

    def _lost_session(self, s: _LinkSession, message: str) -> None:
        """会话失联：只影响自己这条 Proto，报 reconnecting；重连由发现器再来。"""
        with self._reg_lock:
            if self.sessions.get(s.proto_id) is not s:
                return
            del self.sessions[s.proto_id]
        s.hb_stop.set()
        self._close_session(s)
        proto = s.proto
        proto.life.on_link_status(Status.reconnecting)
        proto.life.reset()
        logger.warning("[失联] %s：%s", s.proto_id, message)

    def remove_proto(self, proto_id: str) -> bool:
        """删除一台设备（停写线程、关会话、清缓存）：回收线程与 HTTP 手动删除共用。"""
        with self._reg_lock:
            proto = self.protos.pop(proto_id, None)
            s = self.sessions.pop(proto_id, None)
        if s is not None:
            self._close_session(s)
        if proto is None:
            return False
        proto.life.stop()
        logger.info("[移除] 设备 %s（长时间未连接或手动删除）", proto_id)
        return True

    def _reap_loop(self) -> None:
        """定期扫描：久无 Pong 的 Proto 删除（含会话）。"""
        import asyncio
        while not self._auto_stop.wait(CONFIG.find_retry_gap_s):
            now = time.monotonic()
            with self._reg_lock:
                doomed = [
                    pid for pid, p in self.protos.items()
                    if now - p.store.last_recv_at > CONFIG.dead_proto_reap_s
                ]
            for pid in doomed:
                self.remove_proto(pid)

    # ---------- 会话心跳 ----------

    def _start_heartbeat(self, s: _LinkSession) -> None:
        """每条会话一条心跳线程：只 Ping 自己这条链路，超时只失联自己。"""
        if s.hb_thread is not None and s.hb_thread.is_alive():
            return
        s.hb_stop.clear()

        def loop() -> None:
            timeout = CONFIG.udp_pong_timeout_s if s.mode == MODE_UDP else CONFIG.pong_timeout_s
            started = time.monotonic()
            while not s.hb_stop.wait(CONFIG.heartbeat_gap_s):
                if self.sessions.get(s.proto_id) is not s:
                    break
                s.proto.store.send_ping()  # 只入 FIFO 队列，不碰链路；写失败在 tx 线程里记日志
                ref = s.last_pong if s.last_pong > 0 else started
                if time.monotonic() - ref > timeout:
                    self._lost_session(s, "心跳超时，设备无响应")
                    break

        s.hb_thread = threading.Thread(target=loop, name=f"vex-hb-{s.proto_id}", daemon=True)
        s.hb_thread.start()

    def _describe(self, s: _LinkSession) -> str:
        if s.mode == MODE_UDP:
            return f"WiFi 下位机 {s.addr[0]}:{s.addr[1]}" if s.addr else "WiFi 下位机"
        if s.mode == MODE_WS:
            a = s.conn.remote_address if s.conn is not None else None
            return f"WS 设备 {a[0]}:{a[1]}" if a else "WS 设备"
        return f"串口 {s.dev}"

    # ---------- 串口发现 ----------

    @staticmethod
    def _open_serial(dev: str, baud: int) -> "serial.Serial | None":
        try:
            return serial.Serial(port=dev, baudrate=baud, timeout=0.05, write_timeout=0.5)
        except Exception as e:
            logger.warning("打开 %s 失败: %s", dev, e)
            return None

    @staticmethod
    def _probe(ser: "serial.Serial", timeout: float | None = None) -> bool:
        """发 Ping，在窗口内找到完整 Pong(A5 FF FF) 才算这个口对。"""
        if timeout is None:
            timeout = CONFIG.find_timeout_s
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        frame = build_frame(CmdGet.Ping)
        deadline = time.monotonic() + timeout
        acc = bytearray()
        try:
            ser.write(frame)
        except Exception:
            return False
        next_ping = time.monotonic() + 0.03
        while time.monotonic() < deadline:
            try:
                n = ser.in_waiting
                if n:
                    acc.extend(ser.read(n))
                    if len(acc) > 4096:
                        del acc[:-4096]
                    for i in range(len(acc) - 2):
                        if acc[i] == CONFIG.frame_head and acc[i + 1] == 0xFF and acc[i + 2] == 0xFF:
                            return True
            except Exception:
                return False
            time.sleep(0.01)
            now = time.monotonic()
            if now >= next_ping:
                try:
                    ser.write(frame)
                except Exception:
                    pass
                next_ping = now + 0.03
        return False

    def _serial_discovery(self) -> None:
        """常驻串口服务员：逐个候选口建会话，会话失联关闭后下一轮会重开。"""
        while not self._auto_stop.is_set():
            with self._reg_lock:
                busy = {s.dev for s in self.sessions.values() if s.mode == MODE_SERIAL}
            found = False
            for p in self._serial_candidates():
                if self._auto_stop.is_set():
                    return
                if p.device in busy:
                    continue
                ser = self._open_serial(p.device, self.baud)
                if ser is None:
                    continue
                if CONFIG.serial_open_settle_s:
                    time.sleep(CONFIG.serial_open_settle_s)
                if not self._probe(ser):
                    try:
                        ser.close()
                    except Exception:
                        pass
                    continue
                s = self._register(MODE_SERIAL, dev=p.device, ser=ser)
                s.rx_thread = threading.Thread(
                    target=self._serial_rx_loop, args=(s,), name=f"vex-serial-rx-{pid}", daemon=True
                )
                s.rx_thread.start()
                found = True
                break
            if not found:
                self._auto_stop.wait(CONFIG.find_retry_gap_s)

    def _serial_rx_loop(self, s: _LinkSession) -> None:
        ser = s.ser
        while not s.stop.is_set():
            try:
                n = ser.in_waiting
                if n:
                    chunk = ser.read(n)
                    if chunk:
                        self._ingest(s, chunk)
                else:
                    time.sleep(0.002)
            except Exception as e:
                if not s.stop.is_set():
                    self._lost_session(s, f"串口读取异常: {e}")
                break

    # ---------- UDP 发现 ----------

    def _udp_discovery(self) -> None:
        """UDP 单 socket 常驻：每个源地址一条会话，Pong 握手通过后登记。"""
        while not self._auto_stop.is_set():
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if hasattr(socket, "SIO_UDP_CONNRESET"):
                    try:
                        sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                    except OSError:
                        pass
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, CONFIG.buffer_bytes)
                except OSError:
                    pass
                sock.settimeout(0.5)
                sock.bind((self.bind_host, self.bind_port))
            except OSError as e:
                logger.warning("UDP 绑定失败: %s", e)
                if self._auto_stop.wait(CONFIG.find_retry_gap_s):
                    return
                continue
            self._sock = sock
            logger.info("UDP 监听 %s:%d", self.bind_host, self.bind_port)
            while not self._auto_stop.is_set():
                try:
                    data, addr = sock.recvfrom(CONFIG.max_packet_bytes)
                except socket.timeout:
                    continue
                except OSError as e:
                    if self._auto_stop.is_set():
                        break
                    logger.debug("UDP recv 异常（忽略继续）: %s", e)
                    time.sleep(0.05)
                    continue
                if not data:
                    continue
                self._udp_frame(sock, data, addr)
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None

    def _udp_frame(self, sock: socket.socket, data: bytes, addr: tuple[str, int]) -> None:
        """按源地址找会话；发现期每收到一次广播就重发 Ping，收到 Pong 才登记。"""
        with self._reg_lock:
            s = next((x for x in self.sessions.values()
                      if x.mode == MODE_UDP and x.addr == addr), None)
        cmd = self._peek_cmd(data)
        if cmd == CmdPost.Discovery:
            self._on_discovery(data[2:-1], addr)
        if s is None:
            s = self._pending_udp.get(str(addr))
            if s is None:
                s = _LinkSession(MODE_UDP, f"udp:{addr[0]}:{addr[1]}", addr=addr)
                self._pending_udp[str(addr)] = s
            # 板卡发现期 1Hz 广播；每轮都重发 Ping，避免单次丢包后永远卡在 pending
            if not s.ping_sent or cmd == CmdPost.Discovery:
                with self._tx_lock:
                    sock.sendto(build_frame(CmdGet.Ping), addr)
            s.ping_sent = True
            s.last_pong = time.monotonic()
            if cmd == CmdPost.Pong:
                self._pending_udp.pop(str(addr), None)
                self._register(MODE_UDP, addr=addr)
            return
        if s.proto is None:
            if cmd == CmdPost.Pong and s.ping_sent:
                self._register(MODE_UDP, addr=addr)
            return
        self._ingest(s, data)

    @staticmethod
    def _peek_cmd(frame: bytes) -> int | None:
        if len(frame) >= 3 and frame[0] == CONFIG.frame_head:
            return frame[1]
        return None

    def _on_discovery(self, payload: bytes, addr: tuple[str, int] | None) -> None:
        """0xFE 登记帧：更新地址→名字；握手早于名字帧时把会话与 Proto 一起迁到名字 id。

        名字是设备的稳定标识，地址会随 DHCP 变。Pong 常早于 0xFE 到达，那时只能拿
        地址当 id；这里补一次迁移，让后续重连与 HTTP 都按名字找，不用记 IP。
        """
        parsed = Proto.FrameParser.decode_discovery(payload)
        if parsed is None or addr is None:
            return
        clear, name = parsed
        if clear:
            self._device_names.pop(addr, None)
            return
        self._device_names[addr] = name or ""
        if not name:
            return
        with self._reg_lock:
            s = next((x for x in self.sessions.values()
                      if x.mode == MODE_UDP and x.addr == addr), None)
            if s is None or s.proto is None:
                return
            s.name = name
            s.proto.store.device_name = name
            if s.proto_id == name:
                return
            # 名字已被别的会话占用（同一设备另一条链路）：保持地址 id，避免撞键
            if any(x is not s and x.name == name for x in self.sessions.values()):
                return
            old_id = s.proto_id
            # 先加新键再删旧键：迁移窗口内两个 id 都能取到，HTTP/WS 不会撞 404
            self.sessions[name] = s
            self.protos[name] = s.proto
            self.sessions.pop(old_id, None)
            self.protos.pop(old_id, None)
            s.proto_id = name
            s.proto.proto_id = name
        logger.info("[登记] 会话 id %s → %s", old_id, name)

    # ---------- WS 发现 ----------

    def _ws_discovery(self) -> None:
        """WS 单监听常驻：每条连接一个会话，Pong 握手通过后登记。"""
        while not self._auto_stop.is_set():
            try:
                server = serve(
                    self._ws_handler, self.ws_host, self.ws_port,
                    compression=None, ping_interval=None, close_timeout=0.5,
                )
            except OSError as e:
                logger.warning("WS 监听失败: %s", e)
                if self._auto_stop.wait(CONFIG.find_retry_gap_s):
                    return
                continue
            self._ws_server = server
            logger.info("WS 监听 %s:%d", self.ws_host, self.ws_port)
            try:
                server.serve_forever()
            except Exception as e:
                logger.warning("WS serve 异常: %s", e)
            self._ws_server = None

    def _ws_handler(self, conn: ServerConnection) -> None:
        addr = conn.remote_address
        s = _LinkSession(MODE_WS, f"ws:{addr[0]}:{addr[1]}", addr=addr, conn=conn)
        deadline = time.monotonic() + CONFIG.find_timeout_s
        next_ping = time.monotonic()
        try:
            while s.proto is None and not s.stop.is_set():
                now = time.monotonic()
                if now >= next_ping:
                    conn.send(build_frame(CmdGet.Ping))
                    next_ping = now + 0.03
                if now > deadline:
                    return
                try:
                    msg = conn.recv(timeout=CONFIG.poll_gap_s)
                except TimeoutError:
                    continue
                if isinstance(msg, bytes) and msg:
                    if self._peek_cmd(msg) == CmdPost.Pong:
                        s = self._register(MODE_WS, addr=addr, conn=conn)
                        break
            if s.proto is not None:
                while not s.stop.is_set():
                    try:
                        msg = conn.recv(timeout=CONFIG.poll_gap_s)
                    except TimeoutError:
                        continue
                    if isinstance(msg, bytes) and msg:
                        self._ingest(s, msg)
        except Exception:
            pass
        finally:
            if s.proto is not None and self.sessions.get(s.proto_id) is s:
                self._lost_session(s, "WS 设备断开")

    # ---------- 收发共享入口 ----------

    def _ingest(self, s: _LinkSession, chunk: bytes) -> None:
        """一批字节：原样广播 + 喂该设备的解析器。"""
        s.proto.frontend.broadcast(chunk)
        s.proto.parser.feed(chunk, lambda cmd, payload: self._frame(s, cmd, payload))

    def _frame(self, s: _LinkSession, cmd: int, payload: bytes) -> None:
        """会话解出一帧：更新 Pong 时刻，交给它的 Proto 解语义。"""
        if cmd == CmdPost.Pong:
            s.last_pong = time.monotonic()
        s.proto.store.last_recv_at = time.monotonic()
        try:
            s.proto._on_frame(cmd, payload)
        except Exception as e:
            logger.exception("on_frame 异常（%s）: %s", s.proto_id, e)

    def send(self, data: bytes, proto_id: str | None = None) -> None:
        """写一帧到指定设备的会话；proto_id 省略时发第一台（遗留调用方）。"""
        if proto_id is None:
            s = next(iter(self.sessions.values()), None)
        else:
            s = self.sessions.get(proto_id)
        if s is None:
            return
        self._send_session(s, data)

    def _send_session(self, s: _LinkSession, data: bytes) -> None:
        """所有出站的唯一写出点：持写锁，UDP 先等最小间隔"""
        with self._tx_lock:
            if s.mode == MODE_UDP:
                wait = CONFIG.min_gap_s - (time.monotonic() - self._last_write_at)
                if wait > 0:
                    time.sleep(wait)
                if s.addr is None or self._sock is None:
                    return
                self._sock.sendto(data, s.addr)
            elif s.mode == MODE_SERIAL:
                if s.ser is None:
                    return
                s.ser.write(data)
            else:
                if s.conn is None:
                    return
                s.conn.send(bytes(data))
            self._last_write_at = time.monotonic()
