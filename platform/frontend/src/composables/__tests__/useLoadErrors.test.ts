import { describe, expect, it } from 'vitest'
import { useLoadErrors } from '../useLoadErrors'

/**
 * useLoadErrors：列表页页面级错误（列表 / 分组树分开记）。
 * 重点：分组加载失败后，列表单独重载成功不能把提示冲掉——否则分组树继续空着却没有任何提示。
 */
describe('useLoadErrors', () => {
  it('初始无错误', () => {
    const s = useLoadErrors()
    expect(s.listError.value).toBe('')
    expect(s.groupsError.value).toBe('')
  })

  it('分组加载失败：提示带上「分组」二字与后端原因', () => {
    const s = useLoadErrors()
    s.failGroups('分组服务暂时不可用')
    expect(s.groupsError.value).toBe('分组加载失败：分组服务暂时不可用')
    expect(s.listError.value).toBe('') // 不占用列表错误位：列表仍照常展示
  })

  it('没有原因时给出兜底文案', () => {
    const s = useLoadErrors()
    s.failGroups()
    expect(s.groupsError.value).toBe('分组加载失败：请稍后重试')
    s.failList()
    expect(s.listError.value).toBe('加载失败')
  })

  it('分组失败后列表单独重载成功：分组提示保留（分组树还空着）', () => {
    const s = useLoadErrors()
    s.failGroups('分组服务暂时不可用')
    s.resetList() // load() 开头
    // …列表请求成功，不调用 failList
    expect(s.listError.value).toBe('')
    expect(s.groupsError.value).toBe('分组加载失败：分组服务暂时不可用')
  })

  it('列表重载成功：清掉列表自己的旧错误', () => {
    const s = useLoadErrors()
    s.failList('网络异常')
    s.resetList()
    expect(s.listError.value).toBe('')
  })

  it('列表错误与分组错误互不影响（各自恢复各自清）', () => {
    const s = useLoadErrors()
    s.failGroups('分组服务暂时不可用')
    s.failList('网络异常')
    s.resetList()
    expect(s.groupsError.value).toBe('分组加载失败：分组服务暂时不可用')

    s.failList('网络异常')
    s.clearGroups()
    expect(s.listError.value).toBe('网络异常')
    expect(s.groupsError.value).toBe('')
  })

  it('分组重载成功：提示消失', () => {
    const s = useLoadErrors()
    s.failGroups('分组服务暂时不可用')
    s.clearGroups()
    expect(s.groupsError.value).toBe('')
  })

  it('各实例互不串状态', () => {
    const a = useLoadErrors()
    const b = useLoadErrors()
    a.failList('网络异常')
    a.failGroups('x')
    expect(b.listError.value).toBe('')
    expect(b.groupsError.value).toBe('')
  })
})
