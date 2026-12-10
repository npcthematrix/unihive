/**
 * 上游总览表的纯逻辑 —— 从 UpstreamOverviewPanel.vue 抽出来以便测试。
 *
 * 本仓 vitest.config.ts 刻意不引 @vitejs/plugin-vue (插件版本不兼容), 所以
 * .vue 文件在 spec 里根本 import 不了; SFC 里的 <script setup> 逻辑没有测试
 * 通路。约定做法是把纯函数落到普通模块 (先例: views/monitor/summary.ts)。
 */
import { isUsableUpstream } from '@/api/status'
import type { UpstreamRow, UpstreamStatusValue } from '@/api/status'
import { upstreamDisplayName } from '@/constants/upstreams'

/** 展示用状态一律以 enabled 为准 (H3)。
 *
 * 后端 _do_probe 只对非 HTTP 类型回 'disabled', http / http_jsonrpc 分支不看
 * enabled, 照样探活并写 online/degraded/offline —— 配置里关掉的 HTTP 上游于是
 * 顶着绿色「在线」徽标, 而同屏汇总卡算它「已禁用」、过滤片又把它归进「异常」。
 */
export function rowStatus(row: Pick<UpstreamRow, 'enabled' | 'status'>): UpstreamStatusValue {
  return row.enabled ? row.status : 'disabled'
}

/** 状态列排序权重: 健康在前, 故障与未决在后。摘要卡顺序与此一致。 */
export const STATUS_ORDER: Record<string, number> = {
  online: 0,
  degraded: 1,
  configured: 2,
  offline: 3,
  disabled: 4,
  unknown: 5,
}

/** 6 态展示文案 —— 上游总览与并发面板共用, 避免两处各写一份后漂移。 */
export const STATUS_TEXT: Record<string, string> = {
  online: '在线',
  degraded: '降级',
  offline: '离线',
  configured: '就绪',
  disabled: '已禁用',
  unknown: '未知',
}

/**
 * 上游 type 的展示名 (T-B4)。
 *
 * 词汇与 views/config/upstreamEdit.ts 的 KNOWN_UPSTREAM_TYPES 对齐 —— 那里是
 * 后端 config_loader 接受的 type 全集, 配置页的 select 也用它。旧码这里只有
 * http/stdio/npx 三项, 而 stdio 根本不在后端词汇里 (死键), 真实在用的
 * mootdx2 / tdx_quant / omni / thsdk 全部落到兜底分支,
 * 于是「类型」列直接把 snake_case 原始 id 打在徽标里, 又长又撑破列宽。
 * 标签要短 (列宽 88px), 原始 id 由 tag 的 title 悬停取回。
 */
export const TYPE_TEXT: Record<string, string> = {
  http: 'HTTP',
  http_jsonrpc: 'JSON-RPC',
  mootdx2: 'MooTDX2',
  tdx_quant: 'TDX 量化',
  omni: 'OMNI 库',
  thsdk: 'THSDK',
  cfquant: 'CFQuant',
  python: 'Python',
  npx: 'NPX',
}

/** 类型标签文本; 未收录的 type 原样透出 (前向兼容后端新增 type)。 */
export function typeText(type: string): string {
  return TYPE_TEXT[type] || type || '-'
}

/**
 * 进程内组件的 type: 与网关同进程、无网络往返, 延迟列显示「本地」。
 * 按 type 判断而不是按上游 name —— 控制台里新增/改名的上游不会判错。
 */
export const IN_PROCESS_TYPES: ReadonlySet<string> = new Set([
  'mootdx2',
  'tdx_quant',
  'omni',
  'thsdk',
])

export function isInProcessType(type: string): boolean {
  return IN_PROCESS_TYPES.has(type)
}

// ---------------------------------------------------------------------------
// 过滤片 / 摘要卡 (同源: 都由 rows + rowStatus 派生)
// ---------------------------------------------------------------------------

export type UpstreamFilter = 'all' | 'healthy' | 'unhealthy' | 'disabled'

/** 正常 = 已启用且可用 (与「网关进程」标签同一口径 isUsableUpstream)。 */
export function isHealthyRow(row: UpstreamRow): boolean {
  return isUsableUpstream(row)
}

/** 异常 = 已启用但不可用 (降级 / 离线 / 未知)。主动禁用的上游不算异常。 */
export function isUnhealthyRow(row: UpstreamRow): boolean {
  return row.enabled && !isUsableUpstream(row)
}

export function filterUpstreamRows(rows: UpstreamRow[], filter: UpstreamFilter): UpstreamRow[] {
  switch (filter) {
    case 'healthy':
      return rows.filter(isHealthyRow)
    case 'unhealthy':
      return rows.filter(isUnhealthyRow)
    case 'disabled':
      return rows.filter((row) => !row.enabled)
    default:
      return rows
  }
}

export type UpstreamFilterCounts = Record<UpstreamFilter, number>

export function countUpstreamFilters(rows: UpstreamRow[]): UpstreamFilterCounts {
  return {
    all: rows.length,
    healthy: rows.filter(isHealthyRow).length,
    unhealthy: rows.filter(isUnhealthyRow).length,
    disabled: rows.filter((row) => !row.enabled).length,
  }
}

export interface SummaryCard {
  key: string
  label: string
  /** null = 尚未取到数据, 展示「—」; 取到后缺失的状态桶一律为 0。 */
  value: number | null
  /** 状态点类名后缀 (status-<dot>); 总数卡没有。 */
  dot: string | null
  hint?: string
}

/** 摘要卡里固定展示的状态, 顺序同 STATUS_ORDER (unknown 仅在 > 0 时追加)。 */
const SUMMARY_STATUS_KEYS = ['online', 'degraded', 'configured', 'offline', 'disabled'] as const

export function buildSummaryCards(rows: UpstreamRow[], everLoaded: boolean): SummaryCard[] {
  const counts: Record<string, number> = {}
  for (const row of rows) {
    const raw = rowStatus(row)
    // 后端状态桶动态累加, 出现未收录的桶时并入「未知」, 保证各卡之和 = 总数。
    const key = raw in STATUS_TEXT ? raw : 'unknown'
    counts[key] = (counts[key] ?? 0) + 1
  }
  const show = (n: number): number | null => (everLoaded ? n : null)
  const cards: SummaryCard[] = [
    { key: 'total', label: '上游总数', value: show(rows.length), dot: null },
  ]
  for (const key of SUMMARY_STATUS_KEYS) {
    cards.push({ key, label: STATUS_TEXT[key], value: show(counts[key] ?? 0), dot: key })
  }
  if ((counts.unknown ?? 0) > 0) {
    cards.push({
      key: 'unknown',
      label: STATUS_TEXT.unknown,
      value: counts.unknown,
      dot: 'unknown',
      hint: '状态未收敛 (多为启动中)',
    })
  }
  return cards
}

// ---------------------------------------------------------------------------
// 延迟列
// ---------------------------------------------------------------------------

export type LatencyKind = 'disabled' | 'local' | 'unprobed' | 'value'

/** 已禁用行不展示延迟 (HTTP 类禁用上游后端仍会探活, 数值没有意义)。 */
export function latencyKind(
  row: Pick<UpstreamRow, 'enabled' | 'type' | 'latency_ms'>,
): LatencyKind {
  if (!row.enabled) return 'disabled'
  if (isInProcessType(row.type)) return 'local'
  if (row.latency_ms === null || row.latency_ms === undefined) return 'unprobed'
  return 'value'
}

export type LatencyLevel = 'none' | 'good' | 'slow' | 'bad'

/** 0ms = 并非真实测量, 不着色。 */
export function latencyLevel(ms: number): LatencyLevel {
  if (ms === 0) return 'none'
  if (ms > 3000) return 'bad'
  if (ms > 1000) return 'slow'
  return 'good'
}

// ---------------------------------------------------------------------------
// 排序 / 空态
// ---------------------------------------------------------------------------

export type UpstreamSortKey = 'name' | 'status' | 'latency_ms'

/**
 * 表格排序。key 为 null = 复位到后端配置顺序 (T-M2)。
 *
 * T-L1: latency_ms 为 null 表示「未测量」(进程内组件无网络往返, 或该类型不发
 * 探测)。旧码把它折成 -1, 一是把「本地」与「未探测」两种语义混成一个数,
 * 二是 -1 比真实的 0ms 还小 → 升序时未测量的行排在最快的那条前面, 读者会以为
 * 它们延迟最低。未测量恒排末尾, 且不随排序方向翻转 (它不是数值, 不参与比较)。
 *
 * 名称列按「展示名」排序 (与读者看到的一致), 用 localeCompare 而不是 <。
 */
export function sortUpstreamRows(
  rows: UpstreamRow[],
  key: UpstreamSortKey | null,
  asc: boolean,
): UpstreamRow[] {
  if (!key) return rows
  const dir = asc ? 1 : -1
  return [...rows].sort((a, b) => {
    if (key === 'latency_ms') {
      if (a.latency_ms === null || b.latency_ms === null) {
        if (a.latency_ms === b.latency_ms) return 0
        return a.latency_ms === null ? 1 : -1
      }
      return (a.latency_ms - b.latency_ms) * dir
    }
    if (key === 'name') {
      return upstreamDisplayName(a.name).localeCompare(upstreamDisplayName(b.name), 'zh-CN') * dir
    }
    const va = STATUS_ORDER[rowStatus(a)] ?? 99
    const vb = STATUS_ORDER[rowStatus(b)] ?? 99
    if (va < vb) return -1 * dir
    if (va > vb) return 1 * dir
    return 0
  })
}

/**
 * 表格空态文案 (T-M1)。
 *
 * 旧码只有两态: 有行就是「暂无匹配的上游」, 没行就是「暂无上游数据 (状态未
 * 加载或未配置上游)」—— 把「正在加载」「加载失败」「真的一个上游都没配」压成
 * 同一句话, 读者无法判断该等、该重试、还是该去配置页加上游。
 */
export function upstreamEmptyText(input: {
  rowCount: number
  filteredCount: number
  loading: boolean
  everLoaded: boolean
}): string {
  const { rowCount, filteredCount, loading, everLoaded } = input
  if (rowCount && !filteredCount) return '暂无匹配的上游'
  if (loading) return '正在加载上游状态…'
  if (!everLoaded) return '尚未取到上游状态 (首次轮询在路上, 或刷新失败 — 见上方提示)'
  return '未配置任何上游'
}

// ---------------------------------------------------------------------------
// 快照时间
// ---------------------------------------------------------------------------

/** 手动刷新模式下, 快照超过该秒数视为过时, 提示条才出现。 */
export const OVERVIEW_STALE_AFTER_SEC = 300

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

/** 快照时刻: 当天只显示 HH:MM:SS, 跨天加 MM-DD (隔夜后看得出是哪天)。 */
export function formatSnapshotTime(fetchedAtSec: number, nowSec: number): string {
  const d = new Date(fetchedAtSec * 1000)
  const now = new Date(nowSec * 1000)
  const hms = `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`
  if (d.toDateString() === now.toDateString()) return hms
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${hms}`
}

/** 「N 分钟前」式的相对时间; 时钟回拨 (负值) 按「刚刚」处理。 */
export function snapshotAgeText(fetchedAtSec: number, nowSec: number): string {
  const age = Math.max(0, Math.floor(nowSec - fetchedAtSec))
  if (age < 10) return '刚刚'
  if (age < 60) return `${age} 秒前`
  if (age < 3600) return `${Math.floor(age / 60)} 分钟前`
  if (age < 86400) return `${Math.floor(age / 3600)} 小时前`
  return `${Math.floor(age / 86400)} 天前`
}

export function isSnapshotStale(
  fetchedAtSec: number,
  nowSec: number,
  staleAfterSec: number = OVERVIEW_STALE_AFTER_SEC,
): boolean {
  return nowSec - fetchedAtSec > staleAfterSec
}
