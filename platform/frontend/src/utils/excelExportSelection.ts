/**
 * 导出 Excel 自选清单的本地记忆（按数据集记「上次勾选」，localStorage: fin_ds_excel_export）。
 *
 * 纯函数收敛：读取 / 保存 / 由参数视图初始化勾选 / 生成导出载荷——组件只做渲染与事件。
 * 记忆按数据集分槽：同一数据集的常量参数集合随契约变化，初始勾选 = 记忆 ∩ 当前常量键
 * （契约新增的键缺省不勾，用户想导出再勾；没有记忆 = 全选，首次导出与旧行为一致）。
 */
import type { DatasetNodeView } from '@/api'

export type ExportSelection = Record<string, string[]>

const STORAGE_KEY = 'fin_ds_excel_export'

/** 节点的可填参数键（constant + translate 的 body 字段；ref/func/sql 不是可填值，不进 Excel） */
export function constantKeys(node: DatasetNodeView): string[] {
  const body = node.params?.body || {}
  return Object.keys(body).filter((k) => ['constant', 'translate'].includes(body[k]?.source))
}

/** 节点的常量参数（键 + 接口字段中文名，展示用） */
export function constantParams(node: DatasetNodeView): { key: string; label: string }[] {
  const fields = node.fields || []
  return constantKeys(node).map((key) => ({
    key,
    label: fields.find((f) => f.key === key)?.label || '',
  }))
}

function readAll(): Record<string, ExportSelection> {
  try {
    const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}')
    return raw && typeof raw === 'object' ? raw : {}
  } catch {
    return {} // 损坏数据忽略，按无记忆处理
  }
}

/** 该数据集的上次勾选；从未导出过返回 null（调用方按全选初始化） */
export function readSelection(datasetId: number): ExportSelection | null {
  const sel = readAll()[String(datasetId)]
  return sel && typeof sel === 'object' ? sel : null
}

export function saveSelection(datasetId: number, sel: ExportSelection): void {
  try {
    const all = readAll()
    all[String(datasetId)] = sel
    localStorage.setItem(STORAGE_KEY, JSON.stringify(all))
  } catch {
    /* 存储失败忽略：不影响本次导出 */
  }
}

/** 初始勾选：有记忆 = 记忆 ∩ 当前常量键；无记忆 = 全选 */
export function initSelection(nodes: DatasetNodeView[], saved: ExportSelection | null): ExportSelection {
  const out: ExportSelection = {}
  for (const n of nodes) {
    const keys = constantKeys(n)
    out[n.node_id] = saved ? keys.filter((k) => (saved[n.node_id] || []).includes(k)) : keys
  }
  return out
}

/** 导出载荷：深拷贝勾选（后端 selected = {"节点ID": [字段路径]}；空数组 = 该节点全部不导出） */
export function exportPayload(picked: ExportSelection): ExportSelection {
  const out: ExportSelection = {}
  for (const [nid, keys] of Object.entries(picked)) {
    if (Array.isArray(keys)) out[nid] = [...keys]
  }
  return out
}
