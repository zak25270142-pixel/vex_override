/**
 * WebSocket 传输：对接 Python backend
 * 与 WebSerialTransport / MockTransport 实现同一契约，serialClient 可直接切换。
 *
 * 地址来源（不再写死 127.0.0.1——手机端打开时它指手机自己，永远连不上）：
 *   1. prefs.backendUrl 有值 → 用它（设置页手填，应对"前端与 backend 不同机"）
 *   2. 否则按页面来源推导：前端从哪台机器加载，就连那台机器的 backend，端口固定 8000
 * 地址在每次 connect 时才读取，所以改完设置点「连接」即生效，不必重建传输实例。
 *
 * 数据约定：
 *   - 后端 → 浏览器：一律 ArrayBuffer。下位机原帧进 FrameParser（store 零改动）；
 *                   前端帧段 0xE0~0xEF 是后端自己造的独立帧，按 Cmd 先截下来：
 *                   E0 连接状态 / E1 giveup 结论 / E2 脚本曲线建议（见 protocol.decodeFrontendFrame）。
 *                   目录完整性不再推，前端从透传的目录帧与 Response 自算。
 *   - 浏览器 → 后端：ArrayBuffer 原样协议帧
 *
 * OPEN 之前发出的帧进入待发队列，连接一建立按序 flush，避免「连接中点击/自动拉表」丢命令。
 */

let frontendSuggestSeq = 0

/** 当前要连的设备 id：由设备页点击设定，WS 建立时拼进 query。未选择就不允许建 WS。 */
let deviceTarget: string | null = null
export function setDeviceTarget(id: string | null): void {
  deviceTarget = id
}

import type {
  ConnState,
  ColumnStats,
  ColumnTable,
  PortProbe,
  SerialTransport,
  TransportCallbacks,
} from './transport'
import { loadPrefs } from './persist'
import { CmdGet, decodeFrontendFrame, FrontendState } from './protocol'

const CONNECT_TIMEOUT_MS = 5000

/** 页面主机是否为局域网 IPv4（10/8、172.16/12、192.168/16）。
 *  这种页面本身由本机静态服务提供，手机/其他设备经局域网访问时后端就在同一台机器。 */
function isLanHost(host: string): boolean {
  const m = /^(\d{1,3})\.(\d{1,3})\.\d{1,3}\.\d{1,3}$/.exec(host)
  if (!m) return false
  const a = Number(m[1])
  const b = Number(m[2])
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)
}

/** 默认后端地址：Python backend 普遍跑在本机，即使页面由公网静态托管也回 127.0.0.1；
 *  只有页面本身就是从局域网 IP 打开时才沿用该 IP，保证手机等设备能连回同一台机器。
 *  backend 无 TLS，默认一律 ws://；需要 wss 时手动填写完整地址。 */
export function defaultWsUrl(): string {
  const host = isLanHost(location.hostname) ? location.hostname : '127.0.0.1'
  return `ws://${host}:8000/ws`
}

/** 当前生效的后端 WS 地址：持久化覆盖值优先，否则推导 */
export function currentWsUrl(): string {
  return loadPrefs().backendUrl ?? defaultWsUrl()
}

/** 手填简写 → 完整 URL：允许只填 host[:port]，首尾自动补 `ws://` 与 `/ws`，
 *  端口缺省 8000。已带 `ws(s)://` 的按原样保留——wss 只能显式写出来。 */
export function normalizeBackendUrl(input: string): string {
  const s = input.trim()
  if (s === '') return ''
  if (/^wss?:\/\//i.test(s)) return s
  const host = s.replace(/\/+$/, '') // 容忍手滑多敲的尾斜杠
  return `ws://${host.includes(':') ? host : `${host}:8000`}/ws`
}

/** 完整 URL → 输入框里的简写。仅标准形态（ws://host:port/ws）才简化成 host:port，
 *  其余（wss、自定义路径）原样返回，免得把用户显式写的东西悄悄改掉 */
export function shortBackendUrl(url: string): string {
  const m = /^ws:\/\/([^/?#]+)\/ws\/?$/i.exec(url)
  return m ? m[1] : url
}

/** WS 地址 → HTTP base（同 host，ws→http / wss→https），供 /api/* 使用 */
export function apiBaseOf(wsUrl: string): string {
  try {
    const u = new URL(wsUrl)
    return `${u.protocol === 'wss:' ? 'https:' : 'http:'}//${u.host}`
  } catch {
    return ''
  }
}

/** 调后端 HTTP POST（同 WS 的 host，路径以 / 开头）。带 ?device= 指定目标设备。STOP ALL 走这里置 abort + 全停 */
export async function postApi(path: string): Promise<void> {
  if (deviceTarget === null) throw new Error('请先在设备页选择一台设备')
  const sep = path.includes('?') ? '&' : '?'
  await fetch(`${apiBaseOf(currentWsUrl())}${path}${sep}device=${encodeURIComponent(deviceTarget)}`, { method: 'POST' })
}

/** /api/status/{id}/columns 的 column 键是目录请求命令字（JSON 里为字符串），值 [complete, "received/expected"] */
const COLUMN_BY_CMD: Record<string, ColumnTable> = {
  [CmdGet.RequestTunable]: 'tunable',
  [CmdGet.RequestMonitor]: 'monitor',
  [CmdGet.RequestCommand]: 'cmd',
  [CmdGet.RequestKeyColumn]: 'key',
}

/** 连上后从 /api/status/{device}/columns 取一次目录完整性初值。
 *  后端没起来/字段缺失时返回 null，不打扰界面；只映射后端确实给了的项。 */
export async function fetchColumnStatus(): Promise<Partial<ColumnStats> | null> {
  if (deviceTarget === null) return null
  try {
    const r = await fetch(
      `${apiBaseOf(currentWsUrl())}/api/status/${encodeURIComponent(deviceTarget)}/columns`,
    )
    if (!r.ok) return null
    const data = (await r.json()) as { column?: Record<string, [boolean, string]> } | null
    const raw = data?.column
    if (!raw || typeof raw !== 'object') return null
    const result: Partial<ColumnStats> = {}
    for (const [cmd, pair] of Object.entries(raw)) {
      const table = COLUMN_BY_CMD[cmd]
      if (!table || !Array.isArray(pair) || typeof pair[1] !== 'string') continue
      const parts = pair[1].split('/')
      const received = Number(parts[0])
      if (!Number.isFinite(received)) continue
      const expected = parts[1] === '?' ? null : Number(parts[1])
      const validExpected = expected !== null && Number.isFinite(expected) ? expected : null
      result[table] = {
        expected: validExpected,
        received,
        complete: validExpected !== null && received === validExpected,
      }
    }
    return Object.keys(result).length > 0 ? result : null
  } catch {
    return null
  }
}

/** 建 WS。https 页面发 ws:// 属 mixed content，Chrome 154+ 可以靠
 *  `targetAddressSpace:'local'` 经 Local Network Access 授权放行；老浏览器不接受
 *  该 options（个别实现会抛），故退回无参构造，失败信息由 onerror 正常上报。 */
function openWs(url: string): WebSocket {
  if (location.protocol === 'https:' && url.startsWith('ws://')) {
    try {
      return new WebSocket(url, { targetAddressSpace: 'local' } as unknown as string)
    } catch {
      /* 退回下面的无参构造 */
    }
  }
  return new WebSocket(url)
}

export class WsTransport implements SerialTransport {
  readonly kind = 'ws' as const
  private ws: WebSocket | null = null
  /** CONNECTING 阶段积压的帧，onopen 时按序发出 */
  private pending: Uint8Array[] = []

  constructor(private cb: TransportCallbacks) {}

  isPortReady(): boolean {
    // 后端模式无需选口授权，随时可连
    return true
  }

  async pickPort(): Promise<void> {
    // 后端固定地址，无口可选
  }

  get portLabel(): string {
    return currentWsUrl()
  }

  async connect(_baudRate: number, _probe?: PortProbe): Promise<void> {
    if (this.ws?.readyState === WebSocket.OPEN) return
    if (deviceTarget === null) throw new Error('请先在设备页选择一台设备')
    const url = `${currentWsUrl()}?device=${encodeURIComponent(deviceTarget)}`
    this.cb.onStatus('connecting', `连接设备 ${deviceTarget} …`)
    await new Promise<void>((resolve, reject) => {
      const ws = openWs(url)
      ws.binaryType = 'arraybuffer'
      let settled = false
      const timer = window.setTimeout(() => {
        if (settled) return
        settled = true
        ws.onopen = ws.onerror = null
        ws.close()
        reject(new Error(`连接设备超时：${url}`))
      }, CONNECT_TIMEOUT_MS)

      ws.onopen = () => {
        if (settled) return
        settled = true
        window.clearTimeout(timer)
        this.ws = ws
        // 连接建立前积压的请求（自动拉目录等）一次性按序补发
        for (const f of this.pending) ws.send(this.toBuffer(f))
        this.pending = []
        this.cb.onStatus('connected', `已连接设备 ${deviceTarget}`)
        resolve()
      }
      ws.onerror = () => {
        // 具体失败原因浏览器不暴露；onclose 随后还会触发断开状态
        if (settled) return
        settled = true
        window.clearTimeout(timer)
        reject(new Error(`设备连接错误：${url}（后端未启动或设备 id 无效）`))
      }
      ws.onclose = () => {
        this.ws = null
        this.cb.onStatus('error', '设备连接已断开')
      }
      ws.onmessage = (ev) => {
        if (ev.data instanceof ArrayBuffer) {
          const d = new Uint8Array(ev.data)
          // 前端帧段（0xE0~0xEF）是后端自己造的完整帧，独立消息；
          // 先截下来按 Cmd 分流，其余原样交给 FrameParser（与直连串口一致）。
          const frontend = decodeFrontendFrame(d)
          if (frontend) {
            if (frontend.kind === 'frontendStatus') {
              const state: ConnState =
                frontend.state === FrontendState.Connected
                  ? 'connected'
                  : frontend.state === FrontendState.Error
                    ? 'error'
                    : 'connecting'
              const message =
                state === 'connected' ? '已连接 V5' : state === 'error' ? '连接失败' : '正在连接…'
              this.cb.onStatus(state, message)
            } else if (frontend.kind === 'frontendAlert') {
              this.cb.onAlert?.({ cmd: frontend.cmd })
            } else {
              this.cb.onChartSuggest?.({
                id: `frontend-${++frontendSuggestSeq}`,
                groups: frontend.groups,
                source: frontend.source,
                note: frontend.note,
              })
            }
            return
          }
          this.cb.onData(d)
        }
      }
    })
  }

  async disconnect(): Promise<void> {
    // 主动断开抑制 onclose 上报 error，避免触发自动重连
    const ws = this.ws
    if (ws) {
      ws.onclose = null
      ws.close()
    }
    this.ws = null
    this.pending = []
    this.cb.onStatus('idle', '已断开设备')
  }

  async send(data: Uint8Array): Promise<void> {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(this.toBuffer(data))
    } else if (this.ws?.readyState === WebSocket.CONNECTING) {
      // 连接建立中：排队等 onopen flush，不静默丢弃
      this.pending.push(data)
    } else {
      throw new Error('后端未连接')
    }
  }

  /**
   * WS.send 要求 BufferSource 必须落在 ArrayBuffer 上（TS 5.7 起 Uint8Array
   * 默认是 ArrayBufferLike，可能含 SharedArrayBuffer）：拷一份独立 ArrayBuffer
   */
  private toBuffer(data: Uint8Array): ArrayBuffer {
    const buf = new Uint8Array(data.length)
    buf.set(data)
    return buf.buffer
  }
}
