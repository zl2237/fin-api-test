import { describe, it, expect, vi } from 'vitest'
import { createApp, defineComponent, nextTick } from 'vue'
import type { NodeParams } from '@/api'
import { buildNodeExport, serializeNodeExport } from '@/utils/nodeTransfer'

/**
 * 「导入」对话框的节点导出流程（另一个节点「导出」的 JSON）。
 * Element Plus 组件用轻量替身：这里看的是识别、对照与对外发出的事件；
 * 真实渲染下的完整链路（导出 → 换用例 → 导入 → 保存）在 views/__tests__/DatasetManage.transfer.test.ts。
 */

/** 别的用例的节点 n3：一个指向上游 n1，一个指向「本节点」n3 */
const EXP = buildNodeExport(
  { caseName: 'A 用例', datasetName: '场景A', nodeId: 'n3', nodeLabel: '修改提单' },
  {
    body: {
      bl_no: { source: 'constant', value: 'SMOK-A' },
      order_id: { source: 'ref', node_id: 'n1', var_path: 'order_id' },
      fee: { source: 'func', func: 'concat', args: [{ name: 'a', kind: 'ref', node_id: 'n3', var_path: 'currency' }] },
    },
  },
)
const TARGET: NodeParams = { body: { bl_no: { source: 'constant', value: 'SMOK-B' } } }

const Host = defineComponent({
  props: {
    initParams: { type: Object as () => NodeParams, required: true },
    initNodeIds: { type: Array as () => string[], required: true },
    initTarget: { type: String, required: true },
  },
  data() {
    return {
      visible: false, params: this.initParams as NodeParams | undefined, nodeIds: this.initNodeIds, target: this.initTarget,
      applied: [] as Array<Record<string, unknown>>,
    }
  },
  template: `<ImportJsonDialog ref="dlg" v-model:visible="visible" :body="params?.body || {}" :params="params"
                :node-ids="nodeIds" :target-node-id="target" @apply-params="(p, c) => applied.push({ params: p, counts: c })"
                @apply="(b, r, a) => applied.push({ body: b, replaced: r, added: a })" />`,
})

async function mount(params: NodeParams, nodeIds: string[], target: string) {
  const { default: ImportJsonDialog } = await import('../ImportJsonDialog.vue')
  const app = createApp(Host, { initParams: params, initNodeIds: nodeIds, initTarget: target })
  app.component('ImportJsonDialog', ImportJsonDialog)
  app.component('el-dialog', {
    props: ['modelValue', 'title'],
    template: '<section class="el-dialog"><h1>{{ title }}</h1><slot /><footer><slot name="footer" /></footer></section>',
  })
  app.component('el-input', {
    props: ['modelValue', 'type', 'rows', 'placeholder'],
    emits: ['update:modelValue'],
    template: `<textarea :value="modelValue" :placeholder="placeholder" @input="$emit('update:modelValue', $event.target.value)" />`,
  })
  app.component('el-button', {
    props: ['disabled', 'type', 'size', 'plain', 'loading'],
    emits: ['click'],
    template: '<button :disabled="disabled" @click="$emit(\'click\', $event)"><slot /></button>',
  })
  app.component('el-table', { props: ['data'], template: '<div class="el-table" :data-rows="data ? data.length : 0" />' })
  app.component('el-table-column', { template: '<span />' })
  app.component('el-tag', { props: ['type', 'size'], template: '<span class="el-tag"><slot /></span>' })
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm: any = app.mount(host)
  await nextTick()
  return { vm, host, dlg: () => (vm.$refs.dlg as any).$.setupState }
}

function buttonByText(host: HTMLElement, text: string): HTMLButtonElement {
  const btn = [...host.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === text)
  expect(btn, `找不到按钮「${text}」`).toBeTruthy()
  return btn!
}

async function pasteAndPreview(host: HTMLElement, text: string) {
  const textarea = host.querySelector('textarea') as HTMLTextAreaElement
  textarea.value = text
  textarea.dispatchEvent(new Event('input'))
  await nextTick()
  buttonByText(host, '解析预览').click()
  await nextTick()
}

describe('ImportJsonDialog：节点导出', () => {
  it('认出导出后按当前节点逐个对照；应用时发出整份参数（取值来源一起还原）', async () => {
    const { vm, host, dlg } = await mount(TARGET, ['n1', 'n7'], 'n7')
    vm.visible = true
    await nextTick()
    await pasteAndPreview(host, serializeNodeExport(EXP))

    expect(dlg().title).toBe('导入节点入参（来自数据集导出）')
    expect(dlg().nodeParsed.plan.counts).toEqual({ add: 2, replace: 1, same: 0, skip: 0, kept: 0 })
    expect(dlg().nodeSummary).toBe('新增 2 个、替换 1 个参数')
    expect(dlg().sourceText).toBe('来自 用例「A 用例」数据集「场景A」节点「修改提单」')

    buttonByText(host, '应用到草稿').click()
    await nextTick()
    expect(vm.applied).toHaveLength(1)
    expect(vm.applied[0].counts).toEqual({ add: 2, replace: 1, same: 0, skip: 0, kept: 0 })
    expect(vm.applied[0].params).toEqual({
      body: {
        bl_no: { source: 'constant', value: 'SMOK-A' },
        order_id: { source: 'ref', node_id: 'n1', var_path: 'order_id' },
        fee: { source: 'func', func: 'concat', args: [{ name: 'a', kind: 'ref', node_id: 'n7', var_path: 'currency' }] },
      },
    })
    expect(vm.visible).toBe(false)
  })

  it('同一份导出依次导入别的节点：再打开时按当前节点重新对照（「本节点」引用跟着换）', async () => {
    const { vm, host, dlg } = await mount(TARGET, ['n1', 'n7', 'n8'], 'n7')
    vm.visible = true
    await nextTick()
    await pasteAndPreview(host, serializeNodeExport(EXP))
    expect(dlg().nodeParsed.plan.next.body.fee.args[0].node_id).toBe('n7')

    // 换到节点 n8 再打开：粘贴的内容留着，预览按 n8 重算
    vm.target = 'n8'
    vm.visible = false
    await nextTick()
    vm.visible = true
    await nextTick()
    expect(dlg().nodeParsed.plan.next.body.fee.args[0].node_id).toBe('n8')
    expect(host.querySelector('textarea')!.value).toBe(serializeNodeExport(EXP))
  })

  it('引用了本用例没有的节点：跳过；全都导不进去时「应用到草稿」不可用', async () => {
    const { vm, host, dlg } = await mount(TARGET, ['n7'], 'n7')        // 画布里没有 n1
    vm.visible = true
    await nextTick()
    await pasteAndPreview(host, serializeNodeExport(buildNodeExport(
      { caseName: 'A 用例', datasetName: '场景A', nodeId: 'n3', nodeLabel: '修改提单' },
      { body: { order_id: { source: 'ref', node_id: 'n1', var_path: 'order_id' } } },
    )))
    expect(dlg().nodeParsed.plan.counts).toEqual({ add: 0, replace: 0, same: 0, skip: 1, kept: 1 })
    expect(dlg().nodeSummary).toBe('新增 0 个、替换 0 个参数；跳过 1 个；本节点另有 1 个参数导出里没有，保持不动')
    expect(buttonByText(host, '应用到草稿').disabled).toBe(true)
  })

  it('导出版本不支持：说明原因，不落进请求体流程', async () => {
    const { vm, host, dlg } = await mount(TARGET, ['n1'], 'n1')
    vm.visible = true
    await nextTick()
    await pasteAndPreview(host, JSON.stringify({ ...EXP, version: 99 }))
    expect(dlg().title).toBe('导入节点入参（来自数据集导出）')
    expect(host.textContent).toContain('不支持的导出版本（99）')
    expect(buttonByText(host, '应用到草稿').disabled).toBe(true)
  })

  it('粘贴的仍是请求体：走原流程（只替换 / 新增常量），标题与原来一样', async () => {
    const { vm, host, dlg } = await mount(TARGET, ['n1'], 'n1')
    vm.visible = true
    await nextTick()
    await pasteAndPreview(host, '{"bl_no":"NEW","qty":2}')
    expect(dlg().nodeParsed).toBeNull()
    expect(dlg().title).toBe('导入请求体（JSON / 表单 / cURL 自动识别）')
    expect((host.querySelector('h1') as HTMLElement).textContent).toContain('导入请求体')
    buttonByText(host, '应用到草稿').click()
    await nextTick()
    // 走的是 apply 事件（只带 body），不是 applyParams
    expect(vm.applied).toEqual([{ body: { bl_no: { source: 'constant', value: 'NEW' }, qty: { source: 'constant', value: 2 } },
                                  replaced: 1, added: 1 }])
    expect(vm.visible).toBe(false)
  })
})
