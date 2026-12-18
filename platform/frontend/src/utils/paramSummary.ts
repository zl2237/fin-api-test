/** 四来源参数徽标的摘要（纯函数，ParamSourceBadge 用 v-html 渲染其返回值）。
 *
 *  返回值是 HTML 片段，因此所有来自用户的数据——常量值、节点名、变量路径、函数名、
 *  入参名与入参值——拼入前必须经 escapeHtml。2026-12-08 之前「函数」分支漏了转义：
 *  入参值里写一段 <img onerror>，任何打开该数据集页的人浏览器里都会执行它。 */
import { funcMeta } from '@/constants/funcRegistry'
import type { ParamSpec } from '@/api'

export interface ParamSummaryOptions {
  /** 字段类型为 file：常量摘要显示「文件#ID」 */
  fileField?: boolean
  /** 节点 id → 节点中文名（引用摘要用；查不到回退节点 id） */
  refLabels?: Record<string, string>
  /** 常量容器（对象/数组）的文本化；组件侧带缓存，避免全表重渲染时重复 stringify */
  containerText?: (value: object) => string
  /** 摘要最大字符数，超出截断并加省略号 */
  max?: number
}

const SUMMARY_MAX = 42

export function escapeHtml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function stringifyValue(v: unknown): string {
  if (v === undefined || v === null) return ''
  if (typeof v === 'object') {
    try {
      return JSON.stringify(v) ?? ''
    } catch {
      return String(v)
    }
  }
  return String(v)
}

export function buildParamSummary(spec: ParamSpec, opts: ParamSummaryOptions = {}): string {
  const max = opts.max ?? SUMMARY_MAX
  const cut = (t: string): string => (t.length > max ? escapeHtml(t.slice(0, max)) + '<i>…</i>' : escapeHtml(t))
  const dim = (text: string): string => `<span class="psb-dim">${escapeHtml(text)}</span>`
  const bold = (inner: string): string => `<b>${inner}</b>`

  if (spec.source === 'constant') {
    const v = spec.value
    if (v === '' || v === null || v === undefined) return dim('（空）')
    const text = typeof v === 'object' ? (opts.containerText ? opts.containerText(v) : stringifyValue(v)) : stringifyValue(v)
    if (opts.fileField) return `${dim('文件')}${bold('#' + cut(text))}`
    return cut(text)
  }
  if (spec.source === 'ref') {
    const who = opts.refLabels?.[spec.node_id || ''] || spec.node_id || '?'
    const arr = spec.as_array ? ` ${dim('[包数组]')}` : ''
    return `${bold(cut(who) + dim('.') + cut(spec.var_path || '?'))}${arr}`
  }
  if (spec.source === 'func') {
    // 注册表里的 label 是我们自己的文案，函数名与入参是用户数据：一并转义
    const label = funcMeta(spec.func || '')?.label || spec.func || '?'
    const args = (spec.args || [])
      .map((a) => (a.kind === 'ref' ? `${a.name}=ref` : `${a.name}=${stringifyValue(a.value)}`))
      .join(', ')
    return `${bold(cut(label))} ${dim(`(${args})`)}`
  }
  if (spec.source === 'sql') {
    const col = spec.column ? ` → ${escapeHtml(spec.column)}` : ''
    return `${bold('SQL')}${col} ${dim(cut((spec.sql || '').replace(/\s+/g, ' ')))}`
  }
  if (spec.source === 'translate') {
    const v = stringifyValue(spec.value)
    const from = (spec.map && Object.keys(spec.map).length)
      ? dim(`(${Object.keys(spec.map).length} 项映射)`)
      : (spec.ref ? `${dim('←')} ${bold(cut(opts.refLabels?.[spec.ref.node_id || ''] || spec.ref.node_id || '?') + dim('.') + cut(spec.ref.var_path || '?'))}` : dim('（未配置映射）'))
    return `${bold(cut(v || '（空）'))} ${from}`
  }
  return ''
}
