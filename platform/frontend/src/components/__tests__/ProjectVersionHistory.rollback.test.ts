import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 项目版本管理的回滚：确认框要把后果说全（恢复成什么、哪些会被移除、留了退路）。
 * 成功时服务端的回话（恢复了多少、移除了多少）交给外层——它随即整页刷新，这句话要带到刷新之后显示；
 * 被拒绝时把服务端说的原因原样弹出来，弹窗不关。
 */

// 真实挂载组件 + Element Plus 全量注册：整文件放宽（同 Home.status 的先例）
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

const confirm = vi.fn()
const success = vi.fn()
const error = vi.fn()

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('element-plus')>()
  return {
    ...actual,
    ElMessageBox: { ...actual.ElMessageBox, confirm: (...args: unknown[]) => confirm(...args) },
    ElMessage: Object.assign(vi.fn(), {
      ...actual.ElMessage,
      success: (...args: unknown[]) => success(...args),
      error: (...args: unknown[]) => error(...args),
    }),
  }
})

vi.mock('@/api', () => ({
  projectVersionApi: { list: vi.fn(), rollback: vi.fn() },
}))

import { projectVersionApi } from '@/api'

const NOW = '2026-12-11 10:00:00'
const VERSIONS = [
  { id: 7, project_id: 1, version_no: 2, name: '回滚前自动快照 v1', description: '', created_by: 1,
    created_by_name: 'Boss', created_at: NOW },
  { id: 3, project_id: 1, version_no: 1, name: 'v1.0', description: '首个基线', created_by: 1,
    created_by_name: 'Boss', created_at: NOW },
]
const SUMMARY = '已回滚到 v1：恢复 1 个接口、1 个用例；移除了版本之后新增的 1 个接口、1 个用例'

async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null
const rolledBack = vi.fn()
const visible = ref(false)

async function mountHistory() {
  vi.mocked(projectVersionApi.list).mockResolvedValue(VERSIONS as never)
  const pinia = createPinia()
  setActivePinia(pinia)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/')
  await router.isReady()
  const { default: ProjectVersionHistory } = await import('../ProjectVersionHistory.vue')
  const ElementPlus = (await import('element-plus')).default
  visible.value = false          // 先关着，挂载之后再打开：弹窗打开时才会去拉版本列表
  app = createApp({
    setup: () => () => h(ProjectVersionHistory, {
      projectId: 1,
      modelValue: visible.value,
      'onUpdate:modelValue': (value: boolean) => { visible.value = value },
      onRollback: rolledBack,
    }),
  })
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  app.mount(div)
  await nextTick()
  visible.value = true
  // 弹窗挂在 body 下：等两行版本和它们的「回滚」按钮都出来
  await waitFor(() => document.querySelectorAll('.el-table__body .el-button--warning').length === VERSIONS.length)
}

function rollbackButtonOf(versionName: string): HTMLButtonElement {
  const row = [...document.querySelectorAll<HTMLElement>('.el-table__body tr')]
    .find((tr) => tr.textContent?.includes(versionName))
  const button = row?.querySelector<HTMLButtonElement>('.el-button--warning')
  if (!button) throw new Error(`「${versionName}」这一行没有回滚按钮`)
  return button
}

/** 点「v1.0」那一行的回滚并确认；等到请求有结果（成功交给了外层，或失败弹了提示） */
async function rollbackAndConfirm() {
  rollbackButtonOf('v1.0').click()
  await waitFor(() => confirm.mock.calls.length === 1)
  await waitFor(() => rolledBack.mock.calls.length + error.mock.calls.length > 0)
  await nextTick()
}

beforeEach(() => {
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  vi.clearAllMocks()
  confirm.mockResolvedValue('confirm')
  vi.mocked(projectVersionApi.rollback).mockResolvedValue({ message: SUMMARY })
})

afterEach(() => {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('ProjectVersionHistory 回滚', () => {
  it('确认框说全后果：恢复成什么、哪些会被移除、留了退路', async () => {
    await mountHistory()

    rollbackButtonOf('v1.0').click()
    await waitFor(() => confirm.mock.calls.length === 1)

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(confirm.mock.calls[0][0]).toBe(
      '确认回滚到版本「v1（v1.0）」？\n\n接口、用例、分组会恢复成这个版本的样子；版本之后新增的接口和用例会被移除，'
      + '连同它们的数据集、定时任务和执行记录。回滚前会自动保存一个「回滚前快照」，可以再滚回来')
  })

  it('成功：把服务端的回话交给外层（整页刷新后显示），自己不弹提示，关掉弹窗', async () => {
    await mountHistory()

    await rollbackAndConfirm()

    expect(projectVersionApi.rollback).toHaveBeenCalledWith(3)
    expect(rolledBack).toHaveBeenCalledTimes(1)
    expect(rolledBack).toHaveBeenCalledWith(SUMMARY)
    expect(success).not.toHaveBeenCalled()
    expect(visible.value).toBe(false)
  })

  it('用户取消确认：不发请求', async () => {
    await mountHistory()
    confirm.mockRejectedValue('cancel')

    rollbackButtonOf('v1.0').click()
    await waitFor(() => confirm.mock.calls.length === 1)
    await new Promise((r) => setTimeout(r, 50))

    expect(projectVersionApi.rollback).not.toHaveBeenCalled()
    expect(rolledBack).not.toHaveBeenCalled()
  })

  it('被拒绝（比如还有执行没结束）：把服务端说的原因弹出来，不交给外层，弹窗不关', async () => {
    const reason = '项目「订单系统」里正有 1 条执行还没结束（下单链路）：回滚会改动这些用例。'
      + '请等执行结束，或到执行记录中手动终止后再回滚'
    vi.mocked(projectVersionApi.rollback).mockRejectedValue(new Error(reason))
    await mountHistory()

    await rollbackAndConfirm()

    expect(error).toHaveBeenCalledWith(reason)
    expect(rolledBack).not.toHaveBeenCalled()
    expect(success).not.toHaveBeenCalled()
    expect(visible.value).toBe(true)
  })
})
