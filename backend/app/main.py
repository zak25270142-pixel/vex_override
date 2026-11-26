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
    （E0 连接状态 / E1 giveup / E2 曲线建议），不下发主控
  · /api/* 是 HTTP，只给 Python 脚本用，前端不调

启动（先建虚拟环境并用它跑，见 README）：
  cd backend
  .\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
串口在 app/config.json 的 serial_port 里指定（空串 = 自动 Ping 探测）
"""

import logging 
import os
from contextlib import asynccontextmanager # 异步上下文管理器（自动收车收尾）
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware # CORS 中间件（允许跨域）
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field 

from .config import CONFIG
from .transport_bridge import TransportBridge
from .protocol import CmdGet, CmdType, Proto

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
)
logger = logging.getLogger("vex.main")

# 环境变量都只在启动时读一次，运行中改无效；串口名与识别依据在 config.json
V5_BAUD = int(os.environ.get("V5_BAUD", "115200"))  # CDC 虚拟口，波特率仅占位（USB 全速跑）
# 传输链路固定为“三探测”：串口 + WiFi(UDP) + WS 同时探测，谁先完成 Ping/Pong
# 握手就用谁（纯先到先得）。两端都在线时结果可预测地偏向串口（串口探测快得多），
# 刻意接受；选中者失联则回到三探测，其余链路可接管，不需要重启后端。
# 没有 mode 开关：真车与调试假设备走同一套选路，区别只在于有没有进程去连 WS 端口。
# 单 client 约束不变：任意时刻只有【选中者】的字节喂给 active_proto，其状态是单份。
# UDP / WS 的监听地址在 config.json（udp_bind_* / ws_bind_*），与串口名同一处。

# bridge 是模块级顶层实例：持有 protos 字典，单设备阶段只有一台。
# 所有路由经 bridge.active_proto 取当前设备的协议会话。

bridge = TransportBridge(port=CONFIG.serial_port or None, baud=V5_BAUD)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时注入事件循环并拉起常驻发现器，关闭时收尾。"""
    # 链路线程用 run_coroutine_threadsafe 把 WS 发送投回事件循环；须在 connect 前注入。
    bridge.set_loop(asyncio_get_loop())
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


def asyncio_get_loop():
    """取当前正在运行的事件循环（只能在 async 上下文里调，所以放在 lifespan 内）。"""
    import asyncio

    return asyncio.get_running_loop()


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

# ---------- 脚本写路径互斥 ----------
# 一次只允许一个脚本写。受保护的是"会改变车的行为或改写权本身"的接口；
# 读取类（status/column/value/print/calc）不拦——看一眼数据不会打架。
# 前端只经 WS 收发协议帧、HTTP 只做读取与设备清单，脚本写权不受影响。
_GUARDED_WRITE_PATHS = frozenset({
    "/api/sub",                # 改订阅意图 + 登记记录
    "/api/sub/clear_script",
    "/api/cmd",                # 下发动作命令
    "/api/key",                # 下发虚拟按键事件（和动作命令一样会改变设备行为）
    "/api/tunable",            # 写调参项
    "/api/log/start",          # 开/收段（缓冲属于持有者）
    "/api/log/end",
    "/api/abort/clear",        # ← 原来的洞：谁都能解别人的停车
})


@app.middleware("http")
async def script_exclusive(request: Request, call_next):
    """写路径准入：X-Script-Token 必须是当前写权持有者，否则 409。

    为什么用中间件而不是逐个路由加依赖：受保护的面要能一眼看全（就是上面那个集合），
    而且不用给七个路由签名都塞一个参数。
    """
    if request.url.path in _GUARDED_WRITE_PATHS:
        try:
            bridge.active_proto.require_script(request.headers.get("x-script-token"))
        except PermissionError as e:
            logger.warning("写路径被拒 %s: %s", request.url.path, e)
            return JSONResponse(status_code=409, content={"detail": str(e)})
    return await call_next(request)


# ---------- WebSocket（Vue3 上位机）----------


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    """WS 端点：按设备 id 绑定该设备的 Proto；id 只能来自 /api/status。"""
    await bridge.proto_for(ws.query_params["device"]).attach_frontend(ws)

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
    # 具体分发在 bridge.active_proto.resolve_monitor 里用 isinstance 做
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


class ScriptClaimBody(BaseModel):
    """/api/script/claim 与 /api/script/release 请求体：认领/归还脚本写权。"""
    token: str            # 脚本进程唯一标识（BackendLink 自动生成 uuid）


class PrintLogBody(BaseModel):
    """/api/log/print 请求体：导出基名 + 要导出的项 + 产物开关。

    path：None=默认落后端 pytest/probe_data/log_<时间戳>（基名，不带后缀）。
          产物按 <基名>.csv / <基名>.meta.json / <基名>.png 派生。
    names：只导出这几项（中文名或 index，可混）；None=全部已登记项。
          记录缓冲 end_log 后仍在（下次 start_log 才清），可换组合反复导出。
    csv/meta/plot：默认只出 csv；meta 是 csv 的语义快照，必须跟 csv 一起。
    """
    path: str | None = None
    names: list[Any] | None = None
    csv: bool = True
    meta: bool = False
    plot: bool = False


def _device_body(proto_id: str, p: Proto) -> dict:
    """设备列表项：身份 + 链路状态。"""
    return {
        "id": proto_id,
        "name": p.device_name,
        "status": p.status.name,
        "connected": bridge.connected_of(proto_id),
        "transport": bridge.link_of(proto_id),
        "peer": bridge.peer_of(proto_id),
    }


def _status_body(p: Proto) -> dict:
    """单设备运行态：链路连接 + 脚本控制信号。"""
    return {
        "status": p.status.name,
        "connected": p.link_ready(),
        "transport": p.bridge.link_of(p.proto_id),
        "device_name": p.device_name,
        "abort": p.abort_event.is_set(),
    }


def _columns_body(p: Proto) -> dict:
    """四张目录表的完整性：{命令字: [complete, "received/expected"]} + 计数。"""
    column = {}
    for cmd in sorted(p.cmd_table.by_type[CmdType.Column]):
        table = p.cmd_table[cmd].item.table
        expected = p.cmd_table[cmd].item.expected_count
        if cmd == CmdGet.RequestMonitor:
            received = sum(1 for c in table.values() if c.item is not None)
        elif cmd == CmdGet.RequestCommand:
            received = len(p.cmd_table.by_type[CmdType.Action])
        else:
            received = len(table)
        column[cmd] = [
            expected is not None and received == expected,
            f"{received}/{expected if expected is not None else '?'}",
        ]
    stop_cmd = next(
        (cmd for cmd in p.cmd_table.by_type[CmdType.Action] if p.cmd_table[cmd].type is CmdType.Stop),
        None,
    )
    return {
        "column": column,
        "monitor_count": sum(1 for c in p.cmd_table[CmdGet.RequestMonitor].item.table.values() if c.item),
        "tunable_count": len(p.cmd_table[CmdGet.RequestTunable].item.table),
        "cmd_count": len(p.cmd_table.by_type[CmdType.Action]),
        "stop_cmd": stop_cmd,
    }


def _log_body(p: Proto) -> dict:
    """记录器状态：登记项、开关、样本数、丢弃数。"""
    with p.log.lock:
        samples, dropped = p.log.samples(), p.log.dropped
    return {
        "log_reg": sorted(p.log.reg),
        "logging": p.log.logging,
        "log_samples": samples,
        "log_dropped": dropped,
    }


@app.get("/api/status")
def api_status():
    """所有设备及其链路状态：前端设备列表与健康检查的唯一入口。"""
    return {"devices": [_device_body(pid, p) for pid, p in bridge.protos.items()]}


@app.get("/api/status/active")
def api_status_active():
    """当前脚本设备（active_proto）的运行态：脚本的 connected / abort 看这里。"""
    return _status_body(bridge.active_proto)


@app.get("/api/status/active/columns")
def api_status_active_columns():
    """当前脚本设备的四张目录表完整性。"""
    return _columns_body(bridge.active_proto)


def _proto_or_404(proto_id: str):
    try:
        return bridge.proto_for(proto_id)
    except KeyError:
        raise HTTPException(404, f"未知设备 {proto_id}")


@app.get("/api/status/{proto_id}")
def api_status_device(proto_id: str):
    """单设备运行态：链路连接 + 脚本控制信号。"""
    return _status_body(_proto_or_404(proto_id))


@app.get("/api/status/{proto_id}/columns")
def api_status_device_columns(proto_id: str):
    """单设备四张目录表的完整性。"""
    return _columns_body(_proto_or_404(proto_id))


@app.get("/api/status/{proto_id}/log")
def api_status_device_log(proto_id: str):
    """单设备记录器状态：登记项、开关、样本数、丢弃数。"""
    return _log_body(_proto_or_404(proto_id))


@app.post("/api/columns/refresh")
def api_columns_refresh():
    """清空目录缓存并重新向 V5 拉四张表（表结构变更或怀疑缓存过期时用）。"""
    bridge.active_proto.refresh_tables()
    return {}


@app.post("/api/sub/clear_script")
def api_clear_script_subs():
    """脚本结束时调用：去掉 script 侧订阅意图，不影响各 前端 客户端。"""
    bridge.active_proto.clear_script_intents()
    return {}


@app.get("/api/ports")
def api_ports():
    """枚举本机串口设备列表（PortInfo：device/description/vid/pid/serial_number）。"""
    return bridge.list_ports()


@app.get("/api/column")
def api_column(table_kind: str = Query("monitor", alias="type")):
    """拉一张整表。

    table_kind: monitor(实参表) | tunable(调参表) | cmd(命令表) | key(按键表)，默认 monitor
    返回: 列表，位置 i 对应 index=base+i（cmd 的 base=0x80）；缺项放 null；未知 type → 400
    """
    try:
        rows = bridge.active_proto.get_column(table_kind)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if table_kind.lower() in ("cmd", "command", "commands"):
        # cmd 列就地压成 HTTP 目录项：name + 原始 tag + 参数字段表；Data 本体不出 Proto
        return [
            None if r is None else {"name": r.name, "tag": r.item.tag, "fields": r.item.fields}
            for r in rows
        ]
    return rows


@app.post("/api/sub")
def api_sub(body: SubBody):
    """订阅/退订一个监控项。

    body: SubBody（index_or_name + kind=push/log/both + on + fast）
    返回: {index, name, push, log}；index_or_name 不存在 → 404
    """
    try:
        return bridge.active_proto.sub(body.index_or_name, body.kind, on=body.on, fast=body.fast)
    except KeyError as e:
        raise HTTPException(404, str(e))


@app.post("/api/chart/suggest")
def api_chart_suggest(body: ChartSuggestBody) -> dict:
    """脚本推荐一套曲线配置：广播给所有上位机，桌面端左下角弹条（5s 内可应用/忽略）。

    body: ChartSuggestBody（groups + note + source）
    返回: {"id": 建议号}
    越界 → 400；名字不在监控目录 → 404

    不纳入脚本写权互斥：它不改车的行为，只是给操作者递个建议；纯分析脚本（不 claim
    写权）也该能推。防骚扰靠 source 显示在建议条上，能溯源是谁弹的。
    """
    try:
        return bridge.active_proto.suggest_chart(body.groups, note=body.note, source=body.source)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/stop")
def api_stop():
    """紧急停车：清脚本队列 + 置 abort + 最高优先级发停车帧，入队即返回。

    断线时动作帧在入队处就被丢弃，本次只置本地 abort；断线后固件自己会停机，
    队列里的旧帧一律不重发。
    """
    return bridge.active_proto.emergency_stop()


@app.post("/api/abort/clear")
def api_abort_clear():
    """清掉中止旗标：停车后要再跑脚本前必须调，否则 cmd() 直接报 409。"""
    bridge.active_proto.clear_abort()
    return {}


@app.post("/api/script/claim")
def api_script_claim(body: ScriptClaimBody):
    """领脚本写权：一次只有一个脚本握得住，第二个在 connect 阶段就被挡回去。

    abort 闩锁是全局的、没有所有者，两个脚本同时在跑时晚来的那个会把早来脚本
    刚吃到的停车解掉（后者以为自己被停了，实际又开始发命令）。所以与其修 clear_abort，
    不如先把第二个脚本挡在门外——这里就是那道门。

    写权归先占者，直到它自己 release，或被停车中止时释放。
    返回: {}；被别人占着 → 409
    """
    try:
        bridge.active_proto.claim_script(body.token)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {}


@app.post("/api/script/release")
def api_script_release(body: ScriptClaimBody):
    """还写权（脚本收尾时调）。不是自己的就静默无事——这里不需要用报错提醒谁。"""
    bridge.active_proto.release_script(body.token)
    return {}


@app.post("/api/cmd")
def api_cmd(body: CmdBody):
    """下发动作命令（脚本主力写接口）。

    body: CmdBody（index_or_name + args，参数个数须与命令目录一致）
    返回: {}；名字不存在 → 404；abort 中 → 409；参数个数/范围不符 → 400
    """
    try:
        bridge.active_proto.cmd(body.index_or_name, *body.args)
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
def api_key(body: KeyBody):
    """虚拟按键：给按键目录里的一项发一条下行 0x05 事件。

    body: KeyBody（index_or_name + state=1按下/0抬起）
    返回: {}；按键不存在 → 404；state 非 0/1 → 400；abort 中 → 409
    说明: state 是目标电平（1=按下/0=抬起），只有跳变算一次事件，同电平重发按幂等忽略；
          与 cmd 同等待遇登记回执，固件不回 Response 时按 0.1s 超时原帧重发。
    """
    try:
        bridge.active_proto.key_event(body.index_or_name, body.state)
        return {}
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.post("/api/tunable")
def api_tunable(body: TunableBody):
    """写一个调参项的值。

    body: TunableBody（index_or_name + value）
    返回: {}；名字不存在 → 404；值类型不符 → 400；abort 中 → 409
    """
    try:
        bridge.active_proto.set_tunable_value(body.index_or_name, body.value)
        return {}
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.post("/api/log/start")
def api_log_start():
    """开始一段记录：清上一段缓冲并以此刻为本段零点。

    返回: {}；一个已登记项都没有 → 400
    """
    try:
        bridge.active_proto.start_log()
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {}


@app.post("/api/log/end")
def api_log_end():
    """结束记录：停止收样本并返回本段样本总数与丢弃数。"""
    return bridge.active_proto.end_log()


@app.post("/api/log/print")
def api_log_print(body: PrintLogBody = PrintLogBody()):
    """把本段记录导出到后端机器（产物由 csv/meta/plot 三个开关组合）。

    body: PrintLogBody（path + names + 三个开关）
    返回: {path, files, samples, dropped, columns, missing}
    """
    return bridge.active_proto.print_log(body.path, body.names, body.csv, body.meta, body.plot)


class CalcBody(BaseModel):
    """/api/log/calc 请求体：对已记录的项做表达式计算。

    expr 只含监控项名 + 算术运算符；agg 必填且只支持 mean/sum。
    复杂分析（滤波/分位/布尔过滤/派生指标）请 print_log 导 csv 后 pandas 回读。
    """
    expr: str
    agg: str = ""


@app.post("/api/log/calc")
def api_log_calc(body: CalcBody) -> dict:
    """对本段记录做表达式计算并聚合成标量，如 "左0电流 - 左1电流" + agg="mean"。

    agg 只支持 mean/sum；要逐点序列或更复杂的统计，用 /api/log/print 导 csv 回读。
    """
    try:
        return bridge.active_proto.calc(body.expr, body.agg)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/value")
def api_value(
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
        return bridge.active_proto.read_items(index_or_name, missing_ok=missing_ok)
    except KeyError as e:
        raise HTTPException(404, str(e))


@app.get("/api/values")
def api_values():
    """当前监控值快照（未订阅的项停推后保持最后收到的值）。

    ⚠️ 这里给的是"缓存里的最新值"，不保证新鲜——已经停推的项会一直留着旧值。
    要判新鲜度请用 /api/value，它带 lag_ms（主判据）。
    """
    out = []
    # list() 快照：本路由在线程池里跑，rx 线程 100Hz 整体替换目录项的 value（R1）
    for idx, c in list(bridge.active_proto.cmd_table[CmdGet.RequestMonitor].item.table.items()):
        if c.item is None:
            continue           # 目录还没到，没名字/单位可报
        s = c.item.value
        if s is None:          # 有目录项但还没收到过值
            continue
        out.append({
            "index": idx,
            "name": c.item.name,
            "value": s.value,
            "unit": c.item.unit,
        })
    return out
