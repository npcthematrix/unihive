<template>
  <div class="view-page">
    <!-- 页头 + 子标签共用一个吸顶容器 —— 与「配置信息」「OMNI」「接入指南」
         同构。原先这里用 el-tabs, 标题随内容滚走、只有标签条吸顶, 另外三页
         却是"标题 + 标签一起吸顶", 换页时页面框架会跳。 -->
    <div class="cfg-sticky-head">
      <header class="view-header">
        <h1 class="view-h1">网关运行监控</h1>
        <div class="view-actions">
          <span
            class="last-refresh"
            :class="{ failed: currentLoadError, stale: !currentLoadError && currentAgeSec > STALE_THRESHOLD_SEC }"
            :title="currentLoadError || undefined"
          >
            {{ currentRefreshLabel }}
          </span>
          <el-button size="small" :icon="Refresh" :loading="currentLoading" @click="refreshCurrentTab">
            立即刷新
          </el-button>
          <el-tooltip :content="autoRefreshHint" placement="top" :enterable="false"
            :popper-style="{ maxWidth: '360px', lineHeight: '1.6' }">
            <span class="auto-toggle">
              <el-switch v-model="autoRefresh" />
              <span class="auto-label">自动刷新</span>
            </span>
          </el-tooltip>
        </div>
      </header>

      <!-- 子标签 — WAI-ARIA Tabs: roving tabindex + 方向键, 与另三页同款。
           顶层面板带 tabindex="0" (Tab 从标签条出来先落进面板, 读屏才播报
           tabpanel 标题); 隐藏面板由 v-show 置 display:none, 不可聚焦。 -->
      <nav
        class="cfg-subtabs"
        role="tablist"
        aria-label="监控子标签"
        @keydown="onTablistKeydown"
      >
        <button
          v-for="tab in TABS"
          :id="`monitor-tab-${tab.key}`"
          :key="tab.key"
          type="button"
          class="cfg-subtab"
          :class="{ active: activeTab === tab.key }"
          role="tab"
          :aria-selected="activeTab === tab.key"
          :aria-controls="`monitor-panel-${tab.key}`"
          :tabindex="activeTab === tab.key ? 0 : -1"
          @click="selectTab(tab.key)"
        >
          {{ tab.title }}
          <!-- 排队数徽标: 只在并发标签上, 且有排队时才出现。chip 样式与
               「配置信息」的计数角标共用 (main.css .cfg-subtab-count.is-attention),
               但语义不同 —— 那边灰底是条目总数, 这里告警色才是「有待处理」。 -->
          <span
            v-if="tab.key === 'pipeline' && badgeVisible"
            class="cfg-subtab-count is-attention"
            :title="badgeTitle"
          >
            {{ badgeText }}
          </span>
        </button>
      </nav>
    </div>

    <div class="cfg-panel-stack view-body">
      <!-- ===== 上游总览 (默认, 不自动刷新) ===== -->
      <section
        v-show="activeTab === 'overview'"
        id="monitor-panel-overview"
        role="tabpanel"
        tabindex="0"
        aria-labelledby="monitor-tab-overview"
      >
        <!-- 提示条只在需要用户动作时出现: 首拉未成功 / 手动刷新失败 / 手动模式下快照过期。
             正常状态 (自动刷新开启 = 随网关状态同步; 关闭且快照新鲜 = 冻结但不过期)
             不再常驻一条蓝条, 快照时刻改放卡片标题旁。 -->
        <el-alert
          v-if="overviewAlert"
          :type="overviewAlert.type"
          :title="overviewAlert.title"
          :description="overviewAlert.description"
          show-icon
          :closable="false"
          class="overview-stale-alert"
        />
        <UpstreamOverviewPanel
          :rows="upstreamRows"
          :loading="overviewLoading"
          :ever-loaded="overviewEverLoaded"
          :snapshot-text="overviewSnapshotText"
          @refresh="refreshOverview"
        />
      </section>

      <!-- ===== 网关进程 ===== -->
      <section
        v-show="activeTab === 'gateway'"
        id="monitor-panel-gateway"
        role="tabpanel"
        tabindex="0"
        aria-labelledby="monitor-tab-gateway"
      >
        <!-- F1: /api/status 失败时「上游健康」两格是上一次成功读取的冻结值, 必须
             说出来。旧码这条通道只写 respLoadError, 本标签完全不显示, 两格照常
             亮着绿色「整体健康」, 与页头红色「刷新失败」互相打脸。 -->
        <el-alert
          v-if="respLoadError"
          type="error"
          :title="respLoadError"
          :description="statusFrozenText"
          show-icon
          :closable="false"
          class="gateway-alert"
        />
        <!-- H2: /api/runtime 失败时「运行态」是上一次成功读取的冻结快照, 同样要说出来。 -->
        <el-alert
          v-if="runtimeLoadError"
          type="error"
          :title="runtimeLoadError"
          :description="runtimeFrozenText"
          show-icon
          :closable="false"
          class="gateway-alert"
        />
        <!-- F2: 通道没报错、但数据超期未更新 (后台节流 / 请求挂起) 的变旧提示 -->
        <el-alert
          v-if="freshness.staleNotice"
          type="warning"
          :title="freshness.staleNotice"
          show-icon
          :closable="false"
          class="gateway-alert"
        />

        <!-- L1: 8 格按语义拆成「上游健康」「运行态」两组, 各自一张网格 + 小标题。
             dl/dt/dd 语义: 读屏按「名称 → 值」配对播报, 不再是一串无关的 span。 -->
        <div class="metric-groups">
          <section
            v-for="g in metricGroups"
            :key="g.key"
            class="metric-group"
            :aria-labelledby="`metric-group-${g.key}`"
          >
            <h2 :id="`metric-group-${g.key}`" class="metric-group-title">{{ g.title }}</h2>
            <dl class="metric-grid">
              <div
                v-for="s in g.items"
                :key="s.label"
                class="metric-tile"
                :class="s.tone ? `is-${s.tone}` : ''"
                :title="s.hint"
              >
                <dt class="metric-tile-label">{{ s.label }}</dt>
                <dd class="metric-tile-value">
                  <!-- 装饰点 aria-hidden: 状态文案已表意, 颜色只做强化。文字保持正文色 -->
                  <span
                    v-if="s.dot"
                    class="metric-dot"
                    :class="`dot-${s.tone ?? 'neutral'}`"
                    aria-hidden="true"
                  />
                  <span class="metric-tile-text">
                    {{ s.value }}
                    <span v-if="s.unit" class="metric-tile-unit">{{ s.unit }}</span>
                  </span>
                </dd>
                <dd v-if="s.note" class="metric-tile-note">{{ s.note }}</dd>
              </div>
            </dl>
          </section>
        </div>
        <!-- L2: 数据时刻与刷新节奏分两行; 「上游总览是手动快照」已由该标签自己的
             冻结提示条说明, 不再塞进这里。 -->
        <p class="metric-note">{{ gatewayFreshText }}</p>
        <p class="metric-note">{{ gatewayCadenceText }}</p>
      </section>

      <section
        v-show="activeTab === 'tq-processes'"
        id="monitor-panel-tq-processes"
        role="tabpanel"
        tabindex="0"
        aria-labelledby="monitor-tab-tq-processes"
      >
        <TqProcessesPanel ref="tqProcesses" :active="activeTab === 'tq-processes'"
          :auto-refresh="autoRefresh" :now-sec="nowSec" />
      </section>

      <!-- ===== 并发 ===== -->
      <section
        v-show="activeTab === 'pipeline'"
        id="monitor-panel-pipeline"
        role="tabpanel"
        tabindex="0"
        aria-labelledby="monitor-tab-pipeline"
      >
        <PipelinePanel
          :mootdx="metrics"
          :tdx-quant="tdxQuantMetrics"
          :thsdk="thsdkMetrics"
          :upstreams="gatewayStatus?.upstreams"
          :sampled-at="componentSampleAt"
          :now-sec="nowSec"
          :auto-refresh="autoRefresh"
          :load-error="pipelineLoadError"
        />
      </section>

      <!-- ===== 缓存 ===== -->
      <section
        v-show="activeTab === 'cache'"
        id="monitor-panel-cache"
        role="tabpanel"
        tabindex="0"
        aria-labelledby="monitor-tab-cache"
      >
        <!-- H2: 通道没报错、但缓存数据超期未更新时的变旧提示 (有报错由各卡的错误条说明) -->
        <el-alert
          v-if="cacheFreshness.staleNotice"
          type="warning"
          :title="cacheFreshness.staleNotice"
          show-icon
          :closable="false"
          class="gateway-alert"
        />

        <!-- 顶部 summary: 两层缓存 · 速览 (定位哪层出问题, 权威数值在子标签里) -->
        <CacheSummaryCard
          :resp-cache="respCache"
          :resp-foreign="statsFromForeignProcess"
          :breakdown-total-tools="breakdownTotalTools"
          :breakdown-error="breakdownLoadError"
          :metrics="metrics"
          :auto-refresh="autoRefresh"
          :resp-frozen="cacheFreshness.respFrozen"
          :l1-frozen="cacheFreshness.l1Frozen"
        />

        <!-- sub-tab 导航: 用 segmented 视觉与外层下划线 tab 分级 (见 .cache-subtabs) -->
        <nav
          class="cfg-subtabs cache-subtabs"
          role="tablist"
          aria-label="缓存子标签"
          @keydown="onCacheSubKeydown"
        >
          <button
            v-for="sub in CACHE_SUBTABS"
            :id="`cache-subtab-${sub.key}`"
            :key="sub.key"
            type="button"
            class="cfg-subtab"
            :class="{ active: activeCacheSub === sub.key }"
            role="tab"
            :aria-selected="activeCacheSub === sub.key"
            :aria-controls="`cache-panel-${sub.key}`"
            :tabindex="activeCacheSub === sub.key ? 0 : -1"
            @click="selectCacheSub(sub.key)"
          >{{ sub.label }}</button>
        </nav>

        <!-- 响应缓存 sub-tab: SessionBar + 例外说明 + RespCacheCard。
             嵌套层的 panel 不给 tabindex="0" —— 外层缓存面板已经是一个 Tab
             停靠点, 再给内层加会变成连着两跳、都停在同一片内容上。 -->
        <section
          v-show="activeCacheSub === 'resp'"
          id="cache-panel-resp"
          role="tabpanel"
          aria-labelledby="cache-subtab-resp"
          class="cache-pane"
        >
          <!-- 市场时段条: 短档此刻的生效语义, 仅响应缓存走交易时段感知 -->
          <SessionBar :session="session" class="cache-session" />

          <!-- 通用缓存模型装不下的两个特例, 避免误读; 具体时刻与生效档位以上方时段条为准, 此处不再写死 -->
          <p class="cache-note">
            特例：集合竞价快照在竞价期间走短档、竞价结束后定格；龙虎榜盘后发布，发布前缓存的是前一交易日数据。其余特殊工具以工具说明为准。
          </p>

          <RespCacheCard
            :cache="respCache"
            :foreign="statsFromForeignProcess"
            :initial-loading="initialLoading"
            :load-error="respLoadError"
            :rate-series="respRateSeries"
            :entries-series="liveEntriesSeries"
            :breakdown-rows="breakdownRows"
            :breakdown-loading="breakdownTableLoading"
            :breakdown-total-tools="breakdownTotalTools"
            :breakdown-error="breakdownLoadError"
            :breakdown-updated-at="breakdownUpdatedAt"
            :now-sec="nowSec"
            :frozen="cacheFreshness.respFrozen"
            :trend-caption="cacheTrendCaption"
            :cleanup-loading="cleanupLoading"
            :vacuum-loading="vacuumLoading"
            :clear-loading="clearLoading"
            @cleanup="onCleanup"
            @vacuum="onVacuum"
            @clear="onClear"
          />
        </section>

        <!-- MooTDX2 L1 sub-tab: 进程内缓存, 无 SessionBar (L1 不走交易时段感知) -->
        <section
          v-show="activeCacheSub === 'l1'"
          id="cache-panel-l1"
          role="tabpanel"
          aria-labelledby="cache-subtab-l1"
          class="cache-pane"
        >
          <Mootdx2L1Card
            :metrics="metrics"
            :initial-loading="initialLoading"
            :load-error="l1LoadError"
            :rate-series="l1RateSeries"
            :size-series="l1SizeSeries"
            :frozen="cacheFreshness.l1Frozen"
            :trend-caption="cacheTrendCaption"
            :reset-loading="resetL1Loading"
            class="tab-card-gap"
            @reset="onResetL1"
          />
        </section>
      </section>

      <!-- ===== 错误跟踪 ===== -->
      <section
        v-show="activeTab === 'errors'"
        id="monitor-panel-errors"
        role="tabpanel"
        tabindex="0"
        aria-labelledby="monitor-tab-errors"
      >
        <!-- M1: 错误跟踪自带独立轮询, 旧码与页头「自动刷新」开关完全解耦 ——
             关掉开关它照旧每 10s 拉一次。现在一并受控。 -->
        <ErrorTrackingPanel :active="activeTab === 'errors'" :auto-refresh="autoRefresh" />
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter, type LocationQueryValue } from 'vue-router'
import { Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import {
  FAST_POLL_INTERVAL_MS,
  POLL_INTERVAL_SEC,
  STALE_THRESHOLD_SEC,
} from '@/constants/time'
import { formatHMS } from '@/utils/time'
import { scrollPageTop } from '@/utils/scrollTop'
import { marketSession } from '@/utils/market-session'
import { getStatus as getStatusDirect } from '@/api/status'
import { errorMessage, isCanceledError } from '@/api/client'
import { parseHashTab, nextTabKey } from './_shared/hashTab'
import { deriveCacheFreshness, deriveTrendCaption } from './monitor/cache'
import {
  deriveGatewayFreshness,
  deriveGatewaySummary,
  type SummaryGroup,
} from './monitor/summary'
import { useGatewayRuntime } from '@/composables/useGatewayRuntime'
import SessionBar from '@/components/SessionBar.vue'
import UpstreamOverviewPanel from '@/components/runtime/UpstreamOverviewPanel.vue'
import { type UpstreamRow, type UpstreamStatus } from '@/api/status'
import {
  formatSnapshotTime,
  isSnapshotStale,
  snapshotAgeText,
} from '@/components/runtime/upstreamTable'
import CacheSummaryCard from '@/components/runtime/CacheSummaryCard.vue'
import RespCacheCard from '@/components/runtime/RespCacheCard.vue'
import Mootdx2L1Card from '@/components/runtime/Mootdx2L1Card.vue'
import PipelinePanel from '@/components/runtime/PipelinePanel.vue'
import { buildPipelines, pipelineBadge } from '@/components/runtime/pipelineLayers'
import ErrorTrackingPanel from '@/components/runtime/ErrorTrackingPanel.vue'
import TqProcessesPanel from '@/components/runtime/TqProcessesPanel.vue'

const {
  metrics,
  gatewayStatus,
  respCache,
  runtime,
  thsdkMetrics,
  tdxQuantMetrics,
  loadError,
  l1LoadError,
  respLoadError,
  thsdkLoadError,
  tdxQuantLoadError,
  runtimeLoadError,
  initialLoading,
  manualLoading,
  statsFromForeignProcess,
  componentSampleAt,
  autoRefresh,
  nowSec,
  ageSec,
  refreshLabel,
  l1RateSeries,
  l1SizeSeries,
  respRateSeries,
  liveEntriesSeries,
  breakdownRows,
  breakdownTotalTools,
  breakdownTableLoading,
  breakdownLoadError,
  breakdownUpdatedAt,
  resetL1Loading,
  cleanupLoading,
  vacuumLoading,
  clearLoading,
  load,
  loadComponentMetrics,
  fastPollActive,
  onResetL1,
  onCleanup,
  onVacuum,
  onClear,
} = useGatewayRuntime()

// 1s 时钟驱动交易时段条带倒计时
const session = computed(() => marketSession(new Date(nowSec.value * 1000)))

/**
 * L3: 开关提示的秒数一律从常量派生。旧码这里写死「每 10 秒」, 而同页
 * gatewayFreshText 却从 POLL_INTERVAL_MS 算 —— 改常量后两处说法会分家。
 * M1/H2: 同时把「错误跟踪」和「并发」快采纳进说明, 旧文案漏了这两条,
 * 用户以为关掉开关就全停了。
 */
const autoRefreshHint = computed(
  () =>
    `每 ${POLL_INTERVAL_SEC} 秒自动刷新 网关进程 / TQ策略进程 / 并发 / 缓存 / 错误跟踪；`
    + '「TQ策略进程」仅在该标签可见时轮询，进入时补采一次。'
    + `「并发」标签另按 ${FAST_POLL_INTERVAL_MS / 1000} 秒快采线程池快照,`
    + '关闭后进入该标签仍会补采一次。'
    + '「上游总览」是手动快照, 请用该标签内的刷新按钮。',
)

// ===== 子标签 ↔ URL (?tab=) 双向同步, 参照 OmniView =====
const route = useRoute()
const router = useRouter()
const TAB_KEYS = ['overview', 'gateway', 'tq-processes', 'pipeline', 'cache', 'errors'] as const
type MonitorTab = (typeof TAB_KEYS)[number]

// 初始标签从 URL 解析 (支持刷新/分享链接定位), 非法值回退 overview
const activeTab = ref<MonitorTab>(
  parseHashTab(route.query.tab, TAB_KEYS, 'overview'),
)

const tqProcesses = ref<InstanceType<typeof TqProcessesPanel> | null>(null)
const currentLoadError = computed(() => activeTab.value === 'tq-processes' ? tqProcesses.value?.error ?? '' : loadError.value)
const currentAgeSec = computed(() => activeTab.value === 'tq-processes' ? tqProcesses.value?.ageSec ?? 0 : ageSec.value)
const currentRefreshLabel = computed(() => activeTab.value === 'tq-processes' ? tqProcesses.value?.refreshLabel ?? '尚未加载' : refreshLabel.value)
const currentLoading = computed(() => activeTab.value === 'tq-processes' ? tqProcesses.value?.loading ?? false : manualLoading.value)
async function refreshCurrentTab(): Promise<void> {
  if (activeTab.value === 'tq-processes') await tqProcesses.value?.refresh()
  else await load(true)
}

// 浏览器前进/后退或外部改 query → 同步标签
watch(
  () => route.query.tab,
  (q: LocationQueryValue | LocationQueryValue[]) => {
    const tab = parseHashTab(q, TAB_KEYS, 'overview')
    if (tab !== activeTab.value) activeTab.value = tab
  },
)

/**
 * 顶层子标签定义 (驱动 v-for + 无障碍 id 关联)。由 TAB_KEYS 派生: 旧写法在
 * TAB_KEYS 与 TABS 里各列一遍 5 个 key, 加标签时漏一处不会报错, 只会让那个
 * 标签永远点不到 (URL ?tab= 能解析到, 标签条上却没有)。
 */
const TAB_TITLES: Record<MonitorTab, string> = {
  overview: '上游总览',
  gateway: '网关进程',
  'tq-processes': 'TQ策略进程',
  pipeline: '并发',
  cache: '缓存',
  errors: '错误跟踪',
}

const TABS: readonly { key: MonitorTab; title: string }[] = TAB_KEYS.map((key) => ({
  key,
  title: TAB_TITLES[key],
}))

/**
 * 切换顶层子标签。URL 写入只发生在用户点击/键盘切换时 —— 与「配置信息」
 * 「OMNI」一致。挂载时不再往 URL 里塞 ?tab=overview: 缺省标签不需要出现在
 * 地址栏, 复制出去的链接也更干净。
 */
function selectTab(tab: MonitorTab): void {
  if (activeTab.value === tab) return
  activeTab.value = tab
  void router.replace({ query: { ...route.query, tab } })
  // 与另三个带标签的页面一致: 各标签长短差异大, 不重置滚动会落到新标签中段。
  scrollPageTop()
}

/**
 * 顶层 tablist 方向键导航 (WAI-ARIA roving tabindex): Left/Right 循环切换,
 * Home/End 跳首尾; 与另三个页面共用 nextTabKey。
 */
function onTablistKeydown(e: KeyboardEvent): void {
  const target = nextTabKey(TAB_KEYS, activeTab.value, e.key)
  if (!target) return
  e.preventDefault()
  selectTab(target)
  void nextTick(() => {
    document.getElementById(`monitor-tab-${target}`)?.focus()
  })
}

// ===== 缓存 sub-tab (?cacheSub=) 双向同步 =====
// 仅当 activeTab==='cache' 时此 ref 才有视觉意义, 但始终同步 URL 以便
// 切到 cache 标签时直接定位到上次的 sub-tab。
const CACHE_SUBTAB_KEYS = ['resp', 'l1'] as const
type CacheSubTab = (typeof CACHE_SUBTAB_KEYS)[number]

const activeCacheSub = ref<CacheSubTab>(
  parseHashTab(route.query.cacheSub, CACHE_SUBTAB_KEYS, 'resp'),
)

watch(
  () => route.query.cacheSub,
  (q: LocationQueryValue | LocationQueryValue[]) => {
    activeCacheSub.value = parseHashTab(q, CACHE_SUBTAB_KEYS, 'resp')
  },
)

function selectCacheSub(tab: CacheSubTab): void {
  if (activeCacheSub.value === tab) return
  activeCacheSub.value = tab
  void router.replace({ query: { ...route.query, cacheSub: tab } })
  // B5: 与顶层 selectTab 同理 —— 响应缓存子页带明细表, 比 L1 子页长得多,
  // 滚到中部再切会落在新子页中段。
  scrollPageTop()
}

/** 缓存子标签定义 (驱动 v-for + 无障碍 id 关联)。 */
/** 与顶层同款: 标签由 CACHE_SUBTAB_KEYS 派生, 标题表穷尽校验。 */
const CACHE_SUBTAB_TITLES: Record<CacheSubTab, string> = {
  resp: '响应缓存',
  l1: 'MooTDX2 L1缓存',
}

const CACHE_SUBTABS: readonly { key: CacheSubTab; label: string }[] = CACHE_SUBTAB_KEYS.map(
  (key) => ({ key, label: CACHE_SUBTAB_TITLES[key] }),
)

/**
 * 缓存子 tablist 方向键导航 (WAI-ARIA roving tabindex): Left/Right 循环切换,
 * Home/End 跳首尾; 与 ConfigView 顶层 tablist 共用 nextTabKey。
 */
function onCacheSubKeydown(e: KeyboardEvent): void {
  const target = nextTabKey(CACHE_SUBTAB_KEYS, activeCacheSub.value, e.key)
  if (!target) return
  e.preventDefault()
  selectCacheSub(target)
  void nextTick(() => {
    document.getElementById(`cache-subtab-${target}`)?.focus()
  })
}

// ---- 上游总览: 自动刷新开启时随网关状态同步, 关闭时冻结 ----
// gatewayStatus 是自动刷新数据 (供 网关摘要 用)。折中方案: 页头「自动刷新」开启
// 时总览与它同步 (与「网关进程」标签实时一致); 关闭时冻结在最后一份快照,
// 只在手动「刷新」时更新。
const upstreamRows = ref<UpstreamRow[]>([])
const overviewLoading = ref(false)
// 总览是否已拿到过数据
const overviewEverLoaded = ref(false)
// 总览自己的快照时刻 (sec)。与全页 refreshLabel 解耦。
// L2: 一律取服务端 /api/status 的 timestamp, 不取客户端 nowSec —— 同页
// 「网关进程」的新鲜度文案用的就是 status.timestamp, 两个时戳必须同源。
const overviewFetchedAt = ref(0)
// 手动刷新失败的持久错误态 (成功后清空)。旧码只弹 toast, 消失后页面无任何痕迹。
const overviewRefreshError = ref<string | null>(null)

// 标题旁的快照说明: 「快照于 12:00:00 · 3 分钟前 · 随自动刷新 / 已冻结」
const overviewSnapshotText = computed(() => {
  if (!overviewEverLoaded.value) return ''
  const at = overviewFetchedAt.value
  const mode = autoRefresh.value ? '随自动刷新' : '已冻结'
  return `快照于 ${formatSnapshotTime(at, nowSec.value)} · ${snapshotAgeText(at, nowSec.value)} · ${mode}`
})

interface OverviewAlert {
  type: 'warning' | 'error'
  title: string
  description: string
}

// 提示条只在需要用户动作时出现: 首拉未成功 / 手动刷新失败 / 冻结且快照过期。
const overviewAlert = computed<OverviewAlert | null>(() => {
  if (!overviewEverLoaded.value) {
    const err = overviewRefreshError.value ?? loadError.value
    return {
      type: err ? 'error' : 'warning',
      title: '上游状态尚未加载',
      description: err
        ? `拉取失败 (${err})。可点面板内「刷新」单独重试。`
        : '正在等待首次 /api/status 返回。',
    }
  }
  const at = overviewFetchedAt.value
  if (overviewRefreshError.value) {
    return {
      type: 'warning',
      title: `上游状态刷新失败: ${overviewRefreshError.value}`,
      description: `下表仍是 ${snapshotAgeText(at, nowSec.value)} 的快照, 请稍后点「刷新」重试。`,
    }
  }
  if (!autoRefresh.value && isSnapshotStale(at, nowSec.value)) {
    return {
      type: 'warning',
      title: `快照已过期 (${snapshotAgeText(at, nowSec.value)})`,
      description: '自动刷新已关闭, 本页数据不会更新。请点「刷新」获取最新状态, 或打开页头自动刷新。',
    }
  }
  return null
})

// L4: 总览手动刷新自己的 AbortController。不复用主轮询那条 (它由 composable
// 在 unmount 时 abort), 但同样要在 unmount 时取消在途请求。
const overviewAc = new AbortController()

// 管线标签激活时 2.5s 快速采样 (历史K线突发 <1s, 10s 抓不到),
// 离开标签立即停止, 不增加后台负担。
let fastTimer: ReturnType<typeof setInterval> | null = null

function stopFastPoll(): void {
  if (fastTimer) {
    clearInterval(fastTimer)
    fastTimer = null
  }
}

/**
 * H2: 快采同时受「当前标签」与页头「自动刷新」开关约束, 回调内再跳过隐藏页。
 * 旧码只按标签起停: 关掉开关它照跑, 浏览器切到后台也照跑 —— 只要停在「并发」
 * 标签就是无限期 1.2 req/s 打后端, 与开关文案说的完全相反。
 */
function syncFastPoll(): void {
  stopFastPoll()
  const onPipelineTab = activeTab.value === 'pipeline'
  const want = onPipelineTab && autoRefresh.value
  fastPollActive.value = want
  if (!onPipelineTab) return
  // F3: 切入标签即补采一次, 与自动刷新开关无关。否则关掉开关后进入本标签
  // 只能看到上一次 10s 轮询的旧值, 面板却宣称"实时"。
  void loadComponentMetrics()
  if (!want) return
  fastTimer = setInterval(() => {
    if (typeof document !== 'undefined' && document.hidden) return
    void loadComponentMetrics()
  }, FAST_POLL_INTERVAL_MS)
}

// immediate 保留: 深链 (如 ?tab=pipeline) 直接落到管线标签时, 非 immediate 的
// watch 不触发, fastPollActive 停在 false 且快采定时器从不启动, 页面退回 10s
// 粗粒度刷新, 抓不到 <1s 的历史K线突发。
// URL 写回不在这里做 (由 selectTab 负责): 否则首屏就会把缺省标签塞进地址栏。
watch([activeTab, autoRefresh], syncFastPoll, { immediate: true })

// 浏览器切回前台时立即补采: 定时器在后台期间一直跳过, 不补的话最多再等一个
// 快采周期才刷新, 期间面板仍显示后台前的旧值。
function onVisibilityChange(): void {
  if (document.hidden) return
  if (activeTab.value !== 'pipeline') return
  void loadComponentMetrics()
}

if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', onVisibilityChange)
}

onBeforeUnmount(() => {
  stopFastPoll()
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', onVisibilityChange)
  }
  overviewAc.abort()
})

// ---- 上游总览行: 从 {name: info} 拆成带 name 的数组 ----
function toUpstreamRows(
  upstreams: Record<string, UpstreamStatus> | undefined,
): UpstreamRow[] {
  // name 放在展开之后: 即使后端 info 里带了 name 字段, 也以 map 的 key 为准。
  return Object.entries(upstreams ?? {}).map(([name, info]) => ({ ...info, name }))
}

// 总览与网关状态的同步规则 (折中方案):
//  - 首次拿到 status: 无条件同步一次, 并置位 overviewEverLoaded (H1);
//  - 之后「自动刷新」开启: 随 gatewayStatus 持续同步, 与「网关进程」标签一致;
//  - 「自动刷新」关闭: 冻结在最后一份快照, 只有手动「刷新」才更新。
// 快照时刻只增不减: 手动刷新拿到的快照若比自动轮询的新, 不被较旧的轮询结果覆盖。
function syncOverviewFromStatus(): void {
  const s = gatewayStatus.value
  if (!s) return
  if (overviewEverLoaded.value) {
    if (!autoRefresh.value) return
    if (s.timestamp < overviewFetchedAt.value) return
  }
  upstreamRows.value = toUpstreamRows(s.upstreams)
  overviewFetchedAt.value = s.timestamp
  overviewEverLoaded.value = true
  overviewRefreshError.value = null
}

// 同时监听 autoRefresh: 冻结后重新打开开关, 应立即追平最新状态, 不必等下一轮轮询。
watch([gatewayStatus, autoRefresh], syncOverviewFromStatus)

// 手动「刷新」总览: 单独拉一次 status (复用网关 getStatus), 只更新总览副本。
async function refreshOverview(): Promise<void> {
  // L4: 连点「刷新」旧码会并发多个 getStatus(), 返回顺序不定 → 快照可能落在
  // 较旧那一次上。按钮本身带 :loading, 这里再补一道在途守卫。
  if (overviewLoading.value) return
  overviewLoading.value = true
  try {
    const data = await getStatusDirect({ signal: overviewAc.signal })
    upstreamRows.value = toUpstreamRows(data.upstreams)
    overviewFetchedAt.value = data.timestamp
    overviewEverLoaded.value = true
    overviewRefreshError.value = null
  } catch (e) {
    // M1: 旧码只有 try/finally, 失败无反馈 + unhandled rejection, 用户误以为刷新成功。
    // 主动取消 (unmount) 不弹错也不写错误态; 其余失败除 toast 外落到持久错误态,
    // 由 overviewAlert 展示, 直到下一次成功刷新才清除。
    if (!isCanceledError(e)) {
      const msg = errorMessage(e, '上游状态刷新失败')
      overviewRefreshError.value = msg
      ElMessage.error(msg)
    }
  } finally {
    overviewLoading.value = false
  }
}

// ---- 网关进程标签: 全部指标 tile (上游健康 2 + 运行态 6) ----
// 派生逻辑抽到 views/monitor/summary.ts (纯函数, 可脱离 plugin-vue 单测)。
// M3/B1: 旧版这里同时渲染 <RuntimeStrip> (6 格) + gatewaySummary (2 格), 两套
// 网格、两套断点、两种 tile 样式, 且 PID / 调用数重复出现。现在合成一张网格。
const freshness = computed(() =>
  deriveGatewayFreshness({
    status: gatewayStatus.value,
    runtime: runtime.value,
    nowSec: nowSec.value,
    autoRefresh: autoRefresh.value,
    statusError: respLoadError.value,
    runtimeError: runtimeLoadError.value,
  }),
)

// 缓存标签的新鲜度: 响应缓存 (status 口径) 与 MooTDX2 L1 (组件指标采样时刻) 分别判定 (H2)
const cacheFreshness = computed(() =>
  deriveCacheFreshness({
    status: gatewayStatus.value,
    componentSampleAt: componentSampleAt.value,
    nowSec: nowSec.value,
    autoRefresh: autoRefresh.value,
    respLoadError: respLoadError.value,
    l1LoadError: l1LoadError.value,
  }),
)

// M3: 趋势说明随自动刷新开关变化, 两张缓存卡共用同一文案
const cacheTrendCaption = computed(() => deriveTrendCaption(autoRefresh.value))

// 状态通道失败 / 超期未更新时, 上游健康两格去色并标「已冻结」(F1/F2)
const gatewaySummary = computed(() =>
  deriveGatewaySummary(gatewayStatus.value, runtime.value, {
    statusFrozen: freshness.value.statusFrozen,
  }),
)

// L1: 按 SummaryItem.group 拆成两组, 小标题与格数都由数据派生, 不写死「6 格」
const METRIC_GROUP_TITLES: Record<SummaryGroup, string> = {
  health: '上游健康',
  runtime: '运行态',
}
const metricGroups = computed(() =>
  (Object.keys(METRIC_GROUP_TITLES) as SummaryGroup[]).map((key) => ({
    key,
    title: METRIC_GROUP_TITLES[key],
    items: gatewaySummary.value.filter((s) => s.group === key),
  })),
)

/** 秒级时间戳 → 「HH:MM:SS」, 空值回退占位。 */
function freshAt(tsSec: number | null | undefined): string {
  return tsSec ? formatHMS(tsSec * 1000) : '—'
}

/**
 * B3/L2: 数据时刻与刷新节奏分两行。第一行说两个来源各自的快照时刻 (/api/status
 * 与 /api/runtime 是两条独立通道, 页头 refreshLabel 只跟踪前者); 第二行说节奏。
 */
const gatewayFreshText = computed(
  () =>
    `上游健康取自 ${freshAt(gatewayStatus.value?.timestamp)} · `
    + `运行态取自 ${freshAt(runtime.value?.timestamp)}。`,
)

const gatewayCadenceText = computed(() =>
  autoRefresh.value
    ? `每 ${POLL_INTERVAL_SEC} 秒自动刷新。`
    : '自动刷新已关闭, 数据不会自行更新。',
)

/** 状态通道失败提示的补充: 说清「上游健康」是旧值还是从未读到。 */
const statusFrozenText = computed(() =>
  gatewayStatus.value
    ? `「${METRIC_GROUP_TITLES.health}」已冻结于 ${freshAt(gatewayStatus.value.timestamp)}, 是上一次成功读取的值, 不是实时数据; 在此之前不要据此判断上游是否健康。`
    : `「${METRIC_GROUP_TITLES.health}」从未成功加载, 显示「未加载」/「—」。`,
)

/** 运行态失败提示的补充: 说清是旧数据还是从没读到过, 格数不写死。 */
const runtimeFrozenText = computed(() =>
  runtime.value
    ? `「${METRIC_GROUP_TITLES.runtime}」已冻结于 ${freshAt(runtime.value.timestamp)}, 是上一次成功读取的值, 不是实时数据。`
    : `「${METRIC_GROUP_TITLES.runtime}」从未成功加载, 一律显示「—」(与「读到 0」区分)。`,
)

/**
 * 「并发」标签徽标 = buildPipelines 结果经 pipelineBadge 汇总 (排队 + 等待 + 告警数),
 * 与 PipelinePanel 每张卡 summary 同源。悬停 title 拆开排队/等待 —— 两者是不同的请求。
 * THSDK 的 executor 排队不可信 (queued=null) 不计入; 熔断/限频冷却等告警态单独显示「!」。
 */
/** M2: 并发标签只关心三个组件指标源的失败 (不含缓存/运行态), 汇总后传给面板。 */
const pipelineLoadError = computed(() =>
  [l1LoadError.value, thsdkLoadError.value, tdxQuantLoadError.value]
    .filter(Boolean)
    .join('；'),
)

// 徽标直接复用面板同一套 buildPipelines, 口径只剩 pipelineLayers.ts 一处。
// 停用上游 (F2) 由 buildPipelines 输出空层, 不会再把冻结值计入。
const pipelines = computed(() => {
  const ups = gatewayStatus.value?.upstreams
  return buildPipelines({
    mootdx: metrics.value,
    tdxQuant: tdxQuantMetrics.value,
    thsdk: thsdkMetrics.value,
    mootdxEnabled: ups?.mootdx2?.enabled,
    tdxQuantEnabled: ups?.tdx_quant?.enabled,
    thsdkEnabled: ups?.thsdk?.enabled,
  })
})

const badge = computed(() => pipelineBadge(pipelines.value))
const backlogTotal = computed(() => badge.value.queued + badge.value.waiters)
const badgeVisible = computed(() => backlogTotal.value > 0 || badge.value.alerts > 0)
// 有积压显示数字; 仅有告警态 (熔断/限频冷却/排空/指标未加载) 显示「!」
const badgeText = computed(() => (backlogTotal.value > 0 ? String(backlogTotal.value) : '!'))
const badgeTitle = computed(() => {
  const { queued, waiters, alerts } = badge.value
  const parts = [`排队 ${queued}`, `等待 ${waiters}`]
  if (alerts > 0) parts.push(`${alerts} 个组件告警`)
  return parts.join(' · ')
})
</script>

<style scoped>
/* view-* 类已抽到 web/src/styles/view-header.css (全局) */
/* .last-refresh 三态同样已上提到 view-header.css (ConfigView / OmniView 共用) */

.auto-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  cursor: default;
}

/* 页头与子标签由 .cfg-sticky-head 统一吸顶 (全局规则把 .view-header 降级为
   static), 这里不再需要覆写 —— 长标签页 (上游总览 / 缓存) 滚动后标题和标签
   都还在, 与另三页一致。 */

/* 网关进程指标网格: 8 格固定 4 列 (两行), 断点逐级降列。
   不用 repeat(auto-fit, …) —— auto-fit 会折叠空轨道, 上游健康 2 格与运行态
   6 格的 tile 数不同, 每行实际列宽会错位, 两区无法对齐成同一张表。 */
.metric-groups {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.metric-group-title {
  margin: 0 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
}

.metric-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
  gap: 10px;
  margin: 0;
}

/* dl/dt/dd 语义: 重置 UA 默认的 dd 缩进。状态只用色点 + 左侧 3px 色条表达,
   文字保持正文色 (与 .pipeline-note.is-warn 同一范式, 满足对比度)。 */
.metric-tile {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  padding: 12px 14px;
  border: 1px solid var(--el-border-color-lighter);
  border-left-width: 3px;
  border-radius: 8px;
  background: var(--el-fill-color-blank);
}

.metric-tile.is-good { border-left-color: var(--el-color-success); }
.metric-tile.is-warn { border-left-color: var(--el-color-warning); }
.metric-tile.is-bad { border-left-color: var(--el-color-danger); }

.metric-tile-label {
  font-size: 11px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.metric-tile-value {
  display: inline-flex;
  align-items: baseline;
  gap: 7px;
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
  /* 长文案 (「全部 7 个上游已禁用」「3 个未知 (启动中)」) 允许换行, 不撑破格子 */
  overflow-wrap: anywhere;
}

.metric-tile-note {
  margin: 0;
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.metric-tile-unit {
  font-size: 11px;
  font-weight: 400;
  color: var(--el-text-color-secondary);
}

.metric-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  /* 与 15px 加粗数字并排, baseline 对齐会把小圆点拽到基线上, 这里显式居中 */
  align-self: center;
}

.metric-note {
  margin: 10px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.dot-good { background: var(--el-color-success); }
.dot-warn { background: var(--el-color-warning); }
.dot-bad { background: var(--el-color-danger); }
/* 「未加载 / 未配置上游」: 不带判断的中性灰, 不能伪装成健康绿点 */
.dot-neutral { background: var(--el-text-color-placeholder); }

.gateway-alert {
  margin-bottom: 12px;
}

/* 缓存子标签: 与外层 .cfg-subtabs (下划线 tab) 明确分级 —— 用分段控件
   (segmented) 视觉, 读作"当前标签内的过滤"而非"又一层 tab"。同时补上总览卡
   与子标签之间的间距 (全局 .cfg-subtabs 只有 margin-bottom, 与上方 el-card
   贴死, 上下不对称)。 */
.cache-subtabs {
  gap: 4px;
  margin-top: 12px;
  margin-bottom: 14px;
  padding: 3px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color);
  overflow: visible;
}

.cache-subtabs .cfg-subtab {
  border-bottom: 0;
  margin-bottom: 0;
  padding: 5px 14px;
  border-radius: 6px;
  font-size: 13px;
}

.cache-subtabs .cfg-subtab.active,
.cache-subtabs .cfg-subtab[aria-selected='true'] {
  background: var(--el-bg-color);
  border-bottom-color: transparent;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}

/* 缓存标签内的市场时段条 */
.cache-session {
  margin-bottom: 12px;
}

/* 缓存标签内的特例说明 (左色条 + 浅背景, 与核心 cache-layers-hint 区分) */
.cache-note {
  margin: 0 2px 12px;
  padding: 8px 12px;
  border-radius: 8px;
  border-left: 3px solid var(--el-color-warning-light-5);
  background: var(--el-fill-color-light);
  font-size: 12px;
  color: var(--el-text-color-regular);
  line-height: 1.6;
}

/* 缓存标签内两张卡的间距 */
.tab-card-gap {
  margin-top: 12px;
}

/* 上游总览陈旧提示条 */
.overview-stale-alert {
  margin-bottom: 12px;
}
</style>
