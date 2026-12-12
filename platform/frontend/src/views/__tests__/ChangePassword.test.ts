import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 修改密码页（安全审计 SEC-07）：自己改密码要填当前密码；改完之后原来的令牌就作废了，
 * 必须先把响应里带的新令牌存下来，再去取用户信息、回首页——顺序反了，取用户信息会被 401 踢回登录页。
 */

// 真实挂载整页视图 + Element Plus 全量注册，首个用例独自承担冷启动的依赖图转换：整文件放宽
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

const success = vi.fn()
const error = vi.fn()

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('element-plus')>()
  return {
    ...actual,
    ElMessage: Object.assign(vi.fn(), { ...actual.ElMessage, success: (...args: unknown[]) => success(...args), error: (...args: unknown[]) => error(...args) }),
  }
})

vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>()
  return { ...actual, authApi: { ...actual.authApi, changePassword: vi.fn(), me: vi.fn() } }
})

import { ApiError, authApi, getToken, setToken } from '@/api'

const USER = { id: 1, username: 'alice', name: '爱丽丝', role: 'member', must_change_password: false, has_avatar: false }
const NEW_TOKEN = 'new-token'

async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null

async function mountPage(mustChangePassword: boolean) {
  // 取用户信息的那一刻手里得是哪个令牌：记下来，用来验「先存新令牌、再取用户信息」的先后
  const tokenWhenLoadingUser: Array<string | null> = []
  vi.mocked(authApi.me).mockImplementation(async () => {
    tokenWhenLoadingUser.push(getToken())
    return { ...USER, must_change_password: false } as never
  })
  const { default: ChangePassword } = await import('../ChangePassword.vue')
  const ElementPlus = (await import('element-plus')).default
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useAppStore } = await import('@/stores')
  const store = useAppStore()
  store.user = { ...USER, must_change_password: mustChangePassword } as never
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  const replace = vi.spyOn(router, 'replace').mockResolvedValue(undefined)
  await router.push('/change-password')
  await router.isReady()
  app = createApp(ChangePassword as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  app.mount(div)
  await waitFor(() => div.querySelectorAll('.el-input__inner').length > 0)
  return { div, replace, tokenWhenLoadingUser }
}

function labels(div: HTMLElement) {
  return [...div.querySelectorAll('.el-form-item__label')].map((el) => el.textContent?.trim())
}

function type(input: Element | undefined, value: string) {
  if (!(input instanceof HTMLInputElement)) throw new Error('找不到输入框')
  input.value = value
  input.dispatchEvent(new Event('input'))
}

function fillNewPassword(div: HTMLElement) {
  const fields = [...div.querySelectorAll('.el-input__inner')]
  type(fields[fields.length - 2], 'NewPass456')
  type(fields[fields.length - 1], 'NewPass456')
}

function submit(div: HTMLElement) {
  div.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }))
}

// Node 22 实验性 localStorage 覆盖了 jsdom 实现（undefined），用内存版替换
function stubLocalStorage() {
  const store = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, String(v)),
    removeItem: (k: string) => void store.delete(k),
    clear: () => store.clear(),
  })
}

beforeEach(() => {
  stubLocalStorage()
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  localStorage.clear()
  vi.clearAllMocks()
  vi.mocked(authApi.changePassword).mockResolvedValue({ message: '密码修改成功', token: NEW_TOKEN })
})

afterEach(() => {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('修改密码页', () => {
  it('自己改密码：要填当前密码，和新密码一起交给服务端', async () => {
    const { div } = await mountPage(false)

    expect(labels(div)).toEqual(['当前密码', '新密码', '确认新密码'])
    const [current] = [...div.querySelectorAll('.el-input__inner')]
    type(current, 'Passw0rd123')
    fillNewPassword(div)
    submit(div)
    await waitFor(() => vi.mocked(authApi.changePassword).mock.calls.length > 0)

    expect(authApi.changePassword).toHaveBeenCalledWith('NewPass456', 'Passw0rd123')
  })

  it('改完先把新令牌存下来，再取用户信息、回首页', async () => {
    setToken('old-token')
    const { div, replace, tokenWhenLoadingUser } = await mountPage(false)
    const [current] = [...div.querySelectorAll('.el-input__inner')]
    type(current, 'Passw0rd123')
    fillNewPassword(div)
    submit(div)
    await waitFor(() => replace.mock.calls.length > 0)

    expect(getToken()).toBe(NEW_TOKEN)
    expect(tokenWhenLoadingUser).toEqual([NEW_TOKEN])
    expect(replace).toHaveBeenCalledWith('/')
    expect(success).toHaveBeenCalledWith('密码修改成功')
  })

  it('首次登录的强制改密：不问当前密码', async () => {
    const { div } = await mountPage(true)

    expect(labels(div)).toEqual(['新密码', '确认新密码'])
    fillNewPassword(div)
    submit(div)
    await waitFor(() => vi.mocked(authApi.changePassword).mock.calls.length > 0)

    expect(authApi.changePassword).toHaveBeenCalledWith('NewPass456', undefined)
  })

  it('当前密码不对：把服务端的话显示出来，留在本页，原来的令牌不动', async () => {
    setToken('old-token')
    vi.mocked(authApi.changePassword).mockRejectedValue(new Error('当前密码不正确'))
    const { div, replace, tokenWhenLoadingUser } = await mountPage(false)
    const [current] = [...div.querySelectorAll('.el-input__inner')]
    type(current, 'wrong-pass1')
    fillNewPassword(div)
    submit(div)
    await waitFor(() => error.mock.calls.length > 0)

    expect(error).toHaveBeenCalledWith('当前密码不正确')
    expect(getToken()).toBe('old-token')
    expect(tokenWhenLoadingUser).toEqual([])
    expect(replace).not.toHaveBeenCalled()
  })

  // 「当前密码留空时表单自己拦下、不发请求」这里测不了：vitest 环境里 el-form 的校验从来不会判失败
  // （真实浏览器里是好的）。这一条由真实浏览器的界面冒烟守着。

  it('表单里没有「当前密码」这一项、服务端却要它：刷新用户信息，把这一项补出来', async () => {
    // 另一个标签页里已经改过密码：这里的「首次登录强制改密」记录是旧的
    setToken('old-token')
    const { div, replace } = await mountPage(true)
    expect(labels(div)).toEqual(['新密码', '确认新密码'])
    vi.mocked(authApi.changePassword).mockRejectedValue(new ApiError('请输入当前密码', 400))
    fillNewPassword(div)
    submit(div)
    await waitFor(() => error.mock.calls.length > 0)
    await waitFor(() => labels(div).length === 3)

    expect(labels(div)).toEqual(['当前密码', '新密码', '确认新密码'])
    expect(authApi.me).toHaveBeenCalled()
    expect(replace).not.toHaveBeenCalled()
  })

  it('后端还是旧版、不回令牌时：留着原来的令牌，不写成 undefined', async () => {
    setToken('old-token')
    vi.mocked(authApi.changePassword).mockResolvedValue({ message: '密码修改成功' } as never)
    const { div, replace } = await mountPage(false)
    const [current] = [...div.querySelectorAll('.el-input__inner')]
    type(current, 'Passw0rd123')
    fillNewPassword(div)
    submit(div)
    await waitFor(() => replace.mock.calls.length > 0)

    expect(getToken()).toBe('old-token')
  })
})
