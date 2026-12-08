/** 「一键执行」的两个轻入口——首页「快速执行」、报告页「重新执行」——共用的分流逻辑。
 *
 *  用例未绑定数据集：单次执行，直达报告。
 *  用例绑定了数据集（一套或多套）：全部绑定数据集各执行一次，到该用例的执行记录里看结果。
 *
 *  背景：这两处此前一律调单次执行接口。绑定了多套数据集的用例必然被后端拒绝
 *  （单次执行要求显式指定数据集），用户看到的是一句写给开发者看的报错
 *  「请显式指定 dataset_id」。用例列表页有自己的数据集确认面板与轮询反馈，不走这里。
 */
import type { RouteLocationRaw } from 'vue-router'
import { caseApi } from '@/api'

export interface QuickRunResult {
  /** single = 未绑定数据集（单次执行）；datasets = 绑定了数据集（全部绑定集各跑一次） */
  kind: 'single' | 'datasets'
  recordIds: number[]
  /** 仅 single：本次执行的记录 id，可直达报告 */
  reportId: number | null
}

export async function quickRun(caseId: number): Promise<QuickRunResult> {
  const detail = await caseApi.get(caseId)
  const boundIds = (detail.bound_dataset_ids || []).filter((id): id is number => typeof id === 'number')
  if (!boundIds.length) {
    const record = await caseApi.execute(caseId)
    return { kind: 'single', recordIds: [record.id], reportId: record.id }
  }
  // 批量执行不传 counts：每个用例按「全部绑定的数据集」各展开一条，并行提交
  const records = await caseApi.batchExecute([caseId])
  return { kind: 'datasets', recordIds: records.map((r) => r.id), reportId: null }
}

/** 执行提交成功后的提示文案 */
export function quickRunMessage(result: QuickRunResult): string {
  if (result.kind === 'single') return '已开始执行，正在跳转报告'
  const n = result.recordIds.length
  return n > 1 ? `已开始执行（${n} 套数据并行），正在跳转执行记录` : '已开始执行，正在跳转执行记录'
}

/** 执行提交成功后的跳转目标：单次执行到报告，多套数据到该用例的执行记录 */
export function quickRunLocation(caseId: number, result: QuickRunResult): RouteLocationRaw {
  if (result.kind === 'single' && result.reportId !== null) return `/reports/${result.reportId}`
  return { path: '/executions', query: { case_id: caseId } }
}
