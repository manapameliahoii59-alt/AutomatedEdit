<template>
  <div class="detail-overlay">
    <div class="detail-header">
      <button class="btn btn-sm" @click="handleClose">← 返回</button>
      <div class="detail-title">{{ drama.series_name }}</div>
      <div style="width: 56px"></div>
    </div>

    <div class="detail-scroll">
      <!-- V1.1 WebRTC P2P 实时试看播放器 -->
      <div v-if="previewOpen" class="player-card">
        <div class="player-top">
          <span class="player-badge">
            第 {{ activeEpisode }} 集 · {{ rtcStatusText }}
          </span>
          <div style="display: flex; gap: 6px">
            <button class="btn btn-sm" :disabled="startingPreview" @click="toggleQuality">
              {{ quality === 'hd' ? '高清' : '省流' }}
            </button>
            <button class="btn btn-sm" @click="stopPreview">关闭试看</button>
          </div>
        </div>

        <div class="video-wrap">
          <video
            ref="videoRef"
            class="preview-video"
            playsinline
            webkit-playsinline
            autoplay
            :muted="videoMuted"
          ></video>
          <div v-if="rtcState === 'connecting'" class="video-mask">
            正在通过 P2P 连接电脑官播第 {{ activeEpisode }} 集…
          </div>
        </div>

        <div class="ctrl-bar">
          <button class="btn btn-sm" @click="togglePlay">
            {{ playback.paused ? '▶ 播放' : '⏸ 暂停' }}
          </button>
          <button class="btn btn-sm" @click="toggleMute">
            {{ videoMuted ? '🔇 开声' : '🔊 静音' }}
          </button>
          <input
            type="range"
            class="seek-slider"
            :min="0"
            :max="Math.max(1, Math.floor(playback.duration || 60))"
            :value="Math.floor(playback.currentTime || 0)"
            @change="onSeek"
          />
          <span class="time-label">
            {{ fmtTime(playback.currentTime) }}/{{ fmtTime(playback.duration) }}
          </span>
        </div>

        <div class="ep-nav-row">
          <button
            class="btn btn-sm"
            :disabled="startingPreview || activeEpisode <= 1"
            @click="switchEpisode(activeEpisode - 1)"
          >
            上一集
          </button>
          <button
            class="btn btn-sm"
            :disabled="startingPreview || activeEpisode >= totalEpisodes"
            @click="switchEpisode(activeEpisode + 1)"
          >
            下一集
          </button>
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

      <!-- 选集列表（点击即可 WebRTC P2P 试看具体内容） -->
      <div class="card-panel">
        <div class="ep-header">
          <div style="font-weight: 700; font-size: 14px">
            剧集试看（点任意集数 P2P 看内容）
          </div>
          <span class="muted" style="font-size: 12px">
            {{ loadingEpisodes ? '加载中…' : `共 ${episodes.length} 集` }}
          </span>
        </div>

        <div v-if="episodesError" class="muted" style="color: #fca5a5; margin-top: 8px">
          {{ episodesError }}
        </div>
        <div v-else class="ep-grid">
          <button
            v-for="ep in episodes"
            :key="ep.item_id || ep.order"
            class="ep-btn"
            :class="{ active: previewOpen && activeEpisode === ep.order }"
            :disabled="startingPreview"
            @click="startEpisodePreview(ep.order)"
          >
            {{ startingPreview && activeEpisode === ep.order ? '连接中…' : `第${ep.order}集` }}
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
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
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

const previewOpen = ref(false)
const activeEpisode = ref(1)
const quality = ref<'sd' | 'hd'>('sd')
const rtcState = ref('idle')
const videoMuted = ref(false)
const videoRef = ref<HTMLVideoElement | null>(null)
const playback = ref<PlaybackState>({
  paused: false,
  currentTime: 0,
  duration: 0,
  width: 0,
  height: 0,
  readyState: 0,
})

const totalEpisodes = computed(() =>
  Math.max(episodes.value.length, props.drama.episode_amount || 1),
)

const rtcStatusText = computed(() => {
  switch (rtcState.value) {
    case 'connecting':
      return '正在建连…'
    case 'connected':
      return 'P2P 播放中'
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
    const res = await props.ws.request<{ episodes: EpisodeItem[] }>('cmd.get_episodes', {
      book_id: props.drama.book_id,
      page_size: 100,
    })
    episodes.value = res?.episodes || []
    if (episodes.value.length > 0) {
      toEp.value = Math.min(15, episodes.value.length)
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
      const el = videoRef.value
      if (el) {
        el.srcObject = stream
        el.play().catch(() => {
          // iOS 若禁止有声自动播，先静音起播再提示用户点开声
          videoMuted.value = true
          el.muted = true
          el.play().catch(() => {})
        })
      }
    },
    onConnState(st) {
      rtcState.value = st
    },
    onPlaybackState(st) {
      playback.value = st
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
  rtcState.value = 'connecting'
  videoMuted.value = false
  const client = ensureRtcClient()
  try {
    await client.start(props.drama.book_id, epOrder, quality.value)
  } catch (err: any) {
    rtcState.value = 'failed'
    emit('toast', err?.message || '启动试看失败')
  } finally {
    startingPreview.value = false
  }
}

function switchEpisode(epOrder: number) {
  if (epOrder < 1 || epOrder > totalEpisodes.value) return
  activeEpisode.value = epOrder
  if (rtcClient && rtcState.value === 'connected') {
    rtcClient.sendControl('switch_episode', epOrder)
  } else {
    startEpisodePreview(epOrder)
  }
}

function togglePlay() {
  if (!rtcClient) return
  rtcClient.sendControl(playback.value.paused ? 'play' : 'pause')
}

function toggleMute() {
  videoMuted.value = !videoMuted.value
  if (videoRef.value) {
    videoRef.value.muted = videoMuted.value
    if (!videoMuted.value) {
      videoRef.value.play().catch(() => {})
    }
  }
}

function onSeek(ev: Event) {
  const val = Number((ev.target as HTMLInputElement).value || 0)
  rtcClient?.sendControl('seek', val)
}

function toggleQuality() {
  quality.value = quality.value === 'sd' ? 'hd' : 'sd'
  if (previewOpen.value) {
    startEpisodePreview(activeEpisode.value)
  }
}

function stopPreview() {
  rtcClient?.stop()
  previewOpen.value = false
  if (videoRef.value) {
    videoRef.value.srcObject = null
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
})

onBeforeUnmount(() => {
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

.player-card {
  background: #020617;
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 10px;
  margin-bottom: 12px;
}

.player-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.player-badge {
  font-size: 12px;
  color: #bae6fd;
  font-weight: 600;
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
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(2, 6, 23, 0.72);
  color: #e2e8f0;
  font-size: 13px;
  padding: 16px;
  text-align: center;
}

.ctrl-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
}

.seek-slider {
  flex: 1;
  accent-color: var(--accent);
}

.time-label {
  font-size: 11px;
  color: var(--muted);
  white-space: nowrap;
}

.ep-nav-row {
  display: flex;
  justify-content: space-between;
  margin-top: 8px;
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
</style>
