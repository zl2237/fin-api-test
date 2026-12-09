import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 工作台最近执行卡片：执行级新增状态（queued 排队中 / interrupted 已中断）的装配回归。
 * 卡面没有状态文字，颜色/图标是唯一的状态信号——这里断言的是状态 class 与旋转图标的挂载
 *（样式规则本身由 jsdom 之外的 CSS 承担）；文案映射见 utils/__tests__/format.test.ts。
 */

// 每个用例都真实挂载整页视图 + Element Plus 全量注册，首个用例还独自承担冷启动的依赖图转换。
// 默认 5s 在满载的 CI 跑步机上一击即穿（同 DatasetManage.restore 的先例）；这里断言的是
// 装配语义而非耗时，整文件放宽——真卡死仍会在上限处失败，不是掩盖问题。
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

vi.mock('@/api', () => ({
  homeApi: { summary: vi.fn() },
}))

import { homeApi } from '@/api'

const mockedSummary = vi.mocked(homeApi.summary)

// Node 22+ 实验性 localStorage 覆盖了 jsdom 实现，用内存版替换（上手指南抽屉首登记忆要读写）
const memStore = new Map<string, string>()

const EXECS = [
  // 跑到一半被打断（发版、重启）：停机流程在中断时补算了「跑到哪了」，摘要里带通过数与未执行的节点
  { id: 1, case_id: 1, case_name: '中断用例', status: 'interrupted',
    summary: { error: '服务停止时执行未结束，被中断', total: 5, passed: 3, failed: 2, leftover: ['n4', 'n5'] } },
  { id: 2, case_id: 2, case_name: '排队用例', status: 'queued', summary: {} },
  { id: 3, case_id: 3, case_name: '执行用例', status: 'running', summary: { total: 8 } },
  { id: 4, case_id: 4, case_name: '失败用例', status: 'failed', summary: { total: 4, passed: 2 } },
  { id: 5, case_id: 5, case_name: '通过用例', status: 'success', summary: { total: 4, passed: 4 } },
  // 第 4 层起进「更早」紧凑行：行内的状态点/摘要与卡片同一套状态 class
  // 排队时被中断：一步都没跑，摘要里只有原因、没有汇总数
  { id: 6, case_id: 6, case_name: '行内中断', status: 'interrupted',
    summary: { error: '服务停止时仍在排队，未开始执行' } },
]

/** 轮询等待条件成立：首屏加载经多拍宏任务，固定拍会提前断言（慢机预留充足余量） */
async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null

async function mountHome() {
  mockedSummary.mockResolvedValue({
    api_count: 0, case_count: 0,
    stats: { count: 0, rate: null, days: 7 },
    recent_execs: EXECS,
    recent_cases: [],
  } as any)
  const { default: Home } = await import('../Home.vue')
  const ElementPlus = (await import('element-plus')).default
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useAppStore } = await import('@/stores')
  const store = useAppStore()
  store.currentProjectId = 1
  store.projects = [{ id: 1, name: 'P1' }] as any
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/home')
  await router.isReady()
  app = createApp(Home as any)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  app.mount(div)
  await waitFor(() => div.querySelectorAll('.deck-card').length === EXECS.length)
  return { div }
}

const card = (div: HTMLElement, cls: string) => div.querySelector<HTMLElement>(`.deck-card.${cls}`)
const summaryText = (el: HTMLElement | null) => el?.querySelector('.exec-summary')?.textContent?.trim()
const hasSpinner = (el: HTMLElement | null) => !!el?.querySelector('.exec-dot .el-icon.is-loading')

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
  vi.clearAllMocks()
  memStore.clear()
})

afterEach(() => {
  // 数字滚动（rAF）与到达高亮定时器随组件卸载取消，不留后台句柄
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('Home 最近执行卡片状态', () => {
  it('排队中（queued）：与执行中同为进行中——挂 is-queued、旋转图标；摘要位直接报「排队中」', async () => {
    const { div } = await mountHome()
    const queued = card(div, 'is-queued')
    expect(queued).not.toBeNull()
    expect(queued?.querySelector('.exec-name')?.textContent?.trim()).toBe('排队用例')
    expect(hasSpinner(queued)).toBe(true)
    // 排队中的记录 summary 是空的：卡面没有状态文字，摘要位不能显示成「? 步」
    expect(summaryText(queued)).toBe('排队中')
  })

  it('已中断（interrupted）：挂 is-interrupted（灰底红条的样式钩子）、不带旋转图标；跑到一半被打断的显示 通过数/总数', async () => {
    const { div } = await mountHome()
    const broken = card(div, 'is-interrupted')
    expect(broken).not.toBeNull()
    expect(hasSpinner(broken)).toBe(false)
    expect(broken?.querySelector('.exec-dot.is-interrupted')).not.toBeNull()
    expect(broken?.querySelector('.exec-summary.is-interrupted')?.textContent?.trim()).toBe('3/5')

    // 欢迎条「上次执行」的结论文案
    expect(div.querySelector('.last-status.is-interrupted')?.textContent?.trim()).toBe('已中断')
  })

  it('排队时被中断（摘要里只有原因、没有汇总数）：卡面只报「已中断」，不显示误导的红色「0/0」', async () => {
    const { div } = await mountHome()
    // 「更早」紧凑行走同一套状态 class；卡面没有状态文字，那个 0/0 看起来像「一步都没通过」，其实是一步都没跑
    const row = div.querySelector<HTMLElement>('.exec-row .exec-dot.is-interrupted')
    expect(row).not.toBeNull()
    expect(row?.closest('.exec-row')?.querySelector('.exec-summary.is-interrupted')?.textContent?.trim()).toBe('已中断')
  })

  it('既有状态不回归：执行中旋转 + 总步数；失败/通过显示 通过数/总数', async () => {
    const { div } = await mountHome()
    const running = card(div, 'is-running')
    expect(hasSpinner(running)).toBe(true)
    expect(summaryText(running)).toBe('8 步')
    const failed = card(div, 'is-failed')
    expect(hasSpinner(failed)).toBe(false)
    expect(summaryText(failed)).toBe('2/4')
    expect(summaryText(card(div, 'is-success'))).toBe('4/4')
  })
})
