"""
后端启动配置：启动时从 app/config.json 读一次，改配置只改 JSON、重启生效。

两类字段：
  - 协议适配（frame_head / max_payload / discovery_* / req_list_max /
    cmd_action_* / enum_type_* / fw_lag_*）：下位机千奇百怪、各家自己扩展，上位机源码恒定不碰，
    靠这里对齐手头这台固件的帧头、帧长、发现帧约定等。固件改了就改这里。
  - 后端运行参数（重发 / 攒包 / 探测 / 心跳 / 日志）：改错只影响快慢或丢包。

JSON 没有注释语法，每个字段"为什么是这个数"写在下面的字段说明里；README 的
配置表再列一遍。字段名与键一一对应；两处例外在加载时换算：*_ms → *_s（JSON 用毫秒、运行时用秒），
enum_type_* 的 0x 字符串 → int（JSON 与固件同写法、运行时是数字）。代码里只写 CONFIG.<字段>。
"""

import json
from dataclasses import dataclass
from pathlib import Path

CONFIG_PATH = Path(__file__).with_name("config.json")


@dataclass
class Config:
    """app/config.json 的完整结构；键与字段一一对应，不分组也串不了。"""

    # ---- 协议适配：换固件改这里，上位机源码不用动 ----
    frame_head: int
    """帧头字节（0xA5=165），与固件的帧头常量一致。"""
    max_payload: int
    """单帧 payload 上限；固件 rx/tx 静态数组按同值分配，改大要连攒包余量、MTU 一起重算。"""
    discovery_magic: str
    """0xFE 发现帧的 3 字节 ASCII 魔数；FrameParser 逐字节核对，长度必须正好 3。"""
    discovery_name_max: int
    """发现帧 len 的合法名字长度上限，超过判非法帧丢弃。"""
    discovery_len_clear: int
    """发现帧 len 的清除登记哨兵（255），取该值时不带名字字节。"""
    req_list_max: int
    """目录补发请求一次最多带几个 index；与固件 REQ_BUF_CAP 同值（池只放下标，48 个正好装满），超了整帧拒绝。"""
    cmd_action_min: int
    cmd_action_max: int
    """动作命令段 [min,max]（0x80~0x9F），也是 cmd 目录表下标换算基准。"""
    enum_type_min: int
    enum_type_max: int
    """自定义枚举 type_id 段 [min,max]（0xA0~0xDF）；JSON 用 "0xA0" 十六进制字符串写，
    加载时转 int。与固件 VALUE_TYPE 的 type_enum_first/last 静态一致，改前先对齐两端固件。"""
    fw_lag_stale_ms: int
    """监控项落后最新帧超过多少 ms 判旧，绑固件掉线巡视周期。"""
    fw_lag_extrapolate_cap_ms: int
    """lag 外推封顶（ms），防时间戳回绕把旧值伪装成新鲜。"""

    # ---- 回执 ----
    wait_response_timeout_s: float
    """下行帧发出后静默多久就重发（秒；JSON 用 wait_response_timeout_ms 配）；0.1 = 100ms。"""
    response_deadline_s: float
    """距最近一次固件响应超过多久仍无新响应就放弃（秒；JSON 用 response_deadline_ms 配）；0.4 = 400ms。
    固件回 retry 会重置该窗口；超时重发不会。"""
    table_resend_rounds: int
    """目录"对照→补发"外循环最多几轮。每个补发帧有自己的确认窗口，
    但外循环每轮发的都是新帧、总时长不设限——不单独数轮次会滚雪球。"""

    # ---- 曲线建议 ----
    max_groups: int
    """最多几组建议曲线。上限是脚本侧的业务约定，不是前端容量（前端 4 通道 ×
    5 槽）：组数=通道数，每组留 1 槽空余，好让操作者自己再补一条对比曲线。"""
    max_items: int
    """每组最多几条建议曲线，与 max_groups 同一口径。"""

    # ---- 日志 ----
    log_pages: int
    """记录池个数（分块宽表的块数）。写入用 page/record 两个只增计数定位，
    record 满回零并 page+1，page 到本值即池用尽、record 转而累计 drop。
    总容量 = log_pages × log_page_size。"""
    log_page_size: int
    """每个记录池的行数（拍数）。按需建池：写到才分配一块，短段不吃满总容量。
    总容量 = log_pages × log_page_size，例 20×500 = 1 万拍（100Hz 下 100s）。"""
    same_tick_ms: float
    """同拍合并容差（ms）。下位机一帧带一个时间戳 + N 个监控项，同帧内时刻完全
    相同；同一拍若被拆成多帧发，帧间时刻差也远小于 2ms——超过 2ms 就算下一拍。
    不插值、不最近邻：这是"同拍精确配对"，与 calc 过去的口径一致。"""
    log_keep_s: float
    """写权失效（超时 / 停车 / 断链）后，记录段再留多少秒供事后导出，到期自动清。
    只服务导出，不是留给人反应的恢复窗口：真清除点是下一次 claim。
    只管"没人重新领权"的那种回收——自愿 release 不排倒计时（留到下次 claim），
    任何一次 claim 都立刻清掉上一段。"""
    pytest_dir: str
    """print_log / 标定数据的默认落盘目录；相对路径按 backend/ 解析，绝对路径原样用。"""

    # ---- UDP 发送 ----
    min_gap_s: float
    """两个数据报之间的最小发送间隔（秒；JSON 用 min_gap_ms 配）；0.002 = 2ms。
    只约束 UDP 数据报；串口 / WS 是字节流，
    不等待。实测 448B 单包在 2/3/5ms 间隔下丢 1.25% / 2.75% / 1.50%，所以下限取
    2ms。改小表现为丢包变多，不是报错。"""
    batch_window_s: float
    """攒包窗口（秒）：窗口内到齐的帧合成一个数据报，到期即发。改小更实时、包数
    更多；改大更省包、延迟更高。"""
    batch_max_bytes: int
    """单数据报字节上限。只装"整帧"，下一帧装不下就顺延到下一窗口，不拆分、不
    截断。整帧上限 = config.max_payload + 3（现值 445 → 448B），两帧就 896B，超过
    本值，所以满长帧一包只能放一帧；只有短帧（订阅、Ping、小 payload 命令）才能
    合包。这是刻意的：拆帧会让固件的解帧假设失效。改大可能超过 MTU 或触发丢包。"""

    # ---- UDP 接收 ----
    buffer_bytes: int
    """PC 侧接收缓冲（字节）。高包率下默认缓冲会被撑爆，丢包会被误判成网络问题。"""
    max_packet_bytes: int
    """单次 recvfrom 的上限（字节）。整帧最长 448B，一报可并多帧，这里留足余量
    即可；65535 是 UDP 单报文的系统硬上限。"""

    # ---- UDP / WS 监听 ----
    udp_bind_host: str
    """UDP 监听地址；"0.0.0.0" = 本机全部网卡。"""
    udp_bind_port: int
    """UDP 监听端口，与 Hi3861 侧 SERVER_PORT 一致。"""
    ws_bind_host: str
    """WS 设备链路监听地址（不是前端页面用的 8000）。"""
    ws_bind_port: int
    """WS 设备链路监听端口；避开后端 8000 与 UDP 的 8888。"""

    # ---- 串口识别：换下位机改 JSON ----
    serial_port: str
    """指定串口名（COM5 / /dev/ttyACM0），空串 = 不指定。指定后不再看 vid / desc，
    只打开这个口试 Pong；本机没有这个口也会去试（打开失败只记一条 warning）。"""
    serial_baud: int
    """打开串口时的波特率。V5 CDC 虚拟口忽略此值（USB 全速跑），接普通串口设备按实际改。"""
    serial_match_vids: list[str]
    """自动探测认可的 USB VID，写十六进制字符串（"0x2888"），使用点转 int。命中
    即用，不再退到 desc。接普通串口设备换成对应芯片的 VID（CH340 / CP210x 等）。"""
    serial_match_desc: list[str]
    """自动探测认可的 pyserial 描述子串（小写比较），**只在 vid 列表为空时生效**。
    vid / desc 都留空 = 本机全部串口都当候选，会逐个独占打开（打开即打断别人）。"""
    serial_round_gap_s: float
    """一轮候选口全部探完、都没命中后的等待（秒），再开下一轮。0 = 立刻重来（V5
    专用场景）。通用上位机接别人的设备时调大（如 5），少占串口——这是「多久探一次」，
    与「一次等多久」（find_timeout_s）是两件事。"""
    serial_open_settle_s: float
    """打开串口后到发第一个 Ping 的静置（秒）。USB 转串口常在打开时被 DTR/RTS 复位、
    bootloader 要 0.5~2s 才跑用户程序；V5 CDC 不需要，默认 0。"""

    # ---- 探测与心跳 ----
    heartbeat_gap_s: float
    """心跳间隔（秒）。80ms 一发 Ping，保证固件 300ms 巡视窗口
    （LINK_PATROL_TICKS=30）内至少 3 个 Ping；改大直接改变掉线语义，改小只多占带宽。"""
    find_timeout_s: float
    """单个候选口 / WS 连接等 Pong 的时长（秒）。下位机收到 Ping 即回 Pong，
    120ms 是纯保守余量；窗口内还会每 30ms 补发一次，防首帧丢在枚举窗口。
    接复位慢的普通串口设备时调大，并配合 serial_open_settle_s。"""
    find_retry_gap_s: float
    """探测失败（没插设备 / UDP 或 WS 端口被占）后的重试间隔（秒）。"""
    poll_gap_s: float
    """UDP / WS 探测线程轮询握手事件的粒度（秒）。"""
    port_try_gap_s: float
    """串口轮询换下一个候选口前的间隔（秒），给取消标志一个落脚处。
    候选口多（识别三字段全空时会试全部串口）时调大，少去抢其它程序正在用的口。"""
    udp_peer_wait_s: float
    """向一个 peer 发探测 Ping 后等待 Pong 的时长（秒）。"""
    peer_switch_timeout_s: float
    """候选 peer 多久没回 Pong 就换下一个源地址，避免卡在一个不回 Pong 的设备上。"""
    udp_broadcast_wait_s: float
    """等广播出现的时长（秒）：板子无 peer 时 1Hz 广播，至少能收到一帧。"""
    last_peer_retry_gap_s: float
    """定向重试间隔（秒）：一次没应答后隔这么久再试上次的对端。"""
    last_peer_retry_budget_s: float
    """定向重试总预算（秒）：250ms × 6，用尽转入轮流探测。"""

    # ---- 掉线判定 ----
    pong_timeout_s: float
    """串口 / WS 的 Pong 超时（秒）：80ms 心跳，容忍约 3 个 Pong 丢失。300ms =
    固件断链巡视周期（communication.h LINK_PATROL_TICKS=30），同一事件的第二
    见证。改小会误判掉线。"""
    udp_pong_timeout_s: float
    """WiFi 下 Pong 超时（秒）要宽得多：Hi3861 UDP 实测 p99 抖动 14.6ms、max 80ms，
    且掉线重连是秒级（STA 断线后 sleep 3s 重连），沿用串口的 300ms 会频繁误判。"""
    dead_proto_reap_s: float
    """无链路且无 Pong 超过这么久，判定设备已消失：从 protos 删除其 Proto（连缓存）。
    重连窗口内只标 offline 不删，避免 Wi-Fi 重启期间丢掉订阅意图与记录。"""


# 不设默认值、不做范围检查：文件缺失 / 缺字段 / JSON 写坏都直接抛原始异常，错了当场炸。
def _load() -> Config:
    """读 JSON 并换算单位：JSON 用毫秒好写，运行时统一成秒。"""
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    for key in ("wait_response_timeout", "response_deadline", "min_gap"):
        raw[key + "_s"] = raw.pop(key + "_ms") / 1000.0
    # 段边界按固件写法用 0x 字符串配，加载时转 int；int(x, 0) 也兼容十进制裸数字
    for key in ("enum_type_min", "enum_type_max"):
        v = raw[key]
        raw[key] = int(v, 0) if isinstance(v, str) else v
    return Config(**raw)


CONFIG = _load()
