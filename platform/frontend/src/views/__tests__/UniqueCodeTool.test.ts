import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest'
import { createApp, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { ElMessage } from 'element-plus'

/**
 * 不重复码生成页：页面装配层的回归（规则表单 ↔ 生成内核 ↔ 本地账本）。
 * 内核与账本各自的算法细节见 utils/__tests__/uniqueCode*.test.ts，这里不重复。
 */

// 真实挂载 + Element Plus 在满载的 CI 跑步机上（同 DatasetManage.transfer.test.ts）：
// 5s 默认超时随机打挂任意一个用例（先「默认规则」后「输出格式切换」，轮着挂）。
// 断言的是行为而非耗时，整文件放宽——真卡死仍会在上限处失败。
vi.setConfig({ testTimeout: 120_000, hookTimeout: 120_000 })

const LEDGER_KEY = 'toolbox:unique-code:issued'
const RULE_KEY = 'toolbox:unique-code:rule'

// Node 22+ 实验性 localStorage 覆盖了 jsdom 实现（undefined），用内存版替换
const memStore = new Map<string, string>()

async function flushAsync() {
  for (let i = 0; i < 8; i++) await new Promise((r) => setTimeout(r, 0))
}

/** 轮询等待条件成立：ElMessageBox 这类异步链路在慢环境下多于固定拍的宏任务 */
async function waitFor(cond: () => boolean, ms = 3000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

async function mountTool() {
  const { default: UniqueCodeTool } = await import('../tools/UniqueCodeTool.vue')
  const ElementPlus = (await import('element-plus')).default
  // ToolPage 的返回链接是 router-link：给个空壳路由即可
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  const app = createApp(UniqueCodeTool as any)
  app.use(ElementPlus)
  app.use(router)
  const div = document.createElement('div')
  document.body.appendChild(div)
  const vm: any = app.mount(div)
  await nextTick()
  return { vm, div }
}

function button(div: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...div.querySelectorAll<HTMLButtonElement>('.el-button')].find((b) => b.textContent?.trim() === text)
}

/** 当前结果区的码（一行一个） */
function lines(div: HTMLElement): string[] {
  return (div.querySelector('.mono-pre')?.textContent ?? '').split('\n').filter(Boolean)
}

async function clickGenerate(div: HTMLElement) {
  button(div, '生成')!.click()
  await flushAsync()
}

/** 点真实确认弹窗（ElMessageBox 挂在 body 上）里的按钮，不走 mock */
async function clickMessageBox(text: string) {
  await waitFor(() => !!document.body.querySelector('.el-message-box'))
  const btn = [...document.body.querySelectorAll<HTMLButtonElement>('.el-message-box__btns .el-button')]
    .find((b) => b.textContent?.trim() === text)
  if (!btn) throw new Error(`确认弹窗里没有「${text}」按钮`)
  btn.click()
  await flushAsync()
}

/** 直接改表单（setup 顶层绑定），省去逐个控件模拟输入 */
async function setForm(vm: any, patch: Record<string, unknown>) {
  Object.assign(vm.$.setupState.form, patch)
  await nextTick()
}

beforeEach(() => {
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => memStore.get(k) ?? null,
    setItem: (k: string, v: string) => void memStore.set(k, String(v)),
    removeItem: (k: string) => void memStore.delete(k),
    clear: () => memStore.clear(),
  })
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  memStore.clear()
})

afterEach(() => {
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('UniqueCodeTool 生成', () => {
  it('默认规则：点「生成」得到 10 个互不相同的 8 位码', async () => {
    const { div } = await mountTool()
    await clickGenerate(div)
    const out = lines(div)
    expect(out).toHaveLength(10)
    expect(new Set(out).size).toBe(10)
    for (const c of out) expect(c).toMatch(/^[0-9a-zA-Z]{8}$/)
    expect(div.querySelector('.out-head')?.textContent).toContain('共 10 个')
  })

  it('规则读数随输入变化：示例码呈现前缀/分组/后缀的拼装效果', async () => {
    const { vm, div } = await mountTool()
    const readout = () => div.querySelector('.readout')?.textContent ?? ''
    expect(readout()).toContain('字符集 62 个')
    expect(readout()).toContain('62^8')
    await setForm(vm, { prefix: 'VIP-', suffix: '-CN', groupOn: true, groupSize: 4 })
    // 示例码的随机位在字符集里均匀跨步取字符：0 7 f n v C K S
    expect(readout()).toContain('VIP-07fn-vCKS-CN')
  })

  it('自定义规则：前缀/长度/排除易混淆字符作用到生成结果', async () => {
    const { vm, div } = await mountTool()
    await setForm(vm, { kinds: ['digit', 'upper'], noAmbiguous: true, length: 12, prefix: 'VIP-' })
    await clickGenerate(div)
    const out = lines(div)
    expect(out).toHaveLength(10)
    for (const c of out) {
      expect(c).toMatch(/^VIP-[0-9A-Z]{12}$/)
      for (const ch of '0O1I') expect(c.slice(4)).not.toContain(ch)
    }
  })

  it('输出格式切换后，结果区展示的就是待复制内容', async () => {
    const { vm, div } = await mountTool()
    await setForm(vm, { count: 3 })
    await clickGenerate(div)
    vm.$.setupState.outFormat = 'json'
    await nextTick()
    expect(div.querySelector('.mono-pre')?.textContent).toMatch(/^\["[0-9a-zA-Z]{8}","[0-9a-zA-Z]{8}","[0-9a-zA-Z]{8}"\]$/)
  })

  it('规则非法：生成按钮禁用并就地提示原因，不再展示读数', async () => {
    const { vm, div } = await mountTool()
    await setForm(vm, { kinds: [] })
    expect(button(div, '生成')?.disabled).toBe(true)
    expect(div.querySelector('.el-alert--error')?.textContent).toContain('请至少选择一种字符种类')
    expect(div.querySelector('.readout')).toBeNull()
    await setForm(vm, { kinds: ['custom'] })
    expect(div.querySelector('.el-alert--error')?.textContent).toContain('自定义字符集不能为空')
    await setForm(vm, { custom: 'XYZ' })
    expect(button(div, '生成')?.disabled).toBe(false)
    await clickGenerate(div)
    for (const c of lines(div)) expect(c).toMatch(/^[XYZ]{8}$/)
  })

  it('小码空间：占用读数随生成累加；写满后再生成报原因且结果不被清空', async () => {
    const { vm, div } = await mountTool()
    await setForm(vm, { kinds: ['digit'], length: 2, count: 100 })
    expect(div.querySelector('.readout')?.textContent).toContain('10^2 = 100')
    await clickGenerate(div)
    const full = lines(div)
    expect(new Set(full).size).toBe(100)
    expect(div.querySelector('.readout')?.textContent).toContain('本规则已生成 100 个')

    const error = vi.spyOn(ElMessage, 'error').mockImplementation(() => ({}) as any)
    await clickGenerate(div)
    expect(error).toHaveBeenCalledTimes(1)
    expect(error.mock.calls[0][0]).toContain('码空间不足')
    // 上一次的结果原样保留
    expect(lines(div)).toEqual(full)
  })
})

describe('UniqueCodeTool 跨批次去重', () => {
  it('连续两批合并后无重复，账本落盘并显示已记录个数', async () => {
    const { vm, div } = await mountTool()
    await clickGenerate(div)
    const first = lines(div)
    await setForm(vm, { count: 20 })
    await clickGenerate(div)
    const second = lines(div)
    expect(second).toHaveLength(20)
    expect(new Set([...first, ...second]).size).toBe(first.length + second.length)
    expect(memStore.get(LEDGER_KEY)?.split('\n')).toHaveLength(30)
    expect(div.textContent).toContain('已记录 30 个')
  })

  it('重新打开页面：账本仍在，新批次避开历史码', async () => {
    const a = await mountTool()
    await clickGenerate(a.div)
    const first = lines(a.div)
    const b = await mountTool()
    await clickGenerate(b.div)
    const second = lines(b.div)
    const overlap = second.filter((c) => first.includes(c))
    // 62^8 空间下随机碰撞本就罕见，这里验证的是账本确实被带入（重叠为 0 且已记录 20）
    expect(overlap).toEqual([])
    expect(b.div.textContent).toContain('已记录 20 个')
  })

  it('关闭跨批次去重：不读不写账本，也不显示已记录读数', async () => {
    memStore.set(LEDGER_KEY, 'abc\n')
    const { vm, div } = await mountTool()
    await setForm(vm, { dedupe: false })
    expect(div.textContent).not.toContain('已记录')
    await clickGenerate(div)
    expect(lines(div)).toHaveLength(10)
    expect(memStore.get(LEDGER_KEY)).toBe('abc\n')
  })

  it('清空记录：确认后账本清空、读数归零', async () => {
    const { div } = await mountTool()
    await clickGenerate(div)
    expect(div.textContent).toContain('已记录 10 个')
    button(div, '清空记录')!.click()
    await clickMessageBox('清空')
    await waitFor(() => !memStore.has(LEDGER_KEY))
    await waitFor(() => !div.textContent?.includes('已记录'))
  })

  it('清空记录：取消则账本保持不变', async () => {
    const { div } = await mountTool()
    await clickGenerate(div)
    button(div, '清空记录')!.click()
    await clickMessageBox('取消')
    await flushAsync()
    expect(memStore.get(LEDGER_KEY)?.split('\n')).toHaveLength(10)
    expect(div.textContent).toContain('已记录 10 个')
  })

  it('存储不可用：去重开关禁用、明示只能保证批次内不重复，仍可生成', async () => {
    vi.stubGlobal('localStorage', {
      getItem: () => { throw new Error('SecurityError') },
      setItem: () => { throw new Error('SecurityError') },
      removeItem: () => { throw new Error('SecurityError') },
    })
    const { div } = await mountTool()
    expect(div.textContent).toContain('当前环境不支持本地存储')
    expect(div.querySelector<HTMLInputElement>('.el-checkbox.is-disabled input')?.disabled).toBe(true)
    await clickGenerate(div)
    expect(new Set(lines(div)).size).toBe(10)
  })
})

describe('UniqueCodeTool 规则记忆', () => {
  it('改动自动保存，重新打开时恢复', async () => {
    const { vm } = await mountTool()
    await setForm(vm, { length: 12, prefix: 'VIP-', count: 50, noAmbiguous: true })
    expect(JSON.parse(memStore.get(RULE_KEY)!)).toMatchObject({ length: 12, prefix: 'VIP-', count: 50, noAmbiguous: true })

    const again = await mountTool()
    const form = again.vm.$.setupState.form
    expect(form.length).toBe(12)
    expect(form.prefix).toBe('VIP-')
    expect(form.count).toBe(50)
    expect(form.noAmbiguous).toBe(true)
    await clickGenerate(again.div)
    expect(lines(again.div)).toHaveLength(50)
    for (const c of lines(again.div)) expect(c).toMatch(/^VIP-[0-9a-zA-Z]{12}$/)
  })

  it('记忆被篡改成垃圾值时回落默认规则', async () => {
    memStore.set(RULE_KEY, '{"length": "很长", "kinds": "所有", "count": -1}')
    const { vm } = await mountTool()
    const form = vm.$.setupState.form
    expect(form.length).toBe(8)
    expect(form.count).toBe(10)
    expect([...form.kinds]).toEqual(['digit', 'lower', 'upper'])
  })

  it('重置：规则回到默认值', async () => {
    const { vm, div } = await mountTool()
    await setForm(vm, { length: 32, prefix: 'X' })
    button(div, '重置')!.click()
    await nextTick()
    const form = vm.$.setupState.form
    expect(form.length).toBe(8)
    expect(form.prefix).toBe('')
    expect(JSON.parse(memStore.get(RULE_KEY)!)).toMatchObject({ length: 8, prefix: '' })
  })
})
