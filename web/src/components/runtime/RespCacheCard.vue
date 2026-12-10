<template>
  <!-- ============ 响应缓存 (网关级) ============ -->
  <el-card shadow="never" class="panel-card">
    <template #header>
      <div class="card-toolbar">
        <h2 class="card-title">
          响应缓存 <small class="sub">SQLite · logs/cache.db</small>
          <!-- L1: 状态从 18px 粗体的整格挪到标题行, 与 PipelinePanel 的状态位同构 -->
          <span class="card-state" :class="statusValueClass">
            <span class="status-dot" :class="statusDotClass" aria-hidden="true" />
            {{ statusText }}
          </span>
        </h2>
        <div class="mgmt-actions">
          <el-button
            size="small"
            :loading="cleanupLoading"
            :disabled="anyBusy"
            @click="emit('cleanup')"
          >
            清理过期
          </el-button>
          <el-button
            size="small"
            :loading="vacuumLoading"
            :disabled="!hasReclaimablePages || anyBusy"
            :title="vacuumHint"
            @click="emit('vacuum')"
          >
            整理 (VACUUM)
          </el-button>
          <el-button
            size="small"
            type="danger"
            plain
            class="danger-action"
            :disabled="(cache?.entries ?? 0) === 0 || anyBusy"
            :loading="clearLoading"
            @click="emit('clear')"
          >
            清空全部
          </el-button>
        </div>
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
        :hits="hitsDisplay"
        :misses="missesDisplay"
        :hint="hitRateHint"
      />

      <MiniStat label="活跃条目" :value="liveEntriesText" hint="未过期" />
      <MiniStat label="过期条目" :value="expiredText" hint="待清理" />
      <MiniStat
        label="最近到期"
        :value="nearestExpiryText"
        :hint="nearestExpiryHint"
      />
      <MiniStat label="总条目" :value="entriesText" :hint="totalEntriesHint" />
      <MiniStat label="数据库" :value="dbSizeText" :hint="`WAL ${walText}`" />
      <MiniStat label="死页" :value="freelistText" hint="VACUUM 可回收" />
    </div>

    <p class="trend-caption">{{ trendCaption }}</p>
    <div class="trend-grid">
      <TrendRow
        label="命中率趋势"
        :points="rateSeries"
        color="var(--el-color-success)"
        :domain="RATE_DOMAIN"
        :current="rateCurrent"
        :chart-aria-label="rateAria('响应缓存命中率', rateSeries)"
      />
      <TrendRow
        label="活跃条目"
        :points="entriesSeries"
        color="var(--el-color-primary)"
        :current="entriesCurrent"
        :chart-aria-label="countAria('活跃条目', entriesSeries)"
      />
    </div>

    <el-alert
      v-if="breakdownError"
      type="warning"
      :title="breakdownError"
      show-icon
      :closable="false"
      class="breakdown-error"
    />
    <CacheBreakdownTable
      :rows="breakdownRows"
      :loading="breakdownLoading"
      :total-entries="cache?.entries ?? null"
    />
    <p v-if="breakdownMetaText" class="trunc-note">{{ breakdownMetaText }}</p>

    <p v-if="cache && !cache.enabled" class="off-hint">
      {{ cache.error || '缓存数据库未创建' }}
    </p>
  </el-card>
</template>

<script setup lang="ts">
import { computed, toRef } from 'vue'
import type { CacheStats } from '@/api/status'
import type { CacheToolBreakdownRow } from '@/api/cache'
import {
  formatCount,
  formatPercent,
  definedPoints,
  rateAria,
  countAria,
} from '@/utils/number'
import { formatCountdown } from '@/utils/market-session'
import { useHitRate } from '@/composables/useHitRate'
import HitRateCard from '@/components/HitRateCard.vue'
import MiniStat from '@/components/MiniStat.vue'
import TrendRow from '@/components/TrendRow.vue'
import CacheBreakdownTable from '@/components/CacheBreakdownTable.vue'

/** 响应缓存卡: 纯展示, 管理动作经 emit 交回视图。 */
const props = defineProps<{
  cache: CacheStats | null
  /** stats 文件是否来自异进程: 是则命中率整体抑制。 */
  foreign: boolean
  initialLoading: boolean
  loadError: string
  rateSeries: (number | null)[]
  entriesSeries: (number | null)[]
  breakdownRows: CacheToolBreakdownRow[]
  breakdownLoading: boolean
  breakdownTotalTools: number
  /** breakdown 首次拉取失败提示 (M4), '' 无错误。 */
  breakdownError: string
  /** breakdown 最近一次成功刷新时刻 (epoch 秒); 0 = 从未成功。 */
  breakdownUpdatedAt: number
  /** 视图的 1s 时钟 (epoch 秒), 供倒计时类文案使用。 */
  nowSec: number
  /** H2: 响应缓存数据是冻结的旧值 (通道报错 / 超期未更新): 状态去判断色并标「已冻结」。 */
  frozen?: boolean
  /** M3: 趋势说明文案, 由视图经 deriveTrendCaption 统一派生 (随自动刷新开关变化)。 */
  trendCaption: string
  cleanupLoading: boolean
  vacuumLoading: boolean
  clearLoading: boolean
}>()

const emit = defineEmits<{
  (e: 'cleanup'): void
  (e: 'vacuum'): void
  (e: 'clear'): void
}>()

// M3: 任一管理操作在途 → 三按钮互斥禁用。防 cleanup/VACUUM/clear 并发
// (DELETE 与 VACUUM 锁库并发 → database is locked; clear 与 cleanup 语义冲突)。
const anyBusy = computed(
  () => props.cleanupLoading || props.vacuumLoading || props.clearLoading,
)

const hr = useHitRate(toRef(props, 'cache'), {
  suppressed: computed(() => props.foreign),
})

// M2: cache 未加载 (null) 是「未知」, 只有拿到 enabled===false 才是「停用」。
// H2: 数据是冻结的旧值时, 去掉「启用」的绿色判断并标「已冻结」, 不拿旧值冒充当前状态。
const statusText = computed(() => {
  const c = props.cache
  if (c == null) return '未知'
  const base = c.enabled ? '启用' : '停用'
  return props.frozen ? `${base} · 已冻结` : base
})
const statusDotClass = computed(() => {
  const c = props.cache
  if (c == null) return 'status-unknown'
  if (props.frozen) return 'status-unknown'
  return c.enabled ? 'status-online' : 'status-disabled'
})
const statusValueClass = computed(() => {
  const c = props.cache
  if (c == null) return 'unknown'
  if (props.frozen) return 'frozen'
  return c.enabled ? 'on' : 'off'
})

const hitsDisplay = computed(() =>
  props.foreign ? '—' : formatCount(props.cache?.hits),
)
const missesDisplay = computed(() =>
  props.foreign ? '—' : formatCount(props.cache?.misses),
)

const hitRateHint = computed(() => {
  const c = props.cache
  if (!c?.enabled) return c?.error || '缓存数据库未创建'
  if (props.foreign) return '命中统计来自上一网关进程, 不代表当前进程'
  const total = (c.hits ?? 0) + (c.misses ?? 0)
  // F1: 这是进程启动至今的累计比率 (后端 hits/(hits+misses)), 不是近期窗口;
  // 不写明口径时, 跑了几天的网关劣化后大数字仍然是老值。
  return total > 0
    ? `自启动累计 ${formatCount(total)} 次请求 · 同 key 并发只计一次`
    : '网关启动后累计 (尚未请求)'
})

const liveEntriesText = computed(() =>
  props.cache?.enabled ? formatCount(props.cache.live_entries) : '—',
)
const expiredText = computed(() =>
  props.cache?.enabled ? formatCount(props.cache.expired_entries) : '—',
)
const entriesText = computed(() =>
  props.cache?.enabled ? formatCount(props.cache.entries) : '—',
)
// P2: 总条目 = 活跃 + 过期 + 历史冻结行(null_expiry)。冻结行(Round-12 后禁写)
// 既不计入"活跃"也不计入"过期", 故三数并列时 活跃+过期 < 总条目。补口径说明,
// 避免用户误以为三者应相加相等。
const totalEntriesHint = computed(() => {
  const n = props.cache?.null_expiry_entries
  return n && n > 0 ? `含 ${formatCount(n)} 条历史冻结行` : undefined
})

// F3: 后端已返回 nearest_expiry (最快到期的活跃条目) 但此前无人展示 —— 它是
// "清理过期"该什么时候点的直接依据, 比再放一个总量数字有行动性。
const nearestExpiryText = computed(() => {
  const c = props.cache
  if (!c?.enabled || c.nearest_expiry == null) return '—'
  const left = c.nearest_expiry - props.nowSec
  if (left <= 0) return '已过期'
  return formatCountdown(left)
})
const nearestExpiryHint = computed(() => {
  const c = props.cache
  if (!c?.enabled) return undefined
  return c.nearest_expiry == null ? '当前无活跃条目' : '最早到期的活跃条目'
})

const dbSizeText = computed(() =>
  props.cache?.enabled ? `${(props.cache.db_size_mb || 0).toFixed(2)} MB` : '—',
)
const walText = computed(() => {
  const bytes = props.cache?.wal_size_bytes ?? 0
  return bytes >= 1024 ? `${(bytes / 1024).toFixed(0)} KB` : `${bytes} B`
})
const freelistText = computed(() =>
  props.cache?.enabled ? formatCount(props.cache.freelist_count) : '—',
)

const hasReclaimablePages = computed(() =>
  Boolean(props.cache?.enabled) && (props.cache?.freelist_count ?? 0) > 0,
)

// F4: 禁用态没有解释时用户不知道为何点不动; 与「死页」格的 hint 形成闭环。
const vacuumHint = computed(() => {
  if (anyBusy.value) return '有管理操作正在进行'
  return hasReclaimablePages.value
    ? '回收死页并压缩数据库文件 (短暂锁库)'
    : '当前无死页, 无需整理'
})

// R3: 行尾当前值 —— 线上只有斜率, 不给数字的话必须靠 aria-label 才能读数。
const RATE_DOMAIN: [number, number] = [0, 1]
const rateCurrent = computed(() => {
  const last = definedPoints(props.rateSeries).at(-1)
  return last == null ? undefined : formatPercent(last)
})
const entriesCurrent = computed(() => {
  const last = definedPoints(props.entriesSeries).at(-1)
  return last == null ? undefined : formatCount(last)
})

const breakdownNote = computed(() => {
  if (props.breakdownLoading || props.breakdownTotalTools === 0) return ''
  const shown = props.breakdownRows.length
  if (shown < props.breakdownTotalTools) {
    return `仅显示条目最多的 ${shown} 个工具 · 共 ${props.breakdownTotalTools} 个工具有缓存条目`
  }
  return `共 ${props.breakdownTotalTools} 个工具有缓存条目`
})

// F5: 明细降频 60s 刷新, 与上方 10s 的统计不同步; 标出明细自己的时间,
// 读者才不会把占比当成本轮的实时值。
const breakdownAgeText = computed(() => {
  const at = props.breakdownUpdatedAt
  if (!at) return ''
  const age = Math.max(0, props.nowSec - at)
  return age < 2 ? '明细刚刚更新' : `明细更新于 ${formatCountdown(age)} 前`
})

const breakdownMetaText = computed(() =>
  [breakdownNote.value, breakdownAgeText.value].filter(Boolean).join(' · '),
)

</script>

<style scoped>
/* .panel-card 圆角 / .card-toolbar / .card-title / .sub / .stat-grid /
   .trend-grid / .status-dot 系列 已收敛到 styles/main.css (全局)。 */

.card-alert {
  margin-bottom: 12px;
}

.breakdown-error {
  margin-bottom: 12px;
}

.mgmt-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

/* 危险按钮与常规操作拉开层级, 折行时自动靠右 */
.danger-action {
  margin-left: auto;
}

/* .stat-grid / .trend-grid / .status-dot 系列 已上提全局 */

/* 趋势窗口说明: 两行趋势共用一条, 避免每行标签都塞时间范围 */
.trend-caption {
  margin: 12px 2px 0;
  font-size: 11px;
  color: var(--el-text-color-regular);
}

/* 说明紧跟趋势, 收掉 .trend-grid 的全局上边距 */
.trend-grid {
  margin-top: 6px;
}

/* 状态文字着色: 元素现在直接在本组件模板里 (不再经 MiniStat 的 #value 插槽),
   故用普通 scoped 规则而非 :slotted。
   M2: 文字一律用正文色 (success 绿字在白底仅 ~2.3:1, 不达 AA), 状态由旁边的色点表达。 */
.card-state.on { color: var(--el-text-color-primary); font-weight: 600; }
.card-state.off { color: var(--el-text-color-regular); }
.card-state.unknown,
.card-state.frozen { color: var(--el-text-color-regular); }

.trunc-note {
  margin: 8px 2px 0;
  font-size: 11px;
  color: var(--el-text-color-regular);
}

.off-hint {
  margin: 10px 2px 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>
