import { computed, onScopeDispose, ref, watch, type Ref } from 'vue'
import { listStrategies, type StrategyItem } from '@/api/strategies'
import { errorMessage, isCanceledError } from '@/api/client'
import { POLL_INTERVAL_MS, STALE_THRESHOLD_SEC } from '@/constants/time'

/** 策略进程只读快照; 仅在当前标签可见时轮询, 与页头刷新开关同步。 */
export function useTqProcesses(active: Ref<boolean>, autoRefresh: Ref<boolean>, nowSec: Ref<number>) {
  const items = ref<StrategyItem[]>([])
  const registryErrors = ref<string[]>([])
  const loading = ref(false)
  const error = ref('')
  const sampledAt = ref<number | null>(null)
  const ageSec = computed(() => sampledAt.value === null ? 0 : Math.max(0, nowSec.value - sampledAt.value))
  const stale = computed(() => autoRefresh.value && sampledAt.value !== null && ageSec.value > STALE_THRESHOLD_SEC)
  const refreshLabel = computed(() => {
    if (error.value) return '刷新失败'
    if (sampledAt.value === null) return loading.value ? '加载中…' : '尚未加载'
    return ageSec.value < 2 ? '刚刚刷新' : `${ageSec.value}s 前刷新`
  })
  const controller = new AbortController()
  let disposed = false

  async function refresh(): Promise<void> {
    if (loading.value || disposed) return
    loading.value = true
    try {
      const data = await listStrategies(controller.signal)
      if (disposed) return
      items.value = data.strategies
      registryErrors.value = data.errors
      sampledAt.value = Math.floor(Date.now() / 1000)
      error.value = ''
    } catch (exc) {
      if (!disposed && !isCanceledError(exc)) error.value = errorMessage(exc, 'TQ 策略进程加载失败')
    } finally {
      if (!disposed) loading.value = false
    }
  }

  const visible = () => active.value && !document.hidden
  watch([active, autoRefresh], ([isActive, automatic], [wasActive, wasAutomatic]) => {
    if (visible() && (isActive && !wasActive || automatic && !wasAutomatic)) void refresh()
  })
  if (visible()) void refresh()
  const timer = setInterval(() => {
    if (visible() && autoRefresh.value) void refresh()
  }, POLL_INTERVAL_MS)
  function onVisibility(): void {
    if (visible() && autoRefresh.value) void refresh()
  }
  document.addEventListener('visibilitychange', onVisibility)
  onScopeDispose(() => {
    disposed = true
    controller.abort()
    clearInterval(timer)
    document.removeEventListener('visibilitychange', onVisibility)
  })

  return { items, registryErrors, loading, error, sampledAt, ageSec, stale, refreshLabel, refresh }
}
