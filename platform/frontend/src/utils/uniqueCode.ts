/**
 * 不重复码生成（工具箱 /tools/unique-code）的纯函数内核，不触碰 DOM 与存储。
 *
 * 唯一性分两层，语义不同，别混：
 * - 批次内：一次调用返回的码两两不同，本模块无条件保证；
 * - 跨批次：调用方传入「已发码集合」，生成时整体避开。集合从哪来、存多久由调用方决定
 *   （页面用 localStorage 账本，见 uniqueCodeLedger.ts；日后改服务端存储，本模块零改动）。
 *
 * 随机位取自 crypto.getRandomValues（可注入替换）：码常被当兑换码/卡密类凭据用，
 * 不用 Math.random；逐位拒绝采样消除取模偏差，每个字符严格等概率。
 */

export type CharsetKind = 'digit' | 'lower' | 'upper' | 'symbol' | 'custom'

/** 内置字符种类。键顺序 = 字符集内字符顺序，与勾选先后无关 */
export const BUILTIN_CHARSETS: Record<Exclude<CharsetKind, 'custom'>, string> = {
  digit: '0123456789',
  lower: 'abcdefghijklmnopqrstuvwxyz',
  upper: 'ABCDEFGHIJKLMNOPQRSTUVWXYZ',
  symbol: '!@#$%^&*-_+=~',
}

/** 手抄/口述时难分辨的字符，「排除易混淆」开关的剔除对象 */
export const AMBIGUOUS_CHARS = '0Oo1lI'

export const MAX_LENGTH = 64
export const MAX_COUNT = 50_000
const MAX_AFFIX_LENGTH = 32
const MAX_GROUP_SEP_LENGTH = 8

/**
 * 码内不允许的字符（白名单之外一律拒绝）：只放行可见的文字/数字/标点/符号。
 * 空白与控制字符会让「一行一个」的输出错位；增补平面字符（emoji 等）按 UTF-16 单元
 * 逐位取字符时会被拆成两半，一并拒绝。
 */
const ILLEGAL = /[\u{10000}-\u{10FFFF}]|[^\p{L}\p{N}\p{P}\p{S}]/u

// ---------------------------------------------------------------------------
// 字符集
// ---------------------------------------------------------------------------

export interface CharsetOptions {
  kinds: readonly CharsetKind[]
  /** kinds 含 custom 时生效 */
  custom?: string
  /** 剔除易混淆字符 */
  noAmbiguous?: boolean
}

export type CharsetResult = { ok: true; charset: string } | { ok: false; reason: string }

/** 由「字符种类」勾选拼出实际字符集（已去重） */
export function resolveCharset(opts: CharsetOptions): CharsetResult {
  const kinds = opts.kinds ?? []
  if (!kinds.length) return { ok: false, reason: '请至少选择一种字符种类' }
  // 自定义输入里的空白视为分隔符直接忽略（字符本来就不允许是空白）
  const custom = (opts.custom ?? '').replace(/\s+/g, '')
  if (kinds.includes('custom') && !custom) return { ok: false, reason: '自定义字符集不能为空' }
  if (ILLEGAL.test(custom)) return { ok: false, reason: '自定义字符集不能包含空白或不可见字符' }

  const drop = opts.noAmbiguous ? new Set(AMBIGUOUS_CHARS) : null
  const chars: string[] = []
  const push = (source: string) => {
    for (const ch of source) if (!drop?.has(ch) && !chars.includes(ch)) chars.push(ch)
  }
  const builtins = Object.keys(BUILTIN_CHARSETS) as (keyof typeof BUILTIN_CHARSETS)[]
  for (const k of builtins) {
    if (kinds.includes(k)) push(BUILTIN_CHARSETS[k])
  }
  if (kinds.includes('custom')) push(custom)

  if (!chars.length) return { ok: false, reason: '剔除易混淆字符后字符集为空，请补充其他字符种类' }
  return { ok: true, charset: chars.join('') }
}

// ---------------------------------------------------------------------------
// 规则
// ---------------------------------------------------------------------------

export interface UniqueCodeRule {
  /** 参与随机位的字符（重复字符自动去重） */
  charset: string
  /** 随机位位数 */
  length: number
  prefix?: string
  suffix?: string
  /** 每多少位插一个分隔符；0/缺省 = 不分组 */
  groupSize?: number
  /** 分组分隔符，groupSize > 0 时生效，缺省 '-' */
  groupSep?: string
}

interface CompiledRule {
  chars: string[]
  length: number
  prefix: string
  suffix: string
  groupSize: number
  groupSep: string
}

type Compiled = { ok: true; rule: CompiledRule } | { ok: false; reason: string }

function compile(rule: UniqueCodeRule): Compiled {
  const charset = rule.charset ?? ''
  if (!charset) return { ok: false, reason: '字符集不能为空' }
  if (ILLEGAL.test(charset)) return { ok: false, reason: '字符集不能包含空白或不可见字符' }
  if (!Number.isInteger(rule.length) || rule.length < 1 || rule.length > MAX_LENGTH) {
    return { ok: false, reason: `长度必须为 1–${MAX_LENGTH} 的整数` }
  }
  const prefix = rule.prefix ?? ''
  const suffix = rule.suffix ?? ''
  for (const [label, value] of [['前缀', prefix], ['后缀', suffix]] as const) {
    if (ILLEGAL.test(value)) return { ok: false, reason: `${label}不能包含空白或不可见字符` }
    if (value.length > MAX_AFFIX_LENGTH) return { ok: false, reason: `${label}最长 ${MAX_AFFIX_LENGTH} 个字符` }
  }
  const groupSize = rule.groupSize ?? 0
  const groupSep = rule.groupSep ?? '-'
  if (!Number.isInteger(groupSize) || groupSize < 0) return { ok: false, reason: '分组位数必须为正整数' }
  if (groupSize > 0) {
    if (!groupSep) return { ok: false, reason: '分组分隔符不能为空' }
    if (ILLEGAL.test(groupSep)) return { ok: false, reason: '分组分隔符不能包含空白或不可见字符' }
    if (groupSep.length > MAX_GROUP_SEP_LENGTH) {
      return { ok: false, reason: `分组分隔符最长 ${MAX_GROUP_SEP_LENGTH} 个字符` }
    }
  }
  return {
    ok: true,
    rule: { chars: [...new Set(charset)], length: rule.length, prefix, suffix, groupSize, groupSep },
  }
}

/** 规则校验：合法返回 null，否则返回给用户看的原因 */
export function validateRule(rule: UniqueCodeRule): string | null {
  const c = compile(rule)
  return c.ok ? null : c.reason
}

/** 码空间大小（组合数）。62^10 起就超出 Number 精度，一律走 BigInt */
export function spaceSize(charsetLength: number, length: number): bigint {
  return BigInt(charsetLength) ** BigInt(length)
}

/** 组合数不超过此值视为「小码空间」：被占用较多时改为全量枚举，页面也据此展示占用读数 */
export const SMALL_SPACE_LIMIT = 1 << 20

// ---------------------------------------------------------------------------
// 生成
// ---------------------------------------------------------------------------

export type GenerateResult = { ok: true; codes: string[] } | { ok: false; reason: string }

export interface GenerateOptions {
  /** 随机源：返回 [0, 2^32) 的无符号整数。缺省 crypto.getRandomValues */
  random32?: () => number
}

/** 组装完整码：前缀 + 随机位（每 groupSize 位插一个分隔符，末尾不补）+ 后缀 */
function assemble(r: CompiledRule, random: string[]): string {
  let body: string
  if (r.groupSize <= 0) {
    body = random.join('')
  } else {
    const parts: string[] = []
    for (let i = 0; i < random.length; i += r.groupSize) parts.push(random.slice(i, i + r.groupSize).join(''))
    body = parts.join(r.groupSep)
  }
  return r.prefix + body + r.suffix
}

/**
 * 判定一个码是否落在本规则的码空间内。按固定位置核对（前缀 → 随机位/分隔符 → 后缀），
 * 所以即使前缀、分隔符里出现字符集里的字符也不会误判。
 */
function makeSpaceTester(r: CompiledRule): (code: string) => boolean {
  const { prefix, suffix, length, groupSize, groupSep } = r
  const sepCount = groupSize > 0 ? Math.floor((length - 1) / groupSize) : 0
  const fullLength = prefix.length + length + suffix.length + sepCount * groupSep.length
  const accepted = new Set(r.chars)
  return (code) => {
    if (code.length !== fullLength) return false
    if ((prefix && !code.startsWith(prefix)) || (suffix && !code.endsWith(suffix))) return false
    let pos = prefix.length
    for (let i = 0; i < length; i++) {
      if (i > 0 && groupSize > 0 && i % groupSize === 0) {
        if (code.slice(pos, pos + groupSep.length) !== groupSep) return false
        pos += groupSep.length
      }
      if (!accepted.has(code[pos])) return false
      pos++
    }
    return true
  }
}

/** 已发码里落在本规则码空间内的个数（只有这些会与新生成的码撞车） */
export function countIssuedInSpace(issued: Iterable<string>, rule: UniqueCodeRule): number {
  const c = compile(rule)
  if (!c.ok) return 0
  const inSpace = makeSpaceTester(c.rule)
  let n = 0
  for (const code of issued) if (inSpace(code)) n++
  return n
}

function defaultRandom32(): () => number {
  // 整块取数摊薄调用开销：单次生成最多 5 万码 × 64 位
  const buf = new Uint32Array(1024)
  let i = buf.length
  return () => {
    if (i >= buf.length) {
      crypto.getRandomValues(buf)
      i = 0
    }
    return buf[i++]
  }
}

/** [0, n) 等概率整数：丢弃落在尾部「余数区」的随机数，消除 % 的取模偏差 */
function createRandInt(random32: () => number): (n: number) => number {
  return (n) => {
    const limit = Math.floor(4294967296 / n) * n
    let v = random32() >>> 0
    while (v >= limit) v = random32() >>> 0
    return v % n
  }
}

/**
 * 小码空间兜底：枚举全部组合、剔除已发码，再等概率无放回抽取。
 * 调用方保证 total ≤ SMALL_SPACE_LIMIT 且剩余量 ≥ count。
 */
function pickByEnumeration(
  r: CompiledRule, count: number, issued: ReadonlySet<string>, randInt: (n: number) => number,
): string[] {
  const k = r.chars.length
  const total = k ** r.length
  const digits: number[] = new Array(r.length).fill(0)
  const random: string[] = new Array(r.length)
  const pool: string[] = []
  for (let idx = 0; idx < total; idx++) {
    for (let d = 0; d < r.length; d++) random[d] = r.chars[digits[d]]
    const code = assemble(r, random)
    if (!issued.has(code)) pool.push(code)
    // 进位：相当于把 idx 写成 length 位的 K 进制
    for (let d = r.length - 1; d >= 0; d--) {
      if (++digits[d] < k) break
      digits[d] = 0
    }
  }
  // 部分 Fisher–Yates：只摇前 count 个位置，等概率无放回，不必洗整池
  for (let i = 0; i < count; i++) {
    const j = i + randInt(pool.length - i)
    const t = pool[i]
    pool[i] = pool[j]
    pool[j] = t
  }
  pool.length = count
  return pool
}

/**
 * 批量生成不重复码。
 *
 * @param rule     生成规则
 * @param count    生成个数（1–MAX_COUNT）
 * @param issued   已发码集合：新码保证不与其中任何码相同；传空集合 = 仅保证批次内不重复
 * @param opts     可注入随机源（测试用）
 */
export function generateUniqueCodes(
  rule: UniqueCodeRule,
  count: number,
  issued: ReadonlySet<string> = new Set(),
  opts: GenerateOptions = {},
): GenerateResult {
  const c = compile(rule)
  if (!c.ok) return { ok: false, reason: c.reason }
  const r = c.rule
  if (!Number.isInteger(count) || count < 1) return { ok: false, reason: '生成个数必须为正整数' }
  if (count > MAX_COUNT) return { ok: false, reason: `单次最多生成 ${MAX_COUNT.toLocaleString('en-US')} 个` }

  const total = spaceSize(r.chars.length, r.length)
  const inSpace = makeSpaceTester(r)
  let used = 0
  for (const code of issued) if (inSpace(code)) used++
  if (total - BigInt(used) < BigInt(count)) {
    return {
      ok: false,
      reason: `码空间不足：共 ${formatSpace(total)} 种组合，已生成 ${used.toLocaleString('en-US')} 个，` +
        `无法再生成 ${count.toLocaleString('en-US')} 个不重复的码`,
    }
  }

  const randInt = createRandInt(opts.random32 ?? defaultRandom32())

  // 稠密判定用整数乘法比较（BigInt 相除会截断成 0）：占用率达 25% 后拒绝采样明显变慢，
  // 小码空间改走全量枚举；超大空间靠账本容量根本填不到稠密，留在拒绝采样。
  if (BigInt(used + count) * 4n >= total && total <= BigInt(SMALL_SPACE_LIMIT)) {
    return { ok: true, codes: pickByEnumeration(r, count, issued, randInt) }
  }

  // 稀疏：逐个随机抽取，撞上已发码或本批次已有码则重抽
  const random: string[] = new Array(r.length)
  const codes: string[] = []
  const batch = new Set<string>()
  // 重抽上限：按 25% 占用率的期望重抽次数留足余量，防御异常入参把循环卡死
  let retries = count * 40 + 10_000
  while (codes.length < count) {
    for (let i = 0; i < r.length; i++) random[i] = r.chars[randInt(r.chars.length)]
    const code = assemble(r, random)
    if (issued.has(code) || batch.has(code)) {
      if (--retries < 0) {
        return { ok: false, reason: '码空间占用率过高，生成超时：请清空去重记录或放宽规则' }
      }
      continue
    }
    batch.add(code)
    codes.push(code)
  }
  return { ok: true, codes }
}

// ---------------------------------------------------------------------------
// 展示辅助
// ---------------------------------------------------------------------------

/** 组合数：亿以内带千分位原样展示，再大用科学计数法（如 2.18×10^14） */
export function formatSpace(size: bigint): string {
  const digits = size.toString()
  if (digits.length > 9) return `${digits[0]}.${digits.slice(1, 3)}×10^${digits.length - 1}`
  // 手写千分位：BigInt.prototype.toLocaleString 在旧引擎上缺失
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ',')
}

/**
 * 规则示意码：随机位在字符集里均匀跨步取字符（不消耗随机源、不写账本），
 * 直观呈现前缀/分组/后缀的拼装效果。
 */
export function sampleRule(rule: UniqueCodeRule): string {
  const c = compile(rule)
  if (!c.ok) return ''
  const { chars, length } = c.rule
  const stride = chars.length >= length ? chars.length / length : 1
  return assemble(c.rule, Array.from({ length }, (_, i) => chars[Math.floor(i * stride) % chars.length]))
}

export type OutputFormat = 'newline' | 'comma' | 'space' | 'json'

/** 按复制/下载格式序列化 */
export function formatCodes(codes: readonly string[], format: OutputFormat): string {
  switch (format) {
    case 'comma':
      return codes.join(',')
    case 'space':
      return codes.join(' ')
    case 'json':
      return JSON.stringify(codes)
    default:
      return codes.join('\n')
  }
}

// ---------------------------------------------------------------------------
// 表单模型：页面控件的可持久化形状（localStorage 里记住上次用的规则）
// ---------------------------------------------------------------------------

export interface RuleForm {
  kinds: CharsetKind[]
  custom: string
  noAmbiguous: boolean
  length: number
  prefix: string
  suffix: string
  groupOn: boolean
  groupSize: number
  groupSep: string
  count: number
  /** 跨批次去重：生成时避开账本里的已发码，并把新码记入账本 */
  dedupe: boolean
}

export const DEFAULT_RULE_FORM: Readonly<RuleForm> = {
  kinds: ['digit', 'lower', 'upper'],
  custom: '',
  noAmbiguous: false,
  length: 8,
  prefix: '',
  suffix: '',
  groupOn: false,
  groupSize: 4,
  groupSep: '-',
  count: 10,
  dedupe: true,
}

const isKind = (v: unknown): v is CharsetKind =>
  typeof v === 'string' && (v === 'custom' || v in BUILTIN_CHARSETS)

/** 还原持久化的表单：localStorage 里的 JSON 不可信，缺字段/越界/类型错一律回落默认值 */
export function parseRuleForm(raw: unknown): RuleForm {
  const s = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const intIn = (v: unknown, min: number, max: number, fallback: number) =>
    typeof v === 'number' && Number.isInteger(v) && v >= min && v <= max ? v : fallback
  const str = (v: unknown, fallback: string) => (typeof v === 'string' ? v : fallback)
  const bool = (v: unknown, fallback: boolean) => (typeof v === 'boolean' ? v : fallback)
  return {
    kinds: Array.isArray(s.kinds) ? [...new Set(s.kinds.filter(isKind))] : [...DEFAULT_RULE_FORM.kinds],
    custom: str(s.custom, DEFAULT_RULE_FORM.custom),
    noAmbiguous: bool(s.noAmbiguous, DEFAULT_RULE_FORM.noAmbiguous),
    length: intIn(s.length, 1, MAX_LENGTH, DEFAULT_RULE_FORM.length),
    prefix: str(s.prefix, DEFAULT_RULE_FORM.prefix),
    suffix: str(s.suffix, DEFAULT_RULE_FORM.suffix),
    groupOn: bool(s.groupOn, DEFAULT_RULE_FORM.groupOn),
    groupSize: intIn(s.groupSize, 1, MAX_LENGTH, DEFAULT_RULE_FORM.groupSize),
    groupSep: str(s.groupSep, DEFAULT_RULE_FORM.groupSep),
    count: intIn(s.count, 1, MAX_COUNT, DEFAULT_RULE_FORM.count),
    dedupe: bool(s.dedupe, DEFAULT_RULE_FORM.dedupe),
  }
}
