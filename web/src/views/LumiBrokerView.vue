<template>
  <div class="view-page">
    <header class="view-header">
      <h1 class="view-h1">
        LUMI助手
        <span class="view-h1-sub">问句 → 本机 HERMES → 同花顺 LUMI</span>
      </h1>
      <div class="view-actions">
        <span class="lb-pill" :class="hermesPill.cls" :title="hermesPill.title">
          HERMES · {{ hermesPill.text }}
        </span>
        <span class="lb-pill" :class="lumiPill.cls" :title="lumiPill.title">
          LUMI · {{ lumiPill.text }}
        </span>
        <span v-if="queuedCount" class="lb-pill warn" title="还在排队等前一个任务">
          排队 · {{ queuedCount }}
        </span>
        <el-button size="small" :icon="Refresh" :loading="statusLoading" @click="loadStatus">
          刷新
        </el-button>
      </div>
    </header>

    <div class="view-body">
      <div v-if="error" class="cfg-banner cfg-banner-warn">
        <span class="cfg-info-icon" aria-hidden="true">i</span>
        <span>{{ error }}</span>
      </div>

      <div class="lb-layout">
        <div class="lb-main">
          <section class="lb-compose">
            <el-input
              v-model="question"
              type="textarea"
              :rows="4"
              resize="vertical"
              :maxlength="MAX_QUESTION"
              show-word-limit
              placeholder="问 LUMI 一个问题，例如：今天涨停板主要集中在哪些板块？"
              aria-label="要发送给 LUMI 的问题"
              @keydown.ctrl.enter.prevent="send"
              @keydown.meta.enter.prevent="send"
            />
            <div class="lb-compose-foot">
              <el-checkbox v-model="newChat" :disabled="busy">每次新建对话</el-checkbox>
              <span class="lb-hint">
                <template v-if="busy">正在处理上一个问题，完成后可继续提问</template>
                <template v-else>Ctrl + Enter 发送 · 发送时 LUMI 会短暂到前台约 3 秒</template>
              </span>
              <el-button
                type="primary"
                :icon="Promotion"
                :loading="sending"
                :disabled="!canSend"
                @click="send"
              >发送</el-button>
            </div>
          </section>

          <section v-if="viewing" class="lb-result" aria-live="polite">
            <div class="lb-result-head">
              <el-tag size="small" :type="statusBadge(viewing.status).type" effect="plain">
                {{ statusBadge(viewing.status).text }}
              </el-tag>
              <span class="lb-question" :title="viewing.question">{{ viewing.question }}</span>
              <span class="lb-meta">{{ viewing.new_chat ? '新建对话' : '复用对话' }}</span>
              <span v-if="viewing.status === 'queued' && viewing.queue_position" class="lb-meta">
                排队第 {{ viewing.queue_position }} 位
              </span>
              <span v-else-if="viewing.elapsed_ms" class="lb-meta">
                {{ (viewing.elapsed_ms / 1000).toFixed(1) }}s
              </span>
              <el-button
                v-if="newAnswerReady"
                link
                type="primary"
                size="small"
                @click="openJob"
              >新回答已就绪 →</el-button>
            </div>

            <div v-if="viewing.status === 'error' || viewing.status === 'timeout'" class="lb-error">
              {{ viewing.error || '任务失败' }}
            </div>

            <div v-else-if="viewing.answer" class="lb-answer">
              <MarkdownContent :source="viewing.answer" />
            </div>

            <div v-else-if="viewing.status === 'done'" class="lb-empty-answer">
              LUMI 这次返回了空内容。
            </div>

            <div v-else class="lb-pending">
              <span class="lb-spinner" aria-hidden="true" />
              {{ pendingText }}
            </div>
          </section>

          <!-- 没有任务也没有点历史时留一块说明, 否则首屏左边只剩一个输入框,
               下面一大片空白看着像页面没加载完。 -->
          <section v-else class="lb-placeholder">
            <p class="lb-placeholder-title">回答会显示在这里</p>
            <p class="lb-placeholder-body">
              提问后 LUMI 会短暂到前台接收问题（约 3 秒），随后在后台生成回答，通常 20–60 秒。
              生成期间可以继续浏览右侧历史。
            </p>
          </section>
        </div>

        <aside class="lb-side">
          <div class="lb-history-head">
            <h2 class="lb-h2">历史</h2>
            <span class="lb-hint">最近 {{ history.length }} 条 · 点击查看</span>
          </div>
          <div v-if="!history.length" class="lb-empty">
            还没有提问记录。第一次提问时 LUMI 会短暂到前台，回答在后台生成，通常 20–60 秒。
          </div>
          <ul v-else class="lb-history-list">
            <li
              v-for="item in history"
              :key="item.id"
              class="lb-history-item"
              :class="{ active: viewing?.id === item.id }"
              role="button"
              tabindex="0"
              :aria-current="viewing?.id === item.id ? 'true' : undefined"
              @click="openHistory(item)"
              @keydown.enter="openHistory(item)"
              @keydown.space.prevent="openHistory(item)"
            >
              <span class="lb-dot" :class="item.status" aria-hidden="true" />
              <span class="lb-history-q" :title="item.question">{{ item.question }}</span>
              <span class="lb-history-time">{{ formatTime(item.created_at) }}</span>
            </li>
          </ul>
        </aside>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Promotion, Refresh } from '@element-plus/icons-vue'
import MarkdownContent from '@/components/MarkdownContent.vue'
import {
  askLumi,
  getLumiHistory,
  getLumiJob,
  getLumiStatus,
  type LumiHistoryItem,
  type LumiJob,
  type LumiJobStatus,
  type LumiStatus,
} from '@/api/lumi'
import { errorMessage, errorPayload } from '@/api/client'
import { formatTime, resolveErrorText, statusBadge } from '@/views/lumi-broker/view'

const MAX_QUESTION = 2000
const POLL_MS = 1200
const MAX_POLL_FAILURES = 10
const TERMINAL: LumiJobStatus[] = ['done', 'error', 'timeout']

const question = ref('')
const newChat = ref(true)
const sending = ref(false)
const statusLoading = ref(false)
const error = ref('')
/** 只管轮询; 和「当前在看哪条」分开, 否则点历史会把正在跑的任务掐死。 */
const activeJob = ref<LumiJob | null>(null)
const historyItem = ref<LumiHistoryItem | null>(null)
const newAnswerReady = ref(false)
const history = ref<LumiHistoryItem[]>([])
const status = ref<LumiStatus | null>(null)
const statusError = ref('')
let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollFailures = 0

/** 统一当前任务与历史记录的展示形状, 避免模板里到处做联合类型判断。 */
interface ViewModel {
  id: string
  question: string
  status: string
  answer: string
  error: string
  elapsed_ms: number
  queue_position: number
  new_chat: boolean
}

/** 用户主动点了历史就看他点的; 否则看正在跑/刚跑完的那条。 */
const viewing = computed<ViewModel | null>(() => {
  const item = historyItem.value
  if (item) {
    return {
      id: item.id,
      question: item.question,
      status: item.status,
      answer: item.answer_md,
      error: item.error,
      elapsed_ms: item.elapsed_ms,
      queue_position: 0,
      new_chat: item.new_chat,
    }
  }
  const job = activeJob.value
  if (!job) return null
  return {
    id: job.id,
    question: job.question,
    status: job.status,
    answer: job.answer,
    error: job.error,
    elapsed_ms: job.elapsed_ms,
    queue_position: job.queue_position,
    new_chat: job.new_chat,
  }
})

const busy = computed(
  () => !!activeJob.value && !TERMINAL.includes(activeJob.value.status),
)

const canSend = computed(
  () =>
    !sending.value &&
    !busy.value &&
    question.value.trim().length > 0 &&
    question.value.length <= MAX_QUESTION,
)

const pendingText = computed(() => {
  if (!viewing.value) return ''
  return viewing.value.status === 'queued'
    ? '已排队，等前一个任务结束…'
    : 'HERMES 正在操作 LUMI，等待回答…'
})

const queuedCount = computed(() => status.value?.queued ?? 0)

const hermesPill = computed(() => {
  if (statusError.value) return { text: '未知', cls: 'warn', title: statusError.value }
  if (!status.value) return { text: '检测中', cls: '', title: '' }
  if (status.value.hermes.ok) {
    return { text: '在线', cls: 'ok', title: status.value.hermes.version }
  }
  return {
    text: '未运行',
    cls: 'bad',
    title: status.value.hermes.error || 'hermes --version 失败',
  }
})

const lumiPill = computed(() => {
  if (statusError.value) return { text: '未知', cls: 'warn', title: statusError.value }
  if (!status.value) return { text: '检测中', cls: '', title: '' }
  const lumi = status.value.lumi
  if (!lumi.running) return { text: '未启动', cls: 'bad', title: lumi.error || '' }
  if (lumi.minimized) return { text: '已最小化', cls: 'warn', title: '提问时会自动恢复窗口' }
  return { text: '就绪', cls: 'ok', title: lumi.title }
})

function openJob() {
  historyItem.value = null
  newAnswerReady.value = false
}

function openHistory(item: LumiHistoryItem) {
  // 不 stopPolling: 正在跑的任务要继续轮询, 否则它的结果永远不会回到界面上。
  historyItem.value = item
  newAnswerReady.value = false
  error.value = ''
}

async function loadStatus() {
  statusLoading.value = true
  try {
    status.value = await getLumiStatus()
    statusError.value = ''
  } catch (e) {
    status.value = null
    statusError.value = errorMessage(e)
  } finally {
    statusLoading.value = false
  }
}

async function loadHistory() {
  try {
    history.value = await getLumiHistory(20)
  } catch {
    // 历史读失败不影响当前任务展示, 静默
  }
}

function stopPolling() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function schedulePoll(jobId: string) {
  stopPolling()
  pollTimer = setTimeout(async () => {
    try {
      const next = await getLumiJob(jobId)
      pollFailures = 0
      activeJob.value = next
      if (TERMINAL.includes(next.status)) {
        stopPolling()
        loadHistory()
        loadStatus()
        // 用户这时可能在翻旧记录, 别硬把他拽回来, 给个入口就行。
        if (historyItem.value) newAnswerReady.value = true
      } else {
        schedulePoll(jobId)
      }
    } catch {
      // 网关重启 / 网络抖动: 有限次重试, 别无限轮询打日志。
      pollFailures += 1
      if (pollFailures >= MAX_POLL_FAILURES) {
        stopPolling()
        // 否则 activeJob 永远停在 running, 发送按钮就再也点不了了。
        if (activeJob.value) {
          activeJob.value = {
            ...activeJob.value,
            status: 'error',
            error: '与网关的连接中断，任务状态未知',
          }
        }
        error.value = '与网关的连接中断，任务状态未知；请刷新页面确认。'
        return
      }
      schedulePoll(jobId)
    }
  }, POLL_MS)
}

async function send() {
  if (!canSend.value) return
  error.value = ''
  sending.value = true
  historyItem.value = null
  newAnswerReady.value = false
  pollFailures = 0
  try {
    const created = await askLumi(question.value.trim(), newChat.value)
    activeJob.value = created
    question.value = ''
    schedulePoll(created.id)
  } catch (e) {
    const { code, message } = errorPayload(e)
    error.value = resolveErrorText(code, message, errorMessage(e))
  } finally {
    sending.value = false
  }
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible' && !busy.value) loadStatus()
}

onMounted(() => {
  loadStatus()
  loadHistory()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  stopPolling()
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<style scoped>
.lb-pill {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border-radius: 11px;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  border: 1px solid var(--cfg-border, #e2e8f0);
  color: var(--cfg-text-secondary, #64748b);
  background: var(--cfg-bg-soft, #f8fafc);
}
.lb-pill.ok {
  color: var(--el-color-success);
  border-color: var(--el-color-success-light-7);
  background: var(--el-color-success-light-9);
}
.lb-pill.warn {
  color: var(--el-color-warning);
  border-color: var(--el-color-warning-light-7);
  background: var(--el-color-warning-light-9);
}
.lb-pill.bad {
  color: var(--el-color-danger);
  border-color: var(--el-color-danger-light-7);
  background: var(--el-color-danger-light-9);
}

/* 左「提问 + 回答」右「历史」: 回答经常上千字带表, 单列会把历史顶到屏幕外,
   同时右侧空着一大片。1024px 以下落单列。 */
.lb-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(260px, 320px);
  gap: 16px;
  align-items: start;
}
.lb-main {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}
.lb-side {
  min-width: 0;
  /* 答案上千字时页面要滚很久, 历史跟着粘住才不用滚回顶部再点下一条。 */
  position: sticky;
  top: 0;
}

.lb-compose {
  border: 1px solid var(--cfg-border, #e2e8f0);
  border-radius: 8px;
  padding: 12px;
  background: var(--cfg-bg-card, #fff);
}
.lb-compose-foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 10px;
}
.lb-hint {
  font-size: 11px;
  color: var(--cfg-text-secondary, #94a3b8);
}
.lb-compose-foot .lb-hint {
  flex: 1;
  min-width: 180px;
}

.lb-result {
  border: 1px solid var(--cfg-border, #e2e8f0);
  border-radius: 8px;
  background: var(--cfg-bg-card, #fff);
  overflow: hidden;
}
.lb-result-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--cfg-border, #e2e8f0);
  background: var(--cfg-bg-soft, #f8fafc);
}
.lb-question {
  flex: 1;
  font-size: 13px;
  color: var(--cfg-text-primary, #0f172a);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.lb-meta {
  font-size: 11px;
  color: var(--cfg-text-secondary, #64748b);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
/* 不再限高: 外层 .view-body 是唯一滚动容器, 答案跟着页面滚。 */
.lb-answer {
  padding: 14px 16px;
}
.lb-error {
  padding: 14px 16px;
  font-size: 13px;
  color: var(--el-color-danger);
  background: var(--el-color-danger-light-9);
}
.lb-empty-answer {
  padding: 18px 16px;
  font-size: 13px;
  color: var(--cfg-text-secondary, #64748b);
}
.lb-placeholder {
  padding: 22px 20px;
  border: 1px dashed var(--cfg-border, #e2e8f0);
  border-radius: 8px;
  background: var(--cfg-bg-card, #fff);
}
.lb-placeholder-title {
  margin: 0 0 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--cfg-text-secondary, #64748b);
}
.lb-placeholder-body {
  margin: 0;
  max-width: 46em;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--cfg-text-secondary, #94a3b8);
}
.lb-pending {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 18px 16px;
  font-size: 13px;
  color: var(--cfg-text-secondary, #64748b);
}
.lb-spinner {
  width: 12px;
  height: 12px;
  border: 2px solid var(--el-color-primary-light-7);
  border-top-color: var(--el-color-primary);
  border-radius: 50%;
  animation: lb-spin 0.8s linear infinite;
}
@keyframes lb-spin {
  to {
    transform: rotate(360deg);
  }
}

.lb-history-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  margin-bottom: 8px;
}
.lb-h2 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--cfg-text-primary, #0f172a);
}
.lb-empty {
  font-size: 12px;
  line-height: 1.6;
  color: var(--cfg-text-secondary, #94a3b8);
  padding: 10px 12px;
  border: 1px dashed var(--cfg-border, #e2e8f0);
  border-radius: 8px;
}
.lb-history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  border: 1px solid var(--cfg-border, #e2e8f0);
  border-radius: 8px;
  overflow: hidden;
}
.lb-history-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  font-size: 12.5px;
  cursor: pointer;
  border-bottom: 1px solid var(--cfg-border, #f1f5f9);
  outline: none;
}
.lb-history-item:last-child {
  border-bottom: none;
}
.lb-history-item:hover,
.lb-history-item:focus-visible {
  background: var(--cfg-bg-soft, #f8fafc);
}
.lb-history-item.active {
  background: var(--el-color-primary-light-9);
}
.lb-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--el-color-success);
  flex: none;
}
.lb-dot.error,
.lb-dot.timeout {
  background: var(--el-color-danger);
}
.lb-dot.queued,
.lb-dot.running {
  background: var(--el-color-warning);
}
.lb-history-q {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--cfg-text-primary, #0f172a);
}
.lb-history-time {
  font-size: 11px;
  color: var(--cfg-text-secondary, #94a3b8);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

@media (max-width: 1024px) {
  .lb-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
