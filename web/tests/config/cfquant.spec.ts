import { describe, expect, it } from 'vitest'
import type { CfquantCatalogEntry } from '@/api/cfquant'
import {
  accountTypeLabel,
  allSelected,
  badgeFor,
  blockedHint,
  blockedText,
  canPublish,
  dangerousNames,
  filterEntries,
  groupOptions,
  hasDangerousSelection,
  paramCells,
  publishableSelection,
  skippedText,
  toggleAll,
  toggleId,
} from '@/views/config/cfquant'

function entry(over: Partial<CfquantCatalogEntry> = {}): CfquantCatalogEntry {
  return {
    id: 'health',
    tool_name: 'cfquant_health',
    method: 'GET',
    path: '/api/health',
    description: 'health',
    group: '系统',
    scope: 'query',
    dangerous: false,
    account_scoped: false,
    account_type: null,
    payload_passthrough: false,
    params: [],
    configured: false,
    published: false,
    publish_mode: null,
    publishable: true,
    blocked_reason: null,
    ...over,
  }
}

describe('badgeFor', () => {
  it('published wins over everything', () => {
    expect(
      badgeFor(entry({ published: true, configured: true, publish_mode: 'hidden' })),
    ).toEqual({ kind: 'published', text: '已发布' })
  })

  it('hidden configured row', () => {
    expect(
      badgeFor(entry({ configured: true, publish_mode: 'hidden' })),
    ).toEqual({ kind: 'hidden', text: '已下架' })
  })

  it('configured but not published', () => {
    expect(badgeFor(entry({ configured: true }))).toEqual({
      kind: 'configured',
      text: '已配置未发布',
    })
  })

  it('idle row', () => {
    expect(badgeFor(entry())).toEqual({ kind: 'idle', text: '未发布' })
  })
})

describe('selection helpers', () => {
  it('toggleId is immutable and toggles', () => {
    const base = new Set(['a'])
    const added = toggleId(base, 'b')
    expect([...base]).toEqual(['a'])
    expect([...added]).toEqual(['a', 'b'])
    expect([...toggleId(added, 'a')]).toEqual(['b'])
  })

  it('allSelected is false for an empty visible set', () => {
    expect(allSelected([], new Set())).toBe(false)
    expect(allSelected([entry()], new Set())).toBe(false)
    expect(allSelected([entry()], new Set(['health']))).toBe(true)
  })

  it('toggleAll selects the visible rows, then clears them', () => {
    const entries = [entry(), entry({ id: 'account' })]
    const first = toggleAll(entries, new Set())
    expect([...first]).toEqual(['health', 'account'])
    expect([...toggleAll(entries, first)]).toEqual([])
  })

  it('toggleAll keeps selections outside the visible set', () => {
    const entries = [entry()]
    // 'order' 被筛选掉了, 不能被一次全选覆盖掉
    expect([...toggleAll(entries, new Set(['order']))]).toEqual(['order', 'health'])
    const all = new Set(['order', 'health'])
    expect([...toggleAll(entries, all)]).toEqual(['order'])
  })

  it('publishableSelection drops already-published and blocked rows', () => {
    const entries = [
      entry(),
      entry({ id: 'account', published: true }),
      entry({ id: 'order', publishable: false, blocked_reason: 'trade_scope' }),
    ]
    const rows = publishableSelection(
      entries,
      new Set(['health', 'account', 'order']),
    )
    expect(rows.map((row) => row.id)).toEqual(['health'])
  })

  it('hasDangerousSelection and dangerousNames', () => {
    const entries = [
      entry(),
      entry({ id: 'order', tool_name: 'cfquant_order', dangerous: true }),
    ]
    expect(hasDangerousSelection(entries, new Set(['health']))).toBe(false)
    expect(hasDangerousSelection(entries, new Set(['order']))).toBe(true)
    expect(dangerousNames(entries, new Set(['order']))).toEqual([
      'cfquant_order',
    ])
  })
})

describe('canPublish', () => {
  it('requires editable, not blocked, a publishable selection and idle', () => {
    const base = {
      editable: true,
      writeBlocked: false,
      publishableCount: 1,
      busy: false,
    }
    expect(canPublish(base)).toBe(true)
    expect(canPublish({ ...base, editable: false })).toBe(false)
    expect(canPublish({ ...base, writeBlocked: true })).toBe(false)
    expect(canPublish({ ...base, publishableCount: 0 })).toBe(false)
    expect(canPublish({ ...base, busy: true })).toBe(false)
  })
})

describe('filterEntries', () => {
  const entries = [
    entry(),
    entry({
      id: 'account',
      tool_name: 'cfquant_account',
      path: '/api/account',
      group: '账户',
      description: '账户资产与持仓',
    }),
    entry({
      id: 'order',
      tool_name: 'cfquant_order',
      method: 'POST',
      path: '/api/trade/order',
      group: '交易',
      description: '下单',
      published: true,
      params: [{ name: 'stock_code', required: true }],
    }),
  ]

  it('matches name, path, group and description', () => {
    expect(filterEntries(entries, 'account').map((e) => e.id)).toEqual(['account'])
    expect(filterEntries(entries, '系统').map((e) => e.id)).toEqual(['health'])
    expect(filterEntries(entries, '持仓').map((e) => e.id)).toEqual(['account'])
    expect(filterEntries(entries, '')).toHaveLength(3)
  })

  it('matches HTTP method and param names', () => {
    expect(filterEntries(entries, 'post').map((e) => e.id)).toEqual(['order'])
    expect(filterEntries(entries, 'stock_code').map((e) => e.id)).toEqual(['order'])
  })

  it('onlyUnpublished hides published rows', () => {
    expect(filterEntries(entries, '', { onlyUnpublished: true }).map((e) => e.id)).toEqual([
      'health',
      'account',
    ])
    // 关键字与开关同时生效
    expect(
      filterEntries(entries, 'order', { onlyUnpublished: true }),
    ).toHaveLength(0)
  })

  it('group narrows the list and combines with the keyword', () => {
    expect(filterEntries(entries, '', { group: '交易' }).map((e) => e.id)).toEqual([
      'order',
    ])
    expect(filterEntries(entries, 'account', { group: '交易' })).toHaveLength(0)
    expect(filterEntries(entries, '', { group: '' })).toHaveLength(3)
  })

  it('onlyUsable hides rows blocked by key scope or account type', () => {
    const mixed = [
      entry(),
      entry({ id: 'version', publishable: false, blocked_reason: 'admin_scope' }),
    ]
    expect(
      filterEntries(mixed, '', { onlyUsable: true }).map((e) => e.id),
    ).toEqual(['health'])
  })
})

describe('groupOptions', () => {
  it('dedupes in catalog order', () => {
    expect(
      groupOptions([
        entry({ id: 'a', group: '行情数据' }),
        entry({ id: 'b', group: '系统' }),
        entry({ id: 'c', group: '行情数据' }),
      ]),
    ).toEqual(['行情数据', '系统'])
  })
})

describe('blockedText / blockedHint', () => {
  it('maps every reason to a short label', () => {
    expect(blockedText(entry())).toBe('')
    expect(blockedText(entry({ publishable: false, blocked_reason: 'admin_scope' }))).toBe(
      '需管理员 Key',
    )
    expect(blockedText(entry({ publishable: false, blocked_reason: 'trade_scope' }))).toBe(
      '需 trade 权限',
    )
    expect(
      blockedText(
        entry({
          publishable: false,
          blocked_reason: 'account_type_mismatch',
          account_type: 'CREDIT',
        }),
      ),
    ).toBe('需信用账户')
    expect(blockedHint(entry())).toBe('')
    expect(
      blockedHint(
        entry({
          publishable: false,
          blocked_reason: 'account_type_mismatch',
          account_type: 'FUTURE_OPTION',
        }),
      ),
    ).toContain('期货期权')
  })

  it('falls back to the raw enum for unknown account types', () => {
    expect(accountTypeLabel('CREDIT')).toBe('信用')
    expect(accountTypeLabel('STOCK_OPTION')).toBe('股票期权')
    expect(accountTypeLabel('MARGIN')).toBe('MARGIN')
    expect(accountTypeLabel(null)).toBe('')
    expect(
      blockedText(
        entry({
          publishable: false,
          blocked_reason: 'account_type_mismatch',
          account_type: 'MARGIN',
        }),
      ),
    ).toBe('需MARGIN账户')
  })
})

describe('skippedText', () => {
  it('translates backend skip reasons', () => {
    expect(skippedText('upstream_disabled')).toContain('上游已禁用')
    expect(skippedText('dangerous_blocked')).toContain('危险工具')
    expect(skippedText('not_publishable')).toContain('不可发布')
    // 未知原因原样透出, 便于后端新增枚举时排查
    expect(skippedText('weird_reason')).toBe('weird_reason')
  })
})

describe('paramCells', () => {
  it('keeps the required flag for per-param coloring', () => {
    expect(
      paramCells(
        entry({
          params: [
            { name: 'code_list', required: true },
            { name: 'payload', required: false },
          ],
        }),
      ),
    ).toEqual([
      { name: 'code_list', required: true },
      { name: 'payload', required: false },
    ])
    expect(paramCells(entry())).toEqual([])
  })
})
