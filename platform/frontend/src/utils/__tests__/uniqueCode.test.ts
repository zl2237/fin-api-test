import { describe, expect, it, vi } from 'vitest'

// MAX_COUNT（5 万）全量生成是重负载：满载 CI 上偶发超 5s 默认值（本地恒定几百 ms）。
// 断言防的是退化成 O(n²)（自有耗时断言），上限放宽只防 CI 抖动误伤。
vi.setConfig({ testTimeout: 60_000 })

import {
  AMBIGUOUS_CHARS, BUILTIN_CHARSETS, DEFAULT_RULE_FORM, MAX_COUNT,
  countIssuedInSpace, formatCodes, formatSpace, generateUniqueCodes, parseRuleForm,
  resolveCharset, sampleRule, spaceSize, validateRule,
} from '../uniqueCode'

/** mulberry32：确定性 PRNG，输出 [0, 2^32) 整数，替代 crypto 随机源 */
function seeded(seed: number) {
  let a = seed >>> 0
  return {
    random32: () => {
      a = (a + 0x6d2b79f5) >>> 0
      let t = a
      t = Math.imul(t ^ (t >>> 15), t | 1)
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
      return (t ^ (t >>> 14)) >>> 0
    },
  }
}

const ALNUM = BUILTIN_CHARSETS.digit + BUILTIN_CHARSETS.lower + BUILTIN_CHARSETS.upper

describe('resolveCharset', () => {
  it('单选数字', () => {
    expect(resolveCharset({ kinds: ['digit'] })).toEqual({ ok: true, charset: '0123456789' })
  })

  it('多种类按固定顺序拼接，与勾选先后无关', () => {
    const a = resolveCharset({ kinds: ['upper', 'digit'] })
    const b = resolveCharset({ kinds: ['digit', 'upper'] })
    expect(a).toEqual(b)
    expect(a).toEqual({ ok: true, charset: '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ' })
  })

  it('自定义与内置去重合并；空白视为分隔符', () => {
    const r = resolveCharset({ kinds: ['digit', 'custom'], custom: 'a 9 b\n' })
    expect(r).toEqual({ ok: true, charset: '0123456789ab' })
  })

  it('未勾选自定义时忽略自定义输入', () => {
    const r = resolveCharset({ kinds: ['digit'], custom: 'xyz' })
    expect(r).toEqual({ ok: true, charset: '0123456789' })
  })

  it('排除易混淆字符', () => {
    const r = resolveCharset({ kinds: ['digit', 'lower', 'upper'], noAmbiguous: true })
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(r.charset).toHaveLength(ALNUM.length - AMBIGUOUS_CHARS.length)
    for (const ch of AMBIGUOUS_CHARS) expect(r.charset).not.toContain(ch)
  })

  it('未选任何种类', () => {
    expect(resolveCharset({ kinds: [] }).ok).toBe(false)
  })

  it('勾选自定义但内容为空', () => {
    expect(resolveCharset({ kinds: ['custom'], custom: '   ' })).toEqual({ ok: false, reason: '自定义字符集不能为空' })
  })

  it('剔除易混淆后字符集为空', () => {
    expect(resolveCharset({ kinds: ['custom'], custom: '0O', noAmbiguous: true }).ok).toBe(false)
  })

  it('自定义含控制字符/增补平面字符', () => {
    expect(resolveCharset({ kinds: ['custom'], custom: 'a\u0001b' }).ok).toBe(false)
    expect(resolveCharset({ kinds: ['custom'], custom: 'a😀b' }).ok).toBe(false)
  })
})

describe('validateRule', () => {
  const valid = { charset: '0123456789', length: 8 }

  it('合法规则返回 null', () => {
    expect(validateRule(valid)).toBeNull()
    expect(validateRule({ ...valid, prefix: 'VIP-', suffix: '-END', groupSize: 4, groupSep: '.' })).toBeNull()
  })

  it('长度越界或非整数', () => {
    expect(validateRule({ ...valid, length: 0 })).toContain('长度')
    expect(validateRule({ ...valid, length: 65 })).toContain('长度')
    expect(validateRule({ ...valid, length: 1.5 })).toContain('长度')
    expect(validateRule({ ...valid, length: NaN })).toContain('长度')
    expect(validateRule({ ...valid, length: 1 })).toBeNull()
    expect(validateRule({ ...valid, length: 64 })).toBeNull()
  })

  it('前缀/后缀不能含空白、不可见字符或超长', () => {
    expect(validateRule({ ...valid, prefix: 'A B' })).toContain('前缀')
    expect(validateRule({ ...valid, suffix: '😀' })).toContain('后缀')
    expect(validateRule({ ...valid, prefix: 'x'.repeat(33) })).toContain('前缀')
  })

  it('分组：开启时分隔符必填；未开启时分隔符不参与校验', () => {
    expect(validateRule({ ...valid, groupSize: 4, groupSep: '' })).toContain('分组分隔符')
    expect(validateRule({ ...valid, groupSize: 4, groupSep: ' ' })).toContain('分组分隔符')
    expect(validateRule({ ...valid, groupSize: 1.5 })).toContain('分组位数')
    expect(validateRule({ ...valid, groupSize: 0, groupSep: '' })).toBeNull()
  })

  it('字符集为空或含非法字符', () => {
    expect(validateRule({ ...valid, charset: '' })).toBe('字符集不能为空')
    expect(validateRule({ ...valid, charset: 'a\tb' })).toBe('字符集不能包含空白或不可见字符')
  })
})

describe('generateUniqueCodes：批次内', () => {
  it('返回的码两两不同且符合规则形状', () => {
    const r = generateUniqueCodes({ charset: BUILTIN_CHARSETS.digit, length: 6 }, 5000, new Set(), seeded(1))
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(r.codes).toHaveLength(5000)
    expect(new Set(r.codes).size).toBe(5000)
    for (const c of r.codes) expect(c).toMatch(/^[0-9]{6}$/)
  })

  it('前缀/分组/后缀按规则拼装', () => {
    const r = generateUniqueCodes(
      { charset: 'ab', length: 5, prefix: 'X-', suffix: '-9', groupSize: 2, groupSep: '.' }, 20, new Set(), seeded(2),
    )
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(new Set(r.codes).size).toBe(20)
    for (const c of r.codes) expect(c).toMatch(/^X-[ab]{2}\.[ab]{2}\.[ab]-9$/)
  })

  it('分组位数不整除时末组不补位', () => {
    const r = generateUniqueCodes({ charset: 'ab', length: 5, groupSize: 2, groupSep: '-' }, 8, new Set(), seeded(3))
    expect(r.ok).toBe(true)
    if (!r.ok) return
    for (const c of r.codes) expect(c).toMatch(/^[ab]{2}-[ab]{2}-[ab]$/)
  })

  it('字符集含重复字符不影响结果（内部去重）', () => {
    // 3^4 = 81 种全取：结果恰好铺满整个码空间
    const r = generateUniqueCodes({ charset: 'abcabc', length: 4 }, 81, new Set(), seeded(4))
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(new Set(r.codes).size).toBe(81)
    for (const c of r.codes) expect(c).toMatch(/^[abc]{4}$/)
  })

  it('同一随机源可复现，不同随机源结果不同', () => {
    const rule = { charset: ALNUM, length: 12 }
    const a = generateUniqueCodes(rule, 50, new Set(), seeded(7))
    const b = generateUniqueCodes(rule, 50, new Set(), seeded(7))
    const c = generateUniqueCodes(rule, 50, new Set(), seeded(8))
    expect(a).toEqual(b)
    expect(a).not.toEqual(c)
  })

  it('随机源落在余数区的值被丢弃（无取模偏差）', () => {
    // K=3：limit = floor(2^32/3)*3 = 4294967295。首个随机数落在余数区应被丢弃，改取第二个
    const seq = [4294967295, 0]
    let i = 0
    const r = generateUniqueCodes({ charset: 'abc', length: 1 }, 1, new Set(), { random32: () => seq[i++] ?? 0 })
    expect(r).toEqual({ ok: true, codes: ['a'] })
    expect(i).toBe(2)
  })

  it('缺省随机源（crypto.getRandomValues）可用', () => {
    const r = generateUniqueCodes({ charset: '01', length: 12 }, 300)
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(new Set(r.codes).size).toBe(300)
    for (const c of r.codes) expect(c).toMatch(/^[01]{12}$/)
  })

  it('个数校验', () => {
    const rule = { charset: ALNUM, length: 8 }
    for (const bad of [0, -1, 1.5, NaN, MAX_COUNT + 1]) {
      expect(generateUniqueCodes(rule, bad).ok).toBe(false)
    }
    expect(generateUniqueCodes(rule, MAX_COUNT).ok).toBe(true)
  })

  it('规则非法时直接返回原因', () => {
    expect(generateUniqueCodes({ charset: '', length: 8 }, 10)).toEqual({ ok: false, reason: '字符集不能为空' })
  })

  it('不改动传入的已发码集合', () => {
    const issued = new Set(['000', '001'])
    generateUniqueCodes({ charset: '01', length: 3 }, 2, issued, seeded(9))
    expect([...issued]).toEqual(['000', '001'])
  })

  it('单次上限 5 万个可一次生成', () => {
    const t0 = Date.now()
    const r = generateUniqueCodes({ charset: ALNUM, length: 32 }, MAX_COUNT)
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(new Set(r.codes).size).toBe(MAX_COUNT)
    // 经验值百毫秒级；断言只防退化成 O(n²)
    expect(Date.now() - t0).toBeLessThan(5000)
  })
})

describe('generateUniqueCodes：跨批次', () => {
  const tiny = { charset: '01', length: 3 } // 8 种组合

  it('稠密小空间：结果恰好是未发码的补集', () => {
    const issued = new Set(['000', '001', '010', '011'])
    const r = generateUniqueCodes(tiny, 4, issued, seeded(1))
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect([...r.codes].sort()).toEqual(['100', '101', '110', '111'])
  })

  it('剩余不足时拒绝并给出占用读数', () => {
    const issued = new Set(['000', '001', '010', '011'])
    const r = generateUniqueCodes(tiny, 5, issued, seeded(1))
    expect(r.ok).toBe(false)
    if (r.ok) return
    expect(r.reason).toContain('码空间不足')
    expect(r.reason).toContain('共 8 种组合')
    expect(r.reason).toContain('已生成 4 个')
  })

  it('枚举抽取等概率无放回：同种子可复现，换种子顺序不同', () => {
    const rule = { charset: '01', length: 8 } // 256 种，全取
    const a = generateUniqueCodes(rule, 256, new Set(), seeded(11))
    const b = generateUniqueCodes(rule, 256, new Set(), seeded(11))
    const c = generateUniqueCodes(rule, 256, new Set(), seeded(12))
    expect(a).toEqual(b)
    if (!a.ok || !c.ok) throw new Error('生成失败')
    expect([...a.codes].sort()).toEqual([...c.codes].sort()) // 同一补集（此处为全集）
    expect(a.codes).not.toEqual(c.codes) // 但顺序被洗过
  })

  it('稀疏路径（拒绝采样）同样避开已发码', () => {
    const rule = { charset: BUILTIN_CHARSETS.digit, length: 6 } // 100 万种，占用率极低
    const issued = new Set(Array.from({ length: 100 }, (_, i) => String(i).padStart(6, '0')))
    const r = generateUniqueCodes(rule, 5000, issued, seeded(13))
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(new Set(r.codes).size).toBe(5000)
    for (const c of r.codes) expect(issued.has(c)).toBe(false)
  })

  it('25% 稠密阈值两侧（拒绝采样 / 全量枚举）结果都正确', () => {
    // 4^4 = 256 种，已发 50：再要 13 个占用率 24.6%（拒绝采样），要 14 个 25%（枚举）
    const rule = { charset: '0123', length: 4 }
    // 0–49 写成 4 位四进制：50 个确切不同的已发码
    const issued = new Set(Array.from({ length: 50 }, (_, i) => [3, 2, 1, 0].map((p) => (i >> (2 * p)) & 3).join('')))
    expect(issued.size).toBe(50)
    for (const count of [13, 14]) {
      const r = generateUniqueCodes(rule, count, issued, seeded(14))
      expect(r.ok).toBe(true)
      if (!r.ok) continue
      expect(new Set(r.codes).size).toBe(count)
      for (const c of r.codes) expect(issued.has(c)).toBe(false)
    }
  })

  it('其他形状的已发码不占用本规则的码空间', () => {
    // 账本是全局一本：别的长度/字符集/前缀的码不会与 2 位数字码撞车，不该被算作占用
    const rule = { charset: BUILTIN_CHARSETS.digit, length: 2 } // 100 种，全取
    const issued = new Set(['abc', '12345', '', '0000', ' VIP-0a '])
    const r = generateUniqueCodes(rule, 100, issued, seeded(15))
    expect(r.ok).toBe(true)
    if (!r.ok) return
    expect(new Set(r.codes).size).toBe(100)
  })

  it('超大码空间按 BigInt 精确判定（62^20 远超 Number 精度）', () => {
    const rule = { charset: ALNUM, length: 20 }
    const first = generateUniqueCodes(rule, 2000, new Set(), seeded(21))
    if (!first.ok) throw new Error('首批生成失败')
    const issued = new Set(first.codes)
    const second = generateUniqueCodes(rule, 5000, issued, seeded(22))
    expect(second.ok).toBe(true)
    if (!second.ok) return
    expect(new Set(second.codes).size).toBe(5000)
    for (const c of second.codes) {
      expect(c).toMatch(/^[0-9a-zA-Z]{20}$/)
      expect(issued.has(c)).toBe(false)
    }
  })

  it('连续多批合并后整体不重复（模拟账本累积）', () => {
    const rule = { charset: ALNUM, length: 8 }
    const ledger = new Set<string>()
    for (let batch = 0; batch < 5; batch++) {
      const r = generateUniqueCodes(rule, 1000, ledger, seeded(100 + batch))
      if (!r.ok) throw new Error(r.reason)
      for (const c of r.codes) ledger.add(c)
    }
    expect(ledger.size).toBe(5000)
  })

  it('随机源退化时不会卡死，超限后明确失败', () => {
    // 恒为 0 的随机源只能产出 '000000'：第二个码永远抽不到，应触发重抽上限
    const r = generateUniqueCodes({ charset: BUILTIN_CHARSETS.digit, length: 6 }, 2, new Set(), { random32: () => 0 })
    expect(r.ok).toBe(false)
    if (r.ok) return
    expect(r.reason).toContain('生成超时')
  })
})

describe('countIssuedInSpace', () => {
  it('只统计同形状的码', () => {
    const issued = ['00', '01', '10x', 'ab', '', '0', '010', 'f0']
    expect(countIssuedInSpace(issued, { charset: '01', length: 2 })).toBe(2)
  })

  it('带前缀/分组时按固定位置核对', () => {
    const rule = { charset: 'ab', length: 4, prefix: 'P', groupSize: 2, groupSep: '-' }
    expect(countIssuedInSpace(['Pab-ab'], rule)).toBe(1)
    // 分隔符位置不对 / 缺分隔符 / 前缀不对：都不属于本规则的码空间
    expect(countIssuedInSpace(['Pa-bab', 'Pabab', 'Xab-ab'], rule)).toBe(0)
  })

  it('规则非法返回 0', () => {
    expect(countIssuedInSpace(['00'], { charset: '', length: 2 })).toBe(0)
  })
})

describe('spaceSize / formatSpace', () => {
  it('超出 Number 精度的组合数依然精确', () => {
    expect(spaceSize(62, 8)).toBe(218340105584896n)
    expect(spaceSize(10, 20)).toBe(100000000000000000000n)
  })

  it('亿以内带千分位', () => {
    expect(formatSpace(8n)).toBe('8')
    expect(formatSpace(1000n)).toBe('1,000')
    expect(formatSpace(999999999n)).toBe('999,999,999')
  })

  it('超过亿位用科学计数法', () => {
    expect(formatSpace(10000000000n)).toBe('1.00×10^10')
    expect(formatSpace(spaceSize(62, 8))).toBe('2.18×10^14')
  })
})

describe('formatCodes', () => {
  it('四种输出格式', () => {
    const codes = ['a1', 'b2']
    expect(formatCodes(codes, 'newline')).toBe('a1\nb2')
    expect(formatCodes(codes, 'comma')).toBe('a1,b2')
    expect(formatCodes(codes, 'space')).toBe('a1 b2')
    expect(formatCodes(codes, 'json')).toBe('["a1","b2"]')
  })

  it('空结果', () => {
    expect(formatCodes([], 'newline')).toBe('')
    expect(formatCodes([], 'json')).toBe('[]')
  })
})

describe('sampleRule', () => {
  it('直观呈现前缀/分组/后缀', () => {
    expect(sampleRule({ charset: '0123456789', length: 8, prefix: 'A', groupSize: 4, groupSep: '-' })).toBe('A0123-5678')
  })

  it('字符集窄于长度时循环取字符', () => {
    expect(sampleRule({ charset: 'ab', length: 5 })).toBe('ababa')
  })

  it('规则非法返回空串', () => {
    expect(sampleRule({ charset: '', length: 5 })).toBe('')
  })
})

describe('parseRuleForm', () => {
  it('空值/垃圾值回落默认规则', () => {
    expect(parseRuleForm(null)).toEqual(DEFAULT_RULE_FORM)
    expect(parseRuleForm('x')).toEqual(DEFAULT_RULE_FORM)
    expect(parseRuleForm([])).toEqual(DEFAULT_RULE_FORM)
    expect(parseRuleForm({ kinds: 'abc', length: '8', count: -5, groupOn: 'yes' })).toEqual(DEFAULT_RULE_FORM)
  })

  it('返回新对象（改默认值不污染常量）', () => {
    const f = parseRuleForm(null)
    expect(f).not.toBe(DEFAULT_RULE_FORM)
    expect(f.kinds).not.toBe(DEFAULT_RULE_FORM.kinds)
  })

  it('保留合法取值', () => {
    const f = parseRuleForm({
      kinds: ['digit', 'upper'], length: 12, prefix: 'VIP-', groupOn: true, groupSize: 3, groupSep: '.',
      count: 500, dedupe: false, noAmbiguous: true, custom: '@#',
    })
    expect(f).toEqual({
      ...DEFAULT_RULE_FORM, kinds: ['digit', 'upper'], length: 12, prefix: 'VIP-', groupOn: true, groupSize: 3,
      groupSep: '.', count: 500, dedupe: false, noAmbiguous: true, custom: '@#',
    })
  })

  it('过滤未知种类并去重；越界数字回落默认', () => {
    const f = parseRuleForm({ kinds: ['digit', 'digit', 'emoji', 'lower'], length: 999, count: 0, groupSize: 2.5 })
    expect(f.kinds).toEqual(['digit', 'lower'])
    expect(f.length).toBe(DEFAULT_RULE_FORM.length)
    expect(f.count).toBe(DEFAULT_RULE_FORM.count)
    expect(f.groupSize).toBe(DEFAULT_RULE_FORM.groupSize)
  })

  it('空勾选是合法的持久化状态（页面据此提示补选）', () => {
    expect(parseRuleForm({ kinds: [] }).kinds).toEqual([])
  })
})
