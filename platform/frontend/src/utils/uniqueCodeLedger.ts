/**
 * 跨批次去重账本（localStorage）：记住本浏览器里已生成过的码，下次生成整体避开。
 *
 * 边界（设计取舍，改前先读）：
 * - 作用域 = 浏览器 Profile × 站点源。换浏览器/换电脑/清站点数据后记录不共享——
 *   需要全团队共用一本账时应改服务端存储，替换本模块即可（生成内核不依赖它）。
 * - 容量：localStorage 同源配额有限，且被平台其他记忆（主题/项目/分组展开态）共用。
 *   写爆会让那些不带 try/catch 的写入直接抛错，所以账本自设上限、撞配额即降预算，
 *   并从最早的记录开始淘汰。
 * - 多标签页：生成前由页面调 reload() 重读存储（内存不跨生成常驻），把并发写窗口
 *   压到单次生成期间。
 */

export const LEDGER_KEY = 'toolbox:unique-code:issued'
/** 累计被淘汰的已发码条数（>0 即账本写过满，页面据此提示最早的码不再参与去重） */
export const LEDGER_EVICTED_KEY = 'toolbox:unique-code:evicted'

/** 账本字符数上限：Chromium 系 localStorage 约 520 万字符，留足余量给平台其他记忆 */
export const LEDGER_MAX_CHARS = 3_000_000

export type LedgerStatus = 'ok' | 'full' | 'unavailable'

export interface StorageLike {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
}

/** localStorage 被禁用（隐私模式/组策略）时连访问都会抛错 */
export function getLedgerStorage(): StorageLike | null {
  try {
    return window.localStorage
  } catch {
    return null
  }
}

/** storage 事件过滤用：只关心账本自己的两个键 */
export function isLedgerKey(key: string | null): boolean {
  return key === LEDGER_KEY || key === LEDGER_EVICTED_KEY
}

/** 从最新一条往前数，预算内能装下多少条（每条含 1 个换行分隔符） */
function fittingSuffix(codes: string[], budget: number): number {
  let used = 0
  for (let i = codes.length - 1; i >= 0; i--) {
    used += codes[i].length + 1
    if (used > budget) return codes.length - 1 - i
  }
  return codes.length
}

export class UniqueCodeLedger {
  /** 已发码集合（与存储同步；生成时整体避开） */
  readonly codes = new Set<string>()
  private storage: StorageLike | null
  private evicted = 0
  private budget: number
  /** 预算下限：连这点都写不进说明存储实际不可用，不再重试 */
  private readonly minBudget: number

  constructor(storage: StorageLike | null, opts: { maxChars?: number } = {}) {
    this.storage = storage
    this.budget = opts.maxChars ?? LEDGER_MAX_CHARS
    this.minBudget = Math.max(1, Math.floor(this.budget / 30))
    this.reload()
  }

  get available(): boolean {
    return this.storage !== null
  }

  get size(): number {
    return this.codes.size
  }

  /** 累计被淘汰的已发码条数 */
  get evictedCount(): number {
    return this.evicted
  }

  get status(): LedgerStatus {
    if (!this.storage) return 'unavailable'
    return this.evicted > 0 ? 'full' : 'ok'
  }

  /** 以存储为准重读（别的标签页可能写过） */
  reload(): void {
    this.codes.clear()
    this.evicted = 0
    if (!this.storage) return
    try {
      const raw = this.storage.getItem(LEDGER_KEY) ?? ''
      if (raw) {
        for (const code of raw.split('\n')) if (code) this.codes.add(code)
      }
      this.evicted = Number(this.storage.getItem(LEDGER_EVICTED_KEY)) || 0
    } catch {
      // 读都读不了：按不可用处理，页面退化为「仅批次内不重复」
      this.storage = null
    }
  }

  /** 记入新码并写回存储。evictedNow = 本次写回淘汰的条数（>0 时页面应提示） */
  append(codes: Iterable<string>): { evictedNow: number } {
    for (const code of codes) this.codes.add(code)
    return this.persist()
  }

  clear(): void {
    this.codes.clear()
    this.evicted = 0
    if (!this.storage) return
    try {
      this.storage.removeItem(LEDGER_KEY)
      this.storage.removeItem(LEDGER_EVICTED_KEY)
    } catch {
      this.storage = null
    }
  }

  /**
   * 写回存储。按预算保留最新的记录，超预算或撞配额（抛错）时收紧预算重试：
   * 自设上限是第一道闸，真实配额比它小则由重试兜底并记住收紧后的预算。
   */
  private persist(): { evictedNow: number } {
    if (!this.storage) return { evictedNow: 0 }
    const all = [...this.codes]
    let budget = this.budget
    for (;;) {
      const dropCount = all.length - fittingSuffix(all, budget)
      try {
        this.storage.setItem(LEDGER_KEY, all.slice(dropCount).join('\n'))
        this.storage.setItem(LEDGER_EVICTED_KEY, String(this.evicted + dropCount))
        this.evicted += dropCount
        for (let i = 0; i < dropCount; i++) this.codes.delete(all[i])
        this.budget = budget
        return { evictedNow: dropCount }
      } catch {
        if (dropCount >= all.length || budget <= this.minBudget) {
          // 连下限预算都写不进：存储实际不可用。内存集合保留，本页内仍可去重
          this.storage = null
          return { evictedNow: 0 }
        }
        budget = Math.max(this.minBudget, Math.floor(budget * 0.6))
      }
    }
  }
}
