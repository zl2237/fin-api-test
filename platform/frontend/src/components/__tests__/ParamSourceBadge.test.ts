import { describe, it, expect, afterEach, vi } from 'vitest'
import { createApp, nextTick } from 'vue'
import { funcMeta } from '@/constants/funcRegistry'

// 这里断言的是「用户数据不会被当成 HTML」这条安全语义，不是耗时。首个用例要独自承担
// ParamSourceBadge 及其依赖图的冷启动转换与导入（空载约 2.4s），机器有其它负载时一过 5s
// 就被误判成失败（2026-12-08 复现：后台占着约半个 CPU 时 4/4 必超时）。整文件放宽到 2 分钟——
// 真卡死仍会在上限处失败，不是掩盖问题。与 DatasetManage.restore.test.ts 同一处理。
vi.setConfig({ testTimeout: 120_000, hookTimeout: 120_000 })

/**
 * ParamSourceBadge：四来源徽标的摘要用 v-html 渲染（性能考虑，保留了内联的 <b> / <span>）。
 * 这里从组件外部验证：任何来源里的用户数据都不会在挂载后的 DOM 里变成元素或事件属性
 * （2026-12-08 之前「函数」分支漏转义，入参值里的 <img onerror> 会在任何打开数据集页的人浏览器里执行）。
 */

const PAYLOAD = '<img src=x onerror=alert(1)>'

async function mountBadge(props: Record<string, unknown>) {
  const { default: ParamSourceBadge } = await import('../ParamSourceBadge.vue')
  const app = createApp(ParamSourceBadge as any, props)
  // Element Plus 组件用轻量替身：弹层只渲染触发器插槽（不展开编辑表单）
  app.component('el-popover', { template: '<div><slot name="reference" /></div>' })
  app.component('el-tag', { template: '<span class="el-tag"><slot /></span>' })
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm: any = app.mount(host)
  await nextTick()
  return { host, vm }
}

function expectNoInjectedNodesOrHandlers(host: HTMLElement) {
  expect(host.querySelectorAll('img, script, iframe, svg')).toHaveLength(0)
  for (const el of Array.from(host.querySelectorAll('*'))) {
    for (const attr of Array.from(el.attributes)) {
      expect(attr.name.startsWith('on')).toBe(false)
    }
  }
}

describe('ParamSourceBadge 摘要转义', () => {
  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('函数来源：入参值里的 HTML 以文本显示，不产生元素', async () => {
    const { host } = await mountBadge({
      modelValue: { source: 'func', func: 'concat', args: [{ name: 'a', kind: 'const', value: PAYLOAD }] },
    })
    const summary = host.querySelector('.psb-summary')!
    expect(summary.tagName).toBe('SPAN')
    expect(summary.textContent).toContain(PAYLOAD)
    expectNoInjectedNodesOrHandlers(host)
  })

  it('常量来源：值里的 HTML 以文本显示', async () => {
    const { host } = await mountBadge({ modelValue: { source: 'constant', value: PAYLOAD } })
    expect(host.querySelector('.psb-summary')!.textContent).toContain(PAYLOAD)
    expectNoInjectedNodesOrHandlers(host)
  })

  it('引用来源：节点中文名来自外部数据，同样只作文本', async () => {
    const { host } = await mountBadge({
      modelValue: { source: 'ref', node_id: 'n1', var_path: 'order_id' },
      refGroups: [{ label: 'g', items: [{ node_id: 'n1', node_label: PAYLOAD, var_path: 'order_id' }] }] as any,
    })
    expect(host.querySelector('.psb-summary')!.textContent).toContain(`${PAYLOAD}.order_id`)
    expectNoInjectedNodesOrHandlers(host)
  })

  it('摘要保留自身的排版标签（加粗 / 弱化标记 / 省略号）', async () => {
    const { host } = await mountBadge({ modelValue: { source: 'constant', value: 'x'.repeat(80) } })
    const summary = host.querySelector('.psb-summary')!
    expect(summary.querySelector('i')!.textContent).toBe('…')
    const { host: host2 } = await mountBadge({ modelValue: { source: 'func', func: 'md5', args: [] } })
    expect(host2.querySelector('.psb-summary b')!.textContent).toBe(funcMeta('md5')!.label)
    expect(host2.querySelector('.psb-summary .psb-dim')).toBeTruthy()
  })
})
