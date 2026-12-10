<template>
  <el-card shadow="never" class="panel-card">
    <template #header>
      <div class="card-toolbar">
        <h2 class="card-title">
          上游总览
          <span v-if="snapshotText" class="snapshot-text">{{ snapshotText }}</span>
        </h2>
        <div class="toolbar-actions">
          <el-button
            :icon="Refresh"
            :loading="loading"
            size="small"
            @click="emit('refresh')"
          >刷新</el-button>
        </div>
      </div>
    </template>

    <!-- 汇总计数 — 由 rows + rowStatus 派生, 与下方表格/过滤片同源 (不再读后端 summary)。
         .sum-grid/.sum-cell/.sum-num/.sum-label 与「错误跟踪」共用 (styles/main.css)。
         状态由色点 + 文字表达, 数字本身一律用正文色 (success/warning 在白底对比度不足)。 -->
    <div class="sum-grid summary-grid">
      <div v-for="card in summaryCards" :key="card.key" class="sum-cell" :title="card.hint">
        <span class="sum-num">{{ card.value ?? '—' }}</span>
        <span class="sum-label">
          <span
            v-if="card.dot"
            class="status-dot"
            :class="'status-' + card.dot"
            aria-hidden="true"
          />
          {{ card.label }}
        </span>
      </div>
    </div>

    <!-- 过滤: 异常 = 已启用但不可用; 主动禁用的上游单列, 不再混进异常 -->
    <el-radio-group v-model="filter" size="small" class="filter-chips" aria-label="上游状态过滤">
      <el-radio-button value="all">
        全部 <span class="chip-count">{{ filterCounts.all }}</span>
      </el-radio-button>
      <el-radio-button value="healthy">
        正常 <span class="chip-count">{{ filterCounts.healthy }}</span>
      </el-radio-button>
      <el-radio-button value="unhealthy">
        异常 <span class="chip-count">{{ filterCounts.unhealthy }}</span>
      </el-radio-button>
      <el-radio-button value="disabled">
        已禁用 <span class="chip-count">{{ filterCounts.disabled }}</span>
      </el-radio-button>
    </el-radio-group>

    <!-- 上游表: 固定列 (类型/状态/延迟) 压窄, 富余宽度交给「上游」与「说明」两个
         min-width 列。el-table__body-wrapper 自带横向滚动, 窄屏下内容始终可达。
         错误信息并入「说明」列 (原 48px 图标列只有 hover 才可见, 触屏/键盘读不到)。 -->
    <el-table
      v-loading="loading"
      :data="sortedRows"
      size="small"
      :empty-text="emptyText"
      @sort-change="onSortChange"
    >
      <el-table-column
        prop="name"
        label="上游"
        sortable="custom"
        :sort-orders="['ascending', 'descending', null]"
        min-width="160"
        show-overflow-tooltip
      >
        <template #default="{ row }">
          <span class="ups-name">{{ displayName(row.name) }}</span>
        </template>
      </el-table-column>
      <!-- tag 会把不认识的类型原样打出来; :title 保证后端原始 type id 永远可悬停取回。 -->
      <el-table-column label="类型" width="88">
        <template #default="{ row }">
          <el-tag size="small" effect="plain" round :title="row.type">
            {{ typeText(row.type) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column
        prop="status"
        label="状态"
        sortable="custom"
        :sort-orders="['ascending', 'descending', null]"
        width="92"
      >
        <!-- 徽标一律走 rowStatus() (以 enabled 为准)。状态点 aria-hidden, 旁边的中文
             状态文字才是非颜色通道。 -->
        <template #default="{ row }">
          <span class="status-badge" :class="'b-' + rowStatus(row)">
            <span
              class="status-dot"
              :class="'status-' + rowStatus(row)"
              aria-hidden="true"
            />
            {{ STATUS_TEXT[rowStatus(row)] ?? '未知' }}
          </span>
        </template>
      </el-table-column>
      <!-- prop 必须是行上真实存在的字段 (latency_ms)。 -->
      <el-table-column
        prop="latency_ms"
        label="延迟"
        sortable="custom"
        :sort-orders="['ascending', 'descending', null]"
        width="88"
        align="right"
      >
        <template #default="{ row }">
          <span v-if="latencyKind(row) === 'disabled'" class="latency-cell">—</span>
          <span v-else-if="latencyKind(row) === 'local'" class="latency-cell">本地</span>
          <span v-else-if="latencyKind(row) === 'unprobed'" class="latency-cell">未探测</span>
          <span v-else class="latency-cell">
            <span
              v-if="latencyLevel(row.latency_ms) !== 'none'"
              class="lat-dot"
              :class="'lat-' + latencyLevel(row.latency_ms)"
              aria-hidden="true"
            />{{ row.latency_ms }}<span class="ms">ms</span>
          </span>
        </template>
      </el-table-column>
      <el-table-column label="说明 / 最近错误" min-width="240">
        <template #default="{ row }">
          <div class="desc-cell">
            <span class="desc-text" :title="row.description">{{ row.description || '—' }}</span>
            <button
              v-if="row.last_error"
              type="button"
              class="err-line"
              :title="`${row.last_error} (点击复制)`"
              :aria-label="`复制错误信息: ${row.last_error}`"
              @click.stop="copyError(row.last_error)"
            >
              <el-icon class="err-icon"><WarningFilled /></el-icon>
              <span class="err-text">{{ row.last_error }}</span>
            </button>
          </div>
        </template>
      </el-table-column>
    </el-table>
  </el-card>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { Refresh, WarningFilled } from '@element-plus/icons-vue'
import { copyText } from '@/utils/clipboard'
import { upstreamDisplayName } from '@/constants/upstreams'
import type { UpstreamRow } from '@/api/status'
import {
  buildSummaryCards,
  countUpstreamFilters,
  filterUpstreamRows,
  latencyKind,
  latencyLevel,
  rowStatus,
  sortUpstreamRows,
  STATUS_TEXT,
  typeText,
  upstreamEmptyText,
  type UpstreamFilter,
  type UpstreamSortKey,
} from './upstreamTable'

/** 上游总览: 纯展示 + 过滤/排序。数据由父层喂入 (自动刷新开启时随网关状态同步,
 *  关闭时冻结, 只在手动「刷新」时更新)。 */
const props = defineProps<{
  /** 已带 name 字段的行 (父层从 {name: info} map 而来)。 */
  rows: UpstreamRow[]
  loading: boolean
  /** 是否曾成功取到过上游状态 —— 空态与摘要卡要区分「没加载成功」与「真没配」。 */
  everLoaded: boolean
  /** 标题旁的快照说明 (如「快照于 12:00:00 · 3 分钟前」); 空串不显示。 */
  snapshotText?: string
}>()

const emit = defineEmits<{
  (e: 'refresh'): void
}>()

const filter = ref<UpstreamFilter>('all')
const ALLOWED_SORT_KEYS: readonly UpstreamSortKey[] = ['name', 'status', 'latency_ms']
const sortKey = ref<UpstreamSortKey | null>(null)
const sortAsc = ref(true)

const summaryCards = computed(() => buildSummaryCards(props.rows, props.everLoaded))
const filterCounts = computed(() => countUpstreamFilters(props.rows))
const filteredRows = computed(() => filterUpstreamRows(props.rows, filter.value))
const sortedRows = computed(() =>
  sortUpstreamRows(filteredRows.value, sortKey.value, sortAsc.value))

const emptyText = computed(() =>
  upstreamEmptyText({
    rowCount: props.rows.length,
    filteredCount: filteredRows.value.length,
    loading: props.loading,
    everLoaded: props.everLoaded,
  }))

const displayName = upstreamDisplayName

function copyError(text: string): void {
  void copyText(text, '错误信息已复制')
}

/** sort-orders 含 null, 所以第三次点击会带 order=null 进来 —— 复位到后端配置顺序。 */
function onSortChange(payload: { prop: string | null; order: 'ascending' | 'descending' | null }): void {
  if (payload.prop === null || payload.order === null) {
    sortKey.value = null
    return
  }
  // 守卫: 只允许已知列触发排序, 否则静默忽略 (避免排序键越界)
  if (!(ALLOWED_SORT_KEYS as readonly string[]).includes(payload.prop)) {
    sortKey.value = null
    return
  }
  sortKey.value = payload.prop as UpstreamSortKey
  sortAsc.value = payload.order === 'ascending'
}
</script>

<style scoped>
/* .panel-card 圆角 / .card-toolbar / .card-title 在 styles/main.css (全局)。
   摘要格子本体 (.sum-grid/.sum-cell/.sum-num) 同样全局, 与「错误跟踪」共用。
   这里只留本页特有的间距与着色。

   对比度: success / warning / placeholder 色文字在白底约 2.3:1, 不达标。
   本页所有「有意义的文字」一律用 regular 正文色; 状态用色点 + 边框 + 中文文字表达。 */

.summary-grid {
  margin-bottom: 12px;
  min-height: 70px;
}

.summary-grid .sum-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--el-text-color-regular);
}

.snapshot-text {
  margin-left: 8px;
  font-size: 12px;
  font-weight: 400;
  color: var(--el-text-color-regular);
  font-variant-numeric: tabular-nums;
}

.filter-chips {
  margin-bottom: 12px;
}

.chip-count {
  display: inline-block;
  margin-left: 4px;
  font-size: 12px;
}

.ups-name {
  font-weight: 500;
}

/* 状态徽标: 胶囊底 + 状态色边框 + 全局 .status-dot。文字恒为正文色。
   列宽 92px 下最宽的「已禁用」= 20 padding + 2 border + 7 dot + 6 gap + 36 文字 = 71,
   加 small 表格 16px cell padding = 87, 仍有余量。 */
.status-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 1px 9px;
  border: 1px solid transparent;
  border-radius: 999px;
  font-size: 12px;
  line-height: 18px;
  color: var(--el-text-color-regular);
}

.b-online { background: var(--el-color-success-light-9); border-color: var(--el-color-success-light-5); }
.b-degraded { background: var(--el-color-warning-light-9); border-color: var(--el-color-warning-light-5); }
.b-offline { background: var(--el-color-danger-light-9); border-color: var(--el-color-danger-light-5); }
.b-configured { background: var(--el-color-primary-light-9); border-color: var(--el-color-primary-light-5); }
/* 未知 (状态未收敛) / 已禁用: 中性灰底, 虚实边框区分 */
.b-unknown { background: var(--el-fill-color-light); border-color: var(--el-border-color); border-style: dashed; }
.b-disabled { background: var(--el-fill-color-light); border-color: var(--el-border-color); }

.latency-cell {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-variant-numeric: tabular-nums;
  color: var(--el-text-color-regular);
}

.latency-cell .ms {
  font-size: 11px;
}

.lat-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
}

.lat-good { background: var(--el-color-success); }
.lat-slow { background: var(--el-color-warning); }
.lat-bad { background: var(--el-color-danger); }

.desc-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.desc-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--el-text-color-regular);
}

.err-line {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  font: inherit;
  font-size: 12px;
  color: var(--el-text-color-regular);
  text-align: left;
  cursor: pointer;
}

.err-line:hover .err-text {
  text-decoration: underline;
}

.err-line:focus-visible {
  outline: 2px solid var(--el-color-primary);
  outline-offset: 2px;
  border-radius: 2px;
}

.err-icon {
  flex: none;
  color: var(--el-color-danger);
}

.err-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 摘要格子的断点由全局 .sum-grid 统一 (auto-fit + ≤768px 降 2 列)。 */
</style>
