<template>
  <div class="hitrate-card">
    <div class="hitrate-head">
      <span class="mini-label">命中率</span>
      <span class="hitrate-head-right">
        <span class="hitrate-value">{{ text }}</span>
        <!-- H1: 非颜色 fallback (色盲/灰度) -->
        <span
          v-if="tierLabel"
          class="hitrate-tier"
          :class="`tier-${tier}`"
          :aria-label="`${tierLabel} (${text})`"
        >{{ tierLabel }}</span>
      </span>
    </div>
    <el-progress
      v-if="pct !== null"
      :percentage="pct"
      :stroke-width="10"
      :show-text="false"
      :color="color"
    />
    <div v-else class="hitrate-bar-empty" />
    <div class="hitrate-meta">
      <span><strong>{{ hits }}</strong> 命中</span>
      <span><strong>{{ misses }}</strong> 未命中</span>
      <span class="hint">{{ hint }}</span>
    </div>
  </div>
</template>

<script setup lang="ts">
/** 命中率卡片: 响应缓存 / MooTDX2 L1 两处共用 (派生逻辑见 useHitRate)。 */
withDefaults(
  defineProps<{
    pct: number | null
    text: string
    color?: string
    /** H1: 文字 tier (良好/一般/较低) — 非颜色 fallback, 色盲/灰度可读 */
    tier?: 'good' | 'mid' | 'low' | null
    tierLabel?: string | null
    hits: number | string
    misses: number | string
    hint: string
  }>(),
  { color: undefined, tier: undefined, tierLabel: null },
)
</script>

<style scoped>
.hitrate-card {
  grid-column: span 2;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color-blank);
}

.hitrate-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
}

.hitrate-head-right {
  display: inline-flex;
  align-items: baseline;
  gap: 8px;
}

.hitrate-value {
  font-size: 22px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

/* H1: tier 文字徽标 — 非颜色 fallback。
   文字一律正文色 (success/warning 字在白底仅约 2.3:1, 不达 AA),
   判断由色点 + 边框色表达, 色盲/灰度下文字仍可读。 */
.hitrate-tier {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid var(--el-border-color);
  color: var(--el-text-color-primary);
  line-height: 1.4;
}

.hitrate-tier::before {
  content: '';
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--el-text-color-placeholder);
}

.hitrate-tier.tier-good { border-color: var(--el-color-success); }
.hitrate-tier.tier-good::before { background: var(--el-color-success); }
.hitrate-tier.tier-mid { border-color: var(--el-color-warning); }
.hitrate-tier.tier-mid::before { background: var(--el-color-warning); }
.hitrate-tier.tier-low { border-color: var(--el-color-danger); }
.hitrate-tier.tier-low::before { background: var(--el-color-danger); }

.hitrate-bar-empty {
  height: 10px;
  border-radius: 5px;
  background: var(--el-fill-color-light);
}

.hitrate-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  font-size: 12px;
  color: var(--el-text-color-regular);
}

/* 12px 下 secondary(#909399) 对比度不足, 提到 regular; 层级由字重/字号区分 */
.hitrate-meta .hint {
  color: var(--el-text-color-regular);
}

.mini-label {
  font-size: 12px;
  color: var(--el-text-color-regular);
}

@media (max-width: 560px) {
  .hitrate-card {
    grid-column: span 1;
  }
}
</style>
