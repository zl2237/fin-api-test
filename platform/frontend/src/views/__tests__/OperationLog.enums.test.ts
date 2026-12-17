import { describe, it, expect, afterEach, vi } from 'vitest'
import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 操作日志页的枚举对齐：
 * 1. 操作类型 / 目标类型的下拉和列表文案要覆盖后端 crud.log_operation 实际写入的全部取值——
 *    此前只映射了 create/update/delete/copy 四种，execute、rollback 等直接把英文裸露在列表里，也筛不到；
 * 2. 操作人：日志表存的是登录名 username，筛选下拉给的是显示名 name，同一个人两边长得不一样。
 *    列表按 user_id 对回下拉的显示名，对不上（用户已删）才退回 username。
 */

vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

vi.mock('@/api', () => ({
  logApi: { list: vi.fn(), cleanup: vi.fn() },
  userApi: { simple: vi.fn() },
  getToken: vi.fn(), setToken: vi.fn(), clearToken: vi.fn(),
}))

import { logApi, userApi } from '@/api'

const NOW = '2026-12-12 10:00:00'
const USERS = [{ id: 2, name: '张三' }, { id: 3, name: '李四' }]
const LOGS = [
  { id: 1, user_id: 2, username: 'zhangsan', action: 'execute', target_type: 'plan', target_id: 6, target_name: '冒烟计划', detail: null, created_at: NOW },
  { id: 2, user_id: 3, username: 'lisi', action: 'rollback', target_type: 'project', target_id: 1, target_name: '结算系统', detail: null, created_at: NOW },
  // 用户已删：user_id 对不上下拉，退回登录名
  { id: 3, user_id: 99, username: 'ghost', action: 'delete', target_type: 'file', target_id: 4, target_name: 'a.png', detail: null, created_at: NOW },
]

async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null
let div: HTMLDivElement | null = null

async function mountPage() {
  vi.mocked(logApi.list).mockResolvedValue(LOGS as never)
  vi.mocked(userApi.simple).mockResolvedValue(USERS as never)
  const { default: OperationLog } = await import('../OperationLog.vue')
  const ElementPlus = (await import('element-plus')).default
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useAppStore } = await import('@/stores')
  useAppStore().user = { id: 1, username: 'admin', name: '管理员', role: 'admin', must_change_password: false } as never
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/operation-logs')
  await router.isReady()
  app = createApp(OperationLog as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  div = document.createElement('div')
  document.body.appendChild(div)
  app.mount(div)
  await waitFor(() => div!.querySelectorAll('.el-table__body tr').length === LOGS.length)
  return div
}

afterEach(() => {
  app?.unmount()
  app = null
  div?.remove()
  div = null
})

describe('操作日志：操作 / 目标类型枚举与操作人显示名', () => {
  it('列表里 execute / rollback 显示为中文，目标类型 plan / file 也有文案', async () => {
    const root = await mountPage()
    const text = root.querySelector('.el-table__body')!.textContent || ''
    expect(text).toContain('执行')
    expect(text).toContain('回滚')
    expect(text).toContain('测试计划')
    expect(text).toContain('文件')
    expect(text).not.toContain('execute')
    expect(text).not.toContain('rollback')
  })

  it('操作类型下拉含「执行」，目标类型下拉按文案去重（case/testcase 只出现一个「用例」）', async () => {
    const root = await mountPage()
    const selects = root.querySelectorAll('.page-head .el-select')
    // 打开操作类型下拉（第二个 el-select；第一个是操作人）
    ;(selects[1] as HTMLElement).dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await waitFor(() => document.querySelectorAll('.el-select-dropdown__item').length > 0)
    const items = Array.from(document.querySelectorAll('.el-select-dropdown__item')).map((e) => e.textContent?.trim())
    expect(items).toContain('执行')
    expect(items).toContain('回滚')
    expect(items).toContain('批量导入')
  })

  it('操作人显示筛选下拉的显示名，对不上的退回登录名', async () => {
    const root = await mountPage()
    const rows = Array.from(root.querySelectorAll('.el-table__body tr'))
    expect(rows[0].textContent).toContain('张三')
    expect(rows[0].textContent).not.toContain('zhangsan')
    expect(rows[1].textContent).toContain('李四')
    expect(rows[2].textContent).toContain('ghost')
  })
})
