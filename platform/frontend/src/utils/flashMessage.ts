/**
 * 跨整页刷新带过去的一句话提示（sessionStorage）。
 *
 * 回滚之后要整页刷新，各处缓存才是新的；而「恢复了多少、移除了多少」那句话得让人看完——
 * 留给刷新后的页面显示，别让它跟着旧页面一起消失。
 */
const KEY = 'fin_flash_message'
/** 超过这个时长的旧提示不再显示（比如刷新后停在登录页，过一会儿才进来） */
const MAX_AGE_MS = 60_000

export function stashFlashMessage(message: string, now = Date.now()): void {
  try {
    sessionStorage.setItem(KEY, JSON.stringify({ message, at: now }))
  } catch {
    // 隐私模式之类拿不到 sessionStorage：只是少一条提示
  }
}

/** 取出并清掉上一次留下的提示；没有、已过期或读不出来的回 null */
export function takeFlashMessage(now = Date.now()): string | null {
  let raw: string | null = null
  try {
    raw = sessionStorage.getItem(KEY)
    sessionStorage.removeItem(KEY)
  } catch {
    return null
  }
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw) as { message?: unknown; at?: unknown }
    if (typeof parsed.message !== 'string' || typeof parsed.at !== 'number') return null
    return now - parsed.at <= MAX_AGE_MS ? parsed.message : null
  } catch {
    return null
  }
}
