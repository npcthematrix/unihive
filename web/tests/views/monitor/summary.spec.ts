import { describe, expect, test } from 'vitest'
import {
  deriveGatewayFreshness,
  deriveGatewaySummary,
  type SummaryItem,
} from '@/views/monitor/summary'
import type { GatewayStatus, UpstreamStatus, UpstreamStatusValue } from '@/api/status'
import type { RuntimeStats } from '@/api/runtime'

/** `enabled` 默认从 status 推导 (disabled 视为关掉), 与后端常规口径一致。 */
function makeStatus(
  statuses: UpstreamStatusValue[],
  enabledFlags?: boolean[],
): GatewayStatus {
  const upstreams: Record<string, UpstreamStatus> = {}
  statuses.forEach((status, i) => {
    upstreams[`u${i}`] = {
      enabled: enabledFlags ? enabledFlags[i] : status !== 'disabled',
      type: 'http',
      description: '',
      status,
      latency_ms: null,
      last_error: null,
    }
  })
  return {
    timestamp: 1,
    pid: 1,
    summary: {
      total: statuses.length,
      online: 0,
      degraded: 0,
      offline: 0,
      configured: 0,
      disabled: 0,
    },
    upstreams,
    cache: { enabled: true, timestamp: 1 },
  }
}

const runtime: RuntimeStats = {
  pid: 1,
  uptime_seconds: 10,
  active_requests: 3,
  tool_count: 10,
  calls_last_1m: 1,
  calls_last_5m: 42,
  timestamp: 1,
}

function pick(items: SummaryItem[], label: string): SummaryItem {
  const found = items.find((i) => i.label === label)
  if (!found) throw new Error(`missing summary item: ${label}`)
  return found
}

describe('deriveGatewaySummary — 整体状态口径', () => {
  test('全部在线: good + 整体健康', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'online']), runtime)
    const overall = pick(items, '整体状态')
    expect(overall.value).toBe('整体健康')
    expect(overall.tone).toBe('good')
    expect(overall.dot).toBe(true)
  })

  test('configured 与 online 同视为可用, 不降级', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'configured']), runtime)
    expect(pick(items, '整体状态').tone).toBe('good')
    expect(pick(items, '可用上游').value).toBe('2 / 2')
  })

  test('offline → bad', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'offline']), runtime)
    expect(pick(items, '整体状态').tone).toBe('bad')
    expect(pick(items, '整体状态').value).toBe('1 个上游异常')
  })

  test('degraded → warn', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'degraded']), runtime)
    expect(pick(items, '整体状态').tone).toBe('warn')
    expect(pick(items, '整体状态').value).toBe('1 个上游降级')
  })

  test('回归: unknown 是启动收敛中 → warn, 旧码误配绿色 good', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'unknown']), runtime)
    const overall = pick(items, '整体状态')
    expect(overall.tone).toBe('warn')
    expect(overall.value).toBe('1 个未知 (启动中)')
  })

  test('offline 优先级高于 degraded / unknown', () => {
    const items = deriveGatewaySummary(
      makeStatus(['offline', 'degraded', 'unknown']),
      runtime,
    )
    expect(pick(items, '整体状态').tone).toBe('bad')
  })

  test('回归: 全部被主动禁用 → warn, 不能报「整体健康」', () => {
    const items = deriveGatewaySummary(makeStatus(['disabled', 'disabled']), runtime)
    const overall = pick(items, '整体状态')
    expect(overall.tone).toBe('warn')
    expect(overall.value).toBe('全部 2 个上游已禁用')
    expect(pick(items, '可用上游').value).toBe('0 / 0')
  })

  test('真配置了零个上游 → 中性说明, 不带颜色', () => {
    const items = deriveGatewaySummary(makeStatus([]), runtime)
    const overall = pick(items, '整体状态')
    expect(overall.value).toBe('未配置上游')
    expect(overall.tone).toBeUndefined()
  })

  test('回归 (H1): status 未加载 → 「未加载」中性, 不能报绿色「整体健康」', () => {
    const items = deriveGatewaySummary(null, null)
    const overall = pick(items, '整体状态')
    expect(overall.value).toBe('未加载')
    expect(overall.tone).toBeUndefined()
    expect(overall.dot).toBe(true)
    expect(pick(items, '可用上游').value).toBe('—')
    expect(pick(items, '可用上游').tone).toBeUndefined()
  })
})

describe('deriveGatewaySummary — M4: 启用与否以 enabled 为准', () => {
  test('回归: 已禁用但探测失败 (status=offline) 不算「异常」', () => {
    // 后端对有运行时 client 的上游会用 client 状态桶覆盖 status, 关掉的上游
    // 也可能带 offline。旧码按 status 分桶 → 禁用的上游把面板报成「1 个上游异常」。
    const items = deriveGatewaySummary(
      makeStatus(['online', 'offline'], [true, false]),
      runtime,
    )
    expect(pick(items, '整体状态').tone).toBe('good')
    expect(pick(items, '可用上游').value).toBe('1 / 1')
  })

  test('回归: 已禁用但探测成功 (status=online) 不算「可用」', () => {
    const items = deriveGatewaySummary(
      makeStatus(['online', 'online'], [true, false]),
      runtime,
    )
    expect(pick(items, '可用上游').value).toBe('1 / 1')
  })
})

describe('deriveGatewaySummary — 可用上游分母口径', () => {
  test('回归: disabled 不计入分母 (旧码 10 里 7 禁用会显示 3 / 10)', () => {
    const items = deriveGatewaySummary(
      makeStatus(['online', 'online', 'configured', 'disabled', 'disabled']),
      runtime,
    )
    expect(pick(items, '可用上游').value).toBe('3 / 3')
  })

  test('可用数为 0 但存在启用上游 → 可用上游 tone 为 warn', () => {
    const items = deriveGatewaySummary(makeStatus(['offline', 'offline']), runtime)
    const usable = pick(items, '可用上游')
    expect(usable.value).toBe('0 / 2')
    expect(usable.tone).toBe('warn')
  })

  test('正常情况可用上游 tone 为 good', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'disabled']), runtime)
    const usable = pick(items, '可用上游')
    expect(usable.value).toBe('1 / 1')
    expect(usable.tone).toBe('good')
  })

  test('回归 (M5): 部分可用 → warn, 不与红色「整体状态」并排报绿', () => {
    const items = deriveGatewaySummary(
      makeStatus(['online', 'online', 'online', 'offline']),
      runtime,
    )
    expect(pick(items, '可用上游').value).toBe('3 / 4')
    expect(pick(items, '可用上游').tone).toBe('warn')
  })
})

describe('deriveGatewaySummary — 运行态指标', () => {
  test('在途请求 / 近 5 分钟调用 读 runtime', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), runtime)
    expect(pick(items, '在途请求').value).toBe('3')
    expect(pick(items, '近 5 分钟调用').value).toBe('42')
  })

  test('runtime 缺失回退 —', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), null)
    // runtime 未加载时显示 '—' 而非 '0': 同屏必须能区分「无请求」与「没读到数据」
    expect(pick(items, '在途请求').value).toBe('—')
    expect(pick(items, '近 5 分钟调用').value).toBe('—')
    expect(pick(items, '网关进程').value).toBe('—')
    expect(pick(items, '运行时长').value).toBe('—')
    expect(pick(items, 'MCP 工具').value).toBe('—')
    expect(pick(items, '近 1 分钟调用').value).toBe('—')
  })

  test('M3: 一次产出 8 格 (上游健康 2 + 运行态 6), 取代旧的 RuntimeStrip', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), runtime)
    expect(items.map((i) => i.label)).toEqual([
      '整体状态',
      '可用上游',
      '网关进程',
      '运行时长',
      '在途请求',
      '近 1 分钟调用',
      '近 5 分钟调用',
      'MCP 工具',
    ])
  })

  test('PID / 运行时长 / 单位后缀', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), runtime)
    expect(pick(items, '网关进程').value).toBe('PID 1')
    expect(pick(items, '运行时长').value).toBe('10秒')
    expect(pick(items, '近 1 分钟调用').unit).toBe('次')
  })

  test('F5: 在途请求 > 0 只是正常忙碌, 不着色 (不再 busy)', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), runtime)
    expect(pick(items, '在途请求').value).toBe('3')
    expect(pick(items, '在途请求').tone).toBeUndefined()
  })

  test('F3: 字段缺失 (非整个 runtime 缺失) 一律「—」, 不伪装成 0', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), {
      ...runtime,
      active_requests: undefined,
      calls_last_1m: undefined,
      calls_last_5m: undefined,
      tool_count: undefined,
    } as unknown as RuntimeStats)
    expect(pick(items, '在途请求').value).toBe('—')
    expect(pick(items, '近 1 分钟调用').value).toBe('—')
    expect(pick(items, '近 1 分钟调用').unit).toBeUndefined()
    expect(pick(items, '近 5 分钟调用').value).toBe('—')
    expect(pick(items, 'MCP 工具').value).toBe('—')
  })

  test('F7: 网关进程补「启动于」说明 (快照时刻 − 运行时长)', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), {
      ...runtime,
      timestamp: 1_700_000_000,
      uptime_seconds: 3600,
    })
    expect(pick(items, '网关进程').note).toMatch(/^启动于 \d{2}-\d{2} \d{2}:\d{2}$/)
  })

  test('F7: 数据不全时不编造启动时刻', () => {
    expect(pick(deriveGatewaySummary(makeStatus(['online']), null), '网关进程').note).toBeUndefined()
    const items = deriveGatewaySummary(makeStatus(['online']), {
      ...runtime,
      uptime_seconds: null,
    })
    expect(pick(items, '网关进程').note).toBeUndefined()
  })

  test('空闲时在途请求不着色 (0 不是「忙」)', () => {
    const items = deriveGatewaySummary(
      makeStatus(['online']),
      { ...runtime, active_requests: 0 },
    )
    expect(pick(items, '在途请求').value).toBe('0')
    expect(pick(items, '在途请求').tone).toBeUndefined()
  })

  test('回归: 网关未就绪时 uptime_seconds=null → —, 不是 NaN', () => {
    const items = deriveGatewaySummary(
      makeStatus(['online']),
      { ...runtime, uptime_seconds: null },
    )
    expect(pick(items, '运行时长').value).toBe('—')
  })
})

describe('deriveGatewaySummary — 分组与悬停说明', () => {
  test('L1: 上游健康 2 格 + 运行态 6 格, 按 group 拆分', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), runtime)
    expect(items.filter((i) => i.group === 'health').map((i) => i.label)).toEqual([
      '整体状态',
      '可用上游',
    ])
    expect(items.filter((i) => i.group === 'runtime')).toHaveLength(6)
  })

  test('status 未加载时分组也完整', () => {
    const items = deriveGatewaySummary(null, null)
    expect(items.filter((i) => i.group === 'health')).toHaveLength(2)
    expect(items.filter((i) => i.group === 'runtime')).toHaveLength(6)
  })

  test('F6: 异常 / 降级 / 未知同时存在时, hint 列出各自的上游名', () => {
    const items = deriveGatewaySummary(
      makeStatus(['offline', 'degraded', 'unknown', 'online']),
      runtime,
    )
    expect(pick(items, '整体状态').hint).toBe('异常: u0 ; 降级: u1 ; 未知: u2')
  })

  test('F6: 全部健康时没有 hint', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'online']), runtime)
    expect(pick(items, '整体状态').hint).toBeUndefined()
  })

  test('F6: 已禁用的上游不进 hint', () => {
    const items = deriveGatewaySummary(
      makeStatus(['online', 'offline'], [true, false]),
      runtime,
    )
    expect(pick(items, '整体状态').hint).toBeUndefined()
  })

  test('M9: 「可用上游」带色点', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), runtime)
    expect(pick(items, '可用上游').dot).toBe(true)
  })
})

describe('deriveGatewaySummary — F1/F2 冻结态', () => {
  test('statusFrozen: 上游健康两格去判断色并标「已冻结」, 值保留', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'offline']), runtime, {
      statusFrozen: true,
    })
    const overall = pick(items, '整体状态')
    const usable = pick(items, '可用上游')
    expect(overall.value).toBe('1 个上游异常')
    expect(overall.tone).toBeUndefined()
    expect(overall.note).toBe('已冻结')
    expect(usable.value).toBe('1 / 2')
    expect(usable.tone).toBeUndefined()
    expect(usable.note).toBe('已冻结')
  })

  test('statusFrozen 不影响运行态格', () => {
    const items = deriveGatewaySummary(makeStatus(['online']), runtime, {
      statusFrozen: true,
    })
    expect(pick(items, '在途请求').value).toBe('3')
    expect(pick(items, '在途请求').note).toBeUndefined()
  })

  test('未冻结时保持原判断色, 无「已冻结」', () => {
    const items = deriveGatewaySummary(makeStatus(['online', 'offline']), runtime)
    expect(pick(items, '整体状态').tone).toBe('bad')
    expect(pick(items, '整体状态').note).toBeUndefined()
  })
})

describe('deriveGatewayFreshness — 数据新鲜度', () => {
  const status = { ...makeStatus(['online']), timestamp: 1000 }
  const rt: RuntimeStats = { ...runtime, timestamp: 1000 }
  const base = { status, runtime: rt, autoRefresh: true }

  test('刚更新: 不冻结, 无提示', () => {
    const f = deriveGatewayFreshness({ ...base, nowSec: 1005 })
    expect(f.statusAgeSec).toBe(5)
    expect(f.runtimeAgeSec).toBe(5)
    expect(f.statusFrozen).toBe(false)
    expect(f.runtimeFrozen).toBe(false)
    expect(f.staleNotice).toBeNull()
  })

  test('恰好等于阈值 (30s) 不算旧, 超过才算', () => {
    expect(deriveGatewayFreshness({ ...base, nowSec: 1030 }).statusFrozen).toBe(false)
    expect(deriveGatewayFreshness({ ...base, nowSec: 1031 }).statusFrozen).toBe(true)
  })

  test('F2: 超期未更新且无报错 → 冻结 + 提示秒数', () => {
    const f = deriveGatewayFreshness({ ...base, nowSec: 1031 })
    expect(f.statusFrozen).toBe(true)
    expect(f.runtimeFrozen).toBe(true)
    expect(f.staleNotice).toBe('上游健康已 31 秒未更新 · 运行态已 31 秒未更新')
  })

  test('F2: 两个来源只有一个变旧时只提示那一个', () => {
    const f = deriveGatewayFreshness({
      ...base,
      runtime: { ...rt, timestamp: 990 },
      status: { ...status, timestamp: 1020 },
      nowSec: 1031,
    })
    expect(f.statusFrozen).toBe(false)
    expect(f.runtimeFrozen).toBe(true)
    expect(f.staleNotice).toBe('运行态已 41 秒未更新')
  })

  test('自动刷新关闭时不报变旧 (数据本来就不会自己更新)', () => {
    const f = deriveGatewayFreshness({ ...base, autoRefresh: false, nowSec: 2000 })
    expect(f.statusFrozen).toBe(false)
    expect(f.runtimeFrozen).toBe(false)
    expect(f.staleNotice).toBeNull()
  })

  test('F1: 通道报错 → 冻结, 但不重复给变旧提示 (错误条已说明)', () => {
    const f = deriveGatewayFreshness({
      ...base,
      nowSec: 1500,
      statusError: '刷新失败',
    })
    expect(f.statusFrozen).toBe(true)
    expect(f.runtimeFrozen).toBe(true)
    expect(f.staleNotice).toBe('运行态已 500 秒未更新')
  })

  test('两个通道都报错 → 冻结且无变旧提示', () => {
    const f = deriveGatewayFreshness({
      ...base,
      nowSec: 1500,
      statusError: 'a',
      runtimeError: 'b',
    })
    expect(f.statusFrozen).toBe(true)
    expect(f.runtimeFrozen).toBe(true)
    expect(f.staleNotice).toBeNull()
  })

  test('从未加载 (timestamp 缺失): 年龄为 null, 不误报变旧', () => {
    const f = deriveGatewayFreshness({
      status: null,
      runtime: null,
      nowSec: 1000,
      autoRefresh: true,
    })
    expect(f.statusAgeSec).toBeNull()
    expect(f.runtimeAgeSec).toBeNull()
    expect(f.statusFrozen).toBe(false)
    expect(f.staleNotice).toBeNull()
  })

  test('时钟回拨 (now < timestamp) 年龄取 0, 不出现负数', () => {
    const f = deriveGatewayFreshness({ ...base, nowSec: 900 })
    expect(f.statusAgeSec).toBe(0)
  })
})
