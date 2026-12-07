import type { RemoteWsClient } from '../api/ws'
import { fetchIceServers } from '../api/ws'
import type { PlaybackState } from '../types'

export type PreviewTransportMode = 'webrtc' | 'ws_mse' | 'ws_frames'

export type PreviewCallbacks = {
  onStream: (stream: MediaStream) => void
  onFrame?: (dataUrl: string) => void
  onConnState: (state: string) => void
  onPlaybackState: (state: PlaybackState) => void
  onEpisodeSwitched?: (info: { episode_order: number; ok: boolean; switched: boolean }) => void
  onAutoMuted?: (muted: boolean) => void
  onError: (msg: string) => void
}

function getMediaSourceCtor(): typeof MediaSource | null {
  if (typeof window === 'undefined') return null
  const w = window as any
  return w.ManagedMediaSource || w.MediaSource || null
}

function detectSupportedMseMime(): string {
  const MS = getMediaSourceCtor()
  if (!MS || typeof MS.isTypeSupported !== 'function') return ''
  // Chromium MediaRecorder 仅 WebM 能按 timeslice 实时吐分片；不支持 WebM MSE 的设备（如 iOS HTTP）自动退回 ws_frames
  const candidates = [
    'video/webm; codecs="vp8, opus"',
    'video/webm; codecs="vp8"',
  ]
  for (const mime of candidates) {
    try {
      if (MS.isTypeSupported(mime)) return mime
    } catch {
      // ignore
    }
  }
  return ''
}

function base64ToUint8Array(b64: string): Uint8Array<ArrayBuffer> {
  const bin = atob(b64)
  const len = bin.length
  const bytes = new Uint8Array(new ArrayBuffer(len))
  for (let i = 0; i < len; i++) {
    bytes[i] = bin.charCodeAt(i)
  }
  return bytes
}

export class WebRtcPreviewClient {
  private ws: RemoteWsClient
  private token: string
  private callbacks: PreviewCallbacks
  private pc: RTCPeerConnection | null = null
  private dc: RTCDataChannel | null = null
  private remoteStream: MediaStream | null = null
  private pendingIce: RTCIceCandidateInit[] = []
  private iceServers: RTCIceServer[] = []

  private mode: PreviewTransportMode = 'webrtc'
  private videoEl: HTMLVideoElement | null = null
  private mediaSource: MediaSource | null = null
  private mediaSourceUrl: string | null = null
  private sourceBuffer: SourceBuffer | null = null
  private mseMime = ''
  private mseQueue: Uint8Array<ArrayBuffer>[] = []
  private lastStartArgs: { bookId: string; episodeOrder: number; quality: 'sd' | 'hd' } | null = null
  private fallbackTriggered = false
  private rtcConnected = false
  private mseChunksReceived = 0
  private mseLastAppendErr = ''
  private rtcFallbackTimer: number | null = null
  private mseStallTimer: number | null = null
  private mseVideoErrorHandler: (() => void) | null = null
  private mseVideoReadyHandler: (() => void) | null = null

  constructor(ws: RemoteWsClient, token: string, callbacks: PreviewCallbacks) {
    this.ws = ws
    this.token = token
    this.callbacks = callbacks
  }

  getTransportMode(): PreviewTransportMode {
    return this.mode
  }

  attachVideoElement(el: HTMLVideoElement | null): void {
    this.videoEl = el
  }

  private pickRelayTransport(): { mode: 'ws_mse' | 'ws_frames'; mime: string } {
    const mseMime = detectSupportedMseMime()
    if (mseMime) {
      return { mode: 'ws_mse', mime: mseMime }
    }
    return { mode: 'ws_frames', mime: '' }
  }

  private chooseTransport(): { mode: PreviewTransportMode; mime: string } {
    const hasRtc =
      typeof window !== 'undefined' &&
      typeof (window as any).RTCPeerConnection === 'function'
    if (hasRtc) {
      return { mode: 'webrtc', mime: '' }
    }
    return this.pickRelayTransport()
  }

  private clearRtcFallbackTimer(): void {
    if (this.rtcFallbackTimer !== null) {
      clearTimeout(this.rtcFallbackTimer)
      this.rtcFallbackTimer = null
    }
  }

  private armRtcFallbackTimer(): void {
    this.clearRtcFallbackTimer()
    // 若 P2P 在 6 秒内无法打通（例如 TUN 虚拟网卡或严格 NAT 无 TURN），自动无缝切到 WS 中继
    this.rtcFallbackTimer = window.setTimeout(() => {
      if (this.mode === 'webrtc' && (!this.pc || this.pc.connectionState !== 'connected')) {
        void this.fallbackToWsRelay()
      }
    }, 6000)
  }

  private clearMseTimers(): void {
    if (this.mseStallTimer !== null) {
      clearTimeout(this.mseStallTimer)
      this.mseStallTimer = null
    }
    if (this.videoEl) {
      if (this.mseVideoErrorHandler) {
        this.videoEl.removeEventListener('error', this.mseVideoErrorHandler)
      }
      if (this.mseVideoReadyHandler) {
        this.videoEl.removeEventListener('loadeddata', this.mseVideoReadyHandler)
        this.videoEl.removeEventListener('playing', this.mseVideoReadyHandler)
      }
    }
    this.mseVideoErrorHandler = null
    this.mseVideoReadyHandler = null
  }

  private sendMseDiag(reason: string): void {
    const el = this.videoEl
    this.ws.sendRaw({
      type: 'rtc.diag',
      payload: {
        mode: this.mode,
        reason,
        chunksReceived: this.mseChunksReceived,
        lastAppendErr: this.mseLastAppendErr,
        mime: this.mseMime,
        readyState: el ? el.readyState : -1,
        videoWidth: el ? el.videoWidth : 0,
        videoError: el?.error ? `${el.error.code}:${el.error.message || ''}` : '',
        msState: this.mediaSource ? this.mediaSource.readyState : 'none',
      },
    })
  }

  private async fallbackToWsRelay(forceFrames = false): Promise<void> {
    if (this.fallbackTriggered && (!forceFrames || this.mode === 'ws_frames')) return
    const args = this.lastStartArgs
    if (!args) return
    this.fallbackTriggered = true
    this.rtcConnected = false
    this.clearRtcFallbackTimer()
    this.cleanupPeer()

    const picked = forceFrames
      ? { mode: 'ws_frames' as const, mime: '' }
      : this.pickRelayTransport()
    this.mode = picked.mode
    this.mseMime = picked.mime
    this.callbacks.onConnState('connecting')

    if (this.mode === 'ws_mse') {
      this.resetMediaSource(this.mseMime)
    }

    const recorderMime = this.mseMime.replace(/;\s*codecs="([^"]+)"/, ';codecs=$1')
    try {
      await this.ws.request(
        'rtc.preview_start',
        {
          book_id: args.bookId,
          episode_order: args.episodeOrder,
          quality: args.quality,
          mode: this.mode,
          mime_type: recorderMime,
        },
        75000,
      )
    } catch (err: any) {
      this.callbacks.onConnState('failed')
      this.callbacks.onError(err?.message || '中继试看启动失败')
    }
  }

  async start(bookId: string, episodeOrder: number, quality: 'sd' | 'hd' = 'sd'): Promise<void> {
    this.cleanupPeer()
    this.lastStartArgs = { bookId, episodeOrder, quality }
    this.fallbackTriggered = false
    this.rtcConnected = false
    this.mseChunksReceived = 0
    this.mseLastAppendErr = ''
    this.callbacks.onConnState('connecting')

    const picked = this.chooseTransport()
    this.mode = picked.mode
    this.mseMime = picked.mime

    if (this.mode === 'webrtc') {
      this.iceServers = await fetchIceServers(this.token)
      await this.ws.request(
        'rtc.preview_start',
        {
          book_id: bookId,
          episode_order: episodeOrder,
          quality,
          mode: 'webrtc',
          ice_servers: this.iceServers,
        },
        75000,
      )
      this.armRtcFallbackTimer()
      return
    }

    if (this.mode === 'ws_mse') {
      this.resetMediaSource(this.mseMime)
    }

    const recorderMime = this.mseMime.replace(/;\s*codecs="([^"]+)"/, ';codecs=$1')
    await this.ws.request(
      'rtc.preview_start',
      {
        book_id: bookId,
        episode_order: episodeOrder,
        quality,
        mode: this.mode,
        mime_type: recorderMime,
      },
      75000,
    )
  }

  async handleSignal(msg: any): Promise<void> {
    const type = String(msg?.type || '')
    const payload = msg?.payload || {}

    if (type === 'rtc.state') {
      this.callbacks.onPlaybackState(payload as PlaybackState)
      return
    }
    if (type === 'rtc.episode_switched') {
      this.callbacks.onEpisodeSwitched?.({
        episode_order: Number(payload.episode_order || 0),
        ok: !!payload.ok,
        switched: !!payload.switched,
      })
      return
    }
    if (type === 'rtc.peer_state') {
      if (payload.state) {
        const st = String(payload.state)
        const signalMode = payload.mode ? String(payload.mode) : ''
        // 忽略已切换传输模式后残留的旧 WebRTC 状态，避免把中继播放状态覆盖成“连接失败/已断开”
        if (signalMode && signalMode !== this.mode) {
          return
        }
        if (!signalMode && this.mode !== 'webrtc' && (st === 'failed' || st === 'disconnected' || st === 'connecting')) {
          return
        }
        if (st === 'connected') {
          if (this.mode === 'webrtc') {
            this.rtcConnected = true
          }
          this.clearRtcFallbackTimer()
        }
        if (this.mode === 'webrtc' && st === 'disconnected' && !this.rtcConnected) {
          return
        }
        if (st === 'failed' && this.mode === 'webrtc' && !this.fallbackTriggered) {
          void this.fallbackToWsRelay()
          return
        }
        this.callbacks.onConnState(st)
      }
      return
    }
    if (type === 'rtc.frame') {
      if (payload.dataUrl && this.callbacks.onFrame) {
        this.callbacks.onFrame(String(payload.dataUrl))
      }
      return
    }
    if (type === 'rtc.media_chunk') {
      this.handleMediaChunk(payload)
      return
    }
    if (type === 'rtc.offer') {
      try {
        await this.acceptOffer(payload.sdp)
      } catch (err: any) {
        this.callbacks.onError(err?.message || '建立 P2P 预览连接失败')
      }
      return
    }
    if (type === 'rtc.ice') {
      const cand = payload.candidate
      if (!cand) return
      if (this.pc && this.pc.remoteDescription && typeof RTCIceCandidate === 'function') {
        await this.pc.addIceCandidate(new RTCIceCandidate(cand)).catch(() => {})
      } else {
        this.pendingIce.push(cand)
      }
    }
  }

  private cleanupMediaSource(): void {
    this.clearMseTimers()
    this.mseQueue = []
    this.sourceBuffer = null
    if (this.mediaSource) {
      try {
        if (this.mediaSource.readyState === 'open') {
          this.mediaSource.endOfStream()
        }
      } catch {
        // ignore
      }
      this.mediaSource = null
    }
    if (this.videoEl && this.mediaSourceUrl && this.videoEl.src === this.mediaSourceUrl) {
      try {
        this.videoEl.removeAttribute('src')
        this.videoEl.load()
      } catch {
        // ignore
      }
    }
    if (this.mediaSourceUrl) {
      try {
        URL.revokeObjectURL(this.mediaSourceUrl)
      } catch {
        // ignore
      }
      this.mediaSourceUrl = null
    }
  }

  private resetMediaSource(mime: string): void {
    this.cleanupMediaSource()
    this.mseChunksReceived = 0
    this.mseLastAppendErr = ''
    const MS = getMediaSourceCtor()
    const el = this.videoEl
    if (!MS || !el) return

    const ms = new MS()
    this.mediaSource = ms
    const url = URL.createObjectURL(ms)
    this.mediaSourceUrl = url

    this.mseVideoErrorHandler = () => {
      if (this.mode === 'ws_mse' && this.mediaSource === ms) {
        this.sendMseDiag('video_element_error')
        void this.fallbackToWsRelay(true)
      }
    }
    this.mseVideoReadyHandler = () => {
      if (this.mseStallTimer !== null && el.readyState >= 2 && el.videoWidth > 0) {
        clearTimeout(this.mseStallTimer)
        this.mseStallTimer = null
      }
    }
    el.addEventListener('error', this.mseVideoErrorHandler)
    el.addEventListener('loadeddata', this.mseVideoReadyHandler)
    el.addEventListener('playing', this.mseVideoReadyHandler)
    this.mseStallTimer = window.setTimeout(() => {
      this.mseStallTimer = null
      if (
        this.mode === 'ws_mse' &&
        this.mediaSource === ms &&
        (el.readyState < 2 || el.videoWidth === 0)
      ) {
        this.sendMseDiag('mse_video_stall_timeout')
        void this.fallbackToWsRelay(true)
      }
    }, 5500)

    // iOS ManagedMediaSource 必须关闭 RemotePlayback 才能触发 sourceopen
    try {
      ;(el as any).disableRemotePlayback = true
    } catch {
      // ignore
    }
    el.srcObject = null
    el.src = url

    const targetMime = mime || this.mseMime || detectSupportedMseMime()
    ms.addEventListener(
      'sourceopen',
      () => {
        if (this.mediaSource !== ms) return
        try {
          const sb = ms.addSourceBuffer(targetMime)
          sb.mode = 'segments'
          this.sourceBuffer = sb
          sb.addEventListener('updateend', () => this.flushMseQueue())
          this.flushMseQueue()
        } catch (err: any) {
          // 某些移动端浏览器声明支持但实际 addSourceBuffer 失败时，自动降级为帧中继
          this.mseLastAppendErr = String(err?.message || err || 'addSourceBuffer failed')
          this.sendMseDiag('add_source_buffer_failed')
          void this.fallbackToWsRelay(true)
        }
      },
      { once: true },
    )

    el.play().catch(() => {
      el.muted = true
      this.callbacks.onAutoMuted?.(true)
      el.play().catch(() => {})
    })
  }

  private handleMediaChunk(payload: any): void {
    if (!payload?.data) return
    this.mseChunksReceived += 1
    const bytes = base64ToUint8Array(String(payload.data))
    if (payload.reset) {
      const MS = getMediaSourceCtor()
      let chosen = this.mseMime
      if (payload.mime && MS && MS.isTypeSupported(String(payload.mime))) {
        chosen = String(payload.mime)
      }
      this.resetMediaSource(chosen)
    } else if (!this.mediaSource) {
      this.resetMediaSource(this.mseMime)
    }

    if (this.mseQueue.length > 25) {
      // 避免弱网下队列无限堆积
      this.mseQueue.splice(0, this.mseQueue.length - 10)
    }
    this.mseQueue.push(bytes)
    this.flushMseQueue()
  }

  private flushMseQueue(): void {
    const sb = this.sourceBuffer
    const ms = this.mediaSource
    const el = this.videoEl
    if (!sb || !ms || ms.readyState !== 'open' || sb.updating) return

    // 清理过早的历史缓冲，保持低内存占用
    try {
      if (sb.buffered.length > 0) {
        const start = sb.buffered.start(0)
        const end = sb.buffered.end(sb.buffered.length - 1)
        if (end - start > 18 && el && el.currentTime - start > 10) {
          sb.remove(start, el.currentTime - 5)
          return
        }
        if (el && el.currentTime < start) {
          el.currentTime = start
        }
        if (el && el.paused && end - start > 0.3) {
          el.play().catch(() => {
            el.muted = true
            this.callbacks.onAutoMuted?.(true)
            el.play().catch(() => {})
          })
        }
        // 如果延迟超过 2.5 秒，自动追到最新画面附近
        if (el && !el.paused && end - el.currentTime > 2.5) {
          el.currentTime = Math.max(start, end - 0.5)
        }
      }
    } catch {
      // ignore
    }

    const next = this.mseQueue.shift()
    if (!next) return
    try {
      sb.appendBuffer(next)
    } catch (err: any) {
      this.mseLastAppendErr = String(err?.message || err || 'appendBuffer failed')
      const errName = String(err?.name || '')
      if (errName === 'QuotaExceededError') {
        this.mseQueue = []
        return
      }
      // 解码/封装格式不兼容时立即降级为帧中继，避免黑屏卡死
      this.sendMseDiag('append_buffer_error')
      void this.fallbackToWsRelay(true)
    }
  }

  private async acceptOffer(sdp: RTCSessionDescriptionInit): Promise<void> {
    if (typeof (window as any).RTCPeerConnection !== 'function') {
      throw new Error('当前浏览器不支持 WebRTC')
    }
    this.cleanupPeer()
    this.armRtcFallbackTimer()
    const pc = new RTCPeerConnection({ iceServers: this.iceServers })
    this.pc = pc
    const stream = new MediaStream()
    this.remoteStream = stream

    pc.ontrack = (ev) => {
      if (ev.streams && ev.streams[0]) {
        if (this.remoteStream !== ev.streams[0]) {
          this.remoteStream = ev.streams[0]
          this.callbacks.onStream(ev.streams[0])
        }
      } else {
        const firstTrack = stream.getTracks().length === 0
        stream.addTrack(ev.track)
        if (firstTrack) {
          this.callbacks.onStream(stream)
        }
      }
    }

    pc.ondatachannel = (ev) => {
      this.dc = ev.channel
    }

    pc.onicecandidate = (ev) => {
      if (ev.candidate) {
        this.ws.sendRaw({
          type: 'rtc.ice',
          payload: { candidate: ev.candidate.toJSON() },
        })
      }
    }

    pc.onconnectionstatechange = () => {
      if (this.pc !== pc || this.mode !== 'webrtc') return
      if (pc.connectionState === 'connected') {
        this.rtcConnected = true
        this.clearRtcFallbackTimer()
      }
      if (pc.connectionState === 'disconnected' && !this.rtcConnected) {
        return
      }
      if (pc.connectionState === 'failed' && !this.fallbackTriggered) {
        void this.fallbackToWsRelay()
        return
      }
      this.callbacks.onConnState(pc.connectionState)
    }

    await pc.setRemoteDescription(new RTCSessionDescription(sdp))
    for (const c of this.pendingIce) {
      await pc.addIceCandidate(new RTCIceCandidate(c)).catch(() => {})
    }
    this.pendingIce = []

    const answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    this.ws.sendRaw({
      type: 'rtc.answer',
      payload: {
        sdp: {
          type: pc.localDescription?.type,
          sdp: pc.localDescription?.sdp,
        },
      },
    })
  }

  sendControl(
    action: 'play' | 'pause' | 'seek' | 'switch_episode' | 'set_rate' | 'set_quality',
    value?: number | string,
  ): void {
    const payload = { action, value }
    if (this.mode === 'webrtc' && this.dc && this.dc.readyState === 'open') {
      try {
        this.dc.send(JSON.stringify(payload))
        return
      } catch {
        // fallback to WS
      }
    }
    this.ws.sendRaw({ type: 'rtc.control', payload })
  }

  stop(): void {
    this.lastStartArgs = null
    this.fallbackTriggered = false
    this.rtcConnected = false
    this.ws.sendRaw({ type: 'rtc.preview_stop', payload: {} })
    this.cleanupPeer()
    this.callbacks.onConnState('idle')
  }

  private cleanupPeer(): void {
    this.clearRtcFallbackTimer()
    this.pendingIce = []
    this.cleanupMediaSource()
    if (this.dc) {
      try {
        this.dc.close()
      } catch {
        // ignore
      }
      this.dc = null
    }
    if (this.pc) {
      try {
        this.pc.close()
      } catch {
        // ignore
      }
      this.pc = null
    }
    this.remoteStream = null
  }
}
