<template>
  <!-- ============ MooTDX2 L1 (单上游内存缓存) ============ -->
  <el-card shadow="never" class="panel-card">
    <template #header>
      <div class="card-toolbar">
        <h2 class="card-title">
          MooTDX2 L1 缓存 <small class="sub">日K · 板块/异动 L1</small>
          <!-- L1: 状态从 18px 粗体的整格挪到标题行 -->
          <span class="card-state" :class="statusValueClass">
            <span class="status-dot" :class="statusDotClass" aria-hidden="true" />
            {{ statusText }}
          </span>
        </h2>
        <el-button
          size="small"
          :loading="resetLoading"
          :disabled="!dailyL1?.enabled"
          :title="resetHint"
          @click="emit('reset')"
        >
          重置 L1 缓存
        </el-button>
      </div>
    </template>

    <el-alert
      v-if="loadError"
      type="error"
      :title="loadError"
      show-icon
      :closable="false"
      class="card-alert"
    />

    <div v-loading="initialLoading" class="stat-grid">
      <HitRateCard
        :pct="hr.pct.value"
        :text="hr.text.value"
        :color="hr.color.value"
        :tier="hr.tier.value"
        :tier-label="hr.tierLabel.value"
        :hits="formatCount(dailyL1?.hits)"
        :misses="formatCount(dailyL1?.misses)"
        :hint="hitRateHint"
      />

      <MiniStat label="当前 size" :value="sizeText" :hint="sizeHint" />
      <MiniStat label="TTL" :value="ttlText" hint="距过期剩余" />
      <MiniStat label="L1 请求数" :value="l1RequestsText" hint="命中 + 未命中" />
      <MiniStat label="剩余容量" :value="remainingText" hint="满后 LRU 淘汰" />
      <MiniStat
        label="上游总请求"
        :value="formatCount(metrics?.total_requests)"
        hint="全部工具调用 · 非 L1"
      />
      <MiniStat
        label="启用槽"
        :value="enabledSlotsText"
        :hint="enabledSlotsHint"
      />
    </div>

    <p class="trend-caption">{{ trendCaption }}</p>
    <div class="trend-grid">
      <!-- M5: 命中率统一 success 绿 (与 RespCacheCard 同), 计数类用 primary 蓝 / warning 橙 -->
      <TrendRow
        label="命中率趋势"
        :points="rateSeries"
        color="var(--el-color-success)"
        :domain="RATE_DOMAIN"
        :current="rateCurrent"
        :chart-aria-label="rateAria('L1 命中率', rateSeries)"
      />
      <TrendRow
        label="缓存 size"
        :points="sizeSeries"
        color="var(--el-color-primary)"
        :current="sizeCurrent"
        :chart-aria-label="countAria('L1 缓存条目', sizeSeries)"
      />
    </div>

    <div class="l1-extra-grid">
      <L1CacheBlock
        title="板块扫描 L1"
        :sub="blockSub('stock_top_board', metrics?.top_board_l1)"
        :stats="metrics?.top_board_l1"
      />
      <L1CacheBlock
        title="异动扫描 L1"
        :sub="blockSub('stock_unusual', metrics?.unusual_l1)"
        :stats="metrics?.unusual_l1"
      />
    </div>

    <details class="constants-details">
      <summary>配置常量 · get_daily_local L1</summary>
      <div class="kv-grid">
        <div class="kv-key">缓存 key</div>
        <div class="kv-val"><code>(date, symbol, adjust, start_date, end_date)</code> — 仅 <code>adjust="none"</code> 写入</div>
        <div class="kv-key">value 形状</div>
        <div class="kv-val"><code>list[dict]</code> — get_daily_sync 原始 records</div>
        <div class="kv-key">过期策略</div>
        <div class="kv-val">当日有效，到期时刻由后端动态计算 (见上方 TTL 倒计时)，避免陈旧行情</div>
      </div>
    </details>

    <p v-if="metrics && !dailyL1?.enabled" class="off-hint">
      L1 缓存未启用 (cachetools 缺失或代码已禁用)
    </p>
  </el-card>
</template>

<script setup lang="ts">
import { computed, toRef } from 'vue'
import type { UpstreamMetrics, L1CacheStats } from '@/api/upstream-metrics'
import {
  formatCount,
  formatPercent,
  formatTtl,
  definedPoints,
  rateAria,
  countAria,
} from '@/utils/number'
import { formatCountdown } from '@/utils/market-session'
import { useHitRate } from '@/composables/useHitRate'
import HitRateCard from '@/components/HitRateCard.vue'
import MiniStat from '@/components/MiniStat.vue'
import TrendRow from '@/components/TrendRow.vue'
import L1CacheBlock from '@/components/L1CacheBlock.vue'

/** MooTDX2 L1 卡: 日K L1 + 板块/异动扫描 + 连接池; 重置经 emit。 */
const props = defineProps<{
  metrics: UpstreamMetrics | null
  initialLoading: boolean
  loadError: string
  rateSeries: (number | null)[]
  sizeSeries: (number | null)[]
  resetLoading: boolean
  /** H2: L1 指标是冻结的旧值 (通道报错 / 超期未更新): 状态去判断色并标「已冻结」。 */
  frozen?: boolean
  /** M3: 趋势说明文案, 由视图经 deriveTrendCaption 统一派生 (随自动刷新开关变化)。 */
  trendCaption: string
}>()

const emit = defineEmits<{
  (e: 'reset'): void
}>()

const dailyL1 = computed<L1CacheStats | null>(
  () => props.metrics?.daily_l1 ?? null,
)
// M1: L1 被停用时命中率整体不展示 (与速览条同口径), 不再拿停用前的旧 hits/misses 算比率。
const l1Disabled = computed(() => dailyL1.value?.enabled === false)
const hr = useHitRate(toRef(dailyL1), { suppressed: l1Disabled })

// M2: dailyL1 未加载 (null) = 「未知」, enabled===false 才是「停用」。
// H2: 数据是冻结的旧值时, 去掉「启用」的绿色判断并标「已冻结」, 不拿旧值冒充当前状态。
const statusText = computed(() => {
  const l1 = dailyL1.value
  if (l1 == null) return '未知'
  const base = l1.enabled ? '启用' : '停用'
  return props.frozen ? `${base} · 已冻结` : base
})
const statusDotClass = computed(() => {
  const l1 = dailyL1.value
  if (l1 == null) return 'status-unknown'
  if (props.frozen) return 'status-unknown'
  return l1.enabled ? 'status-online' : 'status-disabled'
})
const statusValueClass = computed(() => {
  const l1 = dailyL1.value
  if (l1 == null) return 'unknown'
  if (props.frozen) return 'frozen'
  return l1.enabled ? 'on' : 'off'
})

const hitRateHint = computed(() => {
  const l1 = dailyL1.value
  if (!l1?.enabled) return l1 ? '缓存已停用' : '尚未拉到指标'
  const total = (l1.hits ?? 0) + (l1.misses ?? 0)
  // F1: 与响应缓存同口径 —— 自进程启动累计, 不是近期窗口。
  return total > 0
    ? `自启动累计 ${formatCount(total)} 次请求 · 同 key 并发只计一次`
    : '网关启动后累计 (尚未请求)'
})

// F7: L1 未启用 / 指标未到时按钮不可点, 否则必然报错 toast。
const resetHint = computed(() => {
  if (props.resetLoading) return '重置进行中'
  if (!dailyL1.value) return '指标尚未加载'
  return dailyL1.value.enabled
    ? '清空全部 L1 槽 (日K/板块/异动/指数/搜索/ATR)'
    : 'L1 未启用'
})

const sizeText = computed(() => {
  // 指标未加载/失败时不展示数字, 也不拿 2048 编造上限
  const size = dailyL1.value?.size
  return size == null ? '—' : formatCount(size)
})

const sizeHint = computed(() => {
  const maxsize = dailyL1.value?.maxsize
  return maxsize != null ? `/ ${formatCount(maxsize)} 上限` : undefined
})

// F2: daily_l1 的 ttl_seconds 是后端每次重算的"到次日 9:00 剩余秒数",
// 用 formatTtl 会向下取整成整小时, 倒计时语义完全丢失 → 改用 formatCountdown。
const ttlText = computed(() => {
  const ttl = dailyL1.value?.ttl_seconds
  return ttl == null ? '—' : formatCountdown(ttl)
})

// L3: 这张卡上的"请求"有三个量级不同的数, 必须分开命名 ——
// total_requests 是上游全部工具调用, hits+misses 才是 L1 的查询次数。
const l1RequestsText = computed(() => {
  const l1 = dailyL1.value
  if (l1 == null) return '—'
  return formatCount((l1.hits ?? 0) + (l1.misses ?? 0))
})

// L2: 原「扫描 L1 条目」= 下方两个 L1CacheBlock 条目之和, 同屏重复且可自行相加。
// 改为"距离淘汰还有多少", 是两个块都没有的量。
const remainingText = computed(() => {
  const l1 = dailyL1.value
  if (l1?.size == null || l1.maxsize == null) return '—'
  return formatCount(Math.max(0, l1.maxsize - l1.size))
})

/** L1 槽全集 (顺序即说明文案顺序), 用于「启用槽 N/6」。 */
const L1_SLOT_KEYS = [
  'daily_l1',
  'top_board_l1',
  'unusual_l1',
  'index_kline_l1',
  'search_l1',
  'indicator_atr_l1',
] as const

const enabledSlotsText = computed(() => {
  const m = props.metrics
  if (m == null) return '—'
  const enabled = L1_SLOT_KEYS.filter((key) => m[key]?.enabled).length
  return `${enabled}/${L1_SLOT_KEYS.length}`
})

const enabledSlotsHint = '日K/板块/异动/指数/搜索/ATR'

const RATE_DOMAIN: [number, number] = [0, 1]
const rateCurrent = computed(() => {
  const last = definedPoints(props.rateSeries).at(-1)
  return last == null ? undefined : formatPercent(last)
})
const sizeCurrent = computed(() => {
  const last = definedPoints(props.sizeSeries).at(-1)
  return last == null ? undefined : formatCount(last)
})

// 扫描 L1 块副标题: TTL 取实时指标, 不再硬编码 "10s 档"。
// 这两个槽是固定档 (10s / 60s), 用紧凑的 formatTtl; 只有日K 的"到次日 9:00"
// 才是真正的倒计时, 走 formatCountdown。
function blockSub(prefix: string, stats?: L1CacheStats): string {
  const ttl = stats?.ttl_seconds
  return `${prefix} · ${ttl != null ? formatTtl(ttl) : '固定档'}`
}

</script>

<style scoped>
/* .panel-card 圆角 / .card-toolbar / .card-title / .sub / .stat-grid /
   .trend-grid / .status-dot 系列 已收敛到 styles/main.css (全局)。 */

.card-alert {
  margin-bottom: 12px;
}

.l1-extra-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin-top: 12px;
}

/* .status-dot 系列 已上提全局 */

/* 状态文字着色: 元素现在直接在本组件模板里 (不再经 MiniStat 的 #value 插槽),
   故用普通 scoped 规则而非 :slotted。
   M2: 文字一律用正文色 (success 绿字在白底仅 ~2.3:1, 不达 AA), 状态由旁边的色点表达。 */
.card-state.on { color: var(--el-text-color-primary); font-weight: 600; }
.card-state.off { color: var(--el-text-color-regular); }
.card-state.unknown,
.card-state.frozen { color: var(--el-text-color-regular); }

/* 趋势窗口说明: 两行趋势共用一条 */
.trend-caption {
  margin: 12px 2px 0;
  font-size: 11px;
  color: var(--el-text-color-regular);
}

/* 说明紧跟趋势, 收掉 .trend-grid 的全局上边距 */
.trend-grid {
  margin-top: 6px;
}

/* 折叠的配置常量 */
.constants-details {
  margin-top: 12px;
}

.constants-details summary {
  cursor: pointer;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.constants-details summary:hover {
  color: var(--el-text-color-primary);
}

.off-hint {
  margin: 10px 2px 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.kv-grid {
  display: grid;
  grid-template-columns: 120px 1fr;
  gap: 10px 14px;
  margin-top: 10px;
}

.kv-key {
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.kv-val {
  font-size: 13px;
}

/* .stat-grid / .trend-grid 的断点已随全局定义上提; 此处只保留本卡独有的 .l1-extra-grid */
@media (max-width: 768px) {
  .l1-extra-grid {
    grid-template-columns: 1fr;
  }
}

/* M4: 窄屏 key 与 value 上下堆叠, 固定 120px 键列会把 value 挤成窄条 */
@media (max-width: 560px) {
  .kv-grid {
    grid-template-columns: 1fr;
    gap: 2px 0;
  }

  .kv-val {
    margin-bottom: 8px;
  }
}
</style>
