/**
 * 策略页纯函数 (无 Vue 依赖, vitest 直接覆盖)。
 *
 * 页面本身只做渲染与转发 —— 仓库的 vitest 挂不了 .vue, 所有可判断的
 * 逻辑都放在这里。
 */
import type { StrategyItem, StrategyStatus } from '@/api/strategies'

export interface StrategyBadge {
  kind: StrategyStatus | 'unknown'
  text: string
  type: 'success' | 'warning' | 'danger' | 'info' | 'primary'
}

/**
 * 状态 → 徽标。五种状态对应五种颜色, 不靠读文字区分。
 *
 * 后端状态是运行时字符串 (前端类型拦不住)。未识别状态必须单独标成「未知」,
 * 不能落进「已停止」—— 否则新增状态或拼写变化时, 活着的进程会被报成已停止,
 * 是 fail-open。
 */
export function statusBadge(status: StrategyStatus): StrategyBadge {
  switch (status) {
    case 'running':
      return { kind: status, text: '运行中', type: 'success' }
    case 'stopping':
      return { kind: status, text: '停止中', type: 'warning' }
    case 'crashed':
      return { kind: status, text: '异常退出', type: 'danger' }
    case 'orphan':
      // 跨网关存活的进程不属于当前网关实例, 用 warning 与「已停止」的灰色区分开。
      return { kind: status, text: '跨网关存活', type: 'warning' }
    case 'stopped':
      return { kind: status, text: '已停止', type: 'info' }
    default:
      return { kind: 'unknown', text: '未知状态', type: 'info' }
  }
}

/** 状态说明 (悬停提示)。 */
export function statusHint(status: StrategyStatus): string {
  switch (status) {
    case 'running':
      return '策略进程存活; 行情连接与信号状态请结合诊断和日志确认'
    case 'stopping':
      return '已发出停止请求, 等待策略执行 finally 收尾'
    case 'crashed':
      return '进程已退出且退出码非 0; 详情看进程输出'
    case 'orphan':
      return '网关重启前启动的策略进程仍存活，可查看日志、诊断及停止/重启；业务状态请结合诊断确认'
    case 'stopped':
      return '没有存活进程'
    default:
      return '无法识别的进程状态, 请刷新列表或查看网关日志'
  }
}

/** 运行时长: 12s / 3m 05s / 1h 02m。 */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return '—'
  }
  const total = Math.max(0, Math.floor(seconds))
  if (total < 60) return `${total}s`
  const minutes = Math.floor(total / 60)
  const secs = total % 60
  if (minutes < 60) {
    return secs ? `${minutes}m ${String(secs).padStart(2, '0')}s` : `${minutes}m`
  }
  const hours = Math.floor(minutes / 60)
  const mins = minutes % 60
  return mins ? `${hours}h ${String(mins).padStart(2, '0')}m` : `${hours}h`
}

/** epoch 秒 → MM-DD HH:mm:ss (本地时区)。 */
export function formatClock(epochSeconds: number | null | undefined): string {
  if (!epochSeconds || !Number.isFinite(epochSeconds)) return '—'
  const d = new Date(epochSeconds * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return (
    `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  )
}

/** 退出码展示: 0 → "0 (正常)", null → "—"。 */
export function formatExit(code: number | null | undefined): string {
  if (code === null || code === undefined) return '—'
  return code === 0 ? '0 (正常)' : String(code)
}

/**
 * 上次退出摘要。
 *
 * 强制结束的退出码是 taskkill 给的 1, 直接显示会被误读成策略崩了,
 * 所以这种情况只说"强制结束", 真实退出码放悬停提示里。
 */
export function exitSummary(item: StrategyItem): string {
  if (item.stop_forced && item.status === 'stopped') return '强制结束'
  return formatExit(item.exit_code)
}

/** 上次退出的悬停说明 (解释退出码从哪来)。 */
export function exitHint(item: StrategyItem): string {
  if (item.status === 'crashed') {
    return '进程自己退出, 退出码非 0; 详情看进程输出'
  }
  if (item.stop_forced) {
    return `优雅停止超时, 已 taskkill 强制结束 (退出码 ${item.exit_code ?? '—'})`
  }
  if (item.exit_code === null || item.exit_code === undefined) return '还没有退出记录'
  return item.exit_code === 0 ? '正常退出' : `退出码 ${item.exit_code}`
}

/** 只有已停止/异常退出的策略能启动; orphan 必须先停掉旧进程。 */
export function canStart(item: StrategyItem): boolean {
  return item.status === 'stopped' || item.status === 'crashed'
}

/** 运行中或 orphan 可停止; stopping 已在停, 不重复点。 */
export function canStop(item: StrategyItem): boolean {
  return item.status === 'running' || item.status === 'orphan'
}

/** 日志行级别 (格式: "2026-11-25 19:32:58 INFO ...")。 */
export function logLevelOf(line: string): string {
  for (const level of ['ERROR', 'WARNING', 'INFO', 'DEBUG']) {
    if (line.includes(` ${level} `)) return level
  }
  return ''
}

/**
 * 按级别过滤 (空 level = 不过滤)。
 *
 * 没有级别标记的行 (traceback 续行、print 输出) 继承上一条有级别的行:
 * 否则 ERROR 过滤会把异常堆栈整段丢掉, 只剩一行标题。第一条有级别的行
 * 之前的无级别行归属不明, 过滤时不显示。
 */
export function filterLogLines(lines: string[], level: string): string[] {
  if (!level) return lines
  let current = ''
  return lines.filter((line) => {
    const own = logLevelOf(line)
    if (own) current = own
    return current === level
  })
}

/** 关键字过滤: 名称 / 脚本文件名 / id。 */
export function filterStrategies(
  items: StrategyItem[],
  keyword: string,
): StrategyItem[] {
  const q = keyword.trim().toLowerCase()
  if (!q) return items
  return items.filter((item) =>
    [item.id, item.name, item.script, item.description]
      .join(' ')
      .toLowerCase()
      .includes(q),
  )
}

/** 状态筛选 (空 = 全部)。 */
export function filterByStatus(
  items: StrategyItem[],
  status: string,
): StrategyItem[] {
  if (!status) return items
  return items.filter((item) => item.status === status)
}

/**
 * 摘要桶 → 列表筛选 (空 = 全部)。
 *
 * 「存活」只算本网关持有的 running/stopping; orphan 是上个实例留下的进程,
 * 单独一桶 —— 混在一起会让「存活 N」看不出进程归属。
 */
export type StrategyBucket = 'all' | 'alive' | 'orphan' | 'stopped' | 'crashed'

export function filterByBucket(
  items: StrategyItem[],
  bucket: StrategyBucket,
): StrategyItem[] {
  if (bucket === 'all') return items
  if (bucket === 'alive') {
    return items.filter((item) => item.status === 'running' || item.status === 'stopping')
  }
  return items.filter((item) => item.status === bucket)
}

/** 脚本文件名 (表格副行; 完整路径放 title)。 */
export function scriptName(path: string): string {
  const parts = path.split(/[\\/]/)
  return parts[parts.length - 1] || path
}

/** 表格行排序: 运行中/停止中/跨网关存活在前, 其余按 id。 */
const STATUS_RANK: Record<StrategyStatus, number> = {
  running: 0,
  stopping: 1,
  orphan: 2,
  crashed: 3,
  stopped: 4,
}
/** 未知状态排在所有已知状态之后 (索引越界会得到 undefined, 比较器变 NaN)。 */
const UNKNOWN_RANK = 9

function statusRank(status: StrategyStatus): number {
  return (STATUS_RANK as Record<string, number | undefined>)[status] ?? UNKNOWN_RANK
}

export function sortStrategies(items: StrategyItem[]): StrategyItem[] {
  return [...items].sort((a, b) => {
    const diff = statusRank(a.status) - statusRank(b.status)
    return diff !== 0 ? diff : a.id.localeCompare(b.id)
  })
}

export interface StrategySummary {
  running: number
  stopping: number
  orphan: number
  stopped: number
  crashed: number
  /** 本网关持有的存活进程 (running + stopping), 不含跨网关存活的 orphan。 */
  alive: number
  total: number
}

/** 汇总: 各状态计数。停止中单独算, 不混进运行中; orphan 也不混进存活。 */
export function summarize(items: StrategyItem[]): StrategySummary {
  let running = 0
  let stopping = 0
  let orphan = 0
  let stopped = 0
  let crashed = 0
  for (const item of items) {
    if (item.status === 'running') running += 1
    else if (item.status === 'stopping') stopping += 1
    else if (item.status === 'orphan') orphan += 1
    else if (item.status === 'stopped') stopped += 1
    else if (item.status === 'crashed') crashed += 1
  }
  return {
    running,
    stopping,
    orphan,
    stopped,
    crashed,
    alive: running + stopping,
    total: items.length,
  }
}

/**
 * 操作失败的展示文案。
 *
 * 后端的 ``error`` 是契约枚举 (strategy_already_running 等), 直接显示会
 * 让用户看到英文标识符; 这里按枚举翻译, 只有 500 才带上原始 message 供排查。
 */
const STRATEGY_ERROR_TEXT: Record<string, string> = {
  strategy_not_found: '策略不在注册表里, 刷新后重试',
  strategy_already_running: '该策略已有存活进程, 请先停止',
  strategy_stopping: '该策略正在停止中, 请等它退出后再操作',
  strategy_not_running: '该策略当前没有运行',
  dangerous_confirmation_required: '危险策略需要二次确认后才能启动',
  gateway_not_ready: '网关尚未就绪, 请稍后重试',
  strategies_list_failed: '策略列表加载失败, 详情看网关日志',
  strategy_already_registered: '策略已登记，请刷新列表',
}

export function strategyErrorText(
  code: string,
  message: string,
  fallback: string,
): string {
  const mapped = STRATEGY_ERROR_TEXT[code]
  if (code === 'strategy_recovery_blocked') return message || '重启被阻止，请重新诊断'
  if (code === 'strategy_registration_invalid') return message || '登记信息无效，请检查后重试'
  if (mapped) return mapped
  if (code === 'strategy_operation_failed') {
    return message ? `${fallback}: ${message}` : fallback
  }
  return fallback
}

/** 日志面板空白时的提示 (区分"没有日志"和"被级别过滤掉")。 */
export function logEmptyText(level: string, loading: boolean): string {
  if (loading) return '加载中…'
  if (level) return `当前已读内容里没有 ${level} 级日志`
  return '暂无日志内容'
}

/** 日志面板可选的来源: 只有真实存在的文件才给 tab。 */
export function logSourceOptions(item: StrategyItem): Array<{
  value: 'file' | 'stdout'
  label: string
}> {
  const out: Array<{ value: 'file' | 'stdout'; label: string }> = []
  if (item.log_sources.file.exists) out.push({ value: 'file', label: '策略日志' })
  out.push({ value: 'stdout', label: '进程输出' })
  return out
}
