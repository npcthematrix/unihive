/**
 * CFQuant 目录面板的纯函数 (无 Vue 依赖, 便于 vitest 覆盖)。
 */
import type { CfquantCatalogEntry } from '@/api/cfquant'

export type CfquantBadgeKind = 'published' | 'hidden' | 'configured' | 'idle'

export interface CfquantBadge {
  kind: CfquantBadgeKind
  text: string
}

/** 行状态徽标: 发布态优先, 其次区分已下架/已配置未发布/未发布。 */
export function badgeFor(entry: CfquantCatalogEntry): CfquantBadge {
  if (entry.published) return { kind: 'published', text: '已发布' }
  if (entry.configured && entry.publish_mode === 'hidden') {
    return { kind: 'hidden', text: '已下架' }
  }
  if (entry.configured) return { kind: 'configured', text: '已配置未发布' }
  return { kind: 'idle', text: '未发布' }
}

/** 勾选集合的不可变增删。 */
export function toggleId(selected: Set<string>, id: string): Set<string> {
  const next = new Set(selected)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  return next
}

/** 当前可见条目是否已全部勾选 (决定按钮显示「全选」还是「取消全选」)。 */
export function allSelected(
  entries: CfquantCatalogEntry[],
  selected: Set<string>,
): boolean {
  return entries.length > 0 && entries.every((entry) => selected.has(entry.id))
}

/**
 * 全选/取消全选当前可见条目。
 *
 * 已全选时移除可见项, 否则并入可见项 —— 只增不减的旧实现会让「全选」
 * 点第二次没有任何反应, 与旁边的「清空」语义重叠。
 * 筛选范围之外的已选项保持不动, 避免一次筛选就丢掉前面的勾选。
 */
export function toggleAll(
  entries: CfquantCatalogEntry[],
  selected: Set<string>,
): Set<string> {
  const ids = entries.map((entry) => entry.id)
  const next = new Set(selected)
  if (allSelected(entries, selected)) ids.forEach((id) => next.delete(id))
  else ids.forEach((id) => next.add(id))
  return next
}

/** 选中项里尚未发布且当前可发布的部分 —— 批量发布的真实目标与按钮计数。 */
export function publishableSelection(
  entries: CfquantCatalogEntry[],
  selected: Set<string>,
): CfquantCatalogEntry[] {
  return entries.filter(
    (entry) => selected.has(entry.id) && !entry.published && entry.publishable,
  )
}

/** 选中的条目里是否含危险工具 (发布需二次确认)。 */
export function hasDangerousSelection(
  entries: CfquantCatalogEntry[],
  selected: Set<string>,
): boolean {
  return entries.some((entry) => selected.has(entry.id) && entry.dangerous)
}

/** 发布按钮可用性。 */
export function canPublish(opts: {
  editable: boolean
  writeBlocked: boolean
  publishableCount: number
  busy: boolean
}): boolean {
  return (
    opts.editable &&
    !opts.writeBlocked &&
    !opts.busy &&
    opts.publishableCount > 0
  )
}

export interface CfquantFilterOptions {
  /** 只看尚未发布的行 (已下架也算未发布)。 */
  onlyUnpublished?: boolean
  /** 只看当前 Key + 绑定下可发布的行。 */
  onlyUsable?: boolean
  /** 只看某个分组 (空字符串 = 全部分组)。 */
  group?: string
}

/** 关键字过滤: 工具名 / 方法 / 路径 / 分组 / 描述 / 参数名。 */
export function filterEntries(
  entries: CfquantCatalogEntry[],
  keyword: string,
  opts: CfquantFilterOptions = {},
): CfquantCatalogEntry[] {
  const q = keyword.trim().toLowerCase()
  return entries.filter((entry) => {
    if (opts.onlyUnpublished && entry.published) return false
    if (opts.onlyUsable && !entry.publishable) return false
    if (opts.group && entry.group !== opts.group) return false
    if (!q) return true
    return [
      entry.tool_name,
      entry.method,
      entry.path,
      entry.group,
      entry.description,
      ...entry.params.map((p) => p.name),
    ]
      .join(' ')
      .toLowerCase()
      .includes(q)
  })
}

/** 分组下拉的选项 (保持目录顺序, 去重)。 */
export function groupOptions(entries: CfquantCatalogEntry[]): string[] {
  const seen: string[] = []
  for (const entry of entries) {
    const group = entry.group || '其他'
    if (!seen.includes(group)) seen.push(group)
  }
  return seen
}

/** CFQuant 账户类型 → 中文名 (状态列只有 130px, 原始枚举会撑破单元格)。 */
const ACCOUNT_TYPE_LABEL: Record<string, string> = {
  STOCK: '股票',
  CREDIT: '信用',
  FUTURES: '期货',
  FUTURE_OPTION: '期货期权',
  STOCK_OPTION: '股票期权',
}

export function accountTypeLabel(accountType: string | null | undefined): string {
  if (!accountType) return ''
  return ACCOUNT_TYPE_LABEL[accountType] ?? accountType
}

/** 不可发布原因的短文案 (可发布时返回空串)。 */
export function blockedText(entry: CfquantCatalogEntry): string {
  switch (entry.blocked_reason) {
    case 'admin_scope':
      return '需管理员 Key'
    case 'trade_scope':
      return '需 trade 权限'
    case 'query_scope':
      return '需 query 权限'
    case 'account_type_mismatch': {
      const label = accountTypeLabel(entry.account_type)
      return label ? `需${label}账户` : '账户类型不符'
    }
    default:
      return ''
  }
}

/** 不可发布原因的完整解释 (行内 title / tooltip 用)。 */
export function blockedHint(entry: CfquantCatalogEntry): string {
  switch (entry.blocked_reason) {
    case 'admin_scope':
      return '该接口只允许管理员 Key 调用; CFQuant 文档明确禁止把管理员 Key 交给 AI 客户端。'
    case 'trade_scope':
      return '当前 API Key 没有交易权限。请在 CFQuant「系统设置 → API Key」勾选交易后重启网关, 或换一个含 trade 权限的 Key。'
    case 'query_scope':
      return '当前 API Key 没有查询权限, 无法调用该接口。'
    case 'account_type_mismatch': {
      const label = accountTypeLabel(entry.account_type)
      return `该接口需要${label || '其他'}类型的账户绑定, 当前上游绑定的账户类型不匹配。`
    }
    default:
      return ''
  }
}

/** 后端 publish 返回的 skipped.reason → 可读文案。 */
export function skippedText(reason: string): string {
  switch (reason) {
    case 'upstream_disabled':
      return '上游已禁用, 未注册到 /mcp'
    case 'dangerous_blocked':
      return '危险工具未确认, 未注册'
    case 'not_publishable':
      return '当前 Key / 账户下不可发布'
    default:
      return reason
  }
}

/** 参数单元格: 保留必填标记, 供模板分别着色 (必填红/可选灰)。 */
export function paramCells(
  entry: CfquantCatalogEntry,
): Array<{ name: string; required: boolean }> {
  return entry.params.map((p) => ({ name: p.name, required: p.required === true }))
}

/** 危险工具名列表 (确认弹窗展示用)。 */
export function dangerousNames(
  entries: CfquantCatalogEntry[],
  selected: Set<string>,
): string[] {
  return entries
    .filter((entry) => selected.has(entry.id) && entry.dangerous)
    .map((entry) => entry.tool_name)
}
