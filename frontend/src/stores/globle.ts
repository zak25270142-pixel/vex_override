/**
 * 全局数据（模块级 ref/reactive 风格）。
 * 串口字节流 → FrameParser 解帧 → 写本文件的数据；组件只读这里自行视图化。
 */
import { computed, reactive, ref, watch } from 'vue'
import { serialClient, type AccessMode } from '@/services/serialClient'
import { apiBaseOf, currentWsUrl, fetchColumnStatus, normalizeBackendUrl, postApi, setDeviceTarget, shortBackendUrl } from '@/services/wsTransport'
import {
  loadPrefs,
  savePrefs,
  FRAME_HEAD_DEFAULT,
  MAX_PAYLOAD_CAP,
  MAX_PAYLOAD_MIN,
  RIGHT_WIDTH_MAX,
  RIGHT_WIDTH_MIN,
} from '@/services/persist'
import {
  CmdGet,
  CmdSpec,
  cmdSpec,
  FrameParser,
  MonitorKind,
  TableId,
  ValueType,
  subscribe,
  setTunable,
  requestColumn,
  enumTypeNames,
  commandSend,
  buildFrame,
  ping,
  tagFast,
  tagKind,
  tagSubscribed,
  formatFloat32,
  typeName,
  valueSize,
  getBit,
  getLow,
  RespStatus,
  RESP_ERR_NAMES_ZH,
  type ColumnItem,
  type CmdColumnItem,
  type KeyColumnItem,
  type RxEvent,
  BAUD_CDC,
} from '@/services/protocol'
import { CHANNELS, FAST_PERIOD, PLOT_WINDOW_S, TRACE_BUF_CAP } from '@/config/workspace'
import type { ChartSuggestion, ColumnStats, ColumnTable } from '@/services/transport'
import type { WorkView } from '@/config/workspace'

/* ===== 连接 ===== */
export const serialSupported = ref(serialClient.supported)
/** 演示模式（持久化：下次打开沿用上次的选择） */
export const demoMode = ref(loadPrefs().demo)
/** 后端模式：经本机 Python backend 中转，可与测试脚本共存（持久化） */
export const backendMode = ref(loadPrefs().backend)
/** 后端 WS 地址（持久化覆盖值优先，否则按页面来源推导）。改完要重新连接才生效 */
export const backendUrl = ref(loadPrefs().backendUrl ?? currentWsUrl())
/** 地址在输入框里的简写形态：ws://host:port/ws → host:port，省得手打首尾 */
export const backendUrlShort = computed(() => shortBackendUrl(backendUrl.value))
export const connState = ref(serialClient.state)
export const connected = computed(() => connState.value === 'connected')
/** 串口不可用时的提示：http 页面（非 localhost）浏览器直接隐藏 navigator.serial，
 *  这时不是浏览器不行，而是缺安全上下文，要指到 HTTPS 或本地运行 */
export const serialBlockedText = ref(
  window.isSecureContext
    ? '浏览器不支持 Web Serial，请使用 Chrome / Edge'
    : '当前页面非 HTTPS，浏览器已隐藏串口接口；实机连接需 HTTPS 或本地运行',
)
export const statusText = ref(serialSupported.value ? '未连接' : serialBlockedText.value)
/** User 口是 USB CDC，波特率无实际意义，固定值仅为满足 Web Serial API */
export const baud = BAUD_CDC
/** 顶栏"自动连接"开关（持久化）：页面加载与断线后自动重连 */
export const autoConnect = ref(loadPrefs().autoConnect)

/* ===== 外壳 ===== */
/** 强制电脑版页面（持久化）：手机/平板在设置里开启后忽略宽度与触控判断 */
export const desktopView = ref(loadPrefs().desktopView)
/** 切换「电脑版页面」：立即落盘；App.vue 的外壳判断随之重算 */
export function setDesktopView(on: boolean): void {
  desktopView.value = on
  savePrefs({ desktopView: on })
}

/* ===== 分页 / 参数表切换 ===== */
export const view = ref<WorkView>('params')
/** 调参表 = 下位机 tunable 目录；实参表 = monitor 目录（实时监视量） */
export const paramTable = ref<'tunable' | 'monitor'>('monitor')
export const keyword = ref('')

/* ===== 通信诊断（让"点了没反应"能定位到具体环节） ===== */
export interface DiagLog {
  t: string
  /** TX=发出的请求 RX=收到的字节 EVT=状态/目录事件 ERR=错误 ACK=固件回执确认 */
  dir: 'TX' | 'RX' | 'EVT' | 'ERR' | 'ACK'
  text: string
}
export const commStats = reactive({
  txFrames: 0, // 已发出的请求帧
  txBytes: 0,
  rxChunks: 0, // 串口到达的数据块次数
  rxBytes: 0,
  frames: 0, // 成功解析的帧
  badChecksum: 0,
  unknownCmd: 0,
  overflow: 0,
  columnFrames: 0, // 其中目录帧条数
  valueFrames: 0, // 其中监控值帧条数
})
export const commLog = ref<DiagLog[]>([])
export const diagOpen = ref(false)
const MAX_DIAG_LOGS = 120
let lastRxLogAt = 0

function toHex(data: Uint8Array, max = 24): string {
  const n = Math.min(data.length, max)
  const s = Array.from(data.subarray(0, n), (b) => b.toString(16).padStart(2, '0')).join(' ')
  return data.length > n ? `${s} …(+${data.length - n}B)` : s
}

function pushDiag(dir: DiagLog['dir'], text: string): void {
  const d = new Date()
  const t = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(
    d.getSeconds(),
  ).padStart(2, '0')}.${String(d.getMilliseconds()).padStart(3, '0')}`
  commLog.value.unshift({ t, dir, text })

  // RX 原始字节是高频日志，单独限 60 条；
  // TX/EVT/ERR 是关键事件，不许被高频 RX 挤出窗口
  let rxCount = 0
  for (let i = 0; i < commLog.value.length; i++) {
    if (commLog.value[i]!.dir !== 'RX') continue
    rxCount++
    if (rxCount > 60) {
      commLog.value.splice(i, 1)
      i--
    }
  }
  if (commLog.value.length > MAX_DIAG_LOGS) {
    // 超总量时也只从最老的 RX 条目开始淘汰
    for (let i = commLog.value.length - 1; i >= 0 && commLog.value.length > MAX_DIAG_LOGS; i--) {
      if (commLog.value[i]!.dir === 'RX') commLog.value.splice(i, 1)
    }
    // 极端情况下全是关键事件才硬截
    if (commLog.value.length > MAX_DIAG_LOGS) commLog.value.length = MAX_DIAG_LOGS
  }
}

export function clearDiag(): void {
  commLog.value = []
  commStats.txFrames = 0
  commStats.txBytes = 0
  commStats.rxChunks = 0
  commStats.rxBytes = 0
  commStats.frames = 0
  commStats.badChecksum = 0
  commStats.unknownCmd = 0
  commStats.overflow = 0
  commStats.columnFrames = 0
  commStats.valueFrames = 0
  parser.clearStats()
}

/* ===== 操作提示 toast：固件回执异常的即时提示 =====
   两个来源：
   ① Response 帧非 OK——store 自己解析（直连串口/后端模式都看得到这帧）；
   ② E1 结论帧——补发预算耗尽/无法结算，只有后端知道，前端等不到透传帧。 */
export interface UiAlert {
  id: number
  level: 'reject' | 'retry' | 'giveup'
  text: string
}
export const uiAlerts = ref<UiAlert[]>([])
/** toast 自动消失时长：提示是快照不是账本，完整记录在诊断日志里 */
const ALERT_TTL_MS = 6000
/** 同屏上限：超出丢最旧，防止固件连续拒绝时糊满屏幕 */
const ALERT_MAX = 4
let alertSeq = 0

export function pushAlert(level: UiAlert['level'], text: string): void {
  const id = ++alertSeq
  uiAlerts.value.push({ id, level, text })
  while (uiAlerts.value.length > ALERT_MAX) uiAlerts.value.shift()
  window.setTimeout(() => {
    const i = uiAlerts.value.findIndex((a) => a.id === id)
    if (i >= 0) uiAlerts.value.splice(i, 1)
  }, ALERT_TTL_MS)
}

export function dismissAlert(id: number): void {
  const i = uiAlerts.value.findIndex((a) => a.id === id)
  if (i >= 0) uiAlerts.value.splice(i, 1)
}

/* ===== 回显命令字 → 带中文名的描述（诊断/toast 用，与后端 hub._cmd_label 同规则） ===== */
const BUILTIN_CMD_NAMES: Record<number, string> = {
  [CmdGet.RequestColumn]: '请求目录',
  [CmdGet.Subscribe]: '订阅监控项',
  [CmdGet.SetTunable]: '写调参项',
  [CmdGet.KeyEvent]: '按键事件',
  [CmdGet.Ping]: '心跳',
}

/** 目录请求统一成一个命令字，具体哪张表看回显 payload 的第 2 字节（[payloadlen][id]） */
const TABLE_NAMES: Record<number, string> = {
  [TableId.Tunable]: '调参目录',
  [TableId.Monitor]: '监控目录',
  [TableId.Command]: '命令目录',
  [TableId.Key]: '按键目录',
}
function tableLabel(id: number): string {
  if (id >= TableId.EnumBase && id <= TableId.EnumLast) return `枚举码表 0x${id.toString(16).padStart(2, '0')}`
  return TABLE_NAMES[id] ?? `表 0x${id.toString(16).padStart(2, '0')}`
}

/** 动作命令名查命令表；SetTunable/Subscribe 的回显首字节是 index，反查参数表项名 */
function cmdLabel(cmd: number, echo: Uint8Array): string {
  if (cmd === CmdGet.SetTunable && echo.length > 0) {
    const item = tunableMap[echo[0]!]
    if (item) return `写调参项「${item.name}」`
  }
  if (cmd === CmdGet.Subscribe && echo.length > 0) {
    const item = monitorMap[echo[0]!]
    if (item) return `订阅监控项「${item.name}」`
  }
  if (cmd === CmdGet.RequestColumn && echo.length >= 2) {
    return `请求${tableLabel(echo[1]!)}`
  }
  const c = commandMap[cmd]
  if (c) return `动作命令「${c.name}」`
  return BUILTIN_CMD_NAMES[cmd] ?? `命令 0x${cmd.toString(16).padStart(2, '0')}`
}

/**
 * 统一的发帧出口：记日志、捕获异常上屏（原来 send 抛错无人接，表现就是"没反应"）。
 * quiet 用于 1s 一次的心跳：成功不刷诊断日志（否则日志全是心跳），但计数照加；
 * 失败无论是否 quiet 都上屏，断线必须看得见。
 */
async function sendFrame(frame: Uint8Array, label: string, quiet = false): Promise<boolean> {
  try {
    await serialClient.send(frame)
    commStats.txFrames++
    commStats.txBytes += frame.length
    if (!quiet) pushDiag('TX', `${label}：${toHex(frame)}`)
    return true
  } catch (e) {
    const msg = `${label}发送失败：${(e as Error).message}`
    statusText.value = msg
    pushDiag('ERR', msg)
    return false
  }
}

/**
 * 按键事件统一出口：A5 06 <index> <state> XOR，state 1=按下 0=抬起。
 * 只在边沿变化时调用；按住不重发。
 * WebSerial 直连模式：发完等固件 Response，100ms 没回执补发同一帧，最多 3 次；
 * 后端模式：重发由 backend 的待确认表负责，前端不重复做。
 */
const KEY_ACK_TIMEOUT_MS = 100
const KEY_ACK_RETRIES = 3
interface PendingKeyAck {
  state: 0 | 1
  timer: number
}
/** index → 待确认按键事件：同一 index 只保留最新目标电平，旧电平的补发随新事件作废 */
const pendingKeyAcks = new Map<number, PendingKeyAck>()

function clearKeyAck(index: number): void {
  const p = pendingKeyAcks.get(index)
  if (p) clearTimeout(p.timer)
  pendingKeyAcks.delete(index)
}

function clearAllKeyAcks(): void {
  for (const p of pendingKeyAcks.values()) clearTimeout(p.timer)
  pendingKeyAcks.clear()
}

/** 固件回执结算：只有状态匹配才清，旧电平的迟到回执不碰新事件 */
function settleKeyAck(index: number, state: 0 | 1): void {
  const p = pendingKeyAcks.get(index)
  if (!p || p.state !== state) return
  clearKeyAck(index)
}

/** 发送失败：只清自己这一条，别误删同 index 已经发出的新电平 */
function dropKeyAck(index: number, state: 0 | 1): void {
  const p = pendingKeyAcks.get(index)
  if (!p || p.state !== state) return
  clearKeyAck(index)
}

/** 挂下一次补发；入口先登记再发送，回执即使抢在 await 前到达也能正常结算 */
function armKeyAck(index: number, state: 0 | 1, retries: number): void {
  const p = pendingKeyAcks.get(index)
  if (!p || p.state !== state) return
  if (retries <= 0) {
    clearKeyAck(index)
    pushDiag('ERR', `按键 #${index} 事件未确认（已补发 ${KEY_ACK_RETRIES} 次）`)
    return
  }
  if (p.timer !== 0) clearTimeout(p.timer) // 老定时器先撤，避免同一条目挂两只表
  p.timer = window.setTimeout(() => {
    const cur = pendingKeyAcks.get(index)
    if (!cur || cur.state !== state) return
    void sendFrame(buildFrame(CmdGet.KeyEvent, [index, state]), '按键事件', true)
    armKeyAck(index, state, retries - 1)
  }, KEY_ACK_TIMEOUT_MS)
}

export async function sendKeyEvent(index: number, state: 0 | 1): Promise<boolean> {
  if (!connected.value) return false
  clearKeyAck(index) // 新边沿覆盖旧待确认
  const track = !serialClient.isBackend
  if (track) pendingKeyAcks.set(index, { state, timer: 0 })
  const ok = await sendFrame(buildFrame(CmdGet.KeyEvent, [index, state]), '按键事件', true)
  if (!ok) {
    dropKeyAck(index, state)
    return false
  }
  if (track) armKeyAck(index, state, KEY_ACK_RETRIES)
  return true
}

/* ===== 心跳：连上后每 80ms 发 Ping，主控回 Pong；主控 300ms 收不到会停推监控值并收车 ===== */
let pingTimer: number | null = null

function stopPing(): void {
  if (pingTimer !== null) {
    clearInterval(pingTimer)
    pingTimer = null
  }
}

function startPing(): void {
  stopPing()
  // 立刻先发一个：主控看门狗第一个巡视周期（300ms）内必须见到 Ping，
  // 干等到首个 80ms 间隔虽然也够，但立即发能让"刚连上"的链路最快被认可
  void sendFrame(ping(), '心跳Ping', true)
  pingTimer = window.setInterval(() => {
    void sendFrame(ping(), '心跳Ping', true)
  }, 80)
}

/* ===== 两张参数目录（key=下位机数组下标 index） ===== */
export const tunableMap = reactive<Record<number, ColumnItem>>({})
export const monitorMap = reactive<Record<number, ColumnItem>>({})

/** 监控项 index → 中文名。曲线建议帧只传 index，名字前端查目录表重建。 */
export function monitorName(index: number): string {
  return monitorMap[index]?.name ?? String(index)
}
/** 动作命令目录（key=命令字 0x80~0x9F），右侧下发表单按它渲染 */
export const commandMap = reactive<Record<number, CmdColumnItem>>({})
/** 按键目录（key=按键表 index）。S1 只做存储，按键配置 UI 留到 S2 */
export const keyMap = reactive<Record<number, KeyColumnItem>>({})
/** 枚举码表（key=type_id 0xA0~0xDF，value=值→中文标签）。显示层翻译用 */
const enumRequested = new Set<number>() // 本会话已拉过标签的 type_id，防重复请求
export const enumMap = reactive<Record<number, Map<number, string>>>({})

/* ===== 目录完整性：前端自算，后端模式连上时从 GET /api/status/{device}/columns 取初值 =====
   键为 tunable/monitor/cmd/key。expected=下位机登记的总项数（null=还没收到过），
   received=已收到的目录项数，complete=两者是否相等。只报数量，不推断缺了哪个 index。 */
export const columnStatus = reactive<ColumnStats>({
  tunable: { expected: null, received: 0, complete: false },
  monitor: { expected: null, received: 0, complete: false },
  cmd: { expected: null, received: 0, complete: false },
  key: { expected: null, received: 0, complete: false },
})

/** 目录 table_id → 对外表名；Response OK 的 reason[0] 是该表本轮总项数。 */
const COLUMN_BY_TABLE: Record<number, ColumnTable> = {
  [TableId.Tunable]: 'tunable',
  [TableId.Monitor]: 'monitor',
  [TableId.Command]: 'cmd',
  [TableId.Key]: 'key',
}

/** 完整性不再由后端推：从透传的目录帧（4 张表长度）与 Response OK 自算。 */
function refreshColumnStatus(): void {
  const counts: Record<ColumnTable, number> = {
    tunable: Object.keys(tunableMap).length,
    monitor: Object.keys(monitorMap).length,
    cmd: Object.keys(commandMap).length,
    key: Object.keys(keyMap).length,
  }
  for (const t of Object.keys(counts) as ColumnTable[]) {
    columnStatus[t].received = counts[t]
    columnStatus[t].complete = columnStatus[t].expected !== null && counts[t] === columnStatus[t].expected
  }
}

export interface ColumnStatusView {
  text: string
  /** 数量对不上：用黄色轻提示（不是错误，不弹窗） */
  warn: boolean
}

/** 目录完整性文案：总数未知→只报已收；齐了→「共 N 项」；缺项→「已收/总数」。
    完全没数据（未连后端）返回空串，调用方据此回落到本地行数或整条隐藏 */
export function columnStatusView(table: ColumnTable): ColumnStatusView {
  const s = columnStatus[table]
  if (s.expected === null) return { text: s.received > 0 ? `已收 ${s.received} 项` : '', warn: false }
  if (s.complete) return { text: `共 ${s.expected} 项`, warn: false }
  return { text: `${s.received}/${s.expected} 项`, warn: true }
}

/** 断开时清空：完整性只属于后端会话，留着会在切到串口/演示模式后假装是当前目录的状态 */
function clearColumnStatus(): void {
  for (const t of Object.keys(columnStatus) as ColumnTable[]) {
    columnStatus[t].expected = null
    columnStatus[t].received = 0
    columnStatus[t].complete = false
  }
}

/**
 * 停车类特化命令（tag 的 SPEC 位 == Stop），按命令字排序。
 * 桌面右栏底部与手机底部常驻停车条共用这一份——过滤规则写两遍迟早会长歪。
 * 目录未到 / 固件没登记时是空数组，调用方一律 v-if 整条不渲染（不放按了没反应的假按钮）。
 */
export const stopCmds = computed<CmdColumnItem[]>(() =>
  Object.values(commandMap)
    .filter((c) => cmdSpec(c.tag) === CmdSpec.Stop)
    .sort((a, b) => a.index - b.index),
)
/** 已发出 SetTunable、尚未收到回显确认的调参项 index（右侧面板显示"等待确认"） */
export const pendingTunable = reactive(new Set<number>())
/** 参数表单击选中的调参项 index（右侧底部缩略卡据此编辑）；null=未选中 */
export const selectedTunableIndex = ref<number | null>(null)
export const selectedTunableItem = computed<ColumnItem | null>(() =>
  selectedTunableIndex.value === null ? null : (tunableMap[selectedTunableIndex.value] ?? null),
)
/** 实参表单击选中的监控量 index（右侧底部缩略卡据此查看实时值/订阅/5s 简图）；null=未选中 */
export const selectedMonitorIndex = ref<number | null>(null)
export const selectedMonitorItem = computed<ColumnItem | null>(() =>
  selectedMonitorIndex.value === null ? null : (monitorMap[selectedMonitorIndex.value] ?? null),
)

/** 选中互斥：同时只保留一个缩略卡焦点，后点的覆盖前一个 */
export function selectTunable(index: number | null): void {
  selectedTunableIndex.value = index
  if (index !== null) selectedMonitorIndex.value = null
}
export function selectMonitor(index: number | null): void {
  selectedMonitorIndex.value = index
  if (index !== null) selectedTunableIndex.value = null
}
/** index→超时计时器：超时还没收到 SetTunable 的 Response 就判失败，避免一直转圈 */
const setTimers = new Map<number, number>()
const SET_ACK_TIMEOUT_MS = 2000
/** 监控量最新值，由 50ms 定时刷新从高频原始缓冲搬运（避免 100Hz 直接触发响应式） */
export const monitorLatest = reactive<Record<number, any>>({})

/* ===== 电池电量（V5 Brain.Battery.capacity()，低速推送）=====
   按中文名"电池电量"在 monitorMap 里定位，不依赖 index：真机/演示同名同义，
   且 index 随表增删变动；前端只展示，协议层无需为它新增字段。 */
const BATTERY_NAME = '电池电量'
export const batteryItem = computed<ColumnItem | null>(() => {
  for (const it of Object.values(monitorMap)) {
    if (it.name === BATTERY_NAME) return it
  }
  return null
})
export const batteryLevel = computed<number | null>(() => {
  const it = batteryItem.value
  // 断线必须判空：monitorLatest 停推后留着最后一次读数，继续显示会伪装成"电量正常"。
  // 宁可显示"未知"（徽标画叉），也不要拿旧值骗人——安全相关的量尤其不能冻结。
  if (!it || !connected.value) return null
  const v = monitorLatest[it.index]
  return typeof v === 'number' ? v : null
})

/* ===== 场地位姿（x/y 单位米，yaw 单位度、顺时针正、0°朝 X+） ===== */
export const pose = reactive({ x: 0, y: 0, yaw: 0, valid: false })

/* ===== 曲线：4 个通道，每通道至多 5 条追踪曲线 ===== */
/** 每通道追踪槽上限（槽位颜色取 --channel-1~5，见 base.css）
    4→5：手机曲线页是「单通道 × 5 轨迹」，与桌面共用同一份 channelTraces[0]，
    不另开一套状态；槽位颜色由 ChartView 按序号解析，第 5 条用新增的 --channel-5 */
export const TRACE_MAX = 5
/** traces[ch]：该通道当前追踪的监控量 index，按槽位顺序排列 */
export const channelTraces = reactive<number[][]>(CHANNELS.map(() => []))
/** 当前在右栏配置 / 大图查看的通道，null=未选中 */
export const focusCh = ref<number | null>(null)
/** 显示模式：false=2×2分图，true=选中通道大图 */
export const bigView = ref(false)

/* ===== 右侧工作区：标签分页 + 折叠 + 可拖拽宽度 ===== */
/** 右栏标签：context=随主视图变化的上下文面板，command=任务下发，tunable/monitor=迷你列表，keys=按键快速触发 */
export type RightTab = 'command' | 'tunable' | 'monitor' | 'context' | 'keys'
export const rightTab = ref<RightTab>('command')
/** 右栏折叠：收成最右侧一条竖条，点一下展开 */
export const rightCollapsed = ref(false)
/** 右栏宽度占工作区比例（折叠不改它，展开时恢复上次值） */
export const rightWidthPct = ref(loadPrefs().layout.rightWidthPct)
export { RIGHT_WIDTH_MAX, RIGHT_WIDTH_MIN }

// 切主视图时落到合理默认标签。
// 折叠状态不随切页重置——折叠条始终可见，用户自己决定何时展开
watch(view, (v) => {
  if (v === 'map') rightTab.value = 'context'
  else if (v === 'chart') rightTab.value = focusCh.value !== null ? 'context' : 'command'
  else rightTab.value = 'command'
})

// 选中曲线通道时跳到「曲线设置」标签
watch(focusCh, (v) => {
  if (v !== null && view.value === 'chart') rightTab.value = 'context'
})

// 在调参表/实参表点中一行时，右栏自动跳到对应的详情标签
watch(selectedTunableIndex, (v) => {
  if (v !== null && view.value === 'params' && paramTable.value === 'tunable') {
    rightTab.value = 'tunable'
  }
})
watch(selectedMonitorIndex, (v) => {
  if (v !== null && view.value === 'params' && paramTable.value === 'monitor') {
    rightTab.value = 'monitor'
  }
})

/** 每通道独立的坐标轴配置（x 时间窗口、y 自动/手动量程） */
export interface ChannelAxisCfg {
  windowS: number
  yAuto: boolean
  yMin: number
  yMax: number
}
export const channelCfg = reactive<ChannelAxisCfg[]>(
  CHANNELS.map(() => ({ windowS: PLOT_WINDOW_S, yAuto: true, yMin: 0, yMax: 1 })),
)

/**
 * 追踪量强制高速档：加入通道时先记下用户原挡位，再升到高速（100Hz），
 * 导出宽表才能按 10ms 节拍对齐；取消追踪时还原原挡位。
 * 用 sendSubscribe（不写持久化意向），避免自动提速污染用户的订阅设置
 */
const traceOrigSubs = new Map<number, { sub: boolean; fast: boolean }>()

/** 改动某通道已有槽位的追踪项：raw='' 移除该槽，否则换成新 index（同通道禁重复） */
export function pickTrace(ch: number, slot: number, raw: string): void {
  const list = channelTraces[ch]!
  const before = tracedIndices()
  if (raw === '') {
    list.splice(slot, 1)
  } else {
    const index = Number(raw)
    if (list.some((v, k) => k !== slot && v === index)) return
    if (slot < list.length) list[slot] = index
    else if (list.length < TRACE_MAX) list.push(index)
  }
  syncTraceSubs(before, tracedIndices())
}

/** 末尾空槽添加追踪项（raw='' 是占位"未选择"，忽略） */
export function addTrace(ch: number, raw: string): void {
  if (raw === '') return
  pickTrace(ch, channelTraces[ch]!.length, raw)
}

/** 当前被任一通道追踪的 index 集合 */
function tracedIndices(): Set<number> {
  const s = new Set<number>()
  for (const list of channelTraces) for (const i of list) s.add(i)
  return s
}

/** 新加入追踪的量提速、取消追踪的量还原（同一量被多通道共享，只在整个集合里增删时动手） */
function syncTraceSubs(before: Set<number>, after: Set<number>): void {
  for (const idx of after) {
    if (before.has(idx)) continue
    rememberTraceOrigin(idx)
    void sendSubscribe(idx, true, true)
  }
  for (const idx of before) {
    if (after.has(idx)) continue
    const orig = traceOrigSubs.get(idx)
    traceOrigSubs.delete(idx)
    if (orig && !(orig.sub && orig.fast)) void sendSubscribe(idx, orig.sub, orig.fast)
  }
}

/* ===== 脚本推荐的曲线配置（backend op="chart_suggest"） =====
   只留最新一条：新建议直接顶掉旧的并重新计时——脚本在循环里每档都推时，
   堆成一摞既看不清也没意义。后端同样不留存，前后一致。 */
export const chartSuggestion = ref<ChartSuggestion | null>(null)
/** 建议条存在时长：超时即等价于"忽略"（提示是快照，不做账本） */
export const SUGGEST_TTL_MS = 5000
let suggestTimer: number | null = null

/** 收到一条新建议：顶掉旧建议并重新计时 */
export function pushChartSuggestion(s: ChartSuggestion): void {
  chartSuggestion.value = s
  if (suggestTimer !== null) window.clearTimeout(suggestTimer)
  suggestTimer = window.setTimeout(() => {
    suggestTimer = null
    chartSuggestion.value = null
  }, SUGGEST_TTL_MS)
}

/** 关闭建议条（忽略 / 应用后都走这里） */
export function dismissChartSuggestion(): void {
  if (suggestTimer !== null) window.clearTimeout(suggestTimer)
  suggestTimer = null
  chartSuggestion.value = null
}

/**
 * 应用建议：整份覆盖——先清空所有通道，再按 groups 逐通道写入（空组=该通道清空）。
 *
 * 必须用 syncTraceSubs 收尾：新进追踪的量要提速到 fast 才有 100Hz 数据，
 * 被顶掉的量要还原原挡位。直接改数组会得到几条永远不来的空曲线。
 * 写入走 push 而非 pickTrace：pickTrace 单次只改一个槽，覆盖语义下逐槽调用
 * 会触发多次订阅 diff，push 完统一 diff 一次更干净。
 */
export function applyChartSuggestion(): void {
  const s = chartSuggestion.value
  if (!s) return
  const before = tracedIndices()
  for (const list of channelTraces) list.splice(0)
  s.groups.forEach((group, ch) => {
    const list = channelTraces[ch]
    if (!list) return
    for (const idx of group) {
      if (list.length >= TRACE_MAX) break
      if (list.includes(idx)) continue
      list.push(idx)
    }
  })
  syncTraceSubs(before, tracedIndices())
  dismissChartSuggestion()
}

/** 记录用户原挡位（只记一次）：优先取持久化意向，其次主控当前挡位 */
function rememberTraceOrigin(idx: number): void {
  if (traceOrigSubs.has(idx)) return
  const want = desiredSubs.get(idx)
  const item = monitorMap[idx]
  if (want) traceOrigSubs.set(idx, { sub: want.sub, fast: want.fast })
  else if (item) traceOrigSubs.set(idx, { sub: tagSubscribed(item.tag), fast: tagFast(item.tag) })
  else traceOrigSubs.set(idx, { sub: true, fast: false })
}

/* ===== 持久化：订阅意向 + 曲线配置 ===== */
/**
 * 用户期望的订阅档位（按 monitor index，含退订）。
 * 订阅态本身寄生在 monitorMap[index].tag 的位域里，而每次 fetchMonitor 都会清表重建，
 * 所以必须单独留一份意向，重连后据此补发订阅帧。
 */
const desiredSubs = new Map<number, { sub: boolean; fast: boolean }>()
/** 本次连接已补发过订阅的 index，防止重复拉目录时重发 */
const restoredSubs = new Set<number>()

/** 目录项到达后，按持久化意向补发订阅（逐项触发，天然与目录分批同节奏） */
function restoreSubscription(item: ColumnItem): void {
  const want = desiredSubs.get(item.index)
  if (!want || restoredSubs.has(item.index)) return
  restoredSubs.add(item.index)
  // 与主控当前状态一致就无需发帧（多为"本来就没订阅过"的项）
  if (tagSubscribed(item.tag) === want.sub && tagFast(item.tag) === want.fast) return
  void setSubscription(item.index, want.sub, want.fast)
}

/** 应用启动时把持久化配置写回响应式状态；须在任何组件挂载前调用 */
export function restorePrefs(): void {
  const prefs = loadPrefs()
  for (const [k, v] of Object.entries(prefs.subs)) desiredSubs.set(Number(k), v)
  prefs.chart.traces.forEach((list, ch) => {
    if (ch < channelTraces.length) channelTraces[ch] = list.slice(0, TRACE_MAX)
  })
  prefs.chart.cfg.forEach((c, ch) => {
    const target = channelCfg[ch]
    if (target) Object.assign(target, c)
  })
  focusCh.value = prefs.chart.focusCh
  bigView.value = prefs.chart.bigView
  rightWidthPct.value = prefs.layout.rightWidthPct
  rightCollapsed.value = prefs.layout.rightCollapsed
}

/** 曲线配置改动即落盘（savePrefs 内部已防抖） */
watch(
  [channelTraces, channelCfg, focusCh, bigView],
  () => {
    savePrefs({
      chart: {
        traces: channelTraces.map((l) => l.slice()),
        cfg: channelCfg.map((c) => ({ ...c })),
        focusCh: focusCh.value,
        bigView: bigView.value,
      },
    })
  },
  { deep: true },
)

/** 右栏宽度/折叠改动即落盘 */
watch([rightWidthPct, rightCollapsed], () => {
  savePrefs({ layout: { rightWidthPct: rightWidthPct.value, rightCollapsed: rightCollapsed.value } })
})

/* ===== 订阅档位展示文案（tag 为位域：先看语义种类，再按订阅位拼档位） ===== */
export function tagLabel(tag: number): string {
  const kind = tagKind(tag)
  if (kind === MonitorKind.PosX) return '位置X'
  if (kind === MonitorKind.PosY) return '位置Y'
  if (kind === MonitorKind.Yaw) return '航向'
  if (!tagSubscribed(tag)) return '未订阅'
  return tagFast(tag) ? '高速' : '低速'
}

/** 可绑到曲线通道的监听量：数值类型且当前已订阅（x/y/yaw 也算） */
export const plottableItems = computed<ColumnItem[]>(() =>
  sortedMonitor(monitorMap).filter((it) => tagSubscribed(it.tag) && valueSize(it.type) > 0),
)

function sortedIndices(map: Record<number, ColumnItem>): number[] {
  return Object.keys(map)
    .map(Number)
    .sort((a, b) => a - b)
}

export function sortedMonitor(map: Record<number, ColumnItem>): ColumnItem[] {
  // 已订阅优先（高速排前），同档按 index；未订阅按 index 跟在后面
  return sortedIndices(map)
    .map((i) => map[i]!)
    .sort((a, b) => {
      const sa = tagSubscribed(a.tag) ? 1 : 0
      const sb = tagSubscribed(b.tag) ? 1 : 0
      if (sa !== sb) return sb - sa
      if (sa === 1) {
        const fa = tagFast(a.tag) ? 1 : 0
        const fb = tagFast(b.tag) ? 1 : 0
        if (fa !== fb) return fb - fa
      }
      return a.index - b.index
    })
}

/** 参数表页面实际渲染的行（带搜索过滤） */
export const visibleRows = computed<ColumnItem[]>(() => {
  const map = paramTable.value === 'monitor' ? monitorMap : tunableMap
  const list =
    paramTable.value === 'monitor' ? sortedMonitor(map) : sortedIndices(map).map((i) => map[i]!)
  const kw = keyword.value.trim().toLowerCase()
  if (kw === '') return list
  return list.filter(
    (it) =>
      it.name.toLowerCase().includes(kw) ||
      String(it.index).includes(kw) ||
      typeName(it.type).includes(kw),
  )
})

/* ===== 高频数据的非响应式缓冲（串口回调里写，定时/组件按需读） ===== */
/** 追踪曲线环形缓冲：写满后覆盖最旧数据，图表显示与导出共用同一份 */
interface SeriesBuf {
  t: Float64Array
  v: Float64Array
  /** 下一个写入位置 */
  head: number
  /** 已存点数（≤ TRACE_BUF_CAP） */
  len: number
}
const seriesBuf = new Map<number, SeriesBuf>()
const rawLatest: Record<number, any> = {}
const rawPose = { x: 0, y: 0, yaw: 0 }

/* ===== 下位机时间戳展开：帧里带的是毫秒时钟低16位（65.536s回绕），曲线要的是单调时间轴 =====
   按相邻帧的无符号差分累加成连续毫秒：差分小于半圈算前进，否则算回退一整圈。
   差分跨回绕天然成立，只要求相邻两帧间隔 < 32.7s（掉线收车的几百毫秒远够）。 */
let stampRaw = -1
let stampMs = 0
function expandStamp(raw: number): number {
  if (stampRaw >= 0) {
    const diff = (raw - stampRaw + 65536) % 65536
    stampMs += diff < 32768 ? diff : diff - 65536
  }
  stampRaw = raw
  return stampMs
}
/** 最新样本的下位机时刻（秒）：曲线 x 轴与导出的"现在"以此为准，与 performance.now() 不同源 */
export function getLatestT(): number {
  return stampMs / 1000
}

/**
 * 采样时刻（秒）——所有时间序列缓冲统一用它存 t。
 *
 * ⚠️ 单位契约：缓冲里的 t、getLatestT()、FAST_PERIOD、导出的 t 列**全是秒**。
 * expandStamp() 内部是毫秒（回绕展开按 16 位毫秒时钟算），出这个函数必须换算。
 * 01813be 曾直接把 expandStamp() 的毫秒塞进 buf.t，导致曲线点 x = 毫秒 - 秒，
 * 整条线跑到 x 轴可视区（[-windowS, 0]）外 → 通道加了曲线也不画；导出对齐 likewise。
 */
function stampSec(raw: number): number {
  return expandStamp(raw) / 1000
}

/* ===== 实参缩略卡 5s 简易示波缓冲（仅当前选中的一个 monitor index，不强制提速） ===== */
const MINI_CAP = 512 // 5s @ 100Hz 足够；环形覆盖最旧点
const miniBuf: SeriesBuf = {
  t: new Float64Array(MINI_CAP),
  v: new Float64Array(MINI_CAP),
  head: 0,
  len: 0,
}
/** 缩略卡读取的缓冲快照接口（与曲线 SeriesBuf 同结构） */
export interface MiniSeries {
  t: Float64Array
  v: Float64Array
  head: number
  len: number
  cap: number
}
export function getMiniSeries(): MiniSeries {
  return { ...miniBuf, cap: MINI_CAP }
}
function miniPush(t: number, v: number): void {
  miniBuf.t[miniBuf.head] = t
  miniBuf.v[miniBuf.head] = v
  miniBuf.head = (miniBuf.head + 1) % MINI_CAP
  if (miniBuf.len < MINI_CAP) miniBuf.len++
}
function miniClear(): void {
  miniBuf.head = 0
  miniBuf.len = 0
}
// 选中监控量变化时清空缓冲，避免上一个量的残留画进新量
watch(selectedMonitorIndex, () => miniClear())

/**
 * x/y/yaw 三个位姿量在主控表里的 index（-1=表里没有）。
 * 位姿历史不单开缓冲，而是与追踪量共用 seriesBuf（每拍一个样本，天然 100Hz），
 * 场地图与导出处按它取数。
 */
export const poseIndex = reactive({ x: -1, y: -1, yaw: -1 })

/** 该 index 是否被任一通道追踪——只给通道里的量留历史，其余不占内存 */
function isTraced(index: number): boolean {
  for (const list of channelTraces) if (list.includes(index)) return true
  return false
}

/** 图表 20fps 拉取曲线数据 */
export function getSeries(index: number): SeriesBuf | undefined {
  return seriesBuf.get(index)
}

/**
 * 导出追踪量历史为「JSON 元数据头 + 宽表」文本，供丢给 AI 或离线分析。
 * - 元数据头用 JSON：逐列给出名称与单位（不再区分曲线通道——通道只是给人看的）
 * - 数据行按主控推送节拍对齐：同一拍到达的量落在同一行，该拍没采到的量记 NaN
 * - t 为相对导出时刻的秒数（负=过去），与曲线页 x 轴同语义
 * 没有任何数据时返回空串。
 */
export function buildExportText(): string {
  const now = getLatestT() // 与缓冲里的采样时刻同源；不用 performance.now()（到达时刻有抖动）
  // 导出列：位姿 x/y/yaw 优先置于最前（分析里程/轨迹常用），随后是被追踪的量。
  // 同一量只出一份（位姿被通道追踪时也在其中），只保留真出过历史点的
  const cols: number[] = []
  const seen = new Set<number>()
  for (const idx of [poseIndex.x, poseIndex.y, poseIndex.yaw]) {
    if (idx < 0 || seen.has(idx)) continue
    seen.add(idx)
    const buf = seriesBuf.get(idx)
    if (buf && buf.len > 0) cols.push(idx)
  }
  for (const list of channelTraces) {
    for (const idx of list) {
      if (seen.has(idx)) continue
      seen.add(idx)
      const buf = seriesBuf.get(idx)
      if (buf && buf.len > 0) cols.push(idx)
    }
  }
  if (cols.length === 0) return ''

  // 对齐节拍：取相邻样本时间戳的最小正间隔（时间戳精确到毫秒，不必再靠中位数估计）
  let period = FAST_PERIOD
  for (const idx of cols) {
    const buf = seriesBuf.get(idx)!
    if (buf.len < 8) continue
    const start = bufStart(buf)
    for (let k = 1; k < buf.len; k++) {
      const dt = buf.t[(start + k) % TRACE_BUF_CAP]! - buf.t[(start + k - 1) % TRACE_BUF_CAP]!
      if (dt > 1e-4) period = Math.min(period, Math.round(dt * 1000) / 1000)
    }
  }
  period = Math.min(Math.max(period, 1e-3), 10)

  // 归行：row=(t-t0)/period 四舍五入；同一行同一列出现多次时保留最新
  let t0 = Infinity
  for (const idx of cols) {
    const buf = seriesBuf.get(idx)!
    const start = bufStart(buf)
    for (let k = 0; k < buf.len; k++) t0 = Math.min(t0, buf.t[(start + k) % TRACE_BUF_CAP]!)
  }
  const grid = new Map<number, Map<number, number>>()
  let lastRow = 0
  for (const idx of cols) {
    const buf = seriesBuf.get(idx)!
    const start = bufStart(buf)
    for (let k = 0; k < buf.len; k++) {
      const pos = (start + k) % TRACE_BUF_CAP
      const r = Math.round((buf.t[pos]! - t0) / period)
      let row = grid.get(r)
      if (!row) grid.set(r, (row = new Map<number, number>()))
      row.set(idx, buf.v[pos]!)
      if (r > lastRow) lastRow = r
    }
  }

  const meta = {
    format: 'v5-trace',
    version: 1,
    exportedAt: new Date().toLocaleString('sv-SE'),
    note: '宽表：每行一拍，t 为相对导出时刻的秒数(0=导出时刻,负=过去)；该拍未采到的量记 NaN',
    alignMs: Number((period * 1000).toFixed(3)),
    t0Ms: Math.round((t0 - now) * 1000),
    rows: lastRow + 1,
    columns: cols.map((idx) => {
      const it = monitorMap[idx]
      return {
        index: idx,
        name: it?.name ?? `#${idx}`,
        unit: it?.unit ?? '',
        type: it ? typeName(it.type) : 'unknown',
      }
    }),
  }

  const lines: string[] = [JSON.stringify(meta)]
  lines.push(['t', ...cols.map((idx) => `#${idx}`)].join(','))
  // 均匀输出整段网格（含掉线造成的空拍留 NaN），保证时间轴等间隔、可比对
  for (let r = 0; r <= lastRow; r++) {
    const row = grid.get(r)
    const cells = cols.map((idx) => {
      const v = row?.get(idx)
      if (v === undefined) return 'NaN'
      return fmtTrace(v, monitorMap[idx]?.type)
    })
    lines.push([(t0 + r * period - now).toFixed(3), ...cells].join(','))
  }
  return lines.join('\n')
}

function bufStart(buf: SeriesBuf): number {
  return (buf.head - buf.len + TRACE_BUF_CAP) % TRACE_BUF_CAP
}

/**
 * 导出单元格转文本。float 列用「最短但重新编码仍是同一个 float32」的写法
 *（1.2f 写 1.2 而不是 1.20000005，精度一位不丢）；double 走 JS 自带最短写法；
 * 整数类型直接取整，不带小数点
 */
function fmtTrace(v: number, type: ValueType | undefined): string {
  if (type === ValueType.Float) return formatFloat32(v)
  if (type === ValueType.Double) return String(v)
  return String(Math.trunc(v))
}

/* ===== 协议解析 ===== */
const parser = new FrameParser()

function clearMonitorData(): void {
  for (const k of Object.keys(monitorMap)) delete monitorMap[Number(k)]
  for (const k of Object.keys(monitorLatest)) delete monitorLatest[Number(k)]
  seriesBuf.clear() // 位姿历史也在 seriesBuf 里，一并清掉
  stampRaw = -1 // 时间戳展开从头开始：重连后下位机时钟与旧基准不再连续
  stampMs = 0
  parser.resetMonitorTypes()
  pose.valid = false
  poseIndex.x = -1
  poseIndex.y = -1
  poseIndex.yaw = -1
}

/** 清空调参待确认状态（重取目录 / 断开时用） */
function clearPendingTunable(): void {
  pendingTunable.clear()
  for (const t of setTimers.values()) clearTimeout(t)
  setTimers.clear()
}

function handleEvent(e: RxEvent): void {
  if (e.kind === 'pong') {
    // 心跳回应：帧已计入 parser 的 frames 计数，业务上无需动作；
    // 主控看门狗靠它自己收到的 Ping 工作，不依赖前端处理 Pong
    return
  }
  if (e.kind === 'column') {
    commStats.columnFrames++
    const item = e.item
    if (e.table === 'tunable') {
      tunableMap[item.index] = item
    } else {
      // 扩展枚举项（type 落在 0xA0~0xDF）：它的标签是独立一张码表，见到就拉一次，
      // formatValue 靠 enumMap 把原始下标翻成中文
      if (item.type >= 0xa0 && item.type <= 0xdf && !enumRequested.has(item.type)) {
        enumRequested.add(item.type)
        void sendFrame(requestColumn(item.type), '请求枚举码表')
      }
      // 登记类型，收 MonitorValue 解帧时按此确定 value 宽度
      parser.setMonitorType(item.index, item.type)
      monitorMap[item.index] = item
      monitorLatest[item.index] = item.value
      if (isTraced(item.index)) {
        // 追踪中的量强制高速（导出对齐用）；原挡位记下，取消追踪时还原。
        // 目录帧能到达即证明主控就绪，此刻提速最稳妥（不受冷启动丢帧影响）
        rememberTraceOrigin(item.index)
        restoredSubs.add(item.index) // 已被追踪，不再按持久化意向重复补发
        if (!tagFast(item.tag)) void sendSubscribe(item.index, true, true)
      } else {
        // 目录帧能到达即证明主控程序已就绪，此时补发订阅最稳妥
        restoreSubscription(item)
      }
    }
    pushDiag(
      'EVT',
      `${e.table === 'tunable' ? '调参' : '实参'}目录 #${item.index} ${item.name}（${typeName(
        item.type,
      )}，${tagLabel(item.tag)}）`,
    )
    return
  }
  if (e.kind === 'keyColumn') {
    // 按键目录：一条按键一帧，按 index 存表（S1 不做 UI，只存储）
    keyMap[e.item.index] = e.item
    pushDiag('EVT', `按键目录 #${e.item.index} ${e.item.name}`)
    return
  }
  if (e.kind === 'enumColumn') {
    // 枚举总表（id=0xDF）：index=type_id-0xA0，值是类型名，不是某个 type 的 label
    if (e.typeId === TableId.EnumLast) {
      enumTypeNames[TableId.EnumBase + e.value] = e.label
      return
    }
    // 枚举码表：一值一帧，按 (type_id, value) 幂等填；显示层翻译留到有真实枚举项时
    ;(enumMap[e.typeId] ??= new Map()).set(e.value, e.label)
    return
  }
  if (e.kind === 'cmdColumn') {
    // 动作命令目录：一条命令一帧，按命令字存表，右侧面板据此渲染表单
    commandMap[e.item.index] = e.item
    return
  }
  if (e.kind === 'response') {
    // 通用响应帧（固件回执）：WebSerial 直连模式在这里结算按键事件的 100ms 补发；
    // backend 模式的补发/重试由后端待确认表负责。
    // OK 只记诊断日志（每帧都记会淹没什么都看不出来的关键事件）；
    // 非 OK（拒绝/需补发）记 ERR 并弹 toast——"命令发了车没动"必须当场看得见
    if (e.echoCmd === CmdGet.KeyEvent && e.echoPayload.length >= 2) {
      // 直连模式的按键补发结算：状态匹配才清，旧电平回执不碰新事件。
      // OK 与明确拒绝都结算（拒绝重发也不会成功）；只有"需补发"类（低7位非0 且 bit7=0）
      // 保留待确认，等 100ms 定时器重发。
      const retryable = getLow(e.status, 7) !== 0 && getBit(e.status, 7) === 0
      if (!retryable)
        settleKeyAck(e.echoPayload[0]!, e.echoPayload[1]! === 1 ? 1 : 0)
    }
    const label = cmdLabel(e.echoCmd, e.echoPayload)
    if (getLow(e.status, 7) === 0) {
      pushDiag('ACK', `命令 ${label} 已确认`)
      const t = e.echoCmd === CmdGet.RequestColumn && e.echoPayload.length >= 2
        ? COLUMN_BY_TABLE[e.echoPayload[1]!]
        : undefined
      if (t && e.status === RespStatus.ok_info && e.reason.length > 0) columnStatus[t].expected = e.reason[0]!
      // SetTunable 统一走 Response：原话 payload 首字节是 index，据此结算本地"等待确认"
      if (e.echoCmd === CmdGet.SetTunable && e.echoPayload.length > 0) {
        const idx = e.echoPayload[0]!
        const old = setTimers.get(idx)
        if (old !== undefined) {
          clearTimeout(old)
          setTimers.delete(idx)
        }
        pendingTunable.delete(idx)
        pushDiag('EVT', `调参 #${idx} 已确认`)
      }
    } else {
      // 状态码 → 一句人话：低5位只在 bit5=0 时才是 err 号；
      // bit5=1 时是 info 长度-1，按大类给结论，info 由业务层按 cmd 消费
      let text: string
      if (getBit(e.status, 6) && !getBit(e.status, 5)) {
        const code = getLow(e.status, 5)
        const name = RESP_ERR_NAMES_ZH[e.status]
        text = name ? `${name}(内定err#${code})` : `未知内定err#${code}`
      } else if (getBit(e.status, 6)) {
        text = getBit(e.status, 7) ? '拒绝·带附加信息' : '需补发·带附加信息'
      } else {
        text = new TextDecoder('utf-8').decode(e.reason) || '(空)'
      }
      pushDiag('ERR', `命令 ${label}：${text}`)
      pushAlert(getBit(e.status, 7) ? 'reject' : 'retry', `${label}：${text}`)
    }
    return
  }

  commStats.valueFrames++
  // MonitorValue：index→值
  const index = e.index
  const item = monitorMap[index]
  rawLatest[index] = e.value

  // x/y/yaw 按语义种类识别（不依赖名字）
  const kind = item ? tagKind(item.tag) : MonitorKind.None

  if (typeof e.value === 'number' && (isTraced(index) || kind !== MonitorKind.None)) {
    // 留历史的两类量：①被通道追踪的（画曲线/导出）②位姿 x/y/yaw（场地图/导出）。
    // t 存下位机采样时刻（秒，回绕已展开），显示/导出时换算成"距最新样本"，实现示波器式右对齐。
    // 每帧一个样本，跟随主控推送节拍（高速区 10ms 即 100Hz）。环形缓冲写满即覆盖最旧点
    const t = stampSec(e.tMs)
    let buf = seriesBuf.get(index)
    if (!buf) {
      buf = { t: new Float64Array(TRACE_BUF_CAP), v: new Float64Array(TRACE_BUF_CAP), head: 0, len: 0 }
      seriesBuf.set(index, buf)
    }
    buf.t[buf.head] = t
    buf.v[buf.head] = e.value
    buf.head = (buf.head + 1) % TRACE_BUF_CAP
    if (buf.len < TRACE_BUF_CAP) buf.len++
  }

  if (typeof e.value === 'number') {
    if (kind === MonitorKind.PosX) rawPose.x = e.value
    else if (kind === MonitorKind.PosY) rawPose.y = e.value
    else if (kind === MonitorKind.Yaw) rawPose.yaw = e.value
    // 实参缩略卡的 5s 简图：只存当前选中的那一个量，不强制提速，独立于曲线通道
    if (index === selectedMonitorIndex.value) miniPush(stampSec(e.tMs), e.value)
  }
}

/** 50ms 把高频缓冲搬运到响应式状态（表格数值、场地位姿以 20fps 刷新足够，
    位姿历史本身已由 seriesBuf 按 100Hz 逐帧记下，这里只搬"当前值"），
    同时搬运解析器计数（高频数据不逐帧触发响应式） */
setInterval(() => {
  for (const k of Object.keys(rawLatest)) {
    const index = Number(k)
    const v = rawLatest[index] as any
    monitorLatest[index] = v
    if (monitorMap[index]) monitorMap[index]!.value = v
    delete rawLatest[index]
  }
  commStats.rxBytes = parser.stats.bytes
  commStats.frames = parser.stats.frames
  commStats.badChecksum = parser.stats.badChecksum
  commStats.unknownCmd = parser.stats.unknownCmd
  commStats.overflow = parser.stats.overflow
  // 位姿三量的 index 只在目录变动后重算；场地图/导出靠它从 seriesBuf 取历史
  const idxX = Object.values(monitorMap).find((it) => tagKind(it.tag) === MonitorKind.PosX)?.index ?? -1
  const idxY = Object.values(monitorMap).find((it) => tagKind(it.tag) === MonitorKind.PosY)?.index ?? -1
  const idxYaw = Object.values(monitorMap).find((it) => tagKind(it.tag) === MonitorKind.Yaw)?.index ?? -1
  if (idxX !== poseIndex.x) poseIndex.x = idxX
  if (idxY !== poseIndex.y) poseIndex.y = idxY
  if (idxYaw !== poseIndex.yaw) poseIndex.yaw = idxYaw
  if (idxX >= 0 || idxY >= 0 || idxYaw >= 0) {
    pose.x = rawPose.x
    pose.y = rawPose.y
    pose.yaw = rawPose.yaw
    pose.valid = true
  }
}, 50)

/* ===== 串口回调挂载 ===== */
/* 切换接入方式会重建 transport，并走一轮 disconnect/connected。
   目录属于设备会话、不属于通道：这段窗口跳过清表与重拉，切完保留上一轮目录。 */
let switchingAccess = false
async function withoutCatalogReset(fn: () => Promise<void>): Promise<void> {
  switchingAccess = true
  try {
    await fn()
  } finally {
    switchingAccess = false
  }
}

serialClient.onStatus = (state, message) => {
  connState.value = state
  statusText.value = message
  pushDiag('EVT', `连接状态：${state}（${message}）`)
  if (state === 'connected') {
    if (!switchingAccess) {
      // 新一轮连接：允许按持久化意向重新补发订阅（connected 必定转发，不受重试去重影响）
      restoredSubs.clear()
      void fetchAllTables()
      // 后端模式：目录已在后端缓存，连上先拉一次 HTTP 初值把完整性补齐
      if (backendMode.value) {
        void fetchColumnStatus().then((d) => {
          if (d) Object.assign(columnStatus, d)
        })
      }
    }
    startPing() // 心跳照常起；主控300ms收不到Ping会停推监控值并收车
  } else {
    stopPing()
    if (!switchingAccess) {
      clearPendingTunable()
      clearAllKeyAcks()
      clearColumnStatus() // 目录完整性只属于当前设备会话
      selectedTunableIndex.value = null
      selectedMonitorIndex.value = null
    }
  }
}
serialClient.onData = (data) => {
  commStats.rxChunks++
  // 原始字节日志限速：高速推送约100Hz，全记会刷屏，但计数一个不漏
  const now = performance.now()
  if (now - lastRxLogAt > 200) {
    lastRxLogAt = now
    pushDiag('RX', `原始字节 ${data.length}B：${toHex(data)}`)
  }
  parser.feed(data, (e) => {
    handleEvent(e)
    refreshColumnStatus()
  })
}
// 后端中转模式：固件回执异常（补发预算耗尽/无法结算）。Response 帧本身的
// 拒绝/补发由 handleEvent 的 response 分支弹（透传字节谁都看得到），这里只补
// 后端独有的决策结论——前端等不到帧，不推就彻底无声
serialClient.onAlert = (a) => {
  // E1 帧只带 cmd：level 恒 giveup，命令名与文案由前端查目录表造
  const label = cmdLabel(a.cmd, new Uint8Array())
  const text = `后端已放弃等待「${label}」的回执，请检查链路`
  pushDiag('ERR', text)
  pushAlert('giveup', text)
}
// 脚本推荐的曲线配置：只递给桌面端建议条，手机端不显示（手机曲线页是单通道，
// 4 组建议没有落点）。诊断日志留一行，便于事后回看脚本推过什么
serialClient.onChartSuggest = (s) => {
  const desc = s.groups.map((g) => g.map(monitorName).join('、') || '空').join(' | ')
  pushDiag('EVT', `脚本推荐曲线配置（${s.source || '未知来源'}）：${desc}`)
  pushChartSuggestion(s)
}

/* ===== 后端设备清单与两级连接 =====
   右上角「连接后端」只做 1s HTTP 轮询；设备页点某台才建立 /ws?device=<id>。
   后端自主发现并连接下位机，前端不参与。 */
export interface DeviceInfo {
  id: string
  name: string | null
  status: string
  connected: boolean
  transport: string | null
  peer: [string, number] | null
}

/** 后端可达状态：未尝试 / 可达 / 较慢 / 不可达；与 connected（已连设备 WS）互不替代 */
export type BackendState = 'idle' | 'ok' | 'slow' | 'offline'
export const backendState = ref<BackendState>('idle')
export const backendUsable = computed(() => backendState.value === 'ok' || backendState.value === 'slow')
/** 右上角开关：只控制 HTTP 轮询，不建立 WS */
export const pollEnabled = ref(false)
export const devices = ref<DeviceInfo[]>([])
/** 当前 WS 绑定的设备 id；null = 未连任何设备 */
export const selectedDeviceId = ref<string | null>(null)

const DEVICE_POLL_MS = 1000
const POLL_TIMEOUT_MS = 2000
const SLOW_POLL_MS = 800
let devicePollTimer = 0
let devicePollInFlight = false

async function pollDevices(): Promise<void> {
  if (devicePollInFlight) return
  devicePollInFlight = true
  const t0 = performance.now()
  try {
    const r = await fetch(`${apiBaseOf(currentWsUrl())}/api/status`, {
      signal: AbortSignal.timeout(POLL_TIMEOUT_MS),
    })
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    const data = (await r.json()) as { devices: DeviceInfo[] }
    devices.value = data.devices
    backendState.value = performance.now() - t0 >= SLOW_POLL_MS ? 'slow' : 'ok'
  } catch {
    devices.value = []
    backendState.value = 'offline'
  } finally {
    devicePollInFlight = false
  }
}

export function startDevicePolling(): void {
  if (devicePollTimer) return
  pollEnabled.value = true
  void pollDevices()
  devicePollTimer = window.setInterval(() => void pollDevices(), DEVICE_POLL_MS)
}

export async function stopDevicePolling(): Promise<void> {
  if (devicePollTimer) window.clearInterval(devicePollTimer)
  devicePollTimer = 0
  pollEnabled.value = false
  backendState.value = 'idle'
  devices.value = []
  // 断开后端 = HTTP 轮询 + 设备 WS 一起断；只停轮询会让 /ws?device= 继续推帧。
  if (connected.value) await disconnectDevice()
}

export async function toggleDevicePolling(): Promise<void> {
  if (pollEnabled.value) await stopDevicePolling()
  else startDevicePolling()
}

/** 换设备 = 清掉上一台的目录/监控/待确认缓存（不同设备的目录表本就不同） */
function resetDeviceState(): void {
  for (const k of Object.keys(tunableMap)) delete tunableMap[Number(k)]
  for (const k of Object.keys(commandMap)) delete commandMap[Number(k)]
  for (const k of Object.keys(keyMap)) delete keyMap[Number(k)]
  clearMonitorData()
  clearPendingTunable()
  clearColumnStatus()
}

export async function connectDevice(id: string): Promise<void> {
  if (connected.value) await serialClient.disconnect()
  resetDeviceState()
  selectedDeviceId.value = id
  setDeviceTarget(id)
  try {
    await serialClient.connect(baud)
  } catch (e) {
    selectedDeviceId.value = null
    setDeviceTarget(null)
    const msg = `连接设备失败：${(e as Error).message}`
    statusText.value = msg
    pushDiag('ERR', msg)
  }
}

export async function disconnectDevice(): Promise<void> {
  await serialClient.disconnect()
  selectedDeviceId.value = null
  setDeviceTarget(null)
  resetDeviceState()
}

/** 设备页 ×：HTTP 删掉后端登记的这台设备（死设备回收）；404 视为已被后端清掉 */
export async function deleteDevice(id: string): Promise<void> {
  // 删正在看的设备先断 WS，避免后端移除 Proto 后前端 onclose 触发自动重连
  if (selectedDeviceId.value === id) await disconnectDevice()
  try {
    const r = await fetch(`${apiBaseOf(currentWsUrl())}/api/devices/${encodeURIComponent(id)}`, {
      method: 'DELETE',
      signal: AbortSignal.timeout(POLL_TIMEOUT_MS),
    })
    if (!r.ok && r.status !== 404) throw new Error(`HTTP ${r.status}`)
    devices.value = devices.value.filter((d) => d.id !== id)
  } catch (e) {
    const msg = `删除设备失败：${(e as Error).message}`
    statusText.value = msg
    pushDiag('ERR', msg)
  }
}

/** 自动连接：后端模式只启轮询，实机模式才连串口 */
export function autoLink(): void {
  if (accessMode.value === 'backend') startDevicePolling()
  else void serialClient.autoConnect(baud)
}

/* ===== 动作：连接 / 演示 ===== */
export async function pickPort(): Promise<void> {
  try {
    await serialClient.pickPort()
    pushDiag('EVT', `已选择端口：${serialClient.portLabel}`)
  } catch (e) {
    statusText.value = `选择串口失败：${(e as Error).message}`
    pushDiag('ERR', `选择串口失败：${(e as Error).message}`)
  }
}

export async function toggleConnect(): Promise<void> {
  if (accessMode.value === 'backend') {
    await toggleDevicePolling()
    return
  }
  if (connected.value) {
    await serialClient.disconnect()
    return
  }
  try {
    if (!demoMode.value && !serialClient.isPortReady()) await serialClient.pickPort()
    await serialClient.connect(baud)
  } catch (e) {
    statusText.value = `连接失败：${(e as Error).message}`
    pushDiag('ERR', `连接失败：${(e as Error).message}`)
  }
}

export async function setDemoMode(on: boolean): Promise<void> {
  await withoutCatalogReset(async () => {
    // 演示与后端互斥：开演示先把后端模式撤掉
    if (on && backendMode.value) await serialClient.setBackendMode(false)
    await serialClient.setDemoMode(on)
  })
  demoMode.value = on
  backendMode.value = serialClient.isBackend
  connState.value = serialClient.state
  savePrefs({ demo: on, backend: serialClient.isBackend })
}

/** 接入方式三选一，由 demoMode、backendMode 两个已持久化的布尔派生，不额外存第三份状态 */
export type { AccessMode }
export const accessMode = computed<AccessMode>(() =>
  demoMode.value ? 'demo' : backendMode.value ? 'backend' : 'serial',
)

/** 切接入方式。先同步更新 ref 让分段滑块立刻跟上点击，再异步重建 transport——
 *  反过来（等 transport 切完再更新 ref）会让人觉得点下去卡了几百毫秒才有反应。
 *  transport 重建交给 serialClient 一次到位，避免"先撤演示再定后端"重建两遍。 */
export async function setAccessMode(m: AccessMode): Promise<void> {
  if (accessMode.value === m) return
  demoMode.value = m === 'demo'
  backendMode.value = m === 'backend'
  savePrefs({ demo: m === 'demo', backend: m === 'backend' })
  await withoutCatalogReset(() => serialClient.setAccessMode(m))
  connState.value = serialClient.state
  if (m === 'backend' && autoConnect.value) autoLink()
  else if (m !== 'backend') {
    stopDevicePolling()
    if (view.value === 'devices') view.value = 'params'
  }
}

/** 设置页改帧头：只写 prefs，协议层直接读，没有镜像要同步 */
export function setFrameHeadPref(v: number): void {
  const n = Number.isFinite(v) ? Math.min(255, Math.max(0, Math.floor(v))) : FRAME_HEAD_DEFAULT
  savePrefs({ frameHead: n })
}

/** 设置页改帧长上限：只写 prefs，钳到 [MAX_PAYLOAD_MIN, MAX_PAYLOAD_CAP] */
export function setFramePayloadLimit(v: number): void {
  const n = Number.isFinite(v) ? Math.floor(v) : MAX_PAYLOAD_CAP
  savePrefs({ maxPayload: Math.min(MAX_PAYLOAD_CAP, Math.max(MAX_PAYLOAD_MIN, n)) })
}

/** 设置页改后端地址：空串=清除覆盖、回到按页面来源推导。
 *  只落盘 + 同步 ref，不断开当前连接——WsTransport 每次 connect 才读地址，
 *  所以下一次点「连接」即生效。 */
export function setBackendUrl(url: string): void {
  const s = normalizeBackendUrl(url)
  const cleared = s === ''
  backendUrl.value = cleared ? currentWsUrl() : s
  savePrefs({ backendUrl: cleared ? null : s })
}

/** 顶栏"自动连接"开关：落盘并联动串口客户端的重连开关 */
export function setAutoConnect(on: boolean): void {
  autoConnect.value = on
  savePrefs({ autoConnect: on })
  serialClient.setAutoConnect(on)
  pushDiag('EVT', on ? '已开启自动连接' : '已关闭自动连接')
  // 开启时立即发起一次连接，避免开关打开却停在断开状态
  if (on && !connected.value && !demoMode.value) autoLink()
}

/* ===== 动作：获取数据表 ===== */
/** 一键刷新：清空并重新拉取四张目录表（调参/实参/命令/按键）。
    连接成功后本来会自动拉，这里供导航栏「刷新」手动重拉；未连接直接提示。 */
export async function refreshAll(): Promise<void> {
  await fetchAllTables()
}

/** 一次请求所有目录表：payloadlen=0 让设备回清单 + 全表 burst（含 0xDF 枚举总表）。
    四张基础表原本各自清表，这里集中做，避免重拉时散落多处。 */
export async function fetchAllTables(): Promise<void> {
  if (!connected.value) {
    statusText.value = '尚未连接，无法请求目录'
    return
  }
  for (const k of Object.keys(tunableMap)) delete tunableMap[Number(k)]
  clearPendingTunable()
  selectedTunableIndex.value = null
  clearMonitorData()
  selectedMonitorIndex.value = null
  for (const k of Object.keys(commandMap)) delete commandMap[Number(k)]
  for (const k of Object.keys(keyMap)) delete keyMap[Number(k)]
  for (const k of Object.keys(enumMap)) delete enumMap[Number(k)]
  for (const k of Object.keys(enumTypeNames)) delete enumTypeNames[Number(k)]
  enumRequested.clear()
  statusText.value = '已发送全表请求，等待主控回传…'
  await sendFrame(requestColumn(), '请求所有目录表')
}

/**
 * 下发动作命令。固件回 Response 确认（OK 或忙拒绝），后端有待确认表负责补发；
 * 车是否执行可从实参表观察，相对量命令（转向/直行/局部移动）注意重发会累计。
 * values 顺序与 item.fields 对应，由面板保证已填且为有效数。
 */
export async function sendCommand(index: number, values: any[]): Promise<void> {
  if (!connected.value) return
  const item = commandMap[index]
  if (!item) return
  await sendFrame(commandSend(item, values), `下发命令 ${item.name}`)
}

/** STOP ALL（固定按钮）：后端模式调 HTTP /api/stop 置 abort + 清队列 + 全量停车；
 *  直连模式没有后端脚本可杀，按目录连发所有 SPEC=Stop 帧（单项帧走排队，不升级）。 */
export async function stopAll(): Promise<void> {
  if (!connected.value) return
  if (backendMode.value) {
    await postApi('/api/stop')
    return
  }
  for (const c of stopCmds.value) {
    await sendCommand(c.index, [])
  }
}

/* ===== 动作：订阅 / 退订（同一条 Subscribe，sub=false 即退订） ===== */
/** 发订阅帧并本地同步 tag 位（只覆盖 SUB/FAST 两位）；不写持久化意向，供自动提速复用 */
async function sendSubscribe(index: number, sub: boolean, fast: boolean): Promise<boolean> {
  if (!connected.value) return false // 未连接不发，避免自动提速在离线时刷错误日志
  const label = sub ? (fast ? '高速' : '低速') : '未订阅'
  const ok = await sendFrame(subscribe(index, sub, fast), `订阅 #${index}→${label}`)
  if (!ok) return false
  // 发送成功才本地先改，避免失败时界面说谎；GETTER/KIND 等本机位保持不动
  if (monitorMap[index]) {
    const old = monitorMap[index]!.tag
    monitorMap[index]!.tag =
      (old & ~(0b10000000 | 0b01000000)) |
      (sub ? 0b10000000 : 0) |
      (fast ? 0b01000000 : 0)
  }
  return true
}

export async function setSubscription(index: number, sub: boolean, fast: boolean): Promise<void> {
  if (!connected.value) return
  if (!(await sendSubscribe(index, sub, fast))) return
  // 记录订阅意向（含退订），重连后按 index 自动恢复
  desiredSubs.set(index, { sub, fast: sub && fast })
  savePrefs({ subs: Object.fromEntries(desiredSubs) })
}

/* ===== 动作：写调参（SetTunable，以通用 Response 为确认） ===== */
export async function setTunableValue(index: number, value: any): Promise<void> {
  if (!connected.value) return
  const item = tunableMap[index]
  // 类型以下位机目录为准；str/other 无可写宽度，直接拒绝
  if (!item || valueSize(item.type) === 0) return
  const ok = await sendFrame(setTunable(index, item.type, value), `写调参 #${index}`)
  if (!ok) return
  // 行内进入"等待确认"；本地值不提前改，等 Response 回来才算数
  pendingTunable.add(index)
  const old = setTimers.get(index)
  if (old !== undefined) clearTimeout(old)
  setTimers.set(
    index,
    window.setTimeout(() => {
      setTimers.delete(index)
      pendingTunable.delete(index)
      statusText.value = `调参 #${index} 写入超时，未收到主控确认`
      pushDiag('ERR', `调参 #${index} 写入后 2s 未收到 Response`)
    }, SET_ACK_TIMEOUT_MS),
  )
}

/** 数值显示格式化：浮点固定 3 位小数（防位数跳动），整数原样，bool/onoff 显开关 */
export function formatValue(item: ColumnItem, v: any): string {
  if (typeof v === 'string') return v // color: #RRGGBB
  if (item.type >= 0xa0 && item.type <= 0xdf) {
    // 自定义枚举：值就是码表下标；码表还没到时退回原始值，别显示空白
    return enumMap[item.type]?.get(Number(v)) ?? String(v)
  }
  if (item.type === ValueType.Bool || item.type === ValueType.OnOff) return v ? '开' : '关'
  if (item.type === ValueType.Float || item.type === ValueType.Double) {
    return Number(v).toFixed(3)
  }
  return String(v)
}

/** 迷你列表用的紧凑数值格式：4 位有效数字，极大/极自动用科学计数法 */
export function formatValueCompact(item: ColumnItem, v: any): string {
  if (typeof v === 'string') return v
  if (item.type >= 0xa0 && item.type <= 0xdf) {
    // 自定义枚举：值就是码表下标；码表还没到时退回原始值，别显示空白
    return enumMap[item.type]?.get(Number(v)) ?? String(v)
  }
  if (item.type === ValueType.Bool || item.type === ValueType.OnOff) return v ? '开' : '关'
  if (typeof v !== 'number') return String(v)
  if (v === 0) return '0'
  const abs = Math.abs(v)
  // 绝对值在 0.001~9999 之间用定点，否则科学计数法，统一 4 位有效数字
  if (abs >= 0.001 && abs < 10000) {
    return Number(v.toPrecision(4)).toString()
  }
  return v.toExponential(3) // 4 位有效数字 = 指数后 3 位
}
