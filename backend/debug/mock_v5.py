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
  连上后行为与真机一致：拉四张主表 + 两张枚举码表（burst + OK 项数）、订阅推送
  100Hz/80ms、调参回显、命令回执（原地转向永远 BUSY 拒绝，演示拒绝 toast）、80ms 心跳。

实现方式：本文件只提供 _MockV5Core（模拟主控内核 + 目录表），跑在调试进程
debug/mock_ws_source.py 里。帧仍是 A5|Cmd|Payload|XOR 二进制协议，走 WS 二进制
消息；后端的 on_raw 广播 + FrameParser 喂帧 + 心跳超时判定全部复用真链路代码。
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable

from app.config import CONFIG
from app.protocol import (
    CmdGet,
    CmdPost,
    CmdType,
    Proto,
    get_bit,
    RespStatus,
    ValueType,
    build_frame,
    decode_value,
    encode_value,
    encode_value8,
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
        n = Proto.FrameParser.respond_info_len(status)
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

# 监控 tag：bit7 订阅 / bit6 高速 / 低 3 位语义种类（与 communication.h 的
# monitor_tag_slow / monitor_tag_fast / monitor_tag_pos_* 同值）
_TAG_SLOW = 0b10000000
_TAG_FAST = 0b11000000
_TAG_POS_X = 0b11000000 | _KIND_POS_X
_TAG_POS_Y = 0b11000000 | _KIND_POS_Y
_TAG_YAW = 0b11000000 | _KIND_YAW

# 枚举码表 id：0xA0 起是扩展枚举段（tool.h type_enum_first），0xDF 是类型名表
_ENUM_SPIN = 0xA0
_ENUM_NAMES = 0xDF
_SPIN_LABELS = ["停车", "起步", "跟踪", "稳定", "外扰", "顶死"]
_ENUM_TYPE_NAMES = ["spin_state"]

# 命令 tag：bit7 带取值范围 / bit6~4 参数个数 / bit3~0 特化（communication.h CMD_ITEM）
def _cmd_tag(argc: int, spec: CmdType = CmdType.Normal, ranges: bool = False) -> int:
    return (0b10000000 if ranges else 0) | (argc << 4) | int(spec)

# 电机类监控名：左/右 + 台号 + 量
_MOTOR_RE = re.compile(r"^([左右])([0-2])(转速|电流|指令电压|实际电压)$")
# 组级/环级监控名（不带台号）
_GROUP_RE = re.compile(
    r"^([左右])(指令转速|PID积分|PID误差|前馈|环状态|转速\(慢1拍\)|加速度\(慢1拍\))$"
)

# ---- 模拟的目录表（与 src/columns_and_comm.cpp 同序同名同单位）----
# 表项用 dict 而不是 dataclass：mock 只负责按协议造字节，不参与 Proto 的目录缓存

_MOCK_TUNABLES = [
    {"index": 0, "type": _VT.Float, "name": "左kp", "unit": "", "value": 0.01},
    {"index": 1, "type": _VT.Float, "name": "左ki", "unit": "", "value": 0.3},
    {"index": 2, "type": _VT.Float, "name": "左kd", "unit": "", "value": 0.0},
    {"index": 3, "type": _VT.Float, "name": "右kp", "unit": "", "value": 0.01},
    {"index": 4, "type": _VT.Float, "name": "右ki", "unit": "", "value": 0.3},
    {"index": 5, "type": _VT.Float, "name": "右kd", "unit": "", "value": 0.0},

    {"index": 6, "type": _VT.Float, "name": "左静摩擦", "unit": "V", "value": 1.5},
    {"index": 7, "type": _VT.Float, "name": "左动摩擦", "unit": "V", "value": 0.8},
    {"index": 8, "type": _VT.Float, "name": "右静摩擦", "unit": "V", "value": 1.5},
    {"index": 9, "type": _VT.Float, "name": "右动摩擦", "unit": "V", "value": 0.8},

    {"index": 10, "type": _VT.Float, "name": "左0最小电压", "unit": "V", "value": 0.597},
    {"index": 11, "type": _VT.Float, "name": "左1最小电压", "unit": "V", "value": 0.406},
    {"index": 12, "type": _VT.Float, "name": "左2最小电压", "unit": "V", "value": 0.491},
    {"index": 13, "type": _VT.Float, "name": "右0最小电压", "unit": "V", "value": 0.542},
    {"index": 14, "type": _VT.Float, "name": "右1最小电压", "unit": "V", "value": 0.436},
    {"index": 15, "type": _VT.Float, "name": "右2最小电压", "unit": "V", "value": 0.516},
    {"index": 16, "type": _VT.Float, "name": "左0电压系数", "unit": "", "value": 0.933},
    {"index": 17, "type": _VT.Float, "name": "左1电压系数", "unit": "", "value": 1.0},
    {"index": 18, "type": _VT.Float, "name": "左2电压系数", "unit": "", "value": 0.924},
    {"index": 19, "type": _VT.Float, "name": "右0电压系数", "unit": "", "value": 1.0},
    {"index": 20, "type": _VT.Float, "name": "右1电压系数", "unit": "", "value": 0.972},
    {"index": 21, "type": _VT.Float, "name": "右2电压系数", "unit": "", "value": 0.995},
    {"index": 22, "type": _VT.Float, "name": "左速度死区", "unit": "pct", "value": 0.5},
    {"index": 23, "type": _VT.Float, "name": "右速度死区", "unit": "pct", "value": 0.5},
    {"index": 24, "type": _VT.Float, "name": "左升压斜率", "unit": "V/s", "value": 30.0},
    {"index": 25, "type": _VT.Float, "name": "右升压斜率", "unit": "V/s", "value": 30.0},
    {"index": 26, "type": _VT.Float, "name": "左撤压斜率", "unit": "V/s", "value": 60.0},
    {"index": 27, "type": _VT.Float, "name": "右撤压斜率", "unit": "V/s", "value": 60.0},
    {"index": 28, "type": _VT.Float, "name": "左大跳阈值", "unit": "pct", "value": 60.0},
    {"index": 29, "type": _VT.Float, "name": "右大跳阈值", "unit": "pct", "value": 60.0},
    {"index": 30, "type": _VT.Float, "name": "左I误差阈值", "unit": "pct", "value": 20.0},
    {"index": 31, "type": _VT.Float, "name": "右I误差阈值", "unit": "pct", "value": 20.0},
    {"index": 32, "type": _VT.Float, "name": "左反常加速度", "unit": "pct/s", "value": 2000.0},
    {"index": 33, "type": _VT.Float, "name": "右反常加速度", "unit": "pct/s", "value": 2000.0},

    {"index": 34, "type": _VT.Float, "name": "升位置kp", "unit": "pct/raw", "value": 0.02},
    {"index": 35, "type": _VT.Float, "name": "升位置ki", "unit": "pct/(raw*s)", "value": 0.0},
    {"index": 36, "type": _VT.Float, "name": "升位置kd", "unit": "", "value": 0.0},
    {"index": 37, "type": _VT.Float, "name": "升速度kp", "unit": "V/pct", "value": 0.05},
    {"index": 38, "type": _VT.Float, "name": "升速度ki", "unit": "V/(pct*s)", "value": 0.1},
    {"index": 39, "type": _VT.Float, "name": "升速度kd", "unit": "", "value": 0.0},
    {"index": 40, "type": _VT.Float, "name": "升静摩擦垫", "unit": "V", "value": 1.2},
    {"index": 41, "type": _VT.Float, "name": "升动摩擦垫", "unit": "V", "value": 0.6},
    {"index": 42, "type": _VT.Float, "name": "升可达满速", "unit": "pct", "value": 80.0},
    {"index": 43, "type": _VT.Float, "name": "升到位容差", "unit": "raw", "value": 30.0},
    {"index": 44, "type": _VT.Float, "name": "升退出容差", "unit": "raw", "value": 60.0},
    {"index": 45, "type": _VT.Float, "name": "升大跳阈值", "unit": "raw", "value": 600.0},
    {"index": 46, "type": _VT.Float, "name": "升行程下端", "unit": "raw", "value": 0.0},
    {"index": 47, "type": _VT.Float, "name": "升行程上端", "unit": "raw", "value": 5400.0},
    {"index": 48, "type": _VT.Float, "name": "升回落速度", "unit": "pct", "value": 20.0},
    {"index": 49, "type": _VT.Float, "name": "升到底判据", "unit": "raw", "value": 10.0},
    {"index": 50, "type": _VT.Float, "name": "升0电压系数", "unit": "", "value": 1.0},
    {"index": 51, "type": _VT.Float, "name": "升1电压系数", "unit": "", "value": 1.0},
    {"index": 52, "type": _VT.Float, "name": "升2电压系数", "unit": "", "value": 1.0},
    {"index": 53, "type": _VT.Float, "name": "升3电压系数", "unit": "", "value": 1.0},
    {"index": 54, "type": _VT.Float, "name": "升0最小电压", "unit": "V", "value": 0.5},
    {"index": 55, "type": _VT.Float, "name": "升1最小电压", "unit": "V", "value": 0.5},
    {"index": 56, "type": _VT.Float, "name": "升2最小电压", "unit": "V", "value": 0.5},
    {"index": 57, "type": _VT.Float, "name": "升3最小电压", "unit": "V", "value": 0.5},

    {"index": 58, "type": _VT.UInt32, "name": "松杆停车延迟", "unit": "us", "value": 50000},
    {"index": 59, "type": _VT.Float, "name": "45度转弯半径", "unit": "m", "value": 0.45},
]

_MOCK_MONITORS = [
    {"index": 0, "type": _VT.Float, "tag": _TAG_POS_X, "name": "全局X", "unit": "m"},
    {"index": 1, "type": _VT.Float, "tag": _TAG_POS_Y, "name": "全局Y", "unit": "m"},
    {"index": 2, "type": _VT.Float, "tag": _TAG_YAW, "name": "航向", "unit": "deg"},

    {"index": 3, "type": _VT.Float, "tag": _TAG_FAST, "name": "段内前向", "unit": "m"},
    {"index": 4, "type": _VT.Float, "tag": _TAG_FAST, "name": "段内侧向", "unit": "m"},
    {"index": 5, "type": _VT.Float, "tag": _TAG_FAST, "name": "段内转角", "unit": "deg"},

    {"index": 6, "type": _VT.Float, "tag": _TAG_FAST, "name": "线速度", "unit": "m/s"},
    {"index": 7, "type": _VT.Float, "tag": _TAG_FAST, "name": "角速度", "unit": "deg/s"},

    {"index": 8, "type": _VT.Float, "tag": _TAG_SLOW, "name": "前向轮里程", "unit": "m"},
    {"index": 9, "type": _VT.Float, "tag": _TAG_SLOW, "name": "侧向轮里程", "unit": "m"},

    {"index": 10, "type": _VT.Float, "tag": _TAG_FAST, "name": "左0指令电压", "unit": "V"},
    {"index": 11, "type": _VT.Float, "tag": _TAG_FAST, "name": "右0指令电压", "unit": "V"},
    {"index": 12, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左1指令电压", "unit": "V"},
    {"index": 13, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右1指令电压", "unit": "V"},
    {"index": 14, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左2指令电压", "unit": "V"},
    {"index": 15, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右2指令电压", "unit": "V"},

    {"index": 16, "type": _VT.Float, "tag": _TAG_FAST, "name": "左指令转速", "unit": "pct"},
    {"index": 17, "type": _VT.Float, "tag": _TAG_FAST, "name": "右指令转速", "unit": "pct"},
    {"index": 18, "type": _VT.Float, "tag": _TAG_FAST, "name": "左PID积分", "unit": ""},
    {"index": 19, "type": _VT.Float, "tag": _TAG_FAST, "name": "右PID积分", "unit": ""},
    {"index": 20, "type": _VT.Float, "tag": _TAG_FAST, "name": "左前馈", "unit": ""},
    {"index": 21, "type": _VT.Float, "tag": _TAG_FAST, "name": "右前馈", "unit": ""},
    {"index": 22, "type": _VT.Float, "tag": _TAG_FAST, "name": "左PID误差", "unit": ""},
    {"index": 23, "type": _VT.Float, "tag": _TAG_FAST, "name": "右PID误差", "unit": ""},
    {"index": 24, "type": _ENUM_SPIN, "tag": _TAG_FAST, "name": "左环状态", "unit": ""},
    {"index": 25, "type": _ENUM_SPIN, "tag": _TAG_FAST, "name": "右环状态", "unit": ""},

    {"index": 26, "type": _VT.Float, "tag": _TAG_FAST, "name": "左转速(慢1拍)", "unit": "pct"},
    {"index": 27, "type": _VT.Float, "tag": _TAG_FAST, "name": "右转速(慢1拍)", "unit": "pct"},
    {"index": 28, "type": _VT.Float, "tag": _TAG_FAST, "name": "左加速度(慢1拍)", "unit": "pct/s"},
    {"index": 29, "type": _VT.Float, "tag": _TAG_FAST, "name": "右加速度(慢1拍)", "unit": "pct/s"},

    {"index": 30, "type": _VT.Float, "tag": _TAG_FAST, "name": "左0实际电压", "unit": "V"},
    {"index": 31, "type": _VT.Float, "tag": _TAG_FAST, "name": "右0实际电压", "unit": "V"},
    {"index": 32, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左1实际电压", "unit": "V"},
    {"index": 33, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右1实际电压", "unit": "V"},
    {"index": 34, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左2实际电压", "unit": "V"},
    {"index": 35, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右2实际电压", "unit": "V"},

    {"index": 36, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左0电流", "unit": "A"},
    {"index": 37, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左0转速", "unit": "pct"},
    {"index": 38, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左1电流", "unit": "A"},
    {"index": 39, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左1转速", "unit": "pct"},
    {"index": 40, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左2电流", "unit": "A"},
    {"index": 41, "type": _VT.Float, "tag": _TAG_SLOW, "name": "左2转速", "unit": "pct"},

    {"index": 42, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右0电流", "unit": "A"},
    {"index": 43, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右0转速", "unit": "pct"},
    {"index": 44, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右1电流", "unit": "A"},
    {"index": 45, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右1转速", "unit": "pct"},
    {"index": 46, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右2电流", "unit": "A"},
    {"index": 47, "type": _VT.Float, "tag": _TAG_SLOW, "name": "右2转速", "unit": "pct"},

    {"index": 48, "type": _VT.UInt8, "tag": _TAG_FAST, "name": "升状态", "unit": ""},
    {"index": 49, "type": _VT.Float, "tag": _TAG_FAST, "name": "升位置", "unit": "raw"},
    {"index": 50, "type": _VT.Float, "tag": _TAG_FAST, "name": "升目标位置", "unit": "raw"},
    {"index": 51, "type": _VT.Float, "tag": _TAG_FAST, "name": "升位置误差", "unit": "raw"},
    {"index": 52, "type": _VT.Float, "tag": _TAG_FAST, "name": "升速度目标", "unit": "pct"},
    {"index": 53, "type": _VT.Float, "tag": _TAG_FAST, "name": "升速度", "unit": "pct"},
    {"index": 54, "type": _VT.Float, "tag": _TAG_FAST, "name": "升请求电压", "unit": "V"},
    {"index": 55, "type": _VT.Float, "tag": _TAG_FAST, "name": "升下发电压", "unit": "V"},
    {"index": 56, "type": _VT.Float, "tag": _TAG_FAST, "name": "升重力前馈", "unit": "V"},
    {"index": 57, "type": _VT.Float, "tag": _TAG_FAST, "name": "升电流", "unit": "A"},
    {"index": 58, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升到位", "unit": ""},

    {"index": 59, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升0位置", "unit": "raw"},
    {"index": 60, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升1位置", "unit": "raw"},
    {"index": 61, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升2位置", "unit": "raw"},
    {"index": 62, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升3位置", "unit": "raw"},
    {"index": 63, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升0电流", "unit": "A"},
    {"index": 64, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升1电流", "unit": "A"},
    {"index": 65, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升2电流", "unit": "A"},
    {"index": 66, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升3电流", "unit": "A"},
    {"index": 67, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升0指令电压", "unit": "V"},
    {"index": 68, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升1指令电压", "unit": "V"},
    {"index": 69, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升2指令电压", "unit": "V"},
    {"index": 70, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升3指令电压", "unit": "V"},
    {"index": 71, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升0实际电压", "unit": "V"},
    {"index": 72, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升1实际电压", "unit": "V"},
    {"index": 73, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升2实际电压", "unit": "V"},
    {"index": 74, "type": _VT.Float, "tag": _TAG_SLOW, "name": "升3实际电压", "unit": "V"},

    {"index": 75, "type": _VT.Int32, "tag": _TAG_SLOW, "name": "左杆X", "unit": ""},
    {"index": 76, "type": _VT.Int32, "tag": _TAG_SLOW, "name": "左杆Y", "unit": ""},
    {"index": 77, "type": _VT.Int32, "tag": _TAG_SLOW, "name": "右杆X", "unit": ""},
    {"index": 78, "type": _VT.Int32, "tag": _TAG_SLOW, "name": "右杆Y", "unit": ""},
    {"index": 79, "type": _VT.Float, "tag": _TAG_SLOW, "name": "电池电量", "unit": "%"},
]

_MOCK_COMMANDS = [
    {
        "index": 0x80,
        "tag": _cmd_tag(0, CmdType.Stop),
        "name": "停止底盘",
        "fields": [],
    },
    {
        # 永远 BUSY 拒绝：演示"命令被拒"toast 与 status 位域的人话转换
        "index": 0x81,
        "tag": _cmd_tag(1),
        "name": "原地转向",
        "fields": [{"type": _VT.Float, "name": "角度(度)"}],
    },
    {
        "index": 0x82,
        "tag": _cmd_tag(1, ranges=True),
        "name": "直行",
        "fields": [{"type": _VT.Float, "name": "距离(米)", "min": -5.0, "max": 5.0}],
    },
    {
        "index": 0x83,
        "tag": _cmd_tag(3, ranges=True),
        "name": "局部移动",
        "fields": [
            {"type": _VT.Float, "name": "x前(米)", "min": -3.6, "max": 3.6},
            {"type": _VT.Float, "name": "y右(米)", "min": -3.6, "max": 3.6},
            {"type": _VT.Float, "name": "航向(度)", "min": -360.0, "max": 360.0},
        ],
    },
    {
        "index": 0x84,
        "tag": _cmd_tag(5, ranges=True),
        "name": "组开环电压",
        "fields": [
            {"type": _VT.UInt8, "name": "组别(0左1右)", "min": 0, "max": 1},
            {"type": _VT.Float, "name": "0号电压", "min": -12.0, "max": 12.0},
            {"type": _VT.Float, "name": "1号电压", "min": -12.0, "max": 12.0},
            {"type": _VT.Float, "name": "2号电压", "min": -12.0, "max": 12.0},
            {"type": _VT.Float, "name": "3号电压", "min": -12.0, "max": 12.0},
        ],
    },
    {
        "index": 0x85,
        "tag": _cmd_tag(2, ranges=True),
        "name": "设置底盘目标速度",
        "fields": [
            {"type": _VT.Float, "name": "左目标速度", "min": -100.0, "max": 100.0},
            {"type": _VT.Float, "name": "右目标速度", "min": -100.0, "max": 100.0},
        ],
    },
    {
        "index": 0x86,
        "tag": _cmd_tag(3),
        "name": "重置底盘位置",
        "fields": [
            {"type": _VT.Float, "name": "坐标x"},
            {"type": _VT.Float, "name": "坐标y"},
            {"type": _VT.Float, "name": "航向yaw"},
        ],
    },
    {
        "index": 0x87,
        "tag": _cmd_tag(1, ranges=True),
        "name": "升降杆位置",
        "fields": [{"type": _VT.Float, "name": "目标位置(raw)", "min": 0.0, "max": 5400.0}],
    },
    {
        "index": 0x88,
        "tag": _cmd_tag(4, ranges=True),
        "name": "升降杆电压",
        "fields": [
            {"type": _VT.Float, "name": "升0电压", "min": -12.0, "max": 12.0},
            {"type": _VT.Float, "name": "升1电压", "min": -12.0, "max": 12.0},
            {"type": _VT.Float, "name": "升2电压", "min": -12.0, "max": 12.0},
            {"type": _VT.Float, "name": "升3电压", "min": -12.0, "max": 12.0},
        ],
    },
    {
        "index": 0x89,
        "tag": _cmd_tag(0, CmdType.Stop),
        "name": "停止升降杆",
        "fields": [],
    },
]

# 按键表：下标即 index（与固件 key_table 同序），目录帧只带名字
_MOCK_KEYS = [
    {"index": 0, "name": "遥控开关"},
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


def down_payload_len(cmd: int) -> int | None:
    """动作命令的 payload 字节数（按 mock 命令目录算）；不是动作命令返回 None。

    传输侧（mock_ws_source 的拆帧）用它算整帧长度——动作帧没有长度字节，
    只能像真固件一样按命令目录的字段类型求和。
    """
    it = next((c for c in _MOCK_COMMANDS if c["index"] == cmd), None)
    if it is None:
        return None
    return sum(value_size(f["type"]) for f in it["fields"])


def _encode(it_type: int, value) -> bytes:
    """按类型编码一项；枚举段（0xA0~0xDF）直接写 1B 下标（protocol.encode_value 不覆盖这段）。"""
    if CONFIG.enum_type_min <= it_type <= CONFIG.enum_type_max:
        return bytes([int(value) & 0xFF])
    return encode_value(it_type, value)


class _MockV5Core:
    """模拟主控内核：目录表 + 10ms 拍 + 下行帧处理。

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

        # 表 id → 目录队列（id 与固件 column_table 一致：0 调参 / 1 监控 / 2 命令 /
        # 3 按键 / 0xA0 速度环码表 / 0xDF 类型名表）。q=待发项、pending=末批是否要回
        # OK 项数、cmd/echo/total=回执用。
        tables = (
            (0, self.tun),
            (1, self.mon),
            (2, self.cmd),
            (3, self.key),
            (_ENUM_SPIN, _SPIN_LABELS),
            (_ENUM_NAMES, _ENUM_TYPE_NAMES),
        )
        self.tables: dict[int, dict] = {
            tid: {"items": items, "q": [], "pending": False,
                  "cmd": 0, "echo": b"", "total": 0, "full": False}
            for tid, items in tables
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
        self.spin_target = [0.0, 0.0]  # 0x85 左右目标转速 pct
        self.spin_mode = False  # False=开环（0x84），True=闭环目标（0x85）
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

    def _on_column_request(self, cmd: int, p: bytes) -> None:
        """目录请求 [payloadlen][id][index...]：payloadlen=0 要表清单；=1 整表；=1+n 只补发 n 项。

        与固件 handle_column_request 同规则：先认表，再校验下标；整表回 0x80+项数，局部回 0x00。
        """
        if len(p) < 1:
            return
        n = p[0]
        if n == 0:
            # 清单请求 = 全量拉取：清单立刻发出，同时把所有表排队，tick 里按表顺序自己 burst。
            # 与固件同序：[0] 一到就把 need_tx 拉满，上位机不再逐表发 [1][id]。
            info = bytearray()
            for tid, d in self.tables.items():
                info += bytes([tid, len(d["items"])])
                if not d["items"]:
                    continue  # 空表：真机 need_tx=0，不发目录也不回 OK
                d.update(q=list(d["items"]), pending=True, cmd=cmd,
                         echo=p, total=len(d["items"]), full=True)
            self._emit(build_response(cmd, p, RespStatus.ok_info, bytes(info)))
            return
        if len(p) < 1 + n:
            return
        tid = p[1]
        d = self.tables.get(tid)
        if d is None:
            self.resp_q.append(build_response(cmd, p, RespStatus.index_error))
            return
        items = d["items"]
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
        d.update(q=queue, pending=True, cmd=cmd, echo=p,
                 total=total, full=(len(idxs) == 0))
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
        if it["index"] == 0x81:
            self.resp_q.append(build_response(cmd, p, RespStatus.busy))
            return
        self._apply_action(it, p)
        self.resp_q.append(build_response(cmd, p, RespStatus.ok))

    def _apply_action(self, it: dict, p: bytes) -> None:
        """把命令写进模拟物理量（0x80/0x82/0x84/0x85/0x86 有可见效果，其余从简）。"""
        if it["index"] == 0x80:
            # 停止底盘：全部电压归零、目标归零
            self.motor_v = [0.0] * len(self.motor_v)
            self.spin_target = [0.0, 0.0]
        elif it["index"] == 0x84 and len(p) >= 1 + 4 * 4:
            # 组开环电压 [组别 u8][4×电压 f]：底盘每组 3 台，第 4 槽不用
            group = p[0]
            for i in range(3):
                self.motor_v[group * 3 + i] = float(decode_value(p, 1 + i * 4, _VT.Float))
            self.spin_mode = False
        elif it["index"] == 0x85 and len(p) >= 8:
            # 设置底盘目标速度 [左 pct][右 pct]
            self.spin_target = [float(decode_value(p, 0, _VT.Float)),
                                float(decode_value(p, 4, _VT.Float))]
            self.spin_mode = True
        elif it["index"] == 0x86 and len(p) >= 12:
            # 重置底盘位置 [x][y][yaw]
            self.pose_x = float(decode_value(p, 0, _VT.Float))
            self.pose_y = float(decode_value(p, 4, _VT.Float))
        elif it["index"] == 0x82 and len(p) >= 4:
            # 直行 [float 距离]：直接挪一下模拟位姿
            self.pose_x += float(decode_value(p, 0, _VT.Float))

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
            payload += _encode(item["type"], v)
        return build_frame(tid, bytes(payload))

    def _store_frame(self, item: dict) -> bytes:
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

    def _name_frame(self, tid: int, item) -> bytes:
        """一维名称帧：[id][index][名长][名]（按键 id=0x03，枚举码表 id=0xA0~0xDF）。"""
        if isinstance(item, dict):
            index, text = item["index"], item["name"]
        else:
            index, text = self.tables[tid]["items"].index(item), item
        name_b = text.encode("utf-8")
        return build_frame(CmdPost.NormalColumn, bytes([tid, index, len(name_b)]) + name_b)

    def _table_item_frame(self, tid: int, item) -> bytes:
        """按表 id 选帧形：0/1 调参监控项、2 命令项、其余一维名称。"""
        if tid == 0 or tid == 1:
            return self._table_frame(item, tid)
        if tid == 2:
            return self._store_frame(item)
        return self._name_frame(tid, item)

    def _value_frame(self, pack: list[dict], t_ms: int) -> bytes:
        """监控值帧：[payloadlen][time 2B]([index][值])×N（项数/值宽都不单给）"""
        body = bytearray([t_ms & 0xFF, (t_ms >> 8) & 0xFF])
        for e in pack:
            body.append(e["index"])
            body += _encode(e["type"], e["value"])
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
        for tid, d in self.tables.items():
            if not d["q"]:
                continue
            for _ in range(min(self.TICK_TABLE_BATCH, len(d["q"]))):
                self._emit(self._table_item_frame(tid, d["q"].pop(0)))
            if not d["q"] and d["pending"]:
                d["pending"] = False
                if d["full"]:
                    # 整表发完：回 [1][id]，只交代这一张表（与固件同形）
                    self.resp_q.append(build_response(d["cmd"], bytes([1, tid]), RespStatus.ok))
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
        # 转速一阶滞后跟随：开环跟电压、闭环跟 0x85 目标（时间常数约 200ms）
        for i in range(len(self.motor_rpm)):
            target = self.spin_target[i // 3] if self.spin_mode else self.motor_v[i] * 100.0
            self.motor_rpm[i] += (target - self.motor_rpm[i]) * 0.05
        self.pose_y += 0.0008 * math.sin(t / 2.3)

    def _sim_value(self, it: dict, now: float):
        t = now - self.t0
        name = it["name"]
        if name == "全局X":
            return round(self.pose_x, 3)
        if name == "全局Y":
            return round(self.pose_y, 3)
        if name == "航向":
            return round(45 * math.sin(t / 5) * 10) / 10
        if name in ("段内前向", "前向轮里程"):
            return round(self.pose_x, 3)
        if name in ("段内侧向", "侧向轮里程"):
            return round(self.pose_y, 3)
        if name == "段内转角":
            return 0.0
        if name == "线速度":
            return round(sum(self.motor_rpm) / len(self.motor_rpm) * 0.003, 3)
        if name == "角速度":
            return round(45 * math.cos(t / 5) / 5, 1)
        if name == "电池电量":
            return round((78 + 4 * math.sin(t / 25)) * 10) / 10
        if name in ("左杆X", "左杆Y", "右杆X", "右杆Y"):
            return 0
        # 升降杆：演示模式不模拟动作，给静止值（升状态是 u8，其余是 float）
        if name.startswith("升"):
            return 0 if it["type"] == _VT.UInt8 else 0.0

        m = _MOTOR_RE.match(name)
        if m:
            idx = (0 if m.group(1) == "左" else 3) + int(m.group(2))
            kind = m.group(3)
            if kind == "转速":
                return round(self.motor_rpm[idx] * 10) / 10
            if kind == "电流":
                return round(abs(self.motor_rpm[idx]) * 0.005, 2)
            return round(self.motor_v[idx] * 100) / 100

        m = _GROUP_RE.match(name)
        if m:
            gi = 0 if m.group(1) == "左" else 1
            k = m.group(2)
            if k == "指令转速":
                return round(self.spin_target[gi], 1)
            if k == "环状态":
                return 3 if abs(self.spin_target[gi]) > 0.5 else 0
            if k == "PID误差":
                return round(self.spin_target[gi] - self.motor_rpm[gi * 3], 2)
            if k == "PID积分":
                return round(self.motor_rpm[gi * 3] * 0.01, 3)
            if k == "前馈":
                return round(self.spin_target[gi] * 0.01, 3)
            if k == "转速(慢1拍)":
                return round(self.motor_rpm[gi * 3] * 10) / 10
            return 0.0  # 加速度(慢1拍)
        return 0
