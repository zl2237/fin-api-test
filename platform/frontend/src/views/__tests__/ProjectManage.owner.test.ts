import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 项目管理页的删除入口（审计 SEC-04）：此前任何一个成员都能删任何项目。现在只有管理员或
 * 项目的创建人看得到删除按钮——后端同样会拦（403），这里只是不给人一个点了就失败的按钮。
 */

// 真实挂载整页视图 + Element Plus 全量注册，首个用例独自承担冷启动的依赖图转换：整文件放宽
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

vi.mock('@/api', () => ({
  projectApi: { list: vi.fn(), update: vi.fn() },
  userApi: { simple: vi.fn() },
  getToken: vi.fn(), setToken: vi.fn(), clearToken: vi.fn(),
}))

import { projectApi, userApi } from '@/api'

const NOW = '2026-12-12 10:00:00'
// owner_name = 归属人的显示名（后端填）；归属为空时界面回落到字面创建人 created_by_name
const row = (id: number, name: string, owner_id: number | null) => ({
  id, name, description: null, sort_order: 0, owner_id, created_by: owner_id, created_by_name: 'someone',
  owner_name: owner_id != null ? `归属人${id}` : null,
  updated_by: null, updated_by_name: null, created_at: NOW,
})
const PROJECTS = [
  row(1, '我建的', 2),
  row(2, '别人建的', 3),
  { ...row(3, '没记归属、是我建的', null), created_by: 2, created_by_name: '字面创建人' },  // 归属为空时看创建人
]

async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null

const USERS = [{ id: 3, name: '李四' }, { id: 2, name: '我' }]
let mounted: any = null

async function mountAs(role: 'admin' | 'member') {
  vi.mocked(projectApi.list).mockResolvedValue(PROJECTS as never)
  vi.mocked(userApi.simple).mockResolvedValue(USERS as never)
  vi.mocked(projectApi.update).mockResolvedValue({} as never)
  const { default: ProjectManage } = await import('../ProjectManage.vue')
  const ElementPlus = (await import('element-plus')).default
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useAppStore } = await import('@/stores')
  const store = useAppStore()
  store.user = { id: 2, username: 'me', name: '我', role, must_change_password: false } as never
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/projects')
  await router.isReady()
  app = createApp(ProjectManage as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  mounted = app.mount(div)
  await waitFor(() => div.querySelectorAll('.el-table__body tr').length === PROJECTS.length)
  return { div }
}

async function saveTheDialog(div: HTMLElement) {
  const save = div.querySelector<HTMLElement>('.el-dialog__footer .el-button--primary')
  if (!save) throw new Error('弹窗里没有保存按钮')
  save.click()
  await waitFor(() => vi.mocked(projectApi.update).mock.calls.length > 0)
  return vi.mocked(projectApi.update).mock.calls[0]
}

function deleteButtons(div: HTMLElement) {
  return [...div.querySelectorAll<HTMLElement>('.el-table__body tr')].map(
    (tableRow) => tableRow.querySelectorAll('.el-button--danger').length)
}

/** 按「创建人」表头的列序号取每行该列的文本 */
function creatorColumn(div: HTMLElement) {
  const headers = [...div.querySelectorAll('.el-table__header th')]
  const idx = headers.findIndex((th) => th.textContent?.trim() === '创建人')
  return [...div.querySelectorAll('.el-table__body tr')].map(
    (tableRow) => tableRow.querySelectorAll('td')[idx]?.textContent?.trim())
}

beforeEach(() => {
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  vi.clearAllMocks()
})

afterEach(() => {
  mounted = null
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('项目管理页的删除入口', () => {
  it('普通成员：只有自己建的项目的删除按钮', async () => {
    const { div } = await mountAs('member')

    expect(deleteButtons(div)).toEqual([1, 0, 1])
  })

  it('管理员：每个项目都有删除按钮', async () => {
    const { div } = await mountAs('admin')

    expect(deleteButtons(div)).toEqual([1, 1, 1])
  })

  it('管理员：编辑项目时可以移交归属', async () => {
    const { div } = await mountAs('admin')
    mounted.$.setupState.onEdit(PROJECTS[1])
    await waitFor(() => div.querySelectorAll('.el-dialog .el-form-item__label').length === 3)
    expect([...div.querySelectorAll('.el-dialog .el-form-item__label')].map((el) => el.textContent?.trim()))
      .toEqual(['项目名称', '描述', '创建人'])
    mounted.$.setupState.form.ownerId = 3                       // 移交给李四

    const [, payload] = await saveTheDialog(div)

    expect(payload).toEqual({ name: '别人建的', description: '', owner_id: 3 })
  })

  it('列表创建人列 = 归属人（owner 优先），归属为空回落到字面创建人——编辑里改了归属，列表立刻能对上', async () => {
    const { div } = await mountAs('admin')

    expect(creatorColumn(div)).toEqual(['归属人1', '归属人2', '字面创建人'])
  })

  it('普通成员：编辑表单里没有归属，提交时不带这一项', async () => {
    const { div } = await mountAs('member')
    mounted.$.setupState.onEdit(PROJECTS[0])
    await waitFor(() => div.querySelectorAll('.el-dialog .el-form-item__label').length === 2)
    mounted.$.setupState.form.name = '我建的（改名）'

    const [, payload] = await saveTheDialog(div)

    expect(payload).toEqual({ name: '我建的（改名）', description: '' })
    expect('owner_id' in payload).toBe(false)
  })
})
