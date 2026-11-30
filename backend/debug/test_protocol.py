"""协议层自测（无需串口）。运行: python -m debug.test_protocol

parser 是纯解帧器：只测帧边界（长度试算/校验/重同步），
业务语义（目录解析/值解码）的测试在 debug.test_hub_proxy。
"""

from __future__ import annotations

import struct
from functools import partial

from app.config import CONFIG
from app.protocol import (
    CmdGet,
    CmdPost,
    ValueType,
    Proto,
    decode_value,
    encode_value,
    build_frame,
    RespStatus,
    get_bit,
    get_low,
)

from debug.mock_v5 import build_response, request_column, subscribe

# 目录请求便捷别名：统一命令字 RequestColumn，表身份由 payload 里的 table_id 给
TUN, MON, CMD, KEY = 0, 1, 2, 3
request_tunable = partial(request_column, TUN)
request_monitor = partial(request_column, MON)
request_command = partial(request_column, CMD)


def _rec(frames: list):
    """收集 (cmd, payload) 的回调。"""
    return lambda cmd, payload: frames.append((cmd, payload))


def _frame(cmd: int, payload: bytes) -> bytes:
    xor = cmd
    for b in payload:
        xor ^= b
    return bytes([CONFIG.frame_head, cmd]) + payload + bytes([xor & 0xFF])


def test_build_ping():
    f = build_frame(CmdGet.Ping)
    assert list(f) == [0xA5, 0xFF, 0xFF]


def test_subscribe_frame():
    f = subscribe(3, True, True)
    assert f[1] == CmdGet.Subscribe and f[2] == 3 and f[3] == 0xC0  # SUB|FAST
    assert f[4] == (f[1] ^ f[2] ^ f[3])


def test_encode_float():
    b = encode_value(ValueType.Float, 1.5)
    assert len(b) == 4
    assert abs(decode_value(b, 0, ValueType.Float) - 1.5) < 1e-6


def test_encode_rejects_non_numeric():
    """数值字段收到字符串/None/列表一律抛错，绝不静默编 0。"""
    for bad in ("6.0", None, [1], {"a": 1}):
        try:
            encode_value(ValueType.Float, bad)
            raise AssertionError(f"应拒绝 {bad!r}")
        except TypeError:
            pass
    # bool 当电压/转速传也是笔误，仅开关字段放行
    try:
        encode_value(ValueType.Float, True)
        raise AssertionError("bool 应被数值字段拒绝")
    except TypeError:
        pass
    assert encode_value(ValueType.Bool, True)[0] == 1
    assert encode_value(ValueType.Bool, False)[0] == 0


def test_encode_color():
    assert encode_value(ValueType.Color, "#ff8000")[:3] == bytes([0xFF, 0x80, 0x00])
    assert encode_value(ValueType.Color, "ff8000")[:3] == bytes([0xFF, 0x80, 0x00])  # 不带 # 也认
    for bad in (0xFF8000, "#ff80", "#gg8000", None):
        try:
            encode_value(ValueType.Color, bad)
            raise AssertionError(f"应拒绝 {bad!r}")
        except (TypeError, ValueError):
            pass


def test_parser_pong():
    frames: list[tuple[int, bytes]] = []
    Proto.FrameParser().feed(bytes([0xA5, 0xFF, 0xFF]), _rec(frames))
    assert frames == [(CmdPost.Pong, b"")], frames


def test_parser_monitor_value_zero_len_resyncs():
    """payloadlen==0 非法（固件永不发）：应直接回找帧头，不吞后续字节。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    # 错位场景：A5 02 00 之后粘一个正常 Pong，应立即重同步并解出 Pong
    p.feed(bytes([0xA5, CmdPost.MonitorValue, 0x00]) + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.Pong, b"")], frames


def _monitor_value_frame(index: int, value: float, t_ms: int = 0x1234) -> bytes:
    """监控值帧: [len 1B][time 2B 小端][index 1B][值 4B float]"""
    body = struct.pack("<H", t_ms & 0xFFFF) + bytes([index]) + struct.pack("<f", value)
    return _frame(CmdPost.MonitorValue, bytes([len(body)]) + body)


def test_parser_monitor_value_framing():
    """1B 长度前缀定长：多帧粘包、半帧分喂，帧边界都不偏（无需目录先行）。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    f = _monitor_value_frame(2, 1.0)
    want = (CmdPost.MonitorValue, f[2:-1])
    p.feed(f + f, _rec(frames))  # 两帧粘一起
    assert frames == [want, want], frames
    frames.clear()
    p.feed(f[:5], _rec(frames))  # 半帧
    assert frames == []
    p.feed(f[5:], _rec(frames))
    assert frames == [want], frames


def test_parser_response_len_prefix():
    """Response 帧 [L][原话cmd][status][echo]：收 1 字节 L 即定长。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    body = bytes([3, 0, 0x00, 9])  # L=3 / echo_cmd=0 / ok / echo=9
    f = _frame(CmdPost.Response, body)
    p.feed(f + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.Response, body), (CmdPost.Pong, b"")], frames


def test_parser_key_directory():
    """名称目录帧 [id][index][name_len][name]（Cmd=3，id=3 按键）：收够 3B 即定长。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    body = bytes([KEY, 2, 3]) + b"ABC"
    f = _frame(CmdPost.NormalColumn, body)
    p.feed(f + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.NormalColumn, body), (CmdPost.Pong, b"")], frames


def _monitor_table_frame(index: int, name: str, unit: str, value: float) -> bytes:
    """监控目录帧: [index][type][tag][名长][名][单位长][单位][值]"""
    nb = name.encode("utf-8")
    ub = unit.encode("utf-8")
    payload = (
        bytes([index, ValueType.Float, 0, len(nb)]) + nb + bytes([len(ub)]) + ub
        + struct.pack("<f", value)
    )
    return _frame(CmdPost.MonitorColumn, payload)


def test_parser_directory_framing():
    """目录帧变长：FrameParser._table_frame_len 边收边试算，半帧跨 chunk 拼齐后边界不偏。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    f = _monitor_table_frame(2, "左0转速", "rpm", 0.0)
    p.feed(f[:6], _rec(frames))  # 名字都没收全：定不了长
    assert frames == []
    p.feed(f[6:] + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.MonitorColumn, f[2:-1]), (CmdPost.Pong, b"")], frames


def _str_table_frame(index: int, name: str) -> bytes:
    """str 目录项：[index][type=10][tag][名长][名][单位长0]——值宽0，帧到单位段即止"""
    nb = name.encode("utf-8")
    payload = bytes([index, 10, 0, len(nb)]) + nb + bytes([0])
    return _frame(CmdPost.MonitorColumn, payload)


def test_parser_directory_str_zero_width():
    """str/other 目录项也发（值宽0）：帧长试算走到单位段即止，不能把后续帧的字节当值吞。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    f = _str_table_frame(5, "模式名")
    p.feed(f + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.MonitorColumn, f[2:-1]), (CmdPost.Pong, b"")], frames
    frames.clear()
    p.feed(f[:7], _rec(frames))  # 半帧
    assert frames == []
    p.feed(f[7:], _rec(frames))
    assert frames == [(CmdPost.MonitorColumn, f[2:-1])], frames


def test_parser_cmd_directory_framing():
    """命令目录头 2B 即内容长度：收够 2B 定长，无需遍历字段走查。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    tag = 0x80 | (1 << 4)  # bit7 范围 + argc=1
    content = (
        bytes([0x80, tag, 2]) + b"mk" + bytes([1, ValueType.Float, 1]) + b"a"
        + struct.pack("<ff", -10.0, 10.0)
    )
    f = _frame(CmdPost.CMDColumn, len(content).to_bytes(2, "little") + content)
    p.feed(f[:4], _rec(frames))
    assert frames == []
    p.feed(f[4:], _rec(frames))
    assert frames == [(CmdPost.CMDColumn, f[2:-1])], frames


def test_parser_unknown_cmd_resyncs():
    """不认识的命令字：回找帧头，不猜长度硬跳（后续正常帧不受影响）。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    p.feed(bytes([CONFIG.frame_head, 0x07, 0x00]) + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.Pong, b"")], frames


def test_parser_overflow_resyncs():
    """payload 超过 config.max_payload：回找帧头，不硬吞（后续正常帧不受影响）。"""
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    # 目录帧试算出 519B 总长（>445）：名长/单位长都顶格
    payload = bytes([0, ValueType.Float, 0, 255]) + b"n" * 255 + bytes([255]) + b"u" * 255
    payload += bytes(200)  # 继续灌，逼 len 撞 445
    p.feed(bytes([CONFIG.frame_head, CmdPost.MonitorColumn]) + payload + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.Pong, b"")], frames


def test_parser_bad_checksum_and_half_frame():
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    good = build_frame(CmdGet.Ping)
    p.feed(bytes([0xA5, 0xFF, 0x00]), _rec(frames))  # 校验错
    assert not frames
    # 半帧分两次喂也能拼起来
    p.feed(good[:1], _rec(frames))
    p.feed(good[1:], _rec(frames))
    assert frames == [(CmdPost.Pong, b"")], frames


def test_max_payload_constant():
    assert CONFIG.max_payload == 445


# ---------- Response 帧（通用响应：对下行命令的回执） ----------


def test_build_response_roundtrip():
    """组帧→解帧往返：payloadlen/回显/status/尾字节都对得上。"""
    echo = bytes([0x82, 1, 2])  # 动作命令字 + 2B 回显payload
    f = build_response(0x82, echo, 0x00)
    assert f[0] == 0xA5 and f[1] == CmdPost.Response
    assert f[2] == 5, "payloadlen = 原话cmd1B + 回显3B + status1B"
    frames: list[tuple[int, bytes]] = []
    Proto.FrameParser().feed(f, _rec(frames))
    assert frames == [(CmdPost.Response, f[2:-1])], frames
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, echo, 0x00, b"")


def test_parser_response_framing():
    """长度前缀定长：粘包/半帧边界不偏。"""
    f = build_response(0x82, bytes([1, 2]), 0x00)
    want = (CmdPost.Response, f[2:-1])
    frames: list[tuple[int, bytes]] = []
    p = Proto.FrameParser()
    p.feed(f + f, _rec(frames))
    assert frames == [want, want], frames
    frames.clear()
    p.feed(f[:3], _rec(frames))
    assert frames == []
    p.feed(f[3:], _rec(frames))
    assert frames == [want], frames


def test_parser_response_short_len_resyncs():
    """payloadlen<2（0/1）= 流错位：回找帧头，不吞后续字节（同监控值帧 payloadlen==0 规则）。"""
    frames: list[tuple[int, bytes]] = []
    Proto.FrameParser().feed(bytes([0xA5, CmdPost.Response, 0x00]) + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.Pong, b"")], frames
    frames.clear()
    Proto.FrameParser().feed(bytes([0xA5, CmdPost.Response, 0x01, 0x82]) + build_frame(CmdGet.Ping), _rec(frames))
    assert frames == [(CmdPost.Pong, b"")], frames


def test_decode_response_l_driven():
    """L 驱动：[L][原话cmd][status][附加段][原话payload]；status 固定在 p[2]。"""
    echo = bytes([1, 2, 3])
    f = build_response(0x82, echo, 0x00)
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, echo, 0x00, b"")
    # 内定err·无info（0xC2 = 拒绝·忙）：纯裸 status，零附加段
    f2 = build_response(0x82, echo, 0xC2)
    assert Proto.FrameParser.decode_response(f2[2:-1]) == (0x82, echo, 0xC2, b"")
    # 0x80 = OK + [len][data] 变长容器（唯一自描述分支）
    f3 = build_response(0x82, echo, 0x80, b"\x05")
    assert Proto.FrameParser.decode_response(f3[2:-1]) == (0x82, echo, 0x80, b"\x05")


def test_decode_response_rejects_bad_l():
    """L 与实际长度不符（截断/流错位）返回 None：不猜、不硬解。"""
    f = build_response(0x82, bytes([1, 2, 3]), 0x00)
    p = f[2:-1]
    assert Proto.FrameParser.decode_response(bytes([p[0] + 2]) + p[1:]) is None, "L 偏大"
    assert Proto.FrameParser.decode_response(bytes([p[0] - 2]) + p[1:]) is None, "L 偏小"
    assert Proto.FrameParser.decode_response(p[:2]) is None, "不足 [L][命令字][status]"


def test_response_ok_info():
    """OK+info（0x80）：[len][data] 变长容器，原话payload 在帧尾；不看命令字。"""
    echo = bytes([0x01, MON])  # 整表目录请求的原话payload = [len=1][id]
    f = build_response(CmdGet.RequestColumn, echo, 0x80, b"\x05")
    assert Proto.FrameParser.decode_response(f[2:-1]) == (CmdGet.RequestColumn, echo, 0x80, b"\x05")
    # 边界：info = 196（>=0x80）整字节保留，不能被当成状态位
    f = build_response(0x82, echo, 0x80, bytes([196]))
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, echo, 0x80, bytes([196]))
    # 边界：info = 0（空表）必须能拿到 0，而不是"没有 info"
    f = build_response(CmdGet.RequestColumn, echo, 0x80, b"\x00")
    assert Proto.FrameParser.decode_response(f[2:-1]) == (CmdGet.RequestColumn, echo, 0x80, b"\x00")
    # 边界：0x00 无 info 段，回显末字节恰为 0x00 也不得误判
    f = build_response(0x82, b"\x00", 0x00)
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, b"\x00", 0x00, b"")
    # 0x80 是 [len][data] 变长容器：多字节 info 原样交出，原话payload 仍完整
    f = build_response(CmdGet.RequestColumn, echo, 0x80, bytes([5, 0]))
    assert Proto.FrameParser.decode_response(f[2:-1]) == (CmdGet.RequestColumn, echo, 0x80, bytes([5, 0]))
    # 3B info 时 echo 不得错位（旧版把 0x80 当固定 1B 会把 data 当成 echo）
    echo3 = bytes([9, 8, 7])
    f = build_response(0x82, echo3, 0x80, b"\x41\x42\x43")
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, echo3, 0x80, b"\x41\x42\x43")
    # 无回显的传完通知：L=2，原话payload 长度 0 = 匹配该 cmd 全部
    f = build_response(CmdGet.RequestColumn, b"", 0x00)
    assert Proto.FrameParser.decode_response(f[2:-1]) == (CmdGet.RequestColumn, b"", 0x00, b"")
    # 目录部分补发的回显 [len][0]：末字节 0x00 也不会把 status 误读成 info
    f = build_response(CmdGet.RequestColumn, bytes([1, 0]), 0xC1)
    assert Proto.FrameParser.decode_response(f[2:-1]) == (CmdGet.RequestColumn, bytes([1, 0]), 0xC1, b"")
    # info 是二进制：按字节保留，不按 UTF-8 解
    f3 = build_response(CmdGet.RequestColumn, echo, 0x80, b"\x3f")
    assert Proto.FrameParser.decode_response(f3[2:-1])[3] == b"\x3f"


def test_response_str_mode():
    """串类（0x01~0x3F / 0x81~0xBF）：低 6 位就是串长，裸串不带 [len] 前缀。"""
    echo = bytes([0x03, 0x02, 0x05, 0x07])
    for base, klass in ((0x01, "需补发"), (0x81, "明确拒绝")):
        msg = "下标 37 超出监控表".encode("utf-8")
        f = build_response(0x82, echo, base, msg)
        p = f[2:-1]
        assert p[2] == base | len(msg), f"{klass}: status 低6位应为串长，实际 0x{p[2]:02x}"
        assert Proto.FrameParser.decode_response(p) == (0x82, echo, p[2], msg), klass
    # 内定err·有info（0x60）：附加段定长 1B，帧里不带 [len]
    f = build_response(0x82, echo, 0x60, b"\x05")
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, echo, 0x60, b"\x05")
    # 低5位是长度-1：0x61 = 2B、0x7F = 32B
    f = build_response(0x82, echo, 0x61, b"\x05\x06")
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, echo, 0x61, b"\x05\x06")
    # 内定err·无info（0xC1）：纯裸 status，零附加段
    f = build_response(0x82, echo, 0xC1)
    assert Proto.FrameParser.decode_response(f[2:-1]) == (0x82, echo, 0xC1, b"")


def test_request_dir_indices():
    """目录请求 [len][id][index...]：len=1 整表；len=1+n 补发 n 项；超上限抛错。"""
    f = request_monitor()
    assert list(f) == [0xA5, 0x00, 0x01, 0x01, 0x00], "整表=[A5][cmd=0][len=1][id=1][XOR]"
    f2 = request_monitor([3, 7])
    assert list(f2) == [0xA5, 0x00, 0x03, 0x01, 0x03, 0x07, 0x00 ^ 0x03 ^ 0x01 ^ 0x03 ^ 0x07]
    f3 = request_command([0x80])
    assert list(f3) == [0xA5, 0x00, 0x02, 0x02, 0x80, 0x00 ^ 0x02 ^ 0x02 ^ 0x80], "id=2 命令表"
    try:
        request_tunable(list(range(CONFIG.req_list_max + 1)))
        raise AssertionError("补发列表超上限应抛错（让调用方改全量）")
    except ValueError as e:
        assert "全量" in str(e)


def test_response_err_names():
    """status 位域与 RespStatus 枚举（与固件 communication.h / protocol.ts 同名同值）。

    中文名映射已内联进 proto 结算处的 match case，这里只锁住协议契约本身。
    """
    assert int(RespStatus.ok) == 0x00
    assert get_bit(0b10100000, 7) == 1 and get_bit(0b10100000, 6) == 0
    assert get_low(0b00111111, 5) == 0b00011111
    # 0x80 的 [len] 由 decode_response 单独读；其余纯位运算
    assert Proto.FrameParser.respond_info_len(0x00) == 0 and Proto.FrameParser.respond_info_len(0x80) == 0
    assert Proto.FrameParser.respond_info_len(0x60) == 1 and Proto.FrameParser.respond_info_len(0xE0) == 1
    assert Proto.FrameParser.respond_info_len(0x61) == 2 and Proto.FrameParser.respond_info_len(0x7F) == 32
    assert Proto.FrameParser.respond_info_len(0x41) == 0 and Proto.FrameParser.respond_info_len(0xC1) == 0
    assert Proto.FrameParser.respond_info_len(0x03) == 3 and Proto.FrameParser.respond_info_len(0x83) == 3  # 串类
    # 段起点赋值 + 段内顺位；retry_info / reject_info 是段起点，不是完整 status
    assert int(RespStatus.retry) == 0x40 and int(RespStatus.xor_error) == 0x41
    assert int(RespStatus.retry_info) == 0x60 and int(RespStatus.ok_info) == 0x80
    assert int(RespStatus.reject) == 0xC0 and int(RespStatus.index_error) == 0xC1
    assert int(RespStatus.busy) == 0xC2 and int(RespStatus.cmd_unknown) == 0xC3
    assert int(RespStatus.reject_info) == 0xE0
    assert len(RespStatus) == 10


def test_request_monitor():
    f = request_monitor()
    assert f[0] == 0xA5 and f[1] == 0x00 and f[2] == 0x01 and f[3] == 0x01  # [cmd=0][len=1][id=1] 整表


if __name__ == "__main__":
    test_build_ping()
    test_subscribe_frame()
    test_encode_float()
    test_encode_rejects_non_numeric()
    test_encode_color()
    test_parser_pong()
    test_parser_monitor_value_zero_len_resyncs()
    test_parser_monitor_value_framing()
    test_parser_response_len_prefix()
    test_parser_key_directory()
    test_parser_directory_framing()
    test_parser_directory_str_zero_width()
    test_parser_cmd_directory_framing()
    test_parser_unknown_cmd_resyncs()
    test_parser_overflow_resyncs()
    test_parser_bad_checksum_and_half_frame()
    test_max_payload_constant()
    test_build_response_roundtrip()
    test_parser_response_framing()
    test_parser_response_short_len_resyncs()
    test_decode_response_l_driven()
    test_decode_response_rejects_bad_l()
    test_response_ok_info()
    test_response_str_mode()
    test_request_dir_indices()
    test_response_err_names()
    test_request_monitor()
    print("all protocol tests passed")
