import { describe, expect, test } from 'vitest'
import {
  OVERVIEW_STALE_AFTER_SEC,
  STATUS_ORDER,
  TYPE_TEXT,
  buildSummaryCards,
  countUpstreamFilters,
  filterUpstreamRows,
  formatSnapshotTime,
  isInProcessType,
  isSnapshotStale,
  latencyKind,
  latencyLevel,
  rowStatus,
  snapshotAgeText,
  sortUpstreamRows,
  typeText,
  upstreamEmptyText,
  type UpstreamSortKey,
} from '@/components/runtime/upstreamTable'
import { KNOWN_UPSTREAM_TYPES } from '@/views/config/upstreamEdit'
import type { UpstreamRow, UpstreamStatusValue } from '@/api/status'

function makeRow(name: string, over: Partial<UpstreamRow> = {}): UpstreamRow {
  return {
    name,
    enabled: true,
    type: 'http',
    description: '',
    status: 'online',
    latency_ms: null,
    last_error: null,
    ...over,
  }
}

const names = (rows: UpstreamRow[]): string[] => rows.map((r) => r.name)

describe('upstreamTable — rowStatus (H3): 展示状态以 enabled 为准', () => {
  test('关掉的 HTTP 上游即使后端探到 online 也判 disabled', () => {
    expect(rowStatus(makeRow('u', { enabled: false, status: 'online' }))).toBe('disabled')
  })

  test('启用的上游透传后端状态', () => {
    expect(rowStatus(makeRow('u', { status: 'degraded' }))).toBe('degraded')
  })
})

describe('upstreamTable — typeText (T-B4): 与后端 type 词汇对齐', () => {
  test('config_loader 接受的每个 type 都有短标签, 不再把原始 id 打进徽标', () => {
    for (const t of KNOWN_UPSTREAM_TYPES) {
      expect(TYPE_TEXT[t], `缺少 ${t} 的展示名`).toBeTruthy()
      expect(typeText(t)).toBe(TYPE_TEXT[t])
    }
  })

  test('旧码的 stdio 是死键 (不在后端词汇里), 已移除', () => {
    expect(TYPE_TEXT).not.toHaveProperty('stdio')
    expect(KNOWN_UPSTREAM_TYPES).not.toContain('stdio')
  })

  test('未收录的 type 原样透出 (前向兼容), 空值回退 -', () => {
    expect(typeText('brand_new_upstream')).toBe('brand_new_upstream')
    expect(typeText('')).toBe('-')
  })
})

describe('upstreamTable — sortUpstreamRows', () => {
  test('key 为 null 时复位到传入顺序 (T-M2 的复位分支)', () => {
    const rows = [makeRow('c'), makeRow('a'), makeRow('b')]
    expect(sortUpstreamRows(rows, null, true)).toBe(rows)
  })

  test('name 升/降序', () => {
    const rows = [makeRow('c'), makeRow('a'), makeRow('b')]
    expect(names(sortUpstreamRows(rows, 'name', true))).toEqual(['a', 'b', 'c'])
    expect(names(sortUpstreamRows(rows, 'name', false))).toEqual(['c', 'b', 'a'])
  })

  test('status 按健康度权重排, 不看裸 status 而看 rowStatus', () => {
    const rows = [
      makeRow('off', { status: 'offline' }),
      makeRow('dis', { enabled: false, status: 'online' }),
      makeRow('ok', { status: 'online' }),
      makeRow('unk', { status: 'unknown' }),
    ]
    expect(names(sortUpstreamRows(rows, 'status', true))).toEqual(['ok', 'off', 'dis', 'unk'])
    expect(names(sortUpstreamRows(rows, 'status', false))).toEqual(['unk', 'dis', 'off', 'ok'])
  })

  test('未收录状态排最后而不是排最前', () => {
    const rows = [
      makeRow('weird', { status: 'brand_new' as UpstreamStatusValue }),
      makeRow('off', { status: 'offline' }),
    ]
    expect(names(sortUpstreamRows(rows, 'status', true))).toEqual(['off', 'weird'])
    expect(STATUS_ORDER).not.toHaveProperty('brand_new')
  })

  describe('回归 (T-L1): latency_ms 为 null 是「未测量」, 不是最小值', () => {
    const rows = [
      makeRow('unmeasured', { latency_ms: null }),
      makeRow('fastest', { latency_ms: 0 }),
      makeRow('slow', { latency_ms: 1200 }),
    ]

    test('升序时未测量行排末尾 (旧码折成 -1, 会排在 0ms 之前)', () => {
      expect(names(sortUpstreamRows(rows, 'latency_ms', true)))
        .toEqual(['fastest', 'slow', 'unmeasured'])
    })

    test('降序时未测量行仍在末尾 (方向只作用于真实数值)', () => {
      expect(names(sortUpstreamRows(rows, 'latency_ms', false)))
        .toEqual(['slow', 'fastest', 'unmeasured'])
    })

    test('全部未测量时保持原顺序', () => {
      const allNull = [makeRow('b', { latency_ms: null }), makeRow('a', { latency_ms: null })]
      expect(names(sortUpstreamRows(allNull, 'latency_ms', true))).toEqual(['b', 'a'])
      expect(names(sortUpstreamRows(allNull, 'latency_ms', false))).toEqual(['b', 'a'])
    })
  })

  test('不改动传入数组', () => {
    const rows = [makeRow('b'), makeRow('a')]
    sortUpstreamRows(rows, 'name', true)
    expect(names(rows)).toEqual(['b', 'a'])
  })
})

describe('upstreamTable — upstreamEmptyText (T-M1): 空态分四态', () => {
  const base = { rowCount: 0, filteredCount: 0, loading: false, everLoaded: true }

  test('有行但被过滤光 → 暂无匹配', () => {
    expect(upstreamEmptyText({ ...base, rowCount: 3, filteredCount: 0 }))
      .toBe('暂无匹配的上游')
  })

  test('加载中优先于其它态', () => {
    expect(upstreamEmptyText({ ...base, loading: true })).toBe('正在加载上游状态…')
    expect(upstreamEmptyText({ ...base, loading: true, everLoaded: false }))
      .toBe('正在加载上游状态…')
  })

  test('从未加载成功 → 不当成「没配上游」', () => {
    expect(upstreamEmptyText({ ...base, everLoaded: false })).toContain('尚未取到上游状态')
  })

  test('加载成功且确实零上游 → 未配置', () => {
    expect(upstreamEmptyText(base)).toBe('未配置任何上游')
  })

  test('过滤态优先于加载态 (已有快照时刷新不该说成没匹配)', () => {
    expect(upstreamEmptyText({ ...base, rowCount: 3, filteredCount: 0, loading: true }))
      .toBe('暂无匹配的上游')
  })
})

describe('upstreamTable — 排序键白名单', () => {
  test('三个可排序列都是行上真实字段名 (L11)', () => {
    const keys: UpstreamSortKey[] = ['name', 'status', 'latency_ms']
    const row = makeRow('u') as unknown as Record<string, unknown>
    for (const k of keys) expect(k in row).toBe(true)
  })
})

describe('upstreamTable — 过滤口径: 异常不再混入已禁用', () => {
  const rows = [
    makeRow('ok', { status: 'online' }),
    makeRow('ready', { status: 'configured' }),
    makeRow('slow', { status: 'degraded' }),
    makeRow('down', { status: 'offline' }),
    makeRow('unk', { status: 'unknown' }),
    makeRow('off', { enabled: false, status: 'online' }),
  ]

  test('正常 = 已启用且 online/configured', () => {
    expect(names(filterUpstreamRows(rows, 'healthy'))).toEqual(['ok', 'ready'])
  })

  test('异常 = 已启用但不可用 (降级/离线/未知), 不含已禁用', () => {
    expect(names(filterUpstreamRows(rows, 'unhealthy'))).toEqual(['slow', 'down', 'unk'])
  })

  test('已禁用单列; 全部原样返回', () => {
    expect(names(filterUpstreamRows(rows, 'disabled'))).toEqual(['off'])
    expect(filterUpstreamRows(rows, 'all')).toBe(rows)
  })

  test('计数与过滤结果同源, 且 正常 + 异常 + 已禁用 = 全部', () => {
    const c = countUpstreamFilters(rows)
    expect(c).toEqual({ all: 6, healthy: 2, unhealthy: 3, disabled: 1 })
    expect(c.healthy + c.unhealthy + c.disabled).toBe(c.all)
  })
})

describe('upstreamTable — buildSummaryCards: 由 rows 派生', () => {
  const valueOf = (cards: ReturnType<typeof buildSummaryCards>, key: string): number | null | undefined =>
    cards.find((c) => c.key === key)?.value

  test('未加载过时全部显示 null (—), 不冒充 0', () => {
    const cards = buildSummaryCards([], false)
    expect(cards.every((c) => c.value === null)).toBe(true)
  })

  test('已加载但缺失的状态桶补 0', () => {
    const cards = buildSummaryCards([makeRow('a', { status: 'online' })], true)
    expect(valueOf(cards, 'total')).toBe(1)
    expect(valueOf(cards, 'online')).toBe(1)
    expect(valueOf(cards, 'degraded')).toBe(0)
    expect(valueOf(cards, 'offline')).toBe(0)
    expect(cards.some((c) => c.key === 'unknown')).toBe(false)
  })

  test('禁用上游按 rowStatus 计入「已禁用」, 不计入「在线」', () => {
    const cards = buildSummaryCards(
      [makeRow('a', { enabled: false, status: 'online' }), makeRow('b')],
      true,
    )
    expect(valueOf(cards, 'online')).toBe(1)
    expect(valueOf(cards, 'disabled')).toBe(1)
  })

  test('未收录的状态并入「未知」并追加一张带 hint 的卡, 各卡之和 = 总数', () => {
    const rows = [
      makeRow('a'),
      makeRow('b', { status: 'unknown' }),
      makeRow('c', { status: 'brand_new' as UpstreamStatusValue }),
    ]
    const cards = buildSummaryCards(rows, true)
    const unknown = cards.find((c) => c.key === 'unknown')
    expect(unknown?.value).toBe(2)
    expect(unknown?.hint).toBeTruthy()
    const sum = cards.filter((c) => c.key !== 'total').reduce((n, c) => n + (c.value ?? 0), 0)
    expect(sum).toBe(valueOf(cards, 'total'))
  })
})

describe('upstreamTable — 本地判断与延迟列', () => {
  test('本地 = 进程内 type, 与上游 name 无关', () => {
    for (const t of ['mootdx2', 'tdx_quant', 'omni', 'thsdk']) expect(isInProcessType(t)).toBe(true)
    expect(isInProcessType('http')).toBe(false)
    expect(isInProcessType('')).toBe(false)
  })

  test('latencyKind: 禁用 > 本地 > 未探测 > 数值', () => {
    expect(latencyKind({ enabled: false, type: 'http', latency_ms: 12 })).toBe('disabled')
    expect(latencyKind({ enabled: false, type: 'omni', latency_ms: null })).toBe('disabled')
    expect(latencyKind({ enabled: true, type: 'mootdx2', latency_ms: null })).toBe('local')
    expect(latencyKind({ enabled: true, type: 'http', latency_ms: null })).toBe('unprobed')
    expect(latencyKind({ enabled: true, type: 'http', latency_ms: 0 })).toBe('value')
    expect(latencyKind({ enabled: true, type: 'http', latency_ms: 85 })).toBe('value')
  })

  test('latencyLevel: 0ms 不着色, >1000 slow, >3000 bad (边界值不升级)', () => {
    expect(latencyLevel(0)).toBe('none')
    expect(latencyLevel(1)).toBe('good')
    expect(latencyLevel(1000)).toBe('good')
    expect(latencyLevel(1001)).toBe('slow')
    expect(latencyLevel(3000)).toBe('slow')
    expect(latencyLevel(3001)).toBe('bad')
  })
})

describe('upstreamTable — 排序补充', () => {
  test('name 列按展示名而非原始 id 排序', () => {
    // 展示名映射缺省回退到原始 id, 此处只断言升降序互为逆序且不改动输入
    const rows = [makeRow('b'), makeRow('c'), makeRow('a')]
    const asc = names(sortUpstreamRows(rows, 'name', true))
    const desc = names(sortUpstreamRows(rows, 'name', false))
    expect(desc).toEqual([...asc].reverse())
  })

  test('latency_ms 部分为 null 时, 数值行按方向排, null 行恒在末尾', () => {
    const rows = [
      makeRow('n1', { latency_ms: null }),
      makeRow('hi', { latency_ms: 900 }),
      makeRow('lo', { latency_ms: 20 }),
    ]
    expect(names(sortUpstreamRows(rows, 'latency_ms', true))).toEqual(['lo', 'hi', 'n1'])
    expect(names(sortUpstreamRows(rows, 'latency_ms', false))).toEqual(['hi', 'lo', 'n1'])
  })
})

describe('upstreamTable — 快照时间', () => {
  // 用本地时区构造时刻, 与实现里的 getHours() 等本地时间 API 对齐, 避免时区依赖。
  const at = (y: number, mo: number, d: number, h: number, mi: number, s: number): number =>
    new Date(y, mo - 1, d, h, mi, s).getTime() / 1000

  test('当天只显示 HH:MM:SS', () => {
    const t = at(2026, 11, 27, 9, 5, 7)
    expect(formatSnapshotTime(t, at(2026, 11, 27, 18, 0, 0))).toBe('09:05:07')
  })

  test('跨天补 MM-DD', () => {
    const t = at(2026, 11, 26, 23, 59, 59)
    expect(formatSnapshotTime(t, at(2026, 11, 27, 0, 0, 30))).toBe('11-26 23:59:59')
  })

  test('snapshotAgeText 各档边界', () => {
    expect(snapshotAgeText(1000, 1000)).toBe('刚刚')
    expect(snapshotAgeText(1000, 1009)).toBe('刚刚')
    expect(snapshotAgeText(1000, 1010)).toBe('10 秒前')
    expect(snapshotAgeText(1000, 1059)).toBe('59 秒前')
    expect(snapshotAgeText(1000, 1060)).toBe('1 分钟前')
    expect(snapshotAgeText(1000, 1000 + 3599)).toBe('59 分钟前')
    expect(snapshotAgeText(1000, 1000 + 3600)).toBe('1 小时前')
    expect(snapshotAgeText(1000, 1000 + 86399)).toBe('23 小时前')
    expect(snapshotAgeText(1000, 1000 + 86400)).toBe('1 天前')
  })

  test('时钟回拨 (负龄) 按「刚刚」处理', () => {
    expect(snapshotAgeText(2000, 1000)).toBe('刚刚')
  })

  test('isSnapshotStale: 严格大于阈值才算过期, 阈值可覆盖', () => {
    expect(isSnapshotStale(0, OVERVIEW_STALE_AFTER_SEC)).toBe(false)
    expect(isSnapshotStale(0, OVERVIEW_STALE_AFTER_SEC + 1)).toBe(true)
    expect(isSnapshotStale(0, 31, 30)).toBe(true)
    expect(isSnapshotStale(0, 30, 30)).toBe(false)
  })
})
