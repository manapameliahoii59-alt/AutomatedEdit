<template>
  <div class="detail-overlay" :class="{ 'is-player-fs': isFullscreen }">
    <div class="detail-header">
      <button class="btn btn-sm" @click="handleClose">← 返回</button>
      <div class="detail-title">{{ drama.series_name }}</div>
      <div style="width: 56px"></div>
    </div>

    <div class="detail-scroll">
      <!-- V1.1 WebRTC P2P 实时试看播放器 -->
      <div
        v-if="previewOpen"
        ref="playerCardRef"
        class="player-card"
        :class="{ 'is-fullscreen': isFullscreen, 'hud-hidden': isFullscreen && !fsHudVisible }"
      >
        <div class="player-top">
          <span class="player-badge">
            第 {{ activeEpisode }} 集 · {{ rtcStatusText }}
          </span>
          <div class="player-top-actions">
            <div class="rate-dropdown" @click.stop>
              <button
                class="btn btn-sm rate-btn"
                :class="{ 'rate-active': playbackRate !== 1 || rateMenuOpen }"
                title="倍速播放"
                aria-label="倍速播放"
                @click="toggleRateMenu"
              >
                <span>{{ formatRate(playbackRate) }}</span>
                <svg
                  class="rate-caret"
                  :class="{ open: rateMenuOpen }"
                  viewBox="0 0 24 24"
                  width="12"
                  height="12"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2.4"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                >
                  <path d="M6 9l6 6 6-6" />
                </svg>
              </button>
              <div v-if="rateMenuOpen" class="rate-menu">
                <button
                  v-for="r in SPEED_OPTIONS"
                  :key="r"
                  class="rate-option"
                  :class="{ active: Math.abs(playbackRate - r) < 0.01 }"
                  @click="selectPlaybackRate(r)"
                >
                  <span>{{ formatRate(r) }}</span>
                  <span v-if="Math.abs(playbackRate - r) < 0.01" class="rate-check">✓</span>
                </button>
              </div>
            </div>
            <button
              class="btn btn-sm"
              :disabled="startingPreview"
              @click="toggleQuality"
            >
              {{ quality === 'hd' ? '标清' : '流畅' }}
            </button>
            <button
              class="icon-btn"
              :title="isFullscreen ? '退出全屏' : '全屏观看'"
              :aria-label="isFullscreen ? '退出全屏' : '全屏观看'"
              @click="toggleFullscreen"
            >
              <svg v-if="isFullscreen" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
                <path d="M8 3v3a2 2 0 0 1-2 2H3m18 0h-3a2 2 0 0 1-2-2V3m0 18v-3a2 2 0 0 1 2-2h3M3 16h3a2 2 0 0 1 2 2v3" />
              </svg>
              <svg v-else viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
                <path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3" />
              </svg>
            </button>
            <button
              v-if="!isFullscreen"
              class="icon-btn"
              title="关闭试看"
              aria-label="关闭试看"
              @click="stopPreview"
            >
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round">
                <path d="M18 6L6 18M6 6l12 12" />
              </svg>
            </button>
          </div>
        </div>

        <div class="video-wrap" @click="onVideoAreaTap">
          <img
            v-if="fallbackFrameUrl"
            :src="fallbackFrameUrl"
            class="preview-video"
            alt=""
          />
          <video
            v-show="!fallbackFrameUrl"
            ref="videoRef"
            class="preview-video"
            playsinline
            webkit-playsinline
            autoplay
            :muted="videoMuted"
          ></video>
          <div v-if="rtcState === 'connecting'" class="video-mask">
            <span class="btn-spinner"></span>
            <span>正在连接电脑官播第 {{ activeEpisode }} 集…</span>
          </div>
          <div v-else-if="switchingEpisode" class="video-mask">
            <span class="btn-spinner"></span>
            <span>正在切换到第 {{ activeEpisode }} 集…</span>
          </div>
          <div v-else-if="endedNotice" class="video-mask ended-mask" @click.stop>
            <div class="ended-title">{{ endedNotice }}</div>
            <button class="btn btn-sm btn-primary" @click="replayCurrentEpisode">
              重播第 {{ activeEpisode }} 集
            </button>
          </div>
        </div>

        <div class="player-controls-panel">
          <div class="ctrl-bar">
            <button
              class="icon-btn icon-btn-primary"
              :title="playback.paused ? '播放' : '暂停'"
              :aria-label="playback.paused ? '播放' : '暂停'"
              @click="togglePlay"
            >
              <svg v-if="playback.paused" viewBox="0 0 24 24" width="16" height="16" fill="currentColor">
                <path d="M8 5.14v14l11-7-11-7z" />
              </svg>
              <svg v-else viewBox="0 0 24 24" width="16" height="16" fill="currentColor">
                <rect x="6" y="5" width="4" height="14" rx="1" />
                <rect x="14" y="5" width="4" height="14" rx="1" />
              </svg>
            </button>

            <input
              type="range"
              class="seek-slider"
              :min="0"
              :max="Math.max(1, Math.floor(playback.duration || 60))"
              :value="isDraggingSeek ? seekPreviewTime : Math.floor(playback.currentTime || 0)"
              @input="onSeekInput"
              @change="onSeekCommit"
            />

            <span class="time-label">
              {{ fmtTime(isDraggingSeek ? seekPreviewTime : playback.currentTime) }}/{{ fmtTime(playback.duration) }}
            </span>

            <button
              class="icon-btn"
              :title="videoMuted ? '取消静音' : '静音'"
              :aria-label="videoMuted ? '取消静音' : '静音'"
              @click="toggleMute"
            >
              <svg v-if="videoMuted" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M11 5L6 9H2v6h4l5 4V5z" />
                <path d="M22 9l-6 6M16 9l6 6" />
              </svg>
              <svg v-else viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M11 5L6 9H2v6h4l5 4V5z" />
                <path d="M15.54 8.46a5 5 0 0 1 0 7.07" />
                <path d="M19.07 4.93a10 10 0 0 1 0 14.14" />
              </svg>
            </button>
          </div>

          <div class="ep-nav-row">
            <button
              class="icon-btn ep-nav-btn"
              title="上一集"
              aria-label="上一集"
              :disabled="startingPreview || switchingEpisode || !prevPlayableEp"
              @click="prevPlayableEp && switchEpisode(prevPlayableEp.order)"
            >
              <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor">
                <path d="M6 6h2v12H6zm3.5 6l8.5 6V6z" />
              </svg>
            </button>
            <span class="ep-nav-label">
              {{ switchingEpisode ? `正在切换至第 ${activeEpisode} 集…` : `第 ${activeEpisode} 集（可试看 ${playableEpisodes.length} 集）` }}
            </span>
            <button
              class="icon-btn ep-nav-btn"
              title="下一集"
              aria-label="下一集"
              :disabled="startingPreview || switchingEpisode || !nextPlayableEp"
              @click="nextPlayableEp && switchEpisode(nextPlayableEp.order)"
            >
              <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor">
                <path d="M6 18l8.5-6L6 6v12zM16 6v12h2V6h-2z" />
              </svg>
            </button>
          </div>
        </div>
      </div>

      <!-- 剧目信息与完整简介 -->
      <div class="info-card">
        <div class="info-top">
          <img
            v-if="drama.thumb_url"
            :src="drama.thumb_url"
            referrerpolicy="no-referrer"
            class="cover"
            alt=""
          />
          <div class="drama-body">
            <div class="drama-title" style="white-space: normal">{{ drama.series_name }}</div>
            <div class="tags">
              <span v-if="drama.category_text" class="tag">{{ drama.category_text }}</span>
              <span class="tag gray">共 {{ drama.episode_amount || episodes.length }} 集</span>
              <span v-if="drama.douyin_nick" class="tag gray">{{ drama.douyin_nick }}</span>
            </div>
            <div v-if="drama.platform_introduce_time" class="muted" style="font-size: 12px">
              引入：{{ drama.platform_introduce_time }}
            </div>
            <div v-if="drama.copyright_owner" class="muted" style="font-size: 12px">
              版权：{{ drama.copyright_owner }}
            </div>
          </div>
        </div>
        <div class="full-abstract">
          {{ drama.abstract || '暂无剧情简介' }}
        </div>
      </div>

      <!-- 选集列表（仅展示未上锁可试看集数） -->
      <div class="card-panel">
        <div class="ep-header">
          <div style="font-weight: 700; font-size: 14px">
            剧集试看（点任意集数 P2P 看内容）
          </div>
          <span class="muted" style="font-size: 12px">
            {{ loadingEpisodes ? '加载中…' : `可播 ${playableEpisodes.length} 集` }}
          </span>
        </div>

        <div v-if="episodesError" class="muted" style="color: #fca5a5; margin-top: 8px">
          {{ episodesError }}
        </div>
        <div
          v-else-if="!loadingEpisodes && playableEpisodes.length === 0"
          class="muted"
          style="margin-top: 8px; font-size: 12px"
        >
          该剧暂无已解锁的可试看集数（仍可直接在下方选定集数范围发给电脑下载剪辑）
        </div>
        <div v-else class="ep-grid">
          <button
            v-for="ep in playableEpisodes"
            :key="ep.item_id || ep.order"
            class="ep-btn"
            :class="{ active: previewOpen && activeEpisode === ep.order }"
            :disabled="startingPreview || switchingEpisode"
            @click="onEpisodeGridClick(ep.order)"
          >
            {{
              (startingPreview || switchingEpisode) && activeEpisode === ep.order
                ? (switchingEpisode ? '切换中…' : '连接中…')
                : `第${ep.order}集`
            }}
          </button>
        </div>
      </div>
    </div>

    <!-- 底部吸底操作栏：一键发给电脑自动剪辑 -->
    <div class="clip-footer">
      <div class="range-box">
        <span>剪辑第</span>
        <input v-model.number="fromEp" type="number" min="1" max="15" class="range-input" />
        <span>~</span>
        <input v-model.number="toEp" type="number" min="1" max="15" class="range-input" />
        <span>集</span>
      </div>
      <button
        class="btn btn-primary"
        style="flex: 1"
        :disabled="submittingClip || !desktopOnline"
        @click="submitClip"
      >
        <span v-if="submittingClip" class="btn-spinner"></span>
        {{ submittingClip ? '正在下发至电脑…' : '发给电脑自动剪辑' }}
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import type { RemoteWsClient } from '../api/ws'
import { WebRtcPreviewClient } from '../rtc/previewClient'
import type { DramaItem, EpisodeItem, PlaybackState } from '../types'

const props = defineProps<{
  drama: DramaItem
  ws: RemoteWsClient
  token: string
  desktopOnline: boolean
}>()

const emit = defineEmits<{
  close: []
  toast: [msg: string]
  clipStarted: [name: string]
}>()

const episodes = ref<EpisodeItem[]>([])
const loadingEpisodes = ref(true)
const episodesError = ref('')

const fromEp = ref(1)
const toEp = ref(Math.min(15, props.drama.episode_amount || 15))
const submittingClip = ref(false)
const startingPreview = ref(false)
const switchingEpisode = ref(false)
let switchTimeoutTimer: number | null = null
let switchStartedAt = 0
let switchPrevDuration = 0

const previewOpen = ref(false)
const activeEpisode = ref(1)
const quality = ref<'sd' | 'hd'>('sd')
const SPEED_OPTIONS = [1, 1.25, 1.5, 2, 2.5, 3] as const
const playbackRate = ref<number>(1)
const rateMenuOpen = ref(false)
const isFullscreen = ref(false)
const fsHudVisible = ref(true)
const playerCardRef = ref<HTMLElement | null>(null)
const rtcState = ref('idle')
const videoMuted = ref(false)
const userMuted = ref(false)
const videoRef = ref<HTMLVideoElement | null>(null)
const fallbackFrameUrl = ref('')
const isDraggingSeek = ref(false)
const seekPreviewTime = ref(0)
const endedNotice = ref('')
let seekTimer: number | null = null
let lastEndedHandledEp: number | null = null
let autoAdvanceLockUntil = 0
const playback = ref<PlaybackState>({
  paused: false,
  ended: false,
  currentTime: 0,
  duration: 0,
  width: 0,
  height: 0,
  readyState: 0,
})

const playableEpisodes = computed(() =>
  episodes.value.filter((ep) => ep.can_play !== false),
)

const activePlayableIndex = computed(() =>
  playableEpisodes.value.findIndex((ep) => ep.order === activeEpisode.value),
)

const prevPlayableEp = computed(() => {
  const idx = activePlayableIndex.value
  return idx > 0 ? playableEpisodes.value[idx - 1] : null
})

const nextPlayableEp = computed(() => {
  const idx = activePlayableIndex.value
  if (idx >= 0 && idx + 1 < playableEpisodes.value.length) {
    return playableEpisodes.value[idx + 1]
  }
  return null
})

const rtcStatusText = computed(() => {
  if (switchingEpisode.value) return '切集中…'
  switch (rtcState.value) {
    case 'connecting':
      return '正在建连…'
    case 'connected': {
      const m = rtcClient?.getTransportMode()
      if (m === 'webrtc') return 'P2P 播放中'
      if (m === 'ws_frames') return '画面中继(无声)'
      return '服务器中继播放'
    }
    case 'failed':
      return '连接失败'
    case 'disconnected':
      return '连接已断开'
    default:
      return rtcState.value
  }
})

let rtcClient: WebRtcPreviewClient | null = null

function fmtTime(sec: number): string {
  const s = Math.max(0, Math.floor(sec || 0))
  const m = Math.floor(s / 60)
  const r = s % 60
  return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`
}

async function loadEpisodes() {
  loadingEpisodes.value = true
  episodesError.value = ''
  try {
    const epLimit = Math.min(
      50,
      Math.max(15, Number(props.drama.episode_amount || 30)),
    )
    const res = await props.ws.request<{ episodes: EpisodeItem[] }>('cmd.get_episodes', {
      book_id: props.drama.book_id,
      page_size: epLimit,
    })
    episodes.value = (res?.episodes || []).filter((ep) => ep.can_play !== false)
    const maxClipEp = Number(props.drama.episode_amount || episodes.value.length || 15)
    if (maxClipEp > 0) {
      toEp.value = Math.min(15, maxClipEp)
    }
  } catch (err: any) {
    episodesError.value = err?.message || '获取剧集列表失败'
  } finally {
    loadingEpisodes.value = false
  }
}

function ensureRtcClient(): WebRtcPreviewClient {
  if (rtcClient) return rtcClient
  rtcClient = new WebRtcPreviewClient(props.ws, props.token, {
    onStream(stream) {
      fallbackFrameUrl.value = ''
      const el = videoRef.value
      if (el) {
        if (el.srcObject !== stream) {
          el.srcObject = stream
        }
        el.play().catch(() => {
          // 若移动端禁止有声自动播，先静音起播并同步静音图标，待用户轻点即可开声
          videoMuted.value = true
          el.muted = true
          el.play().catch(() => {})
        })
      }
    },
    onFrame(dataUrl) {
      fallbackFrameUrl.value = dataUrl
    },
    onConnState(st) {
      rtcState.value = st
      if (st === 'connected') {
        if (videoRef.value && videoRef.value.paused && !fallbackFrameUrl.value) {
          videoRef.value.play().catch(() => {})
        }
        if (playbackRate.value !== 1) {
          rtcClient?.sendControl('set_rate', playbackRate.value)
        }
      }
    },
    onPlaybackState(st) {
      playback.value = st
      if (switchingEpisode.value) {
        const elapsed = Date.now() - switchStartedAt
        const durChanged =
          switchPrevDuration > 0 &&
          st.duration > 0 &&
          Math.abs(st.duration - switchPrevDuration) > 0.25
        if (elapsed >= 1200 && (durChanged || (!st.paused && st.currentTime < 3 && st.readyState >= 2))) {
          finishEpisodeSwitching()
        }
      }
      handlePlaybackEndedCheck(st)
    },
    onEpisodeSwitched(info) {
      finishEpisodeSwitching()
      if (!info.ok) {
        emit('toast', `切换第 ${info.episode_order || activeEpisode.value} 集失败，请重试`)
      }
    },
    onAutoMuted(muted) {
      if (muted && !videoMuted.value) {
        videoMuted.value = true
        emit('toast', '浏览器限制自动出声，点一下播放或喇叭按钮即可开声')
      }
    },
    onError(msg) {
      emit('toast', msg)
    },
  })
  return rtcClient
}

async function startEpisodePreview(epOrder: number) {
  if (startingPreview.value) return
  if (!props.desktopOnline) {
    emit('toast', '电脑端未在线，无法启动试看')
    return
  }
  startingPreview.value = true
  activeEpisode.value = epOrder
  previewOpen.value = true
  endedNotice.value = ''
  lastEndedHandledEp = null
  autoAdvanceLockUntil = Date.now() + 4500
  fallbackFrameUrl.value = ''
  rtcState.value = 'connecting'
  videoMuted.value = false
  userMuted.value = false
  await nextTick()
  if (videoRef.value) {
    videoRef.value.muted = false
  }
  const client = ensureRtcClient()
  client.attachVideoElement(videoRef.value)
  try {
    await client.start(props.drama.book_id, epOrder, quality.value)
  } catch (err: any) {
    rtcState.value = 'failed'
    emit('toast', err?.message || '启动试看失败')
  } finally {
    startingPreview.value = false
  }
}

function onEpisodeGridClick(epOrder: number) {
  if (previewOpen.value && rtcClient && rtcState.value === 'connected') {
    switchEpisode(epOrder)
  } else {
    startEpisodePreview(epOrder)
  }
}

let lastSwitchAt = 0

function finishEpisodeSwitching() {
  switchingEpisode.value = false
  if (switchTimeoutTimer !== null) {
    clearTimeout(switchTimeoutTimer)
    switchTimeoutTimer = null
  }
}

function switchEpisode(epOrder: number, force = false) {
  if (!playableEpisodes.value.some((ep) => ep.order === epOrder)) return
  if (switchingEpisode.value && !force) return
  if (!force) {
    restoreAudioOnUserGesture()
  }
  const now = Date.now()
  if (!force && now - lastSwitchAt < 1000) return
  lastSwitchAt = now
  endedNotice.value = ''
  lastEndedHandledEp = null
  autoAdvanceLockUntil = now + 4500
  activeEpisode.value = epOrder
  if (rtcClient && rtcState.value === 'connected') {
    switchingEpisode.value = true
    switchStartedAt = now
    switchPrevDuration = Number(playback.value.duration || 0)
    if (switchTimeoutTimer !== null) clearTimeout(switchTimeoutTimer)
    switchTimeoutTimer = window.setTimeout(() => {
      finishEpisodeSwitching()
    }, 12000)
    rtcClient.sendControl('switch_episode', epOrder)
  } else {
    finishEpisodeSwitching()
    startEpisodePreview(epOrder)
  }
}

function handlePlaybackEndedCheck(st: PlaybackState) {
  const dur = Number(st.duration || 0)
  const cur = Number(st.currentTime || 0)
  const nearEnd = dur > 2 && cur >= dur - 0.45 && !!st.paused
  const isEnded = !!st.ended || nearEnd

  if (!isEnded) {
    // 播放中或用户回拖进度条后，清除已播完状态
    if (dur > 2 && cur < dur - 2) {
      if (lastEndedHandledEp === activeEpisode.value) {
        lastEndedHandledEp = null
      }
      if (endedNotice.value) {
        endedNotice.value = ''
      }
    }
    return
  }

  if (isDraggingSeek.value || startingPreview.value || rtcState.value !== 'connected') {
    return
  }
  const now = Date.now()
  if (now < autoAdvanceLockUntil || lastEndedHandledEp === activeEpisode.value) {
    return
  }
  lastEndedHandledEp = activeEpisode.value

  const nextEp = nextPlayableEp.value
  if (nextEp) {
    emit('toast', `第 ${activeEpisode.value} 集已播完，自动播放第 ${nextEp.order} 集`)
    switchEpisode(nextEp.order, true)
    return
  }

  // 没有下一集可播放（已到最后一集，或后续集数在常读侧已上锁不可试看）
  const totalAmount = Number(props.drama.episode_amount || 0)
  const hasLockedAfter = totalAmount > activeEpisode.value
  const msg = hasLockedAfter
    ? `已播完最后一集可试看剧集（第 ${activeEpisode.value} 集），后续集数暂未解锁`
    : `已播完全部可试看剧集（共 ${playableEpisodes.value.length} 集）`
  endedNotice.value = msg
  if (isFullscreen.value) {
    fsHudVisible.value = true
  }
  emit('toast', msg)
}

function restoreAudioOnUserGesture() {
  const el = videoRef.value
  if (!el || fallbackFrameUrl.value) return
  if (!userMuted.value) {
    if (el.muted || videoMuted.value) {
      el.muted = false
      videoMuted.value = false
    }
    el.volume = 1
  }
  if (el.paused) {
    el.play().catch(() => {})
  }
}

function replayCurrentEpisode() {
  if (!rtcClient) return
  restoreAudioOnUserGesture()
  endedNotice.value = ''
  lastEndedHandledEp = null
  autoAdvanceLockUntil = Date.now() + 2500
  rtcClient.sendControl('seek', 0)
  rtcClient.sendControl('play')
}

function togglePlay() {
  if (!rtcClient) return
  restoreAudioOnUserGesture()
  const dur = Number(playback.value.duration || 0)
  const cur = Number(playback.value.currentTime || 0)
  const atEnd = !!playback.value.ended || (dur > 2 && cur >= dur - 0.45)
  if (atEnd) {
    replayCurrentEpisode()
    return
  }
  const nextAction = playback.value.paused ? 'play' : 'pause'
  if (nextAction === 'play') {
    endedNotice.value = ''
  }
  rtcClient.sendControl(nextAction)
}

function toggleMute() {
  videoMuted.value = !videoMuted.value
  userMuted.value = videoMuted.value
  if (videoRef.value) {
    videoRef.value.muted = videoMuted.value
    if (!videoMuted.value) {
      videoRef.value.volume = 1
      videoRef.value.play().catch(() => {})
    }
  }
}

function onSeekInput(ev: Event) {
  isDraggingSeek.value = true
  seekPreviewTime.value = Number((ev.target as HTMLInputElement).value || 0)
}

function onSeekCommit(ev: Event) {
  restoreAudioOnUserGesture()
  const raw = Number((ev.target as HTMLInputElement).value || 0)
  const dur = Number(playback.value.duration || 0)
  const clamped = dur > 1 ? Math.max(0, Math.min(raw, dur - 0.5)) : Math.max(0, raw)
  isDraggingSeek.value = false
  seekPreviewTime.value = clamped
  if (dur > 2 && clamped < dur - 1.5) {
    endedNotice.value = ''
    lastEndedHandledEp = null
  }
  finishEpisodeSwitching()
  if (seekTimer !== null) clearTimeout(seekTimer)
  seekTimer = window.setTimeout(() => {
    seekTimer = null
    rtcClient?.sendControl('seek', clamped)
    restoreAudioOnUserGesture()
  }, 120)
}

function formatRate(rate: number): string {
  return Number.isInteger(rate) ? `${rate}.0x` : `${rate}x`
}

function toggleRateMenu() {
  rateMenuOpen.value = !rateMenuOpen.value
}

function selectPlaybackRate(rate: number) {
  playbackRate.value = rate
  rateMenuOpen.value = false
  rtcClient?.sendControl('set_rate', rate)
}

function onDocumentClick() {
  if (rateMenuOpen.value) {
    rateMenuOpen.value = false
  }
}

function toggleFullscreen() {
  rateMenuOpen.value = false
  isFullscreen.value = !isFullscreen.value
  fsHudVisible.value = true
  try {
    document.body.style.overflow = isFullscreen.value ? 'hidden' : ''
  } catch {
    // ignore
  }
  if (videoRef.value && videoRef.value.paused && !playback.value.paused && !fallbackFrameUrl.value) {
    videoRef.value.play().catch(() => {})
  }
}

function onVideoAreaTap() {
  restoreAudioOnUserGesture()
  if (rateMenuOpen.value) {
    rateMenuOpen.value = false
    return
  }
  if (isFullscreen.value) {
    fsHudVisible.value = !fsHudVisible.value
  }
}

function toggleQuality() {
  rateMenuOpen.value = false
  quality.value = quality.value === 'sd' ? 'hd' : 'sd'
  if (previewOpen.value) {
    if (rtcClient && rtcState.value === 'connected') {
      // 在当前连接上实时调整编码码率与分辨率，不重建推流，避免切画质黑屏或声音中断
      rtcClient.sendControl('set_quality', quality.value)
    } else {
      startEpisodePreview(activeEpisode.value)
    }
  }
}

function stopPreview() {
  finishEpisodeSwitching()
  rateMenuOpen.value = false
  endedNotice.value = ''
  lastEndedHandledEp = null
  autoAdvanceLockUntil = 0
  if (isFullscreen.value) {
    isFullscreen.value = false
    fsHudVisible.value = true
    try {
      document.body.style.overflow = ''
    } catch {
      // ignore
    }
  }
  playbackRate.value = 1
  rtcClient?.stop()
  previewOpen.value = false
  fallbackFrameUrl.value = ''
  if (videoRef.value) {
    videoRef.value.srcObject = null
    videoRef.value.removeAttribute('src')
  }
}

function handleRtcSignal(msg: any) {
  rtcClient?.handleSignal(msg)
}

async function submitClip() {
  if (submittingClip.value) return
  const start = Math.max(1, Math.min(15, Number(fromEp.value || 1)))
  const end = Math.max(start, Math.min(15, Number(toEp.value || 15)))
  submittingClip.value = true
  try {
    // 停止试看释放电脑资源
    if (previewOpen.value) stopPreview()
    await props.ws.request('cmd.start_clip', {
      book_id: props.drama.book_id,
      book_name: props.drama.series_name,
      from_ep: start,
      to_ep: end,
      episode_amount: props.drama.episode_amount || episodes.value.length,
      auto_clip: true,
    })
    emit('toast', `已下发《${props.drama.series_name}》至电脑自动剪辑`)
    emit('clipStarted', props.drama.series_name)
  } catch (err: any) {
    emit('toast', err?.message || '下发自动剪辑失败')
  } finally {
    submittingClip.value = false
  }
}

function handleClose() {
  if (previewOpen.value) stopPreview()
  emit('close')
}

defineExpose({ handleRtcSignal })

onMounted(() => {
  loadEpisodes()
  document.addEventListener('click', onDocumentClick)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocumentClick)
  if (isFullscreen.value) {
    try {
      document.body.style.overflow = ''
    } catch {
      // ignore
    }
  }
  finishEpisodeSwitching()
  if (seekTimer !== null) clearTimeout(seekTimer)
  if (previewOpen.value) {
    rtcClient?.stop()
  }
})
</script>

<style scoped>
.detail-overlay {
  position: fixed;
  inset: 0;
  z-index: 50;
  background: var(--bg);
  display: flex;
  flex-direction: column;
  max-width: 560px;
  margin: 0 auto;
}

.detail-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: calc(10px + env(safe-area-inset-top)) 14px 10px;
  border-bottom: 1px solid var(--border);
  background: rgba(11, 17, 32, 0.94);
}

.detail-title {
  flex: 1;
  text-align: center;
  font-size: 15px;
  font-weight: 700;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.detail-scroll {
  flex: 1;
  overflow-y: auto;
  padding: 12px 14px 16px;
}

.detail-overlay.is-player-fs {
  max-width: none;
  width: 100%;
  height: 100%;
  z-index: 999;
  overflow: hidden;
  background: #000;
}

.detail-overlay.is-player-fs .detail-header,
.detail-overlay.is-player-fs .clip-footer {
  display: none;
}

.detail-overlay.is-player-fs .detail-scroll {
  overflow: hidden;
  padding: 0;
}

.player-card {
  position: relative;
  background: #020617;
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 10px;
  margin-bottom: 12px;
}

.rate-dropdown {
  position: relative;
}

.rate-btn {
  min-width: 54px;
  padding: 6px 8px;
  gap: 3px;
  font-variant-numeric: tabular-nums;
}

.rate-btn.rate-active {
  border-color: rgba(56, 189, 248, 0.55);
  background: rgba(56, 189, 248, 0.2);
  color: var(--accent);
}

.rate-caret {
  transition: transform 0.16s ease;
  opacity: 0.85;
}

.rate-caret.open {
  transform: rotate(180deg);
}

.rate-menu {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  min-width: 86px;
  padding: 4px;
  border-radius: 10px;
  border: 1px solid rgba(148, 163, 184, 0.24);
  background: rgba(15, 23, 42, 0.96);
  backdrop-filter: blur(12px);
  box-shadow: 0 12px 28px rgba(0, 0, 0, 0.55);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.rate-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  border: none;
  border-radius: 7px;
  padding: 7px 10px;
  background: transparent;
  color: var(--text);
  font-size: 13px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
  text-align: left;
}

.rate-option:active {
  background: rgba(148, 163, 184, 0.16);
}

.rate-option.active {
  background: rgba(56, 189, 248, 0.2);
  color: var(--accent);
}

.rate-check {
  font-size: 12px;
  font-weight: 700;
}

.player-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.player-top-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.player-badge {
  font-size: 12px;
  color: #bae6fd;
  font-weight: 600;
}

.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  padding: 0;
  border-radius: 9px;
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text);
  cursor: pointer;
  flex-shrink: 0;
}

.icon-btn-primary {
  border-color: rgba(56, 189, 248, 0.45);
  background: rgba(56, 189, 248, 0.16);
  color: var(--accent);
}

.icon-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.video-wrap {
  position: relative;
  width: 100%;
  max-height: 46vh;
  background: #000;
  border-radius: 10px;
  overflow: hidden;
  display: flex;
  justify-content: center;
}

.preview-video {
  width: 100%;
  max-height: 46vh;
  object-fit: contain;
  background: #000;
}

.video-mask {
  position: absolute;
  inset: 0;
  z-index: 10;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  background: rgba(2, 6, 23, 0.72);
  color: #e2e8f0;
  font-size: 13px;
  padding: 16px;
  text-align: center;
}

.ended-mask {
  flex-direction: column;
  gap: 12px;
  z-index: 10;
  background: rgba(2, 6, 23, 0.78);
}

.ended-title {
  font-size: 13px;
  line-height: 1.5;
  max-width: 280px;
  color: #f1f5f9;
}

.ctrl-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
}

.seek-slider {
  flex: 1;
  min-width: 0;
  accent-color: var(--accent);
}

.time-label {
  font-size: 11px;
  color: var(--muted);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.ep-nav-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid rgba(148, 163, 184, 0.14);
}

.ep-nav-btn {
  width: 44px;
  height: 30px;
}

.ep-nav-label {
  font-size: 12px;
  color: var(--muted);
  font-weight: 600;
}

.info-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 12px;
  margin-bottom: 12px;
}

.info-top {
  display: flex;
  gap: 12px;
}

.full-abstract {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  font-size: 13px;
  line-height: 1.6;
  color: #cbd5e1;
}

.ep-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.ep-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 8px;
  margin-top: 10px;
}

.ep-btn {
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text);
  border-radius: 9px;
  padding: 9px 4px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.ep-btn.active {
  border-color: var(--accent);
  background: rgba(56, 189, 248, 0.2);
  color: var(--accent);
}

.ep-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.clip-footer {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px calc(10px + env(safe-area-inset-bottom));
  border-top: 1px solid var(--border);
  background: rgba(15, 23, 42, 0.96);
}

.range-box {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
}

.range-input {
  width: 44px;
  text-align: center;
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--text);
  border-radius: 8px;
  padding: 6px 2px;
  font-size: 13px;
}

/* 全屏规则置于样式末尾，确保彻底覆盖常规 .video-wrap / .preview-video 的尺寸限制，
   且不依赖易在移动端 WebRTC <video> 上触发左上角偏移 Bug 的元素级 requestFullscreen() */
.player-card.is-fullscreen {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 999;
  width: 100%;
  height: 100%;
  max-width: none;
  max-height: none;
  margin: 0;
  padding: 0;
  border: none;
  border-radius: 0;
  background: #000;
  overflow: hidden;
}

.player-card.is-fullscreen .player-top {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  z-index: 20;
  margin: 0;
  padding: calc(10px + env(safe-area-inset-top)) 14px 14px;
  background: linear-gradient(180deg, rgba(2, 6, 23, 0.88), rgba(2, 6, 23, 0));
  transition: opacity 0.2s ease;
}

.player-card.is-fullscreen .video-wrap {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  width: 100%;
  height: 100%;
  max-width: none;
  max-height: none;
  border-radius: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: #000;
}

.player-card.is-fullscreen .preview-video {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  max-width: none;
  max-height: none;
  object-fit: contain;
  object-position: center center;
  background: #000;
}

.player-card.is-fullscreen .player-controls-panel {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 20;
  padding: 16px 14px calc(14px + env(safe-area-inset-bottom));
  background: linear-gradient(0deg, rgba(2, 6, 23, 0.92), rgba(2, 6, 23, 0));
  transition: opacity 0.2s ease;
}

.player-card.is-fullscreen .ctrl-bar {
  margin-top: 0;
}

.player-card.is-fullscreen.hud-hidden .player-top,
.player-card.is-fullscreen.hud-hidden .player-controls-panel {
  opacity: 0;
  pointer-events: none;
}
</style>
