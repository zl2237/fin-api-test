import { beforeEach, describe, expect, it, vi } from 'vitest'
import { caseApi } from '@/api'

vi.mock('@/api', () => ({
  caseApi: {
    get: vi.fn(),
    execute: vi.fn(),
    batchExecute: vi.fn(),
  },
}))

import { quickRun, quickRunLocation, quickRunMessage } from '../runCase'

const getMock = caseApi.get as unknown as ReturnType<typeof vi.fn>
const executeMock = caseApi.execute as unknown as ReturnType<typeof vi.fn>
const batchMock = caseApi.batchExecute as unknown as ReturnType<typeof vi.fn>

beforeEach(() => {
  vi.clearAllMocks()
})

describe('quickRun（首页快速执行 / 报告页重新执行）', () => {
  it('未绑定数据集：单次执行，直达报告', async () => {
    getMock.mockResolvedValue({ id: 7, bound_dataset_ids: [] })
    executeMock.mockResolvedValue({ id: 900 })

    const result = await quickRun(7)

    expect(result).toEqual({ kind: 'single', recordIds: [900], reportId: 900 })
    expect(batchMock).not.toHaveBeenCalled()
    expect(quickRunMessage(result)).toBe('已开始执行，正在跳转报告')
    expect(quickRunLocation(7, result)).toBe('/reports/900')
  })

  it('绑定多套数据集：走批量执行（全部绑定集各跑一次），到执行记录——此前这里必然 400', async () => {
    getMock.mockResolvedValue({ id: 8, bound_dataset_ids: [3, 4, 5] })
    batchMock.mockResolvedValue([{ id: 901 }, { id: 902 }, { id: 903 }])

    const result = await quickRun(8)

    expect(executeMock).not.toHaveBeenCalled()
    expect(batchMock).toHaveBeenCalledWith([8]) // 不传 counts：后端按全部绑定数据集展开
    expect(result.kind).toBe('datasets')
    expect(result.recordIds).toEqual([901, 902, 903])
    expect(quickRunMessage(result)).toBe('已开始执行（3 套数据并行），正在跳转执行记录')
    expect(quickRunLocation(8, result)).toEqual({ path: '/executions', query: { case_id: 8 } })
  })

  it('绑定一套数据集：同样走批量执行，提示不提并行套数', async () => {
    getMock.mockResolvedValue({ id: 9, bound_dataset_ids: [1] })
    batchMock.mockResolvedValue([{ id: 904 }])

    const result = await quickRun(9)

    expect(result.kind).toBe('datasets')
    expect(quickRunMessage(result)).toBe('已开始执行，正在跳转执行记录')
  })

  it('老数据没有绑定字段：按未绑定处理', async () => {
    getMock.mockResolvedValue({ id: 10 })
    executeMock.mockResolvedValue({ id: 905 })

    const result = await quickRun(10)

    expect(result.kind).toBe('single')
  })

  it('后端拒绝（如未绑定环境）：异常原样抛出，由调用方提示', async () => {
    getMock.mockRejectedValue(new Error('用例不存在'))

    await expect(quickRun(404)).rejects.toThrow('用例不存在')
  })
})
