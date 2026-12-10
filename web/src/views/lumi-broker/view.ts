/**
 * LUMI BROKER 页面的纯展示逻辑。
 *
 * 抽出来是为了能被 vitest 直接覆盖 —— 状态文案、错误翻译这类东西一旦
 * 写错, 页面看上去"有反应", 但显示的是错的 (比如把超时说成失败)。
 */

export type BadgeType = 'success' | 'info' | 'warning' | 'danger'

export function statusBadge(value: string): { text: string; type: BadgeType } {
  switch (value) {
    case 'done':
      return { text: '完成', type: 'success' }
    case 'running':
      return { text: '处理中', type: 'warning' }
    case 'queued':
      return { text: '排队中', type: 'info' }
    case 'timeout':
      return { text: '超时', type: 'danger' }
    case 'error':
      return { text: '失败', type: 'danger' }
    default:
      return { text: value, type: 'info' }
  }
}

/** 秒级时间戳 → ``MM-DD HH:mm``。0/非法值返回空串。 */
export function formatTime(seconds: number): string {
  if (!seconds || !Number.isFinite(seconds)) return ''
  const d = new Date(seconds * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

const KNOWN_ERRORS: Record<string, string> = {
  lumi_not_running: '没有找到同花顺 LUMI 窗口，请先打开 LUMI 再试。',
  disabled: 'LUMI助手已在配置里关闭。',
  loopback_only: '该接口只允许本机访问。',
  job_not_found: '任务已不在内存里（网关可能重启过）。',
}

/**
 * 后端错误 → 可展示文案。
 *
 * ``error`` 是机器可读枚举, ``message`` 是后端给的中文兜底。已知枚举优先
 * 翻译, 未知枚举退回 message, 再退回调用方给的 fallback。
 */
export function resolveErrorText(code: string, message: string, fallback: string): string {
  return KNOWN_ERRORS[code] || message || fallback
}

/**
 * 给每个 `<table>` 套一层横向滚动容器。
 *
 * LUMI 的回答经常带十几列的表, 直接 `width:100%` 会把单元格压成竖排单字;
 * 套一层 `overflow-x:auto` 之后表格按内容撑开, 超出就在容器里横向滚。
 * marked 不会嵌套表格, 所以按开闭标签配对替换是安全的。
 */
export function wrapTables(html: string): string {
  if (!html.includes('<table')) return html
  return html
    .replace(/<table(\s[^>]*)?>/g, (tag) => `<div class="lb-table-wrap">${tag}`)
    .replace(/<\/table>/g, '</table></div>')
}
