r"""
FastAPI 入口：
  - WebSocket /ws      与 Vue3 上位机通信（下位机字节透传 + 前端帧段 0xE0~0xEF）
  - HTTP   /api/*      脚本友好接口（停车/目录/订阅/命令/日志）
  - WS 设备链路        由 TransportBridge 自己监听（config.json 的 ws_bind_port，现值 8889），
                       与上面的 HTTP/前端通道分开；debug/mock_ws_source.py 接这里

两条通道的分工要分清：
  · 下位机的原始字节只走 WS 二进制帧，前端 FrameParser 自己拆
    （0xE0~0xEF 段在传输层先截下来，不进 FrameParser）
  · Backend 自己的结论走 WS 二进制帧的前端帧段 0xE0~0xEF
    （E1 giveup / E2 曲线建议），不下发主控；连接状态由 WS 自身与 HTTP /api/status 判断
  · /api/* 是 HTTP，只给 Python 脚本用，前端不调

启动（先建虚拟环境并用它跑，见 README）：
  cd backend
  .\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
串口在 app/config.json 的 serial_port 里指定（空串 = 自动 Ping 探测）
"""

import asyncio
import logging
from contextlib import asynccontextmanager # 异步上下文管理器（自动收车收尾）
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware # CORS 中间件（允许跨域）
from pydantic import BaseModel, Field

from .config import CONFIG
from .transport_bridge import TransportBridge
from .protocol import CmdGet, CmdPost, CmdType, Proto
from . import service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
)
logger = logging.getLogger("vex.main")

# 三条链路（串口 / UDP / WS）并行发现，各自登记成独立设备，没有选中者。
# 前端 /ws?device= 与 HTTP ?device= 都显式指定目标；监听地址与串口参数都在 config.json。
# bridge 是模块级单例：持有 protos 注册表与各链路会话，路由经它按 device 取 Proto。
bridge = TransportBridge(port=CONFIG.serial_port or None, baud=CONFIG.serial_baud)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时注入事件循环并拉起常驻发现器，关闭时收尾。"""
    # 链路线程用 run_coroutine_threadsafe 把 WS 发送投回事件循环；须在 connect 前注入。
    bridge.set_loop(asyncio.get_running_loop())
    transport_label = "serial + udp@%s:%d + ws@%s:%d" % (
        CONFIG.udp_bind_host, CONFIG.udp_bind_port,
        CONFIG.ws_bind_host, CONFIG.ws_bind_port,
    )
    logger.info("启动 bridge（后端自主发现并连接下位机）, transport=%s port=%s",
                transport_label, CONFIG.serial_port or "自动探测")
    bridge.connect()
    try:
        yield
    finally:
        bridge.disconnect()


app = FastAPI(title="VEX Backend", version="0.2.0", lifespan=lifespan)
# CORS 全开：前端可能跑在 vite dev server（不同端口）上，
# 本项目只监听 127.0.0.1 且是本机调试工具，不做更细的限制
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _proto_or_404(device: str | None) -> Proto:
    """HTTP 取目标设备的统一入口：缺 ?device= → 400，未知设备 → 404。"""
    if not device:
        raise HTTPException(400, "缺少 ?device=")
    try:
        return bridge.proto_for(device)
    except KeyError:
        raise HTTPException(404, f"未知设备 {device}")


def require_write(request: Request, device: str | None = Query(None)) -> Proto:
    """写路径准入依赖：X-Script-Session 必须是目标设备的有效写权会话。

    保护范围由路由自己声明（Depends 挂在签名上），不靠外部路径清单；
    判断逻辑在 Proto.API，这里只做 HTTP 异常转换。
    """
    proto = _proto_or_404(device)
    try:
        proto.api.require(request.headers.get("x-script-session"))
    except PermissionError as e:
        raise HTTPException(409, str(e))
    return proto


# ---------- WebSocket（Vue3 上位机）----------
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    """WS 端点：按设备 id 绑定该设备的 Proto；id 只能来自 /api/status。"""
    await bridge.proto_for(ws.query_params["device"]).frontend.attach(ws)

# ---------- 设备管理 ----------
@app.delete("/api/devices/{proto_id}")
def api_delete_device(proto_id: str):
    """手动删除一台残留的死设备（含缓存与链路会话）；不存在返回 404。"""
    if not bridge.remove_proto(proto_id):
        raise HTTPException(404, f"未知设备 {proto_id}")
    return {}


# ---------- HTTP 脚本 API ----------
class SubBody(BaseModel):
    """/api/sub 请求体：订阅/退订一个监控项（push 档位 / log 登记可叠加）。"""
    # index_or_name 用 Any：HTTP 传进来的可能是 5 / "5" / "左0转速" 三种形态，
    # 具体分发在 service.resolve_monitor 里用 isinstance 做
    index_or_name: Any
    kind: str = "both"         # push | log | both
    on: bool = True            # False = 退订 / 取消登记
    fast: bool | None = None   # None 时跟随 on（订阅即高速，退订即关）


class ChartSuggestBody(BaseModel):
    """/api/chart/suggest 请求体：脚本推荐的一套曲线配置（最多 4 组、每组最多 4 项）。

    groups[i] = 第 i 个通道的追踪项（中文名或 index 均可）；空组表示该通道清空。
    前端整份覆盖应用：给了几组就改几个通道，其余通道一并清空。
    """
    groups: list[list[Any]]
    note: str = ""    # 一句话说明（"这档建议看电流"之类），显示在建议条上
    source: str = ""  # 来源标识（BackendLink 自动填自己的脚本 token）


class CmdBody(BaseModel):
    """/api/cmd 请求体：下发一条动作命令（按命令目录的字段顺序给参数）。"""
    index_or_name: Any
    # 参数按命令目录里的顺序给，个数必须完全一致（Proto.cmd 会严格校验）
    args: list[Any] = Field(default_factory=list)  # 默认空，用于无参命令（如停车）


class TunableBody(BaseModel):
    """/api/tunable 请求体：写一个调参项的值。"""
    index_or_name: Any
    value: Any


class KeyBody(BaseModel):
    """/api/key 请求体：给按键目录里的一项发一条虚拟按键事件。"""
    index_or_name: Any
    state: int  # 1=按下 0=抬起


class ScriptRequest(BaseModel):
    """/api/script/{claim,release,renew} 请求体：认领 / 归还 / 续期写权会话。"""
    expected_s: float = 180.0   # 预估总时长；到期 ×1.2 自动退权（claim/续期时刻起算）
    session: str | None = None  # release/renew 时带服务端发的 uuid


class PrintLogBody(BaseModel):
    """/api/log/print 请求体：导出基名 + 要导出的项 + 产物开关。

    path：None=默认落后端 pytest/probe_data/log_<时间戳>（基名，不带后缀）。
          产物按 <基名>.csv / <基名>.meta.json / <基名>.png 派生。
    names：只导出这几项（中文名或 index，可混）；None=全部已登记项。
          记录缓冲 end_log 后仍在（下次 start_log 才清），可换组合反复导出。
    csv/meta/plot：默认只出 csv；meta 是 csv 的语义快照，必须跟 csv 一起。
    if_clear：导出成功后清空记录缓冲；默认 False，确认不再取用才置 True。
    """
    path: str | None = None
    names: list[Any] | None = None
    csv: bool = True
    meta: bool = False
    plot: bool = False
    if_clear: bool = False


@app.get("/api/status")
def api_status():
    """所有设备及其链路状态：前端设备列表与健康检查的唯一入口。"""
    return {"devices": [
        {
            "id": pid,
            "name": p.store.device_name,
            "status": p.life.status.name,
            "connected": bridge.connected_of(pid),
            "transport": bridge.link_of(pid),
            "peer": bridge.peer_of(pid),
        }
        for pid, p in bridge.protos.items()
    ]}


@app.get("/api/status/{proto_id}")
def api_status_device(proto_id: str):
    """单设备运行态：链路连接 + 脚本控制信号。"""
    p = _proto_or_404(proto_id)
    return {
        "status": p.life.status.name,
        "connected": p.link_ready(),
        "transport": p.bridge.link_of(p.proto_id),
        "device_name": p.store.device_name,
        "abort": p.abort_event.is_set(),
    }


@app.get("/api/status/{proto_id}/columns")
def api_status_device_columns(proto_id: str):
    """单设备全部目录表（含枚举码表）的完整性。"""
    p = _proto_or_404(proto_id)
    column = {}
    for table_id, data in p.store.columns.items():
        received = len(p.store.by_type[CmdType.Action]) if table_id == CmdPost.CMDColumn else len(data.table)
        if table_id == CmdPost.MonitorColumn:
            received = sum(1 for c in data.table.values() if c.type is not None)
        expected = data.expected_count
        column[table_id] = [
            expected is not None and received == expected,
            f"{received}/{expected if expected is not None else '?'}",
        ]
    stop_cmd = next(
        (cmd for cmd in p.store.by_type[CmdType.Action] if p.store[cmd].type is CmdType.Stop),
        None,
    )
    monitor = p.store.columns.get(CmdPost.MonitorColumn)
    tunable = p.store.columns.get(CmdPost.TunableColumn)
    return {
        "column": column,
        "monitor_count": sum(1 for c in monitor.table.values() if c.type is not None) if monitor else 0,
        "tunable_count": len(tunable.table) if tunable else 0,
        "cmd_count": len(p.store.by_type[CmdType.Action]),
        "stop_cmd": stop_cmd,
    }


@app.get("/api/status/{proto_id}/log")
def api_status_device_log(proto_id: str):
    """单设备记录器状态：登记项、开关、样本数、丢弃数。"""
    p = _proto_or_404(proto_id)
    with p.api.log.lock:
        total = CONFIG.log_pages * CONFIG.log_page_size
        return {
            "log_registered": sorted(p.api.log.registered),
            "recording": p.api.log.recording,
            "log_frames": min(p.api.log.item_count, total),
            "log_dropped": max(0, p.api.log.item_count - total),
        }


@app.post("/api/columns/refresh")
def api_columns_refresh(device: str | None = Query(None)):
    """清空目录缓存并重新向 V5 拉四张表（表结构变更或怀疑缓存过期时用）。"""
    _proto_or_404(device).refresh_tables()
    return {}


@app.post("/api/sub/clear_script")
def api_clear_script_subs(p: Proto = Depends(require_write)):
    """脚本结束时调用：去掉 script 侧订阅意图，不影响各 前端 客户端。"""
    p.clear_script_intents()
    return {}


@app.get("/api/ports")
def api_ports():
    """枚举本机串口设备列表（PortInfo：device/description/vid/pid/serial_number）。"""
    return bridge.list_ports()


@app.get("/api/column")
def api_column(device: str | None = Query(None), table_kind: str = Query("monitor", alias="type")):
    """拉一张整表。

    table_kind: monitor(实参表) | tunable(调参表) | cmd(命令表) | key(按键表)，默认 monitor
    返回: 列表，位置 i 对应 index=base+i（cmd 的 base=0x80）；缺项放 null；未知 type → 400
    """
    try:
        rows = service.get_column(_proto_or_404(device), table_kind)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if table_kind.lower() in ("monitor", "mon"):
        # MonItem 带订阅意图，只暴露协议字段；目录没到的项按空位返回
        return [
            None if r is None or r.type is None else
            {"type": r.type, "tag": r.tag, "name": r.name, "unit": r.unit, "value": r.value}
            for r in rows
        ]
    if table_kind.lower() in ("key", "keys"):
        return [None if r is None else r.name for r in rows]
    if table_kind.lower() in ("cmd", "command", "commands"):
        # cmd 列就地压成 HTTP 目录项：name + 原始 tag + 参数字段表；CmdItem 本体不出 Proto
        return [
            None if r is None else {"name": r.name, "tag": r.tag, "fields": r.fields}
            for r in rows
        ]
    return rows


@app.post("/api/sub")
def api_sub(body: SubBody, p: Proto = Depends(require_write)):
    """订阅/退订一个监控项。

    body: SubBody（index_or_name + kind=push/log/both + on + fast）
    返回: {index, name, push, log}；index_or_name 不存在 → 404
    """
    try:
        return service.sub(p, body.index_or_name, body.kind, on=body.on, fast=body.fast)
    except KeyError as e:
        raise HTTPException(404, str(e))


@app.post("/api/chart/suggest")
def api_chart_suggest(body: ChartSuggestBody, device: str | None = Query(None)) -> dict:
    """脚本推荐一套曲线配置：广播给所有上位机，桌面端左下角弹条（5s 内可应用/忽略）。

    body: ChartSuggestBody（groups + note + source）
    返回: {"id": 建议号}
    越界 → 400；名字不在监控目录 → 404

    不纳入脚本写权互斥：它不改车的行为，只是给操作者递个建议；纯分析脚本（不 claim
    写权）也该能推。防骚扰靠 source 显示在建议条上，能溯源是谁弹的。
    """
    try:
        return service.suggest_chart(_proto_or_404(device), body.groups, note=body.note, source=body.source)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/stop")
def api_stop(device: str | None = Query(None)):
    """紧急停车：清脚本队列 + 置 abort + 最高优先级发停车帧，入队即返回。

    断线时动作帧在入队处就被丢弃，本次只置本地 abort；断线后固件自己会停机，
    队列里的旧帧一律不重发。
    """
    return service.emergency_stop(_proto_or_404(device))


@app.post("/api/abort/clear")
def api_abort_clear(p: Proto = Depends(require_write)):
    """清掉中止旗标：停车后要再跑脚本前必须调，否则 cmd() 直接报 409。"""
    service.clear_abort(p)
    return {}


@app.post("/api/script/claim")
def api_script_claim(body: ScriptRequest, device: str | None = Query(None)) -> dict:
    """领写权：服务端发会话 uuid，预期时长到期 ×1.2 自动退权。

    第二个脚本在 connect 阶段就被挡回去（不会跑一半才发现命令发不出去）。
    返回: {"session": uuid}；被别人占着 → 409
    """
    try:
        session = _proto_or_404(device).api.claim(body.expected_s)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"session": session}


@app.post("/api/script/release")
def api_script_release(body: ScriptRequest, device: str | None = Query(None)):
    """还写权（脚本收尾时调）。不是自己的会话就静默无事。"""
    _proto_or_404(device).api.release(body.session)
    return {}


@app.post("/api/script/renew")
def api_script_renew(body: ScriptRequest, device: str | None = Query(None)) -> dict:
    """续写权：跑得比预估久的脚本在到期前调这里，到期时刻从此刻再推 expected_s × 1.2。

    只认当前持有者；已过期就是终局（要重新 claim，不能拿旧 uuid 复活）。
    `script_api.BackendLink` 有后台线程按 expected_s 自动续，脚本一般不用手调。
    """
    try:
        _proto_or_404(device).api.renew(body.session, body.expected_s)
    except PermissionError as e:
        raise HTTPException(409, str(e))
    return {}


@app.post("/api/cmd")
def api_cmd(body: CmdBody, p: Proto = Depends(require_write)):
    """下发动作命令（脚本主力写接口）。

    body: CmdBody（index_or_name + args，参数个数须与命令目录一致）
    返回: {}；名字不存在 → 404；abort 中 → 409；参数个数/范围不符 → 400
    """
    try:
        service.cmd(p, body.index_or_name, *body.args)
        return {}
    except KeyError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        # 409 = abort 中（上位机按了停车），脚本要先 clear_abort 才能继续
        raise HTTPException(409, str(e))
    except ValueError as e:
        # 400 = 参数个数不符 或 越界。照着报错改，别绕过校验
        raise HTTPException(400, str(e))


@app.post("/api/key")
def api_key(body: KeyBody, p: Proto = Depends(require_write)):
    """虚拟按键：给按键目录里的一项发一条下行 0x03 事件。

    body: KeyBody（index_or_name + state=1按下/0抬起）
    返回: {}；按键不存在 → 404；state 非 0/1 → 400；abort 中 → 409
    说明: state 是目标电平（1=按下/0=抬起），只有跳变算一次事件，同电平重发按幂等忽略；
          与 cmd 同等待遇登记回执，固件不回 Response 时按 0.1s 超时原帧重发。
    """
    try:
        service.key_event(p, body.index_or_name, body.state)
        return {}
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.post("/api/tunable")
def api_tunable(body: TunableBody, p: Proto = Depends(require_write)):
    """写一个调参项的值。

    body: TunableBody（index_or_name + value）
    返回: {}；名字不存在 → 404；值类型不符 → 400；abort 中 → 409
    """
    try:
        service.set_tunable_value(p, body.index_or_name, body.value)
        return {}
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.post("/api/log/start")
def api_log_start(p: Proto = Depends(require_write)):
    """开始一段记录：清上一段缓冲并以此刻为本段零点。

    返回: {}；一个已登记项都没有 → 400
    """
    try:
        p.api.log.start()
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {}


@app.post("/api/log/end")
def api_log_end(p: Proto = Depends(require_write)):
    """结束记录：停止收样本。落盘帧数与丢弃数走 /api/log 状态查询。"""
    p.api.log.end()


@app.post("/api/log/print")
def api_log_print(request: Request, body: PrintLogBody = PrintLogBody(),
                  device: str | None = Query(None)):
    """把本段记录导出到后端机器（产物由 csv/meta/plot 三个开关组合）。

    body: PrintLogBody（path + names + 三个开关）
    返回: {path, files, samples, dropped, columns, missing}
    纯导出是读操作；只有 if_clear=True 会清缓冲，那一刻才要求写权。
    """
    p = _proto_or_404(device)
    if body.if_clear:
        try:
            p.api.require(request.headers.get("x-script-session"))
        except PermissionError as e:
            raise HTTPException(409, str(e))
    return service.print_log(
        p, body.path, body.names, body.csv, body.meta, body.plot, body.if_clear)


class CalcBody(BaseModel):
    """/api/log/calc 请求体：对已记录的项做表达式计算。

    expr 只含监控项名 + 算术运算符；agg 必填且只支持 mean/sum。
    复杂分析（滤波/分位/布尔过滤/派生指标）请 print_log 导 csv 后 pandas 回读。
    """
    expr: str
    agg: str = ""


@app.post("/api/log/calc")
def api_log_calc(body: CalcBody, device: str | None = Query(None)) -> dict:
    """对本段记录做表达式计算并聚合成标量，如 "左0电流 - 左1电流" + agg="mean"。

    agg 只支持 mean/sum；要逐点序列或更复杂的统计，用 /api/log/print 导 csv 回读。
    """
    try:
        return service.calc(_proto_or_404(device), body.expr, body.agg)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/value")
def api_value(
    device: str | None = Query(None),
    index_or_name: list[Any] = Query(default=[]),
    missing_ok: bool = False,
):
    """读当前值（看门狗用）：?index_or_name=x 单项；多个就重复传参一次取多项。
    每项返回 index/name/value/unit/lag_ms。看门狗主判 lag_ms（落后最新
    监控帧 >300ms 或 None 即旧，对传输延迟免疫）。
    missing_ok=true 时跳过还没有数据的项，不整批 404（批量轮询用）。"""
    if not index_or_name:
        raise HTTPException(400, "用法：/api/value?index_or_name=x&index_or_name=y")
    try:
        return service.read_items(_proto_or_404(device), index_or_name, missing_ok=missing_ok)
    except KeyError as e:
        raise HTTPException(404, str(e))


@app.get("/api/values")
def api_values(device: str | None = Query(None)):
    """当前监控值快照（未订阅的项停推后保持最后收到的值）。

    ⚠️ 这里给的是"缓存里的最新值"，不保证新鲜——已经停推的项会一直留着旧值。
    要判新鲜度请用 /api/value，它带 lag_ms（主判据）。
    """
    out = []
    monitor = _proto_or_404(device).store.columns.get(CmdPost.MonitorColumn)
    if monitor is None:
        return out                 # 目录还没到
    # list() 快照：本路由在线程池里跑，rx 线程 100Hz 整体替换目录项的 value（R1）
    for idx, c in list(monitor.table.items()):
        if c.type is None:
            continue           # 目录还没到，没名字/单位可报
        out.append({
            "index": idx,
            "name": c.name,
            "value": c.value,
            "unit": c.unit,
        })
    return out
