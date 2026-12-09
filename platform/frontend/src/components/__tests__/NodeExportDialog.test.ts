import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick } from 'vue'

/** 导出节点入参对话框：展示的就是要复制 / 下载的那份 JSON；复制失败有手动复制的退路。 */

vi.mock('@/utils/clipboard', () => ({
  copyText: vi.fn(async () => {}),
}))

import { copyText } from '@/utils/clipboard'
import { buildNodeExport, nodeParamsFilename, serializeNodeExport } from '@/utils/nodeTransfer'

const EXP = buildNodeExport(
  { caseName: '提单改单', datasetName: '场景A', nodeId: 'n3', nodeLabel: '修改提单', apiName: 'POST /order/update' },
  {
    body: {
      bl_no: { source: 'constant', value: 'SMOK20261209' },
      order_id: { source: 'ref', node_id: 'n1', var_path: 'order_id' },
    },
    headers: { 'X-Trace': { source: 'constant', value: 't-1' } },
  },
)
const EMPTY = buildNodeExport({ caseName: 'c', datasetName: 'd', nodeId: 'n1', nodeLabel: '登录' }, {})

let clicked: Array<{ name: string; href: string }> = []
let blobs: Blob[] = []

beforeEach(() => {
  clicked = []
  blobs = []
  vi.clearAllMocks()
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true, writable: true, value: vi.fn((b: Blob) => { blobs.push(b); return 'blob:mock' }),
  })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, writable: true, value: vi.fn() })
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    clicked.push({ name: this.download, href: this.href })
  })
})

afterEach(() => {
  vi.restoreAllMocks()
})

async function mount(exported: typeof EXP | null, dirty = false) {
  const { default: NodeExportDialog } = await import('../NodeExportDialog.vue')
  const app = createApp(NodeExportDialog as any, {
    visible: true, exported, dirty, 'onUpdate:visible': () => {},
  })
  app.component('el-dialog', {
    props: ['modelValue', 'title'],
    template: '<section class="el-dialog"><h1>{{ title }}</h1><slot /><footer><slot name="footer" /></footer></section>',
  })
  app.component('el-input', {
    props: ['modelValue', 'type', 'rows', 'readonly'],
    emits: ['click'],
    template: '<textarea class="el-input" :value="modelValue" :readonly="readonly" @click="$emit(\'click\', $event)" />',
  })
  app.component('el-button', {
    props: ['disabled', 'type', 'size', 'plain', 'loading'],
    emits: ['click'],
    template: '<button class="el-button" :disabled="disabled" @click="$emit(\'click\', $event)"><slot /></button>',
  })
  app.component('el-tag', { props: ['type', 'size'], template: '<span class="el-tag"><slot /></span>' })
  const host = document.createElement('div')
  document.body.appendChild(host)
  app.mount(host)
  await nextTick()
  return host
}

function buttonByText(host: HTMLElement, text: string): HTMLButtonElement {
  const btn = [...host.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === text)
  expect(btn, `找不到按钮「${text}」`).toBeTruthy()
  return btn!
}

describe('NodeExportDialog 导出节点入参', () => {
  it('显示出处、概况与整份 JSON；点「复制」交给统一的复制入口', async () => {
    const host = await mount(EXP)
    const text = (host.querySelector('textarea') as HTMLTextAreaElement).value
    expect(text).toBe(serializeNodeExport(EXP))
    expect(JSON.parse(text).params.body.order_id).toEqual({ source: 'ref', node_id: 'n1', var_path: 'order_id' })   // 取值来源在里面
    const meta = (host.querySelector('.export-meta') as HTMLElement).textContent || ''
    for (const part of ['用例「提单改单」', '数据集「场景A」', '节点「修改提单」', 'POST /order/update']) expect(meta).toContain(part)
    expect((host.querySelector('.export-sum') as HTMLElement).textContent).toBe('请求体 2 项、请求头 1 项：常量 2、引用 1')
    expect(host.querySelector('.el-tag')).toBeNull()                                   // 没有未保存的改动

    buttonByText(host, '复制').click()
    await nextTick()
    expect(copyText).toHaveBeenCalledWith(text, expect.stringContaining('点「导入」'))
  })

  it('草稿有未保存的改动时如实标出', async () => {
    const host = await mount(EXP, true)
    expect((host.querySelector('.el-tag') as HTMLElement).textContent).toContain('含未保存的改动')
  })

  it('下载：文件名带用例 / 数据集 / 节点，内容就是这份 JSON', async () => {
    const host = await mount(EXP)
    buttonByText(host, '下载').click()
    await nextTick()
    expect(clicked).toHaveLength(1)
    expect(clicked[0]).toEqual({ name: nodeParamsFilename(EXP), href: 'blob:mock' })
    expect(clicked[0].name).toBe('节点入参_提单改单_场景A_修改提单.json')
    expect(blobs).toHaveLength(1)
    expect(blobs[0].size).toBe(new TextEncoder().encode(serializeNodeExport(EXP)).length)   // 字节数（含中文）
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:mock')
  })

  it('节点还没有配置参数：显示空状态，复制 / 下载不可用', async () => {
    const host = await mount(EMPTY)
    expect(host.textContent).toContain('该节点还没有配置参数')
    expect(host.querySelector('textarea')).toBeNull()
    expect(buttonByText(host, '复制').disabled).toBe(true)
    expect(buttonByText(host, '下载').disabled).toBe(true)
  })

  it('点一下文本框就全选：复制按钮失败时可以手动复制', async () => {
    const host = await mount(EXP)
    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    const select = vi.spyOn(textarea, 'select')
    textarea.click()
    expect(select).toHaveBeenCalled()
  })
})
