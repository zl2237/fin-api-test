/** 数据集节点入参的导出 / 导入（纯函数，DatasetManage 的节点页签用）。
 *
 * 「导入请求体」只认值：常量被替换、未配置的字段新增，函数 / SQL / 引用这些非常量参数不动——
 * 它解决的是「给这个节点换一套数据」。要在另一个用例的同名节点上复用同一份入参配置
 * （连取值来源一起），得把节点参数原样搬过去：
 *
 * - 导出：节点在数据集里的全部参数（请求体 / 请求头，每个参数带来源）加出处，打成一份 JSON
 * - 导入：「导入」对话框认出这份 JSON，按参数路径逐个对照当前节点，预览后写入草稿
 *
 * 引用是按画布节点 id 写的：
 * - 指向「导出节点自己」的引用跟着节点走——导入时改写成目标节点的 id
 * - 指向别的节点的引用，目标用例里没有那个节点就跳过这个参数（保持当前值），
 *   免得写入一个悬空引用
 *
 * 节点 id 对得上、变量却对不上（同名节点在不同用例里产出不同）的情况这里管不了，
 * 交给保存时的静态校验报出来。
 */
import type { NodeParams, ParamSource, ParamSpec } from '@/api'

/** 导出 JSON 的标识与版本：识别用 kind，结构有变才升 version */
export const NODE_EXPORT_KIND = 'fin-dataset-node'
export const NODE_EXPORT_VERSION = 1

/** 参数分组（与 NodeParams 的键一致） */
export const PARAM_GROUPS = ['body', 'headers'] as const
export type ParamGroup = (typeof PARAM_GROUPS)[number]
export const PARAM_GROUP_LABEL: Record<ParamGroup, string> = { body: '请求体', headers: '请求头' }

const SOURCE_LABEL: Record<ParamSource, string> = { constant: '常量', func: '函数', ref: '引用', sql: 'SQL', translate: '翻译' }

export interface NodeExportMeta {
  caseName: string
  datasetName: string
  nodeId: string
  nodeLabel?: string | null
  apiName?: string | null
}

export interface NodeExport {
  kind: typeof NODE_EXPORT_KIND
  version: number
  exported_at: string
  case: string
  dataset: string
  node: string
  node_label: string
  api: string
  params: NodeParams
}

export type NodeExportParse =
  /** 不是节点导出：交给请求体解析 */
  | { recognized: false }
  | { recognized: true; export: NodeExport }
  | { recognized: true; error: string }

function isRecord(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === 'object' && !Array.isArray(v)
}

function pad(n: number): string {
  return String(n).padStart(2, '0')
}

// ---------------------------------------------------------------------------
// 导出
// ---------------------------------------------------------------------------

/** 组装一份节点导出。params 深拷贝后放入（调用方之后改草稿不影响已导出的内容）；
 *  空的分组不带，JSON 里不留 "headers": {} 这种空壳 */
export function buildNodeExport(meta: NodeExportMeta, params: NodeParams, now: Date = new Date()): NodeExport {
  const out: NodeExport = {
    kind: NODE_EXPORT_KIND,
    version: NODE_EXPORT_VERSION,
    exported_at: `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`
      + ` ${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`,
    case: meta.caseName,
    dataset: meta.datasetName,
    node: meta.nodeId,
    node_label: meta.nodeLabel || meta.nodeId,
    api: meta.apiName || '',
    params: {},
  }
  for (const group of PARAM_GROUPS) {
    if (params[group] && Object.keys(params[group]).length) {
      out.params[group] = JSON.parse(JSON.stringify(params[group]))
    }
  }
  return out
}

/** 导出的 JSON 文本（2 空格缩进：要给人看、也要能直接粘进「导入」） */
export function serializeNodeExport(exp: NodeExport): string {
  return JSON.stringify(exp, null, 2)
}

/** 导出里各有多少参数（按顶层来源计；嵌在常量里的来源不单列） */
export function countParams(params: NodeParams): { total: number; bySource: Record<ParamSource, number> } {
  const bySource: Record<ParamSource, number> = { constant: 0, func: 0, ref: 0, sql: 0, translate: 0 }
  let total = 0
  for (const group of PARAM_GROUPS) {
    for (const spec of Object.values(params[group] || {})) {
      if (!isRecord(spec) || typeof spec.source !== 'string' || !(spec.source in bySource)) continue
      bySource[spec.source as ParamSource] += 1
      total += 1
    }
  }
  return { total, bySource }
}

/** 导出对话框里的概况：「请求体 12 项、请求头 2 项：常量 9、函数 2、引用 3」；没有参数时为空串 */
export function summarizeParams(params: NodeParams): string {
  const { total, bySource } = countParams(params)
  if (!total) return ''
  const groups = PARAM_GROUPS
    .map((g) => [PARAM_GROUP_LABEL[g], Object.keys(params[g] || {}).length] as const)
    .filter(([, n]) => n > 0)
    .map(([label, n]) => `${label} ${n} 项`)
    .join('、')
  const sources = (Object.keys(bySource) as ParamSource[])
    .map((s) => [SOURCE_LABEL[s], bySource[s]] as const)
    .filter(([, n]) => n > 0)
    .map(([label, n]) => `${label} ${n}`)
    .join('、')
  return `${groups}：${sources}`
}

/** 下载文件名：节点入参_<用例>_<数据集>_<节点>.json（去掉文件名里不能出现的字符） */
export function nodeParamsFilename(exp: NodeExport): string {
  const safe = (s: string): string => s.replace(/[\\/:*?"<>|\r\n]+/g, '_').trim() || '-'
  return `节点入参_${safe(exp.case)}_${safe(exp.dataset)}_${safe(exp.node_label)}.json`
}

// ---------------------------------------------------------------------------
// 识别
// ---------------------------------------------------------------------------

/** 文本是不是节点导出。只有以 { 开头且 kind 对得上的才算——请求体里碰巧有个 kind 字段不受影响；
 *  JSON 解析不了、或根本不是节点导出，都返回「未识别」，交给请求体解析去报错 */
export function parseNodeExport(text: string): NodeExportParse {
  if (!/^\s*\{/.test(text)) return { recognized: false }
  let raw: unknown
  try {
    raw = JSON.parse(text)
  } catch {
    return { recognized: false }
  }
  if (!isRecord(raw) || raw.kind !== NODE_EXPORT_KIND) return { recognized: false }
  if (raw.version !== NODE_EXPORT_VERSION) {
    return { recognized: true, error: `不支持的导出版本（${String(raw.version)}）：请把平台升级到最新后再导入` }
  }
  if (!isRecord(raw.params)) {
    return { recognized: true, error: '导出内容不完整（没有节点参数）：请重新导出' }
  }
  for (const group of PARAM_GROUPS) {
    if (raw.params[group] !== undefined && !isRecord(raw.params[group])) {
      return { recognized: true, error: `导出内容损坏（${PARAM_GROUP_LABEL[group]}不是对象）：请重新导出` }
    }
  }
  const params: Record<string, unknown> = raw.params
  return {
    recognized: true,
    export: {
      kind: NODE_EXPORT_KIND,
      version: NODE_EXPORT_VERSION,
      exported_at: typeof raw.exported_at === 'string' ? raw.exported_at : '',
      case: typeof raw.case === 'string' ? raw.case : '',
      dataset: typeof raw.dataset === 'string' ? raw.dataset : '',
      node: typeof raw.node === 'string' ? raw.node : '',
      node_label: typeof raw.node_label === 'string' ? raw.node_label : '',
      api: typeof raw.api === 'string' ? raw.api : '',
      params: Object.fromEntries(
        PARAM_GROUPS.filter((g) => isRecord(params[g])).map((g) => [g, params[g]])) as NodeParams,
    },
  }
}

// ---------------------------------------------------------------------------
// 引用
// ---------------------------------------------------------------------------

// SQL 占位：{{node_id.var.path}}，与后端 engine/variables.py 的 PLACEHOLDER_RE 一致；
// 节点 id 取第一个点之前的部分（同后端 split_ref）
const PLACEHOLDER_RE = /\{\{([\w.\-]+)\}\}/g

function placeholderNode(placeholder: string): string {
  const dot = placeholder.indexOf('.')
  return dot < 0 ? placeholder : placeholder.slice(0, dot)
}

/** spec 里引用到的全部 (节点 id, 变量路径)。与后端 iter_spec_refs 同一套规则：
 *  ref；func 的引用型入参；SQL 的 {{节点.变量}} 占位；常量容器里内嵌的来源（递归） */
export function iterSpecRefs(spec: unknown): Array<[string, string]> {
  const out: Array<[string, string]> = []
  const walk = (s: unknown): void => {
    if (Array.isArray(s)) {
      s.forEach(walk)
      return
    }
    if (!isRecord(s)) return
    switch (s.source) {
      case 'ref':
        out.push([String(s.node_id ?? ''), String(s.var_path ?? '')])
        break
      case 'func':
        for (const arg of Array.isArray(s.args) ? s.args : []) {
          if (isRecord(arg) && arg.kind === 'ref') out.push([String(arg.node_id ?? ''), String(arg.var_path ?? '')])
        }
        break
      case 'sql':
        for (const m of String(s.sql ?? '').matchAll(PLACEHOLDER_RE)) {
          const node = placeholderNode(m[1])
          out.push([node, m[1].slice(node.length + 1)])
        }
        break
      case 'constant':
        walk(s.value)
        break
      default:
        // 容器（没有来源的 dict）：逐值下钻
        Object.values(s).forEach(walk)
    }
  }
  walk(spec)
  return out
}

/** 把指向 fromNodeId 的引用改写成 toNodeId（返回深拷贝，不动原对象） */
export function retargetRefs(spec: unknown, fromNodeId: string, toNodeId: string): unknown {
  if (Array.isArray(spec)) return spec.map((item) => retargetRefs(item, fromNodeId, toNodeId))
  if (!isRecord(spec)) return spec
  const out: Record<string, unknown> = { ...spec }
  switch (spec.source) {
    case 'ref':
      if (spec.node_id === fromNodeId) out.node_id = toNodeId
      break
    case 'func':
      if (Array.isArray(spec.args)) {
        out.args = spec.args.map((arg) =>
          isRecord(arg) && arg.kind === 'ref' && arg.node_id === fromNodeId ? { ...arg, node_id: toNodeId } : arg)
      }
      break
    case 'sql':
      if (typeof spec.sql === 'string') {
        // 按占位里的节点 id 精确比对：n1 不能误伤 n10
        out.sql = spec.sql.replace(PLACEHOLDER_RE, (whole, placeholder: string) => {
          const node = placeholderNode(placeholder)
          return node === fromNodeId ? `{{${toNodeId}${placeholder.slice(node.length)}}}` : whole
        })
      }
      break
    case 'constant':
      out.value = retargetRefs(spec.value, fromNodeId, toNodeId)
      break
    default:
      for (const [k, v] of Object.entries(spec)) out[k] = retargetRefs(v, fromNodeId, toNodeId)
  }
  return out
}

// ---------------------------------------------------------------------------
// 导入：逐个参数对照当前节点
// ---------------------------------------------------------------------------

export interface NodeImportContext {
  /** 导出时节点的 id：指向它的引用是「本节点」引用 */
  sourceNodeId: string
  targetNodeId: string
  /** 目标用例的画布节点 id */
  nodeIds: ReadonlySet<string>
}

export interface NodeImportRow {
  group: ParamGroup
  path: string
  before?: ParamSpec   // 当前节点该路径的值；没配置过则没有
  after?: ParamSpec    // 导入后的值；被跳过的没有
  action: 'add' | 'replace' | 'same' | 'skip'
  note?: string
}

export interface NodeImportCounts {
  add: number
  replace: number
  same: number
  skip: number
  /** 当前节点有、导出里没有的参数：保持不动 */
  kept: number
}

export interface NodeImportPlan {
  rows: NodeImportRow[]
  /** 导入后的整份参数（应用时整体写回草稿） */
  next: NodeParams
  counts: NodeImportCounts
}

function stableStringify(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(stableStringify).join(',')}]`
  if (isRecord(v)) {
    return `{${Object.keys(v).sort()
      .filter((k) => v[k] !== undefined)
      .map((k) => `${JSON.stringify(k)}:${stableStringify(v[k])}`)
      .join(',')}}`
  }
  return JSON.stringify(v)
}

/** 这个参数引用了哪些目标用例里没有的节点（去重） */
function missingNodes(spec: unknown, ctx: NodeImportContext): string[] {
  const missing = new Set<string>()
  for (const [nodeId] of iterSpecRefs(spec)) {
    const self = ctx.sourceNodeId !== '' && nodeId === ctx.sourceNodeId
    if (self || ctx.nodeIds.has(nodeId)) continue
    missing.add(nodeId || '（未指定节点）')
  }
  return [...missing]
}

/** 把导出的参数对照当前节点逐个定夺：新增 / 替换 / 相同 / 跳过，并给出导入后的整份参数。
 *  不改动传入的两个对象。 */
export function planNodeImport(target: NodeParams, incoming: NodeParams, ctx: NodeImportContext): NodeImportPlan {
  const rows: NodeImportRow[] = []
  const counts: NodeImportCounts = { add: 0, replace: 0, same: 0, skip: 0, kept: 0 }
  // 只带当前节点或导出里有的分组：目标原本没有请求头就不给它凭空添一个空对象
  const next: NodeParams = {}
  for (const group of PARAM_GROUPS) {
    if (target[group] || incoming[group]) next[group] = { ...(target[group] || {}) }
  }
  const seen: Record<ParamGroup, Set<string>> = { body: new Set(), headers: new Set() }
  for (const group of PARAM_GROUPS) {
    const current = next[group]
    if (!current || !incoming[group]) continue
    for (const [path, rawSpec] of Object.entries(incoming[group] || {})) {
      seen[group].add(path)
      if (!isRecord(rawSpec) || typeof rawSpec.source !== 'string') {
        rows.push({ group, path, before: current[path], action: 'skip', note: '格式不对，已跳过' })
        counts.skip += 1
        continue
      }
      const missing = missingNodes(rawSpec, ctx)
      if (missing.length) {
        rows.push({
          group, path, before: current[path], action: 'skip',
          note: `引用了本用例没有的节点 ${missing.join('、')}，保持当前值`,
        })
        counts.skip += 1
        continue
      }
      // 导出里没写节点 id 时无从判断哪条是「本节点」引用：原样照搬（不完整的引用上面已按缺失节点跳过）
      const after = (ctx.sourceNodeId
        ? retargetRefs(rawSpec, ctx.sourceNodeId, ctx.targetNodeId) : rawSpec) as ParamSpec
      const before = current[path]
      const action: NodeImportRow['action'] = before === undefined ? 'add'
        : stableStringify(before) === stableStringify(after) ? 'same' : 'replace'
      if (action !== 'same') current[path] = after
      rows.push({ group, path, before, after, action })
      counts[action] += 1
    }
  }
  for (const group of PARAM_GROUPS) {
    for (const path of Object.keys(next[group] || {})) {
      if (!seen[group].has(path)) counts.kept += 1
    }
  }
  return { rows, next, counts }
}
