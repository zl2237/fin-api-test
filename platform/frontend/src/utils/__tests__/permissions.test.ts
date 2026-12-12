import { describe, it, expect, beforeEach, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

/**
 * 项目归属（和后端 auth.can_manage_project 同口径）：删除项目 / 环境、管理项目的 API 密钥、
 * 清理项目的执行记录，只有管理员或项目的创建人能做。界面按同一个规则决定给不给入口。
 */
vi.mock('@/api', () => ({
  authApi: {}, projectApi: {}, envApi: {}, dictApi: {},
  getToken: vi.fn(), setToken: vi.fn(), clearToken: vi.fn(),
}))

import { useAppStore } from '@/stores'
import { canManageProject } from '@/utils/permissions'

const ME = 2

beforeEach(() => {
  setActivePinia(createPinia())
})

function signIn(role: 'admin' | 'member') {
  useAppStore().user = { id: ME, username: 'me', name: '我', role, must_change_password: false } as never
}

describe('canManageProject', () => {
  it('没登录：什么都不让做', () => {
    expect(canManageProject({ owner_id: ME })).toBe(false)
  })

  it('管理员：任何项目都行，项目不存在也行', () => {
    signIn('admin')
    expect(canManageProject({ owner_id: 99 })).toBe(true)
    expect(canManageProject(null)).toBe(true)
  })

  it('普通成员：只有自己是创建人的项目', () => {
    signIn('member')
    expect(canManageProject({ owner_id: ME, created_by: 99 })).toBe(true)
    expect(canManageProject({ owner_id: 99, created_by: ME })).toBe(false)     // 归属以 owner_id 为准
    expect(canManageProject({ owner_id: 5, created_by: 5 })).toBe(false)
  })

  it('归属还没记上的项目（迁移之后、重启之前旧代码建的）：看创建人', () => {
    signIn('member')
    expect(canManageProject({ owner_id: null, created_by: ME })).toBe(true)
    expect(canManageProject({ created_by: ME })).toBe(true)
    expect(canManageProject({ owner_id: null, created_by: 7 })).toBe(false)
  })

  it('环境没有归属项目：只有管理员能删', () => {
    signIn('member')
    expect(canManageProject(null)).toBe(false)
  })
})
