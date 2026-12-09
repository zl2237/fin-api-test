import { describe, it, expect } from 'vitest'
import type { NodeParams } from '@/api'
import {
  NODE_EXPORT_KIND,
  buildNodeExport,
  countParams,
  iterSpecRefs,
  nodeParamsFilename,
  parseNodeExport,
  planNodeImport,
  retargetRefs,
  serializeNodeExport,
  summarizeParams,
} from '../nodeTransfer'

/** 用例 A 的节点 n3：四种来源都有，引用分别指向上游 n1 与本节点 n3 */
const PARAMS: NodeParams = {
  body: {
    bl_no: { source: 'constant', value: 'SMOK20261209' },
    qty: { source: 'func', func: 'rand_int', args: [{ name: 'min', kind: 'const', value: 1 }, { name: 'max', kind: 'const', value: 9 }] },
    order_id: { source: 'ref', node_id: 'n1', var_path: 'order_id' },
    self_total: { source: 'ref', node_id: 'n3', var_path: 'amount' },
    customer: { source: 'sql', sql: 'select id from t where bl_no = {{n3.bl_no}} and o = {{n1.order_id}}', column: 'id' },
    lines: { source: 'constant', value: [{ sku: { source: 'ref', node_id: 'n3', var_path: 'sku' } }] },
    fee: { source: 'func', func: 'concat', args: [{ name: 'a', kind: 'ref', node_id: 'n3', var_path: 'currency' }] },
  },
  headers: { 'X-Trace': { source: 'constant', value: 't-1' } },
}
const META = { caseName: '提单改单', datasetName: '场景A', nodeId: 'n3', nodeLabel: '修改提单', apiName: 'POST /order/update' }

/** 用例 B 的节点 n7：已有两个参数，画布里有 n1、n7、n8 */
const TARGET: NodeParams = {
  body: {
    bl_no: { source: 'constant', value: '旧值' },
    remark: { source: 'constant', value: 'B 自己的参数' },
    qty: { source: 'func', func: 'rand_int', args: [{ name: 'min', kind: 'const', value: 1 }, { name: 'max', kind: 'const', value: 9 }] },
  },
}
const CTX = { sourceNodeId: 'n3', targetNodeId: 'n7', nodeIds: new Set(['n1', 'n7', 'n8']) }

describe('节点入参导出', () => {
  it('组装 → 序列化 → 识别：每个参数连取值来源一起原样回来', () => {
    const text = serializeNodeExport(buildNodeExport(META, PARAMS, new Date(2026, 11, 9, 18, 5, 7)))
    const parsed = parseNodeExport(text)
    expect(parsed.recognized).toBe(true)
    if (!('export' in parsed)) throw new Error('应当识别为节点导出')
    expect(parsed.export).toEqual({
      kind: NODE_EXPORT_KIND,
      version: 1,
      exported_at: '2026-12-09 18:05:07',
      case: '提单改单',
      dataset: '场景A',
      node: 'n3',
      node_label: '修改提单',
      api: 'POST /order/update',
      params: PARAMS,
    })
  })

  it('导出的是快照：之后改草稿不影响已导出的内容', () => {
    const draft = JSON.parse(JSON.stringify(PARAMS)) as NodeParams
    const exp = buildNodeExport(META, draft)
    draft.body!.bl_no.value = '后来改的'
    delete draft.headers!['X-Trace']
    expect(exp.params.body!.bl_no.value).toBe('SMOK20261209')
    expect(Object.keys(exp.params.headers!)).toEqual(['X-Trace'])
  })

  it('空的分组不带出去；节点没有参数时 params 是空对象', () => {
    expect(buildNodeExport(META, { body: { a: { source: 'constant', value: 1 } }, headers: {} }).params)
      .toEqual({ body: { a: { source: 'constant', value: 1 } } })
    expect(buildNodeExport(META, {}).params).toEqual({})
    expect(buildNodeExport({ caseName: 'c', datasetName: 'd', nodeId: 'n1' }, {}).node_label).toBe('n1')  // 没有节点名就用 id
  })

  it('概况：按分组与来源计数', () => {
    expect(summarizeParams(PARAMS)).toBe('请求体 7 项、请求头 1 项：常量 3、函数 2、引用 2、SQL 1')
    expect(summarizeParams({})).toBe('')
    expect(countParams({ body: { x: { source: 'weird' } as any, y: null as any, z: { source: 'ref', node_id: 'n1', var_path: 'a' } } }).total).toBe(1)
  })

  it('下载文件名去掉不能出现在文件名里的字符', () => {
    const exp = buildNodeExport({ caseName: '提单/改单: 流程', datasetName: '"场景A"', nodeId: 'n3', nodeLabel: '修改<提单>' }, PARAMS)
    expect(nodeParamsFilename(exp)).toBe('节点入参_提单_改单_ 流程__场景A__修改_提单_.json')
  })
})

describe('识别节点导出', () => {
  const exp = buildNodeExport(META, PARAMS)

  it('请求体 JSON、表单串、cURL 都不算节点导出（包括碰巧带 kind 字段的请求体）', () => {
    expect(parseNodeExport('{"bl_no":"SMOK1","qty":2}')).toEqual({ recognized: false })
    expect(parseNodeExport('[{"bl_no":"SMOK1"}]')).toEqual({ recognized: false })
    expect(parseNodeExport('{"kind":"refund","amount":1}')).toEqual({ recognized: false })
    expect(parseNodeExport('bl_no=SMOK1&qty=2')).toEqual({ recognized: false })
    expect(parseNodeExport("curl -X POST http://sut/order -d '{\"kind\":\"fin-dataset-node\"}'")).toEqual({ recognized: false })
    expect(parseNodeExport('')).toEqual({ recognized: false })
  })

  it('kind 对得上但内容不对：给出明确原因，不落进请求体解析', () => {
    const bump = (patch: Record<string, unknown>) => JSON.stringify({ ...exp, ...patch })
    expect(parseNodeExport(bump({ version: 2 }))).toEqual({
      recognized: true, error: '不支持的导出版本（2）：请把平台升级到最新后再导入',
    })
    expect(parseNodeExport(JSON.stringify({ kind: NODE_EXPORT_KIND }))).toEqual({
      recognized: true, error: '不支持的导出版本（undefined）：请把平台升级到最新后再导入',
    })
    expect(parseNodeExport(bump({ params: undefined }))).toEqual({
      recognized: true, error: '导出内容不完整（没有节点参数）：请重新导出',
    })
    expect(parseNodeExport(bump({ params: { body: 'not-an-object' } }))).toEqual({
      recognized: true, error: '导出内容损坏（请求体不是对象）：请重新导出',
    })
  })

  it('JSON 坏了不算节点导出：交给请求体解析去报「JSON 解析失败」', () => {
    expect(parseNodeExport('{"kind":"fin-dataset-node",')).toEqual({ recognized: false })
  })

  it('手工缺的元数据按空串补齐，缺的分组不带；前后空白不影响识别', () => {
    const parsed = parseNodeExport('\n {"kind":"fin-dataset-node","version":1,"params":{"body":{}}} \n')
    if (!('export' in parsed)) throw new Error('应当识别为节点导出')
    expect(parsed.export).toEqual({
      kind: NODE_EXPORT_KIND, version: 1, exported_at: '', case: '', dataset: '', node: '', node_label: '', api: '',
      params: { body: {} },
    })
  })
})

describe('引用扫描：与后端 iter_spec_refs 同一套规则', () => {
  it('ref、函数的引用型入参、SQL 占位、常量里内嵌的来源都能扫出来', () => {
    expect(iterSpecRefs(PARAMS.body!.qty)).toEqual([])
    expect(iterSpecRefs(PARAMS.body!.order_id)).toEqual([['n1', 'order_id']])
    expect(iterSpecRefs(PARAMS.body!.fee)).toEqual([['n3', 'currency']])
    expect(iterSpecRefs(PARAMS.body!.customer)).toEqual([['n3', 'bl_no'], ['n1', 'order_id']])
    expect(iterSpecRefs(PARAMS.body!.lines)).toEqual([['n3', 'sku']])
    // 整个节点
    expect(iterSpecRefs(PARAMS)).toEqual([
      ['n1', 'order_id'], ['n3', 'amount'], ['n3', 'bl_no'], ['n1', 'order_id'], ['n3', 'sku'], ['n3', 'currency'],
    ])
  })

  it('占位里的节点 id 取第一个点之前；没有点的占位变量路径为空；缺字段的引用节点为空', () => {
    expect(iterSpecRefs({ source: 'sql', sql: '{{order.detail.info}} {{total}}' })).toEqual([['order', 'detail.info'], ['total', '']])
    expect(iterSpecRefs({ source: 'ref' })).toEqual([['', '']])
    expect(iterSpecRefs({ source: 'sql' })).toEqual([])
  })
})

describe('改写「本节点」引用', () => {
  it('ref、函数入参、SQL 占位、常量里内嵌的：指向 n3 的都改成 n7', () => {
    const out = retargetRefs(PARAMS, 'n3', 'n7') as NodeParams
    expect(out.body!.self_total).toEqual({ source: 'ref', node_id: 'n7', var_path: 'amount' })
    expect(out.body!.fee).toEqual({ source: 'func', func: 'concat', args: [{ name: 'a', kind: 'ref', node_id: 'n7', var_path: 'currency' }] })
    expect(out.body!.customer).toEqual({
      source: 'sql', column: 'id', sql: 'select id from t where bl_no = {{n7.bl_no}} and o = {{n1.order_id}}',
    })
    expect((out.body!.lines.value as any[])[0].sku).toEqual({ source: 'ref', node_id: 'n7', var_path: 'sku' })
    expect(out.body!.order_id).toEqual({ source: 'ref', node_id: 'n1', var_path: 'order_id' })   // 指向别人的不动
  })

  it('占位按节点 id 精确比对：n1 不会误伤 n10', () => {
    const out = retargetRefs({ source: 'sql', sql: '{{n1.a}} {{n10.b}} {{x_n1.c}}' }, 'n1', 'n7') as any
    expect(out.sql).toBe('{{n7.a}} {{n10.b}} {{x_n1.c}}')
  })

  it('返回的是拷贝，原对象不动', () => {
    const before = JSON.stringify(PARAMS)
    retargetRefs(PARAMS, 'n3', 'n7')
    expect(JSON.stringify(PARAMS)).toBe(before)
  })
})

describe('导入对照', () => {
  it('A 用例节点 n3 的入参导入 B 用例的节点 n7：新增、替换、相同各自归类', () => {
    const plan = planNodeImport(TARGET, PARAMS, CTX)
    // 导出里的 8 个参数逐个有交代（请求体 7 个在前、请求头 1 个在后）
    expect(plan.rows.map((r) => [r.group, r.path, r.action])).toEqual([
      ['body', 'bl_no', 'replace'],
      ['body', 'qty', 'same'],            // 键的顺序不同、内容相同：不算改动
      ['body', 'order_id', 'add'],
      ['body', 'self_total', 'add'],
      ['body', 'customer', 'add'],
      ['body', 'lines', 'add'],
      ['body', 'fee', 'add'],
      ['headers', 'X-Trace', 'add'],
    ])
    expect(plan.counts).toEqual({ add: 6, replace: 1, same: 1, skip: 0, kept: 1 })   // kept：B 自己的 remark
    expect(plan.rows[0].before).toEqual({ source: 'constant', value: '旧值' })
    expect(plan.rows[0].after).toEqual({ source: 'constant', value: 'SMOK20261209' })
  })

  it('指向「导出节点自己」的引用跟着节点走：n3 改写成目标的 n7；指向上游 n1 的原样保留', () => {
    const { next } = planNodeImport(TARGET, PARAMS, CTX)
    expect(next.body!.self_total).toEqual({ source: 'ref', node_id: 'n7', var_path: 'amount' })
    expect(next.body!.fee.args).toEqual([{ name: 'a', kind: 'ref', node_id: 'n7', var_path: 'currency' }])
    expect((next.body!.customer as any).sql).toContain('{{n7.bl_no}}')
    expect((next.body!.customer as any).sql).toContain('{{n1.order_id}}')
    expect(next.body!.order_id).toEqual({ source: 'ref', node_id: 'n1', var_path: 'order_id' })
  })

  it('引用了目标用例没有的节点：这个参数跳过、保持当前值，其余照常导入', () => {
    const plan = planNodeImport(TARGET, PARAMS, { ...CTX, nodeIds: new Set(['n7', 'n8']) })   // B 的画布里没有 n1
    const byPath = Object.fromEntries(plan.rows.map((r) => [`${r.group}.${r.path}`, r]))
    expect(byPath['body.order_id']).toMatchObject({ action: 'skip', note: '引用了本用例没有的节点 n1，保持当前值' })
    expect(byPath['body.order_id'].after).toBeUndefined()
    expect(byPath['body.customer']).toMatchObject({ action: 'skip', note: '引用了本用例没有的节点 n1，保持当前值' })
    // 当前节点已有值的被跳过时，导入后还是当前值
    expect(byPath['body.bl_no']).toMatchObject({ action: 'replace' })
    expect(plan.next.body!.self_total).toEqual({ source: 'ref', node_id: 'n7', var_path: 'amount' })   // 本节点引用不受影响
    expect(plan.counts).toEqual({ add: 4, replace: 1, same: 1, skip: 2, kept: 1 })
    expect('order_id' in plan.next.body!).toBe(false)
  })

  it('被跳过的参数当前节点已有值时保持不动；没写节点的引用也算缺失', () => {
    const target: NodeParams = { body: { order_id: { source: 'constant', value: '留着我' }, broken: { source: 'constant', value: 1 } } }
    const incoming: NodeParams = {
      body: {
        order_id: { source: 'ref', node_id: 'n9', var_path: 'x' },
        broken: { source: 'ref', var_path: 'x' },
        junk: 'not-a-spec' as any,
      },
    }
    const plan = planNodeImport(target, incoming, CTX)
    expect(plan.next).toEqual(target)
    expect(plan.rows.map((r) => [r.path, r.action, r.note])).toEqual([
      ['order_id', 'skip', '引用了本用例没有的节点 n9，保持当前值'],
      ['broken', 'skip', '引用了本用例没有的节点 （未指定节点），保持当前值'],
      ['junk', 'skip', '格式不对，已跳过'],
    ])
    expect(plan.counts).toEqual({ add: 0, replace: 0, same: 0, skip: 3, kept: 0 })
  })

  it('当前节点独有的参数保持不动；不给它凭空添一个空的请求头', () => {
    const target: NodeParams = { body: { a: { source: 'constant', value: 1 }, mine: { source: 'constant', value: 2 } } }
    const incoming: NodeParams = { body: { a: { source: 'constant', value: 1 } } }
    const plan = planNodeImport(target, incoming, CTX)
    expect(plan.next).toEqual(target)
    expect(plan.counts).toEqual({ add: 0, replace: 0, same: 1, skip: 0, kept: 1 })
    expect('headers' in plan.next).toBe(false)
  })

  it('不改动传入的两个对象；导出里没写节点 id 时原样照搬', () => {
    const target = JSON.parse(JSON.stringify(TARGET)) as NodeParams
    const incoming = JSON.parse(JSON.stringify(PARAMS)) as NodeParams
    const before = JSON.stringify([target, incoming])
    planNodeImport(target, incoming, CTX)
    expect(JSON.stringify([target, incoming])).toBe(before)

    // 导出里没写节点 id 时无从判断哪条是「本节点」引用：不做改写、原样照搬（引用的节点在目标用例里存在才带得过去）
    const plan = planNodeImport({}, incoming, { sourceNodeId: '', targetNodeId: 'n7', nodeIds: new Set(['n1', 'n3', 'n7']) })
    expect(plan.next.body!.self_total).toEqual({ source: 'ref', node_id: 'n3', var_path: 'amount' })
    expect(plan.next.body!.customer).toEqual(PARAMS.body!.customer)
    expect(plan.next.body!.lines).toEqual(PARAMS.body!.lines)
    expect(plan.counts).toEqual({ add: 8, replace: 0, same: 0, skip: 0, kept: 0 })
  })

  it('导出里没写节点 id 时，没写节点的引用不会被当成「本节点」引用放行', () => {
    const incoming: NodeParams = { body: { broken: { source: 'ref', var_path: 'x' } } }
    const plan = planNodeImport({}, incoming, { sourceNodeId: '', targetNodeId: 'n7', nodeIds: new Set(['n7']) })
    expect(plan.next).toEqual({ body: {} })
    expect(plan.rows[0]).toMatchObject({ action: 'skip', note: '引用了本用例没有的节点 （未指定节点），保持当前值' })
  })

  it('真正走一遍导出文本（JSON 往返之后）与直接用对象导入，结果一致', () => {
    const text = serializeNodeExport(buildNodeExport(META, PARAMS))
    const parsed = parseNodeExport(text)
    if (!('export' in parsed)) throw new Error('应当识别为节点导出')
    expect(planNodeImport(TARGET, parsed.export.params, { ...CTX, sourceNodeId: parsed.export.node }))
      .toEqual(planNodeImport(TARGET, PARAMS, CTX))
  })
})
