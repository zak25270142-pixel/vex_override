"""WS 假固件数据源：独立进程，主动连后端的 WS 设备链路（默认取 config.json 的 ws_bind_port），冒充一台真 V5。

用法（先起后端，再起本进程；后端三探测会自动选走 WS）：
    .\\.venv\\Scripts\\python -m uvicorn app.main:app --port 8000
    .\\.venv\\Scripts\\python -m debug.mock_ws_source
    .\\.venv\\Scripts\\python -m debug.mock_ws_source ws://127.0.0.1:8889 30

帧就是后端与固件之间那套 A5|Cmd|Payload|XOR 二进制协议，装进 WS 二进制消息。
一条消息里可能并了多帧（后端 tx 队列逐帧出队，但 WS 发送不保证一消息一帧），
所以按帧头扫描拆帧：目录请求/订阅/写参/按键/动作命令各自有固定长度。

设备侧逻辑全部复用 debug/mock_v5.py 的 _MockV5Core：四张主表 + 两张枚举码表、
订阅回执、100Hz 监控推送、Ping/Pong、动作命令回执——和真固件同一套应答。

断线行为：后端重启/断开 → 本进程自动每秒重连一次；被 Ctrl+C 或 run_s 到点才退出。
真车时不会启动本进程：它只是 debug/ 下的调试工具，不在后端运行路径上。
"""

import sys
import time

from websockets.sync.client import connect

from app.config import CONFIG
from app.protocol import build_frame
from debug.mock_v5 import _MockV5Core, down_payload_len

URL = sys.argv[1] if len(sys.argv) > 1 else f"ws://127.0.0.1:{CONFIG.ws_bind_port}"
RUN_S = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0  # 0 = 一直跑

MIN_FRAME_LEN = 3
'''最短合法帧：帧头 + 命令字 + 校验（Ping）'''

TICK_S = 0.01
'''模拟固件 10ms 拍'''

RECV_TIMEOUT_S = 0.005
'''一次 recv 最多等多久，剩下的时间留给 tick'''

RECONNECT_S = 1.0
'''连不上后端时的重试间隔'''


_DOWN_LEN = {
    0xFF: 3,  # Ping：无 payload
    0x01: 5,  # 订阅 [index][tag]
    0x02: 12,  # 写参 [index][8B 定长值]
    0x03: 5,  # 按键事件 [index][state]
}
'''下行定长帧：命令字 → 整帧字节数（含帧头与校验）'''


def decode(msg: bytes) -> list[tuple[int, bytes]]:
    """一条 WS 消息 → [(cmd, payload)]：后端会把多帧塞进一条消息，必须按帧头扫。

    长度规则：目录请求（0x00）是 [payloadlen][id][index...]，整帧 4+payloadlen；
    其余按 _DOWN_LEN 定长；不认识的命令字回找下一个帧头，不猜长度。
    """
    out: list[tuple[int, bytes]] = []
    i = 0
    while i < len(msg):
        if msg[i] != CONFIG.frame_head:
            i += 1
            continue
        if i + 2 > len(msg):
            break
        cmd = msg[i + 1]
        if cmd == 0x00:
            if i + 3 > len(msg):
                break
            need = 4 + msg[i + 2]
        elif cmd in _DOWN_LEN:
            need = _DOWN_LEN[cmd]
        else:
            payload = down_payload_len(cmd)   # 动作命令：按 mock 命令目录的字段宽度求和
            if payload is None:
                i += 1
                continue
            need = 3 + payload
        if i + need > len(msg):
            break
        out.append((cmd, msg[i + 2 : i + need - 1]))
        i += need
    return out


def serve(ws, deadline: float | None) -> None:
    """接上后一直答题：收一帧喂内核，内核出帧立刻发回。"""
    core = _MockV5Core(lambda frame: ws.send(frame))
    next_tick = time.monotonic()
    while deadline is None or time.monotonic() < deadline:
        try:
            msg = ws.recv(timeout=RECV_TIMEOUT_S)
        except TimeoutError:
            msg = None
        if msg is not None:
            for cmd, payload in decode(msg):
                core.receive(build_frame(cmd, payload))
        now = time.monotonic()
        if now >= next_tick:
            core.tick()
            # 落后超过一拍就只补一拍，不追帧（真固件也只跑当前拍）
            next_tick = now + TICK_S


def main() -> None:
    deadline = None if RUN_S <= 0 else time.monotonic() + RUN_S
    while deadline is None or time.monotonic() < deadline:
        try:
            with connect(
                URL,
                proxy=None,
                compression=None,
                ping_interval=None,
                max_size=None,
                open_timeout=3,
            ) as ws:
                print(f"已接入后端 {URL}", flush=True)
                serve(ws, deadline)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"连接/收发失败: {e}，{RECONNECT_S}s 后重试", flush=True)
            if deadline is not None and time.monotonic() + RECONNECT_S >= deadline:
                break
            time.sleep(RECONNECT_S)
        else:
            print("连接已关闭，重试", flush=True)
            time.sleep(RECONNECT_S)


if __name__ == "__main__":
    main()
