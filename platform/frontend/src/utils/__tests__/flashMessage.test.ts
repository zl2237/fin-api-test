import { describe, it, expect, beforeEach } from 'vitest'
import { stashFlashMessage, takeFlashMessage } from '../flashMessage'

describe('flashMessage：跨整页刷新带过去的提示', () => {
  beforeEach(() => sessionStorage.clear())

  it('存进去的话下一次取得到，取过就清掉', () => {
    stashFlashMessage('已回滚到 v1：恢复 1 个接口、1 个用例', 1_000)

    expect(takeFlashMessage(2_000)).toBe('已回滚到 v1：恢复 1 个接口、1 个用例')
    expect(takeFlashMessage(2_000)).toBeNull()
  })

  it('没有存过就是没有', () => {
    expect(takeFlashMessage()).toBeNull()
  })

  it('放得太久的不显示：刷新后停在登录页、过一会儿才进来的那种', () => {
    stashFlashMessage('已回滚到 v1', 1_000)

    expect(takeFlashMessage(1_000 + 61_000)).toBeNull()
    expect(sessionStorage.getItem('fin_flash_message')).toBeNull()   // 过期的也清掉，不留到下次
  })

  it('读不出来的内容不当成提示', () => {
    sessionStorage.setItem('fin_flash_message', '{不是 JSON')

    expect(takeFlashMessage()).toBeNull()
  })
})
