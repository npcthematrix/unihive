import { describe, expect, it } from 'vitest'
import { formatTime, resolveErrorText, statusBadge, wrapTables } from '@/views/lumi-broker/view'

describe('LUMI助手 状态徽标', () => {
  it('五种状态各有独立文案与色调', () => {
    expect(statusBadge('done')).toEqual({ text: '完成', type: 'success' })
    expect(statusBadge('running')).toEqual({ text: '处理中', type: 'warning' })
    expect(statusBadge('queued')).toEqual({ text: '排队中', type: 'info' })
    expect(statusBadge('timeout')).toEqual({ text: '超时', type: 'danger' })
    expect(statusBadge('error')).toEqual({ text: '失败', type: 'danger' })
  })

  it('超时不能被显示成失败 (两者颜色相同但文案必须可区分)', () => {
    expect(statusBadge('timeout').text).not.toBe(statusBadge('error').text)
  })

  it('未知状态原样透出, 不吞成"完成"', () => {
    expect(statusBadge('weird').text).toBe('weird')
  })
})

describe('formatTime', () => {
  it('0 / 非法值返回空串, 不显示 1970', () => {
    expect(formatTime(0)).toBe('')
    expect(formatTime(Number.NaN)).toBe('')
  })

  it('格式固定为 MM-DD HH:mm', () => {
    expect(formatTime(1795683611)).toMatch(/^\d{2}-\d{2} \d{2}:\d{2}$/)
  })
})

describe('resolveErrorText', () => {
  it('已知枚举翻译成中文提示', () => {
    expect(resolveErrorText('lumi_not_running', '', 'x')).toContain('LUMI')
    expect(resolveErrorText('disabled', '', 'x')).toContain('关闭')
    expect(resolveErrorText('loopback_only', '', 'x')).toContain('本机')
  })

  it('未知枚举退回后端 message', () => {
    expect(resolveErrorText('something_new', '后端说明', 'fallback')).toBe('后端说明')
  })

  it('都没有时用调用方兜底', () => {
    expect(resolveErrorText('', '', '网络错误')).toBe('网络错误')
  })
})

describe('wrapTables', () => {
  it('没有表格时原样返回 (不引入多余的包裹层)', () => {
    const html = '<p>普通段落</p>'
    expect(wrapTables(html)).toBe(html)
  })

  it('给表格套上横向滚动容器', () => {
    const out = wrapTables('<table><tr><td>1</td></tr></table>')
    expect(out).toBe(
      '<div class="lb-table-wrap"><table><tr><td>1</td></tr></table></div>',
    )
  })

  it('带属性的 table 开标签不被破坏', () => {
    const out = wrapTables('<table class="x"><tr><td>1</td></tr></table>')
    expect(out).toContain('<div class="lb-table-wrap"><table class="x">')
    expect(out.endsWith('</table></div>')).toBe(true)
  })

  it('多张表格各自独立包裹, 不交叉嵌套', () => {
    const out = wrapTables(
      '<table><tr><td>a</td></tr></table><p>间隔</p><table><tr><td>b</td></tr></table>',
    )
    expect(out.match(/lb-table-wrap/g)).toHaveLength(2)
    expect(out).toBe(
      '<div class="lb-table-wrap"><table><tr><td>a</td></tr></table></div>' +
        '<p>间隔</p>' +
        '<div class="lb-table-wrap"><table><tr><td>b</td></tr></table></div>',
    )
  })

  it('表格前后的正文位置不变', () => {
    const out = wrapTables('<p>前</p><table><tr><td>1</td></tr></table><p>后</p>')
    expect(out.startsWith('<p>前</p>')).toBe(true)
    expect(out.endsWith('<p>后</p>')).toBe(true)
  })
})
