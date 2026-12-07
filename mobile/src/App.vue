<template>
  <div class="app-shell">
    <div v-if="toastText" class="toast">{{ toastText }}</div>

    <!-- 未登录：支持账号密码直登（默认）或 6 位配对码/扫码 -->
    <div v-if="!session" class="pair-box">
      <div style="text-align: center">
        <div style="font-size: 20px; font-weight: 700">剪辑助手 · 手机遥控</div>
        <div class="muted" style="margin-top: 6px">
          {{
            authMode === 'password'
              ? '使用与电脑端相同的账号密码登录（支持 1 台电脑 + 1 台手机同时在线）'
              : '请在电脑端点击左侧「手机遥控」，扫码或输入 6 位配对码绑定本机'
          }}
        </div>
      </div>

      <div class="auth-tabs">
        <button
          class="auth-tab"
          :class="{ active: authMode === 'password' }"
          @click="authMode = 'password'; pairError = ''"
        >
          账号密码登录
        </button>
        <button
          class="auth-tab"
          :class="{ active: authMode === 'code' }"
          @click="authMode = 'code'; pairError = ''"
        >
          6 位配对码
        </button>
      </div>

      <template v-if="authMode === 'password'">
        <input
          v-model="loginUsername"
          class="input"
          autocomplete="username"
          placeholder="请输入账号（与电脑端一致）"
        />
        <input
          v-model="loginPassword"
          type="password"
          class="input"
          autocomplete="current-password"
          placeholder="请输入密码"
          @keyup.enter="submitPasswordLogin"
        />
        <button
          class="btn btn-primary"
          :disabled="pairing || !loginUsername.trim() || !loginPassword.trim()"
          @click="submitPasswordLogin"
        >
          <span v-if="pairing" class="btn-spinner"></span>
          {{ pairing ? '正在登录…' : '登录并连接电脑' }}
        </button>
      </template>

      <template v-else>
        <input
          v-model="pairCodeInput"
          class="input pair-code-input"
          maxlength="6"
          inputmode="numeric"
          placeholder="000000"
          @keyup.enter="submitPairCode"
        />
        <button
          class="btn btn-primary"
          :disabled="pairing || pairCodeInput.trim().length < 4"
          @click="submitPairCode"
        >
          <span v-if="pairing" class="btn-spinner"></span>
          {{ pairing ? '正在配对…' : '立即绑定电脑' }}
        </button>
      </template>

      <div v-if="pairError" class="muted" style="color: #fca5a5; text-align: center">
        {{ pairError }}
      </div>
    </div>

    <!-- 已配对主界面 -->
    <template v-else>
      <div class="top-bar">
        <div class="status-row">
          <div class="brand">剪辑助手</div>
          <div class="pill" :class="desktopStatus.online ? 'online' : 'offline'">
            <span class="dot"></span>
            <span v-if="!wsConnected">重连服务器…</span>
            <span v-else-if="desktopStatus.online">
              {{ desktopStatus.machine_name || '电脑在线' }}
              <template v-if="desktopStatus.status?.changdu_logged_in === false"> · 常读未登录</template>
            </span>
            <span v-else>电脑未在线</span>
          </div>
        </div>

        <div v-if="activeTab === 'discover'" class="search-row">
          <input
            v-model="searchKeyword"
            class="input"
            placeholder="输入剧名搜索常读短剧…"
            @keyup.enter="runSearch(true)"
          />
          <button class="btn btn-primary" :disabled="loadingDramas" @click="runSearch(true)">
            <span v-if="loadingDramas" class="btn-spinner"></span>
            {{ loadingDramas ? '搜索中…' : '搜索' }}
          </button>
          <button v-if="searchKeyword" class="btn" :disabled="loadingDramas" @click="clearSearch">
            清空
          </button>
        </div>
      </div>

      <!-- Tab 1: 找剧选剧 -->
      <div v-if="activeTab === 'discover'" class="content">
        <div
          v-if="desktopStatus.online && hasRunningTask"
          class="card-panel running-banner"
        >
          <div class="running-banner-row">
            <div style="min-width: 0; flex: 1">
              <div style="font-weight: 700; color: #bae6fd; font-size: 13px">
                ⚙️ 电脑端正在运行任务
              </div>
              <div class="muted" style="margin-top: 3px; font-size: 12px">
                {{ runningTaskSummary }}
              </div>
            </div>
            <div style="display: flex; gap: 6px; flex-shrink: 0">
              <button class="btn btn-sm" @click="switchToTasks">查看进度</button>
              <button
                class="btn btn-sm btn-danger"
                :disabled="cancellingTasks"
                @click="cancelAllTasks"
              >
                <span v-if="cancellingTasks" class="btn-spinner"></span>
                {{ cancellingTasks ? '终止中…' : '终止任务' }}
              </button>
            </div>
          </div>
        </div>

        <div
          v-if="desktopStatus.online && desktopStatus.status?.changdu_logged_in === false"
          class="card-panel"
          style="border-color: rgba(245, 158, 11, 0.4)"
        >
          <div style="font-weight: 700; color: #fde68a">电脑端常读登录已失效</div>
          <div class="muted" style="margin-top: 4px">
            请在电脑端「视频下载」页重新登录常读平台，登录后点击下方刷新即可。
          </div>
          <button
            class="btn btn-sm"
            style="margin-top: 8px"
            :disabled="checkingAuth"
            @click="checkChangduAuth"
          >
            <span v-if="checkingAuth" class="btn-spinner"></span>
            {{ checkingAuth ? '检查中…' : '重新检查常读状态' }}
          </button>
        </div>

        <div v-if="dramaError" class="card-panel" style="color: #fca5a5">
          {{ dramaError }}
        </div>

        <div v-if="loadingDramas && dramas.length === 0" class="empty-box">
          正在通过电脑拉取常读短剧…
        </div>
        <div v-else-if="!loadingDramas && dramas.length === 0" class="empty-box">
          {{ desktopStatus.online ? '暂无匹配短剧，请换个剧名试试' : '等待电脑端上线后即可找剧' }}
        </div>

        <div v-else class="drama-list">
          <div
            v-for="item in dramas"
            :key="item.book_id"
            class="drama-card"
            @click="selectedDrama = item"
          >
            <img
              v-if="item.thumb_url"
              :src="item.thumb_url"
              referrerpolicy="no-referrer"
              loading="lazy"
              class="cover"
              alt=""
            />
            <div class="drama-body">
              <div class="drama-title">{{ item.series_name }}</div>
              <div class="tags">
                <span v-if="item.category_text" class="tag">{{ item.category_text }}</span>
                <span class="tag gray">{{ item.episode_amount }}集</span>
                <span v-if="item.platform_introduce_time" class="tag gray">
                  {{ item.platform_introduce_time.slice(5, 16) }}
                </span>
              </div>
              <div class="abstract">{{ item.abstract || '点击查看剧集并试看内容' }}</div>
            </div>
          </div>

          <button
            v-if="dramas.length < dramaTotal"
            class="btn"
            style="width: 100%"
            :disabled="loadingDramas"
            @click="loadMoreDramas"
          >
            <span v-if="loadingDramas" class="btn-spinner"></span>
            {{ loadingDramas ? '加载中…' : `加载更多（已显示 ${dramas.length}/${dramaTotal}）` }}
          </button>
        </div>
      </div>

      <!-- Tab 2: 剪辑任务看板 -->
      <div v-else class="content">
        <div class="card-panel">
          <div style="display: flex; justify-content: space-between; align-items: center">
            <div>
              <div style="font-weight: 700">
                账号：{{ session.username }} · {{ desktopStatus.machine_name || session.machine_name }}
              </div>
              <div class="muted" style="margin-top: 3px">
                电脑状态：{{ desktopStatus.online ? '在线' : '离线' }} · 常读：{{
                  desktopStatus.status?.changdu_logged_in ? '已登录' : '未登录/未知'
                }}
              </div>
            </div>
            <button class="btn btn-sm" :disabled="refreshingTasks" @click="refreshTasks">
              <span v-if="refreshingTasks" class="btn-spinner"></span>
              {{ refreshingTasks ? '刷新中…' : '刷新' }}
            </button>
          </div>
          <div style="display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap">
            <button class="btn btn-sm" :disabled="checkingAuth" @click="checkChangduAuth">
              <span v-if="checkingAuth" class="btn-spinner"></span>
              {{ checkingAuth ? '检查中…' : '检查常读登录' }}
            </button>
            <button
              v-if="hasRunningTask"
              class="btn btn-sm btn-danger"
              :disabled="cancellingTasks"
              @click="cancelAllTasks"
            >
              <span v-if="cancellingTasks" class="btn-spinner"></span>
              {{ cancellingTasks ? '终止中…' : '终止当前任务' }}
            </button>
            <button class="btn btn-sm btn-danger" @click="unbindSession">退出配对</button>
          </div>
        </div>

        <div v-if="tasks.length === 0 && hasRunningTask" class="card-panel running-banner">
          <div style="font-weight: 700; color: #bae6fd">电脑端正在执行任务</div>
          <div class="muted" style="margin-top: 4px">
            {{ runningTaskSummary }}，可点击上方「终止当前任务」停止后再由手机端下发操作。
          </div>
        </div>
        <div v-else-if="tasks.length === 0" class="empty-box">
          暂无剪辑任务。去「找剧选剧」挑一部合适的短剧下发给电脑吧。
        </div>

        <div v-for="t in tasks" :key="t.task_id" class="card-panel">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
            <div style="font-weight: 700; font-size: 15px">{{ t.name }}</div>
            <span
              class="tag"
              :style="
                t.failed
                  ? 'background: rgba(239,68,68,0.18); color: #fca5a5'
                  : t.done
                    ? 'background: rgba(34,197,94,0.18); color: #86efac'
                    : ''
              "
            >
              {{ stageLabel(t.stage) }}
            </span>
          </div>
          <div class="muted" style="margin-top: 6px">{{ t.status_text }}</div>
          <div v-if="t.from_ep && t.to_ep" class="muted" style="font-size: 12px; margin-top: 4px">
            集数范围：第 {{ t.from_ep }} ~ {{ t.to_ep }} 集
          </div>
        </div>

        <div v-if="logs.length > 0" class="card-panel">
          <div style="font-weight: 700; font-size: 13px; margin-bottom: 6px">电脑实时日志</div>
          <div class="log-box">
            <div v-for="(line, i) in logs" :key="i" class="log-line">{{ line }}</div>
          </div>
        </div>
      </div>

      <!-- 底部导航栏 -->
      <div class="bottom-nav">
        <div class="bottom-nav-inner">
          <button
            class="nav-item"
            :class="{ active: activeTab === 'discover' }"
            @click="activeTab = 'discover'"
          >
            🎬 找剧选剧
          </button>
          <button
            class="nav-item"
            :class="{ active: activeTab === 'tasks' }"
            @click="switchToTasks"
          >
            ⚙️ 剪辑任务
            <span v-if="hasRunningTask" class="badge">{{ activeTaskCount || 1 }}</span>
          </button>
        </div>
      </div>

      <!-- 剧目详情 + WebRTC P2P 试看弹窗 -->
      <DramaDetailModal
        v-if="selectedDrama && wsClient"
        ref="detailModalRef"
        :drama="selectedDrama"
        :ws="wsClient"
        :token="session.access_token"
        :desktop-online="desktopStatus.online"
        @close="selectedDrama = null"
        @toast="showToast"
        @clip-started="onClipStarted"
      />

      <!-- 电脑端剪辑完成同步弹框 -->
      <div v-if="batchFinishedSummary" class="batch-modal-mask" @click.self="batchFinishedSummary = null">
        <div class="batch-modal-card">
          <div class="batch-modal-header">
            <div style="font-size: 16px; font-weight: 700">
              {{
                batchFinishedSummary.is_cancelled
                  ? `⚠️ ${batchFinishedSummary.task_name}已取消`
                  : `🎉 ${batchFinishedSummary.task_name}完成`
              }}
            </div>
            <button
              class="batch-modal-close"
              aria-label="仅关闭手机弹框"
              @click="batchFinishedSummary = null"
            >
              ×
            </button>
          </div>

          <div class="muted" style="line-height: 1.5">
            共处理 {{ batchFinishedSummary.total_count }} 部剧 · 成功
            {{ batchFinishedSummary.success_count }} 部
            <template v-if="batchFinishedSummary.fail_count > 0">
              · 失败 {{ batchFinishedSummary.fail_count }} 部
            </template>
            · 总耗时 {{ formatElapsed(batchFinishedSummary.total_elapsed) }}
          </div>

          <div v-if="batchFinishedSummary.records.length > 0" class="batch-record-list">
            <div
              v-for="rec in batchFinishedSummary.records"
              :key="rec.project_id || rec.project_name"
              class="batch-record-item"
            >
              <div style="min-width: 0; flex: 1">
                <div class="batch-record-title">{{ rec.project_name }}</div>
                <div v-if="!rec.ok && rec.error_msg" class="batch-record-err">
                  {{ rec.error_msg }}
                </div>
                <div v-else class="muted" style="font-size: 12px">
                  <template v-if="rec.episode_count > 0">{{ rec.episode_count }} 集 · </template>
                  耗时 {{ formatElapsed(rec.total_time) }}
                </div>
              </div>
              <span
                class="tag"
                :style="
                  rec.ok
                    ? 'background: rgba(34,197,94,0.18); color: #86efac'
                    : 'background: rgba(239,68,68,0.18); color: #fca5a5'
                "
              >
                {{ rec.ok ? '✅ 完成' : batchFinishedSummary.is_cancelled ? '已取消' : '❌ 失败' }}
              </span>
            </div>
          </div>

          <div class="batch-modal-actions">
            <button
              class="btn btn-primary"
              style="width: 100%"
              :disabled="closingDesktopDialog"
              @click="confirmBatchFinished"
            >
              <span v-if="closingDesktopDialog" class="btn-spinner"></span>
              {{ closingDesktopDialog ? '正在同步关闭电脑弹框…' : '完成（同步关闭电脑弹框）' }}
            </button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  clearSession,
  exchangePairCode,
  loadSession,
  loginMobile,
  RemoteWsClient,
  saveSession,
} from './api/ws'
import DramaDetailModal from './components/DramaDetailModal.vue'
import type {
  BatchFinishedPayload,
  DesktopStatusPayload,
  DramaItem,
  PairedSession,
  TaskRecord,
} from './types'

const session = ref<PairedSession | null>(loadSession())
const authMode = ref<'password' | 'code'>('password')
const loginUsername = ref('')
const loginPassword = ref('')
const pairCodeInput = ref('')
const pairing = ref(false)
const pairError = ref('')

const wsConnected = ref(false)
const desktopStatus = ref<DesktopStatusPayload>({
  online: false,
  machine_id: '',
  machine_name: '',
  status: {},
})

const activeTab = ref<'discover' | 'tasks'>('discover')
const searchKeyword = ref('')
const dramas = ref<DramaItem[]>([])
const dramaTotal = ref(0)
const dramaPage = ref(0)
const loadingDramas = ref(false)
const dramaError = ref('')
const selectedDrama = ref<DramaItem | null>(null)
const detailModalRef = ref<InstanceType<typeof DramaDetailModal> | null>(null)

const tasks = ref<TaskRecord[]>([])
const logs = ref<string[]>([])
const checkingAuth = ref(false)
const refreshingTasks = ref(false)
const cancellingTasks = ref(false)
const batchFinishedSummary = ref<BatchFinishedPayload | null>(null)
const closingDesktopDialog = ref(false)
const toastText = ref('')
let toastTimer: number | null = null

const activeTaskCount = computed(
  () => tasks.value.filter((t) => !t.done && !t.failed).length,
)

const hasRunningTask = computed(
  () =>
    activeTaskCount.value > 0 ||
    !!desktopStatus.value.status?.busy_download ||
    !!desktopStatus.value.status?.busy_clip,
)

const runningTaskSummary = computed(() => {
  const active = tasks.value.filter((t) => !t.done && !t.failed)
  if (active.length > 0) {
    const first = active[0]
    const extra = active.length > 1 ? ` 等 ${active.length} 项` : ''
    return `${first.name}（${stageLabel(first.stage)}）${extra}`
  }
  const parts: string[] = []
  if (desktopStatus.value.status?.busy_download) parts.push('下载中')
  if (desktopStatus.value.status?.busy_clip) parts.push('剪辑中')
  return parts.length > 0 ? parts.join(' / ') : '任务执行中'
})

let wsClient: RemoteWsClient | null = null

function showToast(msg: string) {
  toastText.value = msg
  if (toastTimer !== null) clearTimeout(toastTimer)
  toastTimer = window.setTimeout(() => {
    toastText.value = ''
  }, 3000)
}

function stageLabel(stage: string): string {
  const map: Record<string, string> = {
    downloading: '下载中',
    download_done: '已下载',
    clip_queued: '剪辑排队',
    transcribing: '语音转写',
    planning: 'AI 策划',
    rendering: '渲染导出',
    clipping: '自动剪辑中',
    done: '已完成',
    failed: '失败',
  }
  return map[stage] || stage || '处理中'
}

function connectWs(sess: PairedSession) {
  wsClient?.disconnect()
  wsClient = new RemoteWsClient({
    onWsState(connected) {
      wsConnected.value = connected
    },
    onDesktopStatus(st) {
      const becameOnline = !desktopStatus.value.online && st.online
      desktopStatus.value = st
      if (becameOnline) {
        refreshTasks()
        if (dramas.value.length === 0) {
          loadDramaList(0, false)
        }
      }
    },
    onTasksSnapshot(nextTasks, nextLogs) {
      tasks.value = nextTasks
      if (nextLogs && nextLogs.length > 0) logs.value = nextLogs
    },
    onBatchFinished(summary) {
      batchFinishedSummary.value = summary
    },
    onBatchDialogClosed() {
      batchFinishedSummary.value = null
    },
    onRtcSignal(msg) {
      detailModalRef.value?.handleRtcSignal(msg)
    },
    onRevoked(reason) {
      showToast(reason)
      clearSession()
      session.value = null
      selectedDrama.value = null
      batchFinishedSummary.value = null
    },
  })
  wsClient.connect(sess.access_token)
}

async function submitPasswordLogin() {
  const u = loginUsername.value.trim()
  const p = loginPassword.value.trim()
  if (!u || !p) return
  pairing.value = true
  pairError.value = ''
  try {
    const sess = await loginMobile(u, p)
    saveSession(sess)
    session.value = sess
    loginPassword.value = ''
    showToast(`登录成功：${sess.username}`)
    connectWs(sess)
  } catch (err: any) {
    pairError.value = err?.message || '登录失败'
  } finally {
    pairing.value = false
  }
}

async function submitPairCode() {
  const code = pairCodeInput.value.trim()
  if (!code) return
  pairing.value = true
  pairError.value = ''
  try {
    const sess = await exchangePairCode(code)
    saveSession(sess)
    session.value = sess
    pairCodeInput.value = ''
    showToast(`已绑定：${sess.machine_name}`)
    // 清理 URL 中的一次性 code 参数
    if (location.search.includes('code=')) {
      history.replaceState(null, '', '/m/')
    }
    connectWs(sess)
  } catch (err: any) {
    pairError.value = err?.message || '配对失败'
  } finally {
    pairing.value = false
  }
}

let lastQueryAt = 0
const MIN_QUERY_GAP_MS = 1000

async function loadDramaList(page = 0, append = false) {
  if (!wsClient || !desktopStatus.value.online || loadingDramas.value) return
  const now = Date.now()
  if (now - lastQueryAt < MIN_QUERY_GAP_MS) {
    showToast('操作太快啦，请稍等 1 秒再试')
    return
  }
  lastQueryAt = now
  loadingDramas.value = true
  dramaError.value = ''
  try {
    const kw = searchKeyword.value.trim()
    const res = kw
      ? await wsClient.request('cmd.search_drama', { keyword: kw, page, page_size: 15 })
      : await wsClient.request('cmd.list_dramas', { page, page_size: 15 })
    const items = (res?.items || []) as DramaItem[]
    dramas.value = append ? [...dramas.value, ...items] : items
    dramaTotal.value = Number(res?.total || dramas.value.length)
    dramaPage.value = page
  } catch (err: any) {
    dramaError.value = err?.message || '获取短剧列表失败'
  } finally {
    loadingDramas.value = false
  }
}

function runSearch(reset = true) {
  loadDramaList(reset ? 0 : dramaPage.value, !reset)
}

function clearSearch() {
  searchKeyword.value = ''
  loadDramaList(0, false)
}

function loadMoreDramas() {
  loadDramaList(dramaPage.value + 1, true)
}

async function checkChangduAuth() {
  if (!wsClient || checkingAuth.value) return
  checkingAuth.value = true
  try {
    const res = await wsClient.request('cmd.check_changdu_auth', {})
    showToast(res?.logged_in ? '常读登录态有效' : res?.message || '常读未登录')
  } catch (err: any) {
    showToast(err?.message || '检查失败')
  } finally {
    checkingAuth.value = false
  }
}

async function refreshTasks() {
  if (!wsClient || refreshingTasks.value) return
  refreshingTasks.value = true
  try {
    const res = await wsClient.request('cmd.get_tasks', {})
    tasks.value = res?.tasks || []
    logs.value = res?.logs || []
  } catch (err: any) {
    showToast(err?.message || '刷新失败')
  } finally {
    refreshingTasks.value = false
  }
}

function switchToTasks() {
  activeTab.value = 'tasks'
  refreshTasks()
}

function onClipStarted() {
  selectedDrama.value = null
  activeTab.value = 'tasks'
  refreshTasks()
}

async function cancelAllTasks() {
  if (!wsClient || cancellingTasks.value) return
  cancellingTasks.value = true
  try {
    const res = await wsClient.request<{ ok?: boolean; cancelled?: string[] }>('cmd.cancel_task', {
      scope: 'all',
    })
    const cancelledList = Array.isArray(res?.cancelled) ? res.cancelled : []
    showToast(
      cancelledList.length > 0
        ? '已发送终止指令，正在停止电脑端任务…'
        : '当前电脑端没有正在运行的任务',
    )
    await refreshTasks()
    window.setTimeout(() => {
      void refreshTasks()
    }, 1800)
  } catch (err: any) {
    showToast(err?.message || '终止失败')
  } finally {
    cancellingTasks.value = false
  }
}

function formatElapsed(seconds: number): string {
  const s = Number(seconds || 0)
  if (s <= 0) return '0.0 秒'
  if (s < 60) return `${s.toFixed(1)} 秒`
  const mins = Math.floor(s / 60)
  const secs = Math.floor(s % 60)
  if (mins < 60) return `${mins} 分 ${secs} 秒`
  const hours = Math.floor(mins / 60)
  return `${hours} 小时 ${mins % 60} 分 ${secs} 秒`
}

async function confirmBatchFinished() {
  if (closingDesktopDialog.value) return
  closingDesktopDialog.value = true
  try {
    if (wsClient && desktopStatus.value.online) {
      const res = await wsClient.request<{ ok: boolean; closed?: boolean }>(
        'cmd.close_batch_dialog',
        {},
        8000,
      )
      showToast(res?.closed ? '已同步关闭电脑端完成弹框' : '已确认完成')
    }
  } catch (err: any) {
    showToast(err?.message || '已关闭手机弹框（电脑端暂未响应）')
  } finally {
    closingDesktopDialog.value = false
    batchFinishedSummary.value = null
  }
}

function unbindSession() {
  wsClient?.disconnect()
  clearSession()
  session.value = null
  dramas.value = []
  tasks.value = []
  showToast('已退出绑定')
}

onMounted(() => {
  const params = new URLSearchParams(location.search)
  const urlCode = params.get('code')
  if (urlCode) {
    authMode.value = 'code'
    pairCodeInput.value = urlCode
    if (!session.value) {
      submitPairCode()
      return
    }
  }
  if (session.value) {
    connectWs(session.value)
  }
})

onBeforeUnmount(() => {
  wsClient?.disconnect()
})
</script>

<style scoped>
.auth-tabs {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 6px;
  background: var(--bg);
  padding: 4px;
  border-radius: 10px;
}

.auth-tab {
  border: none;
  background: transparent;
  color: var(--muted);
  font-size: 13px;
  font-weight: 600;
  padding: 8px;
  border-radius: 8px;
  cursor: pointer;
}

.auth-tab.active {
  background: var(--surface-2);
  color: var(--accent);
}

.log-box {
  max-height: 220px;
  overflow-y: auto;
  background: #020617;
  border-radius: 10px;
  padding: 8px 10px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  line-height: 1.5;
  color: #94a3b8;
}

.log-line {
  word-break: break-all;
}

.running-banner {
  border-color: rgba(56, 189, 248, 0.42);
  background: rgba(14, 165, 233, 0.08);
}

.running-banner-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.batch-modal-mask {
  position: fixed;
  inset: 0;
  z-index: 120;
  background: rgba(2, 6, 23, 0.72);
  backdrop-filter: blur(6px);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 18px;
}

.batch-modal-card {
  width: 100%;
  max-width: 440px;
  max-height: 82vh;
  overflow-y: auto;
  background: var(--surface);
  border: 1px solid rgba(56, 189, 248, 0.28);
  border-radius: 16px;
  padding: 18px 16px;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.55);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.batch-modal-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.batch-modal-close {
  border: none;
  background: transparent;
  color: var(--muted);
  font-size: 22px;
  line-height: 1;
  padding: 2px 6px;
  cursor: pointer;
}

.batch-record-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 40vh;
  overflow-y: auto;
}

.batch-record-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  background: var(--surface-2);
  border-radius: 10px;
}

.batch-record-title {
  font-size: 14px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.batch-record-err {
  font-size: 12px;
  color: #fca5a5;
  margin-top: 2px;
  word-break: break-all;
}

.batch-modal-actions {
  margin-top: 4px;
}
</style>
