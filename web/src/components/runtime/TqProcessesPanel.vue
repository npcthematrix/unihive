<template>
  <el-card shadow="never" class="panel-card tq-processes">
    <template #header>
      <div class="card-toolbar">
        <h2 class="card-title">
          TQ策略进程
          <small class="sub">{{ snapshotText }}</small>
        </h2>
        <router-link class="tq-manage" to="/tdx-strategies">管理策略与诊断 →</router-link>
      </div>
    </template>

    <el-alert v-if="error" type="error" :title="error" show-icon :closable="false"
      :description="sampledAt === null ? '尚未获取到进程清单，请点击页头立即刷新重试。' : '下表保留上次成功快照，当前进程状态尚未确认。'" />
    <el-alert v-else-if="stale" type="warning" title="进程快照长时间未更新"
      description="下表为历史快照，请点击页头立即刷新。" show-icon :closable="false" />
    <!-- 请求失败时 registryErrors 仍是上一份快照的结论, 不能当作当前注册表状态展示 -->
    <el-alert v-if="!error && registryErrors.length" type="warning" title="策略注册表存在问题"
      :description="registryErrors.join('；')" show-icon :closable="false" />

    <!-- 摘要格同时是筛选器: 点一下只看该桶, 再点一下回到全部。 -->
    <div class="sum-grid tq-summary" role="group" aria-label="按状态筛选策略">
      <button
        v-for="cell in summary"
        :key="cell.bucket"
        type="button"
        class="sum-cell tq-sum-cell"
        :class="{ 'is-active': bucket === cell.bucket }"
        :aria-pressed="bucket === cell.bucket"
        :title="cell.hint"
        @click="toggleBucket(cell.bucket)"
      >
        <span class="sum-num" :class="{ 'tq-warning': cell.warning && !error && !stale }">
          {{ sampledAt === null ? '—' : cell.value }}
        </span>
        <span class="sum-label">{{ cell.label }}</span>
      </button>
    </div>
    <p class="tq-meta tq-note">进程存活不代表行情连接或业务线程正常；本表与「TQ量化策略管理」共用进程清单，包含已停止策略，日志与诊断请前往策略管理。</p>

    <div class="tq-filter">
      <CfgSearchInput v-model="search" placeholder="按名称 / 脚本 / id 筛选…" aria-label="筛选 TQ 策略" />
      <el-tag v-if="frozen" size="small" type="warning" effect="plain"
        title="自动刷新已关闭，下表不会自行更新；点页头「立即刷新」或打开自动刷新">
        已冻结 {{ formatDuration(ageSec) }}
      </el-tag>
    </div>

    <el-table v-loading="loading && sampledAt === null" :data="visibleItems" row-key="id"
      :empty-text="emptyText" class="tq-table">
      <el-table-column label="状态" width="118">
        <template #default="{ row }">
          <el-tag size="small" effect="plain" disable-transitions
            :type="error || stale ? 'info' : statusBadge(row.status).type"
            :title="error || stale ? '历史快照，当前状态尚未确认' : statusHint(row.status)">{{ statusBadge(row.status).text }}</el-tag>
          <div v-if="row.uptime_sec !== null" class="tq-sub">已运行 {{ formatDuration(row.uptime_sec) }}</div>
        </template>
      </el-table-column>
      <el-table-column label="策略" min-width="220">
        <template #default="{ row }">
          <div class="tq-name" :title="row.description || row.name">
            <span>{{ row.name }}</span>
            <el-tag v-if="row.dangerous" size="small" type="danger" effect="plain"
              title="启动前需要二次确认: 会连 TdxW 并可能真实下单">危险</el-tag>
            <el-tag v-if="!row.registered" size="small" type="warning" effect="plain"
              title="仅由扫描目录发现, 未在 strategies.yaml 登记 (默认按危险策略处理)">未登记</el-tag>
          </div>
          <div class="tq-script" :title="row.script">
            {{ scriptName(row.script) }}<template v-if="row.pid"> · PID {{ row.pid }}</template>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="最近日志" min-width="260" show-overflow-tooltip>
        <template #default="{ row }">{{ row.last_log_line || '暂无日志' }}</template>
      </el-table-column>
      <el-table-column label="上次退出" width="132">
        <template #default="{ row }">
          <div class="tq-exit" :title="exitHint(row)">
            <span :class="{ 'tq-warning': row.status === 'crashed' && !error && !stale }">{{ exitSummary(row) }}</span>
            <span v-if="row.exited_at" class="tq-exit-time">{{ formatClock(row.exited_at) }}</span>
          </div>
        </template>
      </el-table-column>
    </el-table>
  </el-card>
</template>

<script setup lang="ts">
import { computed, ref, toRef } from 'vue'
import { useTqProcesses } from '@/composables/useTqProcesses'
import { POLL_INTERVAL_SEC } from '@/constants/time'
import CfgSearchInput from '@/views/config/CfgSearchInput.vue'
import {
  exitHint, exitSummary, filterByBucket, filterStrategies, formatClock, formatDuration,
  scriptName, sortStrategies, statusBadge, statusHint, summarize, type StrategyBucket,
} from '@/views/strategy/format'

const props = defineProps<{ active: boolean; autoRefresh: boolean; nowSec: number }>()
const { items, registryErrors, loading, error, sampledAt, ageSec, stale, refreshLabel, refresh } = useTqProcesses(
  toRef(props, 'active'), toRef(props, 'autoRefresh'), toRef(props, 'nowSec'),
)
const search = ref('')
const bucket = ref<StrategyBucket>('all')
const visibleItems = computed(() =>
  sortStrategies(filterByBucket(filterStrategies(items.value, search.value), bucket.value)),
)

/** 摘要与表格同源 (summarize), 每格自带筛选桶, 点格子即按该桶过滤。 */
const summary = computed(() => {
  const s = summarize(items.value)
  return [
    { bucket: 'all' as const, label: '策略总数', value: s.total, warning: false, hint: '显示全部策略' },
    { bucket: 'alive' as const, label: '存活进程', value: s.alive, warning: false, hint: '只看本网关持有的运行中 / 停止中进程' },
    { bucket: 'orphan' as const, label: '跨网关存活', value: s.orphan, warning: false, hint: '只看上个网关实例留下、当前仍存活的进程' },
    { bucket: 'stopped' as const, label: '已停止', value: s.stopped, warning: false, hint: '只看已停止的策略' },
    { bucket: 'crashed' as const, label: '异常退出', value: s.crashed, warning: true, hint: '只看异常退出的策略' },
  ]
})

function toggleBucket(next: StrategyBucket): void {
  bucket.value = bucket.value === next ? 'all' : next
}

/** 自动刷新关闭 = 快照冻结; 与 error/stale 区分, 后者是「本该更新却没更新」。 */
const frozen = computed(() => !props.autoRefresh && sampledAt.value !== null)

const snapshotText = computed(() => {
  if (sampledAt.value === null) return loading.value ? '正在获取快照…' : '尚未获取快照'
  const at = `快照 ${formatClock(sampledAt.value)}`
  return props.autoRefresh ? `${at} · 每 ${POLL_INTERVAL_SEC} 秒刷新` : `${at} · 自动刷新已关闭`
})

const emptyText = computed(() => {
  if (error.value && sampledAt.value === null) return '进程清单加载失败'
  if (sampledAt.value === null) return '加载中…'
  const total = items.value.length
  if (!total) return '暂无策略，请在策略管理中配置扫描目录'
  if (bucket.value === 'all') return `没有匹配的策略（共 ${total} 条，换个关键字试试）`
  const label = summary.value.find((cell) => cell.bucket === bucket.value)?.label ?? '当前筛选'
  return `「${label}」下没有策略（共 ${total} 条，点「策略总数」显示全部）`
})

defineExpose({ refresh, loading, error, ageSec, stale, refreshLabel })
</script>

<style scoped>
.tq-manage { font-size: 13px; color: var(--el-color-primary); text-decoration: none; }
.tq-manage:hover { text-decoration: underline; }
.tq-summary { margin: 16px 0 10px; }
/* 摘要格做成按钮: 沿用 .sum-cell 的视觉, 只补按钮默认样式的重置与选中态 */
.tq-sum-cell { border: 0; font: inherit; color: inherit; text-align: left; cursor: pointer; }
.tq-sum-cell:hover { background: var(--el-fill-color); }
.tq-sum-cell.is-active { box-shadow: inset 0 0 0 1px var(--el-color-primary); }
.tq-sum-cell:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: 2px; }
.tq-warning { color: var(--el-color-danger); }
.tq-note { margin: 0 0 12px; line-height: 1.7; }
.tq-filter { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.tq-filter :deep(.cfg-search-wrap) { flex: 1 1 240px; max-width: 360px; }
.tq-meta, .tq-script { color: var(--el-text-color-secondary); font-size: 12px; }
.tq-script { font-family: ui-monospace, monospace; margin-top: 4px; }
.tq-name { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.tq-sub { margin-top: 4px; font-size: 12px; color: var(--el-text-color-secondary); font-variant-numeric: tabular-nums; }
.tq-exit { display: flex; flex-direction: column; gap: 2px; }
.tq-exit-time { font-size: 12px; color: var(--el-text-color-secondary); font-variant-numeric: tabular-nums; }
.tq-table { width: 100%; font-variant-numeric: tabular-nums; }
.tq-processes :deep(.el-alert) { margin-bottom: 12px; }
</style>
