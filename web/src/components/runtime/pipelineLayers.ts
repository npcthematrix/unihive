import type {
  ExecutorSnapshot,
  ThsdkMetrics,
  UpstreamMetrics,
} from '@/api/upstream-metrics'

/**
 * 并发面板的纯逻辑 (从 PipelinePanel.vue 抽出, 便于不挂载组件直接单测)。
 * vitest 配置不含 @vitejs/plugin-vue, 无法编译 .vue, 所以逻辑必须放在 .ts 里。
 */

export type UpstreamKey = 'mootdx2' | 'tdx_quant' | 'thsdk'

export interface Layer {
  label: string
  capacity: number
  active: number
  /** null = 该层无法上报排队 (如闸门只有等待者, THSDK 积压在限频锁上)。 */
  queued: number | null
  waiters: number
  /** 累计等待次数 (仅 Reader 闸门上报); null = 不适用。 */
  waitersTotal: number | null
  /** null = 后端未提供该层累计数据 (区别于 0 = 确实无累计)。 */
  total: number | null
  peak: number | null
  activePct: number
}

export interface Pipeline {
  component: string
  /** 对应 /api/status 的 upstreams key, 用来取状态徽标。 */
  upstreamKey: UpstreamKey
  isPrimary?: boolean
  layers: Layer[]
  summary: string
  note?: string
  /** M4: warn = 真异常 (缺数据/熔断/限频), 用告警色; 缺省 = 说明性文字, 用中性灰。 */
  noteTone?: 'warn'
  /** 配置里已停用的上游: 指标接口不存在 (404), 不是拉取失败, 也不该显示「未采样」。 */
  disabled?: boolean
}

export interface PipelineSources {
  mootdx: UpstreamMetrics | null
  tdxQuant: UpstreamMetrics | null
  thsdk: ThsdkMetrics | null
  /** undefined = 状态未知 (按启用处理); false = 配置里已停用。 */
  mootdxEnabled?: boolean
  tdxQuantEnabled?: boolean
  thsdkEnabled?: boolean
}

/** 容量上限下, 已用/上限 的百分比 (1 位小数, 上限 100)。容量非正视为 0 */
export function activePctOf(active: number, capacity: number): number {
  if (capacity <= 0) return 0
  return Math.min(100, Number(((active / capacity) * 100).toFixed(1)))
}

/**
 * 「没数据」统一两档:
 * hasProps=false = 还没轮到这次采样; hasProps=true 但一层都没有 = 后端没上报池快照。
 */
export function emptySummary(hasProps: boolean): { summary: string; note: string } {
  return hasProps
    ? { summary: '指标未加载', note: '后端未上报线程池/闸门快照' }
    : { summary: '未采样', note: '本轮尚未取到该组件的指标' }
}

export interface PoolLayerOptions {
  /** false = 该池的排队数不可信 (THSDK 串行化在限频锁上, executor 队列恒空)。 */
  queuedKnown?: boolean
}

export function poolLayer(
  label: string,
  pool?: ExecutorSnapshot | null,
  opts: PoolLayerOptions = {},
): Layer | null {
  if (!pool) return null
  return {
    label,
    capacity: pool.capacity,
    active: pool.active,
    queued: opts.queuedKnown === false ? null : pool.queued,
    // F1: THSDK 的 waiters 来自限频锁; 其它池没有该字段。
    waiters: pool.waiters ?? 0,
    waitersTotal: null,
    total: pool.total ?? null,
    peak: pool.peak ?? null,
    activePct: activePctOf(pool.active, pool.capacity),
  }
}

function sumOf(layers: Layer[], key: 'queued' | 'waiters'): number {
  return layers.reduce((sum, l) => sum + (l[key] ?? 0), 0)
}

/**
 * H1: 各层是嵌套关系 (Reader 闸门 → 阻塞线程池; 策略 → DLL/RPC 闸门 → 线程池),
 * 同一个请求会同时占着几层, 执行数不能求和, 否则 1 个在跑显示成 2~3 个。
 * 取各层最大值 = 最内层放大后的真实并发下界。
 * 排队/等待不同: 闸门等待者在闸门外, 线程池排队者在闸门内, 是不同的请求, 仍求和。
 */
function maxActiveOf(layers: Layer[]): number {
  return layers.reduce((max, l) => Math.max(max, l.active), 0)
}

/**
 * a 执行 [· b 排队] [· c 等待] / 空闲
 * F6: 只有能上报排队的层才输出「排队」—— 闸门层与 THSDK 的 executor 队列
 * 结构性为 0, 打印「0 排队」是伪精确, 会掩盖真正缺失的指标。
 */
/**
 * 一个组件的积压: 排队 (线程池内) 与等待 (闸门/限频锁外) 是不同请求, 分开计。
 * hasQueued=false 表示没有任何层能上报排队 (此时 queued 恒为 0, 不应打印「0 排队」)。
 * 摘要 (busySummary) 与「并发」标签徽标 (pipelineBadge) 共用这一处口径。
 */
function backlogOf(layers: Layer[]): { hasQueued: boolean; queued: number; waiters: number } {
  const hasQueued = layers.some((l) => l.queued != null)
  return {
    hasQueued,
    queued: hasQueued ? sumOf(layers, 'queued') : 0,
    waiters: sumOf(layers, 'waiters'),
  }
}

function busySummary(layers: Layer[]): string {
  const active = maxActiveOf(layers)
  const { hasQueued, queued, waiters } = backlogOf(layers)
  if (active + queued + waiters === 0) return '空闲'
  const parts = [`${active} 执行`]
  if (hasQueued) parts.push(`${queued} 排队`)
  if (waiters > 0) parts.push(`${waiters} 等待`)
  return parts.join(' · ')
}

export function buildMootdx(m: UpstreamMetrics | null): Pipeline {
  const layers: Layer[] = []
  // F9: 按请求实际经过的顺序 (外→内) 排列, 与 TDX 量化一致:
  // Reader 闸门 → 阻塞线程池。旧码把线程池放在闸门上面, 读起来像池在更外层。
  const gate = m?.reader_gate
  if (gate) {
    layers.push({
      label: 'Reader 闸门',
      capacity: gate.capacity,
      active: gate.acquired,
      // 闸门只有等待者, 没有"排队"这一层概念
      queued: null,
      waiters: gate.waiters,
      waitersTotal: gate.waiters_total ?? null,
      total: gate.total ?? null,
      peak: gate.peak ?? null,
      activePct: activePctOf(gate.acquired, gate.capacity),
    })
  }
  const tpool = poolLayer('阻塞线程池', m?.thread_pool)
  if (tpool) layers.push(tpool)
  const empty = layers.length ? null : emptySummary(m != null)
  return {
    component: 'MooTDX2',
    upstreamKey: 'mootdx2',
    isPrimary: true,
    layers,
    summary: empty ? empty.summary : busySummary(layers),
    note: empty?.note,
    // L5: 「未采样」(props 还没到) 是首屏瞬态, 不是异常 —— 只有后端有响应
    // 却没上报池/闸门快照 (指标未加载) 才值得告警色。
    noteTone: empty && m != null ? 'warn' : undefined,
  }
}

function tdxQuantNote(nInst: number): string | undefined {
  if (nInst > 1) return '多策略实例: 阻塞线程池只等子进程; 真正 DLL 在各策略进程里。'
  if (nInst === 1) return '当前是进程内单实例; 配置 strategy_instances>1 并重启后才会拉子进程。'
  return undefined
}

/**
 * F5: 池是空的 ≠ 组件可用。排空 (draining) 或冷却期时新请求会被拒绝,
 * 只显示「空闲」会让监控把不可用读成健康。
 */
function tdxQuantStateNote(tdq: UpstreamMetrics | null): { note?: string; tone?: 'warn' } {
  if (tdq?.draining === true) {
    return { note: '正在排空在途调用, 新请求会被拒绝', tone: 'warn' }
  }
  const cooldown = Number(tdq?.cooldown_remaining_sec ?? 0)
  if (cooldown > 0) {
    return { note: `冷却中, ${Math.ceil(cooldown)}s 后可恢复`, tone: 'warn' }
  }
  return {}
}

export function buildTdxQuant(tdq: UpstreamMetrics | null): Pipeline {
  const layers: Layer[] = []
  const nInst = Number(tdq?.strategy_instances ?? 0)
  const poolSnap = tdq?.strategy_pool
  // H2: 单实例 (无池快照) 时不画「策略实例」层 —— 它的占用取自 call_inflight,
  // 容量只有 1, 而 call_limit 至少为 2, 会出现 2/1; 且与下面的 DLL 闸门读同一个数。
  if (nInst > 1 || poolSnap) {
    const cap = Number(poolSnap?.size ?? nInst)
    const active = poolSnap
      ? (poolSnap.instances || []).filter((row) => row.busy).length
      : Number(tdq?.call_inflight ?? 0)
    layers.push({
      label: nInst > 1 ? '策略进程' : '策略实例',
      capacity: cap,
      active,
      // F6: 策略池不上报排队, 不打印假的「0 排队」
      queued: null,
      waiters: 0,
      waitersTotal: null,
      total: null,
      peak: null,
      activePct: activePctOf(active, cap),
    })
  }
  const callLimit = Number(tdq?.call_limit ?? 0)
  if (callLimit > 0) {
    const inflight = Number(tdq?.call_inflight ?? 0)
    layers.push({
      // M3: 多实例时父进程不加载 DLL, 闸门限的是对子进程的 RPC 并发。
      label: nInst > 1 ? 'RPC 闸门' : 'DLL 闸门',
      capacity: callLimit,
      active: inflight,
      // F6: 闸门是 50ms fail-fast, 没有可观测的排队队列
      queued: null,
      waiters: 0,
      waitersTotal: null,
      total: null,
      peak: null,
      activePct: activePctOf(inflight, callLimit),
    })
  }
  const tpool = poolLayer('阻塞线程池', tdq?.thread_pool)
  if (tpool) layers.push(tpool)

  const empty = layers.length ? null : emptySummary(tdq != null)
  const state = empty ? {} : tdxQuantStateNote(tdq)
  return {
    component: 'TDX 量化终端',
    upstreamKey: 'tdx_quant',
    layers,
    summary: empty ? empty.summary : busySummary(layers),
    // 排空/冷却比"单实例说明"更紧急, 优先展示
    note: empty ? empty.note : state.note ?? tdxQuantNote(nInst),
    // L5: 同 MooTDX2 —— 未采样是瞬态, 只有指标未加载才用告警色。
    noteTone: empty && tdq != null ? 'warn' : state.tone,
  }
}

export function buildThsdk(t: ThsdkMetrics | null): Pipeline {
  // F1/F6: 调用在限频锁上串行化, executor 队列恒空 —— 排队数不可信 (不显示),
  // 真实积压由 waiters 上报。
  const pool = poolLayer('单 worker 池', t?.worker_pool, { queuedKnown: false })
  const layers: Layer[] = pool ? [pool] : []
  const base = { component: 'THSDK', upstreamKey: 'thsdk' as const, layers }

  // 状态优先: 即使 worker_pool 缺失, 熔断/限频状态仍应展示。
  if (t?.circuit_breaker === 'open') {
    return {
      ...base,
      summary: '熔断中',
      note: `${Math.ceil(Number(t.cb_cooldown_remaining_sec ?? 0))}s 后自动探活`,
      noteTone: 'warn',
    }
  }
  if (t?.circuit_breaker === 'half_open') {
    return { ...base, summary: '半开探活', note: '探针执行中', noteTone: 'warn' }
  }
  if (t?.throttle_remaining_sec && t.throttle_remaining_sec > 0) {
    return { ...base, summary: '限频冷却', note: `剩 ${Math.ceil(t.throttle_remaining_sec)}s`, noteTone: 'warn' }
  }
  if (!layers.length) {
    const empty = emptySummary(t != null)
    // L5: 未采样 (props 还没到) 用中性色; 有响应但缺 worker_pool 才是异常。
    return {
      ...base,
      summary: empty.summary,
      note: empty.note,
      noteTone: t != null ? 'warn' : undefined,
    }
  }
  // F1: waiters 来自限频锁, 是 THSDK 唯一可信的积压信号。
  return { ...base, summary: busySummary(layers) }
}

/**
 * 停用上游: 配置里 enabled=false 时 client 被移出 registry, metrics 接口返回
 * 404 —— 这是"没有这个组件", 不是"读不到数据"。渲染成中性「已停用」,
 * 既不画层, 也不带告警色。
 */
export function disabledPipeline(
  component: string,
  upstreamKey: UpstreamKey,
  isPrimary = false,
): Pipeline {
  return {
    component,
    upstreamKey,
    isPrimary,
    layers: [],
    summary: '已停用',
    note: '该上游已在配置中关闭, 不提供运行时指标',
    disabled: true,
  }
}

/** 占用率达到该百分比即视为接近满载 (进度条与数字共用)。 */
export const HOT_ACTIVE_PCT = 90

/** 接近满载或已有排队 → 告警态; 条形与数字共用, 避免两处语义不一致。 */
export function isHotLayer(layer: Layer): boolean {
  return layer.activePct >= HOT_ACTIVE_PCT || (layer.queued ?? 0) > 0
}

export interface PipelineBadge {
  /** 各组件线程池内排队之和 (仅统计能上报排队的层)。 */
  queued: number
  /** 各组件闸门/限频锁外等待之和。 */
  waiters: number
  /** 处于告警说明态的组件数 (熔断/限频冷却/排空/指标未加载)。 */
  alerts: number
}

/**
 * 「并发」标签徽标口径: 直接汇总 buildPipelines 的结果, 与面板每张卡的摘要同源。
 * 停用上游的 layers 为空, 自然不计入; THSDK 的 executor 排队不可信 (queued=null), 也不计入。
 */
export function pipelineBadge(pipelines: Pipeline[]): PipelineBadge {
  return pipelines.reduce<PipelineBadge>(
    (acc, p) => {
      const { queued, waiters } = backlogOf(p.layers)
      return {
        queued: acc.queued + queued,
        waiters: acc.waiters + waiters,
        alerts: acc.alerts + (p.noteTone === 'warn' ? 1 : 0),
      }
    },
    { queued: 0, waiters: 0, alerts: 0 },
  )
}

export function buildPipelines(src: PipelineSources): Pipeline[] {
  return [
    src.mootdxEnabled === false
      ? disabledPipeline('MooTDX2', 'mootdx2', true)
      : buildMootdx(src.mootdx),
    src.tdxQuantEnabled === false
      ? disabledPipeline('TDX 量化终端', 'tdx_quant')
      : buildTdxQuant(src.tdxQuant),
    src.thsdkEnabled === false
      ? disabledPipeline('THSDK', 'thsdk')
      : buildThsdk(src.thsdk),
  ]
}
