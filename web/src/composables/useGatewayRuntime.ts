import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { errorMessage, isCanceledError } from '@/api/client'
import { getUpstreamMetrics } from '@/api/upstream-metrics'
import type { UpstreamMetrics, ThsdkMetrics } from '@/api/upstream-metrics'
import { getStatus, type CacheStats, type GatewayStatus } from '@/api/status'
import { getRuntimeStats, type RuntimeStats } from '@/api/runtime'
import {
  type CacheToolBreakdownRow,
  cleanupCache,
  clearCache,
  getCacheToolBreakdown,
  resetUpstreamL1,
  vacuumCache,
} from '@/api/cache'
import { POLL_INTERVAL_MS, STALE_THRESHOLD_SEC, TREND_SAMPLES } from '@/constants/time'
import { formatRefreshLabel } from '@/utils/time'

/** breakdown 降频: 每 6 轮 10s 轮询刷一次 (≈60s)。 */
const BREAKDOWN_REFRESH_CYCLES = 6

export interface ConfirmOptions {
  message: string
  title: string
  confirmText: string
  type?: 'warning' | 'info'
  confirmClass?: string
}

/** 用户通知口: 默认走 Element Plus, 测试注入假实现。 */
export interface RuntimeNotifier {
  success(message: string): void
  error(message: string): void
  confirm(options: ConfirmOptions): Promise<boolean>
}

const defaultNotifier: RuntimeNotifier = {
  success: (message) => {
    ElMessage.success(message)
  },
  error: (message) => {
    ElMessage.error(message)
  },
  confirm: async (options) => {
    try {
      await ElMessageBox.confirm(options.message, options.title, {
        confirmButtonText: options.confirmText,
        cancelButtonText: '取消',
        type: options.type,
        confirmButtonClass: options.confirmClass,
      })
      return true
    } catch {
      return false // 用户取消
    }
  },
}

export interface UseGatewayRuntimeOptions {
  notifier?: RuntimeNotifier
  /**
   * false = 不挂生命周期 (单测): 不创建时钟/轮询, 返回本地时间戳兜底。
   * 默认 true, 走正式 useAutoRefresh。
   */
  lifecycle?: boolean
}

/**
 * 网关运行监控页的全部编排: 三源 (mootdx2 指标 / 网关状态 / 运行态)
 * allSettled 独立结算、趋势采样环、breakdown 降频、四个管理动作。
 * 从 .vue 抽出以便脱离 plugin-vue 直接单测。
 */
export function useGatewayRuntime(options: UseGatewayRuntimeOptions = {}) {
  const notify = options.notifier ?? defaultNotifier
  const withLifecycle = options.lifecycle ?? true

  const metrics = ref<UpstreamMetrics | null>(null)
  const gatewayStatus = ref<GatewayStatus | null>(null)
  const respCache = ref<CacheStats | null>(null)
  const runtime = ref<RuntimeStats | null>(null)
  const thsdkMetrics = ref<ThsdkMetrics | null>(null)
  const tdxQuantMetrics = ref<UpstreamMetrics | null>(null)
  const initialLoading = ref(false)
  const manualLoading = ref(false)
  // H3: 聚合所有关键源 (网关主状态 / MooTDX2 / THSDK / TDX 量化 / 运行态) 的失败。
  // 顶层 banner (last-refresh 红/黄) 反映"任意关键源失败", 不再仅看 status。
  // 各子卡仍保留自己的 *LoadError, 不丢上下文。
  const respLoadError = ref('')
  const l1LoadError = ref('')
  const thsdkLoadError = ref('')
  // M1: tdx_quant 旧码失败既不挂错也不进聚合 → 并发标签上 TDX 卡冻结/清空却无任何告警。
  const tdxQuantLoadError = ref('')
  const runtimeLoadError = ref('')
  const loadError = computed<string>(
    () =>
      respLoadError.value
      || l1LoadError.value
      || thsdkLoadError.value
      || tdxQuantLoadError.value
      || runtimeLoadError.value,
  )

  // 时间戳/时钟: 默认挂生命周期 (1s 时钟 + 轮询 + visibility 重拉); 单测可走本地兜底。
  const autoRefresh = ref(true)
  const nowSec = ref(Math.floor(Date.now() / 1000))
  const lastFetchSec = ref(0)
  const ageSec = computed(() =>
    lastFetchSec.value ? Math.max(0, nowSec.value - lastFetchSec.value) : 0,
  )
  function markFetched(timestampSec?: number): void {
    lastFetchSec.value = timestampSec ?? Math.floor(Date.now() / 1000)
  }
  function resetFetched(): void {
    lastFetchSec.value = 0
  }

  // M2: 轮询 AbortController — 组件 unmount 时一次性取消所有在途请求,
  // 避免 setInterval 触发的请求在 unmount 后继续跑完、占后端连接。
  // 声明必须早于 load(): load 体内直接读 ac.signal, 放在后面只是靠"调用时机
  // 晚于 setup"侥幸不触发 TDZ。
  const ac = new AbortController()

  let inFlight = false
  let pollCount = 0
  /** 手动刷新撞在途轮询时排队: 本轮结束后补一次真正的手动刷新。 */
  let pendingManual = false
  /**
   * 管理操作 (cleanup/vacuum/clear/resetL1) 收尾的强制 breakdown 刷新
   * 撞在途轮询时排队 (H2): 旧码 manual=false 不排队, refreshBreakdown 参数
   * 被 inFlight 早退丢弃 → 破坏性操作后最长 60s 看到旧明细。
   */
  let pendingBreakdownRefresh = false
  /** 任一主源成功过即锁存: 之前 firstLoad 只看两源是否为 null, 两源持续
   * 失败时每轮都算首屏 → 遮罩反复闪。 */
  let everLoaded = false
  /** breakdown 首次成功 (含空结果) 后锁存: 此前每轮重试, 成功后降频。
   * 否则主源持续失败时 breakdown 会跟着每轮空跑。 */
  let breakdownFirstSucceeded = false

  // 趋势采样环: 源失败对应字段为 null, Sparkline 留缺口。
  interface TrendSample {
    l1Rate: number | null
    l1Size: number | null
    respRate: number | null
    liveEntries: number | null
  }
  const samples = ref<TrendSample[]>([])
  const breakdownRows = ref<CacheToolBreakdownRow[]>([])
  const breakdownTotalTools = ref(0)
  const breakdownLoading = ref(false)
  const breakdownEverLoaded = ref(false)
  /**
   * breakdown 首次拉取失败时的提示 (M4): 旧码空 catch 静默, 表格
   * 「暂无缓存条目」与 status「总条目 N」自相矛盾。成功后清空。
   */
  const breakdownLoadError = ref('')

  /** breakdown 最近一次成功刷新时刻 (epoch 秒)。明细每 ≈60s 才刷一次,
   *  与 10s 的统计不同步, 卡片据此标注自己的数据时间。0 = 从未成功。 */
  const breakdownUpdatedAt = ref(0)

  /** 遮罩只在首屏 (含首次失败) 显示; 之后静默刷新, 表格不再每轮闪烁。 */
  const breakdownTableLoading = computed(() =>
    breakdownLoading.value && !breakdownEverLoaded.value,
  )

  // 管理操作 loading
  const resetL1Loading = ref(false)
  const cleanupLoading = ref(false)
  const vacuumLoading = ref(false)
  const clearLoading = ref(false)

  const gatewayPid = ref(0)

  /** 最近一次组件指标 (mootdx2 / tdx_quant / thsdk) 成功采样的本地时刻 (sec)。
   * 页头 refreshLabel 只跟踪 /api/status, 并发面板需要自己的时间戳。 */
  const componentSampleAt = ref(0)

  /** F4: 组件指标写入序号。主轮询与 2.5s 快采共用一组 ref, 只有最后发出的
   * 请求可以落盘 —— 否则慢响应会把先到的新快照覆盖成旧值 (时间倒流)。 */
  let componentSeq = 0

  /** F8: 聚合到面板的错误必须带组件归属 —— errorMessage 优先返回后端业务
   * 错误 (如 "upstream 'x' not registered"), 三条拼起来后没有主语。 */
  function componentError(label: string, error: unknown, fallback: string): string {
    return `${label}: ${errorMessage(error, fallback)}`
  }

  /** 配置里是否启用该上游。状态未知 (首轮 /api/status 未返回) 时按启用处理 ——
   * 宁可多打一次请求, 也不能把"还没读到状态"当成"已停用"而漏采。 */
  function upstreamEnabled(name: string): boolean {
    return gatewayStatus.value?.upstreams?.[name]?.enabled !== false
  }

  /** stats 文件来自异进程时, 响应卡命中率整体抑制 (唯一判定, 多处共用)。 */
  function foreignStats(cache: CacheStats | null, pid: number): boolean {
    return cache?.stats_pid != null && cache.stats_pid !== pid
  }

  const statsFromForeignProcess = computed(() =>
    foreignStats(respCache.value, gatewayPid.value),
  )

  // 序列不过滤 null: Sparkline 按全样本序号定位, null 即缺口
  function seriesOf(pick: (sample: TrendSample) => number | null): (number | null)[] {
    return samples.value.map(pick)
  }

  const l1RateSeries = computed(() => seriesOf((sample) => sample.l1Rate))
  const l1SizeSeries = computed(() => seriesOf((sample) => sample.l1Size))
  const respRateSeries = computed(() => seriesOf((sample) => sample.respRate))
  const liveEntriesSeries = computed(() => seriesOf((sample) => sample.liveEntries))

  /**
   * M3: formatRefreshLabel 只在 lastFetchSec===0 时报「刷新失败」, 而 loadError
   * 是四源聚合 —— /api/runtime 单独挂掉时 /api/status 仍成功、时戳照样刷新,
   * 页头于是渲染成红色的「刚刚刷新」: 颜色说失败、文字说新鲜。这里给"有时戳
   * 但仍有源失败"的态补一句, 让文字与颜色一致 (具体是哪个源走 title 提示)。
   */
  const refreshLabel = computed(() => {
    const base = formatRefreshLabel({
      loadError: loadError.value,
      lastFetchSec: lastFetchSec.value,
      ageSec: ageSec.value,
    })
    return loadError.value && lastFetchSec.value ? `${base} · 部分数据源失败` : base
  })

  /** 管线标签的 2.5s 快采是否在跑: 是 → 全局 10s 轮询跳过 mootdx/thsdk
   *  metrics (快采已在更频繁地更新它们), 消除重复请求。 */
  const fastPollActive = ref(false)

  async function load(manual = false, refreshBreakdown = false): Promise<void> {
    if (inFlight) {
      if (manual) {
        // 不丢点击: 排队, 本轮结束后补刷; loading 持续到补刷完成。
        pendingManual = true
        manualLoading.value = true
      } else if (refreshBreakdown) {
        // H2: 操作后的强制 breakdown 刷新也排队, 不被丢弃。
        pendingBreakdownRefresh = true
      }
      return
    }
    inFlight = true
    pollCount += 1
    const firstLoad = !everLoaded
    if (firstLoad) initialLoading.value = true
    if (manual) manualLoading.value = true
    // loadError 现在是 computed 聚合, 不再手动 reset。

    // 五源独立结算: 单源失败不拖垮其余卡片
    // 管线快采在跑时, 三个组件 metrics 跳过 (返回哨兵, 下方 handler 识别后不更新)。
    const skip = Promise.resolve({ skipped: true })
    // 手动刷新 (manual) 强制拉取组件指标; 仅自动轮询在快采运行时才跳过。
    const fetchComponents = !fastPollActive.value || manual
    // F2: 停用上游的 client 不在 registry, metrics 接口回 404 —— 那是"没有这个
    // 组件", 不是"读不到数据"。跳过它且不计入 *LoadError, 面板据 upstreams
    // 渲染中性「已停用」。
    const wantMootdx = fetchComponents && upstreamEnabled('mootdx2')
    const wantThsdk = fetchComponents && upstreamEnabled('thsdk')
    const wantTdxQuant = fetchComponents && upstreamEnabled('tdx_quant')
    // F4: 只有真正会写组件 ref 的请求才占用序号; 跳过组件的轮询不能把
    // 在途快采判成过期。
    const seq = fetchComponents ? ++componentSeq : 0
    // M2: 全部 fetch 挂 abortSignal, 组件 unmount 时 abort() 取消在途请求。
    const signal = ac.signal
    const [metricsResult, statusResult, runtimeResult, thsdkResult, tdxQuantResult] = await Promise.allSettled([
      wantMootdx ? getUpstreamMetrics('mootdx2', { signal }) : skip,
      getStatus({ signal }),
      getRuntimeStats({ signal }),
      // M6: 显式指定 thsdk 的 metrics 真实类型。
      wantThsdk ? getUpstreamMetrics<ThsdkMetrics>('thsdk', { signal }) : skip,
      wantTdxQuant ? getUpstreamMetrics('tdx_quant', { signal }) : skip,
    ])
    // 本轮已落后于后发出的请求: 组件相关写入全部丢弃 (status/runtime 不受影响)。
    const stale = seq !== 0 && seq !== componentSeq

    const sample: TrendSample = {
      l1Rate: null,
      l1Size: null,
      respRate: null,
      liveEntries: null,
    }

    /** 真实返回 (不是快采跳过时的 {skipped} 哨兵)。 */
    const gotRealData = (r: PromiseSettledResult<unknown>): boolean => {
      if (r.status !== 'fulfilled') return false
      const v = r.value as Record<string, unknown> | null
      return !(v !== null && typeof v === 'object' && 'skipped' in v)
    }

    if (metricsResult.status === 'fulfilled' && !('skipped' in metricsResult.value)) {
      const m = metricsResult.value.metrics
      if (!stale) {
        metrics.value = m
        l1LoadError.value = ''
        sample.l1Rate = m.daily_l1?.hit_rate ?? null
        sample.l1Size = m.daily_l1?.size ?? null
      } else {
        // 过期快照不落盘, 趋势用当前已知值回填, 不留假缺口
        sample.l1Rate = metrics.value?.daily_l1?.hit_rate ?? null
        sample.l1Size = metrics.value?.daily_l1?.size ?? null
      }
    } else if (metricsResult.status === 'fulfilled') {
      // M2: 快采在跑 (fastPollActive) 时本轮跳过 mootdx metrics, 但 2.5s 快采
      // 已在更新 metrics.value。旧码此处直接留 null → 管线标签激活期间, 每 10s
      // 主轮询都往 L1 趋势序列塞一个假缺口 (Sparkline 断点), 与"快采更密"相悖。
      // 回填当前已知值, 趋势连续。
      const m = metrics.value
      sample.l1Rate = m?.daily_l1?.hit_rate ?? null
      sample.l1Size = m?.daily_l1?.size ?? null
    } else if (metricsResult.status === 'rejected') {
      // M2: 主动取消 (unmount) 不当作失败, 不污染 loadError。
      if (!isCanceledError(metricsResult.reason) && !stale) {
        l1LoadError.value = componentError('MooTDX2', metricsResult.reason, '指标加载失败')
      }
    }

    if (thsdkResult.status === 'fulfilled' && !('skipped' in thsdkResult.value)) {
      if (!stale) {
        thsdkMetrics.value = thsdkResult.value.metrics
        thsdkLoadError.value = ''
      }
    } else if (thsdkResult.status === 'rejected') {
      // M1: 失败保留旧值 (与快采一致), 不置 null —— 置 null 会让面板显示
      // 「未采样」, 把请求失败说成还没轮到。失败由 thsdkLoadError 告警。
      if (!isCanceledError(thsdkResult.reason) && !stale) {
        thsdkLoadError.value = componentError('THSDK', thsdkResult.reason, '指标加载失败')
      }
    }

    // tdx_quant 指标: 阻塞线程池快照 (Route A: 与 mootdx2 拆开独立显示)。
    // M1: 失败保留旧值并挂 tdxQuantLoadError (计入页头聚合), 不再置 null 伪装成「未采样」。
    if (tdxQuantResult.status === 'fulfilled' && !('skipped' in tdxQuantResult.value)) {
      if (!stale) {
        tdxQuantMetrics.value = tdxQuantResult.value.metrics
        tdxQuantLoadError.value = ''
      }
    } else if (tdxQuantResult.status === 'rejected') {
      if (!isCanceledError(tdxQuantResult.reason) && !stale) {
        tdxQuantLoadError.value = componentError('TDX 量化', tdxQuantResult.reason, '指标加载失败')
      }
    }

    // F3: 三个组件源任一真实返回即刷新采样时刻。同批拉取, 用本地接收时刻,
    // 与 /api/status 的 timestamp 无关 (页头的刷新标签不覆盖组件指标)。
    if (!stale && (gotRealData(metricsResult) || gotRealData(thsdkResult) || gotRealData(tdxQuantResult))) {
      componentSampleAt.value = Math.floor(Date.now() / 1000)
    }

    if (statusResult.status === 'fulfilled') {
      const status = statusResult.value
      gatewayStatus.value = status
      respCache.value = status.cache
      gatewayPid.value = status.pid ?? 0
      respLoadError.value = ''
      const c = status.cache
      // 异进程 stats 不进趋势, 避免旧比率污染当前序列
      sample.respRate =
        !foreignStats(c, status.pid ?? 0) && c.hit_rate != null
          ? c.hit_rate
          : null
      sample.liveEntries = c.live_entries ?? null
      markFetched()
      // F2: 首轮 status 与组件指标并行发出 —— 停用上游可能已经打了一次 404。
      // 按 status 的 enabled 复位, 避免留下"停用 = 故障"的假告警。
      const ups = status.upstreams
      if (ups?.mootdx2?.enabled === false) l1LoadError.value = ''
      if (ups?.thsdk?.enabled === false) thsdkLoadError.value = ''
      if (ups?.tdx_quant?.enabled === false) tdxQuantLoadError.value = ''
    } else {
      if (!isCanceledError(statusResult.reason)) {
        respLoadError.value = errorMessage(statusResult.reason, '请检查网关是否运行')
        resetFetched()
      }
    }

    // runtime 源: 失败保留上一次数据 (冻结值仍可读), 但挂独立错误面并计入
    // loadError。旧码此处完全静默 → /api/runtime 503 时网关进程标签把上一次
    // 快照当实时数据展示, 用户无从判断新鲜度。
    if (runtimeResult.status === 'fulfilled') {
      runtime.value = runtimeResult.value
      runtimeLoadError.value = ''
    } else if (!isCanceledError(runtimeResult.reason)) {
      runtimeLoadError.value = errorMessage(runtimeResult.reason, '无法加载网关运行态')
    }

    // 任一主源成功 = 页面已拿到过真实数据, 锁存首屏。
    // M4: skip 哨兵 ({skipped:true}) 的 status 同样是 'fulfilled' —— 管线标签
    // 快采在跑时三个组件源全走哨兵, 旧码据此锁存, 于是深链 ?tab=pipeline +
    // 网关不可达时一个字节真实数据都没读到, 首屏遮罩也永不再出现。
    if (
      gotRealData(metricsResult)
      || statusResult.status === 'fulfilled'
      || gotRealData(thsdkResult)
      || gotRealData(tdxQuantResult)
    ) {
      everLoaded = true
    }

    samples.value = [...samples.value, sample].slice(-TREND_SAMPLES)
    initialLoading.value = false

    // 本轮收尾: 有排队的手动点击则补刷 (loading 不复位), 否则结束。
    const finishCycle = (): void => {
      inFlight = false
      if (pendingManual) {
        // manual load 本身就刷 breakdown, 合并掉排队的 breakdown 刷新。
        pendingManual = false
        pendingBreakdownRefresh = false
        void load(true)
      } else if (pendingBreakdownRefresh) {
        pendingBreakdownRefresh = false
        void load(false, true)
      } else {
        manualLoading.value = false
      }
    }

    // breakdown 降频: 首次成功前每轮重试 / 手动 / 管理动作后必刷,
    // 成功后每 6 轮一次。inFlight 覆盖全程, 防重叠。
    const shouldFetchBreakdown =
      !breakdownFirstSucceeded || manual || refreshBreakdown
      || pollCount % BREAKDOWN_REFRESH_CYCLES === 0
    if (shouldFetchBreakdown) {
      breakdownLoading.value = true
      try {
        const resp = await getCacheToolBreakdown(20, { signal: ac.signal })
        breakdownRows.value = resp.tools
        breakdownTotalTools.value = resp.total_tools
        breakdownFirstSucceeded = true
        breakdownLoadError.value = ''
        breakdownUpdatedAt.value = Math.floor(Date.now() / 1000)
      } catch {
        // 保留旧行不空表。首次失败给显式提示 (M4): 否则空表「暂无缓存条目」
        // 与 status「总条目 N」矛盾, 无法区分"真没条目"与"明细拉取失败"。
        // 成功过后的失败保留旧行、不再挂错 (旧数据仍可读)。
        if (!breakdownFirstSucceeded) {
          breakdownLoadError.value = '缓存明细加载失败 (请稍后重试)'
        }
      } finally {
        breakdownLoading.value = false
        breakdownEverLoaded.value = true
        finishCycle()
      }
    } else {
      finishCycle()
    }
  }

  // 生命周期绑定必须在 load 定义之后 (onPoll 闭包), 但早于任何实际触发。
  // 走原 useAutoRefresh: 1s 时钟 + 轮询 + tab 可见时陈旧重拉; 单测时 lifecycle=false 不挂。
  let clockTimer: ReturnType<typeof setInterval> | null = null
  let pollTimer: ReturnType<typeof setInterval> | null = null
  function tickClock(): void {
    if (typeof document !== 'undefined' && document.hidden) return
    nowSec.value = Math.floor(Date.now() / 1000)
  }
  function onVisibility(): void {
    if (document.hidden) return
    nowSec.value = Math.floor(Date.now() / 1000)
    if (lastFetchSec.value && nowSec.value - lastFetchSec.value > STALE_THRESHOLD_SEC) {
      void load(false)
    }
  }
  watch(autoRefresh, (on) => {
    if (!on) {
      if (pollTimer) {
        clearInterval(pollTimer)
        pollTimer = null
      }
      return
    }
    pollTimer = setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return
      void load(false)
    }, POLL_INTERVAL_MS)
  }, { immediate: true })
  // H1: immediate 让 autoRefresh 默认 true 时 setup 即建 pollTimer; 旧码无
  // immediate + onMounted 不建 pollTimer → 初始 10s 自动轮询从未启动。

  if (withLifecycle) {
    onMounted(() => {
      void load(false)
      clockTimer = setInterval(tickClock, 1000)
      if (typeof document !== 'undefined') {
        document.addEventListener('visibilitychange', onVisibility)
      }
    })

    onBeforeUnmount(() => {
      if (clockTimer) {
        clearInterval(clockTimer)
        clockTimer = null
      }
      if (pollTimer) {
        clearInterval(pollTimer)
        pollTimer = null
      }
      // M2: 取消所有在途轮询 fetch, 不留 mount 后端口连接悬挂。
      ac.abort()
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibility)
      }
    })
  }

  /** 快采专用 inFlight: 2.5s 间隔下若上一次未返回, 跳过本轮 (H2)。
   * 与主 load 的 inFlight 独立 —— 快采不应阻塞主轮询, 主轮询也不应阻塞快采。 */
  let fastInFlight = false

  /** 只刷新组件 metrics (管线标签快速采样用, 不拉 status/cache)。
   * mootdx2 / tdx_quant / thsdk 三源线程池快照都在这里高频更新。 */
  async function loadComponentMetrics(): Promise<void> {
    // H2: 快采并发守卫。返回中的请求未结束则跳过本轮, 避免堆积 N 个
    // 并发任务 + 前端 last-known 抖动。
    // F4: 手动刷新已在拉同一批组件指标, 快采让路, 不重复打后端。
    if (fastInFlight || manualLoading.value) return
    // F2: 停用上游不发请求 (registry 里没有它, 只会换回 404), 并清掉上一轮
    // 可能留下的告警。全部停用时直接返回, 不占用 fastInFlight。
    const wantMootdx = upstreamEnabled('mootdx2')
    const wantThsdk = upstreamEnabled('thsdk')
    const wantTdxQuant = upstreamEnabled('tdx_quant')
    if (!wantMootdx) l1LoadError.value = ''
    if (!wantThsdk) thsdkLoadError.value = ''
    if (!wantTdxQuant) tdxQuantLoadError.value = ''
    if (!wantMootdx && !wantThsdk && !wantTdxQuant) return
    const seq = ++componentSeq
    fastInFlight = true
    try {
      const skip = Promise.resolve({ skipped: true })
      const [mootdxResult, thsdkResult, tdxQuantResult] = await Promise.allSettled([
        wantMootdx ? getUpstreamMetrics('mootdx2', { signal: ac.signal }) : skip,
        // M6: 显式指定 thsdk 的 metrics 真实类型, 不再需要 `as unknown as ThsdkMetrics`。
        wantThsdk ? getUpstreamMetrics<ThsdkMetrics>('thsdk', { signal: ac.signal }) : skip,
        wantTdxQuant ? getUpstreamMetrics('tdx_quant', { signal: ac.signal }) : skip,
      ])
      // F4: 期间又发出了更新的请求 → 本轮整批丢弃。
      const stale = seq !== componentSeq
      let sampled = false
      // M6: 快采偶发失败保留旧值, 不置 null 闪空 (与主 load() 的失败策略一致)。
      // M8: 但保留旧值不等于静默 —— 旧码快采失败既不挂 *LoadError 也不提示,
      // 停在「并发」标签时三源全挂, 条形图就冻结在最后一次成功值上, 本标签内
      // 没有任何告警面。这里挂到与主轮询同一批 *LoadError (页头 banner 共用)。
      if (mootdxResult.status === 'fulfilled' && !('skipped' in mootdxResult.value)) {
        if (!stale) {
          metrics.value = mootdxResult.value.metrics
          l1LoadError.value = ''
          sampled = true
        }
      } else if (mootdxResult.status === 'rejected' && !isCanceledError(mootdxResult.reason) && !stale) {
        l1LoadError.value = componentError('MooTDX2', mootdxResult.reason, '指标加载失败')
      }
      if (thsdkResult.status === 'fulfilled' && !('skipped' in thsdkResult.value)) {
        if (!stale) {
          thsdkMetrics.value = thsdkResult.value.metrics
          thsdkLoadError.value = ''
          sampled = true
        }
      } else if (thsdkResult.status === 'rejected' && !isCanceledError(thsdkResult.reason) && !stale) {
        thsdkLoadError.value = componentError('THSDK', thsdkResult.reason, '指标加载失败')
      }
      // M1: tdx_quant 与另两源同策略 —— 失败保留旧值并挂 tdxQuantLoadError。
      if (tdxQuantResult.status === 'fulfilled' && !('skipped' in tdxQuantResult.value)) {
        if (!stale) {
          tdxQuantMetrics.value = tdxQuantResult.value.metrics
          tdxQuantLoadError.value = ''
          sampled = true
        }
      } else if (tdxQuantResult.status === 'rejected' && !isCanceledError(tdxQuantResult.reason) && !stale) {
        tdxQuantLoadError.value = componentError('TDX 量化', tdxQuantResult.reason, '指标加载失败')
      }
      // F3: 采样时刻随每次真实返回更新, 面板据此显示「采样于 HH:MM:SS」。
      if (sampled && !stale) componentSampleAt.value = Math.floor(Date.now() / 1000)
    } finally {
      fastInFlight = false
    }
  }

  async function onResetL1(): Promise<void> {
    const confirmed = await notify.confirm({
      // F6: 后端 reset_l1_caches 清的是全部 L1 槽 (含 index_kline / search /
      // indicator_atr), 旧文案只列了三个, 低估了不可恢复操作的影响范围。
      message:
        '确认清空 mootdx2 全部 L1 内存缓存 (日K / 板块扫描 / 异动扫描 / 指数K线 / 搜索 / ATR 指标)? 下次请求将重新从通达信拉取。',
      title: '重置 L1 缓存',
      confirmText: '重置',
    })
    if (!confirmed) return
    resetL1Loading.value = true
    try {
      await resetUpstreamL1('mootdx2')
      notify.success('L1 缓存已重置')
      // H1: 用 manual 语义收尾 —— 轮询在途时会排队补刷 (裸 load() 会被 inFlight 静默丢弃),
      // 且 manual 绕过快采跳过, 强制重拉 mootdx2 指标, 重置后 L1 卡立即归零而不是停留旧值。
      await load(true)
    } catch (error) {
      notify.error(errorMessage(error, '重置失败'))
    } finally {
      resetL1Loading.value = false
    }
  }

  async function onCleanup(): Promise<void> {
    cleanupLoading.value = true
    try {
      const resp = await cleanupCache()
      notify.success(`已清理 ${resp.deleted} 条过期条目`)
      await load(false, true)
    } catch (error) {
      notify.error(errorMessage(error, '清理失败'))
    } finally {
      cleanupLoading.value = false
    }
  }

  async function onVacuum(): Promise<void> {
    const confirmed = await notify.confirm({
      message: 'VACUUM 会短暂锁定缓存数据库并重建文件, 确认整理?',
      title: '整理缓存数据库',
      confirmText: '整理',
    })
    if (!confirmed) return
    vacuumLoading.value = true
    try {
      const resp = await vacuumCache()
      notify.success(`整理完成, 数据库 ${(resp.db_size_mb ?? 0).toFixed(2)} MB`)
      // H1: 同 onResetL1 —— 裸 load() 在轮询在途时会被 inFlight 静默丢弃, 用 manual 语义排队补刷。
      await load(true)
    } catch (error) {
      notify.error(errorMessage(error, '整理失败'))
    } finally {
      vacuumLoading.value = false
    }
  }

  async function onClear(): Promise<void> {
    const confirmed = await notify.confirm({
      message:
        '将删除 logs/cache.db 中的全部缓存条目并归零命中率 (包括历史冻结数据), 操作不可恢复。确认清空?',
      title: '清空全部响应缓存',
      confirmText: '全部清空',
      type: 'warning',
      confirmClass: 'el-button--danger',
    })
    if (!confirmed) return
    clearLoading.value = true
    try {
      await clearCache()
      notify.success('响应缓存已清空')
      // 只清响应缓存相关采样点 (respRate/liveEntries), 保留 L1 趋势 (l1Rate/l1Size)。
      // 旧码 samples.value = [] 清空了所有趋势 → L1 趋势线断裂, 虽然 load() 会续上,
      // 但 Sparkline 中间出现缺口不够优雅。
      samples.value = samples.value.map((s) => ({
        ...s,
        respRate: null,
        liveEntries: null,
      }))
      await load(false, true)
    } catch (error) {
      notify.error(errorMessage(error, '清空失败'))
    } finally {
      clearLoading.value = false
    }
  }

  return {
    // 状态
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
    // 时钟/自动刷新
    autoRefresh,
    nowSec,
    ageSec,
    refreshLabel,
    // 趋势序列
    l1RateSeries,
    l1SizeSeries,
    respRateSeries,
    liveEntriesSeries,
    // breakdown
    breakdownRows,
    breakdownTotalTools,
    breakdownTableLoading,
    breakdownLoadError,
    breakdownUpdatedAt,
    // 管理 loading
    resetL1Loading,
    cleanupLoading,
    vacuumLoading,
    clearLoading,
    // 动作
    load,
    loadComponentMetrics,
    fastPollActive,
    onResetL1,
    onCleanup,
    onVacuum,
    onClear,
  }
}
