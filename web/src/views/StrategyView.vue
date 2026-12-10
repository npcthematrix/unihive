<template>
  <div class="view-page">
    <header class="view-header">
      <h1 class="view-h1">
        TQ量化策略管理
        <span class="view-h1-sub">本地通达信策略进程</span>
      </h1>
      <div class="view-actions">
        <span class="last-refresh" :class="{ failed: !!loadError }">{{ refreshLabel }}</span>
        <el-button size="small" :icon="Refresh" :loading="loading" @click="load()">
          刷新
        </el-button>
      </div>
    </header>

    <div class="view-body">
      <div v-if="loadError" class="cfg-banner cfg-banner-warn">
        <span class="cfg-info-icon" aria-hidden="true">i</span>
        <span>{{ loadError }}</span>
      </div>

      <div v-if="registryErrors.length" class="cfg-banner cfg-banner-warn">
        <span class="cfg-info-icon" aria-hidden="true">i</span>
        <span>
          注册表有问题 (不影响已列出的策略):
          {{ registryErrors.join('; ') }}
        </span>
      </div>

      <div class="stg-toolbar">
        <CfgSearchInput
          v-model="search"
          placeholder="按名称 / 脚本 / id 筛选…"
          aria-label="筛选策略"
        />
        <el-select
          v-model="statusFilter"
          size="small"
          class="stg-status-filter"
          placeholder="全部状态"
          aria-label="按状态筛选"
        >
          <el-option label="全部状态" value="" />
          <el-option label="运行中" value="running" />
          <el-option label="停止中" value="stopping" />
          <el-option label="已停止" value="stopped" />
          <el-option label="异常退出" value="crashed" />
          <el-option label="跨网关存活" value="orphan" />
        </el-select>
        <span class="stg-summary">
          运行中 <b>{{ summary.running }}</b>
          <template v-if="summary.stopping"> · 停止中 {{ summary.stopping }}</template>
          / 共 {{ summary.total }}
          <template v-if="summary.crashed">
            · <span class="stg-danger">异常 {{ summary.crashed }}</span>
          </template>
        </span>
      </div>

      <details class="stg-note">
        <summary>运行与停止说明</summary>
        <p>
          每个策略是独立的 Python 进程, Web 服务关闭或重启后继续运行, 新服务自动接管。停止先让策略自己收尾
          (<code>finally: tq.close()</code>), {{ stopTimeoutSec }} 秒内未退出才强制结束;
          日志只读, 网关不写、不清空。
        </p>
      </details>

      <div class="stg-table-wrap">
      <el-table
        v-loading="loading"
        :data="visible"
        :empty-text="emptyText"
        row-key="id"
        class="stg-table"
      >
        <el-table-column label="状态" width="112">
          <template #default="{ row }">
            <div class="stg-status">
              <el-tag
                size="small"
                :type="statusBadge(row.status).type"
                effect="plain"
                :title="statusHint(row.status)"
              >{{ statusBadge(row.status).text }}</el-tag>
              <span v-if="row.status === 'running' || row.status === 'stopping' || row.status === 'orphan'" class="stg-uptime">
                {{ formatDuration(row.uptime_sec) }}
              </span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="策略" min-width="220">
          <template #default="{ row }">
            <div class="stg-name-main">
              <span class="stg-name" :title="row.description || row.name">{{ row.name }}</span>
              <el-tag
                v-if="row.dangerous"
                size="small"
                type="danger"
                effect="plain"
                title="启动前需要二次确认: 会连 TdxW 并可能真实下单"
              >危险</el-tag>
              <el-tag
                v-if="!row.registered"
                size="small"
                type="warning"
                effect="plain"
                title="仅由扫描目录发现, 未在 strategies.yaml 登记 (默认按危险策略处理)"
              >未登记</el-tag>
            </div>
            <div class="stg-script" :title="row.script">
              {{ scriptName(row.script) }}<template v-if="row.pid"> · PID {{ row.pid }}</template>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="最近日志" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            <span v-if="row.last_log_line" class="stg-lastlog">{{ row.last_log_line }}</span>
            <span v-else class="stg-muted">暂无日志</span>
          </template>
        </el-table-column>

        <el-table-column label="上次退出" width="104">
          <template #default="{ row }">
            <div class="stg-exit" :title="exitHint(row)">
              <span :class="{ 'stg-danger': row.status === 'crashed' }">
                {{ exitSummary(row) }}
              </span>
              <span v-if="row.exited_at" class="stg-exit-time">{{ formatClock(row.exited_at) }}</span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="370" align="center">
          <template #default="{ row }">
            <el-button
              v-if="canStart(row)"
              size="small"
              text
              type="primary"
              class="stg-op-btn stg-btn-start"
              :icon="VideoPlay"
              :loading="busyIds.has(row.id)"
              @click="startRow(row)"
            >启动</el-button>
            <el-button
              v-else-if="canStop(row)"
              size="small"
              text
              class="stg-op-btn stg-btn-stop"
              :icon="VideoPause"
              :loading="busyIds.has(row.id)"
              @click="stopRow(row)"
            >停止</el-button>
            <el-button v-if="!row.registered" size="small" text type="primary"
              :disabled="busyIds.has(row.id)" @click="openRegistration(row)">登记</el-button>
            <el-button size="small" text :disabled="busyIds.has(row.id)"
              @click="diagnoseRow(row)">诊断</el-button>
            <el-button
              size="small"
              text
              :icon="Setting"
              :disabled="!row.config_editor"
              :title="row.config_editor
                ? `打开 ${row.config_editor}`
                : '该策略目录没有 config-editor.html'"
              @click="openConfigEditor(row)"
            >策略配置</el-button>
            <el-button
              size="small"
              text
              class="stg-op-btn stg-btn-logs"
              :icon="Document"
              @click="openLogs(row)"
            >日志</el-button>
          </template>
        </el-table-column>
      </el-table>
      </div>
    </div>

    <el-dialog v-model="registrationOpen" title="登记策略" width="min(560px, 92vw)"
      :close-on-click-modal="!registrationSaving" :close-on-press-escape="!registrationSaving"
      :show-close="!registrationSaving">
      <el-form label-position="top" :disabled="registrationSaving" @submit.prevent="saveRegistration">
        <el-form-item label="策略 ID"><span>{{ registrationItem?.id }}</span></el-form-item>
        <el-form-item label="策略脚本"><span class="stg-registration-script">{{ registrationItem?.script }}</span></el-form-item>
        <el-form-item label="显示名称" for="strategy-registration-name" required>
          <el-input id="strategy-registration-name" v-model="registrationName" maxlength="200" show-word-limit />
        </el-form-item>
      </el-form>
      <p>登记仅保存策略信息，当前运行的策略继续执行。启停操作仍需按交易策略要求确认。</p>
      <p v-if="registrationError" class="stg-danger" role="alert">{{ registrationError }}</p>
      <template #footer>
        <el-button :disabled="registrationSaving" @click="registrationOpen = false">取消</el-button>
        <el-button type="primary" :loading="registrationSaving" :disabled="!registrationName.trim()"
          @click="saveRegistration">保存登记</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="diagnosisOpen" :title="`${diagnosisItem?.name ?? ''} · 策略诊断`"
      width="min(620px, 92vw)">
      <div v-loading="diagnosisLoading" style="min-height: 100px" aria-live="polite">
        <template v-if="diagnosis">
          <p><el-tag :type="diagnosis.status === 'ok' ? 'success' : 'warning'">
            {{ diagnosis.status === 'ok' ? '基础检查通过' : diagnosis.status === 'unknown' ? '状态待确认' : '发现异常' }}
          </el-tag> · {{ formatClock(diagnosis.checked_at) }}</p>
          <p><b>策略进程：</b>{{ diagnosis.process.message }}
            <span v-if="diagnosis.process.pid"> · PID {{ diagnosis.process.pid }}</span></p>
          <p><b>TQCENTER / TdxW：</b>{{ diagnosis.terminal.message }}</p>
          <p v-for="proc in diagnosis.terminal.processes" :key="proc.pid">
            {{ proc.name }} · PID {{ proc.pid }}
          </p>
          <p>本地端口 {{ diagnosis.terminal.port }}：{{ diagnosis.terminal.port_reachable ? '可达' : '不可达' }}</p>
          <p v-if="diagnosis.terminal.error">{{ diagnosis.terminal.error }}</p>
          <p>{{ diagnosis.note }}</p>
          <p v-if="!diagnosis.can_restart">请先恢复并登录 TQ 终端, 确认策略未在停止中, 再重新诊断。</p>
        </template>
        <p v-if="diagnosisError" role="alert">{{ diagnosisError }}</p>
      </div>
      <template #footer>
        <el-button :disabled="!diagnosisItem" :loading="diagnosisLoading"
          @click="diagnosisItem && diagnoseRow(diagnosisItem)">重新诊断</el-button>
        <el-button type="warning" :disabled="!diagnosis?.can_restart || diagnosisLoading || !diagnosisItem || busyIds.has(diagnosisItem.id)"
          @click="restartDiagnosed">终止并重启策略</el-button>
      </template>
    </el-dialog>

    <el-drawer
      v-model="drawerOpen"
      :title="logTitle"
      size="min(720px, 92vw)"
      @closed="onDrawerClosed"
    >
      <div class="stg-log-toolbar">
        <el-select
          v-model="logSource"
          size="small"
          class="stg-log-source"
          aria-label="日志来源"
          @change="reloadLogs"
        >
          <el-option
            v-for="opt in logSourceChoices"
            :key="opt.value"
            :label="opt.label"
            :value="opt.value"
          />
        </el-select>
        <el-select
          v-model="logLevel"
          size="small"
          class="stg-log-level"
          placeholder="全部级别"
          aria-label="日志级别"
        >
          <el-option label="全部级别" value="" />
          <el-option label="INFO" value="INFO" />
          <el-option label="WARNING" value="WARNING" />
          <el-option label="ERROR" value="ERROR" />
        </el-select>
        <el-switch v-model="follow" size="small" active-text="跟随" />
        <a class="stg-download" :href="downloadUrl">下载</a>
      </div>

      <div v-if="logItem?.log_shared_with.length" class="cfg-banner cfg-banner-warn stg-log-warn">
        <span class="cfg-info-icon" aria-hidden="true">i</span>
        <span>
          该日志文件与 {{ logItem.log_shared_with.join('、') }} 共用 ——
          策略里硬编码了同一个文件名。要分开请在 strategies.yaml 给各自配
          log_file 与对应的环境变量。
        </span>
      </div>

      <div ref="logBox" class="stg-log-box" role="log" aria-live="polite">
        <pre v-if="visibleLogLines.length" class="stg-log">{{ visibleLogLines.join('\n') }}</pre>
        <div v-else class="stg-log-empty">
          {{ logEmptyText(logLevel, logLoading) }}
        </div>
      </div>
      <div class="stg-log-foot">
        <template v-if="logLevel">
          <span
            class="stg-log-filtered"
            title="无级别的行 (print 输出 / traceback 续行) 沿用上一条带级别行的级别; 第一条带级别行之前的无级别行会被隐藏"
          >已按 {{ logLevel }} 过滤: 显示 {{ visibleLogLines.length }} / {{ logLines.length }} 行</span>
        </template>
        <template v-else>{{ visibleLogLines.length }} 行</template>
        · 已读 {{ logOffset }} 字节
        <template v-if="logTruncated"> · 内容超出单次读取上限, 已截断</template>
        <button
          v-if="logPath"
          type="button"
          class="stg-log-path"
          :title="`${logPath} (点击复制)`"
          @click="copyText(logPath)"
        >{{ logPath }}</button>
      </div>
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
/**
 * TQ量化策略管理 —— 本地策略进程的启停与日志。
 *
 * 与「配置信息」不同, 这里只管策略清单 (config/strategies.yaml + 扫描目录)
 * 的生命周期与日志; 参数编辑交给策略目录自带的 config-editor.html,
 * 页面只提供入口。所有可判断的逻辑在 ./strategy/format.ts (vitest 覆盖)。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Document, Refresh, Setting, VideoPause, VideoPlay } from '@element-plus/icons-vue'
import {
  registerStrategy,
  diagnoseStrategy,
  restartStrategy,
  type StrategyDiagnosis,
  getStrategyLogs,
  listStrategies,
  startStrategy,
  stopStrategy,
  strategyConfigEditorUrl,
  strategyLogDownloadUrl,
  type StrategyItem,
  type StrategyLogSource,
} from '@/api/strategies'
import { errorMessage, errorPayload } from '@/api/client'
import { copyText } from '@/utils/clipboard'
import CfgSearchInput from '@/views/config/CfgSearchInput.vue'
import {
  canStart,
  canStop,
  exitHint,
  exitSummary,
  filterByStatus,
  filterLogLines,
  filterStrategies,
  formatClock,
  formatDuration,
  logEmptyText,
  logSourceOptions,
  scriptName,
  sortStrategies,
  statusBadge,
  statusHint,
  strategyErrorText,
  summarize,
} from './strategy/format'

const POLL_MS = 3000
const LOG_POLL_MS = 2000
const MAX_LOG_LINES = 3000
const DEFAULT_STOP_TIMEOUT = 20

const items = ref<StrategyItem[]>([])
const scanDirs = ref<string[]>([])
const registryErrors = ref<string[]>([])
const stopTimeoutSec = ref(DEFAULT_STOP_TIMEOUT)
const loading = ref(false)
const registrationOpen = ref(false)
const registrationSaving = ref(false)
const registrationItem = ref<StrategyItem | null>(null)
const registrationName = ref('')
const registrationError = ref('')
const diagnosisOpen = ref(false)
const diagnosisLoading = ref(false)
const diagnosisItem = ref<StrategyItem | null>(null)
const diagnosis = ref<StrategyDiagnosis | null>(null)
const diagnosisError = ref('')
let diagnosisGeneration = 0
const loadError = ref('')
const search = ref('')
const statusFilter = ref('')
/** 正在启停的策略 id 集合: 按行互斥, 不再因为一行在操作就锁死其它行。 */
const busyIds = ref<ReadonlySet<string>>(new Set())
const lastLoadedAt = ref<number | null>(null)
/** 驱动「N s 前刷新」随时间变化的时钟 (computed 不会因 Date.now() 自己重算)。 */
const now = ref(Date.now())

const drawerOpen = ref(false)
const logItem = ref<StrategyItem | null>(null)
const logSource = ref<StrategyLogSource>('auto')
const logLevel = ref('')
const follow = ref(true)
const logLines = ref<string[]>([])
const logOffset = ref(0)
/** 后端返回的文件头指纹, 下次增量请求带回, 用于识别"被截断后又长过旧 offset"。 */
const logSig = ref('')
/** 上一次日志请求是否失败 (失败只弹一次提示, 恢复后清除)。 */
const logFailed = ref(false)
const logPath = ref('')
const logTruncated = ref(false)
const logLoading = ref(false)
const logBox = ref<HTMLElement | null>(null)

let listTimer: ReturnType<typeof setInterval> | null = null
let logTimer: ReturnType<typeof setInterval> | null = null
let clockTimer: ReturnType<typeof setInterval> | null = null
/** 列表请求在途标记: 轮询不叠加。 */
let listInFlight = false
/** 日志请求代际: 每次重载/切换/关闭 +1, 旧请求回来发现代际变了就丢弃。 */
let logGeneration = 0
/** 在途日志请求期间又来了 reloadLogs: 记下来, 等当前请求结束后立即重读。 */
let logReloadPending = false

function setBusy(id: string, busy: boolean): void {
  const next = new Set(busyIds.value)
  if (busy) next.add(id)
  else next.delete(id)
  busyIds.value = next
}

const summary = computed(() => summarize(items.value))
const visible = computed(() =>
  sortStrategies(
    filterByStatus(filterStrategies(items.value, search.value), statusFilter.value),
  ),
)
const refreshLabel = computed(() => {
  if (loadError.value) return '刷新失败'
  if (!lastLoadedAt.value) return '尚未加载'
  const secs = Math.max(0, Math.round((now.value - lastLoadedAt.value) / 1000))
  return secs < 2 ? '刚刚刷新' : `${secs}s 前刷新`
})
const emptyText = computed(() => {
  if (loading.value) return '加载中…'
  if (loadError.value) return '加载失败'
  if (items.value.length) return '没有匹配的策略'
  if (!scanDirs.value.length) {
    return '没有配置扫描目录: 在 config/strategies.yaml 里设置 scan_dirs'
  }
  return `扫描目录里没有找到带 main() 的策略脚本: ${scanDirs.value.join(', ')}`
})
const logSourceChoices = computed(() =>
  logItem.value ? logSourceOptions(logItem.value) : [],
)
const visibleLogLines = computed(() => filterLogLines(logLines.value, logLevel.value))
const logTitle = computed(() => {
  const item = logItem.value
  if (!item) return '策略日志'
  return `${item.name} · ${statusBadge(item.status).text}`
})
const downloadUrl = computed(() =>
  logItem.value
    ? strategyLogDownloadUrl(logItem.value.id, logSource.value)
    : '#',
)

/** 操作失败文案: 后端枚举翻译成中文, 网络错误沿用 errorMessage 的说明。 */
function actionError(e: unknown, fallback: string): string {
  const { code, message } = errorPayload(e)
  const generic = code ? fallback : errorMessage(e, fallback)
  return strategyErrorText(code, message, generic)
}

/**
 * 拉取策略列表。silent=true 用于定时轮询: 不置 loading (否则刷新按钮和空表
 * 文案每 3 秒闪一次), 且上一次请求还没回来时直接跳过, 避免慢网关下请求叠加。
 */
async function load(silent = false): Promise<void> {
  if (listInFlight) return
  listInFlight = true
  if (!silent) loading.value = true
  try {
    const data = await listStrategies()
    items.value = data.strategies
    scanDirs.value = data.scan_dirs
    registryErrors.value = data.errors
    if (data.stop_timeout_sec > 0) stopTimeoutSec.value = data.stop_timeout_sec
    lastLoadedAt.value = Date.now()
    now.value = lastLoadedAt.value
    loadError.value = ''
    // 抽屉开着时同步那一行, 否则标题里的状态会停在打开那一刻
    if (logItem.value) {
      const fresh = data.strategies.find((s) => s.id === logItem.value?.id)
      if (fresh) logItem.value = fresh
    }
  } catch (e) {
    loadError.value = actionError(e, '策略列表加载失败')
  } finally {
    listInFlight = false
    loading.value = false
  }
}

function openRegistration(row: StrategyItem): void {
  if (busyIds.value.has(row.id)) return
  registrationItem.value = row
  registrationName.value = row.name.slice(0, 200)
  registrationError.value = ''
  registrationOpen.value = true
}

async function saveRegistration(): Promise<void> {
  const row = registrationItem.value
  if (!row || registrationSaving.value || !registrationName.value.trim()) return
  registrationSaving.value = true
  registrationError.value = ''
  setBusy(row.id, true)
  try {
    const result = await registerStrategy(row.id, {
      name: registrationName.value.trim(),
    })
    items.value = items.value.map(item => item.id === row.id ? { ...item, ...result } : item)
    registrationOpen.value = false
    ElMessage.success(`${result.name} 已登记`)
  } catch (exc) {
    registrationError.value = actionError(exc, '登记失败')
  } finally {
    registrationSaving.value = false
    setBusy(row.id, false)
    await load(true)
  }
}

async function startRow(row: StrategyItem): Promise<void> {
  if (busyIds.value.has(row.id)) return
  if (row.dangerous) {
    try {
      await ElMessageBox.confirm(
        `启动 ${row.name} 会在本机起一个 Python 进程, 连接 TdxW.exe 并可能真实下单/发送预警。确认启动?`,
        '启动交易策略',
        { type: 'warning', confirmButtonText: '确认启动', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
  }
  setBusy(row.id, true)
  try {
    await startStrategy(row.id, { confirmDangerous: row.dangerous })
    ElMessage.success(`${row.name} 已启动`)
  } catch (e) {
    ElMessage.error(actionError(e, '启动失败'))
  } finally {
    setBusy(row.id, false)
    await load(true)
  }
}

async function stopRow(row: StrategyItem): Promise<void> {
  if (busyIds.value.has(row.id)) return
  try {
    await ElMessageBox.confirm(
      `停止 ${row.name}: 先请求策略自己收尾 (正常退出流程), ` +
        `${stopTimeoutSec.value} 秒内未退出则强制结束。`,
      '停止交易策略',
      { type: 'warning', confirmButtonText: '确认停止', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  setBusy(row.id, true)
  try {
    const result = await stopStrategy(row.id, { stopTimeoutSec: stopTimeoutSec.value })
    if (result.still_alive) {
      ElMessage.error(`${row.name} 仍在运行, 强制结束失败; 请重试或到任务管理器处理`)
    } else if (result.forced) {
      ElMessage.warning(`${row.name} 未在超时内退出, 已强制结束`)
    } else {
      ElMessage.success(`${row.name} 已停止`)
    }
  } catch (e) {
    ElMessage.error(actionError(e, '停止失败'))
  } finally {
    setBusy(row.id, false)
    await load(true)
  }
}

async function diagnoseRow(row: StrategyItem): Promise<void> {
  const generation = ++diagnosisGeneration
  diagnosisItem.value = row
  diagnosisOpen.value = true
  diagnosisLoading.value = true
  diagnosis.value = null
  diagnosisError.value = ''
  try {
    const result = await diagnoseStrategy(row.id)
    if (generation === diagnosisGeneration) diagnosis.value = result
  } catch (e) {
    if (generation === diagnosisGeneration) diagnosisError.value = actionError(e, '诊断失败')
  } finally {
    if (generation === diagnosisGeneration) diagnosisLoading.value = false
  }
}

async function restartDiagnosed(): Promise<void> {
  const row = diagnosisItem.value
  if (!row || !diagnosis.value?.can_restart || busyIds.value.has(row.id)) return
  try {
    await ElMessageBox.confirm(
      `重启 ${row.name}：先停止旧进程, ${stopTimeoutSec.value} 秒内未退出则强制终止, 再启动独立进程。` +
      (row.dangerous ? '此策略可能真实下单或发送预警。' : ''),
      '重启交易策略',
      { type: 'warning', confirmButtonText: '确认重启', cancelButtonText: '取消' },
    )
  } catch { return }
  setBusy(row.id, true)
  diagnosisLoading.value = true
  try {
    const result = await restartStrategy(row.id, {
      confirmDangerous: row.dangerous, stopTimeoutSec: stopTimeoutSec.value,
    })
    ElMessage.success(`${row.name} 已重新启动 (PID ${result.pid})，请查看日志确认连接`)
  } catch (e) {
    ElMessage.error(actionError(e, '重启失败'))
  } finally {
    setBusy(row.id, false)
    await load(true)
    await diagnoseRow(row)
  }
}

// -- 日志抽屉 ---------------------------------------------------------------

/** 新标签页打开策略目录里的参数编辑器 (config-editor.html)。 */
function openConfigEditor(row: StrategyItem): void {
  if (!row.config_editor) return
  window.open(strategyConfigEditorUrl(row.id), '_blank', 'noopener')
}

function openLogs(row: StrategyItem): void {
  logItem.value = row
  const choices = logSourceOptions(row)
  logSource.value = choices[0]?.value ?? 'auto'
  logLevel.value = ''
  drawerOpen.value = true
  void reloadLogs()
  startLogTimer()
}

async function reloadLogs(): Promise<void> {
  // 代际 +1: 在途的旧请求 (旧来源/旧策略) 回来后会被丢弃, 不会污染新内容。
  logGeneration += 1
  logLines.value = []
  logOffset.value = 0
  logSig.value = ''
  logPath.value = ''
  logTruncated.value = false
  logFailed.value = false
  await fetchLogs(true)
}

async function fetchLogs(reset: boolean): Promise<void> {
  const item = logItem.value
  if (!item) return
  if (logLoading.value) {
    // 重载不能被在途的增量请求吞掉: 记下来, 等它结束后立刻重读。
    if (reset) logReloadPending = true
    return
  }
  const generation = logGeneration
  logLoading.value = true
  try {
    const res = await getStrategyLogs(item.id, {
      source: logSource.value,
      lines: 300,
      offset: reset ? undefined : logOffset.value,
      sig: reset || !logSig.value ? undefined : logSig.value,
    })
    if (generation !== logGeneration || !drawerOpen.value) return
    // 文件被截断/重写后, 后端会从头重读 (offset 变小或 reset=true); 这时要整体
    // 替换, 否则整份日志会被追加一遍, 看起来像重复输出。
    const rotated = !reset && (res.reset === true || res.offset < logOffset.value)
    logLines.value =
      reset || rotated
        ? res.lines
        : [...logLines.value, ...res.lines].slice(-MAX_LOG_LINES)
    logOffset.value = res.offset
    logSig.value = res.sig ?? ''
    logPath.value = res.path ?? ''
    logTruncated.value = res.truncated
    logFailed.value = false
    if (follow.value) await scrollLogToBottom()
  } catch (e) {
    if (generation !== logGeneration) return
    // 出错不停定时器: 网关抖一下后下一轮自动恢复; 只在第一次失败时弹提示,
    // 避免每 2 秒刷一条。
    if (!logFailed.value) ElMessage.error(actionError(e, '日志读取失败'))
    logFailed.value = true
  } finally {
    logLoading.value = false
    if (logReloadPending) {
      logReloadPending = false
      void fetchLogs(true)
    }
  }
}

async function scrollLogToBottom(): Promise<void> {
  await nextTick()
  const box = logBox.value
  if (box) box.scrollTop = box.scrollHeight
}

function startLogTimer(): void {
  stopLogTimer()
  logTimer = setInterval(() => {
    if (!document.hidden && drawerOpen.value) void fetchLogs(false)
  }, LOG_POLL_MS)
}

function stopLogTimer(): void {
  if (logTimer !== null) {
    clearInterval(logTimer)
    logTimer = null
  }
}

function onDrawerClosed(): void {
  stopLogTimer()
  // 代际 +1: 关闭后才回来的在途请求直接丢弃。
  logGeneration += 1
  logReloadPending = false
  logItem.value = null
  logLines.value = []
  logSig.value = ''
  logFailed.value = false
}

// 打开"跟随"时立刻滚到底, 不用等下一轮日志轮询。
watch(follow, (on) => {
  if (on) void scrollLogToBottom()
})

// -- 生命周期 ---------------------------------------------------------------

onMounted(() => {
  void load()
  // 操作期间照样轮询: 停止要等策略收尾 (最长 stop_timeout_sec 秒), 冻结列表
  // 的话这一整段时间里页面还显示"运行中", 反而看不出正在停。
  listTimer = setInterval(() => {
    if (!document.hidden) void load(true)
  }, POLL_MS)
  // 每秒推进时钟, "N s 前刷新"才会随时间变化。
  clockTimer = setInterval(() => {
    now.value = Date.now()
  }, 1000)
})

onUnmounted(() => {
  if (listTimer !== null) clearInterval(listTimer)
  if (clockTimer !== null) clearInterval(clockTimer)
  stopLogTimer()
})
</script>

<style scoped>
.stg-registration-script { overflow-wrap: anywhere; font-family: ui-monospace, monospace; font-size: 12px; }
.stg-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}
.stg-toolbar :deep(.cfg-search-wrap) {
  flex: 1 1 240px;
  max-width: 360px;
}
.stg-status-filter {
  width: 118px;
  flex: none;
}
.stg-summary {
  font-size: 12px;
  color: var(--cfg-text-secondary, #64748b);
  /* 窄屏时允许换行, 不再把工具栏撑出视口; 单个统计项内部不拆开。 */
  min-width: 0;
}
.stg-summary b {
  color: var(--el-color-primary);
  font-variant-numeric: tabular-nums;
}
.stg-danger {
  color: var(--el-color-danger);
}
.stg-note {
  font-size: 12px;
  line-height: 1.6;
  color: var(--cfg-text-secondary, #64748b);
  padding: 6px 12px;
  margin-bottom: 10px;
  background: var(--cfg-bg-soft);
  border: 1px solid var(--cfg-border);
  border-radius: 6px;
}
.stg-note summary {
  cursor: pointer;
  user-select: none;
}
.stg-note summary:hover {
  color: var(--el-color-primary);
}
.stg-note summary:focus-visible {
  outline: 2px solid var(--el-color-primary-light-5);
  outline-offset: 2px;
}
.stg-note p {
  margin: 6px 0 2px;
}
/* 表格有最小内容宽度: 窄视口时在容器内横向滚动, 不把整页撑出视口。 */
.stg-table-wrap {
  overflow-x: auto;
}
.stg-table-wrap .stg-table {
  min-width: 760px;
}
.stg-status {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
}
.stg-uptime {
  font-size: 11px;
  color: var(--cfg-text-secondary, #64748b);
  font-variant-numeric: tabular-nums;
}
.stg-name-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.stg-name {
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.stg-script {
  font-size: 11px;
  color: var(--cfg-text-secondary, #64748b);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  margin-top: 2px;
}
.stg-lastlog {
  font-size: 12px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--el-text-color-regular);
}
.stg-muted {
  color: var(--cfg-text-secondary, #94a3b8);
  font-size: 12px;
}
.stg-exit {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
}
.stg-exit-time {
  font-size: 11px;
  color: var(--cfg-text-secondary, #64748b);
  font-variant-numeric: tabular-nums;
}
/* 操作列是 text 按钮 (无边框), 默认 hover 底色极淡, 几乎看不出可点。
   选中态用「浅色底 + 内描边」表达: 描边走 inset box-shadow 而不是 border,
   避免 hover 时按钮宽度变化把同行另一个按钮挤动。启动=主色, 停止=警示色,
   日志=中性灰; 按下再加深一档并下沉 1px。
   选择器带 .el-button + :not(.is-disabled) 是为了压过 Element Plus 自带的
   .el-button.is-text:not(.is-disabled):hover —— 只靠 class 顺序不可靠。 */
.stg-table :deep(.el-button.stg-op-btn:not(.is-disabled)) {
  border-radius: 5px;
  transition: background-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}
.stg-table :deep(.el-button.stg-op-btn:not(.is-disabled):hover) {
  background-color: var(--el-fill-color);
  box-shadow: inset 0 0 0 1px var(--el-border-color);
}
.stg-table :deep(.el-button.stg-op-btn:not(.is-disabled):active) {
  transform: translateY(1px);
}
.stg-table :deep(.el-button.stg-btn-start:not(.is-disabled):hover) {
  background-color: var(--el-color-primary-light-8);
  color: var(--el-color-primary);
  box-shadow: inset 0 0 0 1px var(--el-color-primary-light-5);
}
.stg-table :deep(.el-button.stg-btn-start:not(.is-disabled):active) {
  background-color: var(--el-color-primary-light-7);
}
.stg-table :deep(.el-button.stg-btn-stop:not(.is-disabled):hover) {
  background-color: var(--el-color-warning-light-8);
  color: var(--el-color-warning);
  box-shadow: inset 0 0 0 1px var(--el-color-warning-light-5);
}
.stg-table :deep(.el-button.stg-btn-stop:not(.is-disabled):active) {
  background-color: var(--el-color-warning-light-7);
}
.stg-table :deep(.el-button.stg-btn-logs:not(.is-disabled):hover) {
  background-color: var(--el-fill-color-dark);
  color: var(--el-text-color-primary);
  box-shadow: inset 0 0 0 1px var(--el-border-color-dark);
}
.stg-table :deep(.el-button.stg-btn-logs:not(.is-disabled):active) {
  background-color: var(--el-fill-color-darker);
}
/* 键盘 Tab 到按钮时同样要有"选中"的可见反馈: 用外描边, 与 hover 的内描边
   区分开, 两者同时出现也不糊。 */
.stg-table :deep(.el-button.stg-op-btn:focus-visible) {
  outline: 2px solid var(--el-color-primary-light-5);
  outline-offset: 1px;
}
.stg-log-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
  flex: none;
}
.stg-log-source {
  width: 120px;
}
.stg-log-level {
  width: 120px;
}
.stg-download {
  margin-left: auto;
  font-size: 12px;
  color: var(--el-color-primary);
  text-decoration: none;
}
.stg-download:hover {
  text-decoration: underline;
}
.stg-log-warn {
  margin-bottom: 10px;
  flex: none;
}
/* 抽屉正文改成纵向 flex: 日志框吃掉剩余高度。原来的 100vh 计算式在
   共享日志横幅多占两行时会把底部的行数/字节数顶出视口。 */
:deep(.el-drawer) {
  max-width: 92vw;
}
:deep(.el-drawer__body) {
  display: flex;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
}
.stg-log-box {
  flex: 1 1 auto;
  min-height: 120px;
  overflow: auto;
  background: var(--el-fill-color-lighter);
  border: 1px solid var(--cfg-border);
  border-radius: 6px;
  padding: 8px 10px;
}
.stg-log {
  margin: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.55;
  white-space: pre-wrap;
  /* 不用 break-all: 它会把 tdx_tking.log 从中间劈开, 读日志时很难扫。 */
  overflow-wrap: anywhere;
  color: var(--el-text-color-regular);
}
.stg-log-empty {
  font-size: 12px;
  color: var(--cfg-text-secondary, #94a3b8);
  padding: 12px 0;
}
.stg-log-foot {
  margin-top: 6px;
  font-size: 11px;
  color: var(--cfg-text-secondary, #94a3b8);
  font-variant-numeric: tabular-nums;
  flex: none;
}
.stg-log-filtered {
  color: var(--el-color-warning);
  cursor: help;
}
/* 路径是按钮: 点击复制。去掉按钮默认外观, 保留文字样式, hover/focus 给反馈。 */
.stg-log-path {
  display: block;
  max-width: 100%;
  margin: 2px 0 0;
  padding: 0;
  border: 0;
  background: none;
  text-align: left;
  cursor: pointer;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  color: var(--cfg-text-secondary, #94a3b8);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.stg-log-path:hover {
  color: var(--el-color-primary);
  text-decoration: underline;
}
.stg-log-path:focus-visible {
  outline: 2px solid var(--el-color-primary-light-5);
  outline-offset: 1px;
}
</style>
