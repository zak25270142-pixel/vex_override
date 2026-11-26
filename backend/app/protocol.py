"""协议与数据存储结构 + Proto 协议会话实例（对应固件 communication.h 的 USB_Comm）。"""
import asyncio
import json
import logging
import struct
import threading
import time
import uuid
from collections import deque
from functools import partial
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
from fastapi import WebSocket

from .config import CONFIG

logger = logging.getLogger("vex.protocol")


# ---------- 命令字 ---------
class CmdPost(IntEnum):
    """主控 → 上位机；四张目录帧集中在 0~3，与下行目录请求同号"""

    TunableColumn = 0  # 一项一帧
    MonitorColumn = 1  # 一项一帧
    CMDColumn = 2  # 一项一帧
    KeyColumn = 3  # payload: [index][name_len][name]
    MonitorValue = 4  # payload: [payloadlen][time 2B]([index][值])×N
    Response = 5  # payload: [L][原话cmd][status][附加段][原话payload]

    Status = 0xE0
    Alert = 0xE1
    ChartSuggest = 0xE2

    Discovery = 0xFE  # 发现期 1Hz 自报；连上后可带名字登记一次
    Pong = 0xFF

class CmdGet(IntEnum):
    """上位机 → 主控；目录请求与上行目录帧同号（0~3）"""

    RequestTunable = 0
    RequestMonitor = 1
    RequestCommand = 2
    RequestKeyColumn = 3  # payload: [len][index...]，len=0 全量
    Subscribe = 4  # payload: [index][tag]
    SetTunable = 5  # payload: [index][8B 定长值]
    KeyEvent = 6  # [index][state]，1=按下 0=抬起；同电平重发按幂等忽略
    Ping = 0xFF

# 所有上行协议命令的中文名（终端/告警显示用）
cmd_post_name_dict = {
    CmdPost.TunableColumn: "调参项目录",
    CmdPost.MonitorColumn: "监控项目录",
    CmdPost.CMDColumn: "动作命令目录",
    CmdPost.KeyColumn: "按键目录",
    CmdPost.MonitorValue: "监控值",
    CmdPost.Response: "响应",
    CmdPost.Status: "连接状态",
    CmdPost.Alert: "告警",
    CmdPost.ChartSuggest: "曲线建议",
    CmdPost.Discovery: "设备发现",
    CmdPost.Pong: "心跳回应",
}

class ValueType(IntEnum):
    """值类型 与 my_main.h VALUE_TYPE 一致。"""
    UInt8 = 0
    UInt16 = 1
    UInt32 = 2
    UInt64 = 3
    Int8 = 4
    Int16 = 5
    Int32 = 6
    Int64 = 7
    Float = 8
    Double = 9
    Bool = 11
    OnOff = 12
    Color = 13

def check_value_type(what: str, type_: int, value: Any) -> None:
    """检查一个值是否符合 ValueType 声明；不符抛 ValueError（路由层转 400）。"""
    if type_ == ValueType.Color:
        if not isinstance(value, str):
            raise ValueError(
                f"{what} 需要颜色（'#RRGGBB' 字符串），实际给了 {type(value).__name__}: {value!r}"
            )
        s = value[1:] if value.startswith("#") else value
        if len(s) != 6:
            raise ValueError(f"{what} 需要 6 位十六进制（如 '#ff0000'），实际给了 {value!r}")
        try:
            int(s, 16)
        except ValueError:
            raise ValueError(f"{what} 需要十六进制颜色（如 '#ff0000'），实际给了 {value!r}") from None
        return
    if isinstance(value, bool):
        if type_ not in (ValueType.Bool, ValueType.OnOff):
            raise ValueError(f"{what} 需要数值，实际给了布尔值 {value!r}")
    elif not isinstance(value, (int, float)):
        raise ValueError(f"{what} 需要数值(int/float)，实际给了 {type(value).__name__}: {value!r}")

# ---------- 最新样本快照 ----------
class MonitorSample(NamedTuple):
    """monitor 表 MenuItem.value 的元素：一个监控项的最新样本"""
    value: Any # 最新值
    stamp_raw: int | None = None  # 该帧下位机原始 16bit 戳（不展开）；None = 只有目录初值、没推送过

@dataclass
class MenuItem:
    """监控/调参目录项，两张表共用同一个类。

    index 由所属表的 dict key 表达（目录请求、订阅、写调参都按 key 寻址）。
    value 按表分两种形状：monitor 表存 MonitorSample（最新值 + 固件戳，整体替换
    保证原子性）；tunable 表存裸值，会被 echo 回显覆盖成真实生效值。
    """
    type: int   # 值类型码（ValueType）：proto 解后续 value/echo 帧的唯一依据
    tag: int    # 位标志：bit7 订阅 / bit6 高速 / bit5 getter / 低3位 kind
    name: str                               # 目录项名（中文，脚本按名寻址用；协议可见）
    unit: str                               # 单位字符串（m、deg/s…），可为空串
    value: Any  # monitor: MonitorSample / tunable: 裸值（echo 回显覆盖）

def get_bit(v: int, n: int) -> int: # n是最低位算起
    return (v >> n) & 1

def get_low(v: int, n: int) -> int:
    return v & ((1 << n) - 1)

class MonitorItem:
    """monitor 表的运行时实体（index -> 这个）：协议目录项 + 各源订阅意图。"""

    def __init__(self) -> None:
        self.item: MenuItem | None = None          # 协议目录项；None=目录还没拉到这一项
        self.tagdict: dict[str, tuple[bool, bool]] = {}  # source -> (sub, fast)

    @staticmethod
    def split_tag(tag: int) -> tuple[bool, bool]:
        """裸 tag 字节 → (sub, fast)。"""
        return (get_bit(tag, 7) != 0, get_bit(tag, 6) != 0)

    def merge_tag(self, incoming: int) -> None:
        """合并上位机的订阅/速率位，保留本机 GETTER 与 KIND（及预留位）。"""
        if self.item is None:
            return
        host_bits = 0b10000000 | 0b01000000
        self.item.tag = (incoming & host_bits) | (self.item.tag & (~host_bits & 0xFF))

    def is_subscribed(self) -> bool:
        return self.item is not None and get_bit(self.item.tag, 7) != 0

    def is_fast(self) -> bool:
        return self.item is not None and get_bit(self.item.tag, 6) != 0

    def aggregate(self) -> tuple[bool, bool]:
        """多来源意图 → 单一档位"""
        any_sub = any(v[0] for v in self.tagdict.values())
        any_fast = any(v[1] for v in self.tagdict.values() if v[0])
        return (any_sub, any_fast)

# ---------- 通用响应帧（CmdPost.Response）----------
# 帧格式: A5 | 05 | L | 原话cmd | status | 附加段 | 原话payload | XOR
#   L 覆盖本字节之后到校验前的全部字节（最小 2 = 原话cmd + status），收 1B 即定帧长。
#   status 固定在 p[2]。附加段长度由 status 位运算得出，帧里不带 [len]：
#     0x00                   0B
#     0x80                   [1B len][变长 data]，通用容器、不限于目录（唯一自描述分支）
#     串类                    status & 0x3F（裸串）
#     内定err·bit5=0         0B（纯裸 status，低5位 = err号）
#     内定err·bit5=1         (status & 0x1F) + 1（定长 info，低5位是长度-1）
#   原话payload 在帧尾、只做 ACK 匹配
#   0x00 OK 无 info / 0x80 OK+info 容器
#   0x01~0x3F 需补发+串类 / 0x81~0xBF 明确拒绝+串类
#   0x40~0x5F 需补发+内定err·无info / 0xC0~0xDF 拒绝+内定err·无info
#   0x60~0x7F 需补发+内定err·有info / 0xE0~0xFF 拒绝+内定err·有info
class RespStatus(IntEnum):
    """通用响应帧 status 全字节；与 include/communication.h 的 RespStatus 同名同值。"""
    ok = 0x00           # OK（无 info 段）
    retry = 0x40         # 需补发·通用
    xor_error = 0x41     # 需补发·校验失败（回显字节可疑，仅作线索）
    retry_info = 0x60    # 需补发·有 info（1B 池空余）
    ok_info = 0x80       # OK + [1B len][变长 data] 通用容器
    reject = 0xC0        # 拒绝·通用
    index_error = 0xC1   # 拒绝·下标超表——该做的是刷目录
    busy = 0xC2          # 拒绝·忙——该等当前动作跑完
    cmd_unknown = 0xC3   # 拒绝·命令字未注册——重发无意义，收到即终局
    reject_info = 0xE0   # 拒绝·有 info（1B 上限）

def respond_info_len(status: int) -> int:
    """附加段字节数：纯位运算，帧内不自描述（0x80 的 [len] 由 decode_response 单独读）。"""
    if get_low(status, 7) == 0:
        return 0
    if get_bit(status, 6):
        return get_low(status, 5) + 1 if get_bit(status, 5) else 0
    return get_low(status, 6)

def decode_response(p: bytes) -> tuple[int, bytes, int, bytes] | None:
    """解 Response 帧 payload：[L][原话cmd][status][附加段][原话payload]。"""
    if len(p) < 3 or p[0] < 2 or p[0] != len(p) - 1:
        return None
    echo_cmd = p[1]
    status = p[2]
    body = p[3:]
    if status == RespStatus.ok_info:
        if not body:
            return None
        n = 1 + body[0]
        if n > len(body):
            return None
        return (echo_cmd, bytes(body[n:]), status, bytes(body[1:n]))
    n = respond_info_len(status)
    if n > len(body):
        return None
    return (echo_cmd, bytes(body[n:]), status, bytes(body[:n]))

# ---------- 值编解码 ----------
def value_size(type_: int) -> int:
    """各类型在帧里占的字节数；str/other 不上报，返回 0（与 TS valueSize 一致）"""
    match type_:
        case ValueType.UInt8 | ValueType.Int8 | ValueType.Bool | ValueType.OnOff:
            return 1
        case ValueType.UInt16 | ValueType.Int16:
            return 2
        case ValueType.UInt32 | ValueType.Int32 | ValueType.Float:
            return 4
        case ValueType.UInt64 | ValueType.Int64 | ValueType.Double:
            return 8
        case ValueType.Color:
            return 3
    return 0

def decode_value(data: bytes, off: int, type_: int) -> Any:
    """按类型从小端字节流解码；调用方保证剩余字节足够。"""
    match type_:
        case ValueType.UInt8:
            return data[off]
        case ValueType.Int8:
            return struct.unpack_from("<b", data, off)[0]
        case ValueType.UInt16:
            return struct.unpack_from("<H", data, off)[0]
        case ValueType.Int16:
            return struct.unpack_from("<h", data, off)[0]
        case ValueType.UInt32:
            return struct.unpack_from("<I", data, off)[0]
        case ValueType.Int32:
            return struct.unpack_from("<i", data, off)[0]
        case ValueType.Float:
            return struct.unpack_from("<f", data, off)[0]
        case ValueType.Double:
            return struct.unpack_from("<d", data, off)[0]
        case ValueType.UInt64:
            return struct.unpack_from("<Q", data, off)[0]
        case ValueType.Int64:
            return struct.unpack_from("<q", data, off)[0]
        case ValueType.Bool | ValueType.OnOff:
            return data[off]
        case ValueType.Color:
            return f"#{data[off]:02x}{data[off + 1]:02x}{data[off + 2]:02x}"  # 解成 CSS 色串
    return 0

def encode_value(type_: int, value: Any) -> bytes:
    """按真实宽度编码（动作命令字段用，紧凑无填充）。"""
    size = value_size(type_)
    if size == 0:
        return b""
    return encode_value8(type_, value)[:size]

def encode_value8(type_: int, value: Any) -> bytes:
    """定长 8B 小端（SetTunable 用），不足高位为 0。"""
    try:
        check_value_type(f"值(类型码 {type_})", type_, value)
    except ValueError as e:
        raise TypeError(str(e)) from e
    buf = bytearray(8)
    if type_ == ValueType.Color:
        s = value[1:] if value.startswith("#") else value
        rgb = int(s, 16)
        buf[0] = (rgb >> 16) & 0xFF
        buf[1] = (rgb >> 8) & 0xFF
        buf[2] = rgb & 0xFF
        return bytes(buf)
    n = float(value)
    match type_:
        case ValueType.UInt8:
            buf[0] = int(n)
        case ValueType.Int8:
            struct.pack_into("<b", buf, 0, int(n))
        case ValueType.UInt16:
            struct.pack_into("<H", buf, 0, int(n))
        case ValueType.Int16:
            struct.pack_into("<h", buf, 0, int(n))
        case ValueType.UInt32:
            struct.pack_into("<I", buf, 0, int(n))
        case ValueType.Int32:
            struct.pack_into("<i", buf, 0, int(n))
        case ValueType.Float:
            struct.pack_into("<f", buf, 0, float(n))
        case ValueType.Double:
            struct.pack_into("<d", buf, 0, float(n))
        case ValueType.UInt64:
            struct.pack_into("<Q", buf, 0, int(n))
        case ValueType.Int64:
            struct.pack_into("<q", buf, 0, int(n))
        case ValueType.Bool | ValueType.OnOff:
            buf[0] = 1 if n else 0
    return bytes(buf)

def build_frame(cmd: int, payload: bytes = b"") -> bytes:
    """组一帧：A5 | Cmd | Payload | XOR。XOR 从 Cmd 起（不含 A5）逐字节异或。"""
    xor = cmd
    for b in payload:
        xor ^= b
    return bytes([CONFIG.frame_head, cmd]) + payload + bytes([xor])

# ---------- 目录帧重建（WS 目录回放用；目录表不再存原帧字节）----------
def pack_str(text: str, dst: bytearray, max_len: int = 255) -> None:
    """把字符串按 UTF-8 编码、前缀 1 字节长度后追加到 dst；超长按 max_len 截断。"""
    b = text.encode("utf-8")[:max_len]
    dst.append(len(b))
    dst.extend(b)

def build_column_frame(req_cmd: int, index: int, item) -> bytes:
    """按目录项重建上行目录帧，供 WS 回放（前端 FrameParser 按布局自己解长度）。"""
    match req_cmd:
        case CmdPost.TunableColumn | CmdPost.MonitorColumn:
            v = item.value.value if req_cmd == CmdPost.MonitorColumn else item.value
            payload = bytearray([index, item.type, item.tag])
            pack_str(item.name, payload)
            pack_str(item.unit, payload)
            payload.extend(encode_value(item.type, v))
        case CmdPost.CMDColumn:
            info = item.item
            content = bytearray([index, info.tag])
            pack_str(item.name, content)
            content.append(len(info.fields))
            for f in info.fields:
                content.append(f.type)
                pack_str(f.name, content)
            if get_bit(info.tag, 7):
                for f in info.fields:
                    if value_size(f.type) == 0 or f.min is None or f.max is None:
                        break
                    content += encode_value(f.type, f.min) + encode_value(f.type, f.max)
            payload = len(content).to_bytes(2, "little") + bytes(content)
        case _:
            payload = bytearray([index])
            pack_str(item, payload)
    return build_frame(req_cmd, bytes(payload))

def build_frontend_status(state: int) -> bytes:
    """A5 E0 <state:0~4>[L=0] XOR"""
    return build_frame(CmdPost.Status, bytes([state, 0]))

def build_frontend_alert(cmd: int) -> bytes:
    """A5 E1 <cmd:1B>[L=0] XOR"""
    return build_frame(CmdPost.Alert, bytes([cmd, 0]))

def build_frontend_chart_suggest(groups, source: str = "", note: str = "") -> bytes:
    """A5 | E2 | [n₁][idx…] … [n_N][idx…] | [L][src_len][source][note_len][note] | XOR。"""
    payload = bytearray()
    used = min(len(groups), CONFIG.max_groups)
    for g in groups[:used]:
        items = [int(it) for it in g[:CONFIG.max_items]]
        payload.append(len(items))
        payload.extend(items)
    payload.extend(b"\x00" * (CONFIG.max_groups - used))  # 补足空组
    len_at = len(payload)
    payload.append(0)
    pack_str(source, payload, 100)
    pack_str(note, payload, 100)
    payload[len_at] = len(payload) - len_at - 1
    return build_frame(CmdPost.ChartSuggest, bytes(payload))

def decode_discovery(payload: bytes) -> tuple[bool, str | None] | None:
    """解 0xFE payload，返回 (是否清除登记, 设备名)；非法返回 None（不抛异常）。"""
    if len(payload) < 4 or payload[:3] != CONFIG.discovery_magic.encode("ascii"):
        return None
    n = payload[3]
    if n == CONFIG.discovery_len_clear:
        return (True, None) if len(payload) == 4 else None
    if n > CONFIG.discovery_name_max or len(payload) != 4 + n:
        return None
    if n == 0:
        return (False, None)
    return (False, payload[4:].decode("utf-8", errors="replace"))

# ---------- 下行命令登记表 ----------
class CmdType(IntEnum):
    """下行命令类型：0~15 与线上 tag 的 SPEC 位域同值，16 起是后端内部类别。"""
    Normal = 0   # 普通动作命令（tag SPEC=Normal）
    Stop = 1     # 停车命令（tag SPEC=Stop）
    Action = 16  # 动作命令聚合键（0~15 的父 Type，不写进 Proto.Registry.Data.type）
    Column = 17  # 目录请求：回执带表项数，缺项可补发
    Other = 18   # 其他后端自造下行命令（订阅/写调参/按键/心跳）

@dataclass
class ActionInfo:
    """动作命令的元数据（Proto.Registry.Data.item）"""
    @dataclass
    class Field:
        type: int                      # ValueType 码
        name: str                      # 参数中文名
        min: float | int | None = None # 取值下限
        max: float | int | None = None # 取值上限
    tag: int
    fields: list[Field]

@dataclass
class ColumnInfo:
    """目录请求的存储绑定与同步状态"""
    table: dict[int, Any]   # 目录表：键=index/命令字，值=目录项（形状随表而定）
    start_index: int
    expected_count: int | None = None
    '''整表请求时报的总项数；None = 本轮 Response 还没到'''
    resend_rounds: int | None = None
    '''补发轮次；None = 当前没有进行中的同步，0 = 已请求、还没补发过'''

# ---------- 帧解析状态机 ----------
class FrameParser:
    """与 TS FrameParser 同构的逐字节状态机"""
    class _RxState(IntEnum):
        WaitHead = 0  # 找 A5
        WaitCmd = 1  # 收命令字
        WaitData = 2  # 收 payload（长度靠试算）
        WaitXor = 3  # 收校验字节

    @staticmethod
    def _table_frame_len(p: bytes, length: int) -> int:
        """试算调参/监控目录帧 payload 总长；不够返回 -1。"""
        if length < 4:
            return -1
        name_len = p[3]
        unit_len_at = 4 + name_len
        if length < unit_len_at + 1:
            return -1
        return 5 + name_len + p[unit_len_at] + value_size(p[1])

    @staticmethod
    def _cmd_table_frame_len(p: bytes, length: int) -> int:
        """动作命令目录帧 payload 总长；不够返回 -1。"""
        if length < 2:
            return -1
        return 2 + int.from_bytes(p[0:2], "little")

    def __init__(self) -> None:
        self.state = self._RxState.WaitHead
        '''当前状态'''
        
        self.cmd = 0
        '''当前命令字'''

        self.expect = -1
        '''本帧 payload 应有长度；-1 = 还没算出来'''
        
        self.len = 0
        '''已收 payload 字节数'''
        
        self.xor = 0 
        '''滚动校验，从 Cmd 起'''

        self.payload = bytearray(CONFIG.max_payload)
        '''当前 payload 缓冲区'''

    def feed(self, chunk: bytes, on_frame: Callable[[int, bytes], None]) -> None:
        """
        喂一批链路字节，逐字节走状态机，解出完整帧就调 on_frame(cmd, payload)。
        chunk   : 本次从链路读到的原始字节（可含半帧/多帧，状态机自己处理粘包拆包）
        on_frame: 完整帧出口 (cmd, payload)，payload 已剥掉帧头/命令字/校验
        """
        for b in chunk:
            match self.state:
                case self._RxState.WaitHead:
                    if b == CONFIG.frame_head:
                        self.state = self._RxState.WaitCmd
                case self._RxState.WaitCmd:
                    self.cmd = b
                    self.len = 0
                    self.xor = b
                    # CmdPost 枚举就是合法上行命令字的全集（Python 3.12+ 支持值成员检查）。
                    # 不在枚举里的字节立刻回找帧头，不能当"有 payload 的帧"收——否则
                    # expect=-1 会一路吞到 config.max_payload，把后面几帧真数据一起吃掉。
                    if b not in CmdPost:
                        self.state = self._RxState.WaitHead
                    elif b == CmdPost.Pong:
                        self.state = self._RxState.WaitXor    # 唯一零 payload 帧：A5 FF FF
                    else:
                        self.expect = -1                 # 其余都有 payload，长度边收边试算
                        self.state = self._RxState.WaitData
                case self._RxState.WaitData:
                    if self.len >= CONFIG.max_payload:
                        self.state = self._RxState.WaitHead
                        continue
                    self.payload[self.len] = b
                    self.len += 1
                    self.xor ^= b

                    if self.expect < 0:
                        # 边收边试算长度：收到足够字节能确定总长就定下来。
                        # 监控值帧自带 1B 长度前缀，收 1 字节就能定长；
                        # 调参回显 [type][index][value] 的 type 前缀自带宽度；
                        # 响应帧 [L][原话cmd][status][info段][原话payload] 同理，
                        #   L 覆盖之后全部字节（含 info 段与原话payload），收 1 字节即定长；
                        #   L 最小 2（原话cmd+status），0/1 只可能是流错位；
                        # 目录帧要收完名字长度、单位长度才能算（_table_frame_len/_cmd_table_frame_len）。
                        match self.cmd:
                            case CmdPost.Discovery:
                                # 0xFE 定长：body 必须是 HDU 魔数 + len + name，前 3 字节逐一核对魔数。
                                if self.len <= 3 and self.payload[self.len - 1] != ord(CONFIG.discovery_magic[self.len - 1]):
                                    self.state = self._RxState.WaitHead
                                    logger.warning("丢弃非法发现帧：魔数不匹配 payload=%r",
                                                   bytes(self.payload[: self.len]))
                                elif self.len == 4:
                                    name_len = self.payload[3]
                                    if name_len == CONFIG.discovery_len_clear:
                                        self.expect = 4  # 清除登记帧不带名字字节
                                    elif name_len <= CONFIG.discovery_name_max:
                                        self.expect = 4 + name_len
                                    else:
                                        self.state = self._RxState.WaitHead
                                        logger.warning("丢弃非法发现帧：名长非法 %d payload=%r",
                                                       name_len, bytes(self.payload[: self.len]))
                            case CmdPost.MonitorValue:
                                # payloadlen==0 对监控值帧非法：固件 monitor_tick 只在 pack_num>0
                                # 时 flush 且每帧必含 2B 时间戳（communication.cpp），真实帧
                                # payloadlen>=2。收到 0 只可能是流错位把数据字节当成了长度字节
                                # ——直接回找帧头，不猜长度（猜 expect=1 会多吞 2 字节；
                                # 旧代码留着 expect=-1 更是一路吞到 config.max_payload 才重同步）
                                if self.payload[0] == 0:
                                    self.state = self._RxState.WaitHead
                                else:
                                    self.expect = 1 + self.payload[0] # len 只算它后面那些字节，加上 len 自身才是总长
                            case CmdPost.KeyColumn:
                                # [index][name_len][name]：name_len 1~16，收够 2B 即可定长。
                                # 必须在下面的 _table_frame_len 兜底之前判定——按键帧布局与调参/监控目录不同
                                if self.len >= 2:
                                    name_len = self.payload[1]
                                    if name_len == 0 or name_len > 16:
                                        self.state = self._RxState.WaitHead
                                    else:
                                        self.expect = 2 + name_len
                            case CmdPost.CMDColumn:
                                total = self._cmd_table_frame_len(bytes(self.payload[: self.len]), self.len)
                                if total >= 0:
                                    self.expect = total
                            case CmdPost.Response:
                                # payloadlen 最小 2（原话cmd+status），0/1 = 流错位，回找帧头不猜长度
                                if self.payload[0] < 2:
                                    self.state = self._RxState.WaitHead
                                else:
                                    self.expect = 1 + self.payload[0]
                            case _:
                                total = self._table_frame_len(bytes(self.payload[: self.len]), self.len)
                                if total >= 0:
                                    self.expect = total
                    if self.expect > 0 and self.len >= self.expect:
                        self.state = self._RxState.WaitXor
                case self._RxState.WaitXor:
                    self.state = self._RxState.WaitHead
                    if (self.xor ^ b) == 0:
                        on_frame(self.cmd, bytes(self.payload[: self.len]))
                    elif self.cmd == CmdPost.Discovery:
                        logger.warning("丢弃非法发现帧：校验失败 payload=%r",
                                       bytes(self.payload[: self.len]))

# ---------- 连接状态（前后端契约）----------
class Status(IntEnum):
    """连接状态五态"""
    offline = 0
    connecting = 1
    connected = 2
    reconnecting = 3
    error = 4

# ---------- 协议会话实例 ----------
class Proto:
    """协议会话实例，本实例挂载一台设备的全部状态与组帧/解析入口。"""
    class Registry(dict[int, "Proto.Registry.Data"]):
        """协议注册表（数据源）"""
        @dataclass
        class Data:
            """一条下行命令的全部登记数据；build 是 Proto 构造期注入的闭包，只吃业务值。"""
            @dataclass
            class PendingAck:
                """一条待确认的下行帧"""
                next_retry_at: float   # 下一次重发时刻（time.monotonic 基准）
                expire_at: float       # 静默放弃时刻；收到固件 retry 时重置
            name: str
            build: Callable[..., bytes] | None = None
            type: CmdType = CmdType.Other
            item: Any = None
            '''小于 Action  → ActionInfo（下位机发现动作命令时填入）
               Column      → ColumnInfo（Proto 初始化登记表时绑定存储表）
               Other       → None                                   '''
            pending: dict[bytes, PendingAck] = field(default_factory=dict)

        def __init__(self, proto: "Proto") -> None:
            super().__init__({
                CmdGet.RequestTunable: self.Data("请求调参目录", partial(proto.frame_request_column, CmdGet.RequestTunable), CmdType.Column, ColumnInfo({}, 0)),
                CmdGet.RequestMonitor: self.Data("请求监控目录", partial(proto.frame_request_column, CmdGet.RequestMonitor), CmdType.Column, ColumnInfo({}, 0)),
                CmdGet.RequestCommand: self.Data("请求命令目录", partial(proto.frame_request_column, CmdGet.RequestCommand), CmdType.Column, ColumnInfo(self, CONFIG.cmd_action_min)),
                CmdGet.RequestKeyColumn: self.Data("请求按键目录", partial(proto.frame_request_column, CmdGet.RequestKeyColumn), CmdType.Column, ColumnInfo({}, 0)),
                CmdGet.Subscribe: self.Data("订阅监控项", proto.frame_subscribe),
                CmdGet.SetTunable: self.Data("写调参项", proto.frame_set_tunable),
                CmdGet.KeyEvent: self.Data("按键事件", proto.frame_key_event),
                CmdGet.Ping: self.Data("心跳", proto.frame_ping),
            })
            self.by_type: dict[CmdType, set[int]] = {CmdType.Action: set()}
            for cmd, data in self.items():
                self.by_type.setdefault(data.type, set()).add(cmd)
                if data.type < CmdType.Action:
                    self.by_type[CmdType.Action].add(cmd)

        def __setitem__(self, cmd: int, data: "Proto.Registry.Data") -> None:
            super().__setitem__(cmd, data)
            self.by_type.setdefault(data.type, set()).add(cmd)
            if data.type < CmdType.Action:
                self.by_type[CmdType.Action].add(cmd)

        def clear_actions(self) -> None:
            """清掉动作命令，静态登记保留。"""
            for cmd in self.by_type[CmdType.Action]:
                super().__delitem__(cmd)
            for type in self.by_type:
                if type <= CmdType.Action:
                    self.by_type[type].clear()

    @dataclass
    class LogState:
        """订阅登记 + 一段记录会话（start_log → end_log）的全部可变状态。"""
        reg: set[int] = field(default_factory=set)
        '''要监听打印的监控项 index（脚本 sub(x, 'log'/'both') 写入）'''
        logging: bool = False
        '''是否正在记录：start_log 置 True，end_log 置 False'''
        mat: np.ndarray | None = None
        '''记录矩阵（行 = max_frames，列 = 本段登记项）float64，NaN = 该拍缺样本'''
        t: np.ndarray | None = None
        '''每行时刻（毫秒，相对 stamp0）；长度同 max_frames'''
        row: int = 0
        '''下一个待写行号，数值上等于本段已写入行数'''
        col_idx: list[int] = field(default_factory=list)
        '''本段列号 → 监控项 index（按 index 升序）；start_log 时按 reg 定死'''
        col_of: dict[int, int] = field(default_factory=dict)
        '''本段监控项 index → 列号（列号按登记集合紧凑排，不按 index 直接寻址）'''
        dropped: int = 0
        '''撞 max_frames 后丢弃的帧数；>0 表示这轮记录不完整'''
        stamp0: int = 0
        '''start_log 那一刻的下位机时刻；样本 t 都相对它'''
        lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
        '''护整份记录缓冲（rx 100Hz 写格 vs HTTP 取副本 / start_log 复位）'''
        def samples(self) -> int:
            """本段非空样本数（宽表里非 NaN 的格子数）；读 numpy 数组，无需持锁。"""
            if self.row == 0:
                return 0
            return int(np.count_nonzero(~np.isnan(self.mat[: self.row])))

    def __init__(self, bridge) -> None:
        """链路桥由 TransportBridge 登记本实例时注入；本类只建数据与状态。"""
        self.bridge = bridge
        # 本设备 id（bridge 登记时写入）；下行发送必须带上它，避免发错设备
        self.proto_id: str | None = None
        # 链路桥：收发的唯一落点（连接/探测/心跳都由它管）
        # 0xFE 发现帧带来的设备名——只做展示用，不影响选路与目录逻辑。
        self.device_name: str | None = None
        # print_log 不传 path 时的默认落盘目录（config.json 的 pytest_dir，相对 backend/）
        self.pytest_dir = Path(__file__).resolve().parent.parent / CONFIG.pytest_dir
        self.pytest_dir.mkdir(parents=True, exist_ok=True)

        # 下行命令登记表（数据源）：静态登记 + 四张目录存储都在 Registry 构造里完成，
        # Proto 只持有它，不再自己拼装条目；下位机命令目录帧到达时经视图并入同一张表。
        self.cmd_table = self.Registry(self)

        # 最新监控帧的下位机原始戳（rx 线程维护；HTTP 线程只读单属性，GIL 原子）。
        # None=还没收到过任何监控值帧。采纳规则：mod 65536 下"领先即采纳"；
        # 断流 >1s 后的第一帧无条件采纳——长掉线/重启恢复时新流的戳在 mod 意义下
        # 可能"落后"，但它是我们手里最新的东西，必须当前沿。连续流中"落后"的帧
        # 只可能是重复帧，不采纳（保守地让各项保持自己的戳）。
        self.latest_stamp_raw: int | None = None
        self.latest_stamp_at: float = 0.0
        # 最近一次收到下位机任意帧的时刻（回收线程判死用；不是监控戳）
        self.last_contact_at: float = 0.0

        # ---------- 订阅状态 ----------

        # 订阅意图和档位都在 MonitorItem 上（tagdict / item.tag）：
        # 意图按 source 分开记，A 断开时只删 A 的意图，不会把 B 一起退订。
        # 三个并发来源：事件循环;HTTP 线程池;重连线池，没有锁会互相覆盖意图。
        self._sub_lock = threading.Lock()
        '''保护 MonitorItem 的 tagdict / item.tag'''

        # ---------- 记录会话：订阅登记 + start_log → end_log 的宽表状态 ----------
        self.log = self.LogState()

        self._stamp_raw = -1
        '''上一帧的原始 uint16'''
        self._stamp_ms = 0
        '''连续的实际时间'''

        # ---------- WebSocket 上位机：广播目标名单 ----------
        # 只在事件循环线程里读写：接入/断开/广播都投到该线程，所以不需要锁。
        self._ws_clients: set[WebSocket] = set()
        '''在线网页连接 {ws1, ws2, ...}：_broadcast_bytes 的发送目标'''

        # ---------- 下行帧队列：本设备链路只有一个写者，所有来源在这里排队串行化 ----------

        # 待发帧 FIFO：多线程入队靠 deque 的原子 append 保序，谁先到谁先发。
        # 唯一消费者是 _tx_loop；断线时整队丢弃。
        self._tx_q: deque[bytes] = deque()
        '''下行帧队列 [frame, ...]，FIFO 出队'''

        # ---------- Response 待确认 ----------
        # 待确认帧存在各自 Data.pending 里（按原 payload 区分同命令字多帧）。
        # _send_tracked 入队即登记，_on_frame 收到 Response 结算，
        # _sweep_acks（_tx_loop 里每轮扫）超时重发；断链时逐条清空（见 _clean_runtime）。
        # 写方有两个线程（rx 结算 / tx 扫描重发），照 _sub_lock 的先例加锁；
        # 临界区只碰表，不做任何 I/O（重发的入队在锁外）。
        self._ack_lock = threading.Lock()
        '''护各 Data.pending 的读写锁（rx 线程结算 vs tx 线程扫描重发）'''
        # ---------- 目录同步 ----------
        # 每张表的 expected_count / resend_rounds 存在各自 cmd_table[cmd] 上；
        # 这里只剩四种目录共享的“最近一次收到目录项”时间戳。
        self._last_column_item_at = 0.0
        '''最近一次收到目录项（四种目录任一）的 time.monotonic()；起新一轮请求时重置'''

        # 身兼两职：守护 _tx_q 的锁 + tx 线程的睡眠/唤醒。
        # enqueue / emergency_stop 入队后 notify；_tx_loop 没帧时 wait 挂起不空转；
        # stop() 靠 notify_all 把它叫醒收尾。

        self._tx_cv = threading.Condition()
        '''Condition：既是 _tx_q 的锁，又是 tx 线程的睡眠/唤醒（wait / notify）'''
        # 唯一下行写线程（start() 里创建，stop() 里 join 收尾）。
        self._tx_thread: threading.Thread | None = None
        '''唯一下行写线程 vex-tx 的 handle（None=未启动；stop() 里 join 收尾）'''
        # tx 线程主循环开关：start() 置 True；stop() 置 False 并 notify，线程才退得出 wait。
        self._running = False
        '''tx 线程主循环开关：start()→True；stop()→False 并 notify'''

        # ---------- 紧急停车 / 脚本中止 ----------

        # 中止旗标。emergency_stop 置位后，脚本在下一次 cmd()/sleep() 的
        # check_abort 处抛错——协作式中止，不杀线程。clear_abort 复位。
        self.abort_event = threading.Event()
        '''脚本协作式中止旗标：emergency_stop 置位 → cmd()/sleep() 的 check_abort 抛错；clear_abort 复位'''

        # 停车命令不在构造时写死：从命令目录 tag 的 SPEC=Stop 位认出来（_on_frame），
        # 固件改了命令表顺序也不怕：停车命令直接按 CmdType.Stop 从 cmd_table 反查，
        # 目录一清自然没有——此时普通动作命令绝不能被当成停车。

        # ---------- 脚本会话互斥（一次只允许一个脚本写） ----------

        # 写权。为什么非有不可：abort 闩锁是全局的且没有所有者，
        # 两个脚本同时在跑时，"晚来的那个调 connect → clear_abort" 会把早来脚本
        # 刚刚吃到的停车解掉——它就在那儿以为自己被停了，实际又开始发命令了。
        # 所以第一步是把"第二个脚本"挡在门外，而不是去修 clear_abort。
        self._lease_lock = threading.Lock()
        '''护写权归属的锁（HTTP 路由可能并发进来）'''
        self._lease_token: str | None = None
        '''当前持有写权的脚本 token；None=没人持有'''

        # ---------- 对外可见的状态 ----------

        # 由 _on_link_status 更新；/api/status 取 .name，WS 状态帧取枚举值。
        self.status: Status = Status.offline
        '''本设备链路状态（Status 枚举；只在对前端输出时转字符串）'''

        # FastAPI 主事件循环（set_loop 在 lifespan 里注入）。
        # rx 线程不能 await：所有 WS 发送都靠 run_coroutine_threadsafe
        # 把协程"投"给这个循环代跑——投完就返回，网页慢不拖收数。
        self._loop: asyncio.AbstractEventLoop | None = None
        '''FastAPI 主事件循环（set_loop 注入）：rx 线程经 run_coroutine_threadsafe 投 WS 发送'''

    # ---------- 下行组帧口：所有业务下行帧的唯一出口 ----------
    def frame_request_column(self, cmd: int, indices: list[int] | None = None) -> bytes:
        """请求一张目录表：indices=None/空=全量，非空=按表下标补发。"""
        idx = list(indices or [])
        if len(idx) > CONFIG.req_list_max:
            raise ValueError(f"补发列表 {len(idx)} 项超上限 {CONFIG.req_list_max}，应改全量重拉")
        return build_frame(cmd, bytes([len(idx)]) + bytes(idx))

    def frame_subscribe(self, index: int, sub: bool, fast: bool) -> bytes:
        """订阅/退订帧：只带 SUB/FAST，下位机保留自己的 GETTER/KIND。"""
        tag = (0b10000000 if sub else 0) | (0b01000000 if fast else 0)
        return build_frame(CmdGet.Subscribe, bytes([index, tag]))

    def frame_set_tunable(self, index: int, value: Any) -> bytes:
        """写调参帧：类型自查本实例调参目录，值固定 8B 定长。"""
        item = self.cmd_table[CmdGet.RequestTunable].item.table[index]
        return build_frame(CmdGet.SetTunable, bytes([index]) + encode_value8(item.type, value))

    def frame_command(self, cmd_index: int, values: list[Any]) -> bytes:
        """动作命令帧：字段类型自查本实例命令目录，按真实宽度紧凑编码。"""
        payload = bytearray()
        for f, v in zip(self.cmd_table[cmd_index].item.fields, values):
            payload.extend(encode_value(f.type, v))
        return build_frame(cmd_index, bytes(payload))

    def frame_key_event(self, index: int, state: int) -> bytes:
        """虚拟按键帧：[index][state]，1=按下 0=抬起。"""
        return build_frame(CmdGet.KeyEvent, bytes([index, state]))

    def frame_ping(self) -> bytes:
        """心跳帧：A5 FF FF。"""
        return build_frame(CmdGet.Ping)
    # ---------- 生命周期 ----------
    
    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """FastAPI lifespan 里注入主事件循环，供链路线程跨线程广播。"""
        # 链路 rx 线程不在事件循环里，没法直接 await ws.send()。
        # 只能把协程"投"给这个 loop 代跑（run_coroutine_threadsafe），
        self._loop = loop

    def start(self) -> None:
        """启动本设备常驻的下行写线程（tx）。"""
        self._running = True
        self._tx_thread = threading.Thread(target=self._tx_loop, name="vex-tx", daemon=True)
        '''target=self._tx_loop:指定线程启动后要执行的函数/方法
           daemon=True:将线程设置为守护线程(Daemon Thread)。
           当程序中所有非守护线程(通常是主线程)都执行完毕时，守护线程会被强制终止'''
        self._tx_thread.start()

    def _resync_link(self) -> None:
        """链路（重新）确立后的全清全拉：目录、快照、订阅档位、在途帧全部重建。

        新链路不携带旧连接的任何状态：换的可能是另一台车，索引含义与目录内容
        都可能不同。订阅意图（各容器的 tagdict）与脚本写权、abort 状态属于“人”的
        意图，不随链路作废，最后按意图补发。
        """
        # 旧链路的在途帧永远等不到响应了：各命令的待确认作废，重拉从头计时。
        # 与 tx 线程的 _sweep_acks 共用 _ack_lock，避免边清边遍历。
        with self._ack_lock:
            for data in self.cmd_table.values():
                data.pending.clear()
        # 监控样本随目录项一起清空
        self.latest_stamp_raw = None
        self.latest_stamp_at = 0.0
        # 旧链路积压的帧一律作废：动作命令可能发给刚重启的另一台车，或索引含义
        # 已变的固件。控制帧也不留——目录请求与订阅在下面立刻重建，留着只会多
        # 发一份重复请求；前端 的调参帧同理（旧链路的值不该带到新链路）。
        with self._tx_cv:
            self._tx_q.clear()
        # 清空四张目录表并重新请求（monitor 保留容器、cmd 只清动作，语义在 _request_table）
        self.refresh_tables()
        # 把聚合后的订阅意图补发给下位机（重连不丢订阅）
        self._restore_subscriptions()

    def _restore_subscriptions(self) -> None:
        """重连后按聚合意图补发订阅。

        下位机重启/重连后自己的订阅表是空的（推送档位不持久化），
        但上位机各页面和脚本的意图还在各容器的 tagdict 里，这里把它重新下发一遍，
        做到"重连不丢订阅"，用户无感。
        """
        with self._sub_lock:
            for idx, c in self.cmd_table[CmdGet.RequestMonitor].item.table.items():
                sub, fast = c.aggregate()
                if sub:
                    self.enqueue(self.cmd_table[CmdGet.Subscribe].build(idx, True, fast))

    # ---------- 目录请求与回放 ----------

    def _request_table(
        self,
        table: dict[int, MenuItem | Registry.Data | str | MonitorItem],
        request_frame: bytes,
    ) -> None:
        """主动拉某张表前先清目录项，避免新旧两轮 burst 混叠。

        比如目录从 20 项变成 18 项：不清的话新 burst 只覆盖前 18 个 index，
        第 19、20 项会作为陈旧残留留在表里，前端就会看到两个已经不存在的项。
        （连上/重连时四张表整体已清，这里管的是运行中主动重拉。）
        按中文名寻址扫表，没有需要同步清空的反查表。
        cmd 表只清下位机发现的动作命令，静态登记保留，
        停车索引随可见项一起归零（派生属性，不需要单独清）。
        """
        if not self.link_ready():
            return  # 未连接不发请求
        if table is self.cmd_table[CmdGet.RequestMonitor].item.table:
            # monitor 表保留容器（订阅意图挂在上面），只清协议目录项
            for c in table.values():
                c.item = None
        elif table is self.cmd_table:
            table.clear_actions()
        else:
            table.clear()
        # 新一轮开始：旧的总项数作废，等本轮的 Response 再来报（未知不是 0）
        data = self.cmd_table[request_frame[1]]
        data.item.expected_count = None
        # 标记目录同步进行中（0 轮）；断流看门狗据此触发缺项对照
        data.item.resend_rounds = 0
        self._last_column_item_at = time.monotonic()
        self._send_tracked(request_frame)  # 登记待确认：收到即回的 Response 结算

    # ---------- 目录完整性对照（OK 带总项数 → 缺项补发） ----------
    def _check_table_complete(self, cmd: int) -> None:
        """目录传完通知到达时，用已登记的表内总项数和实收目录项对照，缺哪项补发哪项。

        expected 由整表请求的"收到即回"（status=0x80，info=1B 表项数）登记；
        触发源是末批那帧无回显的 OK（status=0x00，L=2），不是在收到时立刻对照。
        另一个触发源是 _sweep_column_stall：连续 wait_response_timeout_ms 没有任何目录项到达时，
        也会对进行中的表走同一套对照/补发。
        在 _handle_response 锁外调用（补发要入队新帧）。四种结局：
          无缺失        → 清轮次计数，完事
          缺失 ≤ config.req_list_max → 部分补发（不清表，补齐帧按 index upsert 进现有目录）
          缺失更多       → 全量重拉（清表重启：一次丢这么多项，多半是链路问题）
          轮次超过上限   → 推 GiveUp alert 并放弃——每个补发帧有自己的静默窗口，
                           但"对照→补发→对照"外循环每轮都是新帧、总时长不设限，
                           必须单独数轮次防滚雪球
        """
        data = self.cmd_table[cmd]
        count = data.item.expected_count
        if count is None:
            return  # 本轮表项数还没到
        # 调用方（传完通知 / 断流看门狗）保证 cmd 是目录请求：坏了就该炸，不静默跳过
        table = data.item.table
        base = data.item.start_index
        # 期望键集 = 下标基准起连续 count 个（命令目录按命令字，其余按表下标）
        missing = set(range(base, base + count)) - table.keys()
        if not missing:
            data.item.resend_rounds = None
            return
        rounds = (data.item.resend_rounds or 0) + 1
        if rounds > CONFIG.table_resend_rounds:
            data.item.resend_rounds = None
            logger.warning(
                "%s 补发 %d 轮仍缺 %d 项（如 %s），放弃自动补发，请手动刷新目录",
                data.name, CONFIG.table_resend_rounds, len(missing), sorted(missing)[:8],
            )
            self._push_alert(cmd)
            return
        data.item.resend_rounds = rounds
        if len(missing) <= CONFIG.req_list_max:
            # 补发帧按表下标寻址（固件 req_idx 直接索引表），命令目录要减掉基准
            self._send_tracked(data.build(sorted(k - base for k in missing)))
        else:
            self._request_table(table, data.build())  # 全量重拉：清表重启

    def refresh_tables(self) -> None:
        """清空四张目录表并重新请求"""
        for cmd in self.cmd_table.by_type[CmdType.Column]:
            data = self.cmd_table[cmd]
            data.item.expected_count = None
            data.item.resend_rounds = None
            self._request_table(data.item.table, data.build())

    def stop(self) -> None:
        """停止本设备的下行写线程。顺序：先置标志 → 再唤醒 → 最后 join。

        只关自己的线程；链路的关闭与发现由 TransportBridge 负责。
        少了 notify_all，tx 线程会睡在 Condition.wait 里（虽有 0.1s 超时兜底，但会多卡）。
        """
        self._running = False
        with self._tx_cv:
            self._tx_cv.notify_all()
        if self._tx_thread:
            self._tx_thread.join(timeout=1.0)

    # ---------- 链路回调 ----------
    def _on_link_status(self, state: Status) -> None:
        """链路状态变化回调（TransportBridge 注入）。

        离开 connected 时作废旧链路的命令生命周期（与强制停车同一套清理）；
        重连由桥内探测轮负责，Proto 不需要再自己起线程。
        """
        was_connected = self.status is Status.connected
        self.status = state
        logger.info("链路状态 %s", state.name)
        self._broadcast_bytes(build_frontend_status(state))
        # 连上（含重连）时丢掉旧的展开基准：断连期间下位机时钟与旧基准已不连续
        if state is Status.connected:
            self._stamp_raw = -1
        elif was_connected:
            # 离开 connected：旧链路的命令生命周期全部作废，和强制停车同一套清理
            self._clean_runtime()

    def _clean_runtime(self) -> None:
        """作废当前运行期的命令生命周期：断链与强制停车共用。

        清发送队列、各命令待确认、目录同步轮次、记录会话、帧时间前沿；
        置 abort 并释放写权，让脚本随链路/停车一起停下。
        目录表、订阅意图、设备名属于 前端/人的意图，保留。
        期望数不清：status 已表达失联，留着让 snapshot 仍显示 8/8 而不是 8/?；
        下次拉表的 0x80 会覆盖，_resync_link 也会清。
        """
        self.abort_event.set()
        with self._lease_lock:
            self._lease_token = None
        with self._tx_cv:
            self._tx_q.clear()
            self._tx_cv.notify()
        with self._ack_lock:
            for data in self.cmd_table.values():
                data.pending.clear()
        for cmd in self.cmd_table.by_type[CmdType.Column]:
            self.cmd_table[cmd].item.resend_rounds = None
        with self.log.lock:
            self.log.logging = False
        self.latest_stamp_raw = None
        self.latest_stamp_at = 0.0

    def _on_frame(self, cmd: int, payload: bytes) -> None:
        """FrameParser 解出一完整帧就调这里（在链路 rx 线程里执行）。

        帧边界与校验已由 protocol.FrameParser 完成；这里按命令字做语义解析。
        类型真源是目录表（item.type），不另存类型表；目录项同时带
        完整原始帧，供前端请求目录时回放。
        """
        self.last_contact_at = time.monotonic()
        p = payload
        if cmd in (CmdPost.TunableColumn, CmdPost.MonitorColumn,
                   CmdPost.CMDColumn, CmdPost.KeyColumn):
            self._last_column_item_at = time.monotonic()

        if cmd in (CmdPost.TunableColumn, CmdPost.MonitorColumn):
            # [index][type][tag][名长][名][单位长][单位][值]（布局见 FrameParser._table_frame_len）
            if len(p) < 4:
                return
            index = p[0]
            type_ = p[1]
            tag = p[2]
            name_len = p[3]
            unit_len_at = 4 + name_len
            if len(p) < unit_len_at + 1:
                return
            unit_len = p[unit_len_at]
            value_at = 5 + name_len + unit_len
            if len(p) < value_at:
                return
            name = p[4:unit_len_at].decode("utf-8", errors="replace")
            unit = p[unit_len_at + 1 : value_at].decode("utf-8", errors="replace")
            value = decode_value(p, value_at, type_) if value_size(type_) else 0
            # monitor 项的 value 就是最新样本（目录帧初值 stamp_raw=None）；tunable 项存裸值
            item = MenuItem(
                type=type_, tag=tag, name=name, unit=unit,
                value=MonitorSample(value, stamp_raw=None) if cmd == CmdPost.MonitorColumn else value,
            )
            if cmd == CmdPost.MonitorColumn:
                # 容器可能先于目录存在（前端先发 Subscribe），这里只填协议项
                c = self.cmd_table[CmdGet.RequestMonitor].item.table.setdefault(index, MonitorItem())
                c.item = item        # 档位就在 item.tag 里（目录帧报的是固件当前档位）
                # tagdict 不动：意图还在，目录帧报的 tag 已是固件当前档位
            else:
                self.cmd_table[CmdGet.RequestTunable].item.table[index] = item

        elif cmd == CmdPost.CMDColumn:
            # payload 头 2B 是内容长度，内容从 off=2 起：[命令字][tag][名长][名][参数量][字段...]
            if len(p) < 5:
                return
            off = 2
            index = p[off]
            tag = p[off + 1]
            name_len = p[off + 2]
            name_at = off + 3
            off = name_at + name_len
            if len(p) < off + 1:
                return
            name = p[name_at:off].decode("utf-8", errors="replace")
            field_num = p[off]
            off += 1
            fields: list[ActionInfo.Field] = []
            for _ in range(field_num):
                if len(p) < off + 2:
                    return
                ftype = p[off]
                fname_len = p[off + 1]
                off += 2
                fname = p[off : off + fname_len].decode("utf-8", errors="replace")
                off += fname_len
                fields.append(ActionInfo.Field(type=ftype, name=fname))
            info = ActionInfo(tag=tag, fields=fields)
            # RANGE 置位：后面紧跟每个参数一对 (min,max)，宽度与类型与该字段一致
            if get_bit(tag, 7):
                for f in info.fields:
                    sz = value_size(f.type)
                    if sz == 0 or len(p) < off + 2 * sz:
                        break  # str/other 无范围；或帧被截断
                    f.min = decode_value(p, off, f.type)
                    f.max = decode_value(p, off + sz, f.type)
                    off += 2 * sz
            # 并进唯一下行命令表：type 由 tag 的 SPEC 位派生（Normal/Stop），
            # 停车命令不再是单独的索引列表，全量停车直接扫这张表。
            self.cmd_table[index] = self.Registry.Data(
                name=name,
                build=partial(self.frame_command, index),
                type=CmdType.Stop if get_low(tag, 4) == CmdType.Stop else CmdType.Normal,
                item=info,
            )

        elif cmd == CmdPost.KeyColumn:
            # [index][名长][名]：一项一帧，无内容长度前缀（布局见 protocol FrameParser）
            if len(p) < 2:
                return
            index = p[0]
            name_len = p[1]
            if len(p) < 2 + name_len:
                return
            name = p[2 : 2 + name_len].decode("utf-8", errors="replace")
            self.cmd_table[CmdGet.RequestKeyColumn].item.table[index] = name  # 按键表就是名字本身，不再包一层 dataclass

        elif cmd == CmdPost.MonitorValue:
            # [payloadlen][time 2B]([index][值])×N：类型查监控目录；
            # 遇目录里没有的 index 丢剩余（前缀已解出的照常发）
            if len(p) < 3:
                return
            t_ms = p[1] | (p[2] << 8)
            stamp_ms = self._expand_stamp(t_ms)  # 下位机采样时刻（回绕已展开）
            # 前沿推进（lag_ms 的"最新帧"基准）：mod 65536 下领先即采纳；
            # 断流 >1s 后的第一帧无条件采纳（掉线/重启恢复的新流在 mod 意义下
            # 可能"落后"，但是手上最新）；连续流中"落后"的帧只可能是重复帧。
            stamp_raw = t_ms
            if (self.latest_stamp_raw is None
                    or (stamp_raw - self.latest_stamp_raw) & 0xFFFF < 0x8000
                    or time.monotonic() - self.latest_stamp_at > 1.0):
                self.latest_stamp_raw = stamp_raw
                self.latest_stamp_at = time.monotonic()
            # 顺序过 payload：目录里有的项按登记类型解，遇没有的 index 丢剩余
            off = 3
            while off < len(p):
                idx = p[off]
                c = self.cmd_table[CmdGet.RequestMonitor].item.table.get(idx)
                if c is None or c.item is None:
                    break
                type_ = c.item.type
                value = decode_value(p, off + 1, type_)
                c.item.value = MonitorSample(value, stamp_raw=t_ms)  # 整体替换，值与戳同一拍
                # 记录中 且 该被登记过 → 才落样本。未登记的高频项不会撑爆内存
                if self.log.logging and idx in self.log.reg:
                    self._record(idx, value, stamp_ms)
                off += 1 + value_size(type_)

        elif cmd == CmdPost.Response:
            # 通用响应帧：[L][原话cmd][status][附加段][原话payload]
            self._handle_response(p)
        # Pong：时间戳在 TransportBridge 里已更新，这里无事

    # ---------- 下行 FIFO 队列 ----------

    def link_ready(self) -> bool:
        """本设备自己的链路是否连通；探测中 / 失联中为 False。"""
        return self.proto_id is not None and self.bridge.connected_of(self.proto_id)

    def enqueue(self, frame: bytes) -> bool:
        """所有下行帧的唯一入口（上位机透传、脚本命令、订阅、停车都走这里）。

        统一入队保证本设备链路只有一个写线程（vex-tx），多来源不会同时 write 撕帧——
        CPython 是抢占式线程，这与 V5 固件"协作式不抢占、两写者各用独立缓冲"
        不是一回事，别照搬。返回 False 时 _send_tracked 不登记待确认。

        链路未连接时，动作命令（0x80~0x9F）直接丢弃、不入队——积压到重连后
        再发，可能发给刚重启的另一台车、或索引含义已变的固件。断线后队列里
        已有的帧由出队线程清空，重连后不重发。
        """
        if len(frame) >= 2 and CONFIG.cmd_action_min <= frame[1] <= CONFIG.cmd_action_max and not self.link_ready():
            cmd_entry = self.cmd_table.get(frame[1])
            if cmd_entry is None:
                name = "未登记"
            else:
                name = cmd_entry.name
            logger.warning("链路未连接，丢弃动作命令「%s」（cmd=0x%02X）",name,frame[1])
            return False
        with self._tx_cv:
            self._tx_q.append(frame)
            self._tx_cv.notify()
        return True

    def _send_tracked(self, frame: bytes) -> None:
        """入队并登记待确认：所有固件会回 Response 的下行帧走这里。

        与 enqueue 只差一件事：按原 payload 在该命令的 Data.pending 记一条
        （重发/放弃两个时刻）。Response 到达或超时都据此结算，重发按命令字+payload
        现组帧；同命令字不同 payload 的多帧各自独立，不会被覆盖。
        """
        cmd = frame[1]
        if not self.enqueue(frame):
            return  # 未连接被丢弃：不登记待确认，否则会按超时反复重发一帧永远送不出去的命令
        if not self.link_ready():
            return  # 非动作帧可能刚入队：不登记待确认，断链时由 _clean_runtime 一并清掉
        interval = CONFIG.wait_response_timeout_ms / 1000.0
        deadline = CONFIG.response_deadline_ms / 1000.0
        with self._ack_lock:
            entry = self.cmd_table.get(cmd)
            if entry is None:
                return  # 未登记命令字（前端字节回放）：帧已入队，但没有 Data 可挂待确认
            now = time.monotonic()
            entry.pending[frame[2:-1]] = self.Registry.Data.PendingAck(
                next_retry_at=now + interval,
                expire_at=now + deadline,
            )

    def _push_alert(self, cmd: int) -> None:
        """推一条 giveup 结论帧给前端（前端按 cmd 造文案）。

        与 logger 双写不重复：logger 给后台排查，这帧给操作者即时提示。
        没有客户端时 _broadcast_bytes 自己空转，这里不判断。
        """
        self._broadcast_bytes(build_frontend_alert(cmd))

    def _handle_response(self, p: bytes) -> None:
        """结算一帧 Response（_on_frame 的 Response 分支，rx 线程里执行）。

        结局：
          OK        → 清除待确认
          需补发     → 固件回 retry：立即原帧重发，并重置该帧的两个时钟
          查无此命令 → L=2 且拒绝类 err 3（0xC3）：固件根本不认识这个命令字，否认的是整个命令字
                      → 摘掉该命令字下全部待确认，不重发
          L>2/其余拒绝 → 按回显 payload 只清对应那条（同命令字多帧互不牵连）；
                      L=2 的零参命令 OK/BUSY 等则匹配 (cmd, 空 payload) 那条

        匹配规则：先命中外层命令字，再按回显 payload 匹配内层。
        回显通常就是完整原 payload；固件把它截到 64B 时只是前缀，按唯一前缀结算。
        清除与重发一律用匹配到的完整原 payload，同命令字并发的多帧各清各的。
        只有后端独有的结论才记日志/推 E1：静默超过 response_deadline_ms、
        需补发但无待确认帧、响应帧 L 与实际长度不符。普通 OK/拒绝/重发不记——
        Response 帧本身随链路上行字节透传给前端，它自己解析后就能看见。
        目录请求的 OK 附带 1B 表内总项数：锁外做一次完整性对照，缺项自动补发
        （见 _check_table_complete）。
        回显长度由帧自带的 L 给出（decode_response），不查目录/待确认表；
        因此无待确认帧的回执也能解析并给出可读日志（如 0xC3 命令字未注册）。
        表操作持 _ack_lock；入队/广播/日志在锁外（enqueue 另持 _tx_cv，不嵌套）。
        """
        if len(p) < 3:
            self._push_alert(0)
            return
        echo_cmd = p[1]
        # 这帧前端自己看得见就不双弹；只有"前端等不到帧"的结论才推 giveup 帧
        need_alert = False
        warn: str | None = None
        # 目录"传完通知"到达后做完整性对照：锁内只登记命令字，锁外才执行（要入队新帧）
        table_check: int | None = None
        with self._ack_lock:
            decoded = decode_response(p)
            if decoded is None:
                # L 不符的坏响应不弄丢待确认帧，留给超时重发自愈
                warn = f"Response 帧不一致（L={p[0]} 与实际长度不符），丢弃：{p.hex()}"
                need_alert = True
                resend = None
            else:
                _, echo, status, reason = decoded
                cmd_entry = self.cmd_table.get(echo_cmd)
                inner = cmd_entry.pending if cmd_entry is not None else None
                # key 是匹配到的完整原 payload；echo 可能被固件截断，只用于标签/判空。
                # 精确匹配优先；截断回显按唯一前缀结算，空回显不做前缀匹配。
                key = echo
                entry = None
                if inner is not None:
                    entry = inner.get(echo)
                    if entry is None and echo:
                        hit = [k for k in inner if k.startswith(echo)]
                        if len(hit) == 1:
                            key = hit[0]
                            entry = inner[hit[0]]
                name = cmd_entry.name if cmd_entry is not None else "未登记"
                is_column = echo_cmd in self.cmd_table.by_type[CmdType.Column]
                now = time.monotonic()
                # status → 一句人话，一次 match 分完：低5位只在 bit5=0 时才是 err 号；
                # bit5=1 时是 info 长度-1，按大类给结论，info 由业务层按 cmd 消费
                err = get_low(status, 5)
                match status:
                    case _ if get_low(status, 7) == 0:  # 0x00 / 0x80
                        reason_text = "OK"
                    case RespStatus.retry:
                        reason_text = f"通用重试(内定err#{err})"
                    case RespStatus.xor_error:
                        reason_text = f"校验失败(内定err#{err})"
                    case RespStatus.reject:
                        reason_text = f"通用拒绝(内定err#{err})"
                    case RespStatus.index_error:
                        reason_text = f"下标超表(内定err#{err})"
                    case RespStatus.busy:
                        reason_text = f"忙(内定err#{err})"
                    case RespStatus.cmd_unknown:
                        reason_text = f"命令字未注册(内定err#{err})"
                    case _ if get_bit(status, 6) and not get_bit(status, 5):
                        reason_text = f"未知内定err#{err}"
                    case _ if get_bit(status, 6):
                        reason_text = "拒绝·带附加信息" if get_bit(status, 7) else "需补发·带附加信息"
                    case _:  # 串类：低6位是串长
                        reason_text = reason.decode("utf-8", errors="replace") or "(空)"
                if get_low(status, 7) == 0:
                    if inner is not None:
                        if echo:
                            inner.pop(key, None)  # 有回显：只结算这一条
                        else:
                            inner.clear()         # 无回显：对该 cmd 全部生效（传完通知）
                    if echo_cmd == CmdGet.Subscribe and len(echo) >= 2:
                        self._settle_subscribe(echo[0], echo[1])
                    resend = None
                    # 0x80 是通用容器、不限于目录：只有目录请求才把 info 当表项数登记
                    if (status == RespStatus.ok_info and reason and is_column):
                        self.cmd_table[echo_cmd].item.expected_count = reason[0]
                    # 末批传完通知：0x00 且无回显，触发完整性对照
                    if (status == RespStatus.ok and not echo and is_column):
                        table_check = echo_cmd
                elif not echo and status == RespStatus.cmd_unknown:
                    # 查无此命令：否认整个命令字（不是某一条），整组摘掉，不做 payload 匹配
                    if inner is not None:
                        inner.clear()
                    resend = None
                elif get_bit(status, 7):  # 其余明确拒绝：只清回显 payload 那条
                    if echo_cmd == CmdGet.Subscribe and len(echo) >= 2:
                        self._settle_subscribe(echo[0], None)
                    if inner is not None:
                        inner.pop(key, None)
                    resend = None
                elif entry is None:  # 需补发但无帧可发
                    warn = f"命令 0x{echo_cmd:02X}（{name}）需补发但无待确认帧可发：{reason_text}"
                    need_alert = True
                    resend = None
                elif now >= entry.expire_at:  # 静默窗口耗尽
                    if echo_cmd == CmdGet.Subscribe and len(echo) >= 2:
                        self._settle_subscribe(echo[0], None)
                    inner.pop(key, None)
                    warn = (
                        f"命令 0x{echo_cmd:02X}（{name}）超过 "
                        f"{CONFIG.response_deadline_ms}ms 无固件响应，放弃：{reason_text}"
                    )
                    need_alert = True
                    resend = None
                else:  # 固件回 retry：重置这一帧的记录，按池空余决定是否立即重发
                    # 收到固件响应就是"活得"的证据：两个时钟一起重置，重试次数不设限
                    entry.next_retry_at = now + CONFIG.wait_response_timeout_ms / 1000.0
                    entry.expire_at = now + CONFIG.response_deadline_ms / 1000.0
                    # 有 info 段的 1B 池空余只对目录请求有意义；别的 cmd 复用该 status 时不按空余调度
                    if is_column and reason and echo and reason[0] < echo[0]:
                        # 池里只放下标，空余不够装齐回显的下标：这次不重发，等池空出来由
                        # _sweep_acks 在下一个静默窗口再试；记录已重置，不算超时
                        resend = None
                    else:
                        # 重发必须用完整原 payload：echo 是截断前缀，拿它组帧会缺尾部参数
                        resend = build_frame(echo_cmd, key)
        if warn is not None:
            logger.warning(warn)
        if resend is not None:
            self.enqueue(resend)
        if table_check is not None:
            self._check_table_complete(table_check)
        if need_alert:
            self._push_alert(echo_cmd)

    def _sweep_acks(self) -> None:
        """扫各 Data.pending：静默超过重发间隔就重发，超过静默窗口就放弃（_tx_loop 每轮调）。

        超时重发只重置 next_retry_at，不重置 expire_at；固件回 retry 时由
        _handle_response 同时重置两者。断链时旧链路的待确认逐条作废，
        统一走 _clean_runtime，不留到重连后。
        表操作持 _ack_lock；入队/日志在锁外。
        """
        if not self.link_ready():
            with self._ack_lock:
                has_pending = any(data.pending for data in self.cmd_table.values())
            if has_pending:
                self._clean_runtime()
            return
        with self._ack_lock:
            if not any(data.pending for data in self.cmd_table.values()):
                return
            now = time.monotonic()
            interval = CONFIG.wait_response_timeout_ms / 1000.0
            resends: list[bytes] = []
            giveups: list[tuple[int, bytes]] = []  # (命令字, 原帧)
            logs: list[str] = []
            for cmd, data in self.cmd_table.items():
                inner = data.pending
                for payload, e in list(inner.items()):
                    if now >= e.expire_at:
                        if cmd == CmdGet.Subscribe and len(payload) >= 2:
                            self._settle_subscribe(payload[0], None)
                        del inner[payload]
                        frame = build_frame(cmd, payload)
                        logs.append(
                            f"命令 0x{cmd:02X}（payload {payload.hex() or '空'}）"
                            f"超过 {CONFIG.response_deadline_ms}ms 无固件响应，"
                            f"放弃（帧 {frame.hex()}）"
                        )
                        giveups.append((cmd, frame))
                        continue
                    if now < e.next_retry_at:
                        continue
                    resends.append(build_frame(cmd, payload))
                    e.next_retry_at = now + interval
        for text in logs:
            logger.warning(text)
        for frame in resends:
            if self.abort_event.is_set():
                break  # 急停在收集后清空了待确认表：这些重发帧已作废，别让车又动起来
            self.enqueue(frame)
        for cmd, _frame in giveups:
            # 超时放弃只有后端知道——前端在等一帧永远不会到的回执，不推 alert
            # 的话操作者看到的就是"点了没反应"且没有任何提示
            self._push_alert(cmd)

    def _sweep_column_stall(self) -> None:
        """目录项断流检查：四种目录共享一个时间戳，任一目录项到达都续命。

        有目录同步进行中、且连续 wait_response_timeout_ms 没有任何目录项时，对已拿到期望
        项数的表走一次 _check_table_complete：缺项补发、轮次上限、全量重拉都
        复用"传完通知"那条路径。触发后重置时间戳，下一次断流再进下一轮。
        """
        active = [
            cmd for cmd in self.cmd_table.by_type[CmdType.Column]
            if self.cmd_table[cmd].item.resend_rounds is not None
        ]
        if not active:
            return
        now = time.monotonic()
        if now - self._last_column_item_at < CONFIG.wait_response_timeout_ms / 1000.0:
            return
        self._last_column_item_at = now
        for cmd in active:
            if self.cmd_table[cmd].item.expected_count is None:
                continue  # 表项数还没到，无法对照；等 Response 或下一轮
            self._check_table_complete(cmd)

    def _tx_loop(self) -> None:
        """唯一的下行出队线程：FIFO 取一帧交给桥。"""
        while self._running:
            self._sweep_acks()  # 每轮扫一次待确认超时，空队列下也保证 0.1s 一次
            self._sweep_column_stall()  # 目录项断流超过重发间隔就触发缺项对照
            with self._tx_cv:
                # 队列空只等 0.1s 就退回外层，让 _sweep_acks 继续跑
                if not self._tx_q:
                    self._tx_cv.wait(timeout=0.1)
                if not self._running:
                    break
                if not self._tx_q:
                    continue
                if not self.link_ready():
                    # 断线：积压帧直接丢弃，不留到重连
                    self._tx_q.clear()
                    continue
                frame = self._tx_q.popleft()
            try:
                self.bridge.send(frame, self.proto_id)
            except Exception as e:
                logger.error("写链路失败: %s", e)

    # ---------- WebSocket ----------

    async def attach_frontend(self, ws: WebSocket) -> None:
        """WebSocket 上位机接入：只收二进制协议帧，只发二进制帧。

        接入时推一条 E0 状态帧；目录由前端主动请求，后端用缓存回放。
        """
        await ws.accept()
        self._ws_clients.add(ws)
        await ws.send_bytes(build_frontend_status(self.status))
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is not None:
                    self.from_frontend(data, ws)
        finally:
            self._ws_clients.discard(ws)
            # 该客户端断开后清掉它的订阅意图
            self._drop_client_intent(id(ws))

    def _drop_client_intent(self, conn_id: int) -> None:
        """某页面断开：清掉它的订阅意图，重新聚合后下发 diff。

        这就是为什么订阅要按 source 分开记——否则一个页面关掉，
        会把别的页面正在看的推送一起退订掉。
        """
        source = f"frontend:{conn_id}"
        with self._sub_lock:
            for idx, c in list(self.cmd_table[CmdGet.RequestMonitor].item.table.items()):
                if source in c.tagdict:
                    self._set_intent(idx, source, None)

    def clear_script_intents(self) -> None:
        """脚本进程结束时调用：去掉 script 侧订阅意图并下发 diff，不影响各 前端 客户端。

        与 emergency_stop 的区别：这里只退订，不停车、不置 abort。
        脚本正常跑完时用它把带宽还给上位机。
        """
        with self._sub_lock:
            for idx, c in list(self.cmd_table[CmdGet.RequestMonitor].item.table.items()):
                if "script" in c.tagdict:
                    self._set_intent(idx, "script", None)

    def _set_intent(self, idx: int, source: str, want: tuple[bool, bool] | None) -> None:
        """改某来源的订阅意图（None=删掉该来源）；只有聚合结果变了才下发。

        diff 的基准是「改之前那次聚合」，不是 item.tag（固件已确认档位）：后者
        要等回执才更新，订阅后立刻取消时拿它比会把冲正帧吞掉。调用方必须持
        _sub_lock（这里不再加锁，threading.Lock 不可重入）。
        """
        c = self.cmd_table[CmdGet.RequestMonitor].item.table.setdefault(idx, MonitorItem())
        before = c.aggregate()
        if want is None:
            c.tagdict.pop(source, None)
        else:
            c.tagdict[source] = want
        after = c.aggregate()
        if after != before:
            self._send_tracked(self.cmd_table[CmdGet.Subscribe].build(idx, after[0], after[1]))

    def _settle_subscribe(self, idx: int, tag: int | None) -> None:
        """订阅回执：tag 非 None=OK，把 SUB/FAST 合进 item.tag；None=拒绝/放弃，无事可做。"""
        c = self.cmd_table[CmdGet.RequestMonitor].item.table.get(idx)
        if c is None or tag is None:
            return
        c.merge_tag(tag)

    def from_frontend(self, data: bytes, ws: WebSocket) -> None:
        """上位机发来的原始帧（在 asyncio 事件循环里执行，因为来自 WebSocket）。

        四条处理路径，顺序不能随意换：
          1. Ping       → 直接回 Pong，不转发下位机（语义变了，见下）
          2. 目录请求    → 用缓存回放，不重复打扰下位机
          3. Subscribe  → 聚合 + diff 后才发
          4. 其余        → 原样透传
        """
        if len(data) < 2 or data[0] != CONFIG.frame_head:
            return
        cmd = data[1]
        if cmd == CmdGet.Ping:
            try:
                loop = self._loop
                if loop:
                    asyncio.run_coroutine_threadsafe(ws.send_bytes(self.cmd_table[CmdGet.Ping].build()), loop)
            except Exception as e:
                logger.debug("Ping 回复失败: %s", e)
            return

        # 2) 目录请求 → 按目录项现场重建上行帧回放（N 个页面要目录，下位机只答一轮 burst）
        if cmd in self.cmd_table.by_type[CmdType.Column]:
            table = self.cmd_table[cmd].item.table
            # list() 快照：本方法跑在事件循环线程，而 rx 线程正在目录 burst 里插 key，
            # 直接迭代/排序会撞上 "dictionary changed size during iteration"（R1）。
            # 命令目录只回放动作命令，静态登记不是目录项。
            if cmd == CmdGet.RequestCommand:
                entries = []
                for action_cmd in list(self.cmd_table.by_type[CmdType.Action]):
                    entries.append((action_cmd, self.cmd_table[action_cmd]))
            else:
                entries = list(table.items())
            frames = []
            for k, e in entries:
                it = e.item if isinstance(e, MonitorItem) else e  # monitor 表是容器，取内层协议项
                if it is not None:
                    frames.append(build_column_frame(cmd, k, it))
            if frames:
                try:
                    loop = self._loop
                    if loop:
                        for frame in frames:
                            asyncio.run_coroutine_threadsafe(ws.send_bytes(frame), loop)
                except Exception as e:
                    logger.debug("目录回放失败: %s", e)
            else:
                # 表空了（还没拉过）：真去拉一次。
                # 下位机应答的 burst 会广播到达所有客户端，不用单独回。
                # 按键目录：已有在途 0x06（刚连上的自动重拉、或别的客户端刚触发）
                # 时不再重复下发——连调的第二次 fetchKeys() 等这一轮 burst 即可，
                # 0x06 帧是广播，后到的一方照样收到。
                if cmd == CmdGet.RequestKeyColumn:
                    with self._ack_lock:
                        if self.cmd_table[cmd].pending:
                            return
                self._request_table(table, self.cmd_table[cmd].build())
            return

        # 3) Subscribe → 聚合处理（防多页面互相退订）
        #    帧格式：A5 | Cmd | index | tag | XOR，tag 的 bit7=SUB bit6=FAST
        if cmd == CmdGet.Subscribe and len(data) >= 5:
            idx = data[2]
            sub, fast = MonitorItem.split_tag(data[3])
            with self._sub_lock:
                self._set_intent(idx, f"frontend:{id(ws)}", (sub, fast))
            return

        # 4) 其余透传（动作命令/单项停车/调参写入等：登记待确认，固件回 Response 结算）。
        #    SPEC=Stop 命令字也在这里按普通帧排队，不升级成 STOPALL——STOPALL 只走
        #    HTTP /api/stop，由上位机固定按钮调用，脚本总停走 emergency_stop()。
        self._send_tracked(data)

    def _broadcast_bytes(self, data: bytes) -> None:
        """把下位机原始字节原样推给所有 WS 客户端。

        任意线程可调用：这里只投递协程，名单读写与发送都发生在事件循环线程，
        所以 _ws_clients 不需要锁。某个网页慢不会拖住 rx 线程；发送失败的连接
        会被摘除，下次不再给它推。
        """
        loop = self._loop
        if loop is None:
            return

        async def _send_all() -> None:
            dead = []
            for ws in list(self._ws_clients):
                try:
                    await ws.send_bytes(data)
                except Exception:
                    dead.append(ws)
            for w in dead:
                self._ws_clients.discard(w)

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), loop)
        except Exception as e:
            logger.debug("字节广播失败: %s", e)

    # ---------- 脚本 API ----------

    @staticmethod
    def _name_index(
        table: dict[int, MenuItem | Registry.Data | str | MonitorItem], name: str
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
            if isinstance(e, MonitorItem):
                if e.item is None:
                    continue  # 目录还没到，没有名字可参与匹配
                e = e.item
            n = e if isinstance(e, str) else e.name
            if n == name:
                exact = idx
            elif folded is None and n.lower() == name.lower():
                folded = idx
        return exact if exact is not None else folded


    def resolve_monitor(self, index_or_name) -> int:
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
        if name.isdigit() and int(name) in self.cmd_table[CmdGet.RequestMonitor].item.table:
            return int(name)
        idx = self._name_index(self.cmd_table[CmdGet.RequestMonitor].item.table, name)
        if idx is None:
            raise KeyError(f"监控项不存在: {index_or_name}")
        return idx

    def resolve_tunable(self, index_or_name) -> int:
        """把"index 或中文名"解析成调参项 index；名字最后忽略大小写容错。

        index_or_name: int（直接返回）或 str（数字按 index、否则按调参目录中文名查）
        返回: 调参项 index
        抛错: KeyError 名字不在调参目录里
        """
        if isinstance(index_or_name, int):
            return index_or_name
        name = str(index_or_name)
        # HTTP 传过来的 index 是字符串数字（如 "3"），先按数字解释（与 resolve_monitor 一致）
        if name.isdigit() and int(name) in self.cmd_table[CmdGet.RequestTunable].item.table:
            return int(name)
        idx = self._name_index(self.cmd_table[CmdGet.RequestTunable].item.table, name)
        if idx is None:
            raise KeyError(f"调参项不存在: {index_or_name}")
        return idx

    def resolve_cmd(self, index_or_name) -> tuple[int, Registry.Data]:
        """把"命令字或中文名"解析成 (命令字, 命令数据)；名字最后忽略大小写容错。

        index_or_name: int（命令字，必须是命令目录里的 key）或 str（命令中文名）
        返回: (命令字, Proto.Registry.Data)；命令字就是 cmd_table 的 key，不在数据里重复存
        抛错: KeyError 命令字/名字不在命令目录里
        """
        if isinstance(index_or_name, int):
            if index_or_name not in self.cmd_table.by_type[CmdType.Action]:
                raise KeyError(f"命令字不存在: 0x{index_or_name:02X}")
            return index_or_name, self.cmd_table[index_or_name]
        name = str(index_or_name)
        actions: dict[int, Proto.Registry.Data] = {}
        for cmd, data in self.cmd_table.items():
            if CONFIG.cmd_action_min <= cmd <= CONFIG.cmd_action_max:
                actions[cmd] = data
        idx = self._name_index(actions, name)
        if idx is None:
            raise KeyError(f"命令不存在: {index_or_name}")
        return idx, self.cmd_table[idx]

    def resolve_key(self, index_or_name) -> int:
        """把"按键 index 或中文名"解析成按键表 index；名字最后忽略大小写容错。

        index_or_name: int / 数字字符串（按 index）/ 按键目录中文名
        返回: 按键表 index
        抛错: KeyError 按键不在按键目录里
        """
        if isinstance(index_or_name, int):
            if index_or_name not in self.cmd_table[CmdGet.RequestKeyColumn].item.table:
                raise KeyError(f"按键不存在: {index_or_name}")
            return index_or_name
        name = str(index_or_name)
        if name.isdigit() and int(name) in self.cmd_table[CmdGet.RequestKeyColumn].item.table:
            return int(name)
        idx = self._name_index(self.cmd_table[CmdGet.RequestKeyColumn].item.table, name)
        if idx is None:
            raise KeyError(f"按键不存在: {index_or_name}")
        return idx

    def key_event(self, index_or_name, state: int) -> None:
        """虚拟按键：按按键目录发一条下行 0x05 事件（脚本用）。

        index_or_name: 按键 index(int) 或按键目录中文名(str)
        state        : 1=按下 0=抬起
        返回: 无（成功即不抛异常；state/编号由脚本自己给，不回读）
        抛错: abort 中抛 RuntimeError；按键不存在抛 KeyError；state 非 0/1 抛 ValueError
        """
        self.check_abort()
        if state not in (0, 1):
            raise ValueError(f"state 必须是 0(抬起) 或 1(按下)，实际是 {state!r}")
        idx = self.resolve_key(index_or_name)
        # 与动作命令同等待遇：入队即登记待确认，固件回 Response 才算成，超时原帧重发
        self._send_tracked(self.cmd_table[CmdGet.KeyEvent].build(idx, state))

    def get_column(self, table_kind: str) -> list[MenuItem | Registry.Data | str | None]:
        """按表类型取整张表（/api/column 用）：列表，位置 i 对应 index = base + i。

        base：monitor/tunable/key 是 0，cmd 是 config.cmd_action_min（现值 0x80）——三端共识常量，
        脚本按 0x80 + i 还原命令字，不必在项里重复存 index。空缺位置放 None。
        目录表是下位机编译期定死的，这个接口只用于确认表长什么样，不承载运行时发现；
        目录没到齐时读它没有意义。
        """
        t = table_kind.lower()
        if t in ("monitor", "mon"):
            # 对外只暴露内层协议项（None 占位 = 目录还没到这一项），容器不出现
            table, base = {k: v.item for k, v in self.cmd_table[CmdGet.RequestMonitor].item.table.items()}, 0
        elif t in ("tunable", "tun"):
            table, base = self.cmd_table[CmdGet.RequestTunable].item.table, 0
        elif t in ("cmd", "command", "commands"):
            table = {
                cmd: data
                for cmd, data in self.cmd_table.items()
                if CONFIG.cmd_action_min <= cmd <= CONFIG.cmd_action_max
            }
            base = CONFIG.cmd_action_min
        elif t in ("key", "keys"):
            table, base = self.cmd_table[CmdGet.RequestKeyColumn].item.table, 0
        else:
            raise ValueError("type 必须是 monitor | tunable | cmd | key")
        # list() 快照：HTTP 线程读、rx 线程目录 burst 写（R1）
        snap = list(table.items())
        if not snap:
            return []
        out: list[MenuItem | Proto.Registry.Data | str | None] = [None] * (max(k for k, _ in snap) - base + 1)
        for k, e in snap:
            i = k - base
            if 0 <= i < len(out):
                out[i] = e
        return out

    def _mon_name(self, idx: int) -> str:
        """监控项显示名：目录里有就用中文名，目录还没到就用 index 字符串兜底。"""
        entry = self.cmd_table[CmdGet.RequestMonitor].item.table.get(idx)
        # 容器恒存在（意图可能先于目录），所以判 item 而不是判 entry
        return entry.item.name if entry and entry.item else str(idx)

    def read_item(self, index_or_name) -> dict:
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
        重锚（latest_stamp_at 随之刷新），晶振 ppm 级误差 × 秒级间隔 = 微秒级，
        可忽略。心跳（300ms 无 Pong 判掉线）仍是链路活性判据，与 lag 报旧
        互为见证，不是替代关系。
        """
        idx = self.resolve_monitor(index_or_name)
        c = self.cmd_table[CmdGet.RequestMonitor].item.table.get(idx)
        if c is None or c.item is None:
            raise KeyError(f"监控项尚无数据（先 push 订阅再 read）: {index_or_name}")
        entry = c.item
        s = entry.value
        # lag_ms：落后前沿多少 ms（mod 65536 相减，回绕/长间隔都精确）。
        # 前沿 = 最后采纳帧的固件戳 + 此后流逝的 PC 时间（外推，封顶 60s 防绕圈）：
        # 正常流里前沿每 10ms 就被新帧重锚，外推量 ≈0，lag 是纯相对差 ∈[0,80]
        # （低速项上限），免疫传输延迟；链路冻结时前沿钉住不动，外推让 lag
        # 随 PC 时间增长——300ms 后报旧，链路冻结时不存在"没人报旧"的窗口。
        lag_ms = None
        if s.stamp_raw is not None and self.latest_stamp_raw is not None:
            elapsed_ms = min(
                (time.monotonic() - self.latest_stamp_at) * 1000.0,
                CONFIG.fw_lag_extrapolate_cap_ms,
            )
            lag_ms = float((self.latest_stamp_raw + int(elapsed_ms) - s.stamp_raw) & 0xFFFF)
        return {
            "index": idx,
            "name": entry.name,
            "value": s.value,
            "unit": entry.unit,
            "lag_ms": lag_ms,
        }

    def read_items(self, keys: list, missing_ok: bool = False) -> list[dict]:
        """多项当前值，一次返回（看门狗一轮要看 x/y/yaw，避免连发三个请求）。
        missing_ok=True 时跳过还没有数据的项（不抛 404），供批量轮询用。"""
        if not missing_ok:
            return [self.read_item(k) for k in keys]
        out = []
        for k in keys:
            try:
                out.append(self.read_item(k))
            except KeyError:
                continue
        return out

    def sub(
        self,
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
        idx = self.resolve_monitor(index_or_name)
        kind = kind.lower()
        entry = self.cmd_table[CmdGet.RequestMonitor].item.table.get(idx)
        name = entry.item.name if entry and entry.item else None   # 目录没到就没有名字，别编空串
        result = {"index": idx, "name": name, "push": None, "log": None}

        if kind in ("push", "both"):
            use_fast = bool(fast) if fast is not None else on
            with self._sub_lock:
                self._set_intent(idx, "script", (on, use_fast))
            result["push"] = {"sub": on, "fast": use_fast}

        if kind in ("log", "both"):
            if on:
                self.log.reg.add(idx)
                # 正在记录时新登记的项不进本段（本段列集合在 start_log 已定死，见那里）。
                # 不抛错——sub 的返回值没有承载这个信息的字段，抛错会打断本就正确的
                # 订阅动作；但静默不记太坑，所以在后端日志里留一条。
                if self.log.logging and idx not in self.log.col_of:
                    logger.warning("记录期间新登记 %s：不进本段（列集合在 start_log 已定死），"
                                   "要记它请重新 start_log", self._mon_name(idx))
                # 日志要有数据可记：不是高速推送就自动提升（前提/提升二选一，统一提升）
                if kind == "log":
                    if not entry.is_fast():
                        with self._sub_lock:
                            self._set_intent(idx, "script", (True, True))
                        result["push"] = {"sub": True, "fast": True}
            else:
                self.log.reg.discard(idx)
            result["log"] = on

        return result

    def suggest_chart(self, groups, note: str = "", source: str = "") -> dict:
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
            parsed.append([self.resolve_monitor(item) for item in g])
        if not any(parsed):
            raise ValueError("空建议（所有组都是空的）不推：那只会把上位机的曲线清光")

        sug_id = uuid.uuid4().hex[:8]
        self._broadcast_bytes(build_frontend_chart_suggest(parsed, source, note))
        logger.info("推曲线建议 %s：%d 组（source=%s）", sug_id, len(parsed), source or "-")
        return {"id": sug_id}

    def emergency_stop(self) -> dict:
        """STOPALL：作废当前命令生命周期 + 下发所有停车命令字。

        与断链共用 _clean_runtime；差别只在停车帧要发出去（断链时没有链路可发）。
        没登记 SPEC=Stop 命令字时退化成只停脚本。
        """
        self._clean_runtime()
        stop_idxs = [
            cmd for cmd in self.cmd_table.by_type[CmdType.Action]
            if self.cmd_table[cmd].type is CmdType.Stop
        ]
        for stop_idx in stop_idxs:
            self._send_tracked(build_frame(stop_idx, b""))  # 停车帧也要确认：收不到必须重发
        return {"cmd_index": stop_idxs[0] if stop_idxs else None}

    def clear_abort(self) -> None:
        """复位中止闩锁，让下一次写不再抛错——**只做这一件事**。

        不清发送队列、不重发也不撤回已发出的停车帧、不动电机状态、不改订阅。
        它是「允许继续」的解锁，**不是「取消刚才那次停车」**：停过的车不会因为
        调它就自己走起来，已经丢掉的脚本队列也回不来。

        为什么必须有人显式清：旗标是**全局的、没有所有者**，后端不知道上一个脚本
        是不是已经死了——Ctrl+C/异常退出时就那么闩着，下一个脚本第一条 cmd()
        直接吃 409。BackendLink.connect() 里已经自动清一次（见那里注释），
        用 with BackendLink(...) 的正常脚本不必自己调这个函数。
        """
        self.abort_event.clear()

    # ---------- 脚本写权（一次一个脚本） ----------

    def claim_script(self, token: str) -> None:
        """领写权。同一个 token 重复调不冲突；别人占着 → 抛 RuntimeError（路由层转 409）。

        领权即新脚本接入：上一段记录缓冲作废，免得新脚本没 start_log 就 calc/print
        读到旧脚本的样本。断线时缓冲不清，留给外部手动导出。
        """
        with self._lease_lock:
            if self._lease_token is None or self._lease_token == token:
                self._lease_token = token
                with self.log.lock:
                    self.log.logging = False
                    self.log.row = 0
                    self.log.dropped = 0
                return
        raise RuntimeError(
            "写权被另一个脚本占着。请先让它 release；"
            "或者在上位机按停车（会中止该脚本并释放写权）。"
        )

    def release_script(self, token: str) -> None:
        """还写权。不是自己的就什么都不做——够用了，这里不需要报错来提醒谁。"""
        with self._lease_lock:
            if self._lease_token == token:
                self._lease_token = None

    def require_script(self, token: str | None) -> None:
        """写路径准入：每次被保护的请求都要过这一关。

        三种结果：没人持有 → 顺手把写权给这个 token（第一个写的人就是持有者）；
        自己就是持有者 → 放行；别人持有 → 抛 PermissionError（路由层转 409）。
        """
        with self._lease_lock:
            if self._lease_token is None:
                if token is None:
                    return          # 匿名 + 无人持有：放行（curl 手测不受影响）
                self._lease_token = token
                # 隐式领权（VexScript 不调 connect）也要清上一段记录，同 claim_script
                with self.log.lock:
                    self.log.logging = False
                    self.log.row = 0
                    self.log.dropped = 0
                return
            if self._lease_token == token:
                return
            raise PermissionError(
                "写权被另一个脚本占着（token=%s）。"
                "请先让它 release，或在上位机按停车（会中止该脚本并释放写权）。"
                % self._lease_token)

    def check_abort(self) -> None:
        """中止检查点：abort 置位就抛 RuntimeError，供脚本在命令/等待处调用。

        抛错: RuntimeError 已停车（上位机按了停车），需 clear_abort() 才能继续
        """
        if self.abort_event.is_set():
            raise RuntimeError("已紧急停车 / 脚本被中止（调 clear_abort 后才能继续）")

    def cmd(self, index_or_name, *args) -> None:
        """按命令目录发一条命令（脚本主力写接口）。

        三道严格校验：
          · 参数个数必须与目录完全一致 —— 少给不静默补 0（补 0 可能触发未预期动作），
            多给说明调用方写错了
          · 参数类型必须符合目录字段声明 —— 数值字段只收 int/float，Color 字段只收
            "#RRGGBB" 字符串；字符串/None/列表/布尔一律 400，不静默编 0
          · 目录里带取值范围（tag bit7）的字段做越界拦截 —— 别把车开到量程外
        这几处报错请照着改，不要绕过去。
        """
        self.check_abort()
        cmd_byte, cmd_data = self.resolve_cmd(index_or_name)
        fields = cmd_data.item.fields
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
        self._send_tracked(self.cmd_table[cmd_byte].build(values))

    def set_tunable_value(self, index_or_name, value) -> None:
        """写一个调参项（脚本用）：类型从目录查、值按 8B 定长组帧、FIFO 入队。

        index_or_name: 调参项 index(int) 或中文名(str)
        value        : 要写入的值
        返回: 无（成功即不抛异常；确认走通用 Response，生效值由目录重查）
        抛错: abort 中抛 RuntimeError；名字不存在抛 KeyError；值类型不符抛 ValueError
        """
        self.check_abort()
        idx = self.resolve_tunable(index_or_name)
        item = self.cmd_table[CmdGet.RequestTunable].item.table[idx]
        # 与 proto.cmd 同一把尺子按目录声明类型校验：数值项只收 int/float、
        # Color 项只收 "#RRGGBB" 字符串。字符串/None/列表一律 400，
        # 不再静默编 0——静默 0 会把笔误伪装成"生效且值为 0"
        check_value_type(f"调参项[{item.name}]", item.type, value)
        self._send_tracked(self.cmd_table[CmdGet.SetTunable].build(idx, value))

    # ---------- 记录会话 ----------
    # 一段 = 一次 start_log → end_log。脚本在段内发命令、段末取整段数据；
    # 后端不切窗口，样本时间戳是"相对本段零点（start_log）的毫秒"，零点取的是下位机时刻：
    # 用采样时刻而非 PC 到达时刻，扫参/微分才不受 USB 批量到达与本机调度抖动影响。
    # 相对时间自足：脚本关心的是"发完命令后这 0.4 秒怎么样"，也免了跟系统时钟、NTP 打交道。

    def _expand_stamp(self, raw: int) -> int:
        """把下位机 uint16 时间戳展开成连续毫秒（与前端 expandStamp 同构）。

        相邻帧取无符号差分累加：差分小于半圈算前进，否则算回退一整圈。
        只要相邻两帧间隔 < 32.7s 就成立（掉线收车的几百毫秒远够）。
        """
        if self._stamp_raw >= 0:
            diff = (raw - self._stamp_raw) & 0xFFFF
            self._stamp_ms += diff if diff < 0x8000 else diff - 0x10000
        self._stamp_raw = raw
        return self._stamp_ms

    def _record(self, idx: int, value: Any, stamp_ms: int) -> None:
        """记一条样本到宽表；超过 config.json 的 max_frames 丢新帧（防脚本忘 end_log 吃光内存）。

        丢新不丢旧：保留的是从 start_log 开始的完整一段，
        对"扫参看趋势"更有用；丢尾部只是少记后面一点。

        行定位：与本行时刻相差 ≤ config.json 的 same_tick_ms 就并入本行（同一拍），否则新开一行。
        这样"行 = 拍"在写入时就定死了，导出和统计都不用再对齐。
        """
        col = self.log.col_of.get(idx)
        if col is None:
            # 本段没登记这一项（记录期间新登记的不进本段，见 start_log）。
            # 调用点已按 log.reg 过滤过，走到这里只会是"记录中新登记"这一种情况。
            return
        with self.log.lock:
            # logging / log.stamp0 都必须在锁内读：start_log 会在锁内重置零点并复位写指针，
            # 若在锁外算 t，就可能拿旧零点算出巨大时间戳落进新一段。
            if not self.log.logging:
                return
            # 时间轴零点：start_log 那一刻的下位机时刻。样本里的 t 都是相对它的毫秒数
            t = stamp_ms - self.log.stamp0
            # 矩阵只装数：Color 解码成 "#rrggbb" 字符串，这里转回 0xRRGGBB 整数。
            # decode_value 本身不改——那个字符串是给前端直接显示的（三端契约）。
            if isinstance(value, str):
                value = int(value[1:], 16) if value[:1] == "#" else float("nan")
            row = self.log.row - 1
            if row < 0 or abs(t - self.log.t[row]) > CONFIG.same_tick_ms:
                if self.log.row >= CONFIG.max_frames:
                    self.log.dropped += 1
                    return
                row = self.log.row
                self.log.row += 1
                self.log.t[row] = t
            self.log.mat[row, col] = value

    def start_log(self) -> None:
        """开始记录：按此刻的 log.reg 定死本段列集合，复位写指针，并以此刻为零点。

        **一段记哪些项，在 start_log 这一刻就定死**，之后 sub(x,'log') 新登记的项
        **不进本段**（只影响下一段）。换项要重新 start_log——现有脚本本来就是
        "sub 一次 → 循环里反复 start_log"，所以这条不增加任何负担。

        为什么不允许中途加列：加列要 np.concatenate 整块拷贝矩阵，而 _record 跑在
        rx 线程上、100Hz 每帧只有 10ms。实测 5000 行（= config.json 的 max_frames）规模单次
        grow 1.99~2.71 ms，头几帧新 index 集中到达时一帧能占掉 13.5 ms（帧预算的
        135%）——直接打穿链路接收。把建表放到 start_log（HTTP 线程）里，热路径上
        就只剩一次 dict 查列号 + 一次标量赋值。
        """
        with self.log.lock:
            if not self.log.reg:
                # 空登记集合会建出 0 列的矩阵，整段什么都记不到且毫无提示——
                # 与其让脚本拿到一份空 csv 再猜，不如在这里就报错。
                raise ValueError("还没登记要记录的项：先 sub(项名, 'log'/'both') 再 start_log")
            # logging 也要在锁内打开：rx 线程按它判断样本归哪一段，
            # "定列 + 置零点 + 复位写指针 + 开始收样本"必须是同一个原子步骤
            self.log.col_idx = sorted(self.log.reg)
            self.log.col_of = {i: c for c, i in enumerate(self.log.col_idx)}
            self.log.dropped = 0
            self.log.stamp0 = self._stamp_ms  # 零点取当前下位机时刻，样本 t 都相对它
            self.log.logging = True
            # 缓冲复用：只在列数变了才重建。上一段的数据留在行号 ≥ log.row 的位置，
            # 永远读不到，所以不用清——清一遍 5000×N 是纯浪费。重建走 HTTP 线程。
            width = len(self.log.col_idx)
            if self.log.mat is None or self.log.mat.shape[1] != width:
                self.log.mat = np.full((CONFIG.max_frames, width), np.nan)
                # 时刻是整数毫秒（下位机 uint16 戳展开后相减），别让 np.zeros 默认抬成 float64
                self.log.t = np.zeros(CONFIG.max_frames, dtype=np.int64)
            self.log.row = 0

    def end_log(self) -> dict:
        """结束记录：锁内一并关掉收样本并数样本，返回本段总数与丢弃数。"""
        # 两件事一起在锁内做完：关掉收样本、数样本。
        # rx 线程可能正卡在"过了 logging 检查、等锁写格子"那一步，锁住数才不会边读边写
        with self.log.lock:
            self.log.logging = False
            return {"samples": self.log.samples(), "dropped": self.log.dropped}

    def _log_indices(self, names) -> list[int]:
        """把查询参数解析成一组**列号**（不是 index）：列号 ↔ index 见 log.col_idx。

        names: None（本段有数据的全部列）/ 单个 name 或 index / name、index 混合的列表
        本段没登记的项查不到列号，静默跳过——导出一份"没记的项"没有意义。
        """
        if names is None:
            with self.log.lock:
                return self._log_used_cols()
        if isinstance(names, (str, int)):
            names = [names]
        out = []
        for n in names:
            col = self.log.col_of.get(self.resolve_monitor(n))
            if col is not None:
                out.append(col)
        return out

    def _log_used_cols(self) -> list[int]:
        """本段至少有一个非空样本的**列号**（升序）。调用方须持 log.lock。"""
        if self.log.row == 0:
            return []
        used = ~np.isnan(self.log.mat[: self.log.row]).all(axis=0)
        return [int(c) for c in np.nonzero(used)[0]]

    def log_frame(self, names=None):
        """取整段记录为 pandas 宽表：行 = 拍，列 = 监控项中文名，格 = 值，NaN = 该拍缺。

        这是记录数据的唯一取用形态。行在 _record 写入时就按拍对齐好了，
        所以 csv / 图 / calc 都直接吃它，不再有"打散成长表 → 再分桶重组"的中间层。
        实测（50 项 × 5000 帧 = 250k 样本）取这一步：旧 57.9 ms（物化 250k 个
        LogRow 再排序分桶）→ 新 2.2 ms（矩阵切片 + DataFrame）。注意这只是"取数"，
        落盘那 117 ms（to_csv 250k 个格子）新旧都要付，省不掉。

        names: None（本段有数据的全部项）/ 单个名字或 index / 混合列表。
        无 HTTP 路由——脚本取数据走 /api/log/print。
        """
        import pandas as pd  # 延迟导入：与 matplotlib 同例，不导出就没人付这 368 ms

        idxs = None if names is None else self._log_indices(names)  # 名字解析在锁外
        with self.log.lock:
            n = self.log.row
            t = self.log.t[:n].copy() if n else np.zeros(0, dtype=np.int64)
            mat = self.log.mat[:n, :].copy() if n else np.zeros((0, 0))
            if idxs is None:
                idxs = self._log_used_cols()
            col_idx = list(self.log.col_idx)     # 本段列号 → index，锁内快照
        idxs = [c for c in idxs if c < len(col_idx)]
        cols = [self._mon_name(col_idx[c]) for c in idxs]
        if n == 0 or not cols:
            return pd.DataFrame(np.zeros((0, len(cols))), columns=cols,
                                index=pd.Index([], name="t_ms"))

        df = pd.DataFrame(mat[:, idxs], columns=cols)
        df["_t"] = t
        # 行合并兜底：_record 只跟"上一行"比，同一拍的样本若到达顺序被打乱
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
        return df.set_index(pd.Index(t, name="t_ms"))

    def calc(self, expr: str, agg: str = "") -> dict:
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
        （_record 按 ± same_tick_ms 定行），所以这里直接在整列上做算术。
        某一拍缺项 → 该拍算出 NaN → 聚合时跳过，不整段报错。

        项的取值来源：有历史序列的（已登记 + 本段有样本）逐点参与运算；
        没有历史的（未登记的低速项）只有当前值，全程用这一个值，并在 missing 里标出。

        解析走 ast 白名单，不做 eval 任意代码。
        """
        import ast
        import math
        import operator as op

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
            self.resolve_monitor(n)   # 不存在会抛 KeyError

        def _is_seq(v) -> bool:
            """是否逐点序列（pandas Series / numpy 数组），而不是一个标量。"""
            return isinstance(v, np.ndarray) or hasattr(v, "to_numpy")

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
        df = self.log_frame()

        # 取各项：本段有序列的用整列，没有的用当前值
        seq, single, missing = {}, {}, {}
        for n in set(names):
            if n in df.columns:
                seq[n] = df[n]
            else:
                c = self.cmd_table[CmdGet.RequestMonitor].item.table.get(self.resolve_monitor(n))
                s = c.item.value if c and c.item else None
                if s is None or s.stamp_raw is None:
                    # 目录还没到 / 只有目录初值没推送过，不能当实测值参与运算
                    missing[n] = "没有任何取值"
                else:
                    single[n] = float(s.value)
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
            arr = np.asarray(res, dtype=float)
            # inf 是溢出/除零，是算错了，整段报错；NaN 是这一拍缺输入，跳过这一拍
            # （等价于旧实现"本拍缺项就跳过"）——两者不能混为一谈。
            if np.isinf(arr).any():
                raise ValueError("运算结果不是有限实数（检查过大的乘除与指数）")
            arr = arr[~np.isnan(arr)]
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

    def print_log(self, path: str | None = None, index_or_name=None,
                  csv: bool = True, meta: bool = False, plot: bool = False) -> dict:
        """导出记录：csv / json 语义头 / png 三种产物按开关组合。

        合法组合恰好 5 种：csv、csv+meta、png、png+csv、png+csv+meta。
        meta 是 csv 的语义快照（单位/登记项/丢帧数/时间轴说明），脱离 csv 没意义，
        所以 meta=True 且 csv=False 直接抛 ValueError；三个开关全 False 同样拒绝。
        path 是**基名**，不带后缀：产物按 <基名>.csv / <基名>.meta.json / <基名>.png 派生。
        不传 path 则默认落 pytest/probe_data/log_<时间戳>（基名），只出 csv。

        index_or_name：只导出这几项（中文名或 index，可混）；None = 导出全部登记项。
        记录缓冲在 end_log 之后仍在（下次 start_log 才清），所以可以换组合反复导出。
        """
        if not (csv or plot):
            raise ValueError("至少要导出 csv 或 png")
        if meta and not csv:
            raise ValueError("json 语义头只能跟 csv 一起导出")

        base = Path(path) if path else (
            self.pytest_dir / "probe_data" / f"log_{datetime.now():%Y%m%d_%H%M%S}"
        )
        if not base.is_absolute():
            # 相对路径一律归到 probe_data，不随后端进程的工作目录漂移
            base = self.pytest_dir / "probe_data" / base
        base.parent.mkdir(parents=True, exist_ok=True)

        df = self.log_frame(index_or_name)
        files: dict[str, str] = {}
        columns: list[str] = []
        missing: dict[str, int] = {}
        if csv:
            target = base.with_name(base.name + ".csv")
            columns, missing = self._write_csv(target, df)
            files["csv"] = str(target)
        if meta:
            target = base.with_name(base.name + ".meta.json")
            self._write_meta(target, df)
            files["meta"] = str(target)
        if plot:
            target = base.with_name(base.name + ".png")
            self._write_plot(target, df)
            files["png"] = str(target)

        return {
            "path": str(base),
            "files": files,
            "samples": int(df.notna().to_numpy().sum()),
            "dropped": self.log.dropped,
            "columns": columns,
            "missing": missing,
        }

    def _write_meta(self, target: Path, df) -> None:
        """CSV 的语义快照：每列单位/类型、本段登记全集、丢帧数、时间轴含义。

        数据本体只在 CSV 里，这里不重复存样本；samples 由 CSV 一数就有。
        """
        cols = []
        for name in df.columns:
            idx = self._name_index(self.cmd_table[CmdGet.RequestMonitor].item.table, name)
            c = self.cmd_table[CmdGet.RequestMonitor].item.table.get(idx) if idx is not None else None
            item = c.item if c else None
            cols.append({
                "index": -1 if idx is None else idx,
                "name": name,
                "unit": item.unit if item else "",
                "type": item.type if item else None,
            })
        meta = {
            "created": datetime.now().isoformat(timespec="seconds"),
            "dropped": self.log.dropped,
            "t_ms": "相对 start_log 零点的整数毫秒；每行一拍",
            "registered": [
                {"index": i, "name": self._mon_name(i)} for i in sorted(self.log.reg)
            ],
            "columns": cols,
        }
        with open(target, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)

    def _write_csv(self, target: Path, df) -> tuple[list[str], dict[str, int]]:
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

    def _write_plot(self, target: Path, df) -> None:
        """按监控项作图并导出图片，横轴为相对本段零点的秒。

        一个单位一个子图、各自独立 y 轴：电压(0~12V)和电流(0~0.5A)共用一个 y 轴时，
        电流会被压成贴底的直线，看不出任何起伏。子图上下排列、共享 x 轴，便于对齐看相位。

        matplotlib 延迟导入——不画图的后端无需安装它。
        """
        import matplotlib

        matplotlib.use("Agg")  # 后端无 GUI，必须用非交互后端
        import matplotlib.pyplot as plt

        # 监控项多是中文名，Windows 常见中文字体兜底，避免图例变成方块
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
        plt.rcParams["axes.unicode_minus"] = False

        # 按单位分组（保序：目录里先出现的单位在上）
        by_unit: dict[str, list[str]] = {}
        for name in df.columns:
            idx = self._name_index(self.cmd_table[CmdGet.RequestMonitor].item.table, name)
            u = self._mon_unit(-1 if idx is None else idx) or "值"
            by_unit.setdefault(u, []).append(name)

        n = max(1, len(by_unit))
        fig, axes = plt.subplots(n, 1, figsize=(12, 3.0 * n), sharex=True, squeeze=False)
        t = df.index.to_numpy() / 1000.0
        for i, (u, cols) in enumerate(by_unit.items()):
            ax = axes[i][0]
            for c in cols:
                # 缺样本的拍是 NaN，matplotlib 会断线而不是连成直线——正是要的效果
                ax.plot(t, df[c].to_numpy(), linewidth=1, label=c)
            ax.set_ylabel(u)
            ax.grid(True, alpha=0.3)
            ax.legend(loc="upper right", fontsize=7, ncol=3)
        axes[-1][0].set_xlabel("t / s（相对本段零点）")
        fig.tight_layout()
        fig.savefig(target, dpi=120)
        plt.close(fig)

    def _mon_unit(self, idx: int) -> str:
        """监控项单位（目录里带的，如 V / A / pct）；查不到返回空串。"""
        c = self.cmd_table[CmdGet.RequestMonitor].item.table.get(idx)
        return c.item.unit if c and c.item else ""

