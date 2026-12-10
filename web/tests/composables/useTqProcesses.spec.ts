import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref, type EffectScope } from 'vue'
import { listStrategies, type StrategyListResponse } from '@/api/strategies'
import { useTqProcesses } from '@/composables/useTqProcesses'
import { POLL_INTERVAL_MS } from '@/constants/time'

vi.mock('@/api/strategies', () => ({ listStrategies: vi.fn() }))
vi.mock('@/api/client', () => ({
  errorMessage: (error: Error) => error.message,
  isCanceledError: (error: Error) => error.name === 'CanceledError',
}))
const api = vi.mocked(listStrategies)
const empty: StrategyListResponse = { strategies: [], errors: [], scan_dirs: [], stop_timeout_sec: 20 }
let scopes: EffectScope[] = []

function setup(isActive = true) {
  const active = ref(isActive)
  const auto = ref(true)
  const now = ref(Math.floor(Date.now() / 1000))
  const scope = effectScope()
  scopes.push(scope)
  const state = scope.run(() => useTqProcesses(active, auto, now))!
  return { active, auto, now, scope, ...state }
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-30T04:00:00Z'))
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  api.mockReset().mockResolvedValue(empty)
})
afterEach(() => {
  scopes.forEach(scope => scope.stop())
  scopes = []
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('TQ process snapshot', () => {
  it('loads on activation and stops polling while inactive', async () => {
    const state = setup(false)
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(api).not.toHaveBeenCalled()
    state.active.value = true
    await nextTick()
    await vi.advanceTimersByTimeAsync(0)
    expect(api).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(api).toHaveBeenCalledTimes(2)
    state.active.value = false
    await nextTick()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(api).toHaveBeenCalledTimes(2)
  })

  it('honors automatic refresh but allows manual refresh', async () => {
    const state = setup()
    await vi.advanceTimersByTimeAsync(0)
    state.auto.value = false
    await nextTick()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 2)
    expect(api).toHaveBeenCalledTimes(1)
    await state.refresh()
    expect(api).toHaveBeenCalledTimes(2)
    state.auto.value = true
    await nextTick()
    expect(api).toHaveBeenCalledTimes(3)
  })

  it('preserves the last successful snapshot on failure and recovers', async () => {
    api.mockResolvedValueOnce({ ...empty, errors: ['invalid scan dir'] })
    const state = setup()
    await vi.advanceTimersByTimeAsync(0)
    const at = state.sampledAt.value
    const previousItems = state.items.value
    api.mockRejectedValueOnce(new Error('connection failed'))
    await state.refresh()
    expect(state.error.value).toBe('connection failed')
    expect(state.refreshLabel.value).toBe('刷新失败')
    expect(state.items.value).toBe(previousItems)
    expect(state.sampledAt.value).toBe(at)
    expect(state.registryErrors.value).toEqual(['invalid scan dir'])
    await state.refresh()
    expect(state.error.value).toBe('')
    expect(state.registryErrors.value).toEqual([])
  })

  it('does not overlap requests and aborts on disposal', async () => {
    let resolve!: (data: StrategyListResponse) => void
    api.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const state = setup()
    await state.refresh()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(api).toHaveBeenCalledTimes(1)
    const signal = api.mock.calls[0]![0]!
    state.scope.stop()
    expect(signal.aborted).toBe(true)
    resolve(empty)
    await vi.advanceTimersByTimeAsync(0)
    expect(state.sampledAt.value).toBeNull()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('pauses in a hidden document and refreshes when visible again', async () => {
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    setup()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(api).not.toHaveBeenCalled()
    hidden.mockReturnValue(false)
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(0)
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('marks an old snapshot as stale while automatic refresh is enabled', async () => {
    const state = setup()
    await vi.advanceTimersByTimeAsync(0)
    state.now.value += 31
    expect(state.stale.value).toBe(true)
    state.auto.value = false
    expect(state.stale.value).toBe(false)
  })
})
