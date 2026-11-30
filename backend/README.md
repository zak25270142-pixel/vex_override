# VEX Python Backend

插在 Vue3 上位机与 V5 主控之间的 FastAPI 服务：

- **WebSocket `/ws`**：设备上行帧原样二进制透传给上位机（前端 FrameParser 零改动），下行帧 FIFO 转发；STOPALL 清空发送队列与待确认表并置 abort
- **HTTP `/api/*`**：脚本友好接口（停车、拉目录、订阅、下发命令、记录日志）
- 三条链路（串口 / WiFi-UDP / WS）并发探测、先完成 Ping/Pong 握手者胜；pyserial 是硬依赖（模块顶层 `import serial`，没装则后端起不来）。协议与 `frontend/src/services/protocol.ts`、`include/communication.h` 一致

## 启动

```powershell
cd backend                                 # 在仓库根目录执行；若已在 backend 则跳过本行
py -3.13 -m venv .venv                      # 固定用 3.13 建（本机 py 默认是 3.14，别用 python）
.\.venv\Scripts\python -m pip install -r requirements.txt
```

```bash
cd d:\work\vex\test1\backend
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> **`--host 0.0.0.0` 不能省**：`127.0.0.1` 只有跑后端的这台机器能连。手机小程序
> （`miniprogram/`）要连后端，手机与 PC 必须同网段（同连一个热点），且后端必须绑
> `0.0.0.0` 监听局域网。只跑浏览器上位机（同机）时绑哪个都行。

## 链路选路（固定三探测）

没有 mode 开关。后端启动即同时探测三条链路，谁先完成 Ping/Pong 握手就用谁：

- 串口（V5 User 口）：逐候选口发 Ping，回 Pong 的才是 User 口
- WiFi（UDP `8888`，改 `config.json` 的 `udp_bind_host` / `udp_bind_port`）：靠上行帧发现对端
- WS（`config.json` 的 `ws_bind_host` / `ws_bind_port`，默认 `0.0.0.0:8889`）：bridge 自己监听，
  外部设备 / 调试进程主动接进来；不占用 8000（后端 HTTP + 前端 `/ws`）

选中者失联会自动回到三探测，其余链路可接管；三条链路互斥，未选中时会释放
串口句柄 / UDP 端口 / WS 端口。

下行发送：串口 / WS 直写、不攒包也不加发送间隔；UDP 由桥内独立 tx 线程攒包
（窗口 / 单包字节 / 回执帧上限见 `app/config.json`，整帧不拆分、装不下
顺延下一窗口），数据报之间至少间隔 `min_gap_ms`。细节见
`docs/代码补充注释/07-Backend-传输与回执.md`。

## 配置（app/config.json）

启动时读一次（`backend/app/config.py` 的 `CONFIG`），改配置只改 JSON、重启生效。
**这份配置是上位机对下位机的适配层**：下位机千奇百怪、各家自己扩展（帧长、发现帧
约定、命令段范围都可能不同），上位机源码恒定不碰，换固件就改这里对齐。
下表前半是「协议适配」，后半是「后端运行参数」。
JSON 没有注释语法，每个字段“为什么是这个数”的推理写在 `config.py` 的字段说明里；
标了固件常量名的字段，改之前先对齐手头这台固件的 `static constexpr`，
否则改错不报错、只表现为丢包、解不出帧或掉线误判。

| 字段 | 现值 | 用途 | 改错表现 | 取值依据（固件 / 实测） |
| --- | --- | --- | --- | --- |
| `frame_head` | 165 | 帧头字节 | 所有帧被丢弃、找不到帧边界 | 固件 `FRAME_HEAD` |
| `max_payload` | 445 | 单帧 payload 上限 | 调小→合法帧被截断；调大→攒包余量/MTU 失效 | 固件 `rx/tx` 静态数组按同值分配 |
| `discovery_magic` | HDU | 0xFE 发现帧魔数 | 设备登记全丢 | 必须正好 3 字节 ASCII |
| `discovery_name_max` | 16 | 发现帧名字长度上限 | 调小→合法登记帧被丢；调大→无收益 | 固件 `DISCOVERY_NAME_MAX` |
| `discovery_len_clear` | 255 | 清除登记哨兵 | 清除帧被当超长名丢弃 | 固件 `DISCOVERY_NAME_CLEAR` |
| `req_list_max` | 48 | 目录补发 index 列表上限 | 固件整帧拒绝 | V5 / Hi3861 的 `REQ_BUF_CAP=48`（两端共用池，只放下标，单段上限 48） |
| `cmd_action_min` / `cmd_action_max` | 128 / 159 | 动作命令段 | 命令被误判、停车失效 | 固件 `CMD_BASE` |
| `enum_type_min` / `enum_type_max` | 0xA0 / 0xDF | 自定义枚举 type_id 段（hex 输入，自动转十进制） | 枚举值被当未知类型、码表解析错位 | 固件 `VALUE_TYPE::type_enum_first/last` |
| `fw_lag_stale_ms` | 300 | 监控项判旧阈值 | 新鲜度误判 | 固件 `LINK_PATROL_TICKS=30` |
| `fw_lag_extrapolate_cap_ms` | 60000 | lag 外推封顶 | 回绕后旧值被当新鲜 | 16 位时间戳 65.5s 回绕 |
| `wait_response_timeout_ms` | 100 | 静默多久重发（ms） | 调小→无谓重发；调大→确认变慢 | — |
| `response_deadline_ms` | 400 | 静默多久放弃（ms）；固件回 retry 会重置 | 调小→忙时误放弃；调大→失败发现变慢 | — |
| `table_resend_rounds` | 3 | 目录缺项“对照→补发”最多几轮 | 正常报错 | — |
| `max_groups` | 4 | 脚本建议曲线最多几组 | 脚本侧被拒 | 前端 `CHANNELS` 4 路，组数=通道数 |
| `max_items` | 4 | 每组最多几条建议曲线 | 脚本侧被拒 | 前端 4 通道 × 5 槽，每组留 1 槽空余 |
| `log_pages` / `log_page_size` | 20 / 500 | 记录池个数 / 每池行数；总容量 = 两者相乘（现值 1 万拍，100Hz 下 100s） | 池用尽后丢新帧 | 按需建池，短段只占用到的池；宽表 50 列一池约 200KB |
| `same_tick_ms` | 2.0 | 相差多少毫秒内算同一拍 | 拍被拆散或错并 | 固件 10ms 一拍，同帧共一个时间戳 |
| `log_keep_s` | 180 | 写权失效（超时/停车/断链）后记录段再留多久（秒），到期自动清 | 调小→事后导出窗口变短；调大→旧段晚回收（容量固定，不涨内存） | 只服务导出；自愿 release 不排倒计时，下次 claim 立刻清 |
| `pytest_dir` | pytest | 标定数据默认落盘目录（相对 backend/） | 数据落错目录 | — |
| `min_gap_ms` | 2 | UDP 数据报最小发送间隔（ms） | 丢包变多（不报错） | 实测 448B 单包 2/3/5ms 丢 1.25%/2.75%/1.50% |
| `batch_window_s` | 0.005 | 攒包窗口（秒） | 延迟 / 包数变化 | — |
| `batch_max_bytes` | 480 | 单数据报字节上限 | 超 MTU、丢包（不报错） | `max_payload + 3`（现值 445 → 整帧 448B）；满长帧一包只放一帧 |
| `buffer_bytes` | 4194304 | PC 侧接收缓冲（字节） | 丢包（不报错） | — |
| `max_packet_bytes` | 65535 | 单次 recvfrom 上限（字节） | 大包被截断 | UDP 单报文系统硬上限；整帧按 `max_payload` 计算 |
| `udp_bind_host` | 0.0.0.0 | UDP 监听地址 | 设备连不上 | `0.0.0.0` = 本机全部网卡 |
| `udp_bind_port` | 8888 | UDP 监听端口 | 设备连不上 / 端口冲突 | 与 Hi3861 侧 `SERVER_PORT` 一致 |
| `ws_bind_host` | 0.0.0.0 | WS 设备链路监听地址 | 调试假设备连不上 | 不是前端页面用的 8000 |
| `ws_bind_port` | 8889 | WS 设备链路监听端口 | 调试假设备连不上 | 避开后端 8000 与 UDP 8888 |
| `serial_port` | "" | 指定串口名（空串=自动探测） | 连不上 | COM5 / `/dev/ttyACM0`；优先级最高 |
| `serial_baud` | 115200 | 串口波特率 | 连不上（普通串口） | V5 CDC 虚拟口忽略此值；接普通设备按实际改 |
| `serial_match_vids` | ["0x2888"] | 认可的 USB VID（十六进制字符串） | 目标口被漏掉 | 设备管理器里的 VID；普通串口换成芯片 VID |
| `serial_match_desc` | vex, user | 认可的描述子串（**仅 vid 为空时生效**） | 目标口被漏掉 | pyserial `description` |
| `serial_round_gap_s` | 0.0 | 一轮探测完到下一轮的等待（秒） | 探测变慢 / 占用变多 | 通用上位机调大（如 5），少占别人的口 |
| `serial_open_settle_s` | 0.0 | 打开后到首个 Ping 的静置（秒） | 复位慢的设备来不及应答 | USB 转串口 DTR 复位 + bootloader 0.5~2s |
| `heartbeat_gap_s` | 0.08 | 心跳间隔（秒） | 掉线误判（不报错） | 固件 `LINK_PATROL_TICKS=30`，300ms 窗口内至少 3 个 Ping |
| `find_timeout_s` | 0.12 | 单个候选口 / WS 等 Pong 的时长（秒） | 探测变慢或误判 | 主控收到 Ping 即回 Pong，120ms 是纯保守余量 |
| `find_retry_gap_s` | 1.0 | 探测失败后的重试间隔（秒） | 重连变慢 | — |
| `poll_gap_s` | 0.05 | UDP / WS 探测线程轮询粒度（秒） | 握手变慢 | — |
| `port_try_gap_s` | 0.05 | 串口换下一个候选口前的间隔（秒） | 探测变慢 | — |
| `udp_peer_wait_s` | 0.2 | 向一个 peer 等 Pong 的窗口（秒） | 误判 | — |
| `peer_switch_timeout_s` | 3.0 | 候选 peer 多久没回 Pong 就换下一个 | 卡住或频繁切换 | — |
| `udp_broadcast_wait_s` | 1.2 | 等广播出现的时长（秒） | 发现变慢 | 板子无 peer 时 1Hz 广播 |
| `last_peer_retry_gap_s` | 0.25 | 定向重试间隔（秒） | 重连变慢 | 与总预算配套：250ms × 6 |
| `last_peer_retry_budget_s` | 1.5 | 定向重试总预算（秒） | 重连变慢 | 250ms × 6，用尽转轮流探测 |
| `pong_timeout_s` | 0.3 | 串口 / WS 判丢线的 Pong 超时（秒） | 掉线误判（不报错） | 固件 `LINK_PATROL_TICKS=30`，与心跳同一把 300ms 尺 |
| `udp_pong_timeout_s` | 2.0 | UDP 判丢线的 Pong 超时（秒） | 掉线误判（不报错） | Hi3861 实测 p99 14.6ms / max 80ms；STA 断线后 3s 重连 |

串口识别按 `serial_port` > `serial_match_vids` > `serial_match_desc` **逐级生效**（不是并集）：
有 port 就只看 port，vid 有值就不看 desc。三者全空 = 本机**全部串口**都当候选，会逐个
独占打开；接别人的设备时用 `serial_round_gap_s` 拉开探测间隔，别一直占着别人的口。

**改错不会报错、只会表现为丢包 / 掉线误判的字段**：`min_gap_ms`、
`batch_window_s`、`batch_max_bytes`、
`buffer_bytes`、`heartbeat_gap_s`、`pong_timeout_s`、
`udp_pong_timeout_s`、`serial_round_gap_s`、`serial_open_settle_s`。调这些值时先改一点、
看日志里的丢包 / 掉线记录。识别三字段改错也不报错，只会表现为「找不到设备」或「开了不该开的口」。

**留在代码里、不进 JSON 的一类**：

协议语义契约：`CmdPost` / `CmdGet` 命令字、`MONITOR_TAG_*` / `CMD_TAG_*` /
`RESP_*` 位域、`ValueType`、`Proto.Store`（下行数据层）/ `cmd_post_name_dict`。改这些不是换个数，是换一套解析
逻辑——后端/前端的分支是硬编码的（`if cmd == CmdPost.MonitorValue`），放进 JSON
只会造成“改个数字就能适配”的错觉。真要换协议就得三端一起改源码。

启动参数全在 `config.json`，不用环境变量：`udp_bind_*` / `ws_bind_*` / `serial_port` /
`serial_baud` 与识别依据同一处。

长度 / 容量 / 标识类的协议参数（`frame_head` / `max_payload` / `discovery_*` /
`req_list_max` / `cmd_action_*` / `fw_lag_*`）**不在**上面两类里：改数值即可适配、
解析逻辑不变，所以放 config.json。前端的帧长上限走设置页（本地持久化），
判据是“前端 ≥ 后端 `max_payload`”，不要求两边相等。
串口识别与会话参数（`serial_port` / `serial_baud` / `serial_match_vids` /
`serial_match_desc` / `serial_round_gap_s` / `serial_open_settle_s`）同属此类：换下位机只改数值，解析逻辑不变。

配置文件缺失、某段或某字段缺失、JSON 写坏时，启动直接抛原始异常（`FileNotFoundError` /
`KeyError` / `TypeError` / `JSONDecodeError`），不设默认值回退、不做范围检查。

## 演示模式（没有真车/真固件）

后端不内置假固件，它只是把 WS 端口开着等设备接入。没有真车时另起一个独立进程
冒充 V5：

```powershell
# 终端 1：后端
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000

# 终端 2：假固件（可指定地址与运行时长，第二个参数 0=一直跑）
.\.venv\Scripts\python -m debug.mock_ws_source
# 或显式指定：... ws://127.0.0.1:8889 30
```

- 启动顺序无所谓：后端先起会显示「WS 监听 … 等待设备接入」；假设备先起会每秒重连
- 真车时不要启动 `debug/mock_ws_source.py`：它只是调试工具，不在后端运行路径上
- 帧仍是 `A5 | Cmd | Payload | XOR` 二进制协议，装进 WS 二进制消息（协议零改动）
- 假设备顶替真 V5：四张主表 + 两张枚举码表（burst + OK 项数）、订阅后 100Hz/80ms 推送、调参回显、
  命令回执、80ms 心跳；「原地转向」永远返回 BUSY 拒绝，用来演示拒绝 toast；
  「设备备注」是 str 类型只读项（2026-10-25 协议行为）
- 断线语义：杀掉假设备进程 → 后端 `connected=false`、status `reconnecting`，已收到的
  目录缓存保留；重新拉起后回到探测态并重新被选中、清缓存并重拉全部目录表（订阅意图同步补发）
- 自测（内核级，不起服务）：`.\.venv\Scripts\python -m debug.test_mock_v5`


自测（无需串口、不起服务；改了协议/proto 后跑一遍）：

```bash
cd d:\work\vex\test1\backend
.\.venv\Scripts\python -m debug.test_protocol
.\.venv\Scripts\python -m debug.test_hub_proxy
```

> **不用 pytest 框架**（直接 `python -m` 跑，原因有二）：venv 里没装；
> 且 `backend/pytest/` 是**标定测量数据与数据处理脚本**的家（`probe_data/` 按标定项目
> 分目录 + `_wave_capture.py` 等），从 `backend/` 运行任何 pytest 都会被这个同名目录
> 遮蔽成 import 本地数据目录而崩。哪天真要装 pytest，必须**从仓库根目录**跑
> （`python -m pytest backend/debug`），别在 backend/ 里跑；更别为此改名 pytest/。

> **Python 基线固定 3.13**：

接口文档：<http://127.0.0.1:8000/docs>

## 上位机切到后端模式

前端顶栏勾选「后端」（连接目标变为 `ws://127.0.0.1:8000/ws`）。
注意：后端会对 VEX 串口做探测 / 收数，后端跑着的时候浏览器不要再直连 Web Serial——同一句柄被两边抢会互相打断。

## 连不上 / 没数据时的排查

按「请求发出去了吗 → 字节回来了吗 → 帧凑出来了吗 → 目录来了吗」四段定位：

1. **发请求后一个字节都没回**（最常见）：① 后端模式下确认只有一方在占串口（浏览器不要同时直连）；② 主控里跑的程序必须是带二进制通信协议的版本——旧程序不认识 A5 帧，收到也不会回；③ 确认主控屏幕上用户程序正在运行（不是停在下载/选择界面）；④ 换一根支持数据的 USB 线、直连电脑 USB 口再试。
2. **选错口**：后端按 `config.json` 的 `serial_port` > `serial_match_vids` > `serial_match_desc` 逐级筛候选（默认只认 VEX VID 0x2888），逐个发 Ping、每口最多等 120ms（30ms 补发一次），只留回 Pong 的口。接普通串口设备就把 VID 换成对应值（或填 `serial_port` 直连），三者全空则会试本机全部串口。V5 本身会枚举出两个 VID/PID 相同、系统区分不了的口，只有跑用户程序的 User 口回 Pong。前端直连模式要选「User 口 / User Port」。
3. **字节有回但帧全是坏的**：数据损坏/错位——检查是否串了其他设备的数据；或固件与前后端版本不匹配。
4. **链路通但对方不讲这个协议**（帧头后的命令字全不认识）：固件还是旧版，重新下载。
5. **以上都正常但表格不出来**：点「获取调参表 / 获取实参表」请求目录；个别量没数据，查该项订阅档位是否为「未订阅」。

后端模式下设备连接状态看 `GET /api/status`，端口列表看 `GET /api/ports`。链路活性按通道判定：后端每 80ms 发一次 Ping；串口 / WS 超过 0.3s 收不到 Pong 判掉线（固件 300ms 无 Ping 停推是同一事件的第二见证），Proto 随即每 5s 重试一轮并自动重连。UDP 的 Pong 超时放宽到 2.0s，且 UDP 本身不报 reconnecting（只清 peer 回发现态），由选路仲裁层补报并回到三探测。

> 2026-10-23：后端 FrameParser 的 RxStats 诊断计数（bytes/frames/badChecksum/unknownCmd/overflow）已删除——
> 后端模式下它零读者（脚本没连上读 `/api/status` 就够，链路活性由 80ms Ping +
> 按链路 Pong 超时覆盖）。前端直连模式的
> 「通信诊断」弹窗在浏览器直连串口时看原始字节与事件日志；上述排查结论即该弹窗的知识沉淀。

## 脚本

```python
from app.script_api import BackendLink

with BackendLink("http://127.0.0.1:8000", device) as bl:   # device 取 /api/status 里的 id
    bl.sub("全局X")            # 登记要记录的项（顺带提升为高速推送）
    bl.sub("航向", "push", fast=True)   # 只订阅看值的项用 push
    bl.start_log()             # 开始记录，以此刻为时间轴零点
    bl.cmd("直行", 0.1)        # 参数个数以实车命令目录 fields 为准，必须全给
    bl.sleep(1.0)              # 可被上位机停车打断
    bl.end_log()
    bl.print_log("pytest/run")       # path 是基名，默认出 run.csv
```

### 写新脚本：最短能到 15 行

便利设施：`with BackendLink(base, device) as bl`（构造即领写权/等连上/拉目录，退出自动收车收尾）、
`bl.monitor_table` / `bl.tunable_table`（后端拉取的实车目录 `中文名 → index`，调参是
`中文名 → (index, 当前值)`）。**后端不认识任何命名约定**，脚本只认实车目录里的**中文名**
或 **index**；`L2 → 左2转速` 这类别名属脚本自己的约定，在脚本侧维护
（`scripts/tools/motor_names.py` 是个可抄的样例）。分段记录惯例：每档一段
`start_log → 设值 → 保持 → end_log`，一段就是一条独立曲线，段末 `calc(..., agg=...)` 取整段标量。

```python
import sys; sys.path.insert(0, r"backend")
from scripts.tools.motor_names import motor_names     # 命名归脚本自己管
from app.script_api import BackendLink
with BackendLink("http://127.0.0.1:8000", device) as bl:
    ids = motor_names("L0")        # {'vact':'左0实际电压','rpm':'左0转速','cur':'左0电流'}
    bl.sub(ids.values())           # 登记要记录的项
    rows = []
    for v in [0.3, 0.6, 0.9, 1.2]:
        bl.start_log()             # 每档一段独立曲线
        bl.set_volt(0, v)
        bl.sleep(0.4)
        bl.end_log()
        rows.append({"v": v, "rpm": bl.calc(ids["rpm"], agg="mean")["value"]})
    bl.save_csv("pytest/l0_start.csv", rows)
```

`calc(expr, agg)` 把一段聚合成一个标量，**agg 只支持 mean / sum**；要切子区间就
`print_log` 导 csv 后脚本侧 pandas 自己切。想提前停直接 `break`
（比如"一旦转起来就停"），已 end_log 的段不受影响。原始曲线按段 `print_log(基名)` 落盘，
默认出 `.csv`；`plot=True` 加出 `.png`，`meta=True` 加出语义 `.meta.json`。

> **分析的正路是 pandas 回读**：abs_mean、std、分位、布尔过滤、派生指标这类统计，
> 一律 `print_log` 落 csv 后脚本侧 `pd.read_csv` 自己算（`df["左0转速"].abs().mean()` 一行的事），
> 不要给后端加聚合功能——API 面是棘轮，加功能十行、删功能破裂契约，
> 每条"捷径"都会招募下一个补丁。后端刻意只保留 mean/sum + 一个表达式白名单。

### 记录会话：脚本只管发命令，记录由后端干

脚本决定"记哪些项"，每段测量自己收一段记录；段内时间戳是
**相对本段零点（start_log）的毫秒**，不用对齐本地时钟，也不用自己打点。

```python
v.sub(["左0转速", "左0实际电压"])
for volt in (0.5, 1.0, 1.5):
    v.start_log()                                     # 每档一段独立记录
    # 组别 0=左组；后四个是该组逐台电压（本车 3 台，第 4 槽按命令目录补 0）
    v.cmd("组开环电压", 0, volt, 0.0, 0.0, 0.0)
    v.sleep(0.4)
    v.end_log()
    print(volt, v.calc("左0转速", agg="mean")["value"])   # 本段均值（mean/sum 二选一）

v.print_log("pytest/run")                          # 导出 CSV（默认）
```

- `print_log(基名)`：path 不带后缀，产物按 `<基名>.csv` / `<基名>.meta.json` /
  `<基名>.png` 派生。三个开关 `csv`（默认 True）/ `meta` / `plot` 组合出 5 种：
  csv、csv+meta、png、png+csv、png+csv+meta；`meta` 是 csv 的语义快照（每列单位、
  登记全集、丢帧数、时间轴含义），只能跟 csv 一起。不传 path 落
  `pytest/probe_data/log_<时间戳>.csv`
- `calc(expr, agg)`：agg 只支持 `mean` / `sum`（必填，没有逐点序列选项——
  要原始点或子区间就 `print_log` 导 csv 回读，脚本侧 pandas 切）
- **abs_mean / std / 分位 / 布尔过滤 / 派生指标：脚本侧 pandas 算**，后端不加聚合。
  常用的一档已在 `scripts/tools/seg_stats.py` 里（`std` 用总体口径除 n，与旧后端口径一致）：

  ```python
  from seg_stats import seg_stats
  st = seg_stats(res["files"]["csv"], ["左0转速"], thresholds=[5.0])  # 从 print_log 返回体取
  st["左0转速"]["abs_mean"], st["左0转速"]["ratio_ge"]["5.0"]
  ```

  它读的是 csv **按 ±2ms 同拍对齐**后的值（近邻行合并取均值，无 10ms 分桶、也不取最后），而旧后端 stats 读的是原始样本列表——
  110Hz 等高推送率下同一桶可能并进 2 个样本，`n` 会比旧口径略小。判据用比值/均值不受影响，
  拿 `n` 当样本计数时要知道这个差。
- **记录缓冲上限 5000 帧（按拍计，100Hz 约 50s），超了丢新帧，`log_dropped` 计数**。段化写法天然不会累积；万一一次记录跨很多样本，
  中途再调一次 `start_log()`（会清缓冲并重置零点）即可。

### 一次只允许一个脚本写（2026-10-24 起）

后端有把「写权」，`BackendLink()` 构造时自动领取，**脚本侧不用写任何新代码**。
第二个 `BackendLink()` 会直接失败，**不会**跑去跟前一个抢串口：

```
RuntimeError: /api/script/claim -> 409: {"detail":"写权被另一个脚本占着。请等它超时或在上位机按停车。"}
```

- **想接管正在跑的脚本**：等它租约到期（券 60s，到期时刻按 ×1.2 算，72s），或在上位机按停车立即中止并释放。
  没有抢占开关——要接管就先用已有的「强行中止」链路，比"硬抢"直白
- **写权有租约，不会永久占用**：`BackendLink` 每 48s 续一次（`_LEASE_S=60` × 0.8），到点没续即自动释放，
  席位空出来给下一个脚本；过期不能复活，只能重新 claim
- **不用管收尾**：脚本正常退出或 Ctrl+C 走 `with` 的 `__exit__` 都会 release；
  就算崩了没续期，72s 后权自己就没了，不用按停车
- **记录段比写权多活 180s**（`config.json` 的 `log_keep_s`）：失权（超时 / 停车 / 断链）即封口、停止追加，
  数据留 180s 供事后导出（`/api/log/print` 读路径不需要写权），到期自动清；正常 release 的段
  不排倒计时，留到下次 claim。claim 一律清空上一段
- 这套约束只覆盖**写路径**（`/api/sub`、`/api/cmd`、`/api/tunable`、`/api/log/start|end`、
  `/api/abort/clear`）；读路径（`status`/`column`/`value`/`print`/`calc`）随便看
- 前端完全走 WS，只用一个 `/api/connect`，所以这套互斥误伤不到上位机

为什么要这道闸：`abort` 闩锁是全局的且没有所有者，两个脚本同时在跑时，
晚来的那个 `connect()` 会顺手 `clear_abort`，把早来脚本刚吃到的停车解掉——
它以为自己在停车状态里待着，实际又开始发命令了。**先挡住第二个脚本，
比给 clear_abort 打补丁更靠得住。**

### 现成脚本（`scripts/`，按标定层级分目录）

均通过 `app.script_api.BackendLink` 走后端 HTTP（脚本构造即就绪；数据由后端记录，
脚本只发命令 + 按区间取标量），不再直连串口；先启动后端再运行。

层级即标定依赖顺序：**01~04 走开环（0x84 直设电压，绕过速度环）**，测纯物理量，
必须先经脑屏交出底盘（`is_busy` 期间 0x84 被静默丢弃）；**05 起进闭环（0x85）**。
01/02 车轮悬空，03~06 着地。

| 目录 | 脚本 | 用途 |
| --- | --- | --- |
| `01-硬件体检/` | `motor_check.py` | 逐电机体检：3V/0.5s 判堵转/空转/断线（悬空） |
| | `motor_v_test.py` | 单台伏安特性 + 启动电压诊断（**装机前**，未接入传动链） |
| | `motor_start_repeat.py` | 启动电压重复分布（随机化齿槽停位，装机前） |
| `02-电机组固有属性/` | `cal_motor_intrinsic.py` | volt_min/volt_factor 主标定（悬空·纯开环，等流搜索） |
| | `motor_share_test.py` | factor 闭环复核：同侧三台电流分流比（悬空·闭环） |
| | `neutral_curve.py` | 零扭矩电压曲线 → 每台 k_e·ω（悬空·开环，诊断向） |
| `03-摩擦垫/` | `car_vi_curve.py` | 静/动摩擦垫标定（着地·开环，等流爬坡） |
| `04-前馈表/` | `cal_kf_table.py` | kf 阻力前馈表：着地开环扫压反解 + 闭环纯前馈验证 |
| | `kf_open_sweep.py` | 老路：悬空组级开环扫描反解（`--recalc` 合并地面波形外推高速档） |
| `05-速度环/` | `speed_loop_probe.py` | 速度环诊断：开环起步/降压 + 闭环增益扫掠（带位移围栏/限速保护） |
| | `motor_speed_step.py` | 速度环阶跃响应（0x85 闭环）：上升时间/超调/稳态误差 |
| `06-几何标定/` | `cal_wheel_r.py` | 定位轮半径实测复核（着地，set_spin + 卷尺） |
| | `cal_rotation_center.py` | 旋转中心 offset 标定（着地·原地转） |
| `tools/` | `wave_dump.py` | probe 波形 CSV 按时间轴对齐打印 |
| | `wave_plot.py` | probe 波形/汇总画 PNG（仅开环相位） |
| | `plot_util.py` | 画图共用件：中文字体兜底 + `subplots/save/legend` |
| | `motor_names.py` | `L2→左2转速` 脚本侧别名约定（可抄的样例） |
| | `seg_stats.py` | **段统计共用件**：回读 `print_log` 落下的宽表 csv，返回 `{项名: {n, mean, abs_mean, abs_max, std, ratio_ge}}`（`ratio_ge` 需传 `thresholds`）。`/api/log/stats` 删除后这是取段统计的正路 |

各层的标定原理、判据与用法文档在 `scripts/docs/`（入口是 `00-标定总览.md`：
标定链顺序、悬空/着地与开环/闭环分界、每步验证手段）；主仓库 `docs/` 只放以下位机
固件为主的内容。

## 产物落盘与出图

- 所有 CSV/图统一落 `backend/pytest/probe_data/<层目录>/`（`BackendLink.out_path()` 分层，
  绝对路径原样放行）；`speed_loop_probe` 的波形再多一层 `<tag>/`
- 每个标定脚本跑完**自动出图**，与 CSV 同名同目录；`--png` 改文件名，传空字符串跳过
- 单段波形另可用 `print_log(基名, [项...], csv=, meta=, plot=)` 组合导出，
  可挑项、可多次导出（记录缓冲到下次 `start_log` 才清）
- 画图能力来自 `tools/plot_util.py`（中文字体兜底、统一 dpi、空图例不刷 warning）

## 订阅两种语义

| kind   | 当前值           | 历史记录 | 用途                                             |
| ------ | ---------------- | -------- | ------------------------------------------------ |
| `push` | ✅ 实时更新      | ❌       | **只留当前值不留历史**：看门狗读 全局X/全局Y/航向，砍带宽 |
| `log`  | ✅（自动提高速） | ✅       | start/end_log 出波形；取消登记不关推送           |
| `both` | ✅               | ✅       | 边看门狗边记录                                   |

## 读当前值（看门狗）

```python
v.read("全局X")                       # 直接拿数值，index 或中文名均可：v.read(5)
v.read("全局X", "全局Y", "航向")        # 多项一次请求 → {"全局X":.., "全局Y":.., "航向":..}
v.read_item("全局X")                   # 完整信息：index/name/value/unit/lag_ms
                                      # 看门狗主判 lag_ms：None 或 >300ms 即视为旧值
```

典型看门狗（30ms 周期）：

```python
v.sub("全局X", "push", fast=True)
while ...:
    lag = v.read_item("全局X")["lag_ms"]
    if abs(v.read("全局X")) > 0.25 or lag is None or lag > 300:
        v.stop()
    time.sleep(0.03)
```

## 安全约定

- STOPALL（`/api/stop`、上位机 STOPALL 键）：置 abort + 清发送队列与待确认表 + 停脚本记录会话，回到刚连完的干净状态；再下发所有 `SPEC=Stop` 命令字——下位机没登记时退化成只停脚本。脚本侧单项停车 `v.stop()` 只发指定那一条、走 FIFO 排队、不置 abort
- `cmd` 参数个数必须与命令目录完全一致，少参/多参都会 400；目录里带取值范围的字段（tag bit7）还会校验上下限，越界同样 400
- 心跳与重连：后端 80ms 一发 Ping；下位机 300ms 收不到 Ping 会停推监控（link_ok，communication.h LINK_PATROL_TICKS=30）。串口 / WS 超过 0.3s 收不到 Pong 判掉线并自动重连（重连后自动重拉目录、补发订阅）；WiFi/UDP 的 Pong 超时放宽到 2.0s，且 UDP 本身只清 peer 回发现态、不报 reconnecting，由选路仲裁层补报并回三探测。掉线后先按上次对端定向重试 250ms×6（预算 1.5s），用尽后转轮询（串口逐口 120ms、UDP 等广播 1.2s）；默认只开 config.json 识别依据命中的口（VEX VID 0x2888），其余串口一律不抢占；接普通设备改识别依据，填了 `serial_port` 时只开这个口、跳过其余条件
- 目录缓存：连上后自动拉全部目录表并按 index 缓存原始帧，多客户端重复请求不打车；怀疑缓存过期/半表时 `POST /api/columns/refresh` 强制刷新（或脚本里 `v.refresh_tables()`）
- 脚本退出：曾 `sub("push"/"both")` 的项应显式 `unsub`，或 finally 里 `v.clear_script_subs()` 一键清掉 script 侧订阅意图
- 不内置看门狗，按测试场景自行在脚本里超时 `v.stop()`
