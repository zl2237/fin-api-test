import { afterEach, describe, expect, it } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import ElementPlus from 'element-plus'
import EllipsisTip from '../EllipsisTip.vue'

/**
 * 可能被截断的单行文字：真被截断了才给悬浮提示。
 *
 * 线上反馈：数据集页左侧用例树里，名称被省略号截断了，悬浮却没有提示——
 * 此前的开关写的是「名称不超过 12 个字就不提示」，而侧栏只放得下 9 个汉字（窄屏 5 个）。
 */

let app: ReturnType<typeof createApp> | null = null

afterEach(() => {
  app?.unmount()
  app = null
})

/** 挂载；返回的 text 是父组件手里的文字，改它会触发组件更新 */
function mount(initial: string, extra: Record<string, unknown> = {}) {
  const text = ref(initial)
  const host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp({ setup: () => () => h(EllipsisTip, { text: text.value, class: 'side-name', ...extra }) })
  app.use(ElementPlus)
  const vm: any = app.mount(host)
  return { host, vm, text }
}

/** jsdom 不排版：直接告诉元素「内容多宽、能看见多宽」 */
function setWidths(host: HTMLElement, scrollWidth: number, clientWidth: number) {
  const span = host.querySelector('span.ellipsis-tip') as HTMLElement
  Object.defineProperty(span, 'scrollWidth', { value: scrollWidth, configurable: true })
  Object.defineProperty(span, 'clientWidth', { value: clientWidth, configurable: true })
}

/** 外壳组件的根是 EllipsisTip，EllipsisTip 的根是提示组件：读提示组件的 disabled / content */
function tooltip(vm: any): { disabled: boolean; content: string } {
  const props = vm.$.subTree.component.subTree.component.props
  return { disabled: props.disabled, content: props.content }
}

describe('EllipsisTip 被截断才提示', () => {
  it('文字放得下：不给提示', async () => {
    const { host, vm, text } = mount('提交订单')
    setWidths(host, 100, 100)
    text.value = '提交订单 '
    await nextTick()

    expect(host.querySelector('span.ellipsis-tip')?.textContent).toBe('提交订单 ')
    expect(tooltip(vm)).toEqual({ disabled: true, content: '提交订单 ' })
  })

  it('文字被截断：给完整内容的提示，哪怕字数不多', async () => {
    const { host, vm, text } = mount('保存订舱费用并登记台账')
    setWidths(host, 143, 69)                        // 11 个字在窄屏只放得下 5 个
    text.value = '保存订舱费用并登记台账 '
    await nextTick()

    expect(tooltip(vm)).toEqual({ disabled: false, content: '保存订舱费用并登记台账 ' })
  })

  it('文字变了重新量', async () => {
    const { host, vm, text } = mount('很长很长很长很长很长很长的一个用例名称')
    setWidths(host, 300, 100)
    text.value = '很长很长很长很长很长很长的一个用例名称 '
    await nextTick()
    expect(tooltip(vm).disabled).toBe(false)

    setWidths(host, 13, 100)                         // 换成一个字
    text.value = '短'
    await nextTick()
    expect(tooltip(vm).disabled).toBe(true)
  })

  it('窗口变窄、侧栏收起时重量', async () => {
    let onResize: (() => void) | undefined
    const original = (global as any).ResizeObserver
    ;(global as any).ResizeObserver = class {
      constructor(callback: () => void) { onResize = callback }
      observe() {}
      disconnect() {}
    }
    try {
      const { host, vm } = mount('提交订单')
      expect(tooltip(vm).disabled).toBe(true)

      setWidths(host, 80, 40)                      // 侧栏收窄了，同样几个字放不下了
      onResize!()
      await nextTick()

      expect(tooltip(vm).disabled).toBe(false)
    } finally {
      ;(global as any).ResizeObserver = original
    }
  })

  it('传进来的 class 落在文字元素上（侧栏靠它占满剩余宽度）', () => {
    const { host } = mount('提单用例')

    expect(host.querySelector('span.ellipsis-tip')?.classList.contains('side-name')).toBe(true)
    expect(host.children).toHaveLength(1)           // 提示组件自己不渲染外壳，文字元素就是唯一的根
  })
})
