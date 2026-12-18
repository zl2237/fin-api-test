import { describe, it, expect, beforeEach } from 'vitest'
import {
  constantKeys, constantParams, initSelection, exportPayload, readSelection, saveSelection,
} from '../excelExportSelection'
import type { DatasetNodeView } from '@/api'

/** 自选导出清单的本地记忆：勾选初始化（记忆 ∩ 当前常量键 / 无记忆全选）、保存回读、导出载荷。 */

function node(id: string, body: Record<string, any>, fields: any[] = []): DatasetNodeView {
  return { node_id: id, label: id, fields, params: { body } } as any
}

const N1 = node('n1', {
  order_no: { source: 'constant', value: 'ON1' },
  amount: { source: 'ref', node_id: 'x', var_path: 'v' },
  put_amount: { source: 'constant', value: 100 },
}, [
  { key: 'order_no', label: '订单号' },
  { key: 'put_amount', label: '金额' },
])
const N2 = node('n2', { amount: { source: 'sql', sql: 'select 1' } })

beforeEach(() => localStorage.clear())

describe('constantKeys / constantParams', () => {
  it('只认 constant 来源的 body 键，并带出接口字段中文名', () => {
    expect(constantKeys(N1)).toEqual(['order_no', 'put_amount'])
    expect(constantParams(N1)).toEqual([
      { key: 'order_no', label: '订单号' },
      { key: 'put_amount', label: '金额' },
    ])
    expect(constantKeys(N2)).toEqual([])
  })
})

describe('initSelection', () => {
  it('无记忆 = 全选（含无参数节点为空数组）', () => {
    expect(initSelection([N1, N2], null)).toEqual({ n1: ['order_no', 'put_amount'], n2: [] })
  })

  it('有记忆 = 记忆 ∩ 当前常量键：契约新增的键缺省不勾，已删的键自然丢弃', () => {
    const saved = { n1: ['order_no', 'ghost'], n2: [] }
    expect(initSelection([N1, N2], saved)).toEqual({ n1: ['order_no'], n2: [] })
  })
})

describe('saveSelection / readSelection（按数据集分槽）', () => {
  it('保存后原样回读；未保存的数据集返回 null', () => {
    saveSelection(7, { n1: ['order_no'] })
    expect(readSelection(7)).toEqual({ n1: ['order_no'] })
    expect(readSelection(8)).toBeNull()
  })

  it('存储损坏时按无记忆处理（不抛错）', () => {
    localStorage.setItem('fin_ds_excel_export', '{broken')
    expect(readSelection(7)).toBeNull()
  })
})

describe('exportPayload', () => {
  it('深拷贝勾选：改副本不影响原勾选状态', () => {
    const picked = { n1: ['a', 'b'], n2: [] }
    const payload = exportPayload(picked)
    payload.n1.push('c')
    expect(picked.n1).toEqual(['a', 'b'])
    expect(payload.n2).toEqual([]) // 空 = 该节点全部不导出
  })
})
