"""HTTP 路由的业务操作层：输入 Proto，输出数据或副作用。

协议语义（帧、目录、订阅意图、待确认、记录缓冲）留在 protocol.Proto；
这里做条目寻址、读取、请求编排、脚本写权与日志导出，main.py 的路由调用本层。
"""

import ast
import json
import logging
import math
import operator as op
import time
import uuid
from datetime import datetime
from pathlib import Path

import numpy

from .config import CONFIG
from .protocol import (
    CmdGet,
    CmdType,
    Proto,
    CmdPost,
    ValueType,
    build_frame,
    check_value_type,
)

logger = logging.getLogger("vex.service")


def _table(p: Proto, table_id: int) -> dict:
    """取目录表的项字典；表还没到就是空表（读路径统一按"空"处理）。"""
    col = p.store.columns.get(table_id)
    return col.table if col is not None else {}


def _name(p: Proto, table_id: int, index: int) -> str:
    """取目录项中文名；表或项还没到就退回下标字符串。"""
    item = _table(p, table_id).get(index)
    return item.name if item is not None else str(index)


def get_column(p: Proto, table_kind: str) -> list[Proto.Store.NameItem | Proto.Store.CmdItem | None]:
    """按表类型取整张表"""
    t = table_kind.lower()
    if t in ("monitor", "mon"):
        table, base = _table(p, CmdPost.MonitorColumn), 0
    elif t in ("tunable", "tun"):
        table, base = _table(p, CmdPost.TunableColumn), 0
    elif t in ("cmd", "command", "commands"):
        table = {
            cmd: data
            for cmd, data in p.store.items()
            if CONFIG.cmd_action_min <= cmd <= CONFIG.cmd_action_max
        }
        base = CONFIG.cmd_action_min
    elif t in ("key", "keys"):
        table, base = _table(p, CmdPost.NormalColumn), 0
    else:
        raise ValueError("type 必须是 monitor | tunable | cmd | key")
    # list() 快照：HTTP 线程读、rx 线程目录 burst 写（R1）
    snap = list(table.items())
    if not snap:
        return []
    out: list[Proto.Store.NameItem | Proto.Store.CmdItem | None] = [None] * (max(k for k, _ in snap) - base + 1)
    for k, e in snap:
        i = k - base
        if 0 <= i < len(out):
            out[i] = e
    return out


def read_item(p: Proto, index_or_name) -> dict:
    """单项当前值（看门狗用）：index(int) 或目录中文名均可。

    前提：该项必须正在被推送（订阅过 push/log/both 任一），
    否则目录表里没有它，只能抛 KeyError——
    Backend 不会为了读一次值就临时去订一下（那样会打乱档位管理）。

    新鲜度判据（"有值"和"值还新鲜"是两回事——推送断了以后
    旧值会一直留在缓存里）：
      lag_ms：落后最新监控帧多少 ms（下位机时间轴）。固件全量推送，
              正常项最多 80ms 必出现一次；lag_ms is None（只有目录初值）
              或 > config.fw_lag_stale_ms 即旧。对恒定传输延迟和 PC 侧
              调度抖动免疫（相消/不进这条时间轴）。
    ⚠ 链路整体冻结（掉线/固件卡死）时 lag 怎么办：前沿本身钉在最后帧不动，
    但 read 时按 PC 时钟外推（前沿戳 + 距其到达时刻的时长，封顶 60s）——
    冻结期间 lag 持续增长，300ms 后同样报旧，不存在"没人报"的窗口。
    外推假设 PC 与固件时钟 1:1，只在相邻帧间隔内有效：每来一个领先帧就
    重锚（latest_mon_at 随之刷新），晶振 ppm 级误差 × 秒级间隔 = 微秒级，
    可忽略。心跳（300ms 无 Pong 判掉线）仍是链路活性判据，与 lag 报旧
    互为见证，不是替代关系。
    """
    idx = resolve_monitor(p, index_or_name)
    c = _table(p, CmdPost.MonitorColumn).get(idx)
    if c is None or c.type is None:
        raise KeyError(f"监控项尚无数据（先 push 订阅再 read）: {index_or_name}")
    # lag_ms：落后前沿多少 ms（mod 65536 相减，回绕/长间隔都精确）。
    # 前沿 = 最后采纳帧的固件戳 + 此后流逝的 PC 时间（外推，封顶 60s 防绕圈）：
    # 正常流里前沿每 10ms 就被新帧重锚，外推量 ≈0，lag 是纯相对差 ∈[0,80]
    # （低速项上限），免疫传输延迟；链路冻结时前沿钉住不动，外推让 lag
    # 随 PC 时间增长——300ms 后报旧，链路冻结时不存在"没人报旧"的窗口。
    lag_ms = None
    if c.stamp is not None and p.store.latest_mon_raw is not None:
        elapsed_ms = min(
            (time.monotonic() - p.store.latest_mon_at) * 1000.0,
            CONFIG.fw_lag_extrapolate_cap_ms,
        )
        lag_ms = float((p.store.latest_mon_raw + int(elapsed_ms) - c.stamp) & 0xFFFF)
    return {
        "index": idx,
        "name": c.name,
        "value": c.value,
        "unit": c.unit,
        "lag_ms": lag_ms,
    }


def read_items(p: Proto, keys: list, missing_ok: bool = False) -> list[dict]:
    """多项当前值，一次返回（看门狗一轮要看 x/y/yaw，避免连发三个请求）。
    missing_ok=True 时跳过还没有数据的项（不抛 404），供批量轮询用。"""
    if not missing_ok:
        return [read_item(p, k) for k in keys]
    out = []
    for k in keys:
        try:
            out.append(read_item(p, k))
        except KeyError:
            continue
    return out


def key_event(p: Proto, index_or_name, state: int) -> None:
    """虚拟按键：按按键目录发一条下行 0x03 事件（脚本用）。

    index_or_name: 按键 index(int) 或按键目录中文名(str)
    state        : 1=按下 0=抬起
    返回: 无（成功即不抛异常；state/编号由脚本自己给，不回读）
    抛错: abort 中抛 RuntimeError；按键不存在抛 KeyError；state 非 0/1 抛 ValueError
    """
    check_abort(p)
    if state not in (0, 1):
        raise ValueError(f"state 必须是 0(抬起) 或 1(按下)，实际是 {state!r}")
    idx = resolve_key(p, index_or_name)
    # 与动作命令同等待遇：入队即登记待确认，固件回 Response 才算成，超时原帧重发
    p.store[CmdGet.KeyEvent].send(idx, state)


def cmd(p: Proto, index_or_name, *args) -> None:
    """按命令目录发一条命令（脚本主力写接口）。

    三道严格校验：
      · 参数个数必须与目录完全一致 —— 少给不静默补 0（补 0 可能触发未预期动作），
        多给说明调用方写错了
      · 参数类型必须符合目录字段声明 —— 数值字段只收 int/float，Color 字段只收
        "#RRGGBB" 字符串；字符串/None/列表/布尔一律 400，不静默编 0
      · 目录里带取值范围（tag bit7）的字段做越界拦截 —— 别把车开到量程外
    这几处报错请照着改，不要绕过去。
    """
    check_abort(p)
    cmd_byte, cmd_data = resolve_cmd(p, index_or_name)
    fields = cmd_data.fields
    types = [f.type for f in fields]
    values = list(args)
    # 参数个数必须和目录完全一致：少给静默补 0 可能触发未预期动作，多给更是写错
    if len(values) != len(types):
        raise ValueError(
            f"命令 {cmd_data.name} 需要 {len(types)} 个参数"
            f"（{[f.name for f in fields]}），实际给了 {len(values)} 个"
        )
    for f, v in zip(fields, values):
        # 类型校验对每个字段生效（不止带 RANGE 的）：字符串/None/列表/布尔
        # 一律 400 说清楚，绝不带到编帧层静默编 0
        check_value_type(f"命令 {cmd_data.name} 的参数 {f.name}", f.type, v)
        # 目录里带取值范围（tag bit7）的字段查越界，别把车开到量程外。
        # Color 的 min/max 解出来是颜色串、不比大小（本车命令表也没有 Color 字段）
        if f.type != ValueType.Color:
            lo, hi = f.min, f.max
            if (lo is not None and v < lo) or (hi is not None and v > hi):
                raise ValueError(f"命令 {cmd_data.name} 的参数 {f.name}={v} 超出范围（{lo}~{hi}）")
    p.store[cmd_byte].send(values)


def set_tunable_value(p: Proto, index_or_name, value) -> None:
    """写一个调参项（脚本用）：类型从目录查、值按 8B 定长组帧、FIFO 入队。

    index_or_name: 调参项 index(int) 或中文名(str)
    value        : 要写入的值
    返回: 无（成功即不抛异常；确认走通用 Response，生效值由目录重查）
    抛错: abort 中抛 RuntimeError；名字不存在抛 KeyError；值类型不符抛 ValueError
    """
    check_abort(p)
    idx = resolve_tunable(p, index_or_name)
    item = _table(p, CmdPost.TunableColumn)[idx]
    # 与 cmd 同一把尺子按目录声明类型校验：数值项只收 int/float、
    # Color 项只收 "#RRGGBB" 字符串。字符串/None/列表一律 400，
    # 不再静默编 0——静默 0 会把笔误伪装成"生效且值为 0"
    check_value_type(f"调参项[{item.name}]", item.type, value)
    p.store[CmdGet.SetTunable].send(idx, value)


# ---------- 名字寻址 ----------


def _name_index(
    table: dict[int, Proto.Store.NameItem | Proto.Store.CmdItem], name: str
) -> int | None:
    """按中文名找 index：O(n) 扫表，精确匹配优先，重名取最后一个。

    精确没命中再忽略大小写（取第一个匹配）。表规模只有几十项，且只在脚本 HTTP
    调用或导出日志时跑，不在 100Hz 帧路径上；换来不必维护一份会随目录重拉
    失效的反查表。重名时取最后一个精确匹配（目录靠后的覆盖靠前的）。
    """
    exact = None
    folded = None
    # list() 快照：rx 线程目录 burst 正在插 key（R1）
    for idx, e in list(table.items()):
        n = e.name
        if n == name:
            exact = idx
        elif folded is None and n.lower() == name.lower():
            folded = idx
    return exact if exact is not None else folded


def resolve_monitor(p: Proto, index_or_name) -> int:
    """把"index 或中文名"统一解析成 index。

    三种合法输入（HTTP 传进来的就是这么乱）：
        5          int
        "5"        数字字符串（HTTP query 里没有类型）
        "左0转速"   目录里的中文名
    名字匹配最后还有一次忽略大小写的容错，因为界面手打容易拼错。
    """
    if isinstance(index_or_name, int):
        return index_or_name
    name = str(index_or_name)
    # HTTP 传过来的 index 是字符串数字（如 "5"），先按数字解释
    if name.isdigit() and int(name) in _table(p, CmdPost.MonitorColumn):
        return int(name)
    idx = _name_index(_table(p, CmdPost.MonitorColumn), name)
    if idx is None:
        raise KeyError(f"监控项不存在: {index_or_name}")
    return idx


def resolve_tunable(p: Proto, index_or_name) -> int:
    """把"index 或中文名"解析成调参项 index；名字最后忽略大小写容错。

    index_or_name: int（直接返回）或 str（数字按 index、否则按调参目录中文名查）
    返回: 调参项 index
    抛错: KeyError 名字不在调参目录里
    """
    if isinstance(index_or_name, int):
        return index_or_name
    name = str(index_or_name)
    # HTTP 传过来的 index 是字符串数字（如 "3"），先按数字解释（与 resolve_monitor 一致）
    if name.isdigit() and int(name) in _table(p, CmdPost.TunableColumn):
        return int(name)
    idx = _name_index(_table(p, CmdPost.TunableColumn), name)
    if idx is None:
        raise KeyError(f"调参项不存在: {index_or_name}")
    return idx


def resolve_cmd(p: Proto, index_or_name) -> tuple[int, Proto.Store.CmdItem]:
    """把"命令字或中文名"解析成 (命令字, 命令数据)；名字最后忽略大小写容错。

    index_or_name: int（命令字，必须是命令目录里的 key）或 str（命令中文名）
    返回: (命令字, Proto.Store.CmdItem)；命令字就是 store 的 key，不在数据里重复存
    抛错: KeyError 命令字/名字不在命令目录里
    """
    if isinstance(index_or_name, int):
        if index_or_name not in p.store.by_type[CmdType.Action]:
            raise KeyError(f"命令字不存在: 0x{index_or_name:02X}")
        return index_or_name, p.store[index_or_name]
    name = str(index_or_name)
    actions: dict[int, Proto.Store.CmdItem] = {}
    for cmd_byte, data in p.store.items():
        if CONFIG.cmd_action_min <= cmd_byte <= CONFIG.cmd_action_max:
            actions[cmd_byte] = data
    idx = _name_index(actions, name)
    if idx is None:
        raise KeyError(f"命令不存在: {index_or_name}")
    return idx, p.store[idx]


def resolve_key(p: Proto, index_or_name) -> int:
    """把"按键 index 或中文名"解析成按键表 index；名字最后忽略大小写容错。

    index_or_name: int / 数字字符串（按 index）/ 按键目录中文名
    返回: 按键表 index
    抛错: KeyError 按键不在按键目录里
    """
    if isinstance(index_or_name, int):
        if index_or_name not in _table(p, CmdPost.NormalColumn):
            raise KeyError(f"按键不存在: {index_or_name}")
        return index_or_name
    name = str(index_or_name)
    if name.isdigit() and int(name) in _table(p, CmdPost.NormalColumn):
        return int(name)
    idx = _name_index(_table(p, CmdPost.NormalColumn), name)
    if idx is None:
        raise KeyError(f"按键不存在: {index_or_name}")
    return idx


def sub(
    p: Proto,
    index_or_name,
    kind: str = "both",
    *,
    on: bool = True,
    fast: bool | None = None,
) -> dict:
    """
    两种订阅可叠加：
      push - 只改下位机推送档位（Subscribe 帧），用于砍带宽，fast 指定高/低速
      log  - 只在后端登记/取消记录；登记时若该项不是高速推送则自动提升成高速，
             取消登记不动下位机档位（避免把上位机正在看的推送关掉）
      both - 两者都做

    fast 只在 kind 含 "push" 时有意义，不给就跟随 on（订阅即高速、取消即低速），
    所以默认的 sub(x)（both）本身就是高速，可直接 100Hz 采样。
    kind=="log" 分支不看 fast：登记时若该项还不是高速推送，会自动补一次高速。
    """
    idx = resolve_monitor(p, index_or_name)
    kind = kind.lower()
    entry = _table(p, CmdPost.MonitorColumn).get(idx)
    name = entry.name if entry and entry.type is not None else None   # 目录没到就没有真名，别编空串
    result = {"index": idx, "name": name, "push": None, "log": None}

    if kind in ("push", "both"):
        use_fast = bool(fast) if fast is not None else on
        p.set_intent(idx, "script", (on, use_fast))
        result["push"] = {"sub": on, "fast": use_fast}

    if kind in ("log", "both"):
        if on:
            p.api.log.registered.add(idx)
            # 正在记录时新登记的项不进本段（本段列集合在 start_log 已定死，见那里）。
            # 不抛错——sub 的返回值没有承载这个信息的字段，抛错会打断本就正确的
            # 订阅动作；但静默不记太坑，所以在后端日志里留一条。
            if p.api.log.recording and idx not in p.api.log.col_by_index:
                logger.warning("记录期间新登记 %s：不进本段（列集合在 start_log 已定死），"
                               "要记它请重新 start_log",
                               _name(p, CmdPost.MonitorColumn, idx))
            # 日志要有数据可记：不是高速推送就自动提升（前提/提升二选一，统一提升）
            if kind == "log":
                if not entry.is_fast():
                    p.set_intent(idx, "script", (True, True))
                    result["push"] = {"sub": True, "fast": True}
        else:
            p.api.log.registered.discard(idx)
        result["log"] = on

    return result


def suggest_chart(p: Proto, groups, note: str = "", source: str = "") -> dict:
    """把脚本推荐的曲线配置广播给所有上位机（只中继，不留存、不判过期）。

    groups: [[index_or_name, ...], ...]，第 i 组 = 第 i 个通道的追踪项；空组=该通道清空
    note/source: 脚本自带的一句话说明与来源标识，原样透传给前端展示
    返回: {"id": 建议号}（groups 由脚本自己给，不回读）
    抛错: ValueError 组数/项数超限或整份为空；KeyError 名字不在监控目录里

    为什么不留存最后一条：建议的有效期就是弹出来那几秒，页面刷新后补推一条
    几分钟前的建议只会误导。脚本要提示就在推的时候让页面开着。
    """
    if not isinstance(groups, (list, tuple)):
        raise ValueError(f"groups 必须是列表的列表，收到 {type(groups).__name__}")
    if len(groups) > CONFIG.max_groups:
        raise ValueError(f"最多 {CONFIG.max_groups} 组，收到 {len(groups)} 组")
    parsed: list[list[int]] = []
    for g in groups:
        if not isinstance(g, (list, tuple)):
            raise ValueError(f"每组必须是列表，收到 {type(g).__name__}")
        if len(g) > CONFIG.max_items:
            raise ValueError(f"每组最多 {CONFIG.max_items} 项，收到 {len(g)} 项")
        parsed.append([resolve_monitor(p, item) for item in g])
    if not any(parsed):
        raise ValueError("空建议（所有组都是空的）不推：那只会把上位机的曲线清光")

    sug_id = uuid.uuid4().hex[:8]
    p.frontend.push_chart_suggest(parsed, source, note)
    logger.info("推曲线建议 %s：%d 组（source=%s）", sug_id, len(parsed), source or "-")
    return {"id": sug_id}


def emergency_stop(p: Proto) -> dict:
    """STOPALL：作废当前命令生命周期 + 下发所有停车命令字。

    与断链共用 life.reset()；差别只在停车帧要发出去（断链时没有链路可发）。
    停车不清记录缓冲——脚本可能还要人为导出一次。
    没登记 SPEC=Stop 命令字时退化成只停脚本。
    """
    p.life.reset()
    stop_idxs = [
        cmd_byte for cmd_byte in p.store.by_type[CmdType.Action]
        if p.store[cmd_byte].type is CmdType.Stop
    ]
    for stop_idx in stop_idxs:
        p.store.send_frame(build_frame(stop_idx, b""))  # 停车帧也要确认：收不到必须重发
    return {"cmd_index": stop_idxs[0] if stop_idxs else None}


def clear_abort(p: Proto) -> None:
    """复位中止闩锁，让下一次写不再抛错——**只做这一件事**。

    不清发送队列、不重发也不撤回已发出的停车帧、不动电机状态、不改订阅。
    它是「允许继续」的解锁，**不是「取消刚才那次停车」**：停过的车不会因为
    调它就自己走起来，已经丢掉的脚本队列也回不来。

    为什么必须有人显式清：旗标是**全局的、没有所有者**，后端不知道上一个脚本
    是不是已经死了——Ctrl+C/异常退出时就那么闩着，下一个脚本第一条 cmd()
    直接吃 409。BackendLink.connect() 里已经自动清一次（见那里注释），
    用 with BackendLink(...) 的正常脚本不必自己调这个函数。
    """
    p.abort_event.clear()


def check_abort(p: Proto) -> None:
    """中止检查点：abort 置位就抛 RuntimeError，供脚本在命令/等待处调用。

    抛错: RuntimeError 已停车（上位机按了停车），需 clear_abort() 才能继续
    """
    if p.abort_event.is_set():
        raise RuntimeError("已紧急停车 / 脚本被中止（调 clear_abort 后才能继续）")


# ---------- 日志导出 ----------


def _log_matrix(p: Proto) -> numpy.ndarray:
    """把已写的池拼成 (stored, 列数) 矩阵；调用方须持 log.lock。

    满池直接复用原数组，只有尾池切一段——拼的是引用，不拷贝数据。
    """
    n = min(p.api.log.item_count, CONFIG.log_pages * CONFIG.log_page_size)
    if n == 0:
        return numpy.zeros((0, 0))
    full, tail = divmod(n, CONFIG.log_page_size)
    if tail:
        return numpy.vstack(p.api.log.value[:full] + [p.api.log.value[full][:tail]])
    return numpy.vstack(p.api.log.value[:full])


def _log_indices(p: Proto, names) -> list[int]:
    """把查询参数解析成一组**列号**（不是 index）：列号 ↔ index 见 log.col_by_index。

    names: None（本段有数据的全部列）/ 单个 name 或 index / name、index 混合的列表
    本段没登记的项查不到列号，静默跳过——导出一份"没记的项"没有意义。
    """
    if names is None:
        with p.api.log.lock:
            return _log_used_cols(p)
    if isinstance(names, (str, int)):
        names = [names]
    out = []
    for n in names:
        col = p.api.log.col_by_index.get(resolve_monitor(p, n))
        if col is not None:
            out.append(col)
    return out


def _log_used_cols(p: Proto) -> list[int]:
    """本段至少有一个非空样本的**列号**（升序）。调用方须持 log.lock。"""
    if p.api.log.item_count == 0:
        return []
    used = ~numpy.isnan(_log_matrix(p)).all(axis=0)
    return [int(c) for c in numpy.nonzero(used)[0]]


def log_frame(p: Proto, names=None):
    """取整段记录为 pandas 宽表：行 = 拍，列 = 监控项中文名，格 = 值，NaN = 该拍缺。

    这是记录数据的唯一取用形态。行在 LogHub.record 写入时就按拍对齐好了，
    所以 csv / 图 / calc 都直接吃它，不再有"打散成长表 → 再分桶重组"的中间层。
    实测（50 项 × 5000 帧 = 250k 样本）取这一步：旧 57.9 ms（物化 250k 个
    LogRow 再排序分桶）→ 新 2.2 ms（矩阵切片 + DataFrame）。注意这只是"取数"，
    落盘那 117 ms（to_csv 250k 个格子）新旧都要付，省不掉。

    names: None（本段有数据的全部项）/ 单个名字或 index / 混合列表。
    无 HTTP 路由——脚本取数据走 /api/log/print。
    """
    import pandas  # 延迟导入：与 matplotlib 同例，不导出就没人付这 368 ms

    idxs = None if names is None else _log_indices(p, names)  # 名字解析在锁外
    with p.api.log.lock:
        n = min(p.api.log.item_count, CONFIG.log_pages * CONFIG.log_page_size)
        t = p.api.log.time[:n].copy() if n else numpy.zeros(0, dtype=numpy.int64)
        mat = _log_matrix(p).copy() if n else numpy.zeros((0, 0))
        if idxs is None:
            idxs = _log_used_cols(p)
        # 本段列号 → index：col_by_index 是 index→列号，这里反查成升序列表
        index_by_col = [0] * len(p.api.log.col_by_index)
        for i, c in p.api.log.col_by_index.items():
            index_by_col[c] = i
    idxs = [c for c in idxs if c < len(index_by_col)]
    cols = [_name(p, CmdPost.MonitorColumn, index_by_col[c]) for c in idxs]
    if n == 0 or not cols:
        return pandas.DataFrame(numpy.zeros((0, len(cols))), columns=cols,
                            index=pandas.Index([], name="t_ms"))

    df = pandas.DataFrame(mat[:, idxs], columns=cols)
    df["_t"] = t
    # 行合并兜底：LogHub.record 只跟"上一行"比，同一拍的样本若到达顺序被打乱
    # （时间戳回退，或同一拍被拆成多帧且中间插进了别的拍），就会开成两行。
    # 这里按 t 排序后把相邻且相差 ≤ same_tick_ms 的行并成一行（两行的非空格子
    # 互相填充），使"同一拍 → 同一行"这个不变量与到达顺序无关。
    # 正常的单调流没有相邻近时刻行，这个分支整段跳过，不付 groupby 的开销。
    near = df["_t"].diff() <= CONFIG.same_tick_ms
    if near.any():
        df = df.sort_values("_t", kind="stable").reset_index(drop=True)
        g = df.groupby((df["_t"].diff() > CONFIG.same_tick_ms).cumsum(), sort=False)
        df, t = g.mean().drop(columns="_t"), g["_t"].min().to_numpy()
    else:
        t = df["_t"].to_numpy()
        df = df.drop(columns="_t")
    return df.set_index(pandas.Index(t, name="t_ms"))


def calc(p: Proto, expr: str, agg: str = "") -> dict:
    """对本段记录做表达式计算：输入项名做逐点算术，再聚合成一个标量。

    agg 必填，只支持 mean / sum。

    【 preferred path —— 写给未来的维护者（包括 AI）】
    复杂分析（派生量之外的滤波/分位/布尔过滤/ratio_ge 类指标/画图）一律
    print_log 落 csv 后 pandas 回读，不要给本函数加 agg、加语法、加数据出口：
    API 面是棘轮，加功能十行、删功能破裂契约，而每条"捷径"都会招募下一个补丁。
    本函数故意保持最小：无人也决策的一行断言（"这段均值 < 阈值吗"）用它，
    有人看数据的世界属于 csv + pandas。

    expr：只含监控项名（中文）+ 算术运算符，如 "左0电流 - 左1电流"、
          "(左0电流 + 左1电流 + 左2电流) / 3"
    agg ：mean / sum（必填；没有"逐点序列"选项——要原始点就 print_log 导 csv）

    逐点对齐不用操心：记录宽表的行就是"拍"，同一拍的各项已经在同一行上
    （LogHub.record 按 ± same_tick_ms 定行），所以这里直接在整列上做算术。
    某一拍缺项 → 该拍算出 NaN → 聚合时跳过，不整段报错。

    项的取值来源：有历史序列的（已登记 + 本段有样本）逐点参与运算；
    没有历史的（未登记的低速项）只有当前值，全程用这一个值，并在 missing 里标出。

    解析走 ast 白名单，不做 eval 任意代码。
    """
    ops = {
        ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul,
        ast.Div: op.truediv,
        ast.USub: op.neg, ast.UAdd: op.pos,
    }
    # agg 只保留 mean/sum：其余统计量（rms/std/max/min/abs_mean/count/median）
    # 在 pandas 里全是一行，堆在这里就是给 API 棘轮上挂钩。逐点序列也不给——
    # 数据出口只有 print_log 的 csv。
    aggs = {"mean", "sum"}

    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ValueError("表达式解析失败：%s"
                         "（以数字开头或含空格的监控项名写不进表达式）" % e)

    # 白名单校验：只允许 名称/数值常量/ops 表里的算术运算
    # 注意 ast.walk 连运算符（Add/Sub...）和上下文（Load）节点都会吐出来，
    # 这两类必须放行，否则任何带运算符的表达式都过不了校验。
    # 运算符只放行 ops 里真正实现的那几个：放行 ast.operator 基类会让 % // & 等
    # 混过校验，到 eval_node 才 KeyError —— 而这个 KeyError 会被路由当成"项不存在"
    # 回 404，语义全错。这里挡掉才是 400。
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Constant):
            # 常量只收数值：字符串/None/布尔放过去要到 eval_node 才炸，错误离现场太远
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError("表达式里只允许数值常量，实际给了 %r" % (node.value,))
        elif isinstance(node, (ast.BinOp, ast.UnaryOp, ast.Expression,
                               ast.expr_context, *ops)):
            continue
        else:
            raise ValueError("表达式只允许监控项名、数字和 + - * / 运算")
    if not names:
        raise ValueError("表达式里没有监控项")
    # agg 在这里就验：放到配点之后，一旦窗口内没点就会先报"没有可配对的有效点"，
    # 把 agg 拼错这件事盖掉（用户看到的是个不相干的错误）。
    if agg not in aggs:
        raise ValueError("不支持的聚合：%r（只支持 mean/sum；"
                         "要逐点序列或更复杂的统计，print_log 导 csv 回读）" % (agg,))
    for n in names:
        resolve_monitor(p, n)   # 不存在会抛 KeyError

    def _is_seq(v) -> bool:
        """是否逐点序列（pandas Series / numpy 数组），而不是一个标量。"""
        return isinstance(v, numpy.ndarray) or hasattr(v, "to_numpy")

    def as_real(v):
        """标量运算结果收口：inf
an 就地转 400，别留到 JSON 序列化时才炸。

        inf
        an 来自加减乘除溢出（1e300 * 1e300）。复数不在此挡。
        除零不在这里挡——那是数据问题（某一拍分母为 0），跳点比整体报错合适。
        Series 原样放过：它的逐点有限性由最后聚合后的 isfinite 统一收口，
        中间拍出现 inf（如分母为 0）应当跳点而不是整段报错。
        """
        if _is_seq(v):
            return v
        if not math.isfinite(v):
            raise ValueError("运算结果不是有限实数（检查过大的乘除与指数）")
        return v

    def eval_node(node, env):
        if isinstance(node, ast.Constant):
            return float(node.value)
        if isinstance(node, ast.Name):
            return env[node.id]
        if isinstance(node, ast.UnaryOp):
            return as_real(ops[type(node.op)](eval_node(node.operand, env)))
        if isinstance(node, ast.BinOp):
            try:
                v = ops[type(node.op)](eval_node(node.left, env),
                                       eval_node(node.right, env))
            except OverflowError:
                raise ValueError("运算结果溢出（幂运算底数或指数太大）")
            return as_real(v)
        raise ValueError("不支持的语法节点")

    # 宽表的行已经是"拍"，各项天然对齐，不需要再配对——
    # 旧实现在这里按 ± same_tick_ms 做双指针对齐，那是因为存储是分桶的、行要事后拼。
    df = log_frame(p)

    # 取各项：本段有序列的用整列，没有的用当前值
    seq, single, missing = {}, {}, {}
    for n in set(names):
        if n in df.columns:
            seq[n] = df[n]
        else:
            c = _table(p, CmdPost.MonitorColumn).get(resolve_monitor(p, n))
            if c is None or c.type is None or c.stamp is None:
                # 目录还没到 / 只有目录初值没推送过，不能当实测值参与运算
                missing[n] = "没有任何取值"
            else:
                single[n] = float(c.value)
                missing[n] = "无历史序列，全程用当前值"
    if missing and all(v.startswith("没有任何") for v in missing.values()):
        # 项在目录里、但一个值都没收到过 → 400"还没取值"，不是 404"不存在"。
        # 别抛 KeyError：路由把 KeyError 一律当 404，会让"没数据"伪装成"名字错了"。
        raise ValueError("监控项还没有任何取值：" + "、".join(missing))

    if not seq:
        # 全是单点项：算一次即可
        env = {n: single[n] for n in set(names) if n in single}
        # 混进一个"完全没值"的项时 env 会缺它，别让 eval_node 漏出裸 KeyError
        if not all(n in env for n in names):
            raise ValueError("监控项还没有任何取值："
                             + "、".join(n for n in names if n not in env))
        try:
            v = eval_node(tree.body, env)
        except ZeroDivisionError:
            raise ValueError("除零")
        return {"value": v, "n": 1, "missing": missing}

    # 逐点算：Series 之间按行对齐（index 相同），缺项的拍算出 NaN，聚合时自动跳过
    env = {}
    for n in set(names):
        env[n] = seq[n] if n in seq else single[n]
    res = eval_node(tree.body, env)

    if _is_seq(res):
        arr = numpy.asarray(res, dtype=float)
        # inf 是溢出/除零，是算错了，整段报错；NaN 是这一拍缺输入，跳过这一拍
        # （等价于旧实现"本拍缺项就跳过"）——两者不能混为一谈。
        if numpy.isinf(arr).any():
            raise ValueError("运算结果不是有限实数（检查过大的乘除与指数）")
        arr = arr[~numpy.isnan(arr)]
        if arr.size == 0:
            raise ValueError("没有可配对的有效点（窗口内无样本 / 各项未落在同一拍 /"
                             " 某项完全没有取值）")
        n, total = int(arr.size), float(arr.sum())
    else:
        n, total = 1, float(res)
    v = total / n if agg == "mean" else total
    if not math.isfinite(v):
        raise ValueError("运算结果不是有限实数（检查过大的乘除与指数）")
    return {"value": v, "n": n, "missing": missing}


def print_log(p: Proto, path: str | None = None, index_or_name=None,
              csv: bool = True, meta: bool = False, plot: bool = False,
              if_clear: bool = False) -> dict:
    """导出记录：csv / json 语义头 / png 三种产物按开关组合。

    合法组合恰好 5 种：csv、csv+meta、png、png+csv、png+csv+meta。
    meta 是 csv 的语义快照（单位/登记项/丢帧数/时间轴说明），脱离 csv 没意义，
    所以 meta=True 且 csv=False 直接抛 ValueError；三个开关全 False 同样拒绝。
    path 是**基名**，不带后缀：产物按 <基名>.csv / <基名>.meta.json / <基名>.png 派生。
    不传 path 则默认落 pytest/probe_data/log_<时间戳>（基名），只出 csv。

    index_or_name：只导出这几项（中文名或 index，可混）；None = 导出全部登记项。
    记录缓冲在 end_log 之后仍在（下次 start_log 才清），所以可以换组合反复导出。
    if_clear：导出成功后清空缓冲释放池。默认 False——清早了就没了，
    确认这段数据不再取用（通常是最后一种导出组合）才置 True。
    """
    if not (csv or plot):
        raise ValueError("至少要导出 csv 或 png")
    if meta and not csv:
        raise ValueError("json 语义头只能跟 csv 一起导出")

    # 默认落盘目录：config.json 的 pytest_dir，相对 backend/ 解析
    pytest_dir = Path(__file__).resolve().parent.parent / CONFIG.pytest_dir
    base = Path(path) if path else (
        pytest_dir / "probe_data" / f"log_{datetime.now():%Y%m%d_%H%M%S}"
    )
    if not base.is_absolute():
        # 相对路径一律归到 probe_data，不随后端进程的工作目录漂移
        base = pytest_dir / "probe_data" / base
    base.parent.mkdir(parents=True, exist_ok=True)

    df = log_frame(p, index_or_name)
    files: dict[str, str] = {}
    columns: list[str] = []
    missing: dict[str, int] = {}
    if csv:
        target = base.with_name(base.name + ".csv")
        columns, missing = _write_csv(target, df)
        files["csv"] = str(target)
    if meta:
        target = base.with_name(base.name + ".meta.json")
        _write_meta(p, target, df)
        files["meta"] = str(target)
    if plot:
        target = base.with_name(base.name + ".png")
        _write_plot(p, target, df)
        files["png"] = str(target)

    # 先取 dropped 再清：log.clear 会把计数归零，返回体里要报的是本段的数
    dropped = max(0, p.api.log.item_count - CONFIG.log_pages * CONFIG.log_page_size)
    if if_clear:
        p.api.log.clear()
    return {
        "path": str(base),
        "files": files,
        "samples": int(df.notna().to_numpy().sum()),
        "dropped": dropped,
        "columns": columns,
        "missing": missing,
    }


def _write_meta(p: Proto, target: Path, df) -> None:
    """CSV 的语义快照：每列单位/类型、本段登记全集、丢帧数、时间轴含义。

    数据本体只在 CSV 里，这里不重复存样本；samples 由 CSV 一数就有。
    枚举项在 CSV 里保持数值（码表下标），标签放这里：枚举码表 id 与 type 同段，
    _table(p, type) 就是 {值: 标签}，读的人不必再猜 0 代表哪个状态。
    """
    cols = []
    for name in df.columns:
        idx = _name_index(_table(p, CmdPost.MonitorColumn), name)
        c = _table(p, CmdPost.MonitorColumn).get(idx) if idx is not None else None
        type_ = c.type if c else None
        entry = {
            "index": -1 if idx is None else idx,
            "name": name,
            "unit": c.unit if c else "",
            "type": type_,
            "type_name": _type_name(type_),
        }
        if type_ is not None and CONFIG.enum_type_min <= type_ <= CONFIG.enum_type_max:
            entry["labels"] = {str(k): v for k, v in _table(p, type_).items()}
        elif type_ == ValueType.Color:
            entry["format"] = "0xRRGGBB"
        cols.append(entry)
    meta = {
        "created": datetime.now().isoformat(timespec="seconds"),
        "dropped": max(0, p.api.log.item_count - CONFIG.log_pages * CONFIG.log_page_size),
        "t_ms": "相对 start_log 零点的整数毫秒；每行一拍",
        "registered": [
            {"index": i, "name": _name(p, CmdPost.MonitorColumn, i)}
            for i in p.api.log.registered
        ],
        "columns": cols,
    }
    with open(target, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def _type_name(type_: int | None) -> str:
    """类型码 → 可读名：枚举段统一叫 enum，未知码给 0x 形式。"""
    if type_ is None:
        return "unknown"
    if CONFIG.enum_type_min <= type_ <= CONFIG.enum_type_max:
        return "enum"
    try:
        return ValueType(type_).name.lower()
    except ValueError:
        return f"0x{type_:02X}"


def _write_csv(target: Path, df) -> tuple[list[str], dict[str, int]]:
    """宽表 CSV：一列一项，行首 t_ms = 该拍的时刻。

    宽表而不是长表：导出给 AI/脚本按列算（比值、相关性、差分），长表每行重复
    中文名、行数与 token 都膨胀 N 倍，还得先 pivot 才能算。

    行就是"拍"，写入时已按 ± same_tick_ms 对齐好，所以这里只是把 DataFrame 落盘：
    某列这一拍缺样本 → 空单元格，计入 missing——空单元格的位置就是丢包位置
    （pandas 一样读成 NaN，但省 token）。

    返回 (列名, {列名: 空单元格数})。utf-8-sig 带 BOM，Excel 打开中文不乱码。
    """
    missing = {c: int(n) for c, n in df.isna().sum().items()}
    # %.10g：10 位有效数字能无损表示 uint32 上限（4294967295 恰好 10 位），
    # 整数值又不会拖出 ".0" 尾巴；再短会丢计数类监控项的精度。
    df.to_csv(target, encoding="utf-8-sig", na_rep="", float_format="%.10g")
    return list(df.columns), missing


def _write_plot(p: Proto, target: Path, df) -> None:
    """按监控项作图并导出图片，横轴为相对本段零点的秒。

    数值项按单位分泳道画折线、各自独立 y 轴：电压(0~12V)和电流(0~0.5A)共用
    一个 y 轴时，电流会被压成贴底的直线，看不出起伏；泳道共享 x 轴，便于对齐相位。
    枚举/Bool/颜色项不带坐标框，只留标尺级的标记（线宽按 pt 给，120dpi 下 1pt≈1.7px）：
      枚举 → 1px 横线按值上色；颜色不变的长段两端加 <>、段上方写名称，右侧横排色例
      Bool/OnOff → 0/1 阶梯线（高低差 2~3px），颜色不变的长段两端加 <>
      颜色 → 3px 色带 + 细黑边，断采处留空
    行高按英寸给、行距也按英寸插空行（gridspec 的 hspace 按平均行高算，
    标记泳道一薄就会被撑出几十像素的空当），数值间留 0.14in，数值与标记之间
    留 0.26in 放 x 刻度。
    matplotlib 延迟导入——不画图的后端无需安装它。
    """
    import matplotlib

    matplotlib.use("Agg")  # 后端无 GUI，必须用非交互后端
    import matplotlib.pyplot as plt
    import matplotlib.ticker as mticker
    from matplotlib.collections import LineCollection
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    # 监控项多是中文名，Windows 常见中文字体兜底，避免图例变成方块
    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False

    t = df.index.to_numpy() / 1000.0
    # 数值项按单位合并（保序：目录里先出现的单位在上）；状态/颜色项在下方各占一条标尺
    by_unit: dict[str, list[str]] = {}
    state_cols: list[tuple[str, dict[int, str]]] = []
    bool_cols: list[str] = []
    color_cols: list[str] = []
    for name in df.columns:
        item = _mon_item(p, name)
        type_ = item.type if item else None
        if type_ is not None and CONFIG.enum_type_min <= type_ <= CONFIG.enum_type_max:
            state_cols.append((name, {k: str(v) for k, v in _table(p, type_).items()}))
        elif type_ in (ValueType.Bool, ValueType.OnOff):
            bool_cols.append(name)
        elif type_ == ValueType.Color:
            color_cols.append(name)
        else:
            by_unit.setdefault((item.unit if item else "") or "值", []).append(name)
    # 行表：(类别, 名字, 载荷, 行高英寸)。gap 是占位空行，只用来撑开间距
    rows: list[tuple[str, str, object, float]] = []
    for i, (unit, cols) in enumerate(by_unit.items()):
        if i:
            rows.append(("gap", "", None, 0.14))
        rows.append(("unit", unit, cols, 1.5))
    marker = ([("state", name, labels, 0.19) for name, labels in state_cols]
              + [("bool", name, None, 0.09) for name in bool_cols]
              + [("color", name, None, 0.09) for name in color_cols])
    if marker:
        rows.append(("gap", "", None, 0.26 if by_unit else 0.0))
        for i, r in enumerate(marker):
            if i:
                rows.append(("gap", "", None, 0.05))
            rows.append(r)
    if not rows:
        rows = [("unit", "值", [], 1.5)]  # 空段：出一张空图，别让 savefig 报错
    # 枚举值 → 颜色：按码表键序取色，色条与右侧图例共用这一份映射
    palette = ["#4c78a8", "#f58518", "#54a24b", "#e45756",
               "#72b7b2", "#b279a2", "#eeca3b", "#9d755d"]
    color_of = {
        name: {v: palette[i % len(palette)] for i, v in enumerate(sorted(labels))}
        for name, labels in state_cols
    }
    fig, axes = plt.subplots(
        len(rows), 1, figsize=(12, sum(r[3] for r in rows) + 0.2),
        squeeze=False, sharex=True,
        gridspec_kw={"height_ratios": [r[3] for r in rows], "hspace": 0.0},
    )
    real: list = []  # 真正的泳道（gap 行不算），切分虚线和 x 轴都只碰这些
    cuts: set[float] = set()
    span = (t[-1] - t[0]) if len(t) else 0.0
    # 一像素对应多少秒：绘图区宽 11.2in × 120dpi ≈ 1350px。比它还窄的段照原样画会被
    # 抗锯齿冲成一片白（看起来像"没数据"），所以至少给 1px 宽——抖动段要看得见是"在跳"，
    # 而不是"缺采"
    px = span / 1350.0 if span > 0 else 0.0
    # 段宽门槛：窄于此的段不写字、不划边界虚线——抖动区只剩色条，不生成一堆线和字
    wide = 0.03 * span if span > 0 else 0.0
    last_unit_ax = None
    for ax, (kind, key, payload, _h) in zip(axes[:, 0], rows):
        if kind == "gap":
            ax.axis("off")
            continue
        real.append(ax)
        if kind == "unit":
            for c in payload:
                # 缺样本的拍是 NaN，matplotlib 会断线而不是连成直线——正是要的效果
                ax.plot(t, df[c].to_numpy(), linewidth=1, label=c)
            ax.set_ylabel(key)
            ax.grid(True, alpha=0.3)
            ax.legend(loc="upper right", fontsize=7, ncol=3)
            last_unit_ax = ax
            continue
        # 标记泳道：去框去刻度，只留标记本身
        ax.set_yticks([])
        ax.set_ylim(0, 1)
        ax.grid(False)
        ax.tick_params(axis="x", which="both", bottom=False, labelbottom=False)
        for spine in ax.spines.values():
            spine.set_visible(False)
        # 泳道很窄，竖排名字会互相压住；横排右对齐，让 tight_layout 去留边
        ax.set_ylabel(key, fontsize=6, rotation=0, ha="right", va="center", labelpad=4)
        if kind == "bool":
            # 单条 0/1 阶梯线（高低差 2~3px），稳定带两端加 <> 并在所有泳道上划虚线
            v = df[key].to_numpy()
            ax.set_ylim(-1.0, 2.0)
            ax.step(t, v, where="post", color="#3d6187", linewidth=0.7)
            # 阶梯线本身就看得出高低与切换点，不再叠箭头；稳定带只留两端虚线
            for a, b, _val in _value_runs(t, v)[0]:
                bb = b if b > a else a + max(span * 0.001, 0.001)
                if wide and bb - a > wide:
                    cuts.update((a, bb))
            continue
        runs = _value_runs(t, df[key].to_numpy())[0]
        if kind == "state":
            # 枚举：一条 1px 横线，按值上色；颜色稳定的长段才加 <> 与名称——
            # 抖动段就是一条花花绿绿的细线，不标不划，一眼能看出"这里在变"
            paint = color_of[key]
            seg = []
            colors = []
            ticks = []  # 比 1px 还短的段：横向糊成一片没意义，改画竖齿（"这里在跳"）
            for a, b, val in runs:
                bb = b if b > a else a + px
                color = paint.get(val, "0.65")
                if bb - a < 1.5 * px:
                    ticks.append(((a + bb) / 2, color))
                    continue
                seg.append([(a, 0.35), (bb, 0.35)])
                colors.append(color)
                if wide and bb - a > wide:
                    cuts.update((a, bb))
                    _stable_ends(ax, a, bb, 0.35, color, span)
                    ax.text((a + bb) / 2, 0.8, payload.get(val, str(val)),
                            ha="center", va="center", fontsize=6,
                            bbox={"facecolor": "white", "edgecolor": "none", "pad": 0.8})
            if seg:
                ax.add_collection(LineCollection(seg, colors=colors, linewidths=0.6))
            if ticks:
                # 竖齿保留每拍的颜色，密集时读作"噪声带"而不是某个新状态色
                ax.scatter([x for x, _ in ticks], [0.35] * len(ticks),
                           marker="|", s=9, c=[c for _, c in ticks],
                           linewidths=0.7, zorder=3)
            # 图例横排在泳道右侧空白：一行放完，不占图内空间也不撑高泳道
            handles = [Patch(facecolor=paint[v], edgecolor="none", label=payload[v])
                       for v in sorted(payload) if v in paint]
            if handles:
                ax.legend(handles=handles, loc="center left", bbox_to_anchor=(1.004, 0.5),
                          frameon=False, fontsize=5.5, handlelength=0.8, handleheight=0.6,
                          ncol=len(handles), borderaxespad=0.0, columnspacing=0.7,
                          handletextpad=0.35, borderpad=0.0)
            continue
        # 颜色：3px 色带，先画一条更粗的黑线当上下边，再压色线——1px 边框会把颜色吃光；
        # 断采处两条都不画，空白 + 两侧黑边收口，才不会把断口误认成白色数据
        groups: list[list[float]] = []
        for a, b, _val in runs:
            bb = b if b > a else a + max(span * 0.001, 0.001)
            if groups and a <= groups[-1][1] + 1e-12:
                groups[-1][1] = bb
            else:
                groups.append([a, bb])
        if groups:
            ax.add_collection(LineCollection([[(a, 0.5), (b, 0.5)] for a, b in groups],
                                             colors="black", linewidths=2.8))
        if runs:
            ax.add_collection(LineCollection(
                [[(a, 0.5), (b if b > a else a + max(span * 0.001, 0.001), 0.5)]
                 for a, b, _v in runs],
                colors=[f"#{val & 0xFFFFFF:06x}" for _a, _b, val in runs], linewidths=2.0))
    # x 轴刻度只挂在数值泳道的最下一条：夹在数值与标记之间，不用滑到底部对时间。
    # 不带轴名——单位就是秒，刻度数字已经说明一切，轴名只占一行高度
    if last_unit_ax is not None:
        # 标记泳道 set_xticks([]) 改的是 sharex 的共享轴，数值泳道也会一起没刻度，
        # 这里把定位器装回去，刻度只由数值泳道显示
        last_unit_ax.xaxis.set_major_locator(mticker.AutoLocator())
        last_unit_ax.tick_params(axis="x", labelbottom=True)
    elif real:
        real[-1].tick_params(axis="x", labelbottom=True)
    # 行高/行距都已经按英寸写死在 height_ratios 里，这里只定四边留白：
    # tight_layout 会按每个轴的刻度/标签重新分配高度，几十像素的标记泳道它排不下
    fig.subplots_adjust(left=0.06, right=0.995, top=0.995, bottom=0.02)
    # 切换线要"画全"：axes 里那段画在本层（压在曲线和文字下面，不糊标签），
    # 泳道之间的缝另用 figure 级线段补——负 zorder 才画在 axes 之前，
    # 否则正 zorder 会盖在坐标区上、把每段的标签割断。
    to_fig = fig.transFigure.inverted()
    for x in sorted(cuts):
        for ax in real:
            ax.axvline(x, color="0.45", linestyle="--", linewidth=0.7, alpha=0.65, zorder=1.2)
        xf = to_fig.transform(real[0].transData.transform((x, 0)))[0]
        for upper, lower in zip(real[:-1], real[1:]):
            fig.add_artist(Line2D(
                [xf, xf], [lower.get_position().y1, upper.get_position().y0],
                transform=fig.transFigure, color="0.45", linestyle="--",
                linewidth=0.7, alpha=0.65, zorder=-10))
    fig.savefig(target, dpi=120, bbox_inches="tight")
    plt.close(fig)


def _stable_ends(ax, a: float, b: float, y: float, color: str, span: float, size: float = 7.0) -> None:
    """稳定带两端：左端 <、右端 >，和上下贯穿的虚线一起圈出"这一段没变过"。

    用 annotate 而不是 marker：marker 是以中心点定位的，三角尖会偏出半个箭头宽，
    看起来没对齐虚线；annotate 的箭头尖正好落在 xy 上，与 a / b 严格重合。
    只画在稳定段上：抖动段每秒几十次切换，端点多到糊成一片，反而遮住颜色本身。
    """
    d = span * 0.004  # 只留够画箭头的一小段杆，杆与横线同色，看不出接缝
    ax.annotate("", xy=(a, y), xytext=(a + d, y),
                arrowprops={"arrowstyle": "-|>", "color": color, "linewidth": 0.6,
                            "mutation_scale": size, "shrinkA": 0, "shrinkB": 0},
                zorder=4)
    ax.annotate("", xy=(b, y), xytext=(b - d, y),
                arrowprops={"arrowstyle": "-|>", "color": color, "linewidth": 0.6,
                            "mutation_scale": size, "shrinkA": 0, "shrinkB": 0},
                zorder=4)


def _value_runs(t, values) -> tuple[list[tuple[float, float, int]], set[float]]:
    """取值序列 → ([(起, 止, 整数值)], 取值变化时刻集合)；缺样本（NaN）不成段。

    连续同一个值算一段；中间夹 NaN 就断开，恢复后另起一段——那段本来就没采到，
    不该被一条线连过去，也不该继承前一状态。枚举与颜色共用。
    """
    runs: list[tuple[float, float, int]] = []
    cuts: set[float] = set()
    n = len(values)
    i = 0
    while i < n:
        if numpy.isnan(values[i]):
            i += 1
            continue
        val = int(values[i])
        j = i + 1
        while j < n and not numpy.isnan(values[j]) and int(values[j]) == val:
            j += 1
        runs.append((t[i], t[j] if j < n else t[-1], val))
        if i > 0:
            cuts.add(float(t[i]))
        i = j
    return runs, cuts


def _mon_item(p: Proto, name: str) -> "Proto.Store.MonItem | None":
    """按名字取监控项（导出/作图用）；目录里没有这个名字返回 None。"""
    idx = _name_index(_table(p, CmdPost.MonitorColumn), name)
    return None if idx is None else _table(p, CmdPost.MonitorColumn).get(idx)

