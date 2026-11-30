"""协议与数据存储结构 + Proto 协议会话实例（对应固件 communication.h 的 USB_Comm）。"""
import asyncio
import logging
import struct
import threading
import time
import uuid
from collections import deque
from functools import partial
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

import numpy
from fastapi import WebSocket

from .config import CONFIG

logger = logging.getLogger("vex.protocol")
# ---------- 命令字 ---------
class CmdPost(IntEnum):
    """主控 → 上位机；四张目录帧集中在 0~3，与下行目录请求同号"""

    TunableColumn = 0  # 一项一帧
    MonitorColumn = 1  # 一项一帧
    CMDColumn = 2  # 一项一帧
    NormalColumn = 3  # 一维名称表：[id][index][名称长度][名称]；id=0x03 按键，0xA0~0xDF 枚举码表
    MonitorValue = 4  # payload: [payloadlen][time 2B]([index][值])×N
    Response = 5  # payload: [L][原话cmd][status][附加段][原话payload]

    Alert = 0xE1
    ChartSuggest = 0xE2

    Discovery = 0xFE  # 发现期 1Hz 自报；连上后可带名字登记一次
    Pong = 0xFF

class CmdGet(IntEnum):
    """上位机 → 主控；目录请求统一成一个命令字，请求哪张表由 payload 里的 id 决定"""
    RequestColumn = 0  # payload: [payloadlen][id][index...]；payloadlen=0 清单+全量拉满
    Subscribe = 1  # payload: [index][tag]
    SetTunable = 2  # payload: [index][8B 定长值]
    KeyEvent = 3  # [index][state]，1=按下 0=抬起；同电平重发按幂等忽略
    Ping = 0xFF

# 所有上行协议命令的中文名（终端/告警显示用）
cmd_post_name_dict = {
    CmdPost.TunableColumn: "调参项目录",
    CmdPost.MonitorColumn: "监控项目录",
    CmdPost.CMDColumn: "动作命令目录",
    CmdPost.NormalColumn: "名称目录",
    CmdPost.MonitorValue: "监控值",
    CmdPost.Response: "响应",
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

# ---------- 位运算 ----------
def get_bit(v: int, n: int) -> int: # n是最低位算起
    return (v >> n) & 1

def get_low(v: int, n: int) -> int:
    return v & ((1 << n) - 1)

class RespStatus(IntEnum):
    ''' 
    通用响应帧（CmdPost.Response）
    帧格式: A5 | 05 | L | 原话cmd | status | 附加段 | 原话payload | XOR
    L 覆盖本字节之后到校验前的全部字节（最小 2 = 原话cmd + status），收 1B 即定帧长。
    status 固定在 p[2]。附加段长度由 status 位运算得出，帧里不带 [len]：
    0x00                   0B
    0x80                   [1B len][变长 data]，通用容器、不限于目录（唯一自描述分支）
    串类                    status & 0x3F（裸串）
    内定err·bit5=0         0B（纯裸 status，低5位 = err号）
    内定err·bit5=1         (status & 0x1F) + 1（定长 info，低5位是长度-1）
    原话payload 在帧尾、只做 ACK 匹配
    0x00 OK 无 info / 0x80 OK+info 容器
    0x01~0x3F 需补发+串类 / 0x81~0xBF 明确拒绝+串类
    0x40~0x5F 需补发+内定err·无info / 0xC0~0xDF 拒绝+内定err·无info
    0x60~0x7F 需补发+内定err·有info / 0xE0~0xFF 拒绝+内定err·有info
    '''
    ok = 0x00           # OK（无 info 段）
    retry = 0x40         # 需补发·通用
    xor_error = 0x41     # 需补发·校验失败（回显字节可疑，仅作线索）
    retry_info = 0x60    # 需补发·有 info（1B：本次已受理几项，少于请求数=池满）
    ok_info = 0x80       # OK + [1B len][变长 data] 通用容器
    reject = 0xC0        # 拒绝·通用
    index_error = 0xC1   # 拒绝·下标超表——该做的是刷目录
    busy = 0xC2          # 拒绝·忙——该等当前动作跑完
    cmd_unknown = 0xC3   # 拒绝·命令字未注册——重发无意义，收到即终局
    reject_info = 0xE0   # 拒绝·有 info（1B 上限）

# ---------- 值编解码 ----------
def value_size(type_: int) -> int:
    """各类型在帧里占的字节数；str/other 不上报，返回 0（与 TS valueSize 一致）"""
    if CONFIG.enum_type_min <= type_ <= CONFIG.enum_type_max:
        return 1  # 自定义枚举码表段（与码表 id 同段）：存的是 label 下标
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
    if CONFIG.enum_type_min <= type_ <= CONFIG.enum_type_max:
        return data[off]  # 枚举原始下标，标签由上层的码表翻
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

def pack_str(text: str, dst: bytearray, max_len: int = 255) -> None:
    """把字符串按 UTF-8 编码、前缀 1 字节长度后追加到 dst；超长按 max_len 截断。"""
    b = text.encode("utf-8")[:max_len]
    dst.append(len(b))
    dst.extend(b)

# ---------- 下行命令登记表 ----------
class CmdType(IntEnum):
    """下行命令类型：0~15 与线上 tag 的 SPEC 位域同值，16 起是后端内部类别。"""
    Normal = 0   # 普通动作命令（tag SPEC=Normal）
    Stop = 1     # 停车命令（tag SPEC=Stop）
    Action = 16  # 动作命令聚合键（0~15 的父 Type，不写进 Proto.Store.CmdItem.type）
    Other = 17   # 其他后端自造下行命令（目录请求/订阅/写调参/按键/心跳）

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
        def _store_frame_len(p: bytes, length: int) -> int:
            """动作命令目录帧 payload 总长；不够返回 -1。"""
            if length < 2:
                return -1
            return 2 + int.from_bytes(p[0:2], "little")

        @staticmethod
        def parse_table(p: bytes) -> tuple[int, int, int, str, str, Any] | None:
            """解调参/监控目录帧 payload → (index, type, tag, name, unit, value)。

            布局与 _table_frame_len 同源：[index][type][tag][名长][名][单位长][单位][值]；
            截断返回 None（正常不会：帧边界就是按同一公式试算出来的）。
            """
            if len(p) < 4:
                return None
            name_len = p[3]
            unit_len_at = 4 + name_len
            if len(p) < unit_len_at + 1:
                return None
            unit_len = p[unit_len_at]
            value_at = 5 + name_len + unit_len
            if len(p) < value_at:
                return None
            value = decode_value(p, value_at, p[1]) if value_size(p[1]) else 0
            return (p[0], p[1], p[2],
                    p[4:unit_len_at].decode("utf-8", errors="replace"),
                    p[unit_len_at + 1:value_at].decode("utf-8", errors="replace"),
                    value)

        @staticmethod
        def parse_cmd(p: bytes) -> "tuple[int, int, str, list[Proto.Store.CmdActItem.Field]] | None":
            """解动作命令目录帧 payload → (index, tag, name, fields)。

            payload 头 2B 是内容长度，内容从 off=2 起：[命令字][tag][名长][名][参数数][字段...]；
            RANGE 置位时每字段后面跟一对 (min,max)，宽度由类型定。
            """
            if len(p) < 5:
                return None
            off = 2
            index = p[off]
            tag = p[off + 1]
            name_len = p[off + 2]
            name_at = off + 3
            off = name_at + name_len
            if len(p) < off + 1:
                return None
            name = p[name_at:off].decode("utf-8", errors="replace")
            field_num = p[off]
            off += 1
            fields: list[Proto.Store.CmdActItem.Field] = []
            for _ in range(field_num):
                if len(p) < off + 2:
                    return None
                ftype = p[off]
                fname_len = p[off + 1]
                off += 2
                fname = p[off:off + fname_len].decode("utf-8", errors="replace")
                off += fname_len
                fields.append(Proto.Store.CmdActItem.Field(type=ftype, name=fname))
            if get_bit(tag, 7):
                for f in fields:
                    sz = value_size(f.type)
                    if sz == 0 or len(p) < off + 2 * sz:
                        break  # str/other 无范围；或帧被截断
                    f.min = decode_value(p, off, f.type)
                    f.max = decode_value(p, off + sz, f.type)
                    off += 2 * sz
            return index, tag, name, fields

        @staticmethod
        def parse_normal(p: bytes) -> tuple[int, int, str] | None:
            """解一维名称表帧 payload → (table_id, index, text)。

            id=0x03 是按键表，0xA0~0xDF 是枚举码表；两者结构同构，只差落到哪个容器。
            """
            if len(p) < 3:
                return None
            text_len = p[2]
            if len(p) < 3 + text_len:
                return None
            return p[0], p[1], p[3:3 + text_len].decode("utf-8", errors="replace")

        @staticmethod
        def respond_info_len(status: int) -> int:
            """附加段字节数：纯位运算，帧内不自描述（0x80 的 [len] 由 decode_response 单独读）。"""
            if get_low(status, 7) == 0:
                return 0
            if get_bit(status, 6):
                return get_low(status, 5) + 1 if get_bit(status, 5) else 0
            return get_low(status, 6)

        @staticmethod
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
            n = Proto.FrameParser.respond_info_len(status)
            if n > len(body):
                return None
            return (echo_cmd, bytes(body[n:]), status, bytes(body[:n]))

        @staticmethod
        def decode_discovery(p: bytes) -> tuple[bool, str | None] | None:
            """解 0xFE payload，返回 (是否清除登记, 设备名)；非法返回 None（不抛异常）。"""
            if len(p) < 4 or p[:3] != CONFIG.discovery_magic.encode("ascii"):
                return None
            n = p[3]
            if n == CONFIG.discovery_len_clear:
                return (True, None) if len(p) == 4 else None
            if n > CONFIG.discovery_name_max or len(p) != 4 + n:
                return None
            if n == 0:
                return (False, None)
            return (False, p[4:].decode("utf-8", errors="replace"))

        def reset(self) -> None:
            """回到等帧头：丢掉半帧。链路切换时用，避免旧链路的残帧接上新帧。"""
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

        def __init__(self) -> None:
            self.payload = bytearray(CONFIG.max_payload)
            '''当前 payload 缓冲区'''
            self.reset()

        def feed(self, chunk: bytes, on_frame: Callable[[int, bytes], None]) -> None:
            """喂一批链路字节，逐字节走状态机，解出完整帧就调 on_frame(cmd, payload)。
            chunk   : 本次从链路读到的原始字节（可含半帧/多帧，状态机自己处理粘包拆包）
            on_frame: 完整帧出口 (cmd, payload)，payload 已剥掉帧头/命令字/校验"""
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
                            # 目录帧要收完名字长度、单位长度才能算（_table_frame_len/_store_frame_len）。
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
                                case CmdPost.NormalColumn:
                                    if self.len >= 3:
                                        self.expect = 3 + self.payload[2]
                                case CmdPost.CMDColumn:
                                    total = self._store_frame_len(bytes(self.payload[: self.len]), self.len)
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

    class ToFrontend:
        """前端 WS 链路：上行帧构造 + 连接管理 + 收发。"""

        def __init__(self, proto: "Proto") -> None:
            self.proto = proto
            self.clients: set[WebSocket] = set()
            '''在线网页连接 {ws1, ws2, ...}：broadcast 的发送目标'''

        @staticmethod
        def column_frame(table_id: int, index: int, item) -> bytes:
            """按目录项重建上行目录帧，供 WS 回放。"""
            match table_id:
                case CmdPost.TunableColumn | CmdPost.MonitorColumn:
                    # 基础表 id 与上行目录帧命令字同号，table_id 本身就是 cmd
                    payload = bytearray([index, item.type, item.tag])
                    pack_str(item.name, payload)
                    pack_str(item.unit, payload)
                    payload.extend(encode_value(item.type, item.value))
                    return build_frame(table_id, bytes(payload))
                case CmdPost.CMDColumn:
                    content = bytearray([index, item.tag])
                    pack_str(item.name, content)
                    content.append(len(item.fields))
                    for f in item.fields:
                        content.append(f.type)
                        pack_str(f.name, content)
                    if get_bit(item.tag, 7):
                        for f in item.fields:
                            if value_size(f.type) == 0 or f.min is None or f.max is None:
                                break
                            content += encode_value(f.type, f.min) + encode_value(f.type, f.max)
                    return build_frame(CmdPost.CMDColumn, len(content).to_bytes(2, "little") + bytes(content))
                case _:
                    # 一维名称表：按键的表项是 NameItem（有 .name），枚举码表的表项就是标签字符串
                    text = item.name if table_id == CmdPost.NormalColumn else item
                    if text is None:
                        return b""
                    payload = bytearray([table_id, index])
                    pack_str(text, payload)
                    return build_frame(CmdPost.NormalColumn, bytes(payload))

        @staticmethod
        def alert(cmd: int) -> bytes:
            """A5 E1 <cmd:1B>[L=0] XOR"""
            return build_frame(CmdPost.Alert, bytes([cmd, 0]))

        def broadcast(self, data: bytes) -> None:
            """把字节推给所有 WS 客户端"""
            loop = self.proto.life.loop
            if loop is None:
                return

            async def _send_all() -> None:
                dead = []
                for ws in list(self.clients):
                    try:
                        await ws.send_bytes(data)
                    except Exception:
                        dead.append(ws)
                for w in dead:
                    self.clients.discard(w)

            try:
                asyncio.run_coroutine_threadsafe(_send_all(), loop)
            except Exception as e:
                logger.debug("字节广播失败: %s", e)

        def push_alert(self, cmd: int) -> None:
            self.broadcast(self.alert(cmd))

        def push_chart_suggest(self, groups, source: str = "", note: str = "") -> None:
            """A5 | E2 | [n₁][idx…] … [n_N][idx…] | [L][src_len][source][note_len][note] | XOR。"""
            payload = bytearray()
            used = min(len(groups), CONFIG.max_groups)
            for group in groups[:used]:
                items = [int(item) for item in group[:CONFIG.max_items]]
                payload.append(len(items))
                payload.extend(items)
            payload.extend(b"\x00" * (CONFIG.max_groups - used))  # 补足空组
            len_at = len(payload)
            payload.append(0)
            pack_str(source, payload, 100)
            pack_str(note, payload, 100)
            payload[len_at] = len(payload) - len_at - 1
            self.broadcast(build_frame(CmdPost.ChartSuggest, bytes(payload)))

        def from_frame(self, data: bytes, ws: WebSocket) -> None:
            """前端发来的原始帧（在 asyncio 事件循环里执行）。

            四条路径：Ping 直接回 Pong、目录请求用缓存回放、Subscribe 聚合后下发、其余透传。
            """
            if len(data) < 2 or data[0] != CONFIG.frame_head:
                return
            cmd = data[1]
            if cmd == CmdGet.Ping:
                try:
                    loop = self.proto.life.loop
                    if loop:
                        asyncio.run_coroutine_threadsafe(ws.send_bytes(build_frame(CmdPost.Pong)), loop)
                except Exception as e:
                    logger.debug("Pong 回复失败: %s", e)
                return

            # 目录请求按表 id 回放：下位机只答一轮 burst，多页面各自请求由缓存重建
            # payloadlen=0 是清单请求，走末尾透传
            if cmd == CmdGet.RequestColumn and len(data) >= 4 and data[2] >= 1:
                table_id = data[3]
                col = self.proto.store.columns.get(table_id)
                if col is None:
                    return  # 清单还没到，这张表还不存在
                # list() 快照：本方法在事件循环线程，rx 线程正在插目录 key
                if table_id == CmdPost.CMDColumn:
                    entries = [(action_cmd, self.proto.store[action_cmd])
                               for action_cmd in list(self.proto.store.by_type[CmdType.Action])]
                else:
                    entries = list(col.table.items())
                frames = []
                for k, e in entries:
                    if isinstance(e, self.proto.store.MonItem) and e.type is None:
                        continue  # 目录还没到，没有可回放的项
                    frames.append(self.column_frame(table_id, k, e))
                if frames:
                    try:
                        loop = self.proto.life.loop
                        if loop:
                            for frame in frames:
                                asyncio.run_coroutine_threadsafe(ws.send_bytes(frame), loop)
                    except Exception as e:
                        logger.debug("目录回放失败: %s", e)
                else:
                    self.proto.store.pull_column(table_id)  # 表空了：真去拉一次，burst 会广播给所有客户端
                return

            # Subscribe 按页面聚合，防多页面互相退订
            if cmd == CmdGet.Subscribe and len(data) >= 5:
                idx = data[2]
                sub, fast = self.proto.store.MonItem.split_tag(data[3])
                with self.proto.store.sub_lock:
                    self.proto.store.set_intent(idx, f"frontend:{id(ws)}", (sub, fast))
                return

            # 固件未连接：这帧必然发不出去，直接在入口拒掉并回一条 E1 告警帧，
            # 让前端弹提示，而不是塞进队列等 tx 线程静默清掉。
            if self.proto.life.status is not Status.connected:
                logger.warning("固件未连接，拒绝前端透传帧（cmd=0x%02X）", cmd)
                self.push_alert(cmd)
                return
            self.proto.store.send_frame(data)

        async def attach(self, ws: WebSocket) -> None:
            """WS 接入：只收二进制协议帧，只发二进制帧。"""
            await ws.accept()
            self.clients.add(ws)
            try:
                while True:
                    msg = await ws.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    data = msg.get("bytes")
                    if data is not None:
                        self.from_frame(data, ws)
            finally:
                self.clients.discard(ws)
                # 某页面断开：清掉它的订阅意图，重新聚合后下发 diff。
                # 订阅按 source 分开记，关一个页面不会退掉别的页面正在看的项。
                monitor = self.proto.store.columns.get(CmdPost.MonitorColumn)
                if monitor is not None:
                    source = f"frontend:{id(ws)}"
                    with self.proto.store.sub_lock:
                        for index, item in list(monitor.table.items()):
                            if item.has_intent(source):
                                self.proto.store.set_intent(index, source, None)

    class LifeSpan:
        """Proto 的运行期：tx 线程启停 + 链路状态迁移。"""

        def __init__(self, proto: "Proto") -> None:
            self.proto = proto
            self.tx_thread: threading.Thread | None = None
            '''唯一下行写线程 vex-tx 的 handle（None=未启动；stop() 里 join 收尾）'''
            self.running = False
            '''tx 线程主循环开关：start()→True；stop()→False 并 notify'''
            self.loop: asyncio.AbstractEventLoop | None = None
            '''FastAPI 主事件循环'''
            self.status: Status = Status.offline
            '''本设备链路状态'''

        def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
            """FastAPI lifespan 里注入主事件循环，供链路线程跨线程广播。"""
            self.loop = loop

        def _tx_loop(self) -> None:
            """唯一的下行出队线程：把 Store 队列取空，合并成一个批次交给桥。"""
            proto = self.proto
            store = proto.store
            while self.running:
                proto._sweep_acks()  # 每轮扫一次待确认超时，空队列下也保证 0.1s 一次
                proto._sweep_column_stall()  # 目录项断流超过重发间隔就触发缺项对照
                proto.api.sweep()  # 写权到点收权封口、旧段过 TTL 回收
                with store.queue_condition:
                    # 队列空只等 0.1s 就退回外层，让 _sweep_acks 继续跑
                    if not store.queue:
                        store.queue_condition.wait(timeout=0.1)
                    if not self.running:
                        break
                    if not store.queue:
                        continue
                    if not proto.link_ready():
                        # 断线：积压帧直接丢弃，不留到重连
                        store.queue.clear()
                        continue
                    # 一次取空拼成一个写批次：A5 帧头保证固件能逐帧重同步，
                    # 合并写只省系统调用，不改帧内容与顺序（心跳已插在队首）。
                    data = b"".join(store.queue)
                    store.queue.clear()
                try:
                    proto.bridge.send(data, proto.proto_id)
                except Exception as e:
                    logger.error("写链路失败: %s", e)

        def start(self) -> None:
            """启动本设备常驻的下行写线程（tx）。"""
            self.running = True
            self.tx_thread = threading.Thread(target=self._tx_loop, name="vex-tx", daemon=True)
            '''target=self._tx_loop:指定线程启动后要执行的函数/方法
               daemon=True:将线程设置为守护线程(Daemon Thread)。
               当程序中所有非守护线程(通常是主线程)都执行完毕时，守护线程会被强制终止'''
            self.tx_thread.start()

        def stop(self) -> None:
            """停止本设备的下行写线程。顺序：先置标志 → 再唤醒 → 最后 join。

            只关自己的线程；链路的关闭与发现由 TransportBridge 负责。
            少了 notify_all，tx 线程会睡在 Condition.wait 里（虽有 0.1s 超时兜底，但会多卡）。
            """
            self.running = False
            with self.proto.store.queue_condition:
                self.proto.store.queue_condition.notify_all()
            if self.tx_thread:
                self.tx_thread.join(timeout=1.0)

        def reset(self) -> None:
            """作废当前链路"""
            proto = self.proto
            proto.abort_event.set()
            proto.api.release_force()
            proto.parser.reset()
            proto.store.clear_frames()
            for data in proto.store.columns.values():
                data.resend_rounds = None
            proto.store.latest_mon_raw = None
            proto.store.latest_mon_at = 0.0

        def on_link_status(self, state: Status) -> None:
            """链路状态变化回调"""
            self.status = state
            logger.info("链路状态 %s", state.name)
            # 连上（含重连）时丢掉旧的展开基准：断连期间下位机时钟与旧基准已不连续
            if state is Status.connected:
                self.proto.api.log.stamp.raw = None

        def resync(self) -> None:
            """链路（重新）确立后的全清全拉"""
            proto = self.proto
            proto.store.clear_frames()
            # 监控样本随目录项一起清空
            proto.store.latest_mon_raw = None
            proto.store.latest_mon_at = 0.0
            # 清空四张目录表并重新请求（monitor 保留订阅意图、cmd 只清动作）
            proto.refresh_tables()
            # 把聚合后的订阅意图补发给下位机（重连不丢订阅）
            monitor = proto.store.columns.get(CmdPost.MonitorColumn)
            if monitor is not None:
                with proto.store.sub_lock:
                    for index, item in monitor.table.items():
                        subscribed, fast = item.aggregate()
                        if subscribed:
                            proto.store[CmdGet.Subscribe].send(index, True, fast)

    class Store(dict[int, "Proto.Store.CmdItem"]):
        """下行数据与组帧"""

        @dataclass
        class NameItem:
            """只有名字的目录项：按键表直接用它，调参/监控项在它之上加字段"""
            name: str

        @dataclass
        class TunItem(NameItem):
            """调参目录项"""
            type: int   # 值类型码（ValueType）
            tag: int    # 位标志：bit5 getter / 低3位 kind；回放给前端
            unit: str
            value: Any  # 当前生效值：目录初值，echo 回显覆盖

        @dataclass
        class MonItem(NameItem):
            """监控目录项 + 各源订阅意图；name 恒有值（目录没到先用 index 字符串占位）。"""
            type: int | None = None   # None=目录还没拉到这一项
            tag: int = 0              # 位标志：bit7 订阅 / bit6 高速 / 低3位 kind
            unit: str = ""
            value: Any = None          # 最新值；目录初值，推送后覆盖
            stamp: int | None = None  # 该帧下位机原始 16bit 戳（不展开）；None = 只有目录初值、没推送过
            tagdict: dict[str, tuple[bool, bool]] = field(default_factory=dict)  # source -> (sub, fast)

            def reset(self, index: int) -> None:
                """清回“目录未到”状态；订阅意图 tagdict 保留。"""
                self.name = str(index)
                self.type = None
                self.tag = 0
                self.unit = ""
                self.value = None
                self.stamp = None

            @staticmethod
            def split_tag(tag: int) -> tuple[bool, bool]:
                """裸 tag 字节 → (sub, fast)。"""
                return (get_bit(tag, 7) != 0, get_bit(tag, 6) != 0)

            def merge_tag(self, incoming: int) -> None:
                """合并上位机的订阅/速率位，保留本机 GETTER 与 KIND（及预留位）。"""
                if self.type is None:
                    return
                host_bits = 0b10000000 | 0b01000000
                self.tag = (incoming & host_bits) | (self.tag & (~host_bits & 0xFF))

            def is_fast(self) -> bool:
                return self.type is not None and get_bit(self.tag, 6) != 0

            def aggregate(self) -> tuple[bool, bool]:
                """多来源意图 → 单一档位"""
                any_sub = any(v[0] for v in self.tagdict.values())
                any_fast = any(v[1] for v in self.tagdict.values() if v[0])
                return (any_sub, any_fast)

            def has_intent(self, source: str) -> bool:
                return source in self.tagdict

            def set_intent(self, source: str, want: tuple[bool, bool] | None) -> tuple[bool, bool] | None:
                """改某来源意图"""
                before = self.aggregate()
                if want is None:
                    self.tagdict.pop(source, None)
                else:
                    self.tagdict[source] = want
                after = self.aggregate()
                return after if after != before else None

        @dataclass
        class CmdItem:
            """一条下行命令的登记数据（基类：其它命令）"""
            @dataclass
            class PendingAck:
                """一条待确认的下行帧"""
                next_retry_at: float   # 下一次重发时刻（time.monotonic 基准）
                expire_at: float       # 静默放弃时刻；收到固件 retry 时重置
            name: str
            send: Callable[..., None]
            type: CmdType = CmdType.Other
            pending: dict[bytes, PendingAck] = field(default_factory=dict)

        @dataclass
        class CmdActItem(CmdItem):
            """动作命令：下位机发现动作时填入 tag 与参数字段"""
            @dataclass
            class Field:
                type: int                      # ValueType 码
                name: str                      # 参数中文名
                min: float | int | None = None # 取值下限
                max: float | int | None = None # 取值上限
            tag: int = 0
            fields: list[Field] = field(default_factory=list)

        @dataclass
        class CmdColItem(CmdItem):
            """一张目录表：绑定该项字典与同步状态"""
            table: dict[int, Any] = field(default_factory=dict)
            start_index: int = 0
            expected_count: int | None = None
            '''整表请求时报的总项数'''
            resend_rounds: int | None = None
            '''补发轮次'''
            def is_pulling(self) -> bool:
                """本轮目录拉取未完结（0 轮也算在途）。"""
                return self.resend_rounds is not None

            def get_name(self, index: int) -> str:
                """按 index 取名字；index 不在表里就抛 KeyError。"""
                return self.table[index].name

            def reset(self, table_id: int) -> None:
                """重拉目录前清旧项；各表条目归属不同，清理方式跟着变。"""
                match table_id:
                    case CmdPost.MonitorColumn:
                        for index, item in self.table.items():
                            item.reset(index)
                    case CmdPost.CMDColumn:
                        self.table.clear_actions()
                    case _:
                        self.table.clear()

        def __init__(self) -> None:
            super().__init__({
                CmdGet.RequestColumn: self.CmdItem("目录请求", self.send_request_column),
                CmdGet.Subscribe: self.CmdItem("订阅监控项", self.send_subscribe),
                CmdGet.SetTunable: self.CmdItem("写调参项", self.send_set_tunable),
                CmdGet.KeyEvent: self.CmdItem("按键事件", self.send_key_event),
                CmdGet.Ping: self.CmdItem("心跳", self.send_ping),
            })
            # ---------- 命令表 ----------
            self.by_type: dict[CmdType, set[int]] = {CmdType.Action: set()}
            '''type反查表：动态登记的动作命令字'''

            # ---------- 目录表 ----------
            self.columns: dict[int, "CmdColItem"] = {}
            '''table_id → 表项（监控/调参/按键/命令/枚举码表）'''
            # 命令表恒存在：静态命令就住在本容器里，所以表项的 .table 直接指向自己，
            # 和监控/调参/按键表一样能被统一遍历、对照缺项、清动作。
            self.columns[CmdPost.CMDColumn] = self.CmdColItem(
                cmd_post_name_dict[CmdPost.CMDColumn], self.send_request_column,
                table=self, start_index=CONFIG.cmd_action_min)

            # ---------- 固件状态 ----------
            self.device_name: str | None = None
            '''固件自报的名字（Discovery 帧）'''
            self.latest_mon_raw: int | None = None
            '''最新监控帧的原始戳'''
            self.latest_mon_at: float = 0.0
            '''最新监控帧的PC到达时刻'''
            self.last_recv_at = 0.0
            '''最近一次收到下位机任意帧'''
            self.last_column_at = time.monotonic()
            '''最近一次收到目录项'''
            self.table_list_ok = False
            '''本次刷新是否已收到表清单（断流看门狗据此决定重发清单还是对照缺项）'''

            # ---------- 下行队列 ----------
            self.queue: deque[bytes] = deque()
            '''待发帧 [frame, ...]'''
            self.queue_condition = threading.Condition()
            '''queue 的锁 + tx 线程的睡眠/唤醒（wait / notify）'''

            # ---------- 锁 ----------
            self.pending_lock = threading.Lock()
            '''护各 CmdItem.pending（rx 线程结算 vs tx 线程扫描重发）'''
            self.sub_lock = threading.Lock()
            '''护各 MonItem 的 tagdict（前端/脚本/重连三方改订阅意图）'''

        def __setitem__(self, cmd: int, data: CmdItem) -> None:
            super().__setitem__(cmd, data)
            self.by_type[CmdType.Action].add(cmd)  # 动态登记只有动作命令

        def ensure_column(self, table_id: int) -> "CmdColItem":
            """取目录表项；不存在就建并登记（目录帧自带 id，清单丢帧时靠它补建）。"""
            col = self.columns.get(table_id)
            if col is None:
                name = cmd_post_name_dict.get(table_id, f"枚举码表 0x{table_id:02X}")
                col = self.CmdColItem(name, self.send_request_column)
                self.columns[table_id] = col
            return col

        def set_intent(self, idx: int, source: str, want: "tuple[bool, bool] | None") -> None:
            """改某来源的订阅意图（调用方必须持 sub_lock）；聚合档位变了才下发。"""
            col = self.ensure_column(CmdPost.MonitorColumn)
            item = col.table.setdefault(idx, self.MonItem(str(idx)))
            after = item.set_intent(source, want)
            if after is not None:
                self[CmdGet.Subscribe].send(idx, after[0], after[1])

        def pull_column(self, table_id: int) -> None:
            """重拉一张表：清旧项、重置轮次与期望数、发请求。"""
            col = self.columns[table_id]
            col.reset(table_id)
            col.expected_count = None
            col.resend_rounds = 0
            self.last_column_at = time.monotonic()
            col.send(table_id)

        def send_frame(self, frame: bytes, repeat: bool = False) -> None:
            """下行唯一入队口"""
            with self.queue_condition:
                self.queue.append(frame)
                self.queue_condition.notify()
            if repeat:
                return
            with self.pending_lock:
                entry = self.get(frame[1])
                if entry is None:
                    return  # 未登记命令字（前端字节回放）：帧已入队，但没有 CmdItem 可挂待确认
                now = time.monotonic()
                entry.pending[frame[2:-1]] = self.CmdItem.PendingAck(
                    next_retry_at=now + CONFIG.wait_response_timeout_s,
                    expire_at=now + CONFIG.response_deadline_s,
                )

        def clear_frames(self) -> None:
            """清掉所有未完成的帧事务：队列里没发的帧 + 各命令等回执的待确认。"""
            with self.queue_condition:
                self.queue.clear()
                self.queue_condition.notify()
            with self.pending_lock:
                for entry in self.values():
                    entry.pending.clear()

        def send_request_column(self, id: int | None = None, index: list[int] | None = None) -> None:
            """目录请求唯一入口"""
            if id is None:
                payload = bytes([0])
            else:
                idx = [] if index is None else index
                payload = bytes([1 + len(idx), id]) + bytes(idx)
            self.send_frame(build_frame(CmdGet.RequestColumn, payload))

        def send_subscribe(self, index: int, sub: bool, fast: bool) -> None:
            """订阅/退订：只带 SUB/FAST，下位机保留自己的 GETTER/KIND。"""
            tag = (0b10000000 if sub else 0) | (0b01000000 if fast else 0)
            self.send_frame(build_frame(CmdGet.Subscribe, bytes([index, tag])))

        def send_set_tunable(self, index: int, value: Any) -> None:
            """写调参：类型自查本层调参目录，值固定 8B 定长。"""
            col = self.columns.get(CmdPost.TunableColumn)
            item = (col.table if col is not None else {})[index]
            self.send_frame(build_frame(CmdGet.SetTunable, bytes([index]) + encode_value8(item.type, value)))

        def send_key_event(self, index: int, state: int) -> None:
            """虚拟按键：[index][state]，1=按下 0=抬起。"""
            self.send_frame(build_frame(CmdGet.KeyEvent, bytes([index, state])))

        def send_command(self, cmd_index: int, values: list[Any]) -> None:
            """动作命令：字段类型自查命令目录，按真实宽度紧凑编码后入队。"""
            payload = bytearray()
            for f, v in zip(self[cmd_index].fields, values):
                payload.extend(encode_value(f.type, v))
            self.send_frame(build_frame(cmd_index, bytes(payload)))

        def send_ping(self) -> None:
            """心跳：插队首，不登记待确认，也不受下行闸门约束——它就是用来探活的那一帧。"""
            with self.queue_condition:
                self.queue.appendleft(build_frame(CmdGet.Ping))
                self.queue_condition.notify()

        def clear_actions(self) -> None:
            """清掉动作命令，静态登记保留。"""
            for cmd in self.by_type[CmdType.Action]:
                super().__delitem__(cmd)
            self.by_type[CmdType.Action].clear()

    class API:
        """脚本写权会话"""

        @dataclass
        class LogHub:
            """数据记录历史中枢"""
            @dataclass
            class Stamp:
                """下位机时间戳"""
                raw: int | None = None       # 上一帧原始值；None = 还没收到过（重连后重新起锚）
                expand: int = 0              # 展开后的连续毫秒
                def refresh(self, raw: int) -> int:
                    """用新原始戳做 uint16 差分，更新展开毫秒。"""
                    if self.raw is None:      # 首帧/重连后首帧：只起锚
                        self.raw = raw
                        return self.expand
                    diff = (raw - self.raw) & 0xFFFF
                    if diff >= 0x8000:
                        diff -= 0x10000
                    self.expand += diff
                    self.raw = raw
                    return self.expand

            stamp: Stamp = field(default_factory=Stamp)
            '''下位机时间轴'''
            start_stamp: int = 0
            '''本段零点：start 时的展开毫秒'''
            registered: set[int] = field(default_factory=set)
            '''登记了的要记录历史的监控项'''
            recording: bool = False
            '''是否正在实时记录'''
            col_by_index: dict[int, int] = field(default_factory=dict)
            '''本段监控项 index → 列号；start 时按 registered 迭代序定死，热路径 O(1) 查列'''
            value: list[numpy.ndarray] = field(default_factory=list)
            '''记录池列表，每块 (log_page_size, 列数) float64，NaN=该拍缺样本；按需建池'''
            time: numpy.ndarray | None = None
            '''每行时刻(ms)'''
            page: int = 0
            '''当前池号'''
            row: int = 0
            '''池内下一待写行号（不叫 record：会遮蔽同名方法）'''
            lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
            @property
            def item_count(self) -> int:
                '''累计接收帧数'''
                return self.page * CONFIG.log_page_size + self.row

            def start(self) -> None:
                """开始记录"""
                with self.lock:
                    if not self.registered:
                        raise ValueError("还没登记要记录的项：先 sub(项名, 'log'/'both') 再 start_log")
                    # recording 也必须在锁内打开：rx 线程按它判断样本归哪一段，
                    # "定列 + 置零点 + 复位计数 + 开始收样本"必须是同一个原子步骤
                    self.col_by_index = {i: c for c, i in enumerate(self.registered)}
                    self.start_stamp = self.stamp.expand  # 零点取当前展开毫秒，样本 time 都相对它
                    self.recording = True
                    # 缓冲复用：列数没变就留第 0 池（下一段从头覆盖），后几个池全释放——
                    # 上一段跑满 20 池、这段只写几十拍时，那些池白占着没有意义。
                    width = len(self.col_by_index)
                    if self.value and self.value[0].shape[1] != width:
                        self.value = []
                    else:
                        del self.value[1:]
                    # time 不分池，长度固定 = 总容量；整数毫秒，别让 numpy.zeros 抬成 float64
                    total = CONFIG.log_pages * CONFIG.log_page_size
                    if self.time is None or self.time.shape[0] != total:
                        self.time = numpy.zeros(total, dtype=numpy.int64)
                    self.page = 0
                    self.row = 0

            def end(self) -> None:
                """结束记录"""
                with self.lock:
                    self.recording = False

            def clear(self) -> None:
                """清空记录缓冲"""
                with self.lock:
                    self.recording = False
                    self.value = []
                    self.page = 0
                    self.row = 0

            def record(self, idx: int, value: Any, stamp_ms: int) -> None:
                """记一条样本到分块宽表；未记录或未登记的项直接丢弃。

                丢新不丢旧：保留从 start_log 开始的完整一段。
                行定位：与本行时刻相差 ≤ same_tick_ms 就并入上一行（同一拍），否则新开一行。
                池定位：page/row 两个只增计数直接寻址 value[page][row]，热路径无整除；
                row 满回零并 page+1，page 到 log_pages 后 row 转作 drop 计数、不再写。
                """
                if not self.recording or idx not in self.registered:
                    return
                with self.lock:
                    if not self.recording:  # start/end 在锁内改状态，锁内再确认一次
                        return
                    col = self.col_by_index.get(idx)
                    if col is None:
                        return
                    t = stamp_ms - self.start_stamp
                    if self.page >= CONFIG.log_pages:
                        # 池用尽：row 已是 drop 计数，每丢一拍 +1
                        self.row += 1
                        return
                    count = self.item_count
                    if count > 0 and abs(t - self.time[count - 1]) <= CONFIG.same_tick_ms:
                        # 同拍并入上一行；上一行必已建池，按全局行号换回池内坐标
                        p, r = divmod(count - 1, CONFIG.log_page_size)
                    else:
                        # 新拍：写当前 (page, row)，再把计数推进一格
                        p, r = self.page, self.row
                        if p == len(self.value):
                            self.value.append(
                                numpy.full((CONFIG.log_page_size, len(self.col_by_index)), numpy.nan))
                        self.time[count] = t
                        self.row += 1
                        if self.row == CONFIG.log_page_size:
                            self.row = 0
                            self.page += 1
                    self.value[p][r, col] = value

        def __init__(self) -> None:
            self.log = self.LogHub()
            '''记录中枢：生命周期跟随 API（Proto 常驻），不随单次会话重建'''
            self.lock = threading.Lock()
            self.session: str | None = None
            self.deadline: float = 0.0

        def sweep(self) -> None:
            """0.1s 一拍：到点收权封口 + 回收超期旧段。"""
            with self.lock:
                now = time.monotonic()
                if self.session is not None and now >= self.deadline:
                    self.session = None
                    self.log.end()
                if (self.session is None and self.deadline > 0
                        and now >= self.deadline + CONFIG.log_keep_s):
                    self.log.clear()
                    self.deadline = 0.0

        def claim(self, expected_s: float) -> str:
            """领权：生成会话 uuid、设到期时刻，并清掉上一段缓冲。"""
            with self.lock:
                if self.session is not None:
                    raise RuntimeError("写权被另一个脚本占着。请等它超时或在上位机按停车。")
                self.session = uuid.uuid4().hex[:12]
                self.deadline = time.monotonic() + expected_s * 1.2
            # 接权清缓冲：段跟着会话走，上一段到此为止（已封口，不会再长）
            self.log.clear()
            return self.session

        def renew(self, session: str | None, expected_s: float) -> None:
            """续期"""
            with self.lock:
                if self.session is None or self.session != session:
                    raise PermissionError("写权无效或已过期：续期被拒，需要重新 claim")
                self.deadline = time.monotonic() + expected_s * 1.2

        def release(self, session: str | None) -> None:
            """还权"""
            with self.lock:
                if self.session is None or self.session != session:
                    return
                self.session = None
                self.deadline = 0.0
            self.log.end()

        def release_force(self) -> None:
            """强制释放"""
            with self.lock:
                self.session = None
                self.deadline = time.monotonic()
            self.log.end()

        def require(self, session: str | None) -> None:
            """写路径准入"""
            with self.lock:
                if self.session is None or self.session != session:
                    raise PermissionError("写权无效：先 claim；或它已被停车/超时释放")

    def __init__(self, bridge) -> None:
        """链路桥由 TransportBridge 登记本实例时注入；本类只建数据与状态。"""
        self.bridge = bridge
        self.proto_id: str | None = None

        self.store = self.Store()
        '''下行数据层：注册表 + 组帧 + 队列 + 待确认，构造无外部依赖'''
        self.api = self.API()
        '''脚本写权会话（内含记录中枢 api.log）'''
        self.parser = self.FrameParser()
        '''上行字节流状态机：一设备一个，跨重连存活，断线时由 life.reset() 丢弃半帧'''

        self.frontend = self.ToFrontend(self)
        '''前端 WS 链路（含客户端集合与收发）'''
        self.life = self.LifeSpan(self)
        '''运行期生命周期（tx 线程 + 链路状态迁移）'''

        self.abort_event = threading.Event()
        '''脚本协作式中止旗标：emergency_stop 置位 → cmd()/sleep() 的 check_abort 抛错；clear_abort 复位'''

    def link_ready(self) -> bool:
        """本设备自己的链路是否连通；探测中 / 失联中为 False。"""
        return self.proto_id is not None and self.bridge.connected_of(self.proto_id)

    def _settle_subscribe(self, idx: int, tag: int | None) -> None:
        """订阅回执：tag 非 None=OK，把 SUB/FAST 合进 item.tag；None=拒绝/放弃，无事可做。"""
        monitor = self.store.columns.get(CmdPost.MonitorColumn)
        if monitor is None or tag is None:
            return
        c = monitor.table.get(idx)
        if c is not None:
            c.merge_tag(tag)

    def refresh_tables(self) -> None:
        """重新发现并拉取全部目录：问一次表清单，固件回清单时已把全表 need_tx 拉满，
        目录 burst 随后自己送到，上位机不用逐表再请求。

        清单帧是唯一的“有几张表”的信息源——枚举表的数量与 type_id 由下位机决定，
        上位机不硬编码任何一张表，只能先问再拉。
        """
        self.store.table_list_ok = False
        self.store.last_column_at = time.monotonic()
        self.store[CmdGet.RequestColumn].send()

    # ---------- 目录完整性对照（OK 带总项数 → 缺项补发） ----------
    def _check_table_complete(self, table_id: int) -> None:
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
        data = self.store.columns[table_id]
        count = data.expected_count
        if count is None:
            return  # 本轮表项数还没到
        # 调用方（传完通知 / 断流看门狗）保证 table_id 是已登记的目录表：坏了就该炸，不静默跳过
        table = data.table
        base = data.start_index
        # 期望键集 = 下标基准起连续 count 个（命令目录按命令字，其余按表下标）
        missing = set(range(base, base + count)) - table.keys()
        if not missing:
            data.resend_rounds = None
            return
        rounds = (data.resend_rounds or 0) + 1
        if rounds > CONFIG.table_resend_rounds:
            data.resend_rounds = None
            logger.warning(
                "%s 补发 %d 轮仍缺 %d 项（如 %s），放弃自动补发，请手动刷新目录",
                data.name, CONFIG.table_resend_rounds, len(missing), sorted(missing)[:8],
            )
            self.frontend.push_alert(table_id)
            return
        data.resend_rounds = rounds
        if len(missing) <= CONFIG.req_list_max:
            # 补发帧按表下标寻址（固件 req_idx 直接索引表），命令目录要减掉基准
            data.send(table_id, [k - base for k in missing])
        else:
            self.store.pull_column(table_id)  # 全量重拉：清表重启

    def _on_table_list(self, info: bytes) -> None:
        """清单帧 info = [table_id][count] 成对：建/更新目录表项，count 直接当完整性基准。

        固件收到 [0] 时已把所有表的 need_tx 拉满并自行 burst，这里不再逐表发请求；
        每表发完仍回 [1][id] 的 OK，由 _check_table_complete 对照缺项。
        """
        if len(info) % 2 != 0:
            logger.warning("丢弃非法表清单：info 长度 %d 不是偶数", len(info))
            return
        self.store.table_list_ok = True
        self.store.last_column_at = time.monotonic()
        for i in range(0, len(info), 2):
            table_id, count = info[i], info[i + 1]
            if count == 0:
                continue  # 空表：不建项、不占位
            col = self.store.ensure_column(table_id)
            col.reset(table_id)          # 全量重拉：旧项作废
            col.expected_count = count   # 清单即总项数，不再等 [1][id] 的 ok_info
            col.resend_rounds = 0
        logger.info("表清单：%s", ", ".join(f"0x{t:02X}×{c}" for t, c in zip(info[0::2], info[1::2])))

    # ---------- 链路回调 ----------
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
        表操作持 store.pending_lock；入队/广播/日志在锁外（send_frame 另持 queue_condition，不嵌套）。
        """
        if len(p) < 3:
            self.frontend.push_alert(0)
            return
        echo_cmd = p[1]
        # 这帧前端自己看得见就不双弹；只有"前端等不到帧"的结论才推 giveup 帧
        need_alert = False
        warn: str | None = None
        # 目录"传完通知"到达后做完整性对照：锁内只登记命令字，锁外才执行（要入队新帧）
        table_check: int | None = None
        # 某张表全量发完 → 只对照它
        pool_done = False
        # 补发池空 → 对全部在拉取的表对照
        # 表清单到达后要重置/新建目录表，留到锁外做（不与待确认表抢 pending_lock）
        table_list: bytes | None = None
        with self.store.pending_lock:
            decoded = self.FrameParser.decode_response(p)
            if decoded is None:
                # L 不符的坏响应不弄丢待确认帧，留给超时重发自愈
                warn = f"Response 帧不一致（L={p[0]} 与实际长度不符），丢弃：{p.hex()}"
                need_alert = True
                resend = None
            else:
                _, echo, status, reason = decoded
                cmd_entry = self.store.get(echo_cmd)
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
                # 目录请求统一成一个命令字：是哪张表看回显 payload 的第 2 字节（[payloadlen][id][...]）
                col_id: int | None = None
                if echo_cmd == CmdGet.RequestColumn and len(echo) >= 2:
                    col_id = echo[1]
                is_column = col_id is not None and col_id in self.store.columns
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
                    # 0x80 是通用容器、不限于目录：只有目录全量请求才把 info 当表项数登记
                    if (status == RespStatus.ok_info and reason and is_column and echo[0] == 1):
                        self.store.columns[col_id].expected_count = reason[0]
                    # 表清单：payloadlen=0 的回执，info 是 [table_id][count] 对
                    # （要建表并发新帧，锁外执行）
                    if (status == RespStatus.ok_info and reason and echo_cmd == CmdGet.RequestColumn
                            and echo == b"\x00"):
                        table_list = bytes(reason)
                    # 全量表发完：0x00 + 回显 [1][id]，只交代这一张表
                    if (status == RespStatus.ok and is_column and echo[0] == 1):
                        table_check = col_id
                    # 补发池空：0x00、目录命令、无回显 —— 这一批补发全发完了。
                    # 不带表 id：池是整体，一批可能跨表，所以对全部还在拉取的表做对照
                    if (status == RespStatus.ok and echo_cmd == CmdGet.RequestColumn and not echo):
                        pool_done = True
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
                        f"{CONFIG.response_deadline_s}s 无固件响应，放弃：{reason_text}"
                    )
                    need_alert = True
                    resend = None
                else:  # 固件回 retry：重置这一帧的记录，按池空余决定是否立即重发
                    # 收到固件响应就是"活得"的证据：两个时钟一起重置，重试次数不设限
                    entry.next_retry_at = now + CONFIG.wait_response_timeout_s
                    entry.expire_at = now + CONFIG.response_deadline_s
                    # 有 info 段的 1B 已受理项数只对目录请求有意义；别的 cmd 复用该 status 时不按它调度
                    if is_column and reason and echo and reason[0] < echo[0] - 1:
                        # 池满、只收下了一部分：这次不重发，等池空出来由 _sweep_acks 在下一个
                        # 静默窗口整段重发（固件按 (id,index) 去重，已受理的不会重复占位）
                        resend = None
                    else:
                        # 重发必须用完整原 payload：echo 是截断前缀，拿它组帧会缺尾部参数
                        resend = build_frame(echo_cmd, key)
        if warn is not None:
            logger.warning(warn)
        if resend is not None:
            self.store.send_frame(resend, repeat=True)
        if table_list is not None:
            self._on_table_list(table_list)
        if table_check is not None:
            self._check_table_complete(table_check)
        if pool_done:
            for table_id, data in self.store.columns.items():
                if data.is_pulling():
                    self._check_table_complete(table_id)
        if need_alert:
            self.frontend.push_alert(echo_cmd)

    def _sweep_acks(self) -> None:
        """逐条处理到期项"""
        if not self.link_ready():
            # 兜底：链路实际已断但状态回调没送到，靠待确认有没有残留来判断
            with self.store.pending_lock:
                has_pending = any(data.pending for data in self.store.values())
            if has_pending:
                self.life.reset()
            return
        while True:
            with self.store.pending_lock:
                now = time.monotonic()
                due = None
                for cmd, item in self.store.items():
                    for payload, ack in item.pending.items():
                        if now >= ack.expire_at:
                            del item.pending[payload]
                            due = ("giveup", cmd, payload)
                        elif now >= ack.next_retry_at:
                            ack.next_retry_at = now + CONFIG.wait_response_timeout_s
                            due = ("resend", cmd, payload)
                        if due is not None:
                            break
                    if due is not None:
                        break
            if due is None:
                return
            kind, cmd, payload = due
            frame = build_frame(cmd, payload)
            if kind == "giveup":
                logger.warning(
                    "命令 0x%02X（payload %s）超过 %ss 无固件响应，放弃（帧 %s）",
                    cmd, payload.hex() or "空", CONFIG.response_deadline_s, frame.hex(),
                )
                # 超时放弃只有后端知道——前端在等一帧永远不会到的回执，不推 alert
                # 的话操作者看到的就是"点了没反应"且没有任何提示
                self.frontend.push_alert(cmd)
            elif not self.abort_event.is_set():
                self.store.send_frame(frame, repeat=True)
            # 急停已清空待确认表：这轮跳过重发，但不吞掉上面那条放弃告警

    def _sweep_column_stall(self) -> None:
        """目录项断流检查：四种目录共享一个时间戳，任一目录项到达都续命。

        连续 wait_response_timeout_ms 没有目录项时，对所有正在拉的表走一次
        _check_table_complete（内部会跳过还没拿到期望项数的），缺项补发、
        轮次上限、全量重拉都复用"传完通知"那条路径。触发后重置时间戳。
        """
        now = time.monotonic()
        if now - self.store.last_column_at < CONFIG.wait_response_timeout_s:
            return
        self.store.last_column_at = now
        if not self.store.table_list_ok:
            # 清单没回来：后面一张表都拉不动，重发清单（相当于这一阶段的"拉目录心跳"）
            self.store[CmdGet.RequestColumn].send()
            return
        for table_id, data in self.store.columns.items():
            if data.is_pulling():
                self._check_table_complete(table_id)

    def _on_frame(self, cmd: int, payload: bytes) -> None:
        """FrameParser 解出一完整帧就调这里（在链路 rx 线程里执行）。

        帧边界、校验与 payload 布局已由 Proto.FrameParser 完成（parse_* / decode_*）；
        这里只做语义：落到哪张表、建哪种项、记录池写不写。
        类型真源是目录表（item.type），不另存类型表。
        """
        self.store.last_recv_at = time.monotonic()
        p = payload
        if cmd in (CmdPost.TunableColumn, CmdPost.MonitorColumn,
                   CmdPost.CMDColumn, CmdPost.NormalColumn):
            self.store.last_column_at = time.monotonic()

        if cmd in (CmdPost.TunableColumn, CmdPost.MonitorColumn):
            parsed = self.FrameParser.parse_table(p)
            if parsed is None:
                return
            index, type_, tag, name, unit, value = parsed
            col = self.store.ensure_column(cmd)  # 清单丢帧时按帧里的 id 补建
            if cmd == CmdPost.MonitorColumn:
                # 订阅可能先于目录：占位项已在，这里补协议字段
                c = col.table.setdefault(index, self.Store.MonItem(str(index)))
                c.name = name
                c.type = type_
                c.tag = tag      # 目录帧报的是固件当前档位
                c.unit = unit
                c.value = value   # 目录初值
                c.stamp = None    # 还没推送过
            else:
                col.table[index] = self.Store.TunItem(
                    type=type_, tag=tag, name=name, unit=unit, value=value,
                )

        elif cmd == CmdPost.CMDColumn:
            parsed = self.FrameParser.parse_cmd(p)
            if parsed is None:
                return
            index, tag, name, fields = parsed
            self.store.ensure_column(CmdPost.CMDColumn)  # 清单丢帧时补建
            # 并进唯一下行命令表：type 由 tag 的 SPEC 位派生（Normal/Stop），
            # 停车命令不再是单独的索引列表，全量停车直接扫这张表。
            self.store[index] = self.Store.CmdActItem(
                name=name,
                send=partial(self.store.send_command, index),
                type=CmdType.Stop if get_low(tag, 4) == CmdType.Stop else CmdType.Normal,
                tag=tag,
                fields=fields,
            )

        elif cmd == CmdPost.NormalColumn:
            parsed = self.FrameParser.parse_normal(p)
            if parsed is None:
                return
            table_id, index, text = parsed
            if table_id == CmdPost.NormalColumn:
                # 按键表：一项一帧，index→名称
                self.store.ensure_column(table_id).table[index] = self.Store.NameItem(text)
                return
            # 枚举码表：value→标签
            data = self.store.columns.get(table_id)
            if data is None:
                return  # 清单还没到：这张表还不存在，等清单后重拉
            data.table[index] = text

        elif cmd == CmdPost.MonitorValue:
            # [payloadlen][time 2B]([index][值])×N：类型查监控目录；
            # 遇目录里没有的 index 丢剩余（前缀已解出的照常发）
            if len(p) < 3:
                return
            t_ms = p[1] | (p[2] << 8)
            stamp_ms = self.api.log.stamp.refresh(t_ms)  # 下位机采样时刻（回绕已展开）
            # 前沿推进（lag_ms 的"最新帧"基准）：mod 65536 下领先即采纳；
            # 断流 >1s 后的第一帧无条件采纳（掉线/重启恢复的新流在 mod 意义下
            # 可能"落后"，但是手上最新）；连续流中"落后"的帧只可能是重复帧。
            stamp_raw = t_ms
            if (self.store.latest_mon_raw is None
                    or (stamp_raw - self.store.latest_mon_raw) & 0xFFFF < 0x8000
                    or time.monotonic() - self.store.latest_mon_at > 1.0):
                self.store.latest_mon_raw = stamp_raw
                self.store.latest_mon_at = time.monotonic()
            # 顺序过 payload：目录里有的项按登记类型解，遇没有的 index 丢剩余
            monitor = self.store.columns.get(CmdPost.MonitorColumn)
            if monitor is None:
                return
            off = 3
            while off < len(p):
                idx = p[off]
                c = monitor.table.get(idx)
                if c is None or c.type is None:
                    break
                type_ = c.type
                value = decode_value(p, off + 1, type_)
                c.value = value
                c.stamp = t_ms    # 值与戳同一拍
                # 记录池只装数值：Color 解出来是 CSS 色串，这里按类型码转回整数
                # （c.value 仍是色串给前端显示，只转换喂给记录池的那一份）
                rec_value = int(value[1:], 16) if type_ == ValueType.Color else value
                self.api.log.record(idx, rec_value, stamp_ms)
                off += 1 + value_size(type_)

        elif cmd == CmdPost.Response:
            # 通用响应帧：[L][原话cmd][status][附加段][原话payload]
            self._handle_response(p)

    def clear_script_intents(self) -> None:
        """脚本进程结束时调用：去掉 script 侧订阅意图并下发 diff，不影响各 前端 客户端。

        与 emergency_stop 的区别：这里只退订，不停车、不置 abort。
        脚本正常跑完时用它把带宽还给上位机。
        """
        monitor = self.store.columns.get(CmdPost.MonitorColumn)
        if monitor is None:
            return
        with self.store.sub_lock:
            for idx, c in list(monitor.table.items()):
                if c.has_intent("script"):
                    self.store.set_intent(idx, "script", None)

    def set_intent(self, idx: int, source: str, want: tuple[bool, bool] | None) -> None:
        """改某来源的订阅意图（公开入口，自行加锁）：业务层不摸 sub_lock。"""
        with self.store.sub_lock:
            self.store.set_intent(idx, source, want)


        