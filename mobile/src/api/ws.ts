import type { BatchFinishedPayload, DesktopStatusPayload, PairedSession, TaskRecord } from '../types'

const STORAGE_KEY = 'ae_mobile_remote_session_v1'

export function loadSession(): PairedSession | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw)
    if (parsed && parsed.access_token) return parsed as PairedSession
  } catch {
    // ignore
  }
  return null
}

export function saveSession(session: PairedSession): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(session))
}

export function clearSession(): void {
  localStorage.removeItem(STORAGE_KEY)
}

export async function loginMobile(username: string, password: string): Promise<PairedSession> {
  const res = await fetch('/api/remote/mobile-login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: username.trim(), password: password.trim() }),
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    throw new Error(data.detail || `登录失败 (HTTP ${res.status})`)
  }
  return data as PairedSession
}

export async function exchangePairCode(code: string): Promise<PairedSession> {
  const res = await fetch('/api/remote/pair-exchange', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code: code.trim() }),
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    throw new Error(data.detail || `配对失败 (HTTP ${res.status})`)
  }
  return data as PairedSession
}

export async function fetchIceServers(token: string): Promise<RTCIceServer[]> {
  const res = await fetch('/api/remote/ice-servers', {
    headers: { Authorization: `Bearer ${token}` },
  })
  if (!res.ok) {
    return [{ urls: ['stun:stun.miwifi.com:3478', 'stun:stun.qq.com:3478'] }]
  }
  const data = await res.json().catch(() => ({}))
  return Array.isArray(data.iceServers) ? data.iceServers : []
}

type PendingReq = {
  resolve: (val: any) => void
  reject: (err: Error) => void
  timer: number
}

export type RemoteWsCallbacks = {
  onWsState?: (connected: boolean) => void
  onDesktopStatus?: (status: DesktopStatusPayload) => void
  onTasksSnapshot?: (tasks: TaskRecord[], logs: string[]) => void
  onBatchFinished?: (summary: BatchFinishedPayload) => void
  onBatchDialogClosed?: () => void
  onRtcSignal?: (msg: any) => void
  onRevoked?: (reason: string) => void
}

export class RemoteWsClient {
  private ws: WebSocket | null = null
  private token = ''
  private closed = false
  private reconnectTimer: number | null = null
  private pingTimer: number | null = null
  private backoffMs = 1500
  private pending = new Map<string, PendingReq>()
  private callbacks: RemoteWsCallbacks

  constructor(callbacks: RemoteWsCallbacks) {
    this.callbacks = callbacks
  }

  connect(token: string): void {
    this.token = token
    this.closed = false
    this.openSocket()
  }

  disconnect(): void {
    this.closed = true
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    if (this.pingTimer !== null) {
      clearInterval(this.pingTimer)
      this.pingTimer = null
    }
    if (this.ws) {
      try {
        this.ws.close()
      } catch {
        // ignore
      }
      this.ws = null
    }
    for (const [, p] of this.pending) {
      clearTimeout(p.timer)
      p.reject(new Error('连接已断开'))
    }
    this.pending.clear()
    this.callbacks.onWsState?.(false)
  }

  private openSocket(): void {
    if (this.closed || !this.token) return
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
    const url = `${proto}//${location.host}/ws/remote/mobile?token=${encodeURIComponent(this.token)}`
    const ws = new WebSocket(url)
    this.ws = ws
    let opened = false

    ws.onopen = () => {
      opened = true
      this.backoffMs = 1500
      this.callbacks.onWsState?.(true)
      if (this.pingTimer !== null) clearInterval(this.pingTimer)
      this.pingTimer = window.setInterval(() => {
        this.sendRaw({ type: 'ping' })
      }, 25000)
    }

    ws.onmessage = (ev) => {
      let msg: any
      try {
        msg = JSON.parse(ev.data)
      } catch {
        return
      }
      if (!msg || typeof msg !== 'object') return
      const type = String(msg.type || '')

      if (type === 'pong') return
      if (type === 'event.revoked') {
        this.disconnect()
        this.callbacks.onRevoked?.(msg.payload?.reason || '电脑端已解除绑定')
        return
      }
      if (type === 'event.desktop_status') {
        this.callbacks.onDesktopStatus?.(msg.payload || { online: false, machine_id: '', machine_name: '' })
        return
      }
      if (type === 'event.tasks_snapshot') {
        this.callbacks.onTasksSnapshot?.(msg.payload?.tasks || [], msg.payload?.logs || [])
        return
      }
      if (type === 'event.batch_finished') {
        if (msg.payload) {
          this.callbacks.onBatchFinished?.(msg.payload as BatchFinishedPayload)
        }
        return
      }
      if (type === 'event.batch_dialog_closed') {
        this.callbacks.onBatchDialogClosed?.()
        return
      }
      if (type.startsWith('rtc.')) {
        this.callbacks.onRtcSignal?.(msg)
        return
      }

      const reqId = msg.req_id
      if (reqId && this.pending.has(reqId)) {
        const p = this.pending.get(reqId)!
        this.pending.delete(reqId)
        clearTimeout(p.timer)
        if (type === 'resp.error') {
          p.reject(new Error(msg.payload?.message || '电脑端处理失败'))
        } else {
          p.resolve(msg.payload)
        }
      }
    }

    ws.onclose = (ev) => {
      if (this.pingTimer !== null) {
        clearInterval(this.pingTimer)
        this.pingTimer = null
      }
      this.ws = null
      this.callbacks.onWsState?.(false)
      if (ev.code === 4401 || ev.code === 4001) {
        this.closed = true
        this.callbacks.onRevoked?.(ev.reason || '手机登录已失效，请重新登录或扫码配对')
        return
      }
      if (!opened && !this.closed && this.token) {
        // 兼容反向代理或旧服务端在握手阶段直接拒绝（返回 1006 而非 4401）的情况，主动探测一次鉴权接口
        const curToken = this.token
        fetch('/api/remote/ice-servers', {
          headers: { Authorization: `Bearer ${curToken}` },
        })
          .then(async (res) => {
            if (res.status === 401 && !this.closed && this.token === curToken) {
              const body = await res.json().catch(() => ({}))
              this.disconnect()
              this.callbacks.onRevoked?.(body.detail || '手机登录已失效，请重新登录或扫码配对')
            }
          })
          .catch(() => {})
      }
      if (!this.closed) {
        const delay = this.backoffMs
        this.backoffMs = Math.min(15000, Math.round(this.backoffMs * 1.6))
        this.reconnectTimer = window.setTimeout(() => this.openSocket(), delay)
      }
    }
  }

  sendRaw(data: Record<string, any>): boolean {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false
    try {
      this.ws.send(JSON.stringify(data))
      return true
    } catch {
      return false
    }
  }

  request<T = any>(type: string, payload: Record<string, any> = {}, timeoutMs = 45000): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
        reject(new Error('与服务器的连接尚未就绪，请稍候重试'))
        return
      }
      const reqId = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
      const timer = window.setTimeout(() => {
        this.pending.delete(reqId)
        reject(new Error('请求超时，请检查电脑端是否在线'))
      }, timeoutMs)
      this.pending.set(reqId, { resolve, reject, timer })
      this.ws.send(JSON.stringify({ type, req_id: reqId, payload }))
    })
  }
}
