import { describe, expect, test } from 'vitest'
import {
  activePctOf,
  buildMootdx,
  buildPipelines,
  buildTdxQuant,
  buildThsdk,
  emptySummary,
  poolLayer,
} from '@/components/runtime/pipelineLayers'
import type { ThsdkMetrics, UpstreamMetrics } from '@/api/upstream-metrics'

function makeThsdk(over: Partial<ThsdkMetrics> = {}): ThsdkMetrics {
  return {
    status: 'ok',
    available: true,
    authenticated: true,
    auth_mode: 'guest',
    watchlist_write: false,
    circuit_breaker: 'closed',
    cb_failures: 0,
    cb_cooldown_remaining_sec: null,
    call_timeout_sec: 10,
    throttle_ms: 0,
    throttle_remaining_sec: 0,
    worker_pool: { capacity: 1, workers: 1, active: 0, queued: 0 },
    session_persisted: false,
    ...over,
  }
}

describe('pipelineLayers — activePctOf', () => {
  test('容量非正时返回 0, 不除零', () => {
    expect(activePctOf(3, 0)).toBe(0)
    expect(activePctOf(3, -1)).toBe(0)
  })

  test('保留 1 位小数', () => {
    expect(activePctOf(1, 3)).toBe(33.3)
  })

  test('占用超过容量时封顶 100', () => {
    expect(activePctOf(9, 4)).toBe(100)
  })
})

describe('pipelineLayers — emptySummary (L8): 没数据统一两档', () => {
  test('props 为 null = 未采样', () => {
    expect(emptySummary(false)).toEqual({
      summary: '未采样',
      note: '本轮尚未取到该组件的指标',
    })
  })

  test('props 有值但无层 = 指标未加载', () => {
    expect(emptySummary(true)).toEqual({
      summary: '指标未加载',
      note: '后端未上报线程池/闸门快照',
    })
  })
})

describe('pipelineLayers — poolLayer', () => {
  test('pool 为空返回 null', () => {
    expect(poolLayer('x', null)).toBeNull()
    expect(poolLayer('x', undefined)).toBeNull()
  })

  test('total/peak 缺失记 null, 为 0 时保留 0', () => {
    const none = poolLayer('x', { capacity: 4, workers: 1, active: 1, queued: 0 })
    expect(none?.total).toBeNull()
    expect(none?.peak).toBeNull()
    const zero = poolLayer('x', { capacity: 4, workers: 1, active: 0, queued: 0, total: 0, peak: 0 })
    expect(zero?.total).toBe(0)
    expect(zero?.peak).toBe(0)
  })

  test('进度按容量而不是已创建 worker 数计算', () => {
    const l = poolLayer('x', { capacity: 8, workers: 2, active: 2, queued: 1 })
    expect(l?.activePct).toBe(25)
    expect(l?.queued).toBe(1)
  })

  test('F1: waiters 透传; queuedKnown=false 时排队记 null (THSDK)', () => {
    const l = poolLayer('x', { capacity: 1, workers: 1, active: 1, queued: 0, waiters: 3 })
    expect(l?.waiters).toBe(3)
    const unknown = poolLayer('x', { capacity: 1, workers: 1, active: 1, queued: 0, waiters: 2 }, { queuedKnown: false })
    expect(unknown?.queued).toBeNull()
    expect(unknown?.waiters).toBe(2)
  })
})

describe('pipelineLayers — MooTDX2', () => {
  test('props 为 null → 未采样 (M2: 不是空闲)', () => {
    const p = buildMootdx(null)
    expect(p.summary).toBe('未采样')
    expect(p.layers).toEqual([])
    expect(p.isPrimary).toBe(true)
  })

  test('props 有值但无层 → 指标未加载', () => {
    const p = buildMootdx({} as UpstreamMetrics)
    expect(p.summary).toBe('指标未加载')
    expect(p.note).toBe('后端未上报线程池/闸门快照')
  })

  test('Reader 闸门用 acquired 作占用, 并带 waiters/total/peak', () => {
    const p = buildMootdx({
      reader_gate: { capacity: 4, acquired: 3, waiters: 2, total: 100, peak: 4, waiters_total: 7 },
    })
    expect(p.layers).toHaveLength(1)
    expect(p.layers[0]).toMatchObject({
      label: 'Reader 闸门',
      capacity: 4,
      active: 3,
      queued: null,
      waiters: 2,
      waitersTotal: 7,
      total: 100,
      peak: 4,
      activePct: 75,
    })
  })

  test('F9: 层序按请求实际经过顺序 —— 闸门 → 线程池', () => {
    const p = buildMootdx({
      thread_pool: { capacity: 8, workers: 2, active: 2, queued: 0 },
      reader_gate: { capacity: 4, acquired: 1, waiters: 0, total: 9, peak: 2, waiters_total: 0 },
    })
    expect(p.layers.map((l) => l.label)).toEqual(['Reader 闸门', '阻塞线程池'])
  })

  test('summary: 有等待时追加「N 等待」, 全 0 为空闲', () => {
    const busy = buildMootdx({
      thread_pool: { capacity: 8, workers: 2, active: 2, queued: 1, total: 5, peak: 3 },
      reader_gate: { capacity: 4, acquired: 1, waiters: 2, total: 9, peak: 2, waiters_total: 2 },
    })
    // H1: 闸门占用 1 与线程池执行 2 是嵌套的同一批请求, 执行数取最大值 2, 不是 1+2=3;
    // 排队 (线程池内) 与等待 (闸门外) 是不同请求, 仍各自成列。
    expect(busy.summary).toBe('2 执行 · 1 排队 · 2 等待')
    const idle = buildMootdx({
      thread_pool: { capacity: 8, workers: 0, active: 0, queued: 0 },
    })
    expect(idle.summary).toBe('空闲')
  })

  test('无等待时 summary 不含「等待」', () => {
    const p = buildMootdx({
      thread_pool: { capacity: 8, workers: 1, active: 1, queued: 0 },
    })
    expect(p.summary).toBe('1 执行 · 0 排队')
  })
})

describe('pipelineLayers — TDX 量化终端', () => {
  test('null → 未采样; 空对象 → 指标未加载', () => {
    expect(buildTdxQuant(null).summary).toBe('未采样')
    expect(buildTdxQuant({}).summary).toBe('指标未加载')
  })

  test('strategy_instances>1: 标签「策略进程」, 取池快照 busy 数, note 说明多实例', () => {
    const p = buildTdxQuant({
      strategy_instances: 2,
      strategy_pool: {
        size: 2,
        instances: [
          { index: 0, pid: 1, alive: true, busy: true, strategy_path: 'a' },
          { index: 1, pid: 2, alive: true, busy: false, strategy_path: 'b' },
        ],
      },
    })
    expect(p.layers[0]).toMatchObject({
      label: '策略进程', capacity: 2, active: 1, activePct: 50, total: null, peak: null,
    })
    expect(p.note).toContain('多策略实例')
  })

  test('H2: strategy_instances=1 且无池快照: 不画「策略实例」层 (避免 2/1), 只留 DLL 闸门', () => {
    // call_limit 至少为 2, call_inflight 可达 2 > 单实例容量 1
    const p = buildTdxQuant({ strategy_instances: 1, call_limit: 2, call_inflight: 2 })
    expect(p.layers.map((l) => l.label)).toEqual(['DLL 闸门'])
    expect(p.layers.every((l) => l.active <= l.capacity)).toBe(true)
    expect(p.note).toContain('进程内单实例')
  })

  test('call_limit>0 才出现 DLL 闸门, 且 total/peak 为 null', () => {
    const none = buildTdxQuant({ strategy_instances: 1, call_limit: 0 })
    expect(none.layers).toEqual([])
    const gated = buildTdxQuant({ strategy_instances: 1, call_limit: 4, call_inflight: 2 })
    const dll = gated.layers.find((l) => l.label === 'DLL 闸门')
    expect(dll).toMatchObject({
      capacity: 4, active: 2, queued: null, total: null, peak: null, activePct: 50,
    })
  })

  test('F6: 只有闸门层时摘要不打印「0 排队」', () => {
    const p = buildTdxQuant({ strategy_instances: 1, call_limit: 2, call_inflight: 1 })
    expect(p.summary).toBe('1 执行')
  })

  test('F5: 排空/冷却用告警色说明, 优先于单实例说明', () => {
    const draining = buildTdxQuant({
      strategy_instances: 1,
      call_limit: 2,
      thread_pool: { capacity: 4, workers: 1, active: 0, queued: 0 },
      draining: true,
    })
    expect(draining.note).toContain('排空')
    expect(draining.noteTone).toBe('warn')

    const cooling = buildTdxQuant({
      strategy_instances: 1,
      call_limit: 2,
      thread_pool: { capacity: 4, workers: 1, active: 0, queued: 0 },
      cooldown_remaining_sec: 12.4,
    })
    expect(cooling.note).toContain('13s')
    expect(cooling.noteTone).toBe('warn')
  })

  test('M3: 多实例时闸门叫「RPC 闸门」(父进程不加载 DLL)', () => {
    const p = buildTdxQuant({
      strategy_instances: 2,
      call_limit: 2,
      call_inflight: 1,
      strategy_pool: {
        size: 2,
        instances: [
          { index: 0, pid: 1, alive: true, busy: true, strategy_path: 'a' },
          { index: 1, pid: 2, alive: true, busy: false, strategy_path: 'b' },
        ],
      },
    })
    expect(p.layers.map((l) => l.label)).toEqual(['策略进程', 'RPC 闸门'])
  })

  test('H1: 多层嵌套占同一个请求时, 摘要执行数取最大值而非求和', () => {
    const p = buildTdxQuant({
      strategy_instances: 1,
      call_limit: 2,
      call_inflight: 1,
      thread_pool: { capacity: 10, workers: 1, active: 1, queued: 3 },
    })
    // 闸门 1 + 线程池 1 是同一个调用, 不能显示成 2 执行; 排队 3 照常
    expect(p.summary).toBe('1 执行 · 3 排队')
  })

  test('层顺序: 策略 → 闸门 → 阻塞线程池 (多实例有策略层)', () => {
    const p = buildTdxQuant({
      strategy_instances: 2,
      call_limit: 2,
      strategy_pool: { size: 2, instances: [] },
      thread_pool: { capacity: 10, workers: 1, active: 0, queued: 0 },
    })
    expect(p.layers.map((l) => l.label)).toEqual(['策略进程', 'RPC 闸门', '阻塞线程池'])
  })

  test('单实例层顺序: DLL 闸门 → 阻塞线程池', () => {
    const p = buildTdxQuant({
      strategy_instances: 1,
      call_limit: 2,
      thread_pool: { capacity: 10, workers: 1, active: 0, queued: 0 },
    })
    expect(p.layers.map((l) => l.label)).toEqual(['DLL 闸门', '阻塞线程池'])
  })

  test('strategy_instances 缺失且只有线程池: 无 note', () => {
    const p = buildTdxQuant({
      thread_pool: { capacity: 10, workers: 1, active: 0, queued: 0 },
    })
    expect(p.note).toBeUndefined()
    expect(p.summary).toBe('空闲')
  })
})

describe('pipelineLayers — THSDK', () => {
  test('null → 未采样', () => {
    const p = buildThsdk(null)
    expect(p.summary).toBe('未采样')
    expect(p.layers).toEqual([])
  })

  test('熔断 open: 用剩余冷却秒数, 为 null 回退 0', () => {
    expect(buildThsdk(makeThsdk({ circuit_breaker: 'open', cb_cooldown_remaining_sec: 12 })))
      .toMatchObject({ summary: '熔断中', note: '12s 后自动探活' })
    expect(buildThsdk(makeThsdk({ circuit_breaker: 'open', cb_cooldown_remaining_sec: null })).note)
      .toBe('0s 后自动探活')
  })

  test('半开探活', () => {
    expect(buildThsdk(makeThsdk({ circuit_breaker: 'half_open' })))
      .toMatchObject({ summary: '半开探活', note: '探针执行中' })
  })

  test('限频冷却: throttle_remaining_sec>0', () => {
    expect(buildThsdk(makeThsdk({ throttle_remaining_sec: 3 })))
      .toMatchObject({ summary: '限频冷却', note: '剩 3s' })
  })

  test('熔断优先于限频', () => {
    const p = buildThsdk(makeThsdk({ circuit_breaker: 'open', throttle_remaining_sec: 3 }))
    expect(p.summary).toBe('熔断中')
  })

  test('worker_pool 缺失但熔断时仍展示熔断状态, 不整卡「未采样」', () => {
    const p = buildThsdk(makeThsdk({
      circuit_breaker: 'open',
      worker_pool: undefined as unknown as ThsdkMetrics['worker_pool'],
    }))
    expect(p.summary).toBe('熔断中')
    expect(p.layers).toEqual([])
  })

  test('正常态: 忙显示「a 执行 · b 等待」, 空闲显示空闲, 且永不出现「排队」', () => {
    // F1/F6: THSDK 的积压在限频锁上 (waiters), executor 队列不参与展示
    const busy = buildThsdk(makeThsdk({
      worker_pool: { capacity: 1, workers: 1, active: 1, queued: 2, waiters: 2 },
    }))
    expect(busy.summary).toBe('1 执行 · 2 等待')
    expect(busy.summary).not.toContain('排队')
    expect(buildThsdk(makeThsdk()).summary).toBe('空闲')
  })

  test('worker_pool 缺失且状态正常 → 指标未加载', () => {
    const p = buildThsdk(makeThsdk({
      worker_pool: undefined as unknown as ThsdkMetrics['worker_pool'],
    }))
    expect(p.summary).toBe('指标未加载')
  })
})

describe('pipelineLayers — buildPipelines', () => {
  test('固定三个组件, MooTDX2 排首位且为主源', () => {
    const list = buildPipelines({ mootdx: null, tdxQuant: null, thsdk: null })
    expect(list.map((p) => p.component)).toEqual(['MooTDX2', 'TDX 量化终端', 'THSDK'])
    expect(list.filter((p) => p.isPrimary).map((p) => p.component)).toEqual(['MooTDX2'])
  })
})

describe('pipelineLayers — L5: 未采样中性色, 指标未加载才告警', () => {
  test('MooTDX2', () => {
    expect(buildMootdx(null).noteTone).toBeUndefined()
    expect(buildMootdx({} as UpstreamMetrics).noteTone).toBe('warn')
  })

  test('TDX 量化终端', () => {
    expect(buildTdxQuant(null).noteTone).toBeUndefined()
    expect(buildTdxQuant({}).noteTone).toBe('warn')
  })

  test('THSDK', () => {
    expect(buildThsdk(null).noteTone).toBeUndefined()
    expect(buildThsdk(makeThsdk({
      worker_pool: undefined as unknown as ThsdkMetrics['worker_pool'],
    })).noteTone).toBe('warn')
  })
})

describe('pipelineLayers — F2: 停用上游', () => {
  test('按 enabled=false 输出中性「已停用」, 不画层也不告警', () => {
    const list = buildPipelines({
      mootdx: null,
      tdxQuant: null,
      thsdk: null,
      tdxQuantEnabled: false,
    })
    expect(list[1]).toMatchObject({
      component: 'TDX 量化终端',
      summary: '已停用',
      layers: [],
      disabled: true,
    })
    expect(list[1].noteTone).toBeUndefined()
    // 未停用的两个仍按「未采样」处理
    expect(list[0].summary).toBe('未采样')
    expect(list[2].summary).toBe('未采样')
  })

  test('enabled 未提供 (状态未知) = 按启用处理', () => {
    const list = buildPipelines({ mootdx: null, tdxQuant: null, thsdk: null })
    expect(list.every((p) => p.disabled !== true)).toBe(true)
  })

  test('停用的主源仍保持 isPrimary', () => {
    const list = buildPipelines({
      mootdx: null,
      tdxQuant: null,
      thsdk: null,
      mootdxEnabled: false,
    })
    expect(list[0]).toMatchObject({ component: 'MooTDX2', isPrimary: true, disabled: true })
  })
})
