/**
 * 本地 TDX 交易策略管理 → 后端 /api/strategies/*。
 *
 * 安全约定: 前端只能传策略 id, 脚本路径与解释器全部来自后端注册表
 * (config/strategies.yaml + scan_dirs), 这里不存在传任意路径的入口。
 */
import { http } from './client'

export type StrategyStatus =
  | 'running'
  | 'stopping'
  | 'stopped'
  | 'crashed'
  | 'orphan'

export interface StrategyLogSourceInfo {
  path: string | null
  exists: boolean
  size: number
  mtime: number | null
}

export interface StrategyItem {
  id: string
  name: string
  script: string
  description: string
  status: StrategyStatus
  pid: number | null
  started_at: number | null
  uptime_sec: number | null
  exit_code: number | null
  exited_at: number | null
  /** 上一次停止是优雅超时后的强杀 (退出码来自 taskkill, 不代表策略崩了)。 */
  stop_forced: boolean
  dangerous: boolean
  /** 是否在 strategies.yaml 里登记过; false = 纯扫描发现。 */
  registered: boolean
  log_file: string | null
  /** 策略目录里的参数编辑器; null = 该目录没有 config-editor.html。 */
  config_editor: string | null
  log_sources: { file: StrategyLogSourceInfo; stdout: StrategyLogSourceInfo }
  /** 与其它策略共用同一个日志文件 (TDXTKING/tking 的已知坑)。 */
  log_shared_with: string[]
  last_log_line: string
}

export interface StrategyListResponse {
  strategies: StrategyItem[]
  /** 注册表自身的错误 (scan_dirs 不存在 / YAML 写错), 不是策略运行错误。 */
  errors: string[]
  scan_dirs: string[]
  /** 优雅停止的等待上限 (秒), 来自 strategies.yaml, 页面据此写确认文案。 */
  stop_timeout_sec: number
}

export type StrategyLogSource = 'auto' | 'file' | 'stdout'

export interface StrategyRegistrationResult {
  id: string
  registered: true
  name: string
  script: string
  dangerous: boolean
}

export async function registerStrategy(
  id: string, options: { name: string },
): Promise<StrategyRegistrationResult> {
  const { data } = await http.post<StrategyRegistrationResult>(
    `/api/strategies/${encodeURIComponent(id)}/register`, options,
  )
  return data
}

export interface StrategyLogResponse {
  source: 'file' | 'stdout'
  path: string | null
  size: number
  /** 下次增量请求带上的字节偏移。 */
  offset: number
  lines: string[]
  truncated: boolean
  /** 文件头指纹; 下次增量请求带回, 后端据此识别"被截断后又长过旧 offset"。 */
  sig?: string
  /** 后端发现文件已被重写, 本次从头读起 — 前端应整体替换而不是追加。 */
  reset?: boolean
}

export interface StrategyActionResult {
  id: string
  status: string
  pid?: number
  /** 优雅停止超时, 走了强杀。 */
  forced?: boolean
  /** 强杀也没成功 —— 进程仍在跑, 后端保留了句柄。 */
  still_alive?: boolean
  diagnosis?: StrategyDiagnosis
}

export interface StrategyDiagnosis {
  id: string
  checked_at: number
  status: 'ok' | 'error' | 'unknown'
  process: { status: string; pid: number | null; state: StrategyStatus; message: string }
  terminal: {
    status: string
    processes: Array<{ name: string; pid: number }>
    port: number
    port_reachable: boolean
    error: string | null
    message: string
  }
  can_restart: boolean
  note: string
}

export async function diagnoseStrategy(id: string): Promise<StrategyDiagnosis> {
  const { data } = await http.get<StrategyDiagnosis>(
    `/api/strategies/${encodeURIComponent(id)}/diagnose`,
  )
  return data
}

export async function restartStrategy(
  id: string,
  opts: { confirmDangerous?: boolean; stopTimeoutSec?: number } = {},
): Promise<StrategyActionResult> {
  const { data } = await http.post<StrategyActionResult>(
    `/api/strategies/${encodeURIComponent(id)}/restart`,
    { confirm_dangerous: opts.confirmDangerous === true },
    { timeout: stopRequestTimeoutMs(opts.stopTimeoutSec) + 25000 },
  )
  return data
}

/** GET /api/strategies */
export async function listStrategies(signal?: AbortSignal): Promise<StrategyListResponse> {
  const { data } = await http.get<StrategyListResponse>('/api/strategies', { signal })
  return data
}

/**
 * POST /api/strategies/{id}/start
 *
 * 危险策略必须带 confirmDangerous: 后端没有确认会返回 400
 * dangerous_confirmation_required, 不会静默启动。
 */
export async function startStrategy(
  id: string,
  opts: { confirmDangerous?: boolean } = {},
): Promise<StrategyActionResult> {
  const body = opts.confirmDangerous ? { confirm_dangerous: true } : {}
  const { data } = await http.post<StrategyActionResult>(
    `/api/strategies/${encodeURIComponent(id)}/start`,
    body,
  )
  return data
}

/** 后端强杀后还会 wait 至多 5s, 再留 10s 余量给网络与线程调度。 */
const STOP_EXTRA_SEC = 15
const DEFAULT_STOP_TIMEOUT_SEC = 20

/** 停止请求的前端超时 (毫秒): 优雅等待上限 + 强杀收尾 + 余量, 必须大于后端最长耗时。 */
export function stopRequestTimeoutMs(stopTimeoutSec?: number): number {
  const base =
    stopTimeoutSec !== undefined && stopTimeoutSec > 0
      ? stopTimeoutSec
      : DEFAULT_STOP_TIMEOUT_SEC
  return (base + STOP_EXTRA_SEC) * 1000
}

/**
 * POST /api/strategies/{id}/stop — 优雅停止, 超时由后端强杀。
 *
 * 全局 axios 超时是 15s, 而后端最长要 stop_timeout_sec + 5s (默认约 25s);
 * 不单独放宽的话, 慢停止会在前端被截成"网关响应超时", 实际进程还在收尾。
 * POST 不走 GET 的自动重试, 不会重复发起停止。
 */
export async function stopStrategy(
  id: string,
  opts: { stopTimeoutSec?: number } = {},
): Promise<StrategyActionResult> {
  const { data } = await http.post<StrategyActionResult>(
    `/api/strategies/${encodeURIComponent(id)}/stop`,
    undefined,
    { timeout: stopRequestTimeoutMs(opts.stopTimeoutSec) },
  )
  return data
}

/**
 * GET /api/strategies/{id}/logs
 *
 * 带 offset 是增量模式: 只回 offset 之后的新字节, 供日志跟随使用;
 * 不带 offset 回最后 lines 行。
 */
export async function getStrategyLogs(
  id: string,
  opts: {
    source?: StrategyLogSource
    lines?: number
    level?: string
    offset?: number
    sig?: string
  } = {},
): Promise<StrategyLogResponse> {
  const params: Record<string, string | number> = {}
  if (opts.source) params.source = opts.source
  if (opts.lines !== undefined) params.lines = opts.lines
  if (opts.level) params.level = opts.level
  if (opts.offset !== undefined) params.offset = opts.offset
  if (opts.sig) params.sig = opts.sig
  const { data } = await http.get<StrategyLogResponse>(
    `/api/strategies/${encodeURIComponent(id)}/logs`,
    { params },
  )
  return data
}

/** 日志下载地址 (同源 cookie 鉴权, 直接给 <a download> 用)。 */
export function strategyLogDownloadUrl(
  id: string,
  source: StrategyLogSource = 'auto',
): string {
  return `/api/strategies/${encodeURIComponent(id)}/logs/download?source=${source}`
}

/** 策略配置编辑器地址 (同源 cookie 鉴权, 新标签页直接打开)。 */
export function strategyConfigEditorUrl(id: string): string {
  return `/api/strategies/${encodeURIComponent(id)}/config-editor`
}
