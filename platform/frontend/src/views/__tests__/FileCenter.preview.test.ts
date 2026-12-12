import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

/**
 * 文件中心的预览入口（安全审计 SEC-10）：SVG 是 XML 文档，内嵌的脚本在同源页面里就能执行，
 * 所以不再给预览——发版之前传进来的 SVG 记录也一样，只能下载。
 */

// 真实挂载整页视图 + Element Plus 全量注册，首个用例独自承担冷启动的依赖图转换：整文件放宽
vi.setConfig({ testTimeout: 60_000, hookTimeout: 60_000 })

vi.mock('@/api', () => ({
  fileApi: { list: vi.fn(), remove: vi.fn() },
  fileCategoryApi: { list: vi.fn() },
  userApi: { simple: vi.fn() },
}))

import { fileApi, fileCategoryApi } from '@/api'

const row = (id: number, name: string, content_type: string) => ({
  id, name, content_type, size: 2048, ref_count: 1, category_id: null,
  created_at: '2026-12-12 10:00:00', created_by_name: 'tester',
})
const FILES = [
  row(1, '发票.pdf', 'application/pdf'),
  row(2, '照片.png', 'image/png'),
  row(3, 'logo.svg', 'image/svg+xml'),
  row(4, '附件.bin', 'application/octet-stream'),
]

async function waitFor(cond: () => boolean, ms = 10_000) {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > ms) throw new Error('waitFor 超时：条件未在时限内成立')
    await new Promise((r) => setTimeout(r, 10))
  }
}

let app: ReturnType<typeof createApp> | null = null

async function mountFileCenter() {
  vi.mocked(fileApi.list).mockResolvedValue(FILES as never)
  vi.mocked(fileCategoryApi.list).mockResolvedValue([] as never)
  const { default: FileCenter } = await import('../FileCenter.vue')
  const ElementPlus = (await import('element-plus')).default
  const pinia = createPinia()
  setActivePinia(pinia)
  const { useAppStore } = await import('@/stores')
  const store = useAppStore()
  store.currentProjectId = 1
  store.projects = [{ id: 1, name: 'P1' }] as never
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/files')
  await router.isReady()
  app = createApp(FileCenter as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const div = document.createElement('div')
  document.body.appendChild(div)
  app.mount(div)
  await waitFor(() => div.querySelectorAll('.el-table__body tr').length === FILES.length)
  return { div }
}

function hasPreviewButton(div: HTMLElement, fileId: number) {
  const tableRow = [...div.querySelectorAll<HTMLElement>('.el-table__body tr')][fileId - 1]
  return !!tableRow?.querySelector('[aria-label="预览"]')
}

beforeEach(() => {
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  vi.clearAllMocks()
})

afterEach(() => {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

describe('文件中心的预览入口', () => {
  it('位图图片和 PDF 能预览；SVG 和其它类型只给下载', async () => {
    const { div } = await mountFileCenter()

    expect([1, 2, 3, 4].map((id) => hasPreviewButton(div, id))).toEqual([true, true, false, false])
  })

  it('上传按钮的提示里写明大小上限和不收的类型', async () => {
    const { div } = await mountFileCenter()

    const title = div.querySelector('.page-head [title]')?.getAttribute('title') ?? ''
    expect(title).toContain('50MB')
    expect(title).toContain('SVG')
  })
})
