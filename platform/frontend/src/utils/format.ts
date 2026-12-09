/** ISO 时间串 → 'YYYY-MM-DD HH:mm:ss'（T→空格，截 19 位）；空值返回 '—' */
export function formatTime(v?: string | null): string {
  if (!v) return '—'
  return v.replace('T', ' ').slice(0, 19)
}

/**
 * ISO 时间串 → 相对时间（'刚刚' / '3 分钟前' / '2 小时前' / '昨天 14:20' / '3 天前' / '03-12'）。
 * GitHub 风格列表时间：一眼看出「多久前」，绝对时间由调用方放 title/tooltip。
 * 超过 180 天的旧记录直接返回日期，避免「243 天前」这类无意义表达。
 */
export function formatRelativeTime(v?: string | null): string {
  if (!v) return '—'
  const t = new Date(v).getTime()
  if (Number.isNaN(t)) return formatTime(v)
  const diff = Date.now() - t
  const min = 60_000, hour = 60 * min, day = 24 * hour
  if (diff < min) return '刚刚'
  if (diff < hour) return `${Math.floor(diff / min)} 分钟前`
  if (diff < day) return `${Math.floor(diff / hour)} 小时前`
  if (diff < 2 * day) {
    const h = new Date(v)
    const hm = `${String(h.getHours()).padStart(2, '0')}:${String(h.getMinutes()).padStart(2, '0')}`
    return `昨天 ${hm}`
  }
  if (diff < 7 * day) return `${Math.floor(diff / day)} 天前`
  if (diff < 180 * day) {
    const d = new Date(v)
    return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
  }
  return formatTime(v).slice(0, 10)
}

/** 执行状态 → el-tag type（null/加载中为 info；skipped 为 info；blocked/进行中为 warning；其余一律 danger） */
export function execStatusType(s?: string): 'success' | 'warning' | 'danger' | 'info' {
  if (s === 'success') return 'success'
  // 进行中（排队中 / 执行中）同为琥珀：都还活着、会自己往下走，细分状态由文案区分
  if (isExecutionActive(s)) return 'warning'
  if (s === 'blocked') return 'warning'
  if (s === 'skipped' || s === 'terminated' || s == null) return 'info'
  // failed / interrupted 同按 danger：对用户都是「没通过」，文案区分
  return 'danger'
}

/** 执行状态 → 中文文案（未知状态原样展示，null 为 '-'） */
export function execStatusText(s?: string): string {
  if (s === 'success') return '通过'
  if (s === 'running') return '执行中'
  if (s === 'failed') return '失败'
  if (s === 'blocked') return '阻断'
  if (s === 'skipped') return '跳过'
  if (s === 'terminated') return '已终止'
  if (s === 'queued') return '排队中'
  if (s === 'interrupted') return '已中断'
  return s ?? '-'
}

/**
 * 执行记录「进行中」判定：queued（已受理，等待执行线程）与 running（执行中）。
 * 两者对前端是同一种状态——还没出结果：轮询续排、「是否还有在跑的记录」一律走这里，
 * 不要再写 `status === 'running'`（排队中的记录会被当成已结束，轮询在排队阶段就停了）。
 * 其余都是终态：success 通过；failed / interrupted 未通过（可断点续跑）；terminated 中性收尾。
 */
export function isExecutionActive(status?: string | null): boolean {
  return status === 'queued' || status === 'running'
}

/**
 * 用例列表「执行结果」列（last_exec_status，执行终态的回写）的排序权重：
 * 通过 → 失败 → 已中断 → 已终止，其余（从未执行 / 未知）排最后。
 * 已中断紧挨失败：都是没跑完，升序时和失败一起排在通过之后被优先看到。
 */
export function execStatusRank(status?: string | null): number {
  if (status === 'success') return 0
  if (status === 'failed') return 1
  if (status === 'interrupted') return 2
  if (status === 'terminated') return 3
  return 4
}

/**
 * 导出文件名时间戳：'YYYYMMDDHHmmss'（本地时区）。
 * 历史上曾在多个视图各复制一份，收敛于此（当前消费方：CaseList 导出）。
 */
export function fileTimestamp(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return (
    `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}` +
    `${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`
  )
}
export default { formatTime, formatRelativeTime, execStatusType, execStatusText, isExecutionActive, execStatusRank, fileTimestamp }
