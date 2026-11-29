"""
Mock V5：没有真车/真固件时，模拟一台讲本协议的 V5 主控（调试数据源）。

为什么在 backend 侧而不是小程序/浏览器里造帧：
  - 上位机（小程序/网页）连的是 WS，mock 顶替的是"串口后面的那台车"——
    WS 透传、status/alert 带外消息、订阅 diff、STOPALL、重连全部走真实路径，
    客户端演示模式把这些全绕掉了，测了个寂寞
  - 一台 mock 同时服务小程序和网页两个上位机（各开各的 WS，订阅互不干扰）
  - 下行帧夹具在本文件，用协议原语拼字节；业务侧组帧一律走 Proto 的 frame_* 方法

怎么用（真车时不会启动本进程）：
    .\\.venv\\Scripts\\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
    .\\.venv\\Scripts\\python -m debug.mock_ws_source
  后端固定三探测（串口 + UDP + WS），本进程连上默认 8889 的 WS 端口即被选中。
  连上后行为与真机一致：拉四张表（burst + OK 项数）、订阅推送 100Hz/80ms、
  调参回显、命令回执（原地转向永远 BUSY 拒绝，演示拒绝 toast）、80ms 心跳。

实现方式：本文件只提供 _MockV5Core（模拟主控内核 + 四张表），跑在调试进程
debug/mock_ws_source.py 里。帧仍是 A5|Cmd|Payload|XOR 二进制协议，走 WS 二进制
消息；后端的 on_raw 广播 + FrameParser 喂帧 + 心跳超时判定全部复用真链路代码。
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable

from app.config import CONFIG
from app.protocol import (
    CmdGet,
    CmdPost,
    CmdType,
    get_bit,
    RespStatus,
    ValueType,
    build_frame,
    decode_value,
    encode_value,
    encode_value8,
    respond_info_len,
    value_size,
)

logger = logging.getLogger("vex.mock")


def build_response(echo_cmd: int, echo_payload: bytes = b"", status: int = RespStatus.ok, info: bytes = b"") -> bytes:
    """组一帧 Response（假固件/测试用；真机由固件 send_response 直接拼帧）。

    帧 [L][原话cmd][status][附加段][原话payload]：附加段长度由 status 决定。
    0x80 自带 [len][data] 变长；内定err·bit5=1 定长；串类裸串、低 6 位改成串长。
    """
    if status == RespStatus.ok:
        body = bytes([echo_cmd & 0xFF, RespStatus.ok])
    elif status == RespStatus.ok_info:
        data = info[:0x3F]
        body = bytes([echo_cmd & 0xFF, status, len(data)]) + data
    elif get_bit(status, 6):
        n = respond_info_len(status)
        body = bytes([echo_cmd & 0xFF, status & 0xFF]) + info[:n].ljust(n, b"\x00")
    else:
        info = info[:0b00111111]
        body = bytes([echo_cmd & 0xFF, (status & 0b11000000) | len(info)]) + info
    body += echo_payload
    return build_frame(CmdPost.Response, bytes([len(body)]) + body)

# ---------- 假设备侧下行帧夹具（仅供 debug 造原始字节）----------
# 业务侧不提供这些函数：组帧是 Proto 实例的方法，类型/字段自查目录表。
# 测试要能指定任意 type/cmd 造帧，所以这里用协议原语直接拼。

def request_column(table_id: int, indices: list[int] | None = None) -> bytes:
    """目录请求帧 [payloadlen][id][index...]：indices=None/空=整表，非空=补发这些下标。"""
    idx = list(indices or [])
    if len(idx) > CONFIG.req_list_max:
        raise ValueError(f"补发列表 {len(idx)} 项超上限 {CONFIG.req_list_max}，应改全量重拉")
    return build_frame(CmdGet.RequestColumn, bytes([1 + len(idx), table_id]) + bytes(idx))


def request_table_list() -> bytes:
    """表清单请求：同一命令字，payloadlen=0。"""
    return build_frame(CmdGet.RequestColumn, bytes([0]))


def subscribe(index: int, sub: bool, fast: bool) -> bytes:
    """订阅帧：只带 SUB/FAST 两位。"""
    tag = (0b10000000 if sub else 0) | (0b01000000 if fast else 0)
    return build_frame(CmdGet.Subscribe, bytes([index, tag]))


def set_tunable(index: int, type_: int, value) -> bytes:
    """写调参帧：类型为显式入参，值 8B 定长。"""
    return build_frame(CmdGet.SetTunable, bytes([index]) + encode_value8(type_, value))


def command_send(cmd_index: int, field_types: list[int], values: list) -> bytes:
    """动作命令帧：字段类型显式入参，按真实宽度紧凑编码。"""
    payload = bytearray()
    for t, v in zip(field_types, values):
        payload.extend(encode_value(t, v))
    return build_frame(cmd_index, bytes(payload))

# 监控项语义种类（tag 低 3 位，与 my_main.h 的语义种类编号一致；
# protocol.py 未导出枚举，这里按位值用）
_KIND_POS_X = 1
_KIND_POS_Y = 2
_KIND_YAW = 3

_VT = ValueType

# ---- 模拟的四张表（结构照实车：tag 位域/类型/单位都按协议给） ----
# 表项用 dict 而不是 dataclass：mock 只负责按协议造字节，不参与 Proto 的目录缓存

_MOCK_TUNABLES = [
    {"index": 0, "type": _VT.Float, "name": "速度环KP", "unit": "", "value": 1.2},
    {"index": 1, "type": _VT.Float, "name": "速度环KI", "unit": "", "value": 0.05},
    {"index": 2, "type": _VT.Float, "name": "速度环KD", "unit": "", "value": 0.01},
    {"index": 3, "type": _VT.Float, "name": "阻力前馈KF", "unit": "V", "value": 0.35},
    {"index": 4, "type": _VT.Float, "name": "最大电压", "unit": "V", "value": 12.0},
    {"index": 5, "type": _VT.UInt16, "name": "采样周期", "unit": "ms", "value": 10},
    {"index": 6, "type": _VT.Bool, "name": "调试开关", "unit": "", "value": 0},
    {"index": 7, "type": _VT.Color, "name": "主题色", "unit": "", "value": "#4fc3f7"},
]

_MOCK_MONITORS = [
    {"index": 0, "type": _VT.Float, "tag": 0b10000000 | 0b01000000 | _KIND_POS_X, "name": "位姿X", "unit": "m"},
    {"index": 1, "type": _VT.Float, "tag": 0b10000000 | 0b01000000 | _KIND_POS_Y, "name": "位姿Y", "unit": "m"},
    {"index": 2, "type": _VT.Float, "tag": 0b10000000 | 0b01000000 | _KIND_YAW, "name": "航向角", "unit": "deg"},
    {"index": 3, "type": _VT.Float, "tag": 0b10000000 | 0b01000000, "name": "左0转速", "unit": "rpm"},
    {"index": 4, "type": _VT.Float, "tag": 0b10000000 | 0b01000000, "name": "左1转速", "unit": "rpm"},
    {"index": 5, "type": _VT.Float, "tag": 0b10000000 | 0b01000000, "name": "左2转速", "unit": "rpm"},
    {"index": 6, "type": _VT.Float, "tag": 0b10000000 | 0b01000000, "name": "右0转速", "unit": "rpm"},
    {"index": 7, "type": _VT.Float, "tag": 0b10000000 | 0b01000000, "name": "右1转速", "unit": "rpm"},
    {"index": 8, "type": _VT.Float, "tag": 0b10000000 | 0b01000000, "name": "右2转速", "unit": "rpm"},
    {"index": 9, "type": _VT.Float, "tag": 0b10000000 | 0b01000000 | 0b00100000, "name": "左0电压", "unit": "V"},
    {"index": 10, "type": _VT.Float, "tag": 0b10000000 | 0b01000000 | 0b00100000, "name": "右0电压", "unit": "V"},
    {"index": 11, "type": _VT.Float, "tag": 0b10000000 | 0b01000000, "name": "电池电压", "unit": "V"},
    {"index": 12, "type": _VT.Float, "tag": 0b10000000, "name": "CPU占用", "unit": "%"},  # 低速（80ms 轮转）
    {"index": 13, "type": _VT.Int16, "tag": 0b10000000, "name": "错误码", "unit": ""},  # 低速
    # 新增：V5 主控电池电量（与真机 monitor_menu_item 同名同义；低速推送）
    {"index": 14, "type": _VT.Float, "tag": 0b10000000 | 0b00100000, "name": "电池电量", "unit": "%"},
]

_MOCK_COMMANDS = [
    {
        "index": 0x80,
        "tag": 0b10000000 | (2 << 4) | int(CmdType.Normal),
        "name": "设置电机电压",
        "fields": [
            {"type": _VT.UInt8, "name": "编号", "min": 0, "max": 7},
            {"type": _VT.Float, "name": "电压", "min": -12.0, "max": 12.0},
        ],
    },
    {
        "index": 0x81,
        "tag": 0b10000000 | (2 << 4) | int(CmdType.Normal),
        "name": "设置转速",
        "fields": [
            {"type": _VT.UInt8, "name": "编号", "min": 0, "max": 7},
            {"type": _VT.Float, "name": "转速", "min": -200.0, "max": 200.0},
        ],
    },
    {
        "index": 0x82,
        "tag": 0b10000000 | (1 << 4) | int(CmdType.Normal),
        "name": "直行",
        "fields": [{"type": _VT.Float, "name": "距离", "min": -3.0, "max": 3.0}],
    },
    {
        # 永远 BUSY 拒绝：演示"命令被拒"toast 与 status 位域的人话转换
        "index": 0x83,
        "tag": 0b10000000 | (1 << 4) | int(CmdType.Normal),
        "name": "原地转向",
        "fields": [{"type": _VT.Float, "name": "角度", "min": -180.0, "max": 180.0}],
    },
    {
        "index": 0x84,
        "tag": (0 << 4) | int(CmdType.Stop),
        "name": "停车",
        "fields": [],
    },
]

# 按键表：下标即 index（与固件 KEY_TABLE 同序），目录帧只带名字
_MOCK_KEYS = [
    {"index": 0, "name": "确认"},
    {"index": 1, "name": "上"},
    {"index": 2, "name": "下"},
    {"index": 3, "name": "返回"},
    {"index": 4, "name": "呼吸灯"},
    {"index": 5, "name": "风扇"},
    {"index": 6, "name": "指示灯"},
]


def _clone(list_: list[dict]) -> list[dict]:
    """浅拷贝表项（运行时可改 tag/value，不动模块级常量表）。"""
    out = []
    for it in list_:
        c = dict(it)
        if it.get("fields") is not None:
            c["fields"] = [dict(f) for f in it["fields"]]
        out.append(c)
    return out


class _MockV5Core:
    """模拟主控内核：四张表 + 10ms 拍 + 下行帧处理。

    与 firmware USB_Comm 的行为子集同构（逐条注释标了对应处），上行帧用
    protocol.py 的帧语法原语组装。线程模型：receive() 在 Proto 的 tx/心跳线程里跑
    （入队/改表），tick() 在 mock 自己的 10ms 线程里跑（出帧/算值）——
    队列是 list，append/pop(0) 在 GIL 下原子，表的读写同理；演示够用，
    真机路径的并发纪律在 TransportBridge 侧，不归本类。
    """

    TICK_TABLE_BATCH = 8  # 固件 DIR_BATCH：每拍最多几项（一项一帧）
    MON_PACK_MAX = 16  # 固件 MON_PACK_MAX
    SLOW_PHASES = 8  # 固件 SLOW_PHASES
    LINK_PATROL_S = 0.3  # 固件 LINK_PATROL_TICKS=30 拍：300ms 无 Ping 停推
    RESP_PER_TICK = 2

    def __init__(self, emit: Callable[[bytes], None]) -> None:
        """
        emit: 上行帧出口（TransportBridge._mock_emit：on_raw 广播 + FrameParser 喂帧）
        """
        self._emit = emit
        self.tick_count = 0

        self.tun = _clone(_MOCK_TUNABLES)
        self.mon = _clone(_MOCK_MONITORS)
        self.cmd = _clone(_MOCK_COMMANDS)
        self.key = _clone(_MOCK_KEYS)

        # 四张表各一条目录倒计时（对应固件 dir_tun/dir_mon/dir_cmd/dir_key）：
        # q=待发项、pending=末批是否要回 OK 项数、cmd/echo/total=回执用
        self.tables: dict[str, dict] = {
            "tunable": {"q": [], "pending": False, "cmd": 0, "echo": b"", "total": 0, "id": 0, "full": False},
            "monitor": {"q": [], "pending": False, "cmd": 0, "echo": b"", "total": 0, "id": 1, "full": False},
            "cmd": {"q": [], "pending": False, "cmd": 0, "echo": b"", "total": 0, "id": 2, "full": False},
            "key": {"q": [], "pending": False, "cmd": 0, "echo": b"", "total": 0, "id": 3, "full": False},
        }

        # 待发帧队列（Pong 最优先，Response 兜底）
        self.pong_q: list[bytes] = []
        self.resp_q: list[bytes] = []

        # 链路巡视（本类自带的 Ping 监督；父类心跳线程的 Pong 超时是第二见证）
        self.last_ping_at = time.monotonic()
        self.link_ok = True

        # 模拟物理量
        self.t0 = time.monotonic()
        self.motor_v = [0.0] * 6  # 指令电压
        self.motor_rpm = [0.0] * 6  # 转速（一阶滞后跟随）
        self.pose_x = 0.0
        self.pose_y = 0.0

    # ---------- 下行帧 ----------

    def receive(self, frame: bytes) -> None:
        """收一帧下行帧（Proto/心跳线程经 TransportBridge 的 mock 分支转交）。

        每次 send 就是一整帧（上位机组帧后整帧下发），无需粘包状态机；
        但仍做帧头/XOR 校验，坏帧静默丢——与真实固件 rx 状态机一致。
        """
        if len(frame) < 3 or frame[0] != CONFIG.frame_head:
            return
        xor = 0
        for b in frame[1:-1]:
            xor ^= b
        if xor != frame[-1]:
            return
        self._dispatch(frame[1], frame[2:-1])

    def _dispatch(self, cmd: int, p: bytes) -> None:
        if cmd == CmdGet.Ping:
            self.last_ping_at = time.monotonic()
            self.link_ok = True
            self.pong_q.append(build_frame(CmdPost.Pong))
            return
        if cmd == CmdGet.RequestColumn:
            self._on_column_request(cmd, p)
            return
        if cmd == CmdGet.Subscribe:
            self._on_subscribe(cmd, p)
            return
        if cmd == CmdGet.SetTunable:
            self._on_set_tunable(cmd, p)
            return
        if cmd == CmdGet.KeyEvent:
            # 按键事件 [index][state]：离散输入，主控不回执（真机也不回）。
            # 不拦会把未登记命令字当 UnknownCmd 回出去，刷满前端日志
            return
        if CONFIG.cmd_action_min <= cmd <= CONFIG.cmd_action_max:
            self._on_action(cmd, p)
            return
        # 其余命令字：未注册
        self.resp_q.append(build_response(cmd, p, RespStatus.cmd_unknown))

    _TABLE_ID = {"tunable": 0, "monitor": 1, "cmd": 2, "key": 3}
    _ID_TABLE = {0: "tunable", 1: "monitor", 2: "cmd", 3: "key"}
    _ITEMS = {"tunable": "tun", "monitor": "mon", "cmd": "cmd", "key": "key"}

    def _on_column_request(self, cmd: int, p: bytes) -> None:
        """目录请求 [payloadlen][id][index...]：payloadlen=0 要表清单；=1 整表；=1+n 只补发 n 项。

        与固件 handle_column_request 同规则：先认表，再校验下标；整表回 0x80+项数，局部回 0x00。
        """
        if len(p) < 1:
            return
        n = p[0]
        if n == 0:
            # 表清单：info = [id][count] 成对
            info = bytearray()
            for key, tid in self._TABLE_ID.items():
                info += bytes([tid, len(getattr(self, self._ITEMS[key]))])
            self.resp_q.append(build_response(cmd, p, RespStatus.ok_info, bytes(info)))
            return
        if len(p) < 1 + n:
            return
        tid = p[1]
        key = self._ID_TABLE.get(tid)
        if key is None:
            self.resp_q.append(build_response(cmd, p, RespStatus.index_error))
            return
        items = getattr(self, self._ITEMS[key])
        idxs = list(p[2 : 1 + n])
        if len(idxs) == 0:
            queue = list(items)
            total = len(items)
        else:
            if any(i >= len(items) for i in idxs):
                self.resp_q.append(build_response(cmd, p, RespStatus.index_error))
                return
            queue = [items[i] for i in idxs]
            total = len(idxs)
        d = self.tables[key]
        d["q"] = queue
        d["pending"] = True
        d["cmd"] = cmd
        d["echo"] = p
        d["id"] = tid
        d["full"] = (len(idxs) == 0)
        d["total"] = total
        if d["full"]:
            self.resp_q.append(build_response(cmd, p, RespStatus.ok_info, bytes([total & 0xFF])))
        else:
            self.resp_q.append(build_response(cmd, p, RespStatus.ok))
        if not queue:
            d["pending"] = False
            self.resp_q.append(build_response(cmd, b"", RespStatus.ok))

    def _on_subscribe(self, cmd: int, p: bytes) -> None:
        """订阅/退订：只合并上位机负责的 SUB/FAST 两位，保留本机 GETTER/KIND。

        与固件 handle_command 的合并逻辑一致；Subscribe 有回执。
        """
        if len(p) < 2:
            return
        idx = p[0]
        it = self.mon[idx] if idx < len(self.mon) else None
        if it is None:
            self.resp_q.append(build_response(cmd, p, RespStatus.index_error))
            return
        it["tag"] = (it.get("tag", 0) & ~(0b10000000 | 0b01000000)) | (p[1] & (0b10000000 | 0b01000000))
        self.resp_q.append(build_response(cmd, p, RespStatus.ok))

    def _on_set_tunable(self, cmd: int, p: bytes) -> None:
        """调参写入 [index][value 8B 定长]：成功/失败统一回 Response。"""
        if len(p) < 9:
            return
        idx = p[0]
        it = self.tun[idx] if idx < len(self.tun) else None
        if it is None:
            self.resp_q.append(build_response(cmd, p, RespStatus.index_error))
            return
        it["value"] = decode_value(p[1:9], 0, it["type"])
        self.resp_q.append(build_response(cmd, p, RespStatus.ok))

    def _on_action(self, cmd: int, p: bytes) -> None:
        """动作命令：查表 → 应用 → 回 Response。原地转向永远 BUSY（演示拒绝）。"""
        it = next((c for c in self.cmd if c["index"] == cmd), None)
        if it is None:
            self.resp_q.append(build_response(cmd, p, RespStatus.cmd_unknown))
            return
        self._apply_action(it, p)
        status = RespStatus.busy if it["index"] == 0x83 else RespStatus.ok
        self.resp_q.append(build_response(cmd, p, status))

    def _apply_action(self, it: dict, p: bytes) -> None:
        """把命令写进模拟物理量（设置电机电压/直行/停车有可见效果，其余从简）。"""
        if it["index"] == 0x80 and len(p) >= 5:
            # [uint8 编号][float 电压]
            mid = p[0]
            v = decode_value(p[1:5], 0, _VT.Float)
            if mid < len(self.motor_v):
                self.motor_v[mid] = float(v)
        elif it["index"] == 0x82 and len(p) >= 4:
            # 直行 [float 距离]：直接挪一下模拟位姿
            self.pose_x += float(decode_value(p[0:4], 0, _VT.Float))
        elif it["index"] == 0x84:
            # 停车：全部电压归零
            self.motor_v = [0.0] * len(self.motor_v)

    # ---------- 上行帧构造 ----------

    def _table_frame(self, item: dict, tid: int) -> bytes:
        """tunable/monitor 目录帧：[index][type][tag][名长][名][单位长][单位][值?]

        命令字就是表 id，payload 里不再重复 id（只有一维名称帧 0x03 才带 id）。
        """
        name_b = item["name"].encode("utf-8")
        unit_b = (item.get("unit") or "").encode("utf-8")
        payload = bytearray([item["index"], int(item["type"]), item.get("tag", 0), len(name_b)])
        payload += name_b
        payload.append(len(unit_b))
        payload += unit_b
        if value_size(item["type"]) > 0:
            v = item.get("value")
            if v is None:
                v = self._sim_value(item, time.monotonic())
            payload += encode_value(item["type"], v)
        return build_frame(tid, bytes(payload))

    def _cmd_table_frame(self, item: dict) -> bytes:
        """命令目录帧：[内容长度2B][命令字][tag][名长][名][参数量]([类型][字段名长][字段名])×N[bit7=1时:(min,max)×N]"""
        name_b = item["name"].encode("utf-8")
        content = bytearray([item["index"], item["tag"], len(name_b)])
        content += name_b
        content.append(len(item["fields"]))
        for f in item["fields"]:
            fb = f["name"].encode("utf-8")
            content += bytes([int(f["type"]), len(fb)])
            content += fb
        if get_bit(item["tag"], 7):
            for f in item["fields"]:
                if value_size(f["type"]) == 0:
                    continue
                content += encode_value(f["type"], f["min"])
                content += encode_value(f["type"], f["max"])
        return build_frame(
            CmdPost.CMDColumn,
            len(content).to_bytes(2, "little") + bytes(content),
        )

    def _key_table_frame(self, item: dict) -> bytes:
        """按键目录帧：[id][index][名长][名]（命令字恒为 NormalColumn，id=0x03）"""
        name_b = item["name"].encode("utf-8")
        return build_frame(
            CmdPost.NormalColumn, bytes([3, item["index"], len(name_b)]) + name_b
        )

    def _value_frame(self, pack: list[dict], t_ms: int) -> bytes:
        """监控值帧：[payloadlen][time 2B]([index][值])×N（项数/值宽都不单给）"""
        body = bytearray([t_ms & 0xFF, (t_ms >> 8) & 0xFF])
        for e in pack:
            body.append(e["index"])
            body += encode_value(e["type"], e["value"])
        return build_frame(CmdPost.MonitorValue, bytes([len(body)]) + bytes(body))

    # ---------- 10ms 拍 ----------

    def tick(self) -> None:
        """一拍：Pong → 回显 → 一个表的目录一批 → 监控值 → Response。

        发出顺序与固件 tx_tick 一致（Pong 最优先——看门狗不能等；同一拍只发
        一个表的一批，tunable 优先——目录不并行；Response 兜底防堵死值帧）。
        """
        now = time.monotonic()

        # 链路巡视：300ms 没见 Ping 就停推（Ping 恢复续传）
        if now - self.last_ping_at > self.LINK_PATROL_S:
            self.link_ok = False

        # ① Pong
        if self.pong_q:
            self._emit(self.pong_q.pop(0))

        # ② 目录 burst：一拍一张表的一批；末批当拍回 OK + 1B 表内总项数
        for key in ("tunable", "monitor", "cmd", "key"):
            d = self.tables[key]
            if not d["q"]:
                continue
            for _ in range(min(self.TICK_TABLE_BATCH, len(d["q"]))):
                item = d["q"].pop(0)
                if key == "cmd":
                    self._emit(self._cmd_table_frame(item))
                elif key == "key":
                    self._emit(self._key_table_frame(item))
                else:
                    self._emit(self._table_frame(item, d["id"]))
            if not d["q"] and d["pending"]:
                d["pending"] = False
                if d["full"]:
                    # 整表发完：回 [1][id]，只交代这一张表（与固件同形）
                    self.resp_q.append(build_response(d["cmd"], bytes([1, d["id"]]), RespStatus.ok))
                else:
                    # 补发池空：裸 OK，触发上位机对进行中的表逐个对照
                    self.resp_q.append(build_response(d["cmd"], b"", RespStatus.ok))
            break  # 一拍一张表

        # ④ 监控值：FAST 每拍；SLOW 按 8 相轮转（每项 80ms）
        if self.link_ok:
            self._simulate(now)
            t_ms = int((now - self.t0) * 1000) & 0xFFFF
            pack = []
            for it in self.mon:
                tag = it.get("tag", 0)
                if not get_bit(tag, 7):
                    continue
                if not get_bit(tag, 6) and self.tick_count % self.SLOW_PHASES != it["index"] % self.SLOW_PHASES:
                    continue
                pack.append({"index": it["index"], "type": it["type"], "value": self._sim_value(it, now)})
            for i in range(0, len(pack), self.MON_PACK_MAX):
                self._emit(self._value_frame(pack[i : i + self.MON_PACK_MAX], t_ms))

        # ⑤ Response 队列
        for _ in range(self.RESP_PER_TICK):
            if not self.resp_q:
                break
            self._emit(self.resp_q.pop(0))

        self.tick_count += 1

    # ---------- 模拟物理量 ----------

    def _simulate(self, now: float) -> None:
        t = now - self.t0
        # 转速一阶滞后跟随指令电压（时间常数约 200ms）
        for i in range(len(self.motor_rpm)):
            target = self.motor_v[i] * 100.0
            self.motor_rpm[i] += (target - self.motor_rpm[i]) * 0.05
        self.pose_y += 0.0008 * math.sin(t / 2.3)

    def _sim_value(self, it: dict, now: float) -> float | int:
        t = now - self.t0
        name = it["name"]
        if name == "位姿X":
            return round(self.pose_x, 3)
        if name == "位姿Y":
            return round(self.pose_y, 3)
        if name == "航向角":
            return round(45 * math.sin(t / 5) * 10) / 10
        if name == "CPU占用":
            return round((35 + 20 * math.sin(t / 7)) * 10) / 10
        if name == "错误码":
            return int(t / 10) % 100
        if name == "电池电压":
            return round((7.6 + 0.2 * math.sin(t / 9)) * 100) / 100
        if name == "电池电量":
            # 缓慢起伏的剩余电量（74~82%），演示用
            return round((78 + 4 * math.sin(t / 25)) * 10) / 10
        if name in ("左0电压", "右0电压"):
            return round(self.motor_v[0 if name == "左0电压" else 3] * 100) / 100
        # 左/右 0~2 转速
        side, n = name[0], int(name[1])
        base = 0 if side == "左" else 3
        return round(self.motor_rpm[base + n] * 10) / 10


