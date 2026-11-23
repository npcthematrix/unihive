<template>
  <el-table
    :data="rows"
    v-loading="loading"
    size="small"
    class="breakdown-table"
    empty-text="暂无缓存条目"
  >
    <el-table-column label="工具" min-width="220">
      <template #default="{ row }">
        <code class="tool-code">{{ row.tool }}</code>
      </template>
    </el-table-column>
    <el-table-column prop="entries" label="条目" width="96" align="right" sortable>
      <template #default="{ row }">
        <span class="num">{{ formatCount(row.entries) }}</span>
      </template>
    </el-table-column>
    <el-table-column prop="live" label="活跃" width="96" align="right" sortable>
      <template #default="{ row }">
        <span class="num">{{ formatCount(row.live) }}</span>
      </template>
    </el-table-column>
    <el-table-column prop="expired" label="过期" width="96" align="right" sortable>
      <template #default="{ row }">
        <span class="num">{{ formatCount(row.expired) }}</span>
      </template>
    </el-table-column>
    <el-table-column label="占条目总数" min-width="160">
      <template #default="{ row }">
        <div class="share-cell">
          <el-progress
            :percentage="sharePct(row)"
            :stroke-width="6"
            :show-text="false"
          />
          <span class="share-text">{{ formatSharePct(sharePct(row)) }}</span>
        </div>
      </template>
    </el-table-column>
  </el-table>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { CacheToolBreakdownRow } from '@/api/cache'
import { formatCount, formatSharePct } from '@/utils/number'

/** 响应缓存按工具的条目分布表 (GET /api/cache/tool-breakdown)。 */
const props = defineProps<{
  rows: CacheToolBreakdownRow[]
  loading?: boolean
  /** 全库总条目 (含未进 Top N 的工具), 占比的正确分母; 缺省时退回行和。 */
  totalEntries?: number | null
}>()

const rowsTotal = computed(() =>
  props.rows.reduce((sum, row) => sum + row.entries, 0),
)

const totalEntries = computed(() =>
  props.totalEntries != null && props.totalEntries > 0
    ? props.totalEntries
    : rowsTotal.value,
)

/** 原始占比 (不预先 toFixed): 保留小数, 让 formatSharePct 能识别"有但极小"。 */
function sharePct(row: CacheToolBreakdownRow): number {
  const total = totalEntries.value
  return total > 0 ? (row.entries / total) * 100 : 0
}
</script>

<style scoped>
.breakdown-table {
  width: 100%;
}

.tool-code {
  font-size: 12px;
}

.share-cell {
  display: flex;
  align-items: center;
  gap: 8px;
}

.share-cell :deep(.el-progress) {
  flex: 1;
}

.share-text {
  font-size: 11px;
  /* 11px 下 secondary(#909399) 约 2.9:1, 提到 regular */
  color: var(--el-text-color-regular);
  width: 52px;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
</style>
