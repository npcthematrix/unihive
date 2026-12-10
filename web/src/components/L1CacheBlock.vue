<template>
  <div class="l1-block" :class="{ disabled: stats?.enabled === false, unknown: stats == null }">
    <div class="l1-head">
      <span class="l1-title">{{ title }}</span>
      <span class="l1-sub">{{ sub }}</span>
    </div>
    <template v-if="stats?.enabled">
      <div class="l1-items">
        <div class="l1-item">
          <span class="l1-label">命中率</span>
          <span class="l1-value">{{ hitRateText }}</span>
        </div>
        <div class="l1-item">
          <span class="l1-label">条目</span>
          <span class="l1-value">{{ sizeText }}</span>
        </div>
        <div class="l1-item">
          <span class="l1-label">TTL</span>
          <span class="l1-value">{{ ttlText }}</span>
        </div>
      </div>
    </template>
    <!-- H3: stats 为 null = 指标未加载/加载失败 → 「未知」; 只有 enabled===false 才是「未启用」
         (与 Mootdx2L1Card 的 M2 口径一致, 否则加载失败会被说成缓存没开)。 -->
    <p v-else class="l1-off">{{ stats == null ? '未知 (指标未加载)' : '未启用' }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { L1CacheStats } from '@/api/upstream-metrics'
import { formatCount, formatPercent, formatTtl } from '@/utils/number'

/** mootdx2 单个 L1 内存缓存的紧凑展示块 (板块扫描 / 异动扫描等)。 */
const props = defineProps<{
  title: string
  sub?: string
  stats?: L1CacheStats | null
}>()

const hitRateText = computed(() => {
  const rate = props.stats?.hit_rate
  return rate == null ? '—' : formatPercent(rate)
})

// 与同卡其它数字一致走千分位 (旧码直接拼原始数字, 1024/2048 之外的大数不易读)。
const sizeText = computed(() => {
  const s = props.stats
  if (s?.size == null) return '—'
  return `${formatCount(s.size)}/${s.maxsize != null ? formatCount(s.maxsize) : '—'}`
})

const ttlText = computed(() => {
  const t = props.stats?.ttl_seconds
  return t == null ? '—' : formatTtl(t)
})
</script>

<style scoped>
.l1-block {
  padding: 10px 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color-blank);
}

.l1-block.disabled {
  background: var(--el-fill-color-light);
}

/* 未知态用虚线边框与「停用」区分 (不靠颜色) */
.l1-block.unknown {
  border-style: dashed;
}

.l1-head {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 2px 8px;
  margin-bottom: 8px;
}

.l1-title {
  font-size: 13px;
  font-weight: 600;
}

.l1-sub {
  font-size: 11px;
  /* 11px + secondary 只有 ~2.9:1, 与 MiniStat 的 hint 同处理: 提到 regular */
  color: var(--el-text-color-regular);
}

/* 窄屏允许换行, 三项并排会溢出卡片 */
.l1-items {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 18px;
}

.l1-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.l1-label {
  font-size: 11px;
  color: var(--el-text-color-regular);
}

.l1-value {
  font-size: 14px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.l1-off {
  margin: 0;
  font-size: 12px;
  /* "未启用" 是说明文字, 不是空占位; placeholder 在 12px 下仅 ~2.4:1 */
  color: var(--el-text-color-regular);
}
</style>
