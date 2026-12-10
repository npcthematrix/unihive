/**
 * CFQuant API 目录 → MCP 工具发布接口。
 *
 * 后端: GET /api/config/cfquant/catalog, POST /api/config/cfquant/publish
 * (见 src/unihive/utils/console_api.py)。
 */
import { http } from './client'

export interface CfquantCatalogParam {
  name: string
  type?: string
  required?: boolean
  description?: string
  placement?: 'query' | 'body'
}

/** CFQuant 受限 Key 的授权域: query / trade 可授权, admin 仅管理员 Key。 */
export type CfquantScope = 'query' | 'trade' | 'admin'

/** 不可发布原因, 与后端 core.cfquant_catalog.BLOCKED_* 一一对应。 */
export type CfquantBlockedReason =
  | 'admin_scope'
  | 'query_scope'
  | 'trade_scope'
  | 'account_type_mismatch'

export interface CfquantCatalogEntry {
  id: string
  tool_name: string
  method: string
  path: string
  description: string
  group: string
  scope: CfquantScope
  dangerous: boolean
  account_scoped: boolean
  /** 接口要求的账户类型; null = 与绑定类型无关。 */
  account_type: string | null
  payload_passthrough: boolean
  params: CfquantCatalogParam[]
  /** 目录条目是否已有对应工具实体行。 */
  configured: boolean
  /** 当前是否真正发布到 /mcp。 */
  published: boolean
  publish_mode: 'default' | 'hidden' | string | null
  /** 当前 Key 权限 + 绑定账户类型下能否发布。 */
  publishable: boolean
  blocked_reason: CfquantBlockedReason | null
}

export interface CfquantCatalogUpstream {
  name: string
  enabled: boolean
  connected: boolean
  account_bound: boolean
  account_type?: string | null
  /** true = 受限 Key; null = 管理员 Key 或探测失败。 */
  scoped_access?: boolean | null
  permissions?: string[] | null
}

export interface CfquantCatalogResponse {
  source: 'db' | 'yaml'
  revision?: number
  upstream?: CfquantCatalogUpstream
  entries: CfquantCatalogEntry[]
}

export interface CfquantSkipped {
  name: string
  reason: 'upstream_disabled' | 'dangerous_blocked' | 'not_publishable' | string
}

export interface CfquantPublishResult {
  changed: boolean
  revision: number
  published: string[]
  configured: string[]
  skipped: CfquantSkipped[]
  upstream_enabled: boolean
  dangerous_blocked: boolean
}

/** GET /api/config/cfquant/catalog — 目录 + 已配置/已发布状态。 */
export async function getCfquantCatalog(): Promise<CfquantCatalogResponse> {
  const { data } = await http.get<CfquantCatalogResponse>(
    '/api/config/cfquant/catalog',
  )
  return data
}

/**
 * POST /api/config/cfquant/publish — 创建/覆盖目录工具并热发布。
 *
 * 400 参数或危险项未确认 / 409 工具名冲突或 revision 过期 /
 * 422 lint 拒绝 / 503 yaml 模式。POST 不会被 client.ts 自动重试。
 */
export async function publishCfquantTools(
  ids: string[],
  opts: { confirmDangerous?: boolean; revision?: number } = {},
): Promise<CfquantPublishResult> {
  const body: Record<string, unknown> = { ids }
  if (opts.confirmDangerous) body.confirm_dangerous = true
  if (opts.revision !== undefined) body.revision = opts.revision
  const { data } = await http.post<CfquantPublishResult>(
    '/api/config/cfquant/publish',
    body,
  )
  return data
}
