<template>
  <el-card shadow="never" class="panel-card">
    <template #header>
      <div class="error-toolbar">
        <h2 class="card-title">错误跟踪
          <small class="sub">MCP 工具调用失败记录 (含入参, 已截断)</small>
        </h2>
        <el-button size="small" :loading="loading" @click="onManualRefresh">刷新</el-button>
      </div>
    </template>

    <!-- 摘要 — .sum-grid/.sum-cell/.sum-num/.sum-label 与「上游总览」共用 (styles/main.css)。
         第三格分母是本次请求的条数上限 (服务端已按筛选条件过滤); 第四格横排占两列。 -->
    <div class="sum-grid error-summary">
      <div class="sum-cell">
        <span class="sum-num">{{ inMemory }}</span>
        <span class="sum-label">近期 (待落盘)</span>
      </div>
      <div class="sum-cell">
        <span class="sum-num">{{ inDb }}</span>
        <span class="sum-label">历史库</span>
      </div>
      <div class="sum-cell">
        <span class="sum-num">{{ items.length }}</span>
        <span class="sum-label">显示 / 上限 {{ limit }}</span>
      </div>
      <div class="sum-cell wide">
        <span class="sum-label">最近错误</span>
        <span class="summary-value">{{ latestLabel }}</span>
      </div>
    </div>

    <!-- 类别分布: 当前结果里各类错误各多少条, 点击即按该类筛选 -->
    <div v-if="kindCounts.length" class="kind-dist">
      <span class="kind-dist-title">类别分布</span>
      <el-tag
        v-for="c in kindCounts"
        :key="c.kind"
        :type="kindTagType(c.kind)"
        :effect="kindFilter === c.kind ? 'dark' : 'plain'"
        size="small"
        class="kind-chip"
        @click="toggleKind(c.kind)"
      >{{ kindLabel(c.kind) }} · {{ c.count }}</el-tag>
    </div>

    <el-alert
      v-if="loadError"
      :title="loadError"
      type="warning"
      :closable="false"
      show-icon
      class="error-load-alert"
    />

    <!-- 选了「含历史」而库里一条都没有 (近期错误还没攒够落盘阈值)。
         history_available 在这里帮不上忙 —— 后端算的是 `in_db > 0 or history`,
         history=true 时恒为真, 所以用 in_db === 0 判断。 -->
    <el-alert
      v-if="historyEmpty"
      type="info"
      :title="`历史库暂无落盘记录 (近期错误累计 ${flushThreshold} 条后会批量写入), 下面列出的是近期记录`"
      :closable="false"
      show-icon
      class="error-load-alert"
    />

    <!-- 筛选栏: 服务端筛选, 切换后重新拉取 -->
    <div class="filter-bar">
      <el-radio-group v-model="scope" size="small">
        <el-radio-button value="recent">近期</el-radio-button>
        <el-radio-button value="history">含历史</el-radio-button>
      </el-radio-group>
      <el-select
        v-model="kindFilter"
        size="small"
        placeholder="全部类别"
        clearable
        class="kind-filter"
      >
        <el-option
          v-for="k in KIND_OPTIONS"
          :key="k.value"
          :label="k.label"
          :value="k.value"
        />
      </el-select>
      <el-select
        v-model="toolFilter"
        size="small"
        placeholder="全部工具"
        clearable
        filterable
        class="tool-filter"
      >
        <el-option
          v-for="t in toolOptions"
          :key="t"
          :label="t"
          :value="t"
        />
      </el-select>
      <el-select v-model="limit" size="small" class="limit-filter">
        <el-option
          v-for="n in LIMIT_OPTIONS"
          :key="n"
          :label="`最近 ${n} 条`"
          :value="n"
        />
      </el-select>
      <el-button
        v-if="hasFilter"
        size="small"
        link
        type="primary"
        @click="clearFilters"
      >清除筛选</el-button>
    </div>

    <el-table
      :data="items"
      v-loading="loading"
      class="error-table"
      row-key="rowKey"
      size="small"
      :max-height="TABLE_MAX_HEIGHT"
      :empty-text="emptyText"
      stripe
    >
      <el-table-column type="expand">
        <template #default="{ row }">
          <div class="hops-detail">
            <p v-if="!row.hops.length" class="hops-empty">无逐跳信息</p>
            <table v-else class="hops-table">
              <thead>
                <tr>
                  <th>上游</th>
                  <th>结果</th>
                  <th>耗时</th>
                  <th>错误</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(h, i) in row.hops" :key="i">
                  <td class="hop-source">{{ h.source }}</td>
                  <td>
                    <el-tag
                      :type="hopTagType(h)"
                      size="small"
                      effect="plain"
                    >{{ hopLabel(h) }}</el-tag>
                  </td>
                  <td class="hop-duration">{{ formatDuration(h.duration_ms) }}</td>
                  <td class="hop-error">{{ h.error || '—' }}</td>
                </tr>
              </tbody>
            </table>

            <!-- 完整错误 (表格里只显示两行) -->
            <div class="detail-block">
              <div class="detail-head">
                <p class="detail-title">完整错误</p>
                <el-button size="small" link type="primary" @click="onCopyError(row)">复制</el-button>
              </div>
              <pre class="detail-pre">{{ row.error || '—' }}</pre>
            </div>

            <!-- 传入参数 (便于复现) -->
            <div v-if="hasParams(row.params)" class="detail-block">
              <div class="detail-head">
                <p class="detail-title">传入参数</p>
                <el-button size="small" link type="primary" @click="onCopyParams(row)">复制</el-button>
              </div>
              <pre class="detail-pre">{{ formatParams(row.params) }}</pre>
            </div>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="时间" width="170">
        <template #default="{ row }">{{ formatTs(row.ts) }}</template>
      </el-table-column>
      <el-table-column label="类别" width="120">
        <template #default="{ row }">
          <el-tag
            v-if="row.error_kind"
            :type="kindTagType(row.error_kind)"
            size="small"
            effect="light"
          >{{ kindLabel(row.error_kind) }}</el-tag>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="工具" prop="tool" min-width="200" show-overflow-tooltip>
        <template #default="{ row }">
          <span class="tool-name">{{ row.tool }}</span>
        </template>
      </el-table-column>
      <el-table-column label="最终上游" width="120">
        <template #default="{ row }">
          <el-tag v-if="row.source" size="small" effect="plain">{{ row.source }}</el-tag>
          <el-tag v-else size="small" type="danger" effect="plain">全链失败</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="链路耗时" width="100" align="right">
        <template #default="{ row }">
          <span class="num">{{ formatDuration(chainDuration(row)) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="错误" min-width="280">
        <template #default="{ row }">
          <span class="error-msg" :title="row.error">{{ row.error }}</span>
        </template>
      </el-table-column>
    </el-table>

    <p class="error-hint">
      记录由网关在工具调用失败时自动写入 (含已截断的入参, 便于复现)。类别 / 工具筛选由服务端完成,
      「条数」是筛选后的返回上限。近期内存 {{ inMemory }}/{{ memoryCap }}, 累计
      {{ flushThreshold }} 条后后台批量落盘 SQLite, 网关停止时残留记录也会落盘；库内上限
      {{ dbCap }} 条, 超出按 LRU 淘汰。「链路耗时」为各跳耗时之和 (网关未记录整体耗时)。
    </p>
  </el-card>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { errorMessage, isCanceledError } from '@/api/client'
import { POLL_INTERVAL_MS } from '@/constants/time'
import { copyText } from '@/utils/clipboard'
import {
  getErrors,
  type ErrorItem,
} from '@/api/errors'

/**
 * 错误跟踪面板。自带轻量轮询: 仅在所在 tab 激活时拉取, 离开停止。
 * 与 PipelinePanel 的快采模式同款, 避免父视图多一路请求。
 * 轮询同时受页头「自动刷新」开关约束。
 *
 * 请求策略: 新请求总是取消在途的旧请求 (切换 scope / 筛选 / 条数立即生效, 不会被
 * 轮询吞掉); 轮询静默更新 (不弹 loading 遮罩, 失败也不清空已有数据), 只有首次加载、
 * 手动刷新和筛选变化才显示 loading。
 */
const props = defineProps<{ active: boolean; autoRefresh: boolean }>()

type RowItem = ErrorItem & { rowKey: string }

const LIMIT_OPTIONS = [100, 200, 500] as const
/** 表格最大高度, 超出内部滚动 (表头固定), 与缓存页一致。 */
const TABLE_MAX_HEIGHT = 520

const loading = ref(false)
const loadError = ref('')
const items = ref<RowItem[]>([])
const serverTools = ref<string[]>([])
const inMemory = ref(0)
const inDb = ref(0)
// 后端容量常量: 从 API 响应中读取 (后端调整后前端自动跟进)
const memoryCap = ref(200)
const flushThreshold = ref(150)
const dbCap = ref(5000)
const scope = ref<'recent' | 'history'>('recent')
const toolFilter = ref('')
const kindFilter = ref('')
const limit = ref<number>(LIMIT_OPTIONS[0])

/** 类别下拉选项 (与后端 ErrorKind 对齐)。 */
const KIND_OPTIONS = [
  { value: 'invalid_request', label: '参数错误' },
  { value: 'upstream_unavailable', label: '数据源不可用' },
  { value: 'timeout', label: '超时' },
  { value: 'rate_limited', label: '限流' },
  { value: 'no_data', label: '无数据' },
  { value: 'internal_error', label: '内部错误' },
] as const

let timer: ReturnType<typeof setInterval> | null = null
let controller: AbortController | null = null
/** 请求序号: 只有最新一次请求的收尾才能清 loading / 写结果。 */
let latestSeq = 0

/**
 * 稳定行 key: ts (毫秒, 内存与库一致) + tool + route_key + 错误前缀; 极端情况下
 * 同毫秒同工具同错误的重复项追加序号, 保证 el-table 展开状态不串行。
 */
function buildRowKeys(list: ErrorItem[]): RowItem[] {
  const seen = new Map<string, number>()
  return list.map((it) => {
    const base = `${it.ts}|${it.tool}|${it.route_key}|${(it.error ?? '').slice(0, 64)}`
    const n = seen.get(base) ?? 0
    seen.set(base, n + 1)
    return { ...it, rowKey: n === 0 ? base : `${base}#${n}` }
  })
}

async function refresh(opts: { silent?: boolean } = {}) {
  controller?.abort()
  const ac = new AbortController()
  controller = ac
  const seq = ++latestSeq
  if (!opts.silent) loading.value = true
  try {
    const resp = await getErrors({
      limit: limit.value,
      history: scope.value === 'history',
      tool: toolFilter.value || undefined,
      kind: kindFilter.value || undefined,
      signal: ac.signal,
    })
    if (seq !== latestSeq) return
    items.value = buildRowKeys(resp.items)
    serverTools.value = resp.tools ?? []
    inMemory.value = resp.in_memory
    inDb.value = resp.in_db
    if (resp.memory_cap) memoryCap.value = resp.memory_cap
    if (resp.flush_threshold) flushThreshold.value = resp.flush_threshold
    if (resp.db_cap) dbCap.value = resp.db_cap
    loadError.value = ''
  } catch (e: unknown) {
    // 被新请求或卸载取消: 不是错误, 也不能覆盖新请求的状态
    if (isCanceledError(e) || seq !== latestSeq) return
    loadError.value = errorMessage(e, '错误记录拉取失败')
  } finally {
    if (seq === latestSeq) loading.value = false
  }
}

function onManualRefresh() {
  void refresh()
}

/** 工具下拉: 服务端给的全集; 旧后端无此字段时退回当前结果; 已选项始终保留。 */
const toolOptions = computed(() => {
  const s = new Set<string>(serverTools.value)
  if (!s.size) for (const it of items.value) s.add(it.tool)
  if (toolFilter.value) s.add(toolFilter.value)
  return [...s].sort()
})

const hasFilter = computed(() => !!toolFilter.value || !!kindFilter.value)

const emptyText = computed(() => {
  if (loading.value) return '加载中…'
  return hasFilter.value ? '没有符合当前筛选条件的错误' : '暂无错误记录'
})

function clearFilters() {
  toolFilter.value = ''
  kindFilter.value = ''
}

function toggleKind(kind: string) {
  kindFilter.value = kindFilter.value === kind ? '' : kind
}

/** 当前结果里各类别条数 (降序); 按类别筛选后只剩所选类别。 */
const kindCounts = computed(() => {
  const m = new Map<string, number>()
  for (const it of items.value) {
    const k = it.error_kind
    if (k) m.set(k, (m.get(k) ?? 0) + 1)
  }
  return [...m.entries()]
    .map(([kind, count]) => ({ kind, count }))
    .sort((a, b) => b.count - a.count)
})

/** 最近一条: 取当前结果里最新的 (服务端已按筛选条件过滤, 与表格一致)。 */
const latestLabel = computed(() => {
  const rows = items.value
  if (!rows.length) return '—'
  const newest = rows.reduce((a, b) => (b.ts_epoch > a.ts_epoch ? b : a))
  return formatTs(newest.ts)
})

/** 「含历史」但库为空 —— 需要说出来, 否则用户以为看的是历史。 */
const historyEmpty = computed(() => scope.value === 'history' && inDb.value === 0)

function formatTs(ts: string): string {
  // 后端给 UTC ISO 毫秒 (带 Z 后缀); 但 SQLite 行的 ts 列可能缺时区后缀,
  // new Date() 会把无后缀的 ISO 当本地时间 → 偏移 8 小时。
  // 判"已带时区"要看结尾的完整偏移量, 没带才补 Z。
  const normalized = /(Z|[+-]\d{2}:?\d{2})$/.test(ts) ? ts : ts + 'Z'
  const d = new Date(normalized)
  if (Number.isNaN(d.getTime())) return ts
  const pad = (n: number) => String(n).padStart(2, '0')
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  )
}

/** 耗时为空显示「—」, 不再拼出「— ms」。 */
function formatDuration(ms: number | null | undefined): string {
  return typeof ms === 'number' && Number.isFinite(ms) ? `${ms} ms` : '—'
}

/**
 * 链路耗时: 各跳 duration_ms 之和。顶层 duration_ms 当前恒为 0 (网关不持单调用计时),
 * 所以这里不用它; 所有跳都没有耗时时返回 null。
 */
function chainDuration(row: ErrorItem): number | null {
  let total = 0
  let any = false
  for (const h of row.hops) {
    if (typeof h.duration_ms === 'number' && Number.isFinite(h.duration_ms)) {
      total += h.duration_ms
      any = true
    }
  }
  if (any) return total
  return row.duration_ms > 0 ? row.duration_ms : null
}

function hopTagType(h: ErrorItem['hops'][number]) {
  if (h.success === true) return 'success'
  if (h.success === false) return 'danger'
  return 'info'
}
function hopLabel(h: ErrorItem['hops'][number]) {
  if (h.success === true) return '成功'
  if (h.success === false) return '失败'
  return '—'
}

/** 类别 → el-tag 类型 (颜色)。 */
function kindTagType(kind: string) {
  switch (kind) {
    case 'invalid_request':
    case 'rate_limited':
      return 'warning'
    case 'timeout':
    case 'no_data':
      return 'info'
    default:
      return 'danger' // upstream_unavailable / internal_error
  }
}

/** 类别 → 中文标签。 */
function kindLabel(kind: string): string {
  const found = KIND_OPTIONS.find((k) => k.value === kind)
  return found ? found.label : kind
}

/** params 是否有内容可展示。 */
function hasParams(params: unknown): boolean {
  return (
    !!params &&
    typeof params === 'object' &&
    Object.keys(params as Record<string, unknown>).length > 0
  )
}

/** 把入参渲染成缩进 JSON (已是截断后的安全值)。 */
function formatParams(params: unknown): string {
  try {
    return JSON.stringify(params, null, 2)
  } catch {
    return String(params)
  }
}

function onCopyParams(row: ErrorItem) {
  void copyText(formatParams(row.params), '入参已复制')
}

function onCopyError(row: ErrorItem) {
  void copyText(row.error ?? '', '错误信息已复制')
}

/** scope / 筛选 / 条数变化: 立即重新拉取 (会取消在途请求, 不会被轮询吞掉)。 */
watch([scope, toolFilter, kindFilter, limit], () => {
  void refresh()
})

function stopTimer() {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
}

/**
 * 激活即拉一次 (进入标签总该有数据, 不看开关); 开关开着才挂轮询。
 * 轮询回调内跳过隐藏页, 与主轮询 (useGatewayRuntime) 同策略; 轮询静默更新。
 */
watch(
  () => [props.active, props.autoRefresh] as const,
  ([active, auto]) => {
    stopTimer()
    if (!active) return
    void refresh()
    if (!auto) return
    timer = setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return
      void refresh({ silent: true })
    }, POLL_INTERVAL_MS)
  },
  { immediate: true },
)

/** 切回前台时立即补一次, 不必等下一个轮询周期。 */
function onVisibilityChange() {
  if (document.hidden || !props.active || !props.autoRefresh) return
  void refresh({ silent: true })
}

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  stopTimer()
  document.removeEventListener('visibilitychange', onVisibilityChange)
  controller?.abort()
})
</script>

<style scoped>
/* .panel-card 圆角 / .error-toolbar / .card-title / .sub 已收敛到
   styles/main.css (全局)。 */

/* 格子本体 (.sum-grid/.sum-cell/.sum-num/.sum-label) 在 styles/main.css, 与「上游总览」共用。 */
.error-summary {
  margin-bottom: 12px;
}

.error-summary .sum-num {
  color: var(--el-color-primary);
}

/* 第四格是横排文案 (标签 + 19 字符时间), 占两列; 挤在四分之一宽里会折行。 */
.error-summary .wide {
  grid-column: span 2;
  flex-direction: row;
  align-items: center;
  gap: 8px;
}

.summary-value {
  font-size: 13px;
  color: var(--el-text-color-primary);
  white-space: nowrap;
}

.kind-dist {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}

.kind-dist-title {
  font-size: 12px;
  color: var(--el-text-color-regular);
}

.kind-chip {
  cursor: pointer;
}

.error-load-alert {
  margin-bottom: 12px;
}

.filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}

.tool-filter {
  width: 220px;
}

.kind-filter {
  width: 150px;
}

.limit-filter {
  width: 120px;
}

/* 窄屏工具栏控件收缩, 避免换行后独占整行 */
@media (max-width: 768px) {
  .tool-filter,
  .kind-filter,
  .limit-filter {
    width: auto;
    flex: 1 1 120px;
  }
}

.tool-name {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12.5px;
}

.num {
  font-variant-numeric: tabular-nums;
  font-size: 12.5px;
}

.error-msg {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  font-size: 12.5px;
  color: var(--el-text-color-regular);
}

/* 对比度: 占位灰 (~2.3:1) 不用于有意义的文字, 统一用 regular 正文色。 */
.muted {
  color: var(--el-text-color-regular);
  font-size: 12px;
}

.hops-detail {
  padding: 8px 12px;
}

.hops-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}

.hops-table th,
.hops-table td {
  text-align: left;
  padding: 6px 10px;
  border-bottom: 1px solid var(--el-border-color-lighter);
  vertical-align: top;
}

.hops-table th {
  color: var(--el-text-color-regular);
  font-weight: 600;
  width: auto;
}

.hop-source {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  white-space: nowrap;
}

.hop-duration {
  white-space: nowrap;
  color: var(--el-text-color-regular);
  font-variant-numeric: tabular-nums;
}

.hop-error {
  color: var(--el-text-color-regular);
}

.hops-empty {
  margin: 0;
  color: var(--el-text-color-regular);
  font-size: 12px;
}

.detail-block {
  margin-top: 12px;
}

.detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 4px;
}

.detail-title {
  margin: 0;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-regular);
}

.detail-pre {
  margin: 0;
  padding: 8px 10px;
  background: var(--el-fill-color-light);
  border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-regular);
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 240px;
  overflow: auto;
}

.error-hint {
  margin: 10px 2px 0;
  font-size: 12px;
  color: var(--el-text-color-regular);
}

@media (max-width: 768px) {
  .error-summary {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  /* 两列时横排那格独占一整行, 否则 span 2 正好占满、与上面两格挤成一行 */
  .error-summary .wide {
    grid-column: 1 / -1;
  }
}
</style>
