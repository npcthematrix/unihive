<template>
  <div class="trend-row">
    <span class="trend-label">{{ label }}</span>
    <Sparkline
      :points="points"
      :color="color"
      :domain="domain"
      :aria-label="chartAriaLabel"
    />
    <!-- 行尾当前值: 线上只有斜率, 没有数值; 补上后不用靠 aria-label 才能读数 -->
    <span v-if="current" class="trend-current">{{ current }}</span>
  </div>
</template>

<script setup lang="ts">
import Sparkline from '@/components/Sparkline.vue'

/** 一行迷你趋势: 固定宽标签 + 自适应 Sparkline + 行尾当前值。 */
defineProps<{
  label: string
  points: (number | null)[]
  color: string
  /** 固定纵轴范围; 比率序列传 [0, 1] 避免小抖动被放大成悬崖。 */
  domain?: [number, number]
  /** 行尾当前值 (已格式化); 缺省不渲染。 */
  current?: string
  /** 不用 ariaLabel: 调用处写 aria-label 会被 vue-tsc 当原生 aria 属性,
   * 不映射回 prop。 */
  chartAriaLabel: string
}>()
</script>

<style scoped>
.trend-row {
  display: flex;
  align-items: center;
  gap: 12px;
}

.trend-label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  width: 70px;
  flex-shrink: 0;
}

.trend-row :deep(.sparkline) {
  flex: 1;
}

.trend-current {
  flex-shrink: 0;
  min-width: 52px;
  text-align: right;
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--el-text-color-regular);
}
</style>
