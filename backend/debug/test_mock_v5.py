"""Mock V5 内核自测（不连服务、不起 WS）：六张目录、回执、Ping/Pong、坏帧。

运行: python -m debug.test_mock_v5
"""

from __future__ import annotations

from app.protocol import (
    CmdGet,
    CmdPost,
    Proto,
    ValueType,
    build_frame,
)
from debug.mock_v5 import _MockV5Core, command_send, request_column, set_tunable, subscribe

# 目录表 id（与固件 column_table 一致）
TUN, MON, CMD, KEY, SPIN, NAMES = 0, 1, 2, 3, 0xA0, 0xDF

passed = 0
failed = 0
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        failures.append(f"{name}" + (f" —— {detail}" if detail else ""))


def main() -> None:
    frames: list[tuple[int, bytes]] = []  # 内核发出的 (cmd, payload)
    core = _MockV5Core(lambda f: frames.append((f[1], f[2:-1])))
    tick = lambda n: [core.tick() for _ in range(n)]  # noqa: E731

    # ① 目录：四张主表 + 两张枚举码表，整表请求 → 快照 + 末批 OK 尾字节带表内总项数
    for tid in (TUN, MON, CMD, KEY, SPIN, NAMES):
        core.receive(request_column(tid))
    tick(200)

    tun = [p for c, p in frames if c == CmdPost.TunableColumn]
    mon = [p for c, p in frames if c == CmdPost.MonitorColumn]
    cmd = [p for c, p in frames if c == CmdPost.CMDColumn]
    name_frames = [p for c, p in frames if c == CmdPost.NormalColumn]
    key = [p for p in name_frames if p[0] == KEY]
    spin = [p for p in name_frames if p[0] == SPIN]
    names = [p for p in name_frames if p[0] == NAMES]
    check("调参目录 60 项", len(tun) == 60, f"got {len(tun)}")
    check("监控目录 80 项", len(mon) == 80, f"got {len(mon)}")
    check("命令目录 10 项", len(cmd) == 10, f"got {len(cmd)}")
    check("按键目录 1 项", len(key) == 1, f"got {len(key)}")
    check("速度环码表 6 条", len(spin) == 6, f"got {len(spin)}")
    check("枚举类型名表 1 条", len(names) == 1, f"got {len(names)}")

    ok_infos = []
    for c, p in frames:
        if c != CmdPost.Response:
            continue
        dec = Proto.FrameParser.decode_response(p)  # 整表请求收到即回：status=0x80 + 1B 表项数
        if dec and dec[2] == 0x80 and len(dec[3]) == 1:
            ok_infos.append(dec[3][0])
    check("每张表都有 OK 项数回执", sorted(ok_infos) == [1, 1, 6, 10, 60, 80],
          f"got {sorted(ok_infos)}")

    # ② Ping → Pong
    n_pong = sum(1 for c, _ in frames if c == CmdPost.Pong)
    core.receive(build_frame(CmdGet.Ping))
    tick(1)
    check("Ping → Pong", sum(1 for c, _ in frames if c == CmdPost.Pong) == n_pong + 1)

    # ③ Subscribe → OK 回执（回显 [index][tag]），随后 FAST 项每拍推值
    core.receive(subscribe(0, True, True))
    tick(10)
    sub_ok = any(
        (dec := Proto.FrameParser.decode_response(p)) and dec[0] == CmdGet.Subscribe and dec[2] == 0x00
        for c, p in frames
        if c == CmdPost.Response
    )
    check("Subscribe → OK 回执", sub_ok)
    check("监控值帧在流", sum(1 for c, _ in frames if c == CmdPost.MonitorValue) > 8)

    # ④ Set_Tunable → OK Response（原话 payload 精确回显）
    n_resp = sum(1 for c, _ in frames if c == CmdPost.Response)
    want = set_tunable(0, ValueType.Float, 2.5)[2:-1]
    core.receive(set_tunable(0, ValueType.Float, 2.5))
    tick(1)
    resp = [p for c, p in frames if c == CmdPost.Response][n_resp:]
    check("调参写入一帧 OK 回执", len(resp) == 1, f"got {len(resp)}")
    if resp:
        d = Proto.FrameParser.decode_response(resp[0])
        check("回执 echo_cmd/status", d is not None and d[0] == CmdGet.SetTunable and d[2] == 0x00)
        check("回执原话 payload 精确回显", d is not None and d[1] == want)

    # ⑤ 动作命令：0x80 停止底盘 OK；0x81 原地转向永远 BUSY 拒绝
    core.receive(command_send(0x80, [], []))
    core.receive(command_send(0x81, [ValueType.Float], [90.0]))
    tick(1)
    stop_ok = busy = False
    for c, p in frames:
        if c != CmdPost.Response:
            continue
        dec = Proto.FrameParser.decode_response(p)
        if not dec:
            continue
        if dec[0] == 0x80 and dec[2] == 0x00:
            stop_ok = True
        if dec[0] == 0x81 and dec[2] == 0xC2:
            busy = True
    check("停止底盘 → OK", stop_ok)
    check("原地转向 → BUSY(0xC2)", busy)

    # ⑥ 坏帧静默丢弃（XOR 改坏一个字节，不应产生 Pong）
    n_pong = sum(1 for c, _ in frames if c == CmdPost.Pong)
    bad = bytearray(build_frame(CmdGet.Ping))
    bad[-1] ^= 0xFF
    core.receive(bytes(bad))
    tick(1)
    check("坏帧无 Pong", sum(1 for c, _ in frames if c == CmdPost.Pong) == n_pong)

    print("---- 结果 ----")
    print(f"通过 {passed} / {passed + failed}")
    if failures:
        print(f"失败 {failed} 项：")
        for f in failures:
            print("  ✗ " + f)
        raise SystemExit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
