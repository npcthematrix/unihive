import { describe, expect, test } from 'vitest'
import { deriveCacheFreshness, deriveTrendCaption } from '@/views/monitor/cache'
import type { GatewayStatus } from '@/api/status'

function makeStatus(timestamp: number, mootdx2Enabled = true): GatewayStatus {
  return {
    timestamp,
    pid: 1,
    summary: {
      total: 1,
      online: 1,
      degraded: 0,
      offline: 0,
      configured: 0,
      disabled: 0,
    },
    upstreams: {
      mootdx2: {
        enabled: mootdx2Enabled,
        type: 'local',
        description: '',
        status: 'online',
        latency_ms: null,
        last_error: null,
      },
    },
    cache: { enabled: true, timestamp },
  } as unknown as GatewayStatus
}

const base = { autoRefresh: true, componentSampleAt: 1000 }

describe('deriveTrendCaption', () => {
  test('自动刷新开启: 写明窗口与采样间隔', () => {
    expect(deriveTrendCaption(true)).toMatch(/^近 .+ · 每 \d+s 采样$/)
  })

  test('自动刷新关闭: 不再声称按间隔采样', () => {
    expect(deriveTrendCaption(false)).toBe('自动刷新已关闭 · 仅手动刷新时采样')
  })
})

describe('deriveCacheFreshness', () => {
  test('刚更新: 都不冻结, 无提示', () => {
    const f = deriveCacheFreshness({ ...base, status: makeStatus(1000), nowSec: 1005 })
    expect(f.respFrozen).toBe(false)
    expect(f.l1Frozen).toBe(false)
    expect(f.staleNotice).toBeNull()
  })

  test('恰好等于阈值 (30s) 不算旧, 超过才算', () => {
    const at30 = deriveCacheFreshness({ ...base, status: makeStatus(1000), nowSec: 1030 })
    expect(at30.respFrozen).toBe(false)
    expect(at30.l1Frozen).toBe(false)
    const at31 = deriveCacheFreshness({ ...base, status: makeStatus(1000), nowSec: 1031 })
    expect(at31.respFrozen).toBe(true)
    expect(at31.l1Frozen).toBe(true)
  })

  test('两层同时超期: 提示按层列出秒数', () => {
    const f = deriveCacheFreshness({ ...base, status: makeStatus(1000), nowSec: 1031 })
    expect(f.staleNotice).toBe('响应缓存已 31 秒未更新 · MooTDX2 L1 已 31 秒未更新')
  })

  test('只有响应缓存变旧时只提示它', () => {
    const f = deriveCacheFreshness({
      ...base,
      componentSampleAt: 1025,
      status: makeStatus(1000),
      nowSec: 1031,
    })
    expect(f.respFrozen).toBe(true)
    expect(f.l1Frozen).toBe(false)
    expect(f.staleNotice).toBe('响应缓存已 31 秒未更新')
  })

  test('通道报错: 冻结, 但不重复给变旧提示 (错误条已说明)', () => {
    const f = deriveCacheFreshness({
      ...base,
      status: makeStatus(1000),
      nowSec: 1500,
      respLoadError: '刷新失败',
      l1LoadError: 'MooTDX2: 指标加载失败',
    })
    expect(f.respFrozen).toBe(true)
    expect(f.l1Frozen).toBe(true)
    expect(f.staleNotice).toBeNull()
  })

  test('L1 通道报错而响应缓存正常: 只冻结 L1', () => {
    const f = deriveCacheFreshness({
      ...base,
      status: makeStatus(1000),
      nowSec: 1005,
      l1LoadError: 'MooTDX2: 指标加载失败',
    })
    expect(f.respFrozen).toBe(false)
    expect(f.l1Frozen).toBe(true)
  })

  test('mootdx2 被停用: 采样时刻停滞不算 L1 变旧', () => {
    const f = deriveCacheFreshness({
      ...base,
      status: makeStatus(1000, false),
      nowSec: 5000,
    })
    expect(f.l1Frozen).toBe(false)
  })

  test('自动刷新关闭: 数据本来就不会自己更新, 不报变旧', () => {
    const f = deriveCacheFreshness({
      ...base,
      autoRefresh: false,
      status: makeStatus(1000),
      nowSec: 5000,
    })
    expect(f.respFrozen).toBe(false)
    expect(f.l1Frozen).toBe(false)
    expect(f.staleNotice).toBeNull()
  })

  test('从未采样 (componentSampleAt=0 / status 未加载): 不误报变旧', () => {
    const f = deriveCacheFreshness({
      autoRefresh: true,
      componentSampleAt: 0,
      status: null,
      nowSec: 5000,
    })
    expect(f.respFrozen).toBe(false)
    expect(f.l1Frozen).toBe(false)
    expect(f.staleNotice).toBeNull()
  })
})
