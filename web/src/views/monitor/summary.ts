import type { GatewayStatus } from '@/api/status'
import { isUsableUpstream } from '@/api/status'
import type { RuntimeStats } from '@/api/runtime'
import { STALE_THRESHOLD_SEC } from '@/constants/time'
import { formatUptime } from '@/utils/number'

/** 指标格所属分组: 视图按它拆成「上游健康」「运行态」两张网格。 */
export type SummaryGroup = 'health' | 'runtime'

export interface SummaryItem {
  label: string
  value: string
  group: SummaryGroup
  /** 数值单位后缀 (次 / 个), 渲染成小号次级灰字。 */
  unit?: string
  /** 状态语义: 视图只用色点 + 左侧色条表达, 文字保持正文色 (对比度)。 */
  tone?: 'good' | 'warn' | 'bad'
  dot?: boolean
  /** 值下方的次级说明 (如「启动于 …」「已冻结」)。 */
  note?: string
  /** 悬停补充 (如整体状态里具体是哪几个上游)。 */
  hint?: string
}

export interface SummaryOptions {
  /** /api/status 通道已失败或超期未更新: 上游健康两格是旧值, 不能再带判断色。 */
  statusFrozen?: boolean
}

/** 数据没拿到时的占位: 与「读到 0」区分开。 */
const UNKNOWN = '—'
const FROZEN_NOTE = '已冻结'

/** 缺字段 (null / undefined) 一律 '—', 不再用 `?? 0` 把「没读到」伪装成「0」。 */
function numOrUnknown(v: number | null | undefined): string {
  return v == null ? UNKNOWN : String(v)
}

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

/** ms 时间戳 → 「MM-DD HH:mm」(本地时区)。 */
export function formatStartedAt(ms: number): string {
  const d = new Date(ms)
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`
}

/** 由快照时刻 − 运行时长推出启动时刻; 数据不全或不合理时返回 undefined。 */
function startedNote(runtime: RuntimeStats): string | undefined {
  if (runtime.uptime_seconds == null || !runtime.timestamp) return undefined
  const startedSec = runtime.timestamp - runtime.uptime_seconds
  return startedSec > 0 ? `启动于 ${formatStartedAt(startedSec * 1000)}` : undefined
}

/**
 * /api/runtime 六格: PID / 运行时长 / 在途 / 近 1 分 / 近 5 分 / 工具数。
 * runtime 缺失或字段缺失一律 '—' (同屏出现 "0" 与 "—" 并存时用户无法区分
 * "无请求" 与 "未加载")。「在途请求」不再着色: active > 0 只是正常忙碌, 不是告警。
 */
function runtimeTiles(runtime: RuntimeStats | null): SummaryItem[] {
  const group: SummaryGroup = 'runtime'
  return [
    {
      label: '网关进程',
      group,
      value: runtime?.pid == null ? UNKNOWN : `PID ${runtime.pid}`,
      note: runtime ? startedNote(runtime) : undefined,
    },
    {
      label: '运行时长',
      group,
      value:
        runtime?.uptime_seconds == null ? UNKNOWN : formatUptime(runtime.uptime_seconds),
    },
    { label: '在途请求', group, value: numOrUnknown(runtime?.active_requests) },
    {
      label: '近 1 分钟调用',
      group,
      value: numOrUnknown(runtime?.calls_last_1m),
      unit: runtime?.calls_last_1m == null ? undefined : '次',
    },
    {
      label: '近 5 分钟调用',
      group,
      value: numOrUnknown(runtime?.calls_last_5m),
      unit: runtime?.calls_last_5m == null ? undefined : '次',
    },
    { label: 'MCP 工具', group, value: numOrUnknown(runtime?.tool_count) },
  ]
}

/** 「整体状态」悬停: 列出异常 / 降级 / 未知各是哪几个上游 (都健康时无)。 */
function problemHint(
  enabled: ReadonlyArray<readonly [string, { status: string }]>,
): string | undefined {
  const names = (s: string): string =>
    enabled
      .filter(([, u]) => u.status === s)
      .map(([name]) => name)
      .join(', ')
  const parts: string[] = []
  const offline = names('offline')
  const degraded = names('degraded')
  const unknown = names('unknown')
  if (offline) parts.push(`异常: ${offline}`)
  if (degraded) parts.push(`降级: ${degraded}`)
  if (unknown) parts.push(`未知: ${unknown}`)
  return parts.length ? parts.join(' ; ') : undefined
}

/**
 * 「网关进程」标签的全部指标 tile: 上游健康 (2, group=health) + 运行态 (6, group=runtime)。
 *
 * 口径 (2026-11 修正):
 * - **启用与否以 `enabled` 为准, 不信 `status === 'disabled'`**。「可用」判定统一
 *   走 isUsableUpstream (api/status.ts), 与「上游总览」标签同一口径 —— 后端
 *   get_upstream_status 对有运行时 client 的上游会用 client 状态桶覆盖 `status`
 *   (已禁用的上游照样可能带 online / offline)。
 * - 可用上游 = isUsableUpstream。已禁用不计入分子也**不计入分母**。
 * - 整体状态: offline → bad; degraded / unknown → warn; 全部被主动禁用 → warn;
 *   真配置了零个上游 → 中性说明。
 * - H1: `status === null` **不是健康**, 显示「未加载」中性。
 * - `opts.statusFrozen`: status 通道失败或超期未更新时, 两个健康格是旧值,
 *   去掉判断色并标注「已冻结」, 避免冻结的绿色「整体健康」与页头红色「刷新失败」打架。
 */
export function deriveGatewaySummary(
  status: GatewayStatus | null,
  runtime: RuntimeStats | null,
  opts: SummaryOptions = {},
): SummaryItem[] {
  const group: SummaryGroup = 'health'
  if (!status) {
    return [
      { label: '整体状态', group, value: '未加载', dot: true },
      { label: '可用上游', group, value: UNKNOWN, dot: true },
      ...runtimeTiles(runtime),
    ]
  }

  const entries = Object.entries(status.upstreams ?? {})
  const enabled = entries.filter(([, u]) => u.enabled)
  const disabled = entries.length - enabled.length
  const count = (s: string): number => enabled.filter(([, u]) => u.status === s).length
  const problem = count('offline')
  const degraded = count('degraded')
  const unknown = count('unknown')

  const usable = enabled.filter(([, u]) => isUsableUpstream(u)).length
  const enabledTotal = enabled.length

  let overallTone: SummaryItem['tone'] = 'good'
  let overallText = '整体健康'
  if (!entries.length) {
    overallTone = undefined
    overallText = '未配置上游'
  } else if (problem > 0) {
    overallTone = 'bad'
    overallText = `${problem} 个上游异常`
  } else if (degraded > 0) {
    overallTone = 'warn'
    overallText = `${degraded} 个上游降级`
  } else if (unknown > 0) {
    overallTone = 'warn'
    overallText = `${unknown} 个未知 (启动中)`
  } else if (usable === 0 && disabled > 0) {
    overallTone = 'warn'
    overallText = `全部 ${disabled} 个上游已禁用`
  }

  // M5: 满员才 good, 有缺口 warn, 全禁用 (分母 0) 用中性色。
  const usableTone: SummaryItem['tone'] =
    enabledTotal === 0 ? undefined : usable === enabledTotal ? 'good' : 'warn'

  const frozen = opts.statusFrozen === true
  return [
    {
      label: '整体状态',
      group,
      value: overallText,
      tone: frozen ? undefined : overallTone,
      dot: true,
      note: frozen ? FROZEN_NOTE : undefined,
      hint: problemHint(enabled),
    },
    {
      label: '可用上游',
      group,
      value: `${usable} / ${enabledTotal}`,
      tone: frozen ? undefined : usableTone,
      dot: true,
      note: frozen ? FROZEN_NOTE : undefined,
    },
    ...runtimeTiles(runtime),
  ]
}

export interface GatewayFreshnessInput {
  status: GatewayStatus | null
  runtime: RuntimeStats | null
  /** 当前时刻 (sec), 与 status/runtime.timestamp 同量纲。 */
  nowSec: number
  autoRefresh: boolean
  /** /api/status 通道的失败文案 (无则空)。 */
  statusError?: string | null
  /** /api/runtime 通道的失败文案 (无则空)。 */
  runtimeError?: string | null
}

export interface GatewayFreshness {
  statusAgeSec: number | null
  runtimeAgeSec: number | null
  statusFrozen: boolean
  runtimeFrozen: boolean
  /** 通道没报错、但数据超期未更新时的提示 (有报错由错误条说明, 此处为 null)。 */
  staleNotice: string | null
}

function ageOf(nowSec: number, tsSec: number | null | undefined): number | null {
  return tsSec ? Math.max(0, Math.round(nowSec - tsSec)) : null
}

/**
 * 数据新鲜度判定 (纯函数)。变旧只在「自动刷新开启」时才有意义: 关掉开关后数据
 * 本来就不会自己更新, 不该再报警。阈值与页头 last-refresh 共用 STALE_THRESHOLD_SEC。
 */
export function deriveGatewayFreshness(input: GatewayFreshnessInput): GatewayFreshness {
  const statusAgeSec = ageOf(input.nowSec, input.status?.timestamp)
  const runtimeAgeSec = ageOf(input.nowSec, input.runtime?.timestamp)
  const isOld = (age: number | null): boolean =>
    input.autoRefresh && age !== null && age > STALE_THRESHOLD_SEC

  const statusFrozen = Boolean(input.statusError) || isOld(statusAgeSec)
  const runtimeFrozen = Boolean(input.runtimeError) || isOld(runtimeAgeSec)

  const parts: string[] = []
  if (!input.statusError && isOld(statusAgeSec)) {
    parts.push(`上游健康已 ${statusAgeSec} 秒未更新`)
  }
  if (!input.runtimeError && isOld(runtimeAgeSec)) {
    parts.push(`运行态已 ${runtimeAgeSec} 秒未更新`)
  }
  return {
    statusAgeSec,
    runtimeAgeSec,
    statusFrozen,
    runtimeFrozen,
    staleNotice: parts.length ? parts.join(' · ') : null,
  }
}
