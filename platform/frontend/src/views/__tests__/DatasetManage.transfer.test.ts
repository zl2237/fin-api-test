import { describe, it, expect, beforeEach, vi } from 'vitest'
import { createApp } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

/**
 * 数据集页：节点入参的导出 / 导入。
 * 用户场景：在 A 用例的数据集里把某个节点的入参「导出」，到 B 用例数据集的同名节点「导入」，
 * 连函数 / SQL / 引用这些取值来源一起搬过去。真实挂载视图 + Element Plus，接口全部替身。
 */

// 同 DatasetManage.restore.test.ts：真实挂载（DatasetManage + Element Plus 全量注册）在满载的 CI 跑步机上
// 一击就穿默认 5s 超时。这里断言的是行为而非耗时，整文件放宽到 2 分钟——真卡死仍会在上限处失败。
vi.setConfig({ testTimeout: 120_000, hookTimeout: 120_000 })

const NODE_LOGIN = { node_id: 'n1', label: '登录', api_id: 1, api_name: 'POST /login', fields: [], params: {}, productions: [] }

/** A 用例的节点 n3：常量、指向上游 n1 的引用、指向本节点的函数入参 */
const A_PARAMS = {
  body: {
    bl_no: { source: 'constant', value: 'SMOK-A' },
    order_id: { source: 'ref', node_id: 'n1', var_path: 'order_id' },
    fee: { source: 'func', func: 'concat', args: [{ name: 'a', kind: 'ref', node_id: 'n3', var_path: 'currency' }] },
  },
}
/** B 用例的节点 n7：已有 bl_no 与一个只属于 B 的参数 */
const B_PARAMS = {
  body: {
    bl_no: { source: 'constant', value: 'SMOK-B' },
    remark: { source: 'constant', value: '只属于 B' },
  },
}

const CASES = [
  { id: 10, project_id: 1, group_id: null, name: 'A 用例', dag_config: { nodes: [{ id: 'n1' }, { id: 'n3' }], edges: [] } },
  { id: 5, project_id: 1, group_id: null, name: 'B 用例', dag_config: { nodes: [{ id: 'n1' }, { id: 'n7' }], edges: [] } },
]
const DS = [
  { id: 7, case_id: 5, name: 'B 场景', rows: [{ data: { nodes: {} } }] },
  { id: 8, case_id: 10, name: 'A 场景', rows: [{ data: { nodes: {} } }] },
]
const VIEWS: Record<number, object> = {
  8: { dataset_id: 8, case_id: 10, edges: [], orphan_node_ids: [], nodes: [
    NODE_LOGIN,
    { node_id: 'n3', label: '修改提单', api_id: 2, api_name: 'POST /order/update', fields: [], productions: [], params: A_PARAMS },
  ] },
  7: { dataset_id: 7, case_id: 5, edges: [], orphan_node_ids: [], nodes: [
    NODE_LOGIN,
    { node_id: 'n7', label: '修改提单', api_id: 2, api_name: 'POST /order/update', fields: [], productions: [], params: B_PARAMS },
  ] },
}

vi.mock('@/api', () => ({
  getToken: () => memStore.get('fin_api_test_token') ?? null,
  setToken: (t: string) => void memStore.set('fin_api_test_token', t),
  clearToken: () => void memStore.delete('fin_api_test_token'),
  authApi: { me: vi.fn(async () => ({ id: 1, username: 'u', role: 'admin', must_change_password: false })) },
  projectApi: { list: vi.fn(async () => [{ id: 1, name: 'P1' }]) },
  envApi: { list: vi.fn(async () => []) },
  dictApi: { getMap: vi.fn(async () => ({})), getValueMaps: vi.fn(async () => ({})) },
  caseApi: { list: vi.fn(async () => CASES), get: vi.fn() },
  caseGroupApi: { list: vi.fn(async () => []) },
  datasetApi: {
    list: vi.fn(async () => DS),
    paramsView: vi.fn(async (id: number) => VIEWS[id]),
    saveNodeConfig: vi.fn(async () => ({})),
  },
  apiApi: { contractImpact: vi.fn(async () => []), list: vi.fn(async () => []), contractTemplates: vi.fn(async () => []) },
  fileApi: { list: vi.fn(async () => []) },
  projectVersionApi: { list: vi.fn(async () => ({ items: [] })) },
}))

const memStore = new Map<string, string>()
vi.stubGlobal('localStorage', {
  getItem: (k: string) => memStore.get(k) ?? null,
  setItem: (k: string, v: string) => void memStore.set(k, String(v)),
  removeItem: (k: string) => void memStore.delete(k),
  clear: () => memStore.clear(),
})

beforeEach(() => {
  ;(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
  if (!window.matchMedia) {
    ;(window as any).matchMedia = (q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })
  }
  memStore.clear()
  // 上次停在 A 用例的「A 场景」的节点 n3
  memStore.set('fin_dataset_last', JSON.stringify({ projectId: 1, caseId: 10, datasetId: 8, nodeId: 'n3' }))
})

async function flushAsync() {
  for (let i = 0; i < 12; i++) await new Promise((r) => setTimeout(r, 0))
}

async function mountView() {
  const { default: DatasetManage } = await import('../DatasetManage.vue')
  const ElementPlus = (await import('element-plus')).default
  const { useAppStore } = await import('@/stores')
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = useAppStore()
  store.currentProjectId = 1 as any
  const app = createApp(DatasetManage as any)
  app.use(pinia)
  app.use(ElementPlus)
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm: any = app.mount(host)
  await flushAsync()
  return { vm, state: vm.$.setupState, host }
}

function buttonByText(host: HTMLElement, text: string): HTMLButtonElement {
  const btn = [...host.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === text)
  expect(btn, `找不到按钮「${text}」`).toBeTruthy()
  return btn!
}

function setTextarea(host: HTMLElement, selector: string, value: string) {
  const textarea = host.querySelector<HTMLTextAreaElement>(selector)
  expect(textarea, `找不到 ${selector}`).toBeTruthy()
  textarea!.value = value
  textarea!.dispatchEvent(new Event('input'))
}

describe('DatasetManage 节点入参的导出 / 导入', () => {
  it('A 用例节点「导出」→ B 用例同名节点「导入」：连取值来源一起搬过去，保存时原样提交', async () => {
    const { state, host } = await mountView()
    expect(state.currentCase?.id).toBe(10)
    expect(state.current?.id).toBe(8)
    expect(state.activeNodeId).toBe('n3')

    // ---- 导出 A 的 n3：对话框里就是这份带来源的 JSON ----
    buttonByText(host, '导出').click()
    await flushAsync()
    expect(state.exportVisible).toBe(true)
    expect(state.exportDirty).toBe(false)
    const shown = JSON.parse((host.querySelector('.export-json textarea') as HTMLTextAreaElement).value)
    expect(shown).toMatchObject({
      kind: 'fin-dataset-node', version: 1, case: 'A 用例', dataset: 'A 场景', node: 'n3', node_label: '修改提单', api: 'POST /order/update',
    })
    expect(shown.params).toEqual(A_PARAMS)
    // 概况按来源计数
    expect(host.textContent).toContain('请求体 3 项：常量 1、函数 1、引用 1')
    buttonByText(host, '关闭').click()
    await flushAsync()

    // ---- 到 B 用例的数据集，同一个节点（B 里叫 n7）----
    state.selectCase(CASES[1])
    await flushAsync()
    expect(state.current?.id).toBe(7)
    state.activeNodeId = 'n7'
    await flushAsync()
    expect(state.drafts.n7.params).toEqual(B_PARAMS)

    // ---- 导入：粘贴 A 的导出，解析预览 ----
    buttonByText(host, '导入').click()
    await flushAsync()
    const paste = '.el-dialog textarea[placeholder^="粘贴该节点"]'
    setTextarea(host, paste, JSON.stringify(shown))
    buttonByText(host, '解析预览').click()
    await flushAsync()
    const dialogText = (host.querySelector('.el-dialog') as HTMLElement).textContent || ''
    expect(dialogText).toContain('导入节点入参')
    expect(dialogText).toContain('来自 用例「A 用例」数据集「A 场景」节点「修改提单」')
    expect(dialogText).toContain('新增 2 个、替换 1 个参数')
    expect(dialogText).toContain('本节点另有 1 个参数导出里没有，保持不动')
    expect(dialogText).toContain('引用 n1.order_id')

    // ---- 应用到草稿：只进草稿，还没落库 ----
    buttonByText(host, '应用到草稿').click()
    await flushAsync()
    const { datasetApi } = await import('@/api')
    expect(datasetApi.saveNodeConfig).not.toHaveBeenCalled()
    expect(state.dirtyMap.n7).toBe(true)
    // ---- 保存：提交的就是草稿里这份（保存后视图会重载，先留个快照）----
    const submitted = JSON.parse(JSON.stringify(state.drafts.n7.params))
    expect(submitted).toEqual({
      body: {
        bl_no: { source: 'constant', value: 'SMOK-A' },                      // 替换
        remark: { source: 'constant', value: '只属于 B' },                    // B 自己的，保持不动
        order_id: { source: 'ref', node_id: 'n1', var_path: 'order_id' },    // 上游 n1 两边都有：原样
        fee: { source: 'func', func: 'concat',                                // 「本节点」引用 n3 → 跟着节点改成 n7
               args: [{ name: 'a', kind: 'ref', node_id: 'n7', var_path: 'currency' }] },
      },
    })
    await state.saveNode('n7')
    expect(datasetApi.saveNodeConfig).toHaveBeenCalledTimes(1)
    expect(datasetApi.saveNodeConfig).toHaveBeenCalledWith(7, { node_id: 'n7', params: submitted })
    await flushAsync()
  })

  it('导出时节点有未保存的改动：照当前草稿导出，并标出「含未保存的改动」', async () => {
    const { state, host } = await mountView()
    const edited = { body: { ...A_PARAMS.body, extra: { source: 'constant', value: 1 } } }
    state.onDraftChange('n3', edited)
    buttonByText(host, '导出').click()
    await flushAsync()
    expect(state.exportDirty).toBe(true)
    expect(JSON.parse((host.querySelector('.export-json textarea') as HTMLTextAreaElement).value).params).toEqual(edited)
    expect((host.querySelector('.export-bar') as HTMLElement).textContent).toContain('含未保存的改动')
  })

  it('导出里引用了 B 用例没有的节点：那个参数跳过并保持当前值，其余照常导入', async () => {
    const { buildNodeExport, serializeNodeExport } = await import('@/utils/nodeTransfer')
    const { state, host } = await mountView()
    state.selectCase(CASES[1])
    await flushAsync()
    state.activeNodeId = 'n7'
    await flushAsync()

    const text = serializeNodeExport(buildNodeExport(
      { caseName: '别的用例', datasetName: '场景X', nodeId: 'n3', nodeLabel: '修改提单' },
      {
        body: {
          bl_no: { source: 'constant', value: '来自别处' },
          // n9 在 B 的画布里不存在
          order_id: { source: 'ref', node_id: 'n9', var_path: 'order_id' },
          customer: { source: 'sql', sql: 'select id from t where x = {{n9.order_id}}' },
        },
        headers: { 'X-Trace': { source: 'constant', value: 't-1' } },
      },
    ))
    buttonByText(host, '导入').click()
    await flushAsync()
    setTextarea(host, '.el-dialog textarea[placeholder^="粘贴该节点"]', text)
    buttonByText(host, '解析预览').click()
    await flushAsync()
    const dialogText = (host.querySelector('.el-dialog') as HTMLElement).textContent || ''
    expect(dialogText).toContain('新增 1 个、替换 1 个参数；跳过 2 个')

    buttonByText(host, '应用到草稿').click()
    await flushAsync()
    expect(state.drafts.n7.params).toEqual({
      body: { bl_no: { source: 'constant', value: '来自别处' }, remark: { source: 'constant', value: '只属于 B' } },
      headers: { 'X-Trace': { source: 'constant', value: 't-1' } },
    })
    expect(document.body.textContent).toContain('跳过 2 个（引用了本用例没有的节点）')
  })

  it('粘贴的仍是请求体（不是节点导出）：走原来的流程，只替换常量', async () => {
    const { state, host } = await mountView()
    state.selectCase(CASES[1])
    await flushAsync()
    state.activeNodeId = 'n7'
    await flushAsync()

    buttonByText(host, '导入').click()
    await flushAsync()
    setTextarea(host, '.el-dialog textarea[placeholder^="粘贴该节点"]', '{"bl_no":"NEW","qty":2}')
    buttonByText(host, '解析预览').click()
    await flushAsync()
    expect((host.querySelector('.el-dialog') as HTMLElement).textContent).toContain('导入请求体')
    buttonByText(host, '应用到草稿').click()
    await flushAsync()
    expect(state.drafts.n7.params).toEqual({
      body: {
        bl_no: { source: 'constant', value: 'NEW' },
        remark: { source: 'constant', value: '只属于 B' },
        qty: { source: 'constant', value: 2 },
      },
    })
  })
})
