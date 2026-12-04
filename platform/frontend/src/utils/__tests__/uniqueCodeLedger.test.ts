import { describe, expect, it } from 'vitest'
import {
  LEDGER_EVICTED_KEY, LEDGER_KEY, UniqueCodeLedger, getLedgerStorage, isLedgerKey,
  type StorageLike,
} from '../uniqueCodeLedger'

/** 内存存储：quota 限制所有值的总字符数，超限抛错（模拟 QuotaExceededError） */
class MemStorage implements StorageLike {
  private map = new Map<string, string>()
  constructor(private quota = Number.POSITIVE_INFINITY) {}
  private used(): number {
    let n = 0
    for (const v of this.map.values()) n += v.length
    return n
  }
  getItem(key: string): string | null {
    return this.map.get(key) ?? null
  }
  setItem(key: string, value: string): void {
    const next = this.used() - (this.map.get(key)?.length ?? 0) + value.length
    if (next > this.quota) throw new Error('QuotaExceededError')
    this.map.set(key, value)
  }
  removeItem(key: string): void {
    this.map.delete(key)
  }
}

/** n 个定宽码：000、001、002…（定宽便于按字符数推算容量） */
const codes = (n: number, width = 3) => Array.from({ length: n }, (_, i) => String(i).padStart(width, '0'))

describe('UniqueCodeLedger', () => {
  it('空账本：可用、无记录、状态 ok', () => {
    const ledger = new UniqueCodeLedger(new MemStorage())
    expect(ledger.available).toBe(true)
    expect(ledger.size).toBe(0)
    expect(ledger.status).toBe('ok')
  })

  it('写入后可被新实例读回（刷新/下次打开仍在）', () => {
    const storage = new MemStorage()
    new UniqueCodeLedger(storage).append(['a1', 'b2', 'c3'])
    const again = new UniqueCodeLedger(storage)
    expect(again.size).toBe(3)
    expect([...again.codes].sort()).toEqual(['a1', 'b2', 'c3'])
    expect(again.status).toBe('ok')
  })

  it('reload 感知其他标签页的写入', () => {
    const storage = new MemStorage()
    const tabA = new UniqueCodeLedger(storage)
    const tabB = new UniqueCodeLedger(storage)
    tabA.append(codes(3))
    expect(tabB.size).toBe(0)
    tabB.reload()
    expect(tabB.size).toBe(3)
  })

  it('重复记入同一个码不膨胀', () => {
    const ledger = new UniqueCodeLedger(new MemStorage())
    ledger.append(['a'])
    ledger.append(['a', 'b'])
    expect(ledger.size).toBe(2)
  })

  it('超上限：淘汰最早的记录并标记 full，存储内的字符数不超上限', () => {
    // 3 位码每条占 4 字符（含换行）；上限 100 → 装 25 条
    const storage = new MemStorage()
    const ledger = new UniqueCodeLedger(storage, { maxChars: 100 })
    const r = ledger.append(codes(30))
    expect(r).toEqual({ evictedNow: 5 })
    expect(ledger.size).toBe(25)
    expect(ledger.evictedCount).toBe(5)
    expect(ledger.status).toBe('full')
    // 留下的是最新的 005–029
    expect([...ledger.codes].sort()[0]).toBe('005')
    expect(storage.getItem(LEDGER_KEY)?.length).toBeLessThanOrEqual(100)
    expect(storage.getItem(LEDGER_EVICTED_KEY)).toBe('5')
    // 重新打开：淘汰状态随存储恢复
    const again = new UniqueCodeLedger(storage, { maxChars: 100 })
    expect(again.size).toBe(25)
    expect(again.status).toBe('full')
    expect(again.evictedCount).toBe(5)
  })

  it('已写满后继续追加：淘汰数累加、总量不涨', () => {
    const ledger = new UniqueCodeLedger(new MemStorage(), { maxChars: 100 })
    ledger.append(codes(30))
    // 再记 5 条同宽的新码：总量仍受 100 字符约束，只能再淘汰最早的 5 条
    const r = ledger.append(['a00', 'a01', 'a02', 'a03', 'a04'])
    expect(r).toEqual({ evictedNow: 5 })
    expect(ledger.size).toBe(25)
    expect(ledger.evictedCount).toBe(10)
  })

  it('真实配额小于自设上限：收紧预算后写回成功', () => {
    // 上限 10000、配额 600：100 条 10 位码（约 1100 字符）首次写入必撞配额
    const storage = new MemStorage(600)
    const ledger = new UniqueCodeLedger(storage, { maxChars: 10_000 })
    const r = ledger.append(codes(100, 10))
    expect(r.evictedNow).toBeGreaterThan(0)
    expect(ledger.available).toBe(true)
    expect(ledger.status).toBe('full')
    expect(ledger.size).toBe(100 - r.evictedNow)
    const stored = storage.getItem(LEDGER_KEY) ?? ''
    expect(stored.split('\n')).toHaveLength(ledger.size)
    // 留下的是最新的那一段
    expect(stored.endsWith('099')).toBe(true)
  })

  it('配额小到连下限预算都写不进：判定存储不可用，不抛错', () => {
    const ledger = new UniqueCodeLedger(new MemStorage(5), { maxChars: 30_000 })
    expect(() => ledger.append(codes(100, 10))).not.toThrow()
    expect(ledger.available).toBe(false)
    expect(ledger.status).toBe('unavailable')
  })

  it('存储不可用：内存账本仍可用（本页内去重），不抛错', () => {
    const ledger = new UniqueCodeLedger(null)
    expect(ledger.available).toBe(false)
    expect(ledger.status).toBe('unavailable')
    expect(() => ledger.append(['a', 'b'])).not.toThrow()
    expect(ledger.size).toBe(2)
    expect(() => ledger.clear()).not.toThrow()
    expect(ledger.size).toBe(0)
  })

  it('读取抛错：判定不可用，后续操作不抛错', () => {
    const broken: StorageLike = {
      getItem: () => { throw new Error('SecurityError') },
      setItem: () => { throw new Error('SecurityError') },
      removeItem: () => { throw new Error('SecurityError') },
    }
    const ledger = new UniqueCodeLedger(broken)
    expect(ledger.status).toBe('unavailable')
    expect(() => ledger.append(['a'])).not.toThrow()
    expect(() => ledger.clear()).not.toThrow()
  })

  it('clear 清空记录并复位状态', () => {
    const storage = new MemStorage()
    const ledger = new UniqueCodeLedger(storage, { maxChars: 100 })
    ledger.append(codes(30))
    expect(ledger.status).toBe('full')
    ledger.clear()
    expect(ledger.size).toBe(0)
    expect(ledger.status).toBe('ok')
    expect(ledger.evictedCount).toBe(0)
    expect(storage.getItem(LEDGER_KEY)).toBeNull()
    expect(storage.getItem(LEDGER_EVICTED_KEY)).toBeNull()
    expect(new UniqueCodeLedger(storage).size).toBe(0)
  })

  it('坏数据容错：空行跳过、淘汰数非数字按 0', () => {
    const storage = new MemStorage()
    storage.setItem(LEDGER_KEY, 'a\n\nb\n')
    storage.setItem(LEDGER_EVICTED_KEY, 'abc')
    const ledger = new UniqueCodeLedger(storage)
    expect([...ledger.codes].sort()).toEqual(['a', 'b'])
    expect(ledger.evictedCount).toBe(0)
  })
})

describe('辅助函数', () => {
  it('isLedgerKey 只认账本自己的键', () => {
    expect(isLedgerKey(LEDGER_KEY)).toBe(true)
    expect(isLedgerKey(LEDGER_EVICTED_KEY)).toBe(true)
    expect(isLedgerKey('fin_theme')).toBe(false)
    expect(isLedgerKey(null)).toBe(false)
  })

  it('getLedgerStorage：取到 localStorage；访问抛错时返回 null', () => {
    expect(getLedgerStorage()).toBe(window.localStorage)
    const desc = Object.getOwnPropertyDescriptor(window, 'localStorage')
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get: () => { throw new Error('Access is denied for this document') },
    })
    try {
      expect(getLedgerStorage()).toBeNull()
    } finally {
      if (desc) Object.defineProperty(window, 'localStorage', desc)
    }
  })
})
