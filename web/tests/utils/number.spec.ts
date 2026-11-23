import { describe, expect, test } from 'vitest'
import { formatCount, formatSharePct } from '@/utils/number'

describe('formatCount', () => {
  test('六位以上加千分位', () => {
    expect(formatCount(1234567)).toBe('1,234,567')
    expect(formatCount(1000)).toBe('1,000')
  })

  test('小整数与 0 原样输出', () => {
    expect(formatCount(0)).toBe('0')
    expect(formatCount(42)).toBe('42')
  })

  test('null / undefined 落占位', () => {
    expect(formatCount(null)).toBe('—')
    expect(formatCount(undefined)).toBe('—')
  })
})

describe('formatSharePct', () => {
  test('极小但非零的占比不显示成 0.0%', () => {
    expect(formatSharePct(0.04)).toBe('<0.1%')
  })

  test('真正的零仍是 0.0%', () => {
    expect(formatSharePct(0)).toBe('0.0%')
  })

  test('常规值保留一位小数', () => {
    expect(formatSharePct(12.34)).toBe('12.3%')
    expect(formatSharePct(100)).toBe('100.0%')
  })

  test('0.05 及以上按四舍五入显示', () => {
    expect(formatSharePct(0.05)).toBe('0.1%')
  })
})
