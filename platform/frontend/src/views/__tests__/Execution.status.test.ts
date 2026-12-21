import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 执行记录列表：执行级新增状态（queued 排队中 / interrupted 已中断）的页面装配回归——
 * 状态筛选选项、状态列的 tag 与旋转图标、「是否还有在跑的记录」的自动刷新判定。
 * 文案/配色的映射规则本身见 utils/__tests__/format.test.ts，这里不重复。
 */

// 每个用例都真实挂载整页视图 + Element Plus 全量注册，首个用例还独自承担冷启动的依赖图转换。
// 默认 5s 在满载的 CI 跑步机上一击即穿（同 DatasetManage.restore 的先例）；这里断言的是
// 装配语义而非耗时，整文件放宽——真卡死仍会在上限处失败，不是掩盖问题。
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

vi.mock('@/api', () => ({
  execApi: { list: vi.fn(), terminate: vi.fn(), cleanup: vi.fn(), exportReportBatch: vi.fn() },
  planApi: { list: vi.fn(async () => []) },
  userApi: { simple: vi.fn(async () => []) },
}))

// 自动刷新循环用替身截断：只捕获 fetcher 与间隔，由用例手动驱动
//（3s 真轮询的续排/停止语义见 composables/__tests__/useExecutionRunner.test.ts）
const runner = vi.hoisted(() => ({ refreshWhileRunning: vi.fn(), stop: vi.fn() }))
vi.mock('@/composables/useExecutionRunner', () => ({
  useExecutionRunner: () => runner,
}))

import { execApi } from '@/api'

const mockedList = vi.mocked(execApi.list)
const mockedBatch = vi.mocked(execApi.exportReportBatch!)

/** 列表行（形状从简：状态列只读 status / case_name） */
function rec(id: number, status: string): any {
  return { id, case_id: id, case_name: `用例${id}`, env_id: 1, env_name: 'test', project_id: 1, status, summary: {} }
}

async function flushAsync() {
  for (let i = 0; i < 8; i++) await new Promise((r) => setTimeout(r, 0))
}

/** 轮询等待条件成立：el-table 首次渲染经多拍宏任务，固定拍会提前断言（慢机预留充足余量） */
async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null

async function mountList() {
  const { default: Execution } = await import('../Execution.vue')
  const ElementPlus = (await import('element-plus')).default
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useAppStore } = await import('@/stores')
  useAppStore().currentProjectId = 1
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/executions')
  await router.isReady()
  app = createApp(Execution as any)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  const vm: any = app.mount(div)
  await flushAsync()
  return { vm, div }
}

/** 按 ID 取某一行的状态 tag（第 0 列是勾选框，ID 在第 1 列） */
function statusTag(div: HTMLElement, id: number): HTMLElement {
  const row = [...div.querySelectorAll<HTMLElement>('.el-table__body tr.el-table__row')]
    .find((r) => r.querySelectorAll('.cell')[1]?.textContent?.trim() === String(id))
  const tag = row?.querySelector<HTMLElement>('.el-tag')
  if (!tag) throw new Error(`没找到记录 #${id} 的状态 tag`)
  return tag
}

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
  // 卸载上一例的页面实例（项目切换 watch 等监听随之解除），不留后台句柄
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('Execution 执行记录状态', () => {
  it('自动刷新循环自己停了之后（连续失败到上限），手动「查询」会重新启动它', async () => {
    mockedList.mockResolvedValue({ items: [rec(1, 'queued')], total: 1 })
    const { vm } = await mountList()
    await waitFor(() => mockedList.mock.calls.length > 0)
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(1)
    // 那个循环之后自己停了（替身没有内部状态：页面手里留着它的句柄，就是替身返回的那个 stop）
    await vm.$.setupState.load()

    expect(runner.stop).toHaveBeenCalledTimes(1)                 // 旧句柄先收掉
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(2)  // 新循环起来了
  })

  it('状态筛选：含「已中断」「排队中」，顺序 通过 → 失败 → 已中断 → 已终止 → 排队中 → 执行中', async () => {
    mockedList.mockResolvedValue({ items: [], total: 0 })
    const { div } = await mountList()
    await waitFor(() => !!div.querySelector('.el-select'))
    // 筛选项有好几个下拉：按占位文字找到「状态」那个再点开（点第一个是项目下拉）
    const statusSelect = [...div.querySelectorAll<HTMLElement>('.el-select')]
      .find((s) => s.querySelector('.el-select__placeholder')?.textContent?.trim() === '状态')
    expect(statusSelect).toBeDefined()
    statusSelect!.querySelector<HTMLElement>('.el-select__wrapper')!.click()
    await waitFor(() => document.body.querySelectorAll('.el-select-dropdown__item').length >= 6)
    const labels = [...document.body.querySelectorAll('.el-select-dropdown__item')].map((li) => li.textContent?.trim())
    expect(labels).toEqual(['通过', '失败', '已中断', '已终止', '排队中', '执行中'])
  })

  it('状态列：排队中/执行中为琥珀 tag 带旋转图标；已中断为红 tag；已终止为灰 tag', async () => {
    mockedList.mockResolvedValue({
      items: [rec(1, 'queued'), rec(2, 'running'), rec(3, 'interrupted'), rec(4, 'failed'), rec(5, 'terminated')],
      total: 5,
    })
    const { div } = await mountList()
    await waitFor(() => div.querySelectorAll('.el-table__body tr.el-table__row').length === 5)

    const cases: [number, string, string, boolean][] = [
      [1, '排队中', 'el-tag--warning', true],
      [2, '执行中', 'el-tag--warning', true],
      [3, '已中断', 'el-tag--danger', false],
      [4, '失败', 'el-tag--danger', false],
      [5, '已终止', 'el-tag--info', false],
    ]
    for (const [id, label, tagClass, spinner] of cases) {
      const tag = statusTag(div, id)
      expect(tag.textContent?.trim()).toBe(label)
      expect(tag.classList.contains(tagClass)).toBe(true)
      // 进行中的记录带旋转图标（状态会自己变）；已结束的不带
      expect(!!tag.querySelector('.el-icon.is-loading')).toBe(spinner)
    }
  })

  it('自动刷新：排队中/执行中的记录算「还在跑」，刷新循环继续；只剩终态（含已中断）即停', async () => {
    mockedList.mockResolvedValue({ items: [rec(1, 'queued')], total: 1 })
    const { div } = await mountList()
    await waitFor(() => !!div.querySelector('.el-table__body tr.el-table__row'))
    // 首屏有排队中的记录 → 启动自动刷新（间隔与详情页一致）
    expect(runner.refreshWhileRunning).toHaveBeenCalledTimes(1)
    const fetcher = runner.refreshWhileRunning.mock.calls[0][0]
    expect(runner.refreshWhileRunning.mock.calls[0][1]).toEqual({ interval: 3000 })

    mockedList.mockResolvedValue({ items: [rec(1, 'queued'), rec(2, 'running')], total: 2 })
    await expect(fetcher()).resolves.toBe(true)
    mockedList.mockResolvedValue({ items: [rec(3, 'interrupted'), rec(4, 'failed'), rec(5, 'terminated'), rec(6, 'success')], total: 4 })
    await expect(fetcher()).resolves.toBe(false)
  })

  it('首屏只有终态记录（含已中断）→ 不启动自动刷新', async () => {
    mockedList.mockResolvedValue({ items: [rec(3, 'interrupted')], total: 1 })
    const { div } = await mountList()
    await waitFor(() => !!div.querySelector('.el-table__body tr.el-table__row'))
    expect(runner.refreshWhileRunning).not.toHaveBeenCalled()
  })

  it('按「排队中」筛选：查询把 status=queued 下推到列表接口', async () => {
    mockedList.mockResolvedValue({ items: [], total: 0 })
    const { vm, div } = await mountList()
    await waitFor(() => mockedList.mock.calls.length > 0)
    vm.$.setupState.filterStatus = 'queued'
    await nextTick()
    const query = [...div.querySelectorAll<HTMLButtonElement>('.el-button')].find((b) => b.textContent?.trim() === '查询')
    query!.click()
    await flushAsync()
    expect(mockedList).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'queued' }))
  })
})

describe('Execution 批量导出报告', () => {
  beforeEach(() => {
    // blob 下载链路（a.click 离散挂载即点即走）：对象 URL 用替身，避免 jsdom 未实现
    ;(URL as any).createObjectURL = vi.fn(() => 'blob:mock')
    ;(URL as any).revokeObjectURL = vi.fn()
  })

  /** 勾选指定 id 行的复选框（第 0 列 selection，第 1 列 ID） */
  async function selectRows(div: HTMLElement, ids: number[]) {
    for (const row of div.querySelectorAll<HTMLElement>('.el-table__body tr.el-table__row')) {
      const idCell = row.querySelectorAll('.cell')[1]
      if (ids.includes(Number(idCell?.textContent?.trim()))) {
        row.querySelector<HTMLInputElement>('.el-checkbox__original')!.click()
      }
    }
    await flushAsync()
  }

  it('勾选两行 → 批量导出（全默认要素）→ ids 下推、fields 不传（=全量）', async () => {
    mockedBatch.mockResolvedValue(new Blob(['x']))
    mockedList.mockResolvedValue({ items: [rec(1, 'success'), rec(2, 'failed')], total: 2 })
    const { div } = await mountList()
    await waitFor(() => div.querySelectorAll('.el-table__body tr.el-table__row').length === 2)

    await selectRows(div, [1, 2])
    const exportBtn = [...div.querySelectorAll<HTMLButtonElement>('.el-button')]
      .find((b) => b.textContent?.includes('批量导出'))
    expect(exportBtn?.textContent).toContain('（2）')
    exportBtn!.click()
    await flushAsync()

    // 对话框弹出，四个要素默认全勾 → 调用不传 fields（后端全量口径）
    const confirm = [...document.body.querySelectorAll<HTMLButtonElement>('.el-dialog .el-button')]
      .find((b) => b.textContent?.trim() === '导出 Excel')
    expect(confirm).toBeDefined()
    confirm!.click()
    await flushAsync()
    expect(mockedBatch).toHaveBeenCalledWith([1, 2], undefined)
  })

  it('取消勾选响应体/断言/提取 → 只下推 request', async () => {
    mockedBatch.mockResolvedValue(new Blob(['x']))
    mockedList.mockResolvedValue({ items: [rec(3, 'success')], total: 1 })
    const { div } = await mountList()
    await waitFor(() => div.querySelectorAll('.el-table__body tr.el-table__row').length === 1)

    await selectRows(div, [3])
    ;[...div.querySelectorAll<HTMLButtonElement>('.el-button')]
      .find((b) => b.textContent?.includes('批量导出'))!.click()
    await flushAsync()
    // 对话框里四个要素勾选框：跳过第一个（请求体），取消其余三个
    const boxes = document.body.querySelectorAll<HTMLInputElement>('.el-dialog .el-checkbox__original')
    expect(boxes.length).toBe(4)
    for (const input of [...boxes].slice(1)) input.click()
    await flushAsync()
    ;[...document.body.querySelectorAll<HTMLButtonElement>('.el-dialog .el-button')]
      .find((b) => b.textContent?.trim() === '导出 Excel')!.click()
    await flushAsync()
    expect(mockedBatch).toHaveBeenCalledWith([3], ['request'])
  })

  it('未勾选任何行：按钮禁用', async () => {
    mockedList.mockResolvedValue({ items: [rec(1, 'success')], total: 1 })
    const { div } = await mountList()
    await waitFor(() => !!div.querySelector('.el-table__body tr.el-table__row'))
    const exportBtn = [...div.querySelectorAll<HTMLButtonElement>('.el-button')]
      .find((b) => b.textContent?.includes('批量导出'))
    expect(exportBtn?.disabled).toBe(true)
  })
})
