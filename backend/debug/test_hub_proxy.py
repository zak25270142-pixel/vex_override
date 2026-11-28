"""
Proto 代理层进程内自测（不连真车）：
  - Ping 拦截回 Pong，不转发下位机
  - 目录帧经 _on_frame 入库（解析结果 + 完整原帧），前端 请求回放同样的帧
  - 监控值帧按目录类型解码；遇目录里没有的 index 丢剩余
  - 调参回显 [type][index][value] 直接覆盖目录值
  - Subscribe 聚合：前端+脚本并集 / fast 最高档 / 客户端断开清理
  - cmd 参数个数/类型严格校验
  - 命令目录帧解析：字段表 + RANGE min/max 宽度跟字段类型 + 停车命令从 tag SPEC 认出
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
from app.protocol import (
    Proto,
)
from app.protocol import (
    ActionInfo,
    CmdGet,
    CmdPost,
    CmdType,
    MenuItem,
    MonitorItem,
    MonitorSample,
    ValueType,
    build_column_frame,
    build_frame,
    encode_value,
)

from debug.mock_v5 import build_response, request_column, set_tunable, subscribe


def clear_pending(proto: Proto) -> None:
    for data in proto.cmd_table.values():
        data.pending.clear()

# 目录请求便捷别名：request_column 绑定各自命令字
request_tunable = partial(request_column, CmdGet.RequestTunable)
request_monitor = partial(request_column, CmdGet.RequestMonitor)
request_command = partial(request_column, CmdGet.RequestCommand)
request_key_table = partial(request_column, CmdGet.RequestKeyColumn)


def link_serial(proto, on: bool = True) -> None:
    """纯内存单测：给 Proto 接 / 断一条假串口会话（替代旧的 _active/_ser 写法）。"""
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
    """最小 WebSocket 桩：只收集二进制帧。"""

    def __init__(self) -> None:
        self.sent_bytes: list[bytes] = []

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(bytes(data))


class LogCapture(logging.Handler):
    """把 vex.proto 的日志收进列表：用于断言"无待确认帧的回执也被解析并命名"。"""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def make_table_frame(cmd: int, index: int, name: str, unit: str, value: float) -> bytes:
    """造一条合法目录帧（Float 类型）。"""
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
    """造一条动作命令目录帧：[内容长度2B][命令字][tag][名长][名][参数量]([类型][字段名长][字段名])×N
    ranges 非 None 时按 RANGE 位语义附带每参 (min,max)，宽度按字段类型定（与固件一致）。"""
    nb = name.encode("utf-8")
    content = bytes([index, tag, len(nb)]) + nb + bytes([len(fields)])
    for ftype, fname in fields:
        fb = fname.encode("utf-8")
        content += bytes([ftype, len(fb)]) + fb
    if ranges is not None:
        for (ftype, _), (lo, hi) in zip(fields, ranges):
            content += encode_value(ftype, lo) + encode_value(ftype, hi)
    return build_frame(CmdPost.CMDColumn, len(content).to_bytes(2, "little") + content)


def feed_table(proto: Proto, frame: bytes) -> None:
    """把一整条目录帧经 _on_frame 喂进去（与真实链路同一入口）。"""
    proto._on_frame(frame[1], frame[2:-1])


def feed_monitor_value(proto: Proto, items: list[tuple[int, float]], t_ms: int) -> None:
    """经 _on_frame 喂一条监控值帧：[len][time 2B]([index][float 4B])×N。"""
    body = struct.pack("<H", t_ms & 0xFFFF)
    for idx, v in items:
        body += bytes([idx]) + struct.pack("<f", v)
    proto._on_frame(CmdPost.MonitorValue, bytes([len(body)]) + body)


def feed_echo(proto: Proto, type_: int, index: int, value: float) -> None:
    """经 _on_frame 喂一条 SetTunable 的 OK Response（原话 payload 精确回显）。"""
    payload = set_tunable(index, type_, value)[2:-1]
    feed_response(proto, CmdGet.SetTunable, payload, 0x00)


def feed_response(proto: Proto, echo_cmd: int, echo_payload: bytes = b"",
                  status: int = 0x00, info: bytes = b"") -> None:
    """经 _on_frame 喂一帧 Response（与真实链路同一入口）。"""
    f = build_response(echo_cmd, echo_payload, status, info)
    proto._on_frame(f[1], f[2:-1])


def feed_dir_round(proto: Proto, echo_cmd: int, echo_payload: bytes, count: bytes) -> None:
    """喂一整轮目录回执：收到即回（0x80 + 表项数）→ 末批传完通知（0x00、无回显）。"""
    feed_response(proto, echo_cmd, echo_payload, 0x80, count)
    feed_response(proto, echo_cmd, b"", 0x00)


def mon_entry(index: int, name: str, value: float = 0.0) -> MonitorItem:
    """测试用监控目录项（Float）：monitor 表存容器，内层是协议项。"""
    c = MonitorItem()
    c.item = MenuItem(type=ValueType.Float, tag=0, name=name, unit="m",
                      value=MonitorSample(value, stamp_raw=None))
    return c


def drain_tx(proto: Proto) -> list[bytes]:
    out = []
    while proto._tx_queue:
        out.append(proto._tx_queue.popleft())
    return out


def clear_actions(table) -> None:
    """测试用：清掉下位机发现的动作命令，静态登记保留。"""
    table.clear_actions()


def main() -> None:
    proto = TransportBridge(port="__none__").active_proto
    proto._running = True
    proto.set_loop(asyncio.new_event_loop())
    # 不建真链路：挂一条假串口会话，"已连接"分支才走得通
    link_serial(proto)

    # --- 造目录：模拟下位机 burst 上行经 _on_frame 入库 ---
    f0 = make_monitor_table_frame(0, "x", "m", 1.5)
    f1 = make_monitor_table_frame(1, "yaw", "deg", 90.0)
    feed_table(proto, f0)
    feed_table(proto, f1)
    assert len(proto.cmd_table[CmdGet.RequestMonitor].item.table) == 2, "目录应入库 2 项"
    assert build_column_frame(CmdGet.RequestMonitor, 0, proto.cmd_table[CmdGet.RequestMonitor].item.table[0].item) == f0
    assert build_column_frame(CmdGet.RequestMonitor, 1, proto.cmd_table[CmdGet.RequestMonitor].item.table[1].item) == f1
    assert proto.cmd_table[CmdGet.RequestMonitor].item.table[0].item.name == "x"
    print("[ok] 目录 burst 入库（只存解析结果；回放帧现场重建且字节一致）")

    # --- 1.0b 现场重建覆盖：中文名 / 调参表 / 按键目录 / Color 值 ---
    h2 = TransportBridge(port="__none__").active_proto
    fc = make_monitor_table_frame(5, "左0电流", "A", -0.25)
    feed_table(h2, fc)
    assert build_column_frame(CmdGet.RequestMonitor, 5, h2.cmd_table[CmdGet.RequestMonitor].item.table[5].item) == fc, "中文名+单位应字节一致"
    ft = make_table_frame(CmdPost.TunableColumn, 2, "kp", "", 1.5)
    feed_table(h2, ft)
    assert build_column_frame(CmdGet.RequestTunable, 2, h2.cmd_table[CmdGet.RequestTunable].item.table[2]) == ft, "调参表命令字映射"
    nk = "确认".encode()
    fk = build_frame(CmdPost.KeyColumn, bytes([1, len(nk)]) + nk)
    feed_table(h2, fk)
    assert build_column_frame(CmdGet.RequestKeyColumn, 1, h2.cmd_table[CmdGet.RequestKeyColumn].item.table[1]) == fk, "按键目录回放帧（请求与上行同号 0x06）"
    nc = "灯色".encode()
    fp = bytes([7, ValueType.Color, 0, len(nc)]) + nc + bytes([0]) + encode_value(ValueType.Color, "#a1b2c3")
    fcolor = build_frame(CmdPost.MonitorColumn, fp)
    feed_table(h2, fcolor)
    assert build_column_frame(CmdGet.RequestMonitor, 7, h2.cmd_table[CmdGet.RequestMonitor].item.table[7].item) == fcolor, "Color 往返编码"
    print("[ok] 回放帧重建：中文 / 调参 / 按键 / Color 全部字节一致")

    # --- 1. Ping 拦截：from_frontend 收到 Ping 应回 Pong，且不进入下行队列 ---
    ws = FakeWS()
    proto.from_frontend(build_frame(CmdGet.Ping), ws)  # type: ignore[arg-type]
    # run_coroutine_threadsafe 排进 loop，得让 loop 跑一拍
    proto._loop.run_until_complete(asyncio.sleep(0.01))
    assert ws.sent_bytes and ws.sent_bytes[0] == build_frame(CmdGet.Ping), "Ping 应回 Pong"
    assert not proto._tx_queue, "Ping 不应转发下位机"
    print("[ok] Ping 拦截回 Pong")

    # --- 2. 目录回放：前端 请求监控目录，应只收到入库的两帧 ---
    ws.sent_bytes.clear()
    proto.from_frontend(request_monitor(), ws)  # type: ignore[arg-type]
    proto._loop.run_until_complete(asyncio.sleep(0.01))
    got = ws.sent_bytes
    assert got == [f0, f1], f"目录回放帧不一致: {[g.hex() for g in got]}"
    assert not proto._tx_queue, "回放命中时不应转发下位机"
    print("[ok] 目录回放（完整原帧，按 index 排序）")

    # --- 2.1 同 index 再来一帧应覆盖不叠加，回放用新帧 ---
    f0b = make_monitor_table_frame(0, "x", "m", 2.5)
    feed_table(proto, f0b)
    assert len(proto.cmd_table[CmdGet.RequestMonitor].item.table) == 2, "同 index 应覆盖不叠加"
    ws.sent_bytes.clear()
    proto.from_frontend(request_monitor(), ws)  # type: ignore[arg-type]
    proto._loop.run_until_complete(asyncio.sleep(0.01))
    assert ws.sent_bytes == [f0b, f1], "回放应按 index 排序且用新帧"
    feed_table(proto, f0)  # 还原成 f0，方便后续用例
    print("[ok] 同 index 覆盖 + 按 index 排序回放")

    # --- 2.2 主动拉表先清该表，避免新旧 burst 混叠 ---
    proto._request_column(proto.cmd_table[CmdGet.RequestMonitor].item.table, request_monitor())
    assert not any(c.item for c in proto.cmd_table[CmdGet.RequestMonitor].item.table.values()), "主动拉表应清目录项（容器留意图）"
    assert drain_tx(proto) == [request_monitor()], "拉表请求应入队"
    # 重新灌回来，后续用例依赖
    feed_table(proto, f0)
    feed_table(proto, f1)
    print("[ok] 主动拉表清表")

    # --- 2.3 目录丢帧自愈：收到即回(表项数) → 传完通知触发对照 → 自动补发（不清表） ---
    proto._request_column(proto.cmd_table[CmdGet.RequestMonitor].item.table, request_monitor())
    assert drain_tx(proto) == [request_monitor()], "全量请求（len=0）应入队"
    f2 = make_monitor_table_frame(2, "z", "rad", 0.0)
    feed_table(proto, f0)
    feed_table(proto, f1)  # #2 丢失：旧行为里静默缺项，主机无从察觉
    feed_dir_round(proto, CmdGet.RequestMonitor, b"\x00", b"\x03")  # 0x80+count=3 → 传完通知
    sent = drain_tx(proto)
    assert sent == [request_monitor([2])], f"应自动补发缺失的 #2: {[s.hex() for s in sent]}"
    assert len(proto.cmd_table[CmdGet.RequestMonitor].item.table) == 2, "补发不清表：已收两项要留着"
    assert proto._table_resend_rounds[CmdGet.RequestMonitor] == 1
    # 补齐帧到达后再来一轮：无缺失，不再补发、轮次清零
    # （回显要对上补发请求的 payload [len=1][idx=2]，不是全量请求的 [0x00]）
    feed_table(proto, f2)
    feed_dir_round(proto, CmdGet.RequestMonitor, b"\x01\x02", b"\x03")
    assert drain_tx(proto) == [], "补齐后不应再补发"
    assert CmdGet.RequestMonitor not in proto._table_resend_rounds, "齐了应清轮次"
    print("[ok] 目录丢帧对照补发（双 Response → 缺项 → 部分补发 → 齐活）")

    # --- 2.3b 命令目录同样对照补发：cmd_table 按命令字(0x80+)寻键，补发帧按表下标 ---
    proto._request_column(proto.cmd_table, request_command())
    assert drain_tx(proto) == [request_command()]
    # 命令目录帧到达（[内容长度2B][命令字][tag][名长][名][参数量0]），按命令字入库
    name = "停车".encode()
    content = bytes([0x80, 0x00, len(name)]) + name + bytes([0])
    proto._on_frame(CmdPost.CMDColumn, len(content).to_bytes(2, "little") + content)
    assert 0x80 in proto.cmd_table, "命令目录帧应按命令字入库"
    feed_dir_round(proto, CmdGet.RequestCommand, b"\x00", bytes([3]))  # 表3项，只到1项
    sent = drain_tx(proto)
    assert sent == [request_command([1, 2])], f"命令目录应按表下标补发缺失两项: {[s.hex() for s in sent]}"
    clear_actions(proto.cmd_table)
    print("[ok] 命令目录对照补发（命令字寻键 / 表下标寻址的基准换算）")

    # --- 2.4 缺项超上限改全量重拉；外循环轮次有上限，不会滚雪球 ---
    proto._request_column(proto.cmd_table[CmdGet.RequestMonitor].item.table, request_monitor())
    drain_tx(proto)
    # 表项数按配置动态构造：已收项 + 上限 + 1 → 缺项恰好比补发上限多 1，
    # req_list_max 调大后本用例仍覆盖"超上限走全量重拉"这条分支。
    count = len(proto.cmd_table[CmdGet.RequestMonitor].item.table) + CONFIG.req_list_max + 1
    assert count <= 255, "目录表项数是 1B，构造值不能超 255"
    resp_count = bytes([count])
    feed_dir_round(proto, CmdGet.RequestMonitor, b"\x00", resp_count)
    assert drain_tx(proto) == [request_monitor()], "缺项超补发上限，应全量重拉（清表重启）"
    for _ in range(CONFIG.table_resend_rounds - 1):  # 第2、3轮：仍全缺，继续重拉
        feed_dir_round(proto, CmdGet.RequestMonitor, b"\x00", resp_count)
        assert drain_tx(proto) == [request_monitor()]
    feed_dir_round(proto, CmdGet.RequestMonitor, b"\x00", resp_count)  # 第4轮：放弃
    assert drain_tx(proto) == [], "超过轮次上限应放弃，不再发帧（防滚雪球）"
    assert CmdGet.RequestMonitor not in proto._table_resend_rounds, "放弃后清轮次"
    # 还原成两张表，后续用例依赖
    feed_table(proto, f0)
    feed_table(proto, f1)
    print("[ok] 缺项超上限全量重拉 + 补发轮次上限")

    # 2.5 目录项断流：四类目录共享 100ms 时间戳，断流触发一次缺项补发
    h7 = TransportBridge(port="__none__").active_proto
    link_serial(h7)
    h7._request_column(h7.cmd_table[CmdGet.RequestMonitor].item.table, request_monitor())
    drain_tx(h7)
    h7.cmd_table[CmdGet.RequestMonitor].item.table[0] = mon_entry(0, "x")
    h7._table_expected_count[CmdGet.RequestMonitor] = 2
    h7._last_column_recv_time = time.monotonic() - 1
    h7._sweep_column_stall()
    assert drain_tx(h7) == [request_monitor([1])], "断流 100ms 应补发缺失项"
    assert h7._table_resend_rounds[CmdGet.RequestMonitor] == 1
    # 任一目录项到达都应续命，不能让别的表误判断流
    h7._last_column_recv_time = time.monotonic() - 1
    h7._on_frame(CmdPost.KeyColumn, bytes([0, 1, ord("a")]))
    h7._sweep_column_stall()
    assert drain_tx(h7) == [], "任一目录项到达都应续命"
    print("[ok] 目录项断流 100ms 触发缺项补发（四类共享时间戳）")

    # --- 3. Subscribe 聚合：前端 低速 + 脚本高速 → 有效高速；前端 断开 → 保留脚本意图 ---
    drain_tx(proto)
    proto.from_frontend(subscribe(3, True, False), ws)  # type: ignore[arg-type]  前端低速订阅 idx=3
    sent = drain_tx(proto)
    assert sent == [subscribe(3, True, False)], "首个订阅应直接下发"

    proto.sub(3, "push", on=True, fast=True)  # 脚本高速订阅同一项
    sent = drain_tx(proto)
    assert sent == [subscribe(3, True, True)], "脚本高速应升级下发"

    # 前端 断开：清掉 frontend:* 意图，脚本意图还在 → 不应发退订
    proto._drop_client_intent(id(ws))
    sent = drain_tx(proto)
    assert sent == [], "前端 断开但脚本还订着，不应退订"

    # 脚本也退订 → 有效态 (False,*) → 发退订帧
    proto.sub(3, "push", on=False)
    sent = drain_tx(proto)
    assert sent == [subscribe(3, False, False)], "全部退订应发退订帧"
    print("[ok] Subscribe 聚合与客户端清理")

    # --- 3.1 档位按回执提交：下发未确认前 tag 不变，意图可以先于目录项存在 ---
    # 用独立 Proto：不与主用例的待确认/订阅状态互相影响
    h5 = TransportBridge(port="__none__").active_proto
    h5.from_frontend(subscribe(4, True, False), ws)  # type: ignore[arg-type]
    c4 = h5.cmd_table[CmdGet.RequestMonitor].item.table[4]
    assert c4.item is None, "意图可以先于目录项存在"
    assert list(c4.tagdict.values()) == [(True, False)], "意图已记账"
    assert not c4.is_subscribed(), "未确认前档位不应改变"
    feed_response(h5, CmdGet.Subscribe, bytes([4, 0x80]), 0x00)
    assert not c4.is_subscribed(), \
        "目录项没到，回执无处落：丢弃，等目录帧带来固件真值"

    # 目录项在场：回执 OK 才把 SUB/FAST 合进 item.tag，GETTER/KIND 本机位不动
    h5.cmd_table[CmdGet.RequestMonitor].item.table[5] = mon_entry(5, "y")
    h5.cmd_table[CmdGet.RequestMonitor].item.table[5].item.tag = 0x01       # 模拟 KIND 本机位
    h5.from_frontend(subscribe(5, True, True), ws)  # type: ignore[arg-type]
    c5 = h5.cmd_table[CmdGet.RequestMonitor].item.table[5]
    assert c5.item.tag == 0x01, "未确认前不动 item.tag"
    feed_response(h5, CmdGet.Subscribe, bytes([5, 0xC0]), 0x00)
    assert (c5.item.tag, c5.is_subscribed(), c5.is_fast()) == (0xC1, True, True), \
        "回执 OK 合并进 item.tag，保留 KIND 位"
    print("[ok] 档位按回执提交（无目录项时回执丢弃，有目录项时写 item.tag）")

    # --- 4. cmd 参数个数严格校验 ---
    proto.cmd_table[0x80] = Proto.Registry.Data(name="停车", build=partial(proto.frame_command, 0x80),
                                    type=CmdType.Normal, item=ActionInfo(tag=0, fields=[]))
    proto.cmd_table[0x81] = Proto.Registry.Data(
        name="直行", build=partial(proto.frame_command, 0x81), type=CmdType.Normal,
        item=ActionInfo(
            tag=2 << 4,
            fields=[ActionInfo.Field(type=8, name="速度"), ActionInfo.Field(type=8, name="时间")],
        ),
    )
    proto.cmd("停车")  # 0 参命令 OK
    try:
        proto.cmd("直行", 0.1)  # 只给 1 个 → 应报错
        raise AssertionError("参数不足应报错")
    except ValueError as e:
        assert "需要 2 个参数" in str(e)
    try:
        proto.cmd("直行", 0.1, 2.0, 99)  # 多给 → 应报错
        raise AssertionError("参数超量应报错")
    except ValueError:
        pass
    print("[ok] cmd 参数严格校验")

    # --- 4.1 参数类型严格校验：字符串/布尔不进编帧层，明确报错 ---
    try:
        proto.cmd("直行", "0.1", 2.0)
        raise AssertionError("字符串参数应报错")
    except ValueError as e:
        assert "需要数值" in str(e), e
    try:
        proto.cmd("直行", True, 2.0)
        raise AssertionError("布尔参数应报错")
    except ValueError:
        pass
    proto.cmd("直行", 1, 2)  # int 也放行（数值家族）
    print("[ok] cmd 参数类型严格校验")

    # --- 4.2 set_tunable 类型校验 + resolve_tunable 吃数字字符串 ---
    proto.cmd_table[CmdGet.RequestTunable].item.table[7] = MenuItem(type=ValueType.Float, tag=0, name="kp", unit="", value=1.0)
    assert proto.resolve_tunable("7") == 7, "数字字符串应按 index 解析（与 resolve_monitor 一致）"
    assert proto.resolve_tunable("kp") == 7
    try:
        proto.set_tunable_value("kp", "1.5")
        raise AssertionError("字符串值应报错")
    except ValueError as e:
        assert "需要数值" in str(e), e
    proto.set_tunable_value("kp", 1.5)
    print("[ok] set_tunable 类型校验 + resolve_tunable 数字字符串")

    # --- 4.3 SetTunable 统一走 Response：OK 回执结算 ACK，不覆盖目录值 ---
    feed_table(proto, make_table_frame(CmdPost.TunableColumn, 7, "kp", "", 1.0))
    assert proto.cmd_table[CmdGet.RequestTunable].item.table[7].value == 1.0
    feed_echo(proto, ValueType.Float, 7, 3.5)
    assert proto.cmd_table[CmdGet.RequestTunable].item.table[7].value == 1.0, "OK 回执不覆盖目录值（生效值靠目录重查）"
    print("[ok] SetTunable OK 回执不覆盖目录值")

    # --- 4.4 calc 白名单：常量只收数值，字符串/布尔/None 明确拒绝 ---
    proto.cmd_table[CmdGet.RequestMonitor].item.table[0] = mon_entry(0, "x")
    try:
        proto.calc("x + 'abc'")
        raise AssertionError("字符串常量应报错")
    except ValueError as e:
        assert "只允许数值常量" in str(e), e
    for bad in ("x + None", "x + True", "x + [1]", "x if 1 else 0", "len(x)"):
        try:
            proto.calc(bad)
            raise AssertionError(f"{bad!r} 应报错")
        except ValueError:
            pass
    # 数值常量放行：纯常量没有监控项名，报的是"没有监控项"而非常量错误
    try:
        proto.calc("1 + 2")
        raise AssertionError("纯常量应因无监控项报错")
    except ValueError as e:
        assert "没有监控项" in str(e), e
    # 名字不存在仍由 resolve_monitor 抛 KeyError（删掉的白名单死条件不背这个锅）
    try:
        proto.calc("不存在的项 + 1", agg="mean")
        raise AssertionError("不存在的项应报 KeyError")
    except KeyError:
        pass
    print("[ok] calc 白名单常量校验")

    # --- 4.5 calc 端到端：运算符/同拍配对/agg 全链路 ---
    proto.cmd_table[CmdGet.RequestMonitor].item.table[1] = mon_entry(1, "y")
    proto.cmd_table[CmdGet.RequestMonitor].item.table[2] = mon_entry(2, "z")
    proto.cmd_table[CmdGet.RequestMonitor].item.table[2].item.value = MonitorSample(1.0, stamp_raw=500)  # z 推送过、但无历史序列
    proto.log.registered.update({0, 1})
    proto._stamp_ms = 1000
    proto.start_log()
    proto._record(0, 10.0, 1000)
    proto._record(1, 2.0, 1000)
    proto._record(0, 20.0, 1010)
    proto._record(1, 4.0, 1010)
    proto.end_log()
    r = proto.calc("x - y", agg="mean")
    assert r["value"] == 12.0 and r["n"] == 2, r            # (10-2 + 20-4)/2
    # agg 刻意不收空串：没有"逐点序列"这个选项了，要原始点走 print_log 导 csv
    try:
        proto.calc("x - y")
        raise AssertionError("agg 为空应报错")
    except ValueError as e:
        assert "不支持的聚合" in str(e), e
    r = proto.calc("x - y", agg="sum")
    assert r["value"] == 24.0, r
    r = proto.calc("x + z", agg="mean")
    assert r["value"] == 16.0 and "z" in r["missing"], r    # z 全程用当前值 1.0
    try:
        proto.calc("x - y", agg="avg")
        raise AssertionError("不支持的 agg 应报错")
    except ValueError as e:
        assert "不支持的聚合" in str(e), e
    print("[ok] calc 端到端（运算/配对/agg/单值项）")

    # --- 4.6 calc 运算符白名单收紧：% // 位运算必须 400，不能到 eval 才 KeyError ---
    # 放行 ast.operator 基类时它们能过校验，然后 ops 表查不到 → KeyError → 路由当 404
    # （伪装成"监控项不存在"）。这里连 KeyError 一起断言，防止以后又改成放行基类。
    for bad in ("x % 2", "x // 2", "x & 1", "x | 1", "x ^ 1", "x << 1", "x >> 1"):
        try:
            proto.calc(bad)
            raise AssertionError(f"{bad!r} 应报错")
        except KeyError:
            raise AssertionError(f"{bad!r} 漏过白名单，到 eval 才 KeyError（会被路由当 404）")
        except ValueError as e:
            assert "只允许监控项名" in str(e), e
    print("[ok] calc 未支持的运算符一律 400（% // 位运算不再伪装 404）")

    # --- 4.7 calc：** 已从白名单删除（复数来源随之消失），溢出仍就地 400 ---
    # ** 删了就不必再挡"负数的分数次幂产生复数"；这里断言它连校验都过不去
    for bad in ("(-x) ** 0.5", "x ** 10000"):
        try:
            proto.calc(bad, agg="mean")
            raise AssertionError(f"{bad!r} 应被白名单拒绝")
        except ValueError as e:
            assert "只允许监控项名" in str(e), e
    # inf 仍要就地挡：加减乘除溢出（x=10 → 10*1e308 = inf）
    try:
        proto.calc("x * 1e308", agg="mean")
        raise AssertionError("溢出应报错")
    except ValueError as e:
        assert "不是有限实数" in str(e), e
    print("[ok] calc ** 白名单拒绝 + 溢出就地报错")

    # --- 4.8 "在目录里但从没收到过值" 必须 400，不能伪装 404 ---
    proto.cmd_table[CmdGet.RequestMonitor].item.table[3] = mon_entry(3, "nov")
    for expr in ("nov", "nov + z"):
        try:
            proto.calc(expr, agg="mean")
            raise AssertionError(f"{expr!r} 应报错")
        except KeyError:
            raise AssertionError(f"{expr!r} 漏出 KeyError（会被路由当 404「项不存在」）")
        except ValueError as e:
            assert "还没有任何取值" in str(e), e
    print("[ok] calc 无取值项报 400（不再伪装 404）")

    # --- 4.9 agg 校验先于配点：拼错的 agg 不能被"没有可配对的有效点"盖掉 ---
    try:
        proto.calc("x - y", agg="avg")
        raise AssertionError("拼错的 agg 应报错")
    except ValueError as e:
        assert "不支持的聚合" in str(e), e
    print("[ok] calc agg 校验先于配点")

    # --- 4.11 有效点数 = 各项同拍交集，与谁是基准项无关 ---
    # 基准项取 sorted(seq)[0]（按项名）。让"样本少的项"当基准，点数仍应是交集大小 3。
    proto.cmd_table[CmdGet.RequestMonitor].item.table[4] = mon_entry(4, "a1")
    proto.log.registered.update({0, 4})
    proto.start_log()
    for t in (0, 10, 20, 30, 40):          # x 5 点
        proto._record(0, float(t), 3000 + t)
    for t in (0, 10, 20):                  # a1 只有 3 点，且名字排在 x 前 → 当基准
        proto._record(4, 5.0, 3000 + t)
    proto.end_log()
    r = proto.calc("a1 + x", agg="mean")
    assert r["n"] == 3, r
    print("[ok] calc 有效点数取各项同拍交集（与基准项是谁无关）")

    # --- 4.12 监控值帧：类型查目录顺序解；遇目录里没有的 index 丢剩余 ---
    feed_table(proto, make_monitor_table_frame(10, "a", "m", 0.0))
    feed_table(proto, make_monitor_table_frame(11, "b", "m", 0.0))
    feed_monitor_value(proto, [(10, 1.0), (99, 5.0), (11, 2.0)], 500)
    assert proto.cmd_table[CmdGet.RequestMonitor].item.table[10].item.value.value == 1.0, "未知 index 之前的项应照常解出"
    assert 99 not in proto.cmd_table[CmdGet.RequestMonitor].item.table, "未知 index 不应入目录表"
    assert proto.cmd_table[CmdGet.RequestMonitor].item.table[11].item.value.value == 0.0, "未知 index 之后的项应被丢弃（保持目录初值）"
    feed_monitor_value(proto, [(10, 2.0), (11, 3.0)], 510)  # 全已知：正常解
    assert proto.cmd_table[CmdGet.RequestMonitor].item.table[10].item.value.value == 2.0 and proto.cmd_table[CmdGet.RequestMonitor].item.table[11].item.value.value == 3.0
    assert proto.cmd_table[CmdGet.RequestMonitor].item.table[10].item.value.stamp_raw == 510 and proto.cmd_table[CmdGet.RequestMonitor].item.table[11].item.value.stamp_raw == 510, "同帧共享一个时间戳"
    print("[ok] 监控值帧按目录解码 + 未知 index 丢剩余")

    # --- 4.13 lag_ms：固件时间轴上的新鲜度主判据（看门狗用）---
    # 直接喂帧（帧边界由 test_protocol 覆盖，这里测 Proto 侧消费）：
    # 目录帧建目录项；监控值帧的 time 2B 是固件原始 16bit 戳。
    for i, nm in ((0, "x"), (1, "yaw")):
        feed_table(proto, make_monitor_table_frame(i, nm, "m", 0.0))
    feed_table(proto, make_monitor_table_frame(5, "w", "m", 0.0))
    assert proto.read_item("w")["lag_ms"] is None, "只有目录初值（无推送史）lag 应为 None"

    feed_monitor_value(proto, [(0, 1.0), (1, 2.0)], 1000)
    # 外推会引入微秒级 elapsed（注入到 read 之间的墙钟时间），断言带 50ms 容差
    assert abs(proto.read_item("x")["lag_ms"] - 0.0) < 50 and abs(proto.read_item("yaw")["lag_ms"] - 0.0) < 50

    feed_monitor_value(proto, [(0, 1.1)], 1100)   # 只有 x 的新帧
    assert abs(proto.read_item("x")["lag_ms"] - 0.0) < 50
    assert abs(proto.read_item("yaw")["lag_ms"] - 100.0) < 50, proto.read_item("yaw")["lag_ms"]

    feed_monitor_value(proto, [(0, 1.2)], 2000)
    assert abs(proto.read_item("yaw")["lag_ms"] - 1000.0) < 50, "停推项应落后 1000ms（>300 即旧）"

    # 回绕：65530 → 6 实际只差 12ms（先断流跳到 65530，再连续回绕）
    proto.latest_mon_at -= 2.0
    feed_monitor_value(proto, [(0, 1.3), (1, 2.3)], 65530)
    feed_monitor_value(proto, [(0, 1.4)], 6)
    assert proto.latest_mon_raw == 6, proto.latest_mon_raw
    assert abs(proto.read_item("yaw")["lag_ms"] - 12.0) < 50, proto.read_item("yaw")["lag_ms"]

    # 断流 >1s 后第一帧无条件采纳为前沿：mod 意义下"落后"也可能是掉线恢复的新流
    proto.latest_mon_at -= 2.0
    feed_monitor_value(proto, [(0, 1.5)], 40000)
    assert proto.latest_mon_raw == 40000, proto.latest_mon_raw
    assert abs(proto.read_item("x")["lag_ms"] - 0.0) < 50
    # 跳变后还没拿到新帧的项：mod 差巨大 → 正确判旧
    assert abs(proto.read_item("yaw")["lag_ms"] - 40006.0) < 50, proto.read_item("yaw")["lag_ms"]
    # 连续流中"落后"的帧只可能是重复帧：不推进前沿
    feed_monitor_value(proto, [(1, 2.9)], 39000)
    assert proto.latest_mon_raw == 40000, "重复帧不应推动前沿"
    assert abs(proto.read_item("yaw")["lag_ms"] - 1000.0) < 50, proto.read_item("yaw")["lag_ms"]

    # 外推：前沿冻结时 lag 随 PC 时间增长——链路冻结场景不再"看起来新鲜"
    proto.latest_mon_at -= 0.4   # 假装前沿是 400ms 前到达的（x 的戳就是前沿戳）
    lag_frozen = proto.read_item("x")["lag_ms"]
    assert 300 < lag_frozen < 600, f"冻结 400ms 后 lag 应≈400ms（已超 300 判据），实际 {lag_frozen}"
    # 封顶：持续冻结 100s 后外推量封 60s，mod 65536 不绕圈（不会伪装成新鲜）
    proto.latest_mon_at -= 100.0
    lag_capped = proto.read_item("x")["lag_ms"]
    assert 59000 < lag_capped < 65600, f"封顶后 lag 应≈60s 且不绕圈，实际 {lag_capped}"
    print("[ok] lag_ms 新鲜度判据（无推送史/同帧/停推/回绕/断流跳变/重复帧/冻结外推/封顶）")

    # --- 4.14 命令目录帧解析：字段表 + RANGE min/max 宽度跟字段类型 + 停车命令识别 ---
    # （语义解析随"目录即真源"重构从 parser 移到 proto，这两条覆盖面从 test_protocol 迁到这里）
    fcmd = make_cmd_table_frame(0x82, 0x80 | (1 << 4), "mk", [(ValueType.Float, "a")], [(-10.0, 10.0)])
    feed_table(proto, fcmd)
    item = proto.cmd_table[0x82]
    assert item.name == "mk" and len(item.item.fields) == 1
    assert item.item.fields[0].type == ValueType.Float and item.item.fields[0].name == "a"
    assert item.item.fields[0].min == -10.0 and item.item.fields[0].max == 10.0
    assert build_column_frame(CmdGet.RequestCommand, 0x82, proto.cmd_table[0x82]) == fcmd, "命令表 RANGE 帧重建应字节一致"
    stops = [cmd for cmd in proto.cmd_table.by_type[CmdType.Action]
             if proto.cmd_table[cmd].type is CmdType.Stop]
    assert not stops, "SPEC=Normal 不应被认成停车命令"

    # min/max 的类型与宽度必须跟字段走：uint8_t 字段 1B、float 字段 4B
    fcmd2 = make_cmd_table_frame(0x84, 0x80 | (2 << 4), "mv",
                               [(ValueType.UInt8, "idx"), (ValueType.Float, "vol")],
                               [(0, 7), (0.0, 12.0)])
    feed_table(proto, fcmd2)
    idx_f, vol_f = proto.cmd_table[0x84].item.fields
    assert idx_f.type == ValueType.UInt8 and idx_f.min == 0 and idx_f.max == 7
    assert isinstance(idx_f.min, int), "min/max 与字段同型：整型字段解成 int"
    assert vol_f.type == ValueType.Float and vol_f.min == 0.0 and vol_f.max == 12.0

    # 停车命令从 tag SPEC 位（bit3~0=1）认出，不写死字号：固件改命令表顺序也能跟上
    fstop = make_cmd_table_frame(0x90, 0x01, "停", [], None)  # argc=0 spec=Stop，无字段无 RANGE
    feed_table(proto, fstop)
    assert proto._name_index(proto.cmd_table, "停") == 0x90
    stops = [cmd for cmd in proto.cmd_table.by_type[CmdType.Action]
             if proto.cmd_table[cmd].type is CmdType.Stop]
    assert stops == [0x90], stops
    print("[ok] 命令目录帧解析（字段表/RANGE 宽度/停车命令识别）")

    # --- 5. 停车语义分流：前端 stop 帧只透传；STOPALL 走 emergency_stop 全清全停 ---
    # 0x90 已在上一节标成 SPEC=Stop；这里把 0x80 也标成停车命令。
    # 停车索引不再是独立列表，而是从唯一下行命令表派生（按首次登记顺序）。
    feed_table(proto, make_cmd_table_frame(0x80, 0x01, "停A", [], None))
    stops = [cmd for cmd in proto.cmd_table.by_type[CmdType.Action]
             if proto.cmd_table[cmd].type is CmdType.Stop]
    assert stops == [0x80, 0x90], "停车索引应由命令表派生"
    assert stops[0] == 0x80, "第一条停车命令应是先登记的 0x80"
    proto.abort_event.clear()
    drain_tx(proto)  # 前面的用例在队列里留了帧，先清干净再看停车的入队结果

    # 5.1 前端 发单项停车帧（含第二条 0x90）：只透传这一条，不升级 STOPALL
    with proto._tx_cv:
        proto._tx_queue.append(build_frame(0x82))  # 占位的旧帧，应原样留在队列
    proto.from_frontend(build_frame(0x80), ws)  # type: ignore[arg-type]
    assert not proto.abort_event.is_set(), "单项停车不应置 abort"
    sent = drain_tx(proto)
    assert sent == [build_frame(0x82), build_frame(0x80)], (
        f"单项停车只透传本条、不动旧帧/不连发其他 stop: {[s.hex() for s in sent]}"
    )
    proto.from_frontend(build_frame(0x90), ws)  # type: ignore[arg-type]  第二条也按普通帧
    assert not proto.abort_event.is_set(), "第二条单项停车也不该置 abort"
    assert drain_tx(proto) == [build_frame(0x90)], "第二条 stop 同样只透传本条"

    # 5.2 脚本在跑时 前端 单项停车也不杀脚本（写权不动、abort 不置）
    proto.require_script("S")
    proto.from_frontend(build_frame(0x80), ws)  # type: ignore[arg-type]
    assert not proto.abort_event.is_set(), "前端 单项停车不该杀脚本"
    assert proto._lease_token == "S", "前端 单项停车不该放写权"
    assert drain_tx(proto) == [build_frame(0x80)], ""
    proto.release_script("S")

    # 5.3 STOPALL（HTTP /api/stop → emergency_stop）：无脚本也全停全清 + 发所有 stop
    with proto._tx_cv:
        proto._tx_queue.append(build_frame(0x82))
    proto.emergency_stop()
    assert proto.abort_event.is_set(), "STOPALL 应置 abort（无论有没有脚本）"
    sent = drain_tx(proto)
    assert sent == [build_frame(0x80), build_frame(0x90)], (
        f"STOPALL 应全量停车 + 清掉旧帧: {[s.hex() for s in sent]}"
    )
    assert build_frame(0x82) not in sent, "未发的旧帧应被清掉"

    # 5.4 脚本在跑时 STOPALL：杀脚本 + 全量停车
    proto.clear_abort()
    proto.require_script("S")
    with proto._tx_cv:
        proto._tx_queue.append(build_frame(0x82))
    proto.emergency_stop()
    assert proto.abort_event.is_set(), "STOPALL 应先杀脚本（置 abort）"
    assert proto._lease_token is None, "STOPALL 应释放写权"
    sent = drain_tx(proto)
    assert sent == [build_frame(0x80), build_frame(0x90)], (
        f"STOPALL 应全量停车，脚本帧被清: {[s.hex() for s in sent]}"
    )
    proto.clear_abort()
    print("[ok] 停车分流（前端 stop 只透传 / STOPALL 全停全清 + 发全部停车帧）")

    # --- 6. Response 确认与补发（下行帧 → 固件回执 → 待确认表结算）---
    clear_pending(proto)

    # 6.1 入队即登记；OK 响应清除待确认（回显对上原请求 payload [len=0]；无 info=纯 OK）
    proto._send_tracked(request_monitor())
    assert proto.cmd_table[CmdGet.RequestMonitor].pending, "入队即登记待确认"
    assert drain_tx(proto) == [request_monitor()]
    feed_response(proto, CmdGet.RequestMonitor, b"\x00")
    assert not proto.cmd_table[CmdGet.RequestMonitor].pending, "OK 响应应清除待确认"
    print("[ok] Response OK 结算清除待确认")

    # 6.2 需补发：立即原帧重发并重置该帧的两个时钟；明确拒绝：不重发
    proto._send_tracked(subscribe(1, True, False))
    drain_tx(proto)
    feed_response(proto, CmdGet.Subscribe, bytes([1, 0x80]), 0x41)  # 需补发·校验失败
    assert drain_tx(proto) == [subscribe(1, True, False)], "需补发应立即原帧重发"
    entry = proto.cmd_table[CmdGet.Subscribe].pending[bytes([1, 0x80])]
    assert entry.expire_at > time.monotonic(), "固件 retry 应重置静默窗口"
    feed_response(proto, CmdGet.Subscribe, bytes([1, 0x80]), 0xC1)  # 拒绝·下标超表
    assert not proto._tx_queue, "明确拒绝不应重发"
    assert not proto.cmd_table[CmdGet.Subscribe].pending
    print("[ok] 需补发立即重发 / 明确拒绝不重发")

    # 6.3 静默重发与静默窗口耗尽：静默 100ms 重发，超过 400ms 放弃
    mv = build_frame(0x82, struct.pack("<f", 1.0))
    key = struct.pack("<f", 1.0)
    proto._send_tracked(mv)
    drain_tx(proto)
    feed_response(proto, 0x82, key, 0x41)  # retry：重置两个时钟并立即重发
    drain_tx(proto)
    proto.cmd_table[0x82].pending[key].next_retry_at = time.monotonic() - 1
    proto._sweep_acks()
    assert drain_tx(proto) == [mv], "静默超时应原帧重发"
    assert proto.cmd_table[0x82].pending[key].expire_at > time.monotonic(), "超时重发不应重置放弃窗口"
    proto.cmd_table[0x82].pending[key].expire_at = time.monotonic() - 1
    proto._sweep_acks()
    assert not proto.cmd_table[0x82].pending, "静默窗口耗尽应放弃"
    print("[ok] 静默重发 + 静默窗口耗尽放弃")

    # 6.4 断链：旧链路的待确认整体作废（与强制停车同一套清理）
    proto._send_tracked(build_frame(0x82))
    drain_tx(proto)
    link_serial(proto, on=False)
    proto._sweep_acks()
    assert not proto._tx_queue, "断链时不应重发"
    assert not proto.cmd_table[0x82].pending, "断链应清空待确认"
    link_serial(proto)
    proto.clear_abort()  # 模拟新连接/脚本重新连上后解锁
    print("[ok] 断链清空命令生命周期")

    # 6.5 Set_Tunable 的 OK Response 结算 ACK（原话 payload 精确回显）
    proto._send_tracked(set_tunable(7, ValueType.Float, 1.5))
    drain_tx(proto)
    feed_echo(proto, ValueType.Float, 7, 1.5)
    assert not proto.cmd_table[CmdGet.SetTunable].pending, "OK 回执即确认"

    # 6.6 无待确认帧的响应照常解析（L 自带长度，不再"长度不可知"）
    feed_response(proto, 0x99)  # 从未下发过的命令字，L=2 的 OK 回执
    # L 与实际长度不符的坏帧：只丢弃，且不弄丢待确认帧（留给超时重发自愈）
    clear_pending(proto)
    proto._send_tracked(build_frame(0x82, struct.pack("<f", 2.0)))
    drain_tx(proto)
    good = build_response(0x82, struct.pack("<f", 2.0), 0x00)
    bad_payload = bytes([good[2] + 2]) + good[3:-1]  # L 比真实长度多 2
    proto._on_frame(CmdPost.Response, bad_payload)
    assert proto.cmd_table[0x82].pending, "坏响应不应弄丢待确认帧"
    clear_pending(proto)
    print("[ok] 无待确认帧照常解析；L 不符的坏帧只丢弃不崩溃")

    # 6.7 前端看不出来的结局 → 推 E1 giveup 帧让前端弹提示
    fake = FakeWS()
    proto._ws_clients.add(fake)
    loop = proto._loop

    def drain_alerts() -> list[dict]:
        """_broadcast_bytes 经 run_coroutine_threadsafe 排在 loop 上，跑一拍收 E1 帧。

        只摘 E1（giveup 结论帧），下位机透传帧留在 sent_bytes 里不动。
        """
        loop.run_until_complete(asyncio.sleep(0.02))
        out, keep = [], []
        for b in fake.sent_bytes:
            if len(b) >= 5 and b[0] == 0xA5 and b[1] == 0xE1:
                out.append({"cmd": b[2]})
            else:
                keep.append(b)
        fake.sent_bytes[:] = keep
        return out

    # 拒绝/正在补发不推 alert——那两帧前端自己解析透传字节就能看到，双弹反而吵
    clear_pending(proto)
    proto._send_tracked(subscribe(0, True, False))
    drain_tx(proto)
    feed_response(proto, CmdGet.Subscribe, bytes([0, 0x80]), 0xC2)  # 拒绝·忙（0xC2）
    assert drain_alerts() == [], "拒绝不应推 alert（前端自己看得到这帧）"

    # 需补发但无待确认帧可发 → giveup，且解析得出具体项名（回显首字节=index 0="x"）
    feed_response(proto, CmdGet.Subscribe, bytes([0, 0x80]), 0x41)  # 需补发·校验失败，表里没有
    alerts = drain_alerts()
    assert len(alerts) == 1, alerts
    assert alerts[0]["cmd"] == CmdGet.Subscribe, alerts

    # 静默窗口耗尽 → giveup，带动作命令中文名（0x82="mk"）；不再重发
    mv = build_frame(0x82, struct.pack("<f", 3.0))
    proto._send_tracked(mv)
    drain_tx(proto)
    proto.cmd_table[0x82].pending[struct.pack("<f", 3.0)].expire_at = time.monotonic() - 1
    proto._sweep_acks()
    drain_tx(proto)
    alerts = drain_alerts()
    assert len(alerts) == 1, alerts
    assert alerts[0]["cmd"] == 0x82, alerts

    # Response 帧 L 与实际长度不符（流错位）→ giveup 丢弃，且不弄丢待确认帧
    clear_pending(proto)
    proto._send_tracked(set_tunable(7, ValueType.Float, 1.5))
    drain_tx(proto)
    good = build_response(CmdGet.SetTunable, b"\x07\x00\x00\x00\x00", 0x00)
    bad_payload = bytes([good[2] + 2]) + good[3:-1]  # L 比真实长度多 2
    proto._on_frame(CmdPost.Response, bad_payload)
    alerts = drain_alerts()
    assert len(alerts) == 1, alerts
    assert alerts[0]["cmd"] == CmdGet.SetTunable, alerts
    assert proto.cmd_table[CmdGet.SetTunable].pending, "坏帧不应弄丢待确认帧"
    print("[ok] giveup 结局推 E1 帧（只带 cmd，文案前端造；拒绝/补发不双弹）")

    # 6.8 Reject+UnknownCmd（0xC3，L=2）：整组拒绝——摘掉该命令字下全部待确认，
    #     不重发、不扣预算、不推 giveup；不做"本次连接内拉黑"，下次下发照常入队
    clear_pending(proto)
    proto._send_tracked(request_key_table())
    assert proto.cmd_table[CmdGet.RequestKeyColumn].pending
    assert drain_tx(proto) == [request_key_table()]
    feed_response(proto, CmdGet.RequestKeyColumn, b"", 0xC3)  # L=2 查无此命令
    assert not proto.cmd_table[CmdGet.RequestKeyColumn].pending, "UnknownCmd 应摘掉该命令字整组待确认"
    assert not proto._tx_queue, "UnknownCmd 不应重发"
    assert drain_alerts() == [], "UnknownCmd 是已知版本差异，不该弹 giveup"

    proto._send_tracked(request_key_table())
    assert drain_tx(proto) == [request_key_table()], "不拉黑：下次仍照常下发"

    # 0x41（校验失败）会让固件持续 retry：记录每次重置，不设次数上限
    proto._send_tracked(request_monitor())
    drain_tx(proto)
    for i in range(5):
        feed_response(proto, CmdGet.RequestMonitor, b"\x00", 0x41)
        assert drain_tx(proto) == [request_monitor()], f"第 {i + 1} 次应照旧重发"
    assert proto.cmd_table[CmdGet.RequestMonitor].pending, "固件持续 retry 不应按次数放弃"
    # 只有静默窗口耗尽才放弃
    proto.cmd_table[CmdGet.RequestMonitor].pending[b"\x00"].expire_at = time.monotonic() - 1
    proto._sweep_acks()
    assert not proto.cmd_table[CmdGet.RequestMonitor].pending
    assert not proto._tx_queue, "放弃后不应再发"
    alerts = drain_alerts()
    assert len(alerts) == 1, alerts

    # 6.8b 无待确认帧 + L=2 回执：照常解析，但不落日志（前端自己能看见 Response）
    cap = LogCapture()
    hub_logger = logging.getLogger("vex.protocol")
    hub_logger.addHandler(cap)
    try:
        clear_pending(proto)
        drain_tx(proto)
        feed_response(proto, 0x33, b"", 0xC3)  # 回显 0x33、status=命令字未注册
    finally:
        hub_logger.removeHandler(cap)
    assert not proto._tx_queue, "未跟踪命令字不应重发"
    assert drain_alerts() == [], "UnknownCmd 不推 giveup"
    assert not cap.lines, f"普通拒绝不应落日志：{cap.lines}"
    print("[ok] 无待确认帧回执照常解析且不落日志")

    # 重连后待确认表作废并重新拉目录（旧链路的在途帧不再等待）
    proto._resync_link()
    loop.run_until_complete(asyncio.sleep(0.02))  # 收掉 E0 状态帧广播，别留未 await 的协程
    assert proto.cmd_table[CmdGet.RequestKeyColumn].pending, "重连后目录重拉，重新登记待确认"
    clear_pending(proto)
    drain_tx(proto)
    print("[ok] UnknownCmd 整组拒绝（不重发、不拉黑）")

    # 6.9 静默不回：静默窗口内重发，窗口耗尽才放弃
    clear_pending(proto)
    proto._send_tracked(subscribe(5, True, False))
    drain_tx(proto)
    sub_key = bytes([5, 0x80])
    with proto._ack_lock:
        proto.cmd_table[CmdGet.Subscribe].pending[sub_key].next_retry_at = time.monotonic() - 1
    proto._sweep_acks()
    assert proto.cmd_table[CmdGet.Subscribe].pending, "静默超时应留在待确认里等重发"
    assert drain_tx(proto) == [subscribe(5, True, False)], "静默超时应原帧重发"
    assert proto.cmd_table[CmdGet.Subscribe].pending[sub_key].next_retry_at > time.monotonic()

    # 停车帧静默超时同样重发
    clear_pending(proto)
    if 0x83 not in proto.cmd_table:
        proto.cmd_table[0x83] = Proto.Registry.Data(
            name="停车", build=partial(proto.frame_command, 0x83),
            type=CmdType.Normal, item=ActionInfo(tag=0, fields=[]),
        )
    stop_frame = build_frame(0x83)
    proto._send_tracked(stop_frame)
    drain_tx(proto)
    with proto._ack_lock:
        proto.cmd_table[0x83].pending[b""].next_retry_at = time.monotonic() - 1
    proto._sweep_acks()
    assert drain_tx(proto) == [stop_frame], "停车帧静默超时也重发"
    print("[ok] 静默超时重发（无连接级拉黑）")

    # 6.10 同命令字多帧并发：键 (cmd, payload) 各自独立，回执/超时各管各的
    clear_pending(proto)
    drain_tx(proto)
    f1, f2, f3 = (set_tunable(i, ValueType.Float, float(i)) for i in (1, 2, 3))
    for f in (f1, f2, f3):
        proto._send_tracked(f)
    drain_tx(proto)
    inner = proto.cmd_table[CmdGet.SetTunable].pending
    assert set(inner) == {f[2:-1] for f in (f1, f2, f3)}, "三条同命令字帧应并存，不再覆盖"
    feed_response(proto, CmdGet.SetTunable, f2[2:-1], 0x00)
    assert set(proto.cmd_table[CmdGet.SetTunable].pending) == {f1[2:-1], f3[2:-1]}, "只清回显 payload 那条"
    for payload in (f1[2:-1], f3[2:-1]):
        proto.cmd_table[CmdGet.SetTunable].pending[payload].next_retry_at = time.monotonic() - 1
    proto._sweep_acks()
    assert drain_tx(proto) == [f1, f3], "剩下的两条各自按自己的 payload 重发"

    # 6.10b OK Response 精确回显，只结算对应 payload 那条
    clear_pending(proto)
    drain_tx(proto)
    proto._send_tracked(set_tunable(2, ValueType.Float, 1.0))
    proto._send_tracked(set_tunable(3, ValueType.Float, 1.0))
    drain_tx(proto)
    feed_echo(proto, ValueType.Float, 2, 1.0)
    assert set(proto.cmd_table[CmdGet.SetTunable].pending) == {
        set_tunable(3, ValueType.Float, 1.0)[2:-1]
    }, "idx=2 的 OK 回执只清 idx=2 那条"

    # 6.11 L=2 且 0xC3 → 查无此命令：整个命令字下全部待确认一次摘掉
    clear_pending(proto)
    drain_tx(proto)
    for i in (4, 5, 6):
        proto._send_tracked(set_tunable(i, ValueType.Float, float(i)))
    drain_tx(proto)
    assert len(proto.cmd_table[CmdGet.SetTunable].pending) == 3
    cap = LogCapture()
    hub_logger = logging.getLogger("vex.protocol")
    hub_logger.addHandler(cap)
    try:
        feed_response(proto, CmdGet.SetTunable, b"", 0xC3)
    finally:
        hub_logger.removeHandler(cap)
    assert not proto.cmd_table[CmdGet.SetTunable].pending, "整组拒绝应清空该命令字全部待确认"
    assert not proto._tx_queue, "整组拒绝不重发"
    assert not cap.lines, f"UnknownCmd 不再落日志（前端能看到 Response）：{cap.lines}"

    # 6.12 L=2 的零参命令回执按 (cmd, 空 payload) 精确结算，不当查无此命令
    clear_pending(proto)
    drain_tx(proto)
    if 0x86 not in proto.cmd_table:
        proto.cmd_table[0x86] = Proto.Registry.Data(
            name="零参动作", build=partial(proto.frame_command, 0x86),
            type=CmdType.Normal, item=ActionInfo(tag=0, fields=[]),
        )
    zero = build_frame(0x86)  # 零参动作命令，payload 空
    proto._send_tracked(zero)
    drain_tx(proto)
    assert b"" in proto.cmd_table[0x86].pending
    feed_response(proto, 0x86, b"", 0xC2)  # BUSY（0xC2）
    assert not proto.cmd_table[0x86].pending, "零参 L=2 拒绝只清 (cmd, 空 payload) 那条"

    # Pending 只保留随帧变化的两个字段（frame/timeout 都由 cmd+payload 推出）
    assert [f.name for f in fields(Proto.Registry.Data.PendingAck)] == ["next_retry_at", "expire_at"]
    print("[ok] 同命令字多帧独立结算 / 整组拒绝 / 零参 L=2 精确结算")

    proto._ws_clients.discard(fake)

    # --- 7. 脚本写权：一次只允许一个脚本写 ---
    proto._lease_token = None

    # 7.1 第一个写的人自动成为持有者，他的后续写放行
    proto.require_script("A")
    assert proto._lease_token == "A", "无人持有时第一个写的就是持有者"
    proto.require_script("A")

    # 7.2 第二个脚本：明确拒绝，且报错里带得干活的信息
    try:
        proto.require_script("B")
        raise AssertionError("B 应被拒绝")
    except PermissionError as e:
        assert "A" in str(e), e
    assert proto._lease_token == "A", "被拒的请求不能抢走写权"

    # 7.3 claim：别人占着就是不给；自己的 claim 只是确认
    try:
        proto.claim_script("B")
        raise AssertionError("别人占着写权时 claim 应抛 RuntimeError")
    except RuntimeError:
        pass
    assert proto._lease_token == "A"
    proto.claim_script("A")  # 自己的 token 重复领不报错

    # 7.4 release 只认自己人：乱指认不会把别人踢掉
    proto.release_script("A")
    assert proto._lease_token is None, "持有者自己 release 应释放"
    proto.require_script("C")
    assert proto._lease_token == "C"

    # 7.5 写权不自动过期：没人 release 就一直占着
    try:
        proto.claim_script("E")
        raise AssertionError("不 release 就不该被接管")
    except RuntimeError:
        pass

    # 7.6 停车中止会放掉写权：被杀掉的脚本不能继续占门
    proto.abort_event.clear()
    proto.emergency_stop()
    assert proto.abort_event.is_set()
    assert proto._lease_token is None, "中止应释放写权"
    proto.claim_script("E")  # 中止后别人能立刻领写权
    proto.abort_event.clear()
    print("[ok] 脚本写权（独占/claim/release/中止释放/不自动过期）")

    # --- 8. refresh_tables 清命令目录时停车索引随派生自动归零 ---
    # 6.8 的 _resync_link 已清过命令目录，这里重新灌回两条停车命令再验证。
    feed_table(proto, make_cmd_table_frame(0x80, 0x01, "停", [], None))
    feed_table(proto, make_cmd_table_frame(0x90, 0x01, "停二", [], None))
    stops = [cmd for cmd in proto.cmd_table.by_type[CmdType.Action]
             if proto.cmd_table[cmd].type is CmdType.Stop]
    assert stops == [0x80, 0x90], "目录里的 SPEC=Stop 应派生成停车索引"
    proto.refresh_tables()
    stops = [cmd for cmd in proto.cmd_table.by_type[CmdType.Action]
             if proto.cmd_table[cmd].type is CmdType.Stop]
    assert not stops, "重拉命令目录应先清空停车索引"
    assert drain_tx(proto) == [request_tunable(), request_monitor(), request_command(), request_key_table()]
    print("[ok] refresh_tables 同步清停车索引")

    # --- 9. 按键表：/api/column type=key + 虚拟按键事件 ---
    def keyframe(idx: int, name: str) -> bytes:
        """按键目录帧 payload：[index][名长][名]，名长按 UTF-8 字节数。"""
        raw = name.encode()
        return build_frame(CmdPost.KeyColumn, bytes([idx, len(raw)]) + raw)

    feed_table(proto, keyframe(0, "确认"))
    feed_table(proto, keyframe(1, "上"))
    col = proto.get_column("key")
    assert col == ["确认", "上"], "type=key 应直接返回名字列表"
    # 空缺用 None 占位：位置 i 就是 index
    saved_key = dict(proto.cmd_table[CmdGet.RequestKeyColumn].item.table)
    proto.cmd_table[CmdGet.RequestKeyColumn].item.table[3] = "下"
    col = proto.get_column("key")
    assert col == ["确认", "上", None, "下"], "缺项应为 None，位置仍是 index"
    proto.cmd_table[CmdGet.RequestKeyColumn].item.table.clear(); proto.cmd_table[CmdGet.RequestKeyColumn].item.table.update(saved_key)
    # cmd 表按 0x80 起算：位置 0 = 命令字 0x80，位置 1 = 0x81
    saved_cmd = dict(proto.cmd_table)
    clear_actions(proto.cmd_table)
    proto.cmd_table[0x81] = Proto.Registry.Data(name="直行", build=partial(proto.frame_command, 0x81),
                                    type=CmdType.Normal, item=ActionInfo(tag=0, fields=[]))
    proto.cmd_table[0x83] = Proto.Registry.Data(name="左转", build=partial(proto.frame_command, 0x83),
                                    type=CmdType.Normal, item=ActionInfo(tag=0, fields=[]))
    ccol = proto.get_column("cmd")
    assert len(ccol) == 4 and ccol[0] is None and ccol[1].name == "直行" \
        and ccol[2] is None and ccol[3].name == "左转", "cmd 列表位置 i ↔ 命令字 0x80+i"
    clear_actions(proto.cmd_table)
    for c, d in saved_cmd.items():
        proto.cmd_table[c] = d
    try:
        proto.get_column("nope")
        raise AssertionError("未知目录类型应抛 ValueError")
    except ValueError:
        pass

    # 9.1 按名字/index 寻址都能发；state=1 按下、0 抬起
    proto.abort_event.clear()
    proto.key_event("确认", 1)
    assert drain_tx(proto) == [build_frame(CmdGet.KeyEvent, bytes([0, 1]))]
    proto.key_event("1", 0)  # 数字字符串按 index 解释
    assert drain_tx(proto) == [build_frame(CmdGet.KeyEvent, bytes([1, 0]))]
    proto.key_event("上", 0)
    assert drain_tx(proto) == [build_frame(CmdGet.KeyEvent, bytes([1, 0]))]

    # 9.2 按键事件与 cmd 同等待遇：同命令字按 payload 分别登记，OK 只清对应那条
    inner = proto.cmd_table[CmdGet.KeyEvent].pending
    assert set(inner) == {bytes([0, 1]), bytes([1, 0])}, "不同按键 payload 各自登记"
    assert all(e.expire_at > time.monotonic() for e in inner.values())
    feed_response(proto, CmdGet.KeyEvent, bytes([1, 0]))
    assert bytes([1, 0]) not in proto.cmd_table[CmdGet.KeyEvent].pending, "OK 只清对应 payload 那条"
    assert bytes([0, 1]) in proto.cmd_table[CmdGet.KeyEvent].pending, "同命令字其它按键帧不受影响"

    with proto._ack_lock:
        proto.cmd_table[CmdGet.KeyEvent].pending[bytes([0, 1])].next_retry_at = time.monotonic() - 1
    proto._sweep_acks()
    assert drain_tx(proto) == [build_frame(CmdGet.KeyEvent, bytes([0, 1]))], "只重发超时的那一条"
    assert proto.cmd_table[CmdGet.KeyEvent].pending[bytes([0, 1])].next_retry_at > time.monotonic()
    # 9.3 非法输入
    try:
        proto.key_event(9, 1)
        raise AssertionError("未登记的按键 index 应抛 KeyError")
    except KeyError:
        pass
    try:
        proto.key_event("确认", 2)
        raise AssertionError("state 非 0/1 应抛 ValueError")
    except ValueError:
        pass
    # 9.4 目录重拉时表一起清（按名寻址改为扫表，不再有会残留的反查表）
    proto.refresh_tables()
    assert not proto.cmd_table[CmdGet.RequestKeyColumn].item.table, "重拉按键目录应先清表"
    assert drain_tx(proto) == [request_tunable(), request_monitor(), request_command(), request_key_table()]
    print("[ok] 按键目录 type=key + 虚拟按键事件（0x05，回执与 cmd 同等）")

    print("\nall proto proxy tests passed")


if __name__ == "__main__":
    main()
