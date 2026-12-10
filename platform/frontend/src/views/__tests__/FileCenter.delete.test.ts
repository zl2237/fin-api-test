import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 文件中心的删除：确认框要把后果说全（这份内容传过几次、每删一次去掉一份；最后一份删掉时
 * 服务器上的文件什么时候跟着删），成功提示用服务端回的话（「已删除 1 份副本（还剩 N 份）」）。
 * 这里断言的是文案本身——它是用户判断「东西到底删没删干净」的唯一依据。
 */

// 真实挂载整页视图 + Element Plus 全量注册，首个用例独自承担冷启动的依赖图转换：整文件放宽
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

const confirm = vi.fn()
const success = vi.fn()

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('element-plus')>()
  return {
    ...actual,
    ElMessageBox: { ...actual.ElMessageBox, confirm: (...args: unknown[]) => confirm(...args) },
    ElMessage: Object.assign(vi.fn(), { ...actual.ElMessage, success: (...args: unknown[]) => success(...args) }),
  }
})

vi.mock('@/api', () => ({
  fileApi: { list: vi.fn(), remove: vi.fn() },
  fileCategoryApi: { list: vi.fn() },
  userApi: { simple: vi.fn() },
}))

import { fileApi, fileCategoryApi } from '@/api'

const FILES = [
  { id: 1, name: '报关单.pdf', content_type: 'application/pdf', size: 2048, ref_count: 3, category_id: null,
    created_at: '2026-12-10 10:00:00', created_by_name: 'tester' },
  { id: 2, name: '说明.txt', content_type: 'text/plain', size: 12, ref_count: 1, category_id: null,
    created_at: '2026-12-10 10:01:00', created_by_name: 'tester' },
]

async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null

async function mountFileCenter() {
  vi.mocked(fileApi.list).mockResolvedValue(FILES as never)
  vi.mocked(fileCategoryApi.list).mockResolvedValue([] as never)
  const { default: FileCenter } = await import('../FileCenter.vue')
  const ElementPlus = (await import('element-plus')).default
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useAppStore } = await import('@/stores')
  const store = useAppStore()
  store.currentProjectId = 1
  store.projects = [{ id: 1, name: 'P1' }] as never
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/files')
  await router.isReady()
  app = createApp(FileCenter as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  app.mount(div)
  await waitFor(() => div.querySelectorAll('.el-table__body .el-button--danger').length === FILES.length)
  return { div }
}

function deleteButton(div: HTMLElement, fileId: number): HTMLButtonElement {
  const row = [...div.querySelectorAll<HTMLElement>('.el-table__body tr')][fileId - 1]
  const button = row?.querySelector<HTMLButtonElement>('.el-button--danger')
  if (!button) throw new Error(`第 ${fileId} 行没有删除按钮`)
  return button
}

beforeEach(() => {
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  vi.clearAllMocks()
  confirm.mockResolvedValue('confirm')
  vi.mocked(fileApi.remove).mockResolvedValue({ message: '已删除 1 份副本（还剩 2 份）', physical_removed: false } as never)
})

afterEach(() => {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('FileCenter 删除文件的确认与提示', () => {
  it('有副本的：说清这份内容传过几次、每删一次去掉一份；成功提示用服务端回的话', async () => {
    const { div } = await mountFileCenter()

    deleteButton(div, 1).click()
    await waitFor(() => success.mock.calls.length > 0)

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(confirm.mock.calls[0][0]).toBe(
      '确认删除「报关单.pdf」？这份内容上传过 3 次，每删一次去掉一份；副本全部删完，文件才会从列表里消失，此操作不可恢复')
    expect(fileApi.remove).toHaveBeenCalledWith(1)
    expect(success).toHaveBeenCalledWith('已删除 1 份副本（还剩 2 份）')
  })

  it('最后一份的：说清记录删除、服务器上的文件在没有别的项目共用时一并删除', async () => {
    const { div } = await mountFileCenter()

    deleteButton(div, 2).click()
    await waitFor(() => success.mock.calls.length > 0)

    expect(confirm.mock.calls[0][0]).toBe(
      '确认删除「说明.txt」？文件将从列表里删除；没有别的项目使用同一份内容时，服务器上的文件一并删除，此操作不可恢复')
  })

  it('确认框里「此操作不可恢复」只出现一次', async () => {
    const { div } = await mountFileCenter()

    deleteButton(div, 2).click()
    await waitFor(() => success.mock.calls.length > 0)

    const message = String(confirm.mock.calls[0][0])
    expect(message.split('此操作不可恢复').length - 1).toBe(1)
  })
})
