import { describe, expect, it } from 'vitest'
import { buildParamSummary, escapeHtml } from '../paramSummary'
import type { ParamSpec } from '@/api'

/** 存储型 XSS 回归载荷：进入任何分支的用户文本都不能在渲染后的 DOM 里变成元素或事件属性 */
const PAYLOAD = '<img src=x onerror=alert(1)>'

function expectNoRawPayload(html: string): void {
  expect(html).not.toContain('<img')
  expect(html).toContain('&lt;img')
  // 按浏览器的方式解析摘要 HTML：不得出现被注入的元素，任何元素上都不得出现 on* 事件属性
  const doc = new DOMParser().parseFromString(`<div>${html}</div>`, 'text/html')
  expect(doc.querySelectorAll('img, script, iframe, svg').length).toBe(0)
  for (const el of Array.from(doc.querySelectorAll('*'))) {
    for (const attr of Array.from(el.attributes)) {
      expect(attr.name.startsWith('on')).toBe(false)
    }
  }
}

describe('escapeHtml', () => {
  it('转义五个 HTML 特殊字符', () => {
    expect(escapeHtml(`<a href="x" title='y'>&</a>`)).toBe('&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;')
  })
})

describe('buildParamSummary', () => {
  it('常量：标量原样显示，空值显示（空）', () => {
    expect(buildParamSummary({ source: 'constant', value: 'ABC' })).toBe('ABC')
    expect(buildParamSummary({ source: 'constant', value: 0 })).toBe('0')
    expect(buildParamSummary({ source: 'constant', value: '' })).toBe('<span class="psb-dim">（空）</span>')
    expect(buildParamSummary({ source: 'constant', value: null })).toBe('<span class="psb-dim">（空）</span>')
  })

  it('常量：容器经 containerText 文本化；文件字段带「文件」前缀', () => {
    const obj = { a: 1 }
    expect(buildParamSummary({ source: 'constant', value: obj }, { containerText: (v) => `json:${(v as { a: number }).a}` })).toBe('json:1')
    expect(buildParamSummary({ source: 'constant', value: [1, 2] })).toBe('[1,2]')
    expect(buildParamSummary({ source: 'constant', value: '42' }, { fileField: true })).toBe(
      '<span class="psb-dim">文件</span><b>#42</b>',
    )
  })

  it('常量：超长值截断并转义', () => {
    const html = buildParamSummary({ source: 'constant', value: 'x'.repeat(60) }, { max: 10 })
    expect(html).toBe('xxxxxxxxxx<i>…</i>')
  })

  it('引用：节点名取自 refLabels，查不到回退节点 id；包数组带标记', () => {
    const spec: ParamSpec = { source: 'ref', node_id: 'n1', var_path: 'order_id' }
    expect(buildParamSummary(spec, { refLabels: { n1: '创建订单' } })).toBe(
      '<b>创建订单<span class="psb-dim">.</span>order_id</b>',
    )
    expect(buildParamSummary({ ...spec, as_array: true })).toBe(
      '<b>n1<span class="psb-dim">.</span>order_id</b> <span class="psb-dim">[包数组]</span>',
    )
  })

  it('SQL：列名前带箭头，SQL 文本压成单行', () => {
    const html = buildParamSummary({ source: 'sql', sql: 'SELECT id\n  FROM t', column: 'id' })
    expect(html).toBe('<b>SQL</b> → id <span class="psb-dim">SELECT id FROM t</span>')
  })

  // ===== 转义：每个入口 =====
  it('函数：入参值里的 HTML 被转义（存储型 XSS 回归）', () => {
    const html = buildParamSummary({ source: 'func', func: 'concat', args: [{ name: 'a', kind: 'const', value: PAYLOAD }] })
    expectNoRawPayload(html)
    expect(html).toContain('a=&lt;img')
  })

  it('函数：未注册的函数名（用户数据）被转义', () => {
    const html = buildParamSummary({ source: 'func', func: PAYLOAD, args: [] })
    expectNoRawPayload(html)
  })

  it('函数：入参名被转义，引用型入参显示 ref', () => {
    const html = buildParamSummary({
      source: 'func',
      func: 'concat',
      args: [
        { name: PAYLOAD, kind: 'const', value: '1' },
        { name: 'b', kind: 'ref', node_id: 'n1', var_path: 'x' },
      ],
    })
    expectNoRawPayload(html)
    expect(html).toContain('b=ref')
  })

  it('常量、引用、SQL 三个入口同样不接受原样 HTML', () => {
    expectNoRawPayload(buildParamSummary({ source: 'constant', value: PAYLOAD }))
    expectNoRawPayload(
      buildParamSummary({ source: 'ref', node_id: PAYLOAD, var_path: PAYLOAD }, { refLabels: { [PAYLOAD]: PAYLOAD } }),
    )
    expectNoRawPayload(buildParamSummary({ source: 'sql', sql: PAYLOAD, column: PAYLOAD }))
  })
})
