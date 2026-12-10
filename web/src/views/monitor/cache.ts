import type { GatewayStatus } from '@/api/status'
import {
  POLL_INTERVAL_SEC,
  STALE_THRESHOLD_SEC,
  TREND_WINDOW_SEC,
} from '@/constants/time'
import { deriveGatewayFreshness } from '@/views/monitor/summary'

/**
 * 趋势说明文案 (响应缓存卡 / L1 卡共用)。自动刷新关闭后不再按 POLL_INTERVAL 采样,
 * 此时仍写「每 10s 采样」与事实不符, 改为说明仅手动刷新时才会新增采样点。
 */
export function deriveTrendCaption(autoRefresh: boolean): string {
  if (!autoRefresh) return '自动刷新已关闭 · 仅手动刷新时采样'
  const minutes = Math.round(TREND_WINDOW_SEC / 60)
  const window = minutes >= 1 ? `近 ${minutes} 分钟` : `近 ${TREND_WINDOW_SEC} 秒`
  return `${window} · 每 ${POLL_INTERVAL_SEC}s 采样`
}

export interface CacheFreshnessInput {
  status: GatewayStatus | null
  /** 组件指标 (mootdx2 等) 最近一次成功采样的本地时刻 (sec); 0 = 从未。 */
  componentSampleAt: number
  /** 当前时刻 (sec)。 */
  nowSec: number
  autoRefresh: boolean
  /** /api/status 通道的失败文案 (无则空)。 */
  respLoadError?: string | null
  /** mootdx2 指标通道的失败文案 (无则空)。 */
  l1LoadError?: string | null
}

export interface CacheFreshness {
  /** 响应缓存数据是旧值 (通道失败或超期未更新): 速览条去判断色并标「已冻结」。 */
  respFrozen: boolean
  /** MooTDX2 L1 数据是旧值。 */
  l1Frozen: boolean
  /** 通道没报错、但数据超期未更新时的提示 (有报错由错误条说明, 此处不重复)。 */
  staleNotice: string | null
}

/**
 * 缓存标签页的数据新鲜度判定 (纯函数)。响应缓存复用 deriveGatewayFreshness 的
 * status 口径; L1 看组件指标采样时刻, 且 mootdx2 被停用时不判旧
 * (停用后不再采样, 时刻自然停滞, 不是故障)。
 */
export function deriveCacheFreshness(input: CacheFreshnessInput): CacheFreshness {
  const base = deriveGatewayFreshness({
    status: input.status,
    runtime: null,
    nowSec: input.nowSec,
    autoRefresh: input.autoRefresh,
    statusError: input.respLoadError,
  })
  const respFrozen = base.statusFrozen
  const respOld = respFrozen && !input.respLoadError

  const l1Enabled = input.status?.upstreams?.mootdx2?.enabled !== false
  const l1AgeSec = input.componentSampleAt
    ? Math.max(0, Math.round(input.nowSec - input.componentSampleAt))
    : null
  const l1Old =
    l1Enabled
    && input.autoRefresh
    && l1AgeSec !== null
    && l1AgeSec > STALE_THRESHOLD_SEC
  const l1Frozen = Boolean(input.l1LoadError) || l1Old
  const l1OldNoError = l1Old && !input.l1LoadError

  const parts: string[] = []
  if (respOld) parts.push(`响应缓存已 ${base.statusAgeSec} 秒未更新`)
  if (l1OldNoError) parts.push(`MooTDX2 L1 已 ${l1AgeSec} 秒未更新`)
  return {
    respFrozen,
    l1Frozen,
    staleNotice: parts.length ? parts.join(' · ') : null,
  }
}
