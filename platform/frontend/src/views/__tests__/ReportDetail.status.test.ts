import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'

/**
 * 报告页：执行级新增状态（queued 排队中 / interrupted 已中断）的页面装配回归——
 * 进行中提示条与自动刷新、结论章、终止/断点续跑按钮的显隐。
 * 文案/配色的映射规则本身见 utils/__tests__/format.test.ts，这里不重复。
 */

// 每个用例都真实挂载整页视图 + Element Plus 全量注册，首个用例还独自承担冷启动的依赖图转换。
// 默认 5s 在满载的 CI 跑步机上一击即穿（同 DatasetManage.restore 的先例）；这里断言的是
// 装配语义而非耗时，整文件放宽——真卡死仍会在上限处失败，不是掩盖问题。
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

vi.mock('@/api', () => ({
  execApi: {
    report: vi.fn(), get: vi.fn(), resume: vi.fn(), terminate: vi.fn(),
    exportReport: vi.fn(), replayStep: vi.fn(),
  },
  caseApi: { get: vi.fn(), execute: vi.fn(), batchExecute: vi.fn() },
}))

// 自动刷新循环用替身截断：只记录是否续排，不产生真定时器
const runner = vi.hoisted(() => ({ refreshWhileRunning: vi.fn(), stop: vi.fn() }))
vi.mock('@/composables/useExecutionRunner', () => ({
  useExecutionRunner: () => runner,
}))

import { execApi } from '@/api'

const mockedReport = vi.mocked(execApi.report)
const mockedResume = vi.mocked(execApi.resume)
const mockedTerminate = vi.mocked(execApi.terminate)

const EXEC_ID = 7

let app: ReturnType<typeof createApp> | null = null

/** 报告记录（形状从简：页面级判定只读 status / summary.error / steps） */
/** 一个失败的步骤（形状从简）：失败 / 已中断的报告至少有它，才有「从哪续」的起点 */
const failedStep: Record<string, unknown> = {
  id: 1, node_id: 'n2', api_name: '核销', api_path: '/writeoff', api_method: 'POST',
  status: 'failed', started_at: '2026-12-09T10:00:00', ended_at: '2026-12-09T10:00:01',
  response_status: 200, assertions: [],
}

function rec(status: string, patch: Record<string, unknown> = {}): any {
  const unfinished = status === 'failed' || status === 'interrupted'
  return {
    id: EXEC_ID, case_id: 3, case_name: '提单用例', env_id: 1, env_name: 'test',
    status, summary: { total: 2, passed: 1 }, steps: unfinished ? [failedStep] : [], ...patch,
  }
}

async function flushAsync() {
  for (let i = 0; i < 8; i++) await new Promise((r) => setTimeout(r, 0))
}

async function mountReport(initial: any) {
  mockedReport.mockResolvedValue(initial)
  const { default: ReportDetail } = await import('../ReportDetail.vue')
  const ElementPlus = (await import('element-plus')).default
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/reports/:id', name: 'ReportDetail', component: { render: () => null } }],
  })
  await router.push(`/reports/${EXEC_ID}`)
  await router.isReady()
  app = createApp(ReportDetail as any)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  const vm: any = app.mount(div)
  await waitFor(() => vm.$.setupState.record != null)
  return { vm, div }
}

/** 轮询等待条件成立：首屏加载经多拍宏任务，固定拍会提前断言（慢机预留充足余量） */
async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

function button(div: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...div.querySelectorAll<HTMLButtonElement>('.el-button')].find((b) => b.textContent?.trim() === text)
}

/** 直接改页面记录（setup 顶层 ref），省去每个状态重新挂载整页 */
async function setRecord(vm: any, next: any) {
  vm.$.setupState.record = next
  await nextTick()
}

const banner = (div: HTMLElement) => div.querySelector<HTMLElement>('.running-banner')
const errorBanner = (div: HTMLElement) => div.querySelector<HTMLElement>('.exec-error-banner')
const stamp = (div: HTMLElement) => div.querySelector<HTMLElement>('.verdict-stamp')

beforeEach(() => {
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  vi.clearAllMocks()
  runner.refreshWhileRunning.mockReset()
  runner.stop.mockReset()
  runner.refreshWhileRunning.mockImplementation(() => runner.stop)
})

afterEach(() => {
  vi.restoreAllMocks()
  // 卸载上一例的页面实例（路由 watch 等监听随之解除），不留后台句柄
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('ReportDetail 报告页执行状态', () => {
  it('排队中（queued）：进行中提示条 + 自动刷新续排 + 可终止；未出结果前没有续跑入口', async () => {
    const { div } = await mountReport(rec('queued'))
    expect(banner(div)?.textContent).toContain('用例排队中')
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(1)
    expect(button(div, '终止')).toBeDefined() // 后端终止接口受理排队中的记录
    expect(button(div, '断点续跑')).toBeUndefined()
    // 结论章：琥珀「排队中」，分子不着结论色
    expect(stamp(div)?.textContent).toContain('排队中')
    expect(stamp(div)?.classList.contains('is-running')).toBe(true)
  })

  it('排队中的记录点「终止」：后果确认如实说明「尚未开始」，调终止接口后刷新为已终止', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
    vi.spyOn(ElMessage, 'success').mockImplementation(() => ({}) as any)
    const { div, vm } = await mountReport(rec('queued'))

    // 确认弹窗的替身立即放行，终止接口与随后刷新的返回要先把它们准备好
    const terminated = rec('terminated', { summary: { error: '用户 u 手动终止' } })
    mockedTerminate.mockResolvedValue(terminated)
    mockedReport.mockResolvedValue(terminated)
    button(div, '终止')!.click()
    await waitFor(() => (vm.$.setupState.record as any).status === 'terminated')
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(confirm.mock.calls[0][0]).toContain('尚未开始')
    expect(mockedTerminate).toHaveBeenCalledWith(EXEC_ID)
    // 终止接口返回的已是终态：静默刷新后轮询停
    expect(runner.stop).toHaveBeenCalled()
    expect(button(div, '终止')).toBeUndefined()
    expect(stamp(div)?.querySelector('.stamp-text')?.textContent?.trim()).toBe('已终止')
  })

  it('执行中（running）：提示条 + 终止按钮（不回归）', async () => {
    const { div } = await mountReport(rec('running'))
    expect(banner(div)?.textContent).toContain('用例执行中')
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(1)
    expect(button(div, '终止')).toBeDefined()
    expect(button(div, '断点续跑')).toBeUndefined()
    expect(stamp(div)?.classList.contains('is-running')).toBe(true)
  })

  it('已中断（interrupted）：与失败同可断点续跑，结论章红「已中断」，不再自动刷新', async () => {
    const { div, vm } = await mountReport(rec('interrupted'))
    expect(button(div, '断点续跑')).toBeDefined()
    expect(button(div, '终止')).toBeUndefined()
    expect(banner(div)).toBeNull()
    expect(errorBanner(div)).toBeNull() // 后端没给原因就不凭空编一个
    expect(stamp(div)?.querySelector('.stamp-text')?.textContent?.trim()).toBe('已中断')
    expect(stamp(div)?.classList.contains('is-failed')).toBe(true)
    expect(div.querySelector('.vnum .num-bad')).not.toBeNull()
    expect(runner.refreshWhileRunning).not.toHaveBeenCalled()

    // 轮询由静默刷新驱动：刷到执行中 → 续排；再刷回已中断（终态）→ 停，不再续排
    mockedReport.mockResolvedValue(rec('running'))
    await vm.$.setupState.load(true)
    await nextTick()
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(1)
    expect(banner(div)?.textContent).toContain('用例执行中')

    mockedReport.mockResolvedValue(rec('interrupted'))
    await vm.$.setupState.load(true)
    await nextTick()
    expect(runner.stop).toHaveBeenCalled()
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(1)
    expect(banner(div)).toBeNull()
    expect(button(div, '断点续跑')).toBeDefined()
  })

  it('续跑按钮显隐不回归：失败可续；已终止 / 通过不可续', async () => {
    const { div, vm } = await mountReport(rec('failed'))
    expect(button(div, '断点续跑')).toBeDefined()
    expect(stamp(div)?.querySelector('.stamp-text')?.textContent?.trim()).toBe('未通过')

    await setRecord(vm, rec('terminated'))
    expect(button(div, '断点续跑')).toBeUndefined()
    expect(stamp(div)?.querySelector('.stamp-text')?.textContent?.trim()).toBe('已终止')
    expect(stamp(div)?.classList.contains('is-unknown')).toBe(true)

    await setRecord(vm, rec('success', { summary: { total: 2, passed: 2 } }))
    expect(button(div, '断点续跑')).toBeUndefined()
    expect(stamp(div)?.querySelector('.stamp-text')?.textContent?.trim()).toBe('通过')
  })

  it('排队时被中断（没有步骤、也没有未执行节点）：一步都没跑，没有可续的起点，不给「断点续跑」', async () => {
    const { div } = await mountReport(
      rec('interrupted', { steps: [], summary: { error: '服务重启时仍在排队，未开始执行' } }),
    )
    expect(button(div, '断点续跑')).toBeUndefined()
    expect(button(div, '重新执行')).toBeDefined()
  })

  it('一步都没落库就被打断、但摘要里有未执行节点（停机时补算的）：可续，续跑从第一个节点起', async () => {
    const { div } = await mountReport(
      rec('interrupted', { steps: [], summary: { error: '服务停止时执行未结束', leftover: ['n1'] } }),
    )
    expect(button(div, '断点续跑')).toBeDefined()
  })

  /** 一个成功的步骤（形状从简）：被打断的执行里，已落库的步骤几乎都是这种 */
  const successStep = (nodeId: string) => ({ ...failedStep, node_id: nodeId, api_name: nodeId, status: 'success' })

  it('多步用例跑到一半被打断（发版、重启，最常见的情形）：已落库的步骤都是成功的，摘要里有补算的未执行节点 → 可续', async () => {
    const { div } = await mountReport(rec('interrupted', {
      steps: [successStep('n1'), successStep('n2')],
      summary: { error: '服务停止时执行未结束，被中断', total: 3, passed: 2, failed: 1, leftover: ['n3'] },
    }))
    expect(button(div, '断点续跑')).toBeDefined()
    expect(button(div, '重新执行')).toBeDefined()
    expect(errorBanner(div)?.textContent).toContain('执行中断原因：服务停止时执行未结束，被中断')
  })

  it('节点都跑完了才被打断：没有未执行的节点，不给「断点续跑」', async () => {
    const { div } = await mountReport(rec('interrupted', {
      steps: [successStep('n1'), successStep('n2')],
      summary: { error: '服务停止时执行未结束，被中断', total: 2, passed: 2, failed: 0, leftover: [] },
    }))
    expect(button(div, '断点续跑')).toBeUndefined()
    expect(button(div, '重新执行')).toBeDefined()
  })

  it('登录就失败的报告（没有步骤、摘要里也没有未执行节点清单）：点了续跑后端只会回 400，不给入口', async () => {
    const { div } = await mountReport(
      rec('failed', { steps: [], summary: { total: 0, passed: 0, failed: 1, error: '登录超时' } }),
    )
    expect(button(div, '断点续跑')).toBeUndefined()
    expect(errorBanner(div)?.textContent).toContain('执行失败原因：登录超时')
    expect(button(div, '重新执行')).toBeDefined()
  })

  it('方案成员点「终止」：确认文案列全连带范围——同一次方案执行里的其余成员（同一个方案另跑的一遍不受影响）', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
    vi.spyOn(ElMessage, 'success').mockImplementation(() => ({}) as any)
    const done = rec('terminated', { plan_id: 5, summary: { error: '用户 u 手动终止' } })
    mockedTerminate.mockResolvedValue(done)
    mockedReport.mockResolvedValue(done)
    const { div } = await mountReport(rec('queued', { plan_id: 5 }))

    button(div, '终止')!.click()
    await waitFor(() => confirm.mock.calls.length === 1)

    expect(confirm.mock.calls[0][0]).toBe('本次执行仍在排队、尚未开始，终止后将不再执行。同一次方案执行里其余排队中 / 执行中的成员一并终止。')
  })

  it('不属于方案的记录点「终止」：确认文案只说这一次执行', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue(new Error('cancel') as never)
    const { div } = await mountReport(rec('running'))

    button(div, '终止')!.click()
    await waitFor(() => confirm.mock.calls.length === 1)

    expect(confirm.mock.calls[0][0]).toBe('确认终止本次执行？正在运行的请求不会被强杀，但不再重试，剩余节点将不再执行。')
  })

  it('静默刷新失败不打断轮询：服务重启那几秒接口不通，恢复后能刷到「已中断」', async () => {
    // 页面把「还要不要刷」交给循环：这里拿到页面注册的 fetcher 手动驱动（循环本身的重试见 useExecutionRunner 的测试）
    const fetchers: Array<() => Promise<boolean>> = []
    runner.refreshWhileRunning.mockImplementation((fetcher: () => Promise<boolean>) => {
      fetchers.push(fetcher)
      return runner.stop
    })
    const { div, vm } = await mountReport(rec('running'))
    expect(fetchers).toHaveLength(1)

    // 这一拍接口不通（重启中，502）：保留已有数据，让循环下一拍再试
    mockedReport.mockRejectedValueOnce(new Error('502 Bad Gateway'))
    expect(await fetchers[0]()).toBe(true)
    expect((vm.$.setupState.record as any).status).toBe('running')
    expect(fetchers).toHaveLength(1)                      // 失败不另起循环
    expect(vm.$.setupState.loadError).toBe('')            // 静默刷新失败不弹错误块

    // 服务恢复：刷到重启之后的「已中断」——成功时交给 load 重新决定（它会先停掉本循环）
    mockedReport.mockResolvedValueOnce(rec('interrupted', {
      steps: [successStep('n1')],
      summary: { error: '服务停止时执行未结束，被中断', total: 2, passed: 1, failed: 1, leftover: ['n2'] },
    }))
    expect(await fetchers[0]()).toBe(false)
    expect(runner.stop).toHaveBeenCalled()
    expect((vm.$.setupState.record as any).status).toBe('interrupted')
    expect(banner(div)).toBeNull()
    expect(button(div, '断点续跑')).toBeDefined()
  })

  it('执行级错误横幅：已中断带 summary.error → 「执行中断原因」；失败仍为「执行失败原因」', async () => {
    const { div, vm } = await mountReport(rec('interrupted', { summary: { error: '服务重启，执行被中断' } }))
    expect(errorBanner(div)?.textContent).toContain('执行中断原因：服务重启，执行被中断')

    await setRecord(vm, rec('failed', { summary: { error: '登录失败' } }))
    expect(errorBanner(div)?.textContent).toContain('执行失败原因：登录失败')

    // 进行中没有失败原因横幅
    await setRecord(vm, rec('queued', { summary: { error: '旧原因' } }))
    expect(errorBanner(div)).toBeNull()
  })

  it('已中断报告点「断点续跑」：确认后调续跑接口 → 记录回到排队中并重新续排轮询', async () => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
    const success = vi.spyOn(ElMessage, 'success').mockImplementation(() => ({}) as any)
    // 续跑接口把记录置回排队中（后端 replay_service.resume_execution_async，经执行主管排队）
    mockedResume.mockResolvedValue(rec('queued'))     // 续跑先排队，真正开跑才变执行中
    const { div, vm } = await mountReport(rec('interrupted'))
    expect(runner.refreshWhileRunning).not.toHaveBeenCalled()

    button(div, '断点续跑')!.click()
    await waitFor(() => (vm.$.setupState.record as any).status === 'queued')
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(mockedResume).toHaveBeenCalledWith(EXEC_ID)
    expect(success).toHaveBeenCalledWith('已提交续跑，排队等执行线程…')
    // 续跑后回到进行中（排队中）：轮询必须续排，否则页面停在「排队中」不再刷新
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(1)
    expect(banner(div)?.textContent).toContain('用例排队中')
    expect(button(div, '断点续跑')).toBeUndefined()
  })
})
