import type { RemoteWsClient } from '../api/ws'
import { fetchIceServers } from '../api/ws'
import type { PlaybackState } from '../types'

export type PreviewCallbacks = {
  onStream: (stream: MediaStream) => void
  onConnState: (state: string) => void
  onPlaybackState: (state: PlaybackState) => void
  onError: (msg: string) => void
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

  constructor(ws: RemoteWsClient, token: string, callbacks: PreviewCallbacks) {
    this.ws = ws
    this.token = token
    this.callbacks = callbacks
  }

  async start(bookId: string, episodeOrder: number, quality: 'sd' | 'hd' = 'sd'): Promise<void> {
    this.cleanupPeer()
    this.callbacks.onConnState('connecting')
    this.iceServers = await fetchIceServers(this.token)
    await this.ws.request(
      'rtc.preview_start',
      {
        book_id: bookId,
        episode_order: episodeOrder,
        quality,
        ice_servers: this.iceServers,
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
    if (type === 'rtc.peer_state') {
      if (payload.state) this.callbacks.onConnState(String(payload.state))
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
      if (this.pc && this.pc.remoteDescription) {
        await this.pc.addIceCandidate(new RTCIceCandidate(cand)).catch(() => {})
      } else {
        this.pendingIce.push(cand)
      }
    }
  }

  private async acceptOffer(sdp: RTCSessionDescriptionInit): Promise<void> {
    this.cleanupPeer()
    const pc = new RTCPeerConnection({ iceServers: this.iceServers })
    this.pc = pc
    const stream = new MediaStream()
    this.remoteStream = stream

    pc.ontrack = (ev) => {
      if (ev.streams && ev.streams[0]) {
        this.callbacks.onStream(ev.streams[0])
      } else {
        stream.addTrack(ev.track)
        this.callbacks.onStream(stream)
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

  sendControl(action: 'play' | 'pause' | 'seek' | 'switch_episode', value?: number): void {
    const payload = { action, value }
    if (this.dc && this.dc.readyState === 'open') {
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
    this.ws.sendRaw({ type: 'rtc.preview_stop', payload: {} })
    this.cleanupPeer()
    this.callbacks.onConnState('idle')
  }

  private cleanupPeer(): void {
    this.pendingIce = []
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
