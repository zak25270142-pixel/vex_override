"""
Proto 代理层进程内自测（不连真车）：
  - Ping 拦截回 Pong，不转发下位机
  - 目录帧经 _on_frame 入库，前端请求按 table_id 回放同样的帧
  - 监控值帧按目录类型解码；遇目录里没有的 index 丢剩余
  - Subscribe 聚合：前端+脚本并集 / fast 最高档 / 客户端断开清理
  - cmd 参数个数/类型严格校验；calc 白名单与端到端
  - 命令目录帧解析：字段表 + RANGE min/max 宽度跟字段类型 + 停车命令从 tag SPEC 认出
  - Response 结算：OK / 补发 / 拒绝 / UnknownCmd / 静默重发 / 多帧并发
  - 写权 claim/renew/release；按键事件；lag_ms 新鲜度判据
运行: python -m debug.test_hub_proxy
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from dataclasses import fields
from functools import partial
from types import SimpleNamespace

from app.config import CONFIG
from app.transport_bridge import TransportBridge, _LinkSession, MODE_SERIAL
from app.protocol import CmdGet, CmdPost, CmdType, Proto, ValueType, build_frame, encode_value
from app import service

from debug.mock_v5 import build_response, request_column, set_tunable, subscribe

# 目录表 id（与固件 column_table 一致）
TUN, MON, CMD, KEY = 0, 1, 2, 3
request_tunable = partial(request_column, TUN)
request_monitor = partial(request_column, MON)
request_command = partial(request_column, CMD)
request_key_table = partial(request_column, KEY)


def clear_pending(proto: Proto) -> None:
    for data in proto.store.values():
        data.pending.clear()


def link_serial(proto, on: bool = True) -> None:
    """纯内存单测：给 Proto 接 / 断一条假串口会话。"""
    pid = proto.proto_id
    b = proto.bridge
    if on:
        s = b.sessions.get(pid)
        if s is None:
            s = _LinkSession(MODE_SERIAL, pid, proto=proto,
                             dev="FAKE", ser=SimpleNamespace(is_open=True, write=lambda d: None))
            b.sessions[pid] = s
        else:
            s.ser = SimpleNamespace(is_open=True, write=lambda d: None)
            s.locked = True
    else:
        b.sessions.pop(pid, None)


class FakeWS:
    def __init__(self) -> None:
        self.sent_bytes: list[bytes] = []

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(bytes(data))


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def make_proto() -> Proto:
    p = Proto(TransportBridge(port="__none__"))
    p.proto_id = f"test-{id(p) % 100000}"
    p.life.loop = asyncio.new_event_loop()
    link_serial(p)
    return p


def make_table_frame(cmd: int, index: int, name: str, unit: str, value: float) -> bytes:
    nb = name.encode("utf-8")
    ub = unit.encode("utf-8")
    payload = (
        bytes([index, ValueType.Float, 0, len(nb)]) + nb + bytes([len(ub)]) + ub
        + encode_value(ValueType.Float, value)
    )
    return build_frame(cmd, payload)


def make_monitor_table_frame(index: int, name: str, unit: str, value: float) -> bytes:
    return make_table_frame(CmdPost.MonitorColumn, index, name, unit, value)


def make_cmd_table_frame(index: int, tag: int, name: str,
                         fields: list[tuple[int, str]],
                         ranges: list[tuple[float, float]] | None = None) -> bytes:
    nb = name.encode("utf-8")
    content = bytes([index, tag, len(nb)]) + nb + bytes([len(fields)])
    for ftype, fname in fields:
        fb = fname.encode("utf-8")
        content += bytes([ftype, len(fb)]) + fb
    if ranges is not None:
        for (ftype, _), (lo, hi) in zip(fields, ranges):
            content += encode_value(ftype, lo) + encode_value(ftype, hi)
    return build_frame(CmdPost.CMDColumn, len(content).to_bytes(2, "little") + content)


def keyframe(idx: int, name: str) -> bytes:
    raw = name.encode()
    return build_frame(CmdPost.NormalColumn, bytes([KEY, idx, len(raw)]) + raw)


def feed_table(proto: Proto, frame: bytes) -> None:
    proto._on_frame(frame[1], frame[2:-1])


def feed_monitor_value(proto: Proto, items: list[tuple[int, float]], t_ms: int) -> None:
    body = struct.pack("<H", t_ms & 0xFFFF)
    for idx, v in items:
        body += bytes([idx]) + struct.pack("<f", v)
    proto._on_frame(CmdPost.MonitorValue, bytes([len(body)]) + body)


def feed_echo(proto: Proto, type_: int, index: int, value: float) -> None:
    payload = set_tunable(index, type_, value)[2:-1]
    feed_response(proto, CmdGet.SetTunable, payload, 0x00)


def feed_response(proto: Proto, echo_cmd: int, echo_payload: bytes = b"",
                  status: int = 0x00, info: bytes = b"") -> None:
    f = build_response(echo_cmd, echo_payload, status, info)
    proto._on_frame(f[1], f[2:-1])


def feed_dir_round(proto: Proto, table_id: int, count: bytes) -> None:
    """喂一整轮目录回执：收到即回（0x80 + 表项数，回显清单请求原话[0]）→ 传完通知（0x00 + 回显[1][id]）。"""
    feed_response(proto, CmdGet.RequestColumn, b"\x00", 0x80, count)
    feed_response(proto, CmdGet.RequestColumn, bytes([1, table_id]), 0x00)


def mon_table(proto: Proto) -> dict:
    col = proto.store.columns.get(CmdPost.MonitorColumn)
    return col.table if col is not None else {}


def drain_tx(proto: Proto) -> list[bytes]:
    with proto.store.queue_condition:
        out = list(proto.store.queue)
        proto.store.queue.clear()
    return out


def main() -> None:
    proto = make_proto()

    # --- 造目录：模拟下位机 burst 上行经 _on_frame 入库 ---
    f0 = make_monitor_table_frame(0, "x", "m", 1.5)
    f1 = make_monitor_table_frame(1, "yaw", "deg", 90.0)
    feed_table(proto, f0)
    feed_table(proto, f1)
    mon = mon_table(proto)
    assert len(mon) == 2, "目录应入库 2 项"
    assert mon[0].name == "x" and mon[0].value == 1.5
    assert mon[1].name == "yaw" and mon[1].unit == "deg"
    print("[ok] 目录 burst 入库（解析结果落到 Store.MonItem）")

    # --- 回放帧现场重建：中文名 / 调参表 / Color 值 ---
    h2 = make_proto()
    fc = make_monitor_table_frame(5, "左0电流", "A", -0.25)
    feed_table(h2, fc)
    frames = h2.frontend.column_frame(CmdPost.MonitorColumn, 5, mon_table(h2)[5])
    assert frames == fc, "中文名+单位应字节一致"
    ft = make_table_frame(CmdPost.TunableColumn, 2, "kp", "", 1.5)
    feed_table(h2, ft)
    tun = h2.store.columns[CmdPost.TunableColumn].table
    assert h2.frontend.column_frame(CmdPost.TunableColumn, 2, tun[2]) == ft, "调参表回放字节一致"
    nc = "灯色".encode()
    fp = bytes([7, ValueType.Color, 0, len(nc)]) + nc + bytes([0]) + encode_value(ValueType.Color, "#a1b2c3")
    fcolor = build_frame(CmdPost.MonitorColumn, fp)
    feed_table(h2, fcolor)
    assert h2.frontend.column_frame(CmdPost.MonitorColumn, 7, mon_table(h2)[7]) == fcolor, "Color 往返编码"
    print("[ok] 回放帧重建：中文 / 调参 / Color 全部字节一致")

    # --- 1. Ping 拦截：from_frontend 收到 Ping 应回 Pong，且不进入下行队列 ---
    ws = FakeWS()
    proto.frontend.from_frame(build_frame(CmdGet.Ping), ws)
    proto.life.loop.run_until_complete(asyncio.sleep(0.01))
    assert ws.sent_bytes and ws.sent_bytes[0] == build_frame(CmdPost.Pong), "Ping 应回 Pong"
    assert not proto.store.queue, "Ping 不应转发下位机"
    print("[ok] Ping 拦截回 Pong")

    # --- 2. 目录回放：前端请求监控表，应只收到入库的两帧 ---
    ws.sent_bytes.clear()
    proto.frontend.from_frame(request_monitor(), ws)
    proto.life.loop.run_until_complete(asyncio.sleep(0.01))
    assert ws.sent_bytes == [f0, f1], f"目录回放帧不一致: {[g.hex() for g in ws.sent_bytes]}"
    assert not proto.store.queue, "回放命中时不应转发下位机"
    print("[ok] 目录回放（按 table_id 重建，字节一致）")

    # --- 2.1 同 index 再来一帧覆盖不叠加 ---
    f0b = make_monitor_table_frame(0, "x", "m", 2.5)
    feed_table(proto, f0b)
    assert len(mon_table(proto)) == 2, "同 index 应覆盖不叠加"
    ws.sent_bytes.clear()
    proto.frontend.from_frame(request_monitor(), ws)
    proto.life.loop.run_until_complete(asyncio.sleep(0.01))
    assert ws.sent_bytes == [f0b, f1], "回放应用新帧"
    feed_table(proto, f0)
    print("[ok] 同 index 覆盖 + 回放用新帧")

    # --- 2.2 主动拉表发清单请求（新契约：不再逐表请求）---
    proto.refresh_tables()
    assert drain_tx(proto) == [build_frame(CmdGet.RequestColumn, b"\x00")], "全量拉表只问清单"
    feed_table(proto, f0)
    feed_table(proto, f1)
    print("[ok] 主动拉表：统一清单请求")

    # --- 2.3 目录丢帧自愈：清单登记项数 → 传完通知触发对照 → 补发（不清表）---
    proto.refresh_tables()
    drain_tx(proto)
    proto.api.log.stamp.refresh(0)  # 占位：保证时间基准纯净
    f2 = make_monitor_table_frame(2, "z", "rad", 0.0)
    feed_table(proto, f0)
    feed_table(proto, f1)  # #2 丢失
    # 回清单：[MON][3]，固件回清单时已 reset 表 → 这里只登记期望项数
    proto._on_table_list(bytes([MON, 3]))
    assert proto.store.columns[MON].expected_count == 3
    # 重新喂回已收两项（清单 reset 清过表）
    feed_table(proto, f0)
    feed_table(proto, f1)
    feed_dir_round(proto, MON, b"\x03")
    sent = drain_tx(proto)
    assert sent == [request_monitor([2])], f"应自动补发缺失的 #2: {[s.hex() for s in sent]}"
    assert len(mon_table(proto)) == 2, "补发不清表：已收两项要留着"
    assert proto.store.columns[MON].resend_rounds == 1
    feed_table(proto, f2)
    feed_dir_round(proto, MON, b"\x03")
    assert drain_tx(proto) == [], "补齐后不应再补发"
    assert proto.store.columns[MON].resend_rounds is None, "齐了应清轮次"
    print("[ok] 目录丢帧对照补发（清单登记 → 传完通知 → 缺项补发 → 齐活）")

    # --- 2.3b 命令目录补发：按命令字寻键，补发按表下标 ---
    proto.refresh_tables()
    drain_tx(proto)
    name = "停车".encode()
    content = bytes([0x80, 0x00, len(name)]) + name + bytes([0])
    proto._on_frame(CmdPost.CMDColumn, len(content).to_bytes(2, "little") + content)
    assert 0x80 in proto.store, "命令目录帧应按命令字入库"
    proto.store.columns[CMD].expected_count = 3
    proto.store.columns[CMD].resend_rounds = 0
    feed_dir_round(proto, CMD, b"\x03")
    sent = drain_tx(proto)
    assert sent == [request_command([1, 2])], f"命令目录应按表下标补发: {[s.hex() for s in sent]}"
    proto.store.clear_actions()
    print("[ok] 命令目录对照补发（命令字寻键 / 表下标寻址的基准换算）")

    # --- 2.4 缺项超上限改全量重拉（清表重启，轮次归零）---
    proto.refresh_tables()
    drain_tx(proto)
    count = len(mon_table(proto)) + CONFIG.req_list_max + 1
    assert count <= 255
    col = proto.store.columns[MON]
    col.expected_count = count
    col.resend_rounds = 0
    feed_response(proto, CmdGet.RequestColumn, bytes([1, MON]), 0x00)
    assert drain_tx(proto) == [request_monitor()], "缺项超上限应全量重拉"
    assert col.expected_count is None and col.resend_rounds == 0, "全量重拉清表重启、轮次归零"
    feed_table(proto, f0)
    feed_table(proto, f1)
    col.expected_count = 2
    col.resend_rounds = 0
    feed_response(proto, CmdGet.RequestColumn, bytes([1, MON]), 0x00)
    assert drain_tx(proto) == [], "表齐后不再补发"
    print("[ok] 缺项超上限全量重拉（清表重启）")

    # --- 2.5 目录项断流：last_column_at 超期触发缺项补发 ---
    h7 = make_proto()
    h7.refresh_tables()
    drain_tx(h7)
    h7.store.ensure_column(MON)
    h7.store.table_list_ok = True  # 清单已到：断流走补发，不是重发清单
    h7.store.columns[MON].table[0] = Proto.Store.MonItem("x")
    h7.store.columns[MON].table[0].type = ValueType.Float
    h7.store.columns[MON].expected_count = 2
    h7.store.columns[MON].resend_rounds = 0
    h7.store.last_column_at = time.monotonic() - 1
    h7._sweep_column_stall()
    assert drain_tx(h7) == [request_monitor([1])], "断流应补发缺失项"
    assert h7.store.columns[MON].resend_rounds == 1
    h7.store.last_column_at = time.monotonic() - 1
    feed_table(h7, keyframe(0, "a"))
    h7._sweep_column_stall()
    assert drain_tx(h7) == [], "任一目录项到达都应续命"
    print("[ok] 目录项断流触发缺项补发（各表共享时间戳）")

    # --- 3. Subscribe 聚合：前端低速 + 脚本高速 → 有效高速；前端断开 → 保留脚本意图 ---
    drain_tx(proto)
    service.sub(proto, 3, "push", on=True, fast=False)  # 前端侧意图
    assert drain_tx(proto) == [subscribe(3, True, False)], "首个订阅应直接下发"
    service.sub(proto, 3, "push", on=True, fast=True)   # 脚本侧高速
    assert drain_tx(proto) == [subscribe(3, True, True)], "脚本高速应升级下发"
    proto.store.columns[MON].table.setdefault(3, Proto.Store.MonItem("3")).tagdict.pop("script", None)
    # 去掉脚本意图：前端还在 → 不该发退订
    assert drain_tx(proto) == [], "前端还订着，不应退订"
    proto.set_intent(3, "frontend:test", None)
    assert drain_tx(proto) == [], "清意图但无其他来源时按聚合结果"
    print("[ok] Subscribe 聚合（意图按来源记账）")

    # --- 3.1 档位按回执提交：未确认前不动 tag；无目录项时回执丢弃 ---
    h5 = make_proto()
    service.sub(h5, 4, "push", on=True, fast=False)
    c4 = h5.store.columns[MON].table[4]
    assert list(c4.tagdict.values()) == [(True, False)], "意图已记账"
    assert not c4.split_tag(c4.tag)[0], "未确认前档位不应改变"
    feed_response(h5, CmdGet.Subscribe, bytes([4, 0x80]), 0x00)
    assert not c4.split_tag(c4.tag)[0], "无目录项时回执丢弃，等目录帧带来真值"
    h5.store.columns[MON].table[5] = Proto.Store.MonItem("y")
    h5.store.columns[MON].table[5].type = ValueType.Float
    h5.store.columns[MON].table[5].tag = 0x01  # KIND 本机位
    service.sub(h5, 5, "push", on=True, fast=True)
    c5 = h5.store.columns[MON].table[5]
    assert c5.tag == 0x01, "未确认前不动 tag"
    feed_response(h5, CmdGet.Subscribe, bytes([5, 0xC0]), 0x00)
    assert (c5.tag, c5.split_tag(c5.tag)[0], c5.is_fast()) == (0xC1, True, True), "回执合并保留 KIND 位"
    print("[ok] 档位按回执提交（无目录项丢弃 / 有目录项合入 tag）")

    # --- 4. cmd 参数个数/类型严格校验 ---
    proto.store[0x80] = Proto.Store.CmdActItem(name="停车", send=partial(proto.store.send_command, 0x80))
    proto.store[0x81] = Proto.Store.CmdActItem(
        name="直行", send=partial(proto.store.send_command, 0x81),
        fields=[Proto.Store.CmdActItem.Field(ValueType.Float, "速度"),
                Proto.Store.CmdActItem.Field(ValueType.Float, "时间")],
    )
    service.cmd(proto, "停车")
    for args, msg in (((0.1,), "需要 2 个参数"), ((0.1, 2.0, 99), None),
                      (("0.1", 2.0), "需要数值"), ((True, 2.0), None)):
        try:
            service.cmd(proto, "直行", *args)
            raise AssertionError(f"应报错: {args}")
        except ValueError as e:
            if msg:
                assert msg in str(e), e
    service.cmd(proto, "直行", 1, 2)
    print("[ok] cmd 参数个数/类型严格校验")

    # --- 4.2 set_tunable 类型校验 + resolve_tunable 数字字符串 ---
    proto.store.ensure_column(TUN)
    proto.store.columns[TUN].table[7] = Proto.Store.TunItem(
        type=ValueType.Float, tag=0, name="kp", unit="", value=1.0)
    assert service.resolve_tunable(proto, "7") == 7
    assert service.resolve_tunable(proto, "kp") == 7
    try:
        service.set_tunable_value(proto, "kp", "1.5")
        raise AssertionError("字符串值应报错")
    except ValueError as e:
        assert "需要数值" in str(e), e
    service.set_tunable_value(proto, "kp", 1.5)
    print("[ok] set_tunable 类型校验 + resolve_tunable 数字字符串")

    # --- 4.3 SetTunable OK 回执不覆盖目录值 ---
    feed_table(proto, make_table_frame(CmdPost.TunableColumn, 7, "kp", "", 1.0))
    assert proto.store.columns[TUN].table[7].value == 1.0
    feed_echo(proto, ValueType.Float, 7, 3.5)
    assert proto.store.columns[TUN].table[7].value == 1.0, "OK 回执不覆盖目录值"
    print("[ok] SetTunable OK 回执不覆盖目录值")

    # --- 4.4/4.5 calc 白名单与端到端 ---
    mon_table(proto)[0] = Proto.Store.MonItem("x"); mon_table(proto)[0].type = ValueType.Float
    mon_table(proto)[1] = Proto.Store.MonItem("y"); mon_table(proto)[1].type = ValueType.Float
    mon_table(proto)[2] = Proto.Store.MonItem("z"); mon_table(proto)[2].type = ValueType.Float
    mon_table(proto)[2].value = 1.0
    mon_table(proto)[3] = Proto.Store.MonItem("nov"); mon_table(proto)[3].type = ValueType.Float
    for bad in ("x + 'abc'", "x + None", "x + True", "x + [1]", "x if 1 else 0", "len(x)",
                "1 + 2", "x % 2", "x // 2", "x & 1", "x | 1", "x ^ 1", "x << 1", "x >> 1",
                "(-x) ** 0.5", "x ** 10000"):
        try:
            service.calc(proto, bad)
            raise AssertionError(f"{bad!r} 应报错")
        except ValueError:
            pass
    try:
        service.calc(proto, "不存在的项 + 1", agg="mean")
        raise AssertionError("应报 KeyError")
    except KeyError:
        pass
    for expr in ("nov", "nov + z"):
        try:
            service.calc(proto, expr, agg="mean")
            raise AssertionError(f"{expr!r} 应报 400")
        except ValueError as e:
            assert "还没有任何取值" in str(e), e
    proto.api.log.registered.update({0, 1})
    proto.api.log.stamp.refresh(0)
    proto.api.log.start()
    for t in (0, 10):
        proto.api.log.record(0, float(t), 1000 + t)
        proto.api.log.record(1, float(t) / 2, 1000 + t)
    proto.api.log.end()
    r = service.calc(proto, "x - y", agg="mean")
    assert r["value"] == 2.5 and r["n"] == 2, r  # (0-0 + 10-5)/2
    for agg in ("", "avg"):
        try:
            service.calc(proto, "x - y", agg=agg)
            raise AssertionError("非法 agg 应报错")
        except ValueError as e:
            assert "不支持的聚合" in str(e), e
    try:
        service.calc(proto, "x * 1e308", agg="mean")
        raise AssertionError("溢出应报错")
    except ValueError as e:
        assert "不是有限实数" in str(e), e
    print("[ok] calc 白名单 / 配对 / agg / 溢出 / 无取值项")

    # --- 4.12 监控值帧：类型查目录顺序解；未知 index 丢剩余 ---
    for i, nm in ((10, "a"), (11, "b")):
        feed_table(proto, make_monitor_table_frame(i, nm, "m", 0.0))
    feed_monitor_value(proto, [(10, 1.0), (99, 5.0), (11, 2.0)], 500)
    assert mon_table(proto)[10].value == 1.0, "未知 index 之前的项照常解出"
    assert 99 not in mon_table(proto), "未知 index 不应入目录表"
    assert mon_table(proto)[11].value == 0.0, "未知 index 之后的项丢弃（保持初值）"
    feed_monitor_value(proto, [(10, 2.0), (11, 3.0)], 510)
    assert mon_table(proto)[10].value == 2.0 and mon_table(proto)[11].value == 3.0
    assert mon_table(proto)[10].stamp == 510 and mon_table(proto)[11].stamp == 510, "同帧共享戳"
    print("[ok] 监控值帧按目录解码 + 未知 index 丢剩余")

    # --- 4.13 lag_ms：固件时间轴新鲜度判据 ---
    for i, nm in ((0, "x"), (1, "yaw")):
        feed_table(proto, make_monitor_table_frame(i, nm, "m", 0.0))
    feed_table(proto, make_monitor_table_frame(5, "w", "m", 0.0))
    assert service.read_item(proto, "w")["lag_ms"] is None, "只有目录初值 lag 应为 None"
    feed_monitor_value(proto, [(0, 1.0), (1, 2.0)], 1000)
    assert abs(service.read_item(proto, "x")["lag_ms"]) < 50
    feed_monitor_value(proto, [(0, 1.1)], 1100)
    assert abs(service.read_item(proto, "yaw")["lag_ms"] - 100.0) < 50
    feed_monitor_value(proto, [(0, 1.2)], 2000)
    assert abs(service.read_item(proto, "yaw")["lag_ms"] - 1000.0) < 50
    proto.store.latest_mon_at -= 2.0
    feed_monitor_value(proto, [(0, 1.3), (1, 2.3)], 65530)
    feed_monitor_value(proto, [(0, 1.4)], 6)
    assert proto.store.latest_mon_raw == 6
    assert abs(service.read_item(proto, "yaw")["lag_ms"] - 12.0) < 50, "回绕差 12ms"
    proto.store.latest_mon_at -= 2.0
    feed_monitor_value(proto, [(0, 1.5)], 40000)
    assert proto.store.latest_mon_raw == 40000, "断流恢复无条件采纳"
    feed_monitor_value(proto, [(1, 2.9)], 39000)
    assert proto.store.latest_mon_raw == 40000, "连续流中落后帧不推进前沿"
    print("[ok] lag_ms（无推送史/停推/回绕/断流跳变/重复帧）")

    # --- 4.14 命令目录帧解析 + 停车命令识别 ---
    fcmd = make_cmd_table_frame(0x82, 0x80 | (1 << 4), "mk", [(ValueType.Float, "a")], [(-10.0, 10.0)])
    feed_table(proto, fcmd)
    item = proto.store[0x82]
    assert item.name == "mk" and len(item.fields) == 1
    assert item.fields[0].type == ValueType.Float and item.fields[0].name == "a"
    assert item.fields[0].min == -10.0 and item.fields[0].max == 10.0
    assert not [c for c in proto.store.by_type[CmdType.Action]
                if proto.store[c].type is CmdType.Stop], "SPEC=Normal 不应认成停车"
    fcmd2 = make_cmd_table_frame(0x84, 0x80 | (2 << 4), "mv",
                                 [(ValueType.UInt8, "idx"), (ValueType.Float, "vol")],
                                 [(0, 7), (0.0, 12.0)])
    feed_table(proto, fcmd2)
    idx_f, vol_f = proto.store[0x84].fields
    assert isinstance(idx_f.min, int) and idx_f.max == 7
    assert vol_f.min == 0.0 and vol_f.max == 12.0
    feed_table(proto, make_cmd_table_frame(0x90, 0x01, "停", [], None))
    stops = [c for c in proto.store.by_type[CmdType.Action] if proto.store[c].type is CmdType.Stop]
    assert stops == [0x90], stops
    print("[ok] 命令目录帧解析（字段表/RANGE 宽度/停车识别）")

    # --- 6. Response 结算 ---
    clear_pending(proto)
    drain_tx(proto)  # 清掉前面用例残留帧
    proto.store[CmdGet.RequestColumn].send()  # 无参 = 清单请求 payload=[0]
    assert proto.store[CmdGet.RequestColumn].pending, "入队即登记"
    assert drain_tx(proto) == [build_frame(CmdGet.RequestColumn, b"\x00")]
    feed_response(proto, CmdGet.RequestColumn, b"\x00")
    assert not proto.store[CmdGet.RequestColumn].pending, "OK 清除待确认"

    # 需补发立即原帧重发；明确拒绝不重发
    proto.store[CmdGet.Subscribe].send(1, True, True)
    drain_tx(proto)
    feed_response(proto, CmdGet.Subscribe, bytes([1, 0xC0]), 0x41)
    assert drain_tx(proto) == [subscribe(1, True, True)], "需补发立即重发"
    feed_response(proto, CmdGet.Subscribe, bytes([1, 0xC0]), 0xC1)
    assert not proto.store[CmdGet.Subscribe].pending, "拒绝清除且不重发"
    assert not proto.store.queue

    # 同命令字多帧并发各自结算
    clear_pending(proto)
    f1, f2, f3 = (set_tunable(i, ValueType.Float, float(i)) for i in (1, 2, 3))
    for f in (f1, f2, f3):
        proto.store.send_frame(f)
    inner = proto.store[CmdGet.SetTunable].pending
    assert set(inner) == {f[2:-1] for f in (f1, f2, f3)}, "三条并存"
    feed_response(proto, CmdGet.SetTunable, f2[2:-1], 0x00)
    assert set(proto.store[CmdGet.SetTunable].pending) == {f1[2:-1], f3[2:-1]}, "只清对应那条"

    # 整组 UnknownCmd 一次摘掉
    clear_pending(proto)
    for i in (4, 5, 6):
        proto.store.send_frame(set_tunable(i, ValueType.Float, float(i)))
    assert len(proto.store[CmdGet.SetTunable].pending) == 3
    feed_response(proto, CmdGet.SetTunable, b"", 0xC3)
    assert not proto.store[CmdGet.SetTunable].pending, "整组拒绝清空"

    # 零参 L=2 按 (cmd, 空 payload) 结算
    clear_pending(proto)
    proto.store[0x86] = Proto.Store.CmdActItem(name="零参", send=partial(proto.store.send_command, 0x86))
    zero = build_frame(0x86)
    proto.store.send_frame(zero)
    assert b"" in proto.store[0x86].pending
    feed_response(proto, 0x86, b"", 0xC2)
    assert not proto.store[0x86].pending, "零参 L=2 只清空 payload 那条"
    assert [f.name for f in fields(Proto.Store.CmdItem.PendingAck)] == ["next_retry_at", "expire_at"]
    print("[ok] Response 结算（OK/补发/拒绝/并发/UnknownCmd/零参）")

    # --- 7. 写权 claim/renew/release ---
    api = proto.api
    s = api.claim(60.0)
    assert api.session == s
    try:
        api.claim(60.0)
        raise AssertionError("第二人 claim 应被拒")
    except RuntimeError:
        pass
    api.renew(s, 60.0)
    try:
        api.renew("bogus", 60.0)
        raise AssertionError("异 holder renew 应被拒")
    except PermissionError:
        pass
    api.release(s)
    assert api.session is None
    api.require(api.claim(60.0))  # 无写权时写 API 会拒；领了就能过
    api.release(api.session)
    print("[ok] 写权 claim/renew/release（独占 + 异 holder 拒绝）")

    # --- 9. 按键目录 + 虚拟按键事件 ---
    drain_tx(proto)  # 清掉写权测试残留
    feed_table(proto, keyframe(0, "确认"))
    feed_table(proto, keyframe(1, "上"))
    col = service.get_column(proto, "key")
    assert [it.name if it else None for it in col] == ["确认", "上"], f"type=key 应返回名字项，实际 {col}"
    proto.store.columns[KEY].table[3] = Proto.Store.NameItem("下")
    assert [it.name if it else None for it in service.get_column(proto, "key")] == \
        ["确认", "上", None, "下"], "缺项 None 占位"

    proto.abort_event.clear()
    service.key_event(proto, "确认", 1)
    assert drain_tx(proto) == [build_frame(CmdGet.KeyEvent, bytes([0, 1]))]
    service.key_event(proto, "1", 0)
    assert drain_tx(proto) == [build_frame(CmdGet.KeyEvent, bytes([1, 0]))]
    inner = proto.store[CmdGet.KeyEvent].pending
    assert set(inner) == {bytes([0, 1]), bytes([1, 0])}, "不同按键 payload 各自登记"
    feed_response(proto, CmdGet.KeyEvent, bytes([1, 0]))
    assert bytes([1, 0]) not in proto.store[CmdGet.KeyEvent].pending, "OK 只清对应 payload"
    assert bytes([0, 1]) in proto.store[CmdGet.KeyEvent].pending
    try:
        service.key_event(proto, 9, 1)
        raise AssertionError("未登记按键应抛 KeyError")
    except KeyError:
        pass
    try:
        service.key_event(proto, "确认", 2)
        raise AssertionError("state 非 0/1 应抛 ValueError")
    except ValueError:
        pass
    print("[ok] 按键目录 + 虚拟按键事件（回执与 cmd 同等）")

    print("\nall proto proxy tests passed")


if __name__ == "__main__":
    main()
