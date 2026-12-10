import { describe, expect, it } from 'vitest'
import type { StrategyItem, StrategyStatus } from '@/api/strategies'
import {
  canStart,
  canStop,
  exitHint,
  exitSummary,
  filterByBucket,
  filterByStatus,
  filterLogLines,
  filterStrategies,
  formatClock,
  formatDuration,
  formatExit,
  logEmptyText,
  logLevelOf,
  logSourceOptions,
  scriptName,
  sortStrategies,
  statusBadge,
  statusHint,
  strategyErrorText,
  summarize,
} from '@/views/strategy/format'

function item(over: Partial<StrategyItem> = {}): StrategyItem {
  return {
    id: 'tdxtking',
    name: 'TKING 日内做T信号',
    script: 'D:\\new_tdx_mock\\PYPlugins\\user\\TDXTKING.py',
    description: 'TKING: TDXQuant 日内做T信号策略',
    status: 'stopped',
    pid: null,
    started_at: null,
    uptime_sec: null,
    exit_code: null,
    exited_at: null,
    stop_forced: false,
    dangerous: true,
    registered: true,
    log_file: 'D:\\logs\\tdx_tking.log',
    log_sources: {
      file: { path: 'D:\\logs\\tdx_tking.log', exists: true, size: 10, mtime: 1 },
      stdout: { path: 'D:\\logs\\tdxtking.stdout.log', exists: false, size: 0, mtime: null },
    },
    log_shared_with: [],
    config_editor: null,
    last_log_line: '2026-11-25 19:32:58 INFO TKING 启动',
    ...over,
  }
}

describe('statusBadge / statusHint', () => {
  it('maps every status to a distinct badge type', () => {
    expect(statusBadge('running')).toMatchObject({ text: '运行中', type: 'success' })
    expect(statusBadge('stopping')).toMatchObject({ text: '停止中', type: 'warning' })
    expect(statusBadge('crashed')).toMatchObject({ text: '异常退出', type: 'danger' })
    expect(statusBadge('orphan')).toMatchObject({ text: '跨网关存活', type: 'warning' })
    expect(statusBadge('stopped')).toMatchObject({ text: '已停止', type: 'info' })
  })

  it('never reports an unrecognized status as stopped', () => {
    const badge = statusBadge('failed_to_start' as StrategyStatus)
    expect(badge.kind).toBe('unknown')
    expect(badge.text).not.toBe('已停止')
    expect(statusHint('failed_to_start' as StrategyStatus)).toContain('无法识别')
  })

  it('every status has a hint', () => {
    for (const s of ['running', 'stopping', 'crashed', 'orphan', 'stopped'] as const) {
      expect(statusHint(s).length).toBeGreaterThan(4)
    }
  })
})

describe('formatDuration', () => {
  it('formats seconds / minutes / hours', () => {
    expect(formatDuration(0)).toBe('0s')
    expect(formatDuration(12)).toBe('12s')
    expect(formatDuration(65)).toBe('1m 05s')
    expect(formatDuration(120)).toBe('2m')
    expect(formatDuration(3600)).toBe('1h')
    expect(formatDuration(3900)).toBe('1h 05m')
  })

  it('handles missing values', () => {
    expect(formatDuration(null)).toBe('—')
    expect(formatDuration(undefined)).toBe('—')
    expect(formatDuration(Number.NaN)).toBe('—')
  })
})

describe('formatClock / formatExit', () => {
  it('formats epoch seconds as MM-DD HH:mm:ss', () => {
    const epoch = new Date(2026, 10, 25, 9, 31, 5).getTime() / 1000
    expect(formatClock(epoch)).toBe('11-25 09:31:05')
    expect(formatClock(null)).toBe('—')
  })

  it('marks zero exit as normal', () => {
    expect(formatExit(0)).toBe('0 (正常)')
    expect(formatExit(1)).toBe('1')
    expect(formatExit(null)).toBe('—')
  })
})

describe('exitSummary / exitHint', () => {
  it('hides the taskkill exit code behind 强制结束', () => {
    const row = item({ status: 'stopped', exit_code: 1, stop_forced: true })
    expect(exitSummary(row)).toBe('强制结束')
    expect(exitHint(row)).toContain('taskkill')
  })

  it('keeps the exit code when the stop was graceful', () => {
    const row = item({ status: 'stopped', exit_code: 0, stop_forced: false })
    expect(exitSummary(row)).toBe('0 (正常)')
    expect(exitHint(row)).toBe('正常退出')
  })

  it('explains a crash separately from a forced stop', () => {
    const row = item({ status: 'crashed', exit_code: 1, stop_forced: false })
    expect(exitSummary(row)).toBe('1')
    expect(exitHint(row)).toContain('自己退出')
  })
})

describe('canStart / canStop', () => {
  it('only stopped/crashed rows can start', () => {
    expect(canStart(item({ status: 'stopped' }))).toBe(true)
    expect(canStart(item({ status: 'crashed' }))).toBe(true)
    expect(canStart(item({ status: 'running' }))).toBe(false)
    expect(canStart(item({ status: 'orphan' }))).toBe(false)
  })

  it('running and orphan rows can stop, stopping cannot', () => {
    expect(canStop(item({ status: 'running' }))).toBe(true)
    expect(canStop(item({ status: 'orphan' }))).toBe(true)
    expect(canStop(item({ status: 'stopping' }))).toBe(false)
    expect(canStop(item({ status: 'stopped' }))).toBe(false)
  })
})

describe('log helpers', () => {
  const lines = [
    '2026-11-25 19:32:58 INFO TKING 启动',
    '2026-11-25 19:34:47 WARNING 订阅失败',
    '2026-11-25 19:39:48 ERROR boom',
    'plain stdout line',
  ]

  it('detects the level of a line', () => {
    expect(logLevelOf(lines[0])).toBe('INFO')
    expect(logLevelOf(lines[1])).toBe('WARNING')
    expect(logLevelOf(lines[2])).toBe('ERROR')
    expect(logLevelOf(lines[3])).toBe('')
  })

  it('filters by level and keeps everything when empty', () => {
    expect(filterLogLines(lines, '')).toHaveLength(4)
    // 无级别行 (print / traceback 续行) 继承上一条有级别的行
    expect(filterLogLines(lines, 'ERROR')).toEqual([lines[2], lines[3]])
    expect(filterLogLines(lines, 'WARNING')).toEqual([lines[1]])
  })

  it('keeps traceback continuation lines under their ERROR header', () => {
    const trace = [
      '2026-11-25 19:39:48 ERROR boom',
      'Traceback (most recent call last):',
      '  File "x.py", line 1, in <module>',
      '2026-11-25 19:39:49 INFO next',
    ]
    expect(filterLogLines(trace, 'ERROR')).toEqual(trace.slice(0, 3))
    expect(filterLogLines(trace, 'INFO')).toEqual([trace[3]])
  })

  it('drops unlabeled lines that precede the first leveled line', () => {
    const head = ['orphan line', '2026-11-25 19:39:48 ERROR boom']
    expect(filterLogLines(head, 'ERROR')).toEqual([head[1]])
    expect(filterLogLines(head, '')).toEqual(head)
  })
})

describe('filters', () => {
  const items = [
    item(),
    item({ id: 'other', name: '另一个策略', script: 'D:\\x\\other.py', status: 'running' }),
  ]

  it('matches id / name / script / description', () => {
    expect(filterStrategies(items, 'tdxtking').map((i) => i.id)).toEqual(['tdxtking'])
    expect(filterStrategies(items, '另一个').map((i) => i.id)).toEqual(['other'])
    expect(filterStrategies(items, 'TDXTKING.PY').map((i) => i.id)).toEqual(['tdxtking'])
    expect(filterStrategies(items, '')).toHaveLength(2)
  })

  it('filters by status', () => {
    expect(filterByStatus(items, 'running').map((i) => i.id)).toEqual(['other'])
    expect(filterByStatus(items, '')).toHaveLength(2)
  })

  it('filters by summary bucket', () => {
    const rows = [
      item({ id: 'a', status: 'running' }),
      item({ id: 'b', status: 'stopping' }),
      item({ id: 'c', status: 'orphan' }),
      item({ id: 'd', status: 'stopped' }),
      item({ id: 'e', status: 'crashed' }),
    ]
    expect(filterByBucket(rows, 'all')).toHaveLength(5)
    expect(filterByBucket(rows, 'alive').map((i) => i.id)).toEqual(['a', 'b'])
    expect(filterByBucket(rows, 'orphan').map((i) => i.id)).toEqual(['c'])
    expect(filterByBucket(rows, 'stopped').map((i) => i.id)).toEqual(['d'])
    expect(filterByBucket(rows, 'crashed').map((i) => i.id)).toEqual(['e'])
  })
})

describe('scriptName', () => {
  it('handles windows and posix separators', () => {
    expect(scriptName('D:\\a\\b\\TDXTKING.py')).toBe('TDXTKING.py')
    expect(scriptName('/opt/a/b/tking.py')).toBe('tking.py')
    expect(scriptName('plain.py')).toBe('plain.py')
  })
})

describe('sortStrategies', () => {
  it('puts live rows first, then by id', () => {
    const rows = [
      item({ id: 'c', status: 'stopped' }),
      item({ id: 'b', status: 'crashed' }),
      item({ id: 'a', status: 'running' }),
      item({ id: 'd', status: 'stopped' }),
    ]
    expect(sortStrategies(rows).map((r) => r.id)).toEqual(['a', 'b', 'c', 'd'])
  })

  it('does not mutate the input', () => {
    const rows = [item({ id: 'b', status: 'stopped' }), item({ id: 'a', status: 'running' })]
    sortStrategies(rows)
    expect(rows.map((r) => r.id)).toEqual(['b', 'a'])
  })

  it('keeps unknown statuses last instead of producing NaN order', () => {
    const rows = [
      item({ id: 'x', status: 'mystery' as StrategyStatus }),
      item({ id: 'b', status: 'stopped' }),
      item({ id: 'a', status: 'running' }),
    ]
    expect(sortStrategies(rows).map((r) => r.id)).toEqual(['a', 'b', 'x'])
  })
})

describe('summarize', () => {
  it('counts running, stopping and crashed separately', () => {
    expect(
      summarize([
        item({ status: 'running' }),
        item({ status: 'stopping' }),
        item({ status: 'crashed' }),
        item({ status: 'stopped' }),
      ]),
    ).toEqual({
      running: 1,
      stopping: 1,
      orphan: 0,
      stopped: 1,
      crashed: 1,
      alive: 2,
      total: 4,
    })
  })

  it('does not fold orphans into the alive bucket', () => {
    const s = summarize([item({ status: 'orphan' }), item({ status: 'running' })])
    expect(s.alive).toBe(1)
    expect(s.orphan).toBe(1)
  })
})

describe('strategyErrorText', () => {
  it('translates contract enums instead of showing them', () => {
    expect(strategyErrorText('strategy_already_running', '', '启动失败')).toBe(
      '该策略已有存活进程, 请先停止',
    )
    expect(strategyErrorText('dangerous_confirmation_required', '', '启动失败')).toContain(
      '二次确认',
    )
    expect(strategyErrorText('strategy_stopping', '', '启动失败')).toContain('正在停止')
  })

  it('keeps the exception text only for 500', () => {
    expect(
      strategyErrorText('strategy_operation_failed', 'permission denied', '启动失败'),
    ).toBe('启动失败: permission denied')
  })

  it('falls back to the caller text for unknown codes and network errors', () => {
    expect(strategyErrorText('', '', '无法连接到网关')).toBe('无法连接到网关')
    expect(strategyErrorText('weird_new_code', 'x', '启动失败')).toBe('启动失败')
  })
})

describe('logEmptyText', () => {
  it('distinguishes an empty log from a level filter that matched nothing', () => {
    expect(logEmptyText('', false)).toBe('暂无日志内容')
    expect(logEmptyText('ERROR', false)).toContain('ERROR')
    expect(logEmptyText('', true)).toBe('加载中…')
  })
})

describe('logSourceOptions', () => {
  it('offers the strategy log only when the file exists', () => {
    expect(logSourceOptions(item()).map((o) => o.value)).toEqual(['file', 'stdout'])
    expect(
      logSourceOptions(
        item({
          log_sources: {
            file: { path: null, exists: false, size: 0, mtime: null },
            stdout: { path: 'x', exists: true, size: 1, mtime: 1 },
          },
        }),
      ).map((o) => o.value),
    ).toEqual(['stdout'])
  })
})
