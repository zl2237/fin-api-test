<template>
  <div class="designer" v-loading="loading" element-loading-text="加载用例编排数据中...">
    <div v-if="loadError" class="app-load-error">
      <el-icon><WarningFilled /></el-icon>
      <span>{{ loadError }}</span>
      <el-button size="small" @click="initialLoad">重试</el-button>
    </div>
    <template v-else>
    <!-- 左侧接口列表（按分组树折叠，继承接口管理的分组与排序；返回入口统一收口到画布工具栏）。
         跨系统编排：各项目接口一视同仁——项目切换器默认本项目，可切到任意项目浏览其接口树 -->
    <div class="api-panel">
      <div class="panel-title">
        <span class="title-text">接口列表</span>
      </div>
      <!-- 项目切换：默认本项目（跟随全局项目上下文），切换即载入该项目的分组树 -->
      <el-select
        v-model="selectedApiProject"
        size="small"
        filterable
        placeholder="选择项目"
        class="panel-project"
      >
        <el-option v-for="p in panelProjectOptions" :key="p.id" :label="p.label" :value="p.id" />
      </el-select>
      <!-- 接口搜索：接口上百时免逐级展开找目标（与节点配置抽屉的 filterable 对等） -->
      <el-input
        v-model="apiKeyword"
        size="small"
        clearable
        placeholder="搜索接口名称/路径"
        class="panel-search"
      >
        <template #prefix><el-icon><Search /></el-icon></template>
      </el-input>
      <div class="api-list">
        <div
          v-for="row in visibleGroupRows"
          :key="row.key"
          class="group-block"
        >
          <!-- 分组头（可折叠/展开；语义化 button 键盘可达） -->
          <button
            type="button"
            class="group-header"
            :class="{ 'is-open': row.isUngrouped || (row.expandable && isGroupExpanded(row.groupId!)) }"
            :style="{ paddingLeft: 10 + row.depth * 14 + 'px' }"
            :aria-expanded="row.expandable ? isGroupExpanded(row.groupId!) : undefined"
            @click="onToggleGroup(row)"
          >
            <el-icon
              v-if="row.expandable"
              class="expand-icon"
              :class="{ expanded: isGroupExpanded(row.groupId!) }"
            ><CaretRight /></el-icon>
            <span v-else class="expand-spacer" />
            <span class="group-name">{{ row.name }}</span>
            <span class="group-count">{{ row.isUngrouped ? apisOf(null, apiKeyword || undefined).length : countApisWithDescendants(row.groupId!) }}</span>
          </button>
          <!-- 分组下的直接接口（仅展开时显示；点击添加为画布节点，语义化 button）。
               非本项目接口带项目徽标：一眼可辨节点来自哪个系统 -->
          <div
            v-if="row.isUngrouped || isGroupExpanded(row.groupId!)"
            :style="{ paddingLeft: 10 + row.depth * 14 + 'px' }"
          >
            <button
              v-for="a in apisOf(row.groupId, apiKeyword || undefined)"
              :key="a.id"
              type="button"
              class="api-item"
              :title="`${a.method} ${a.path}`"
              @click="onAddNode(a)"
            >
              <span class="api-item-name">{{ a.name }}<el-tag v-if="selectedApiProject !== caseData.project_id" size="small" effect="plain" class="cross-badge">{{ panelProjectName(selectedApiProject) }}</el-tag></span>
              <span class="api-item-path">{{ a.method }} {{ a.path }}</span>
            </button>
          </div>
        </div>
        <EmptyState v-if="apiList.length && apiKeyword && !filteredApiCount" description="无匹配接口" :image-size="60" />
        <EmptyState v-if="!apiList.length" description="该项目暂无接口，请先到接口管理新增" :image-size="60" />
      </div>
    </div>

    <!-- 中央画布 -->
    <div class="canvas-wrap">
      <div class="canvas-toolbar">
        <div class="toolbar-left">
          <el-button link @click="onBack">
            <el-icon><ArrowLeft /></el-icon>返回列表
          </el-button>
          <el-input v-model="caseData.name" style="width: 260px" placeholder="用例名称" />
          <el-input v-model="caseData.description" style="width: 260px" placeholder="用例描述（可选）" />
        </div>
        <div class="toolbar-right">
          <span class="dirty-tip">{{ dirty ? '有未保存改动' : '已保存' }}</span>
          <!-- 执行环境=用例绑定属性（严格绑定）：只读展示，改绑在用例列表行内。
               原全局环境选择器与执行解耦后成误导（选了 A 环境实际跑绑定环境），已移除 -->
          <EnvBadge v-if="caseData.env_id" :name="caseData.env_name" :id="caseData.env_id" />
          <el-tag v-else size="small" type="danger" effect="plain">环境未绑定</el-tag>
          <!-- dirty 圆点提示：抽屉「应用配置」只写内存，此处按钮才是持久化（双层保存语义可视化） -->
          <el-button type="primary" :class="{ 'save-dirty': dirty }" :loading="saving" @click="onSave">
            保存用例<span v-if="dirty" class="dirty-dot" aria-hidden="true" /><DrawCheck v-if="justSaved" :size="13" class="save-check" />
          </el-button>
          <el-button type="success" :loading="running" @click="onRun">执行</el-button>
        </div>
      </div>
      <!-- 画布本体层：浮动工具条的定位基准（顶栏不参与，避免 top 偏移压住执行按钮） -->
      <div class="canvas-body">
        <DagCanvas
          ref="canvasRef"
          v-model:nodes="nodes"
          v-model:edges="edges"
          :config-summary="configSummary"
          @node-open="onNodeOpen"
          @nodes-pasted="onNodesPasted"
          @link-mode-change="onLinkModeChange"
        />
        <!-- 画布浮动工具条：自动布局/连线/拆分（44e6d3b 样式与逻辑已在，此处补录遗漏的 DOM） -->
        <div class="canvas-float-bar" role="toolbar" aria-label="画布工具">
          <el-tooltip content="自动布局：整理节点与连线走向" popper-class="app-tip" placement="left" :show-after="300">
            <button type="button" class="float-btn" aria-label="自动布局" @click="onAutoLayout">
              <el-icon><Grid /></el-icon>
            </button>
          </el-tooltip>
          <el-tooltip
            :content="linkMode ? linkHint : '连线模式：依次点击源节点和目标节点'"
            popper-class="app-tip"
            placement="left"
            :show-after="300"
          >
            <button
              type="button"
              :class="['float-btn', { active: linkMode }]"
              :aria-pressed="linkMode"
              aria-label="连线模式"
              @click="onToggleLinkMode"
            >
              <el-icon><Share /></el-icon>
            </button>
          </el-tooltip>
          <el-tooltip content="拆分选中节点为独立用例（子流程）" popper-class="app-tip" placement="left" :show-after="300">
            <button
              type="button"
              class="float-btn"
              :disabled="!caseData.id || splitScanning"
              aria-label="拆分选中节点"
              @click="onSplit"
            >
              <el-icon v-if="splitScanning" class="spin"><Loading /></el-icon>
              <el-icon v-else><Scissor /></el-icon>
            </button>
          </el-tooltip>
        </div>
        <!-- 画布操作：点击接口添加节点；单击选中、双击/Enter 打开配置；
             Delete 删除选中节点；Ctrl+C/V 复制粘贴；Ctrl+S 保存用例；双击连线删除 -->
      </div>
    </div>

    <!-- 节点配置抽屉 -->
    <NodeConfigDrawer
      v-model:visible="drawerVisible"
      :config="currentConfig"
      :apis="allApis"
      :envs-by-project="envsByProject"
      :ref-groups="refGroups"
      @save="onConfigSave"
    />

    <!-- 拆分确认弹窗：选中节点抽离 + 跨界变量清单 -->
    <el-dialog v-model="splitVisible" title="拆分用例" width="min(580px, 92vw)" align-center :close-on-click-modal="false">
      <div class="split-tip">
        将把选中的 {{ splitNodeIds.length }} 个节点抽离为新用例（复制其配置与内部连线），原用例保留其余节点；
        两侧之间的连线会被移除。
      </div>
      <div class="split-nodes">
        <el-tag v-for="id in splitNodeIds" :key="id" size="small" class="split-tag">{{ nodeLabel(id) }}</el-tag>
      </div>
      <template v-if="splitScan && (splitScan.outgoing.length || splitScan.incoming.length)">
        <el-alert
          type="warning"
          :closable="false"
          show-icon
          title="检测到跨界变量引用"
          description="以下变量在两侧用例间传递。拆分后配置原样保留，但两侧各自运行时需先执行提取方，另一侧才能取到值。"
        />
        <div class="split-vars">
          <div v-for="v in splitScan.outgoing" :key="'o-' + v.var + v.consumer" class="split-var-row">
            <el-tag size="small" type="warning">{{ nodeLabel(v.var) }}</el-tag>
            <span>该节点产出被留驻节点「{{ nodeLabel(v.consumer) }}」引用 → 拆分后原用例将取不到</span>
          </div>
          <div v-for="v in splitScan.incoming" :key="'i-' + v.var + v.consumer" class="split-var-row">
            <el-tag size="small" type="warning">{{ nodeLabel(v.var) }}</el-tag>
            <span>该节点（留驻侧）产出被抽离节点「{{ nodeLabel(v.consumer) }}」引用 → 拆分后新用例将取不到</span>
          </div>
        </div>
      </template>
      <el-alert
        v-else
        type="success"
        :closable="false"
        show-icon
        title="未检测到跨界变量引用，可安全拆分"
      />
      <el-form :model="splitForm" label-width="90px" style="margin-top: 14px">
        <el-form-item label="新用例名" required>
          <el-input v-model="splitForm.new_name" placeholder="如：付款段" maxlength="200" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="splitVisible = false">取消</el-button>
        <el-button type="primary" :loading="splitLoading" @click="confirmSplit">确认拆分</el-button>
      </template>
    </el-dialog>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch, toRef, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowLeft, CaretRight, Search, Grid, Share, Scissor, Loading, WarningFilled } from '@element-plus/icons-vue'
import DagCanvas from '@/components/DagCanvas.vue'
import DrawCheck from '@/components/DrawCheck.vue'
import EnvBadge from '@/components/EnvBadge.vue'
import NodeConfigDrawer from '@/components/NodeConfigDrawer.vue'
import { caseApi, apiApi, apiGroupApi, datasetApi, envApi, type ApiDef, type ApiGroup, type Environment, type TestCase, type NodeConfig, type SplitVar } from '@/api'
import { useAppStore } from '@/stores'
import { useTabStore } from '@/stores/tabs'
import { useGroupTree, collectDescendantIds, type FlatGroup } from '@/composables/useGroupTree'
import { buildRefGroups, type RefGraphCtx } from '@/composables/useRefGroups'
import type { RefVarGroup } from '@/components/VarRefSelect.vue'
import { useExecutionRunner } from '@/composables/useExecutionRunner'
import { useTransientFlag } from '@/composables/useTransientFlag'
import EmptyState from '@/components/EmptyState.vue'

const route = useRoute()
const router = useRouter()
const store = useAppStore()
const tabStore = useTabStore()

// 执行轮询统一走 useExecutionRunner（定时器注册/卸载清理/超时策略单点管理）
const runner = useExecutionRunner()

// ===== 左栏接口面板：项目切换（跨系统编排，2026-11-12）=====
// 各项目接口一视同仁：默认展示本项目接口树，可切换到任意项目（分组树同构）。
// 点非本项目接口加节点时环境留空=跟随项目绑定（用例列表环境列可切，2026-11-13）。
const selectedApiProject = ref<number | null>(store.currentProjectId)
// 全项目接口（一次拉取；抽屉下拉 option-group / 换绑同步名称 / 左栏按选中项目过滤共用）
const allApiDefs = ref<ApiDef[]>([])
// 各项目分组缓存（切换即取，未访问过的项目现拉）+ 各项目环境（节点级绑定数据源）
const apiGroupsByProject = ref<Record<number, ApiGroup[]>>({})
const envsByProject = ref<Record<number, Environment[]>>({})
const allApis = allApiDefs
// 面板树数据 = 选中项目的接口（apiList 保持原名：下游 apisOf/计数/空态全部沿用）
const apiList = computed<ApiDef[]>(() =>
  allApiDefs.value.filter((a) => a.project_id === selectedApiProject.value))

/** 项目切换器选项：本项目置顶带标注，其余项目按 store 顺序 */
const panelProjectOptions = computed(() => {
  const cur = store.currentProjectId
  const projects = store.projects.map((p) => ({
    id: p.id,
    label: p.id === cur ? `${p.name}（本项目）` : p.name,
  }))
  return projects.sort((a, b) => (a.id === cur ? -1 : b.id === cur ? 1 : 0))
})

function panelProjectName(pid: number | null): string {
  return store.projects.find((p) => p.id === pid)?.name || `项目#${pid ?? '?'}`
}

// ===== 多级分组树（继承接口管理的分组层级与排序；展开记忆按面板项目隔离） =====
const flatGroups = computed<FlatGroup[]>(() =>
  (apiGroupsByProject.value[selectedApiProject.value ?? -1] || []).map(
    (g) => ({ id: g.id, parent_id: g.parent_id, name: g.name, sort_order: g.sort_order })),
)
const {
  tree,
  isExpanded: isGroupExpanded,
  toggleExpand: toggleGroupExpand,
  computeVisibleRows,
} = useGroupTree(flatGroups, computed(() => selectedApiProject.value), 'caseDesigner')

/** 主列表可见行：树扁平化 + 祖先展开可见性 + 未分组行（叶子分组有数据也可展开） */
const visibleGroupRows = computed(() => computeVisibleRows(apiList.value.some((a) => !a.group_id), (id) => apisOf(id).length))

/** 统计分组的接口数量（含所有子孙分组；搜索时只统计命中关键词的接口，与列表过滤口径一致） */
function countApisWithDescendants(groupId: number): number {
  const ids = [groupId, ...collectDescendantIds(tree.value, groupId)]
  const kw = apiKeyword.value.trim().toLowerCase()
  return apiList.value.filter(
    (a) => a.group_id != null && ids.includes(a.group_id) && (a.name.toLowerCase().includes(kw) || a.path.toLowerCase().includes(kw)),
  ).length
}

// 左侧接口搜索关键词（过滤分组内接口列表）
const apiKeyword = ref('')
const filteredApiCount = computed(() => {
  if (!apiKeyword.value) return apiList.value.length
  const kw = apiKeyword.value.toLowerCase()
  return apiList.value.filter((a) => a.name.toLowerCase().includes(kw) || a.path.toLowerCase().includes(kw)).length
})

/** 获取分组的直接接口（可按名称/路径关键词过滤） */
function apisOf(groupId: number | null, keyword?: string): ApiDef[] {
  let list: ApiDef[]
  if (groupId === null) list = apiList.value.filter((a) => !a.group_id)
  else list = apiList.value.filter((a) => a.group_id === groupId)
  if (!keyword) return list
  const kw = keyword.toLowerCase()
  return list.filter((a) => a.name.toLowerCase().includes(kw) || a.path.toLowerCase().includes(kw))
}

/** 切换分组展开/折叠（未分组行与不可展开的空分组不响应） */
function onToggleGroup(row: { groupId: number | null; isUngrouped: boolean; expandable?: boolean }) {
  if (row.isUngrouped || row.groupId == null || row.expandable === false) return
  toggleGroupExpand(row.groupId)
}
const caseData = ref<TestCase>(emptyCase())
const nodes = ref<any[]>([])
const edges = ref<any[]>([])
const configs = ref<NodeConfig[]>([])

/** 节点配置摘要：断言/提取计数与执行后等待（画布接线卡徽标行渲染用）。
 *  纯渲染层只读派生，不写入 node.data，因此不会进入持久化 payload */
const configSummary = computed<Record<string, { assertions: number; extracts: number; waitMs: number }>>(() => {
  const map: Record<string, { assertions: number; extracts: number; waitMs: number }> = {}
  for (const c of configs.value) {
    map[c.node_id] = {
      assertions: c.assertions?.length ?? 0,
      extracts: c.post_extract?.length ?? 0,
      waitMs: c.wait_after_ms ?? 0,
    }
  }
  return map
})
const canvasRef = ref<any>(null)
const drawerVisible = ref(false)
const selectedNodeId = ref<string | null>(null)
const saving = ref(false)
const running = ref(false)
const dirty = ref(false)
/** 保存成功就地反馈：按钮内对勾按笔画绘制 1.5s（替代全局 toast，画布视线不被拉走） */
const { active: justSaved, trigger: pulseSaved } = useTransientFlag(1500)
const loading = ref(false)
// 页面级加载失败（接口/用例编排数据拉取失败）：内联错误块 + 重试，不让画布静默空壳
const loadError = ref('')

async function initialLoad() {
  const id = Number(route.params.id)
  loading.value = !!id
  loadError.value = ''
  try {
    await loadApis()
    if (id) await loadCase(id)
  } catch (e: any) {
    loadError.value = e?.message || '加载用例编排数据失败'
  } finally {
    loading.value = false
  }
}
const linkMode = ref(false)
const linkSourceSelected = ref(false)

function emptyCase(): TestCase {
  return {
    id: 0,
    project_id: store.currentProjectId || 0,
    name: '',
    description: '',
    dag_config: { nodes: [], edges: [] },
    node_configs: [],
  }
}

const linkHint = computed(() => {
  if (!linkSourceSelected.value) return '连线模式：点击源节点'
  return '连线模式：点击目标节点'
})

const currentConfig = computed<NodeConfig>(() => {
  if (!selectedNodeId.value) {
    return { node_id: '', api_id: null, post_extract: [], assertions: [], wait_after_ms: 0 }
  }
  const found = configs.value.find((c) => c.node_id === selectedNodeId.value)
  if (found) return found
  const fresh: NodeConfig = {
    node_id: selectedNodeId.value,
    api_id: null,
    post_extract: [],
    assertions: [],
    wait_after_ms: 0,
  }
  configs.value.push(fresh)
  return fresh
})

async function loadApis() {
  if (!store.currentProjectId) return
  // 全项目接口一次拉取：左栏按选中项目过滤，抽屉下拉/换绑名称同步用全量
  allApiDefs.value = await apiApi.list()
  await loadPanelData(selectedApiProject.value)
}

/** 面板项目数据：分组树缓存按项目隔离；环境表为节点级绑定数据源（抽屉/自动绑默认） */
async function loadPanelData(pid: number | null) {
  if (!pid) return
  if (!apiGroupsByProject.value[pid]) {
    try {
      apiGroupsByProject.value[pid] = await apiGroupApi.list(pid)
    } catch {
      apiGroupsByProject.value[pid] = []
    }
  }
  if (!envsByProject.value[pid]) {
    try {
      envsByProject.value[pid] = await envApi.list(pid)
    } catch {
      envsByProject.value[pid] = []
    }
  }
}

// 切换面板项目：现拉该项目分组与环境（接口已在全量表里，纯前端过滤零请求）
watch(selectedApiProject, (pid) => { loadPanelData(pid) })

async function loadCase(id: number) {
  const c = await caseApi.get(id)
  caseData.value = c
  // 加载节点时，用最新接口信息同步节点的 label/method/path
  // 避免接口名称修改后，用例内节点的旧名称仍残留
  nodes.value = (c.dag_config?.nodes || []).map((n: any) => {
    const apiId = n.data?.api_id
    const api = apiId ? allApis.value.find(a => a.id === apiId) : null
    if (!api) return { ...n }
    return {
      ...n,
      data: { ...n.data, label: api.name, api_method: api.method, api_path: api.path },
      label: api.name,
    }
  })
  edges.value = (c.dag_config?.edges || []).map((e: any) => ({ ...e }))
  configs.value = (c.node_configs || []).map((nc: NodeConfig) => ({ ...nc }))
  // deep watch(nodes/edges) 是异步批处理：同步置 false 会被随后触发的回调翻回 true，
  // 导致「打开即脏」误弹未保存提示。须等 watch 回调跑完（nextTick 后）再复位（与 EnvEdit 同法）
  await nextTick()
  dirty.value = false
}

function onBack() {
  router.push('/cases')
}

// ===== 拆分（选中节点抽离成新用例：先扫描跨界变量 → 弹窗确认 → 执行）=====
const splitVisible = ref(false)
const splitScanning = ref(false)
const splitLoading = ref(false)
const splitNodeIds = ref<string[]>([])
const splitScan = ref<{ outgoing: SplitVar[]; incoming: SplitVar[] } | null>(null)
const splitForm = ref<{ new_name: string; new_group_id: number | null }>({ new_name: '', new_group_id: null })

// 节点 id → 显示名（画布节点存了接口名）
function nodeLabel(id: string): string {
  const n = nodes.value.find((x) => x.id === id)
  return n?.data?.label || n?.label || id
}

// ===== 引用选择器数据源（上游产出 / 本节点 SQL 参数）：产出 = 提取名 ∪ 数据集行内静态产出 =====
// 入参已收敛到数据集行：各 bound 数据集的参数视图合并提供行内产出与 SQL 参数（未绑定则仅提取名）
const dsProductions = ref<Record<string, string[]>>({})
const dsSelfParams = ref<Record<string, any>>({})
watch(
  () => (caseData.value.bound_dataset_ids || []).join(','),
  async (joined) => {
    dsProductions.value = {}
    dsSelfParams.value = {}
    const ids = joined ? joined.split(',').map(Number) : []
    // 多场景合并：各 bound 数据集的产出/参数取并集（宁可多给可选项）
    for (const id of ids) {
      try {
        const pv = await datasetApi.paramsView(id)
        for (const n of pv.nodes) {
          dsProductions.value[n.node_id] = Array.from(
            new Set([...(dsProductions.value[n.node_id] || []), ...n.productions]))
          const prev = dsSelfParams.value[n.node_id] || {}
          dsSelfParams.value[n.node_id] = { ...prev, ...n.params }
        }
      } catch { /* 单个数据集失败降级：继续其余场景 */ }
    }
  },
  { immediate: true },
)

/** 节点静态产出变量（与后端 validation._productions 对齐）：
 *  提取名（节点配置）∪ SQL 参数键/set/add 末段（数据集行，服务端 paramsView 已算好） */
function nodeProductions(nid: string): string[] {
  const out = new Set<string>(dsProductions.value[nid] || [])
  const cfg = configs.value.find((c) => c.node_id === nid)
  for (const r of cfg?.post_extract || []) {
    if (r?.name) out.add(r.name)
  }
  return [...out]
}

/** 反向 BFS 与上游/本节点分组构建已收敛至 composables/useRefGroups（与 DatasetManage 共用） */
const refGraphCtx: RefGraphCtx = {
  orderedIds: () => nodes.value.map((n) => n.id),
  labelOf: nodeLabel,
  edges: () => edges.value,
  productionsOf: nodeProductions,
  selfBodyOf: (nid) => dsSelfParams.value[nid]?.body,
  selfLabel: '本节点参数值（请求后可引用）',
  // 本节点提取变量：提取按配置顺序逐行注册，后面的行可 {{本节点.提取名}} 引用前面的行
  extraGroups: (nid) => {
    const selfExtracts = ((configs.value.find((c) => c.node_id === nid)?.post_extract || [])
      .map((r: any) => r?.name).filter(Boolean)) as string[]
    if (!selfExtracts.length) return []
    return [{
      key: 'self-extract',
      label: '本节点提取变量（前面的行可引用）',
      items: [{ node_id: nid, node_label: `${nodeLabel(nid)}（本节点）`, vars: selfExtracts.map((p) => ({ path: p })) }],
    }]
  },
}

/** 当前选中节点的引用分组（供 VarRefSelect / 断言与提取的 SQL 引用） */
const refGroups = computed<RefVarGroup[]>(() => {
  const nid = selectedNodeId.value
  if (!nid) return []
  return buildRefGroups(nid, refGraphCtx)
})

async function onSplit() {
  if (!caseData.value.id) return ElMessage.warning('请先保存用例后再拆分')
  if (dirty.value) return ElMessage.warning('画布有未保存改动，请先保存再拆分')
  const selected = canvasRef.value?.getSelectedNodes?.() || []
  if (!selected.length) return ElMessage.warning('请先在画布选中要抽离的节点（框选或 Shift 多选）')
  if (selected.length >= nodes.value.length) return ElMessage.warning('至少要保留一个节点在原用例')

  splitNodeIds.value = selected.map((n: any) => n.id)
  splitScanning.value = true
  try {
    splitScan.value = await caseApi.scanSplit(caseData.value.id, splitNodeIds.value)
    // 新用例默认沿用原用例分组，列表里可再移动
    splitForm.value = { new_name: `${caseData.value.name}-拆分`, new_group_id: caseData.value.group_id ?? null }
    splitVisible.value = true
  } catch (e: any) {
    ElMessage.error(e.message || '拆分扫描失败')
  } finally {
    splitScanning.value = false
  }
}

async function confirmSplit() {
  if (!splitForm.value.new_name?.trim()) return ElMessage.warning('请输入新用例名称')
  splitLoading.value = true
  try {
    const res = await caseApi.split(caseData.value.id, {
      node_ids: splitNodeIds.value,
      new_name: splitForm.value.new_name.trim(),
      new_group_id: splitForm.value.new_group_id,
    })
    ElMessage.success(res.message)
    splitVisible.value = false
    // 原用例已收缩：重载画布（loadCase 会复位 dirty）
    await loadCase(caseData.value.id)
    ElMessageBox.confirm(
      `新用例「${res.new_case.name}」（${res.new_case.dag_config?.nodes?.length || 0} 节点）已生成，是否前往编排？`,
      '拆分完成',
      { type: 'success', confirmButtonText: '前往新用例', cancelButtonText: '留在本页' },
    ).then(() => {
      router.push(`/cases/designer/${res.new_case.id}`)
    }).catch(() => {})
  } catch (e: any) {
    ElMessage.error(e.message || '拆分失败')
  } finally {
    splitLoading.value = false
  }
}

// ===== 未保存改动防丢失（浏览器标签模型）：切换标签不弹窗不关签（多开并行编辑），
// dirty 上报全局登记；关闭标签（X/右键/批量）时由 MainLayout 统一弹未保存确认。
// 刷新/关闭浏览器仍由 beforeunload 原生拦截。
watch(dirty, (v) => tabStore.setDirty(route.path, v ? '用例编排' : null), { immediate: true })

const onBeforeUnload = (e: BeforeUnloadEvent) => {
  if (dirty.value) {
    e.preventDefault()
    e.returnValue = ''
  }
}
onMounted(() => window.addEventListener('beforeunload', onBeforeUnload))
onUnmounted(() => window.removeEventListener('beforeunload', onBeforeUnload))

function onAddNode(api: ApiDef) {
  const id = `node_${Date.now()}`
  // 从画布获取一个空闲位置（视口中心附近，避免覆盖已有节点）
  const position = canvasRef.value?.findFreePosition?.() ?? { x: 80, y: 60 }
  const node = {
    id,
    position,
    data: { label: api.name, api_id: api.id, api_method: api.method, api_path: api.path },
    label: api.name,
  }
  nodes.value.push(node)
  canvasRef.value?.addNode(node)
  // 跨项目节点环境默认留空 = 跟随项目环境绑定（case_project_envs，无绑定时用该项目
  // 默认环境；项目视角的用例列表环境列可切换）。仅显式指定才落节点级例外。
  // 所属项目一个环境都没有时提示（执行期该节点会明确失败，不静默打到用例环境域名）。
  configs.value.push({
    node_id: id,
    api_id: api.id,
    post_extract: [],
    assertions: [],
    wait_after_ms: 0,
    env_id: null,
  })
  if (api.project_id !== caseData.value.project_id) {
    const envs = envsByProject.value[api.project_id] || []
    if (!envs.length) {
      ElMessage.warning(`「${api.name}」所属项目未配置任何环境，执行时该节点会失败，请先在环境管理中配置`)
    }
  }
  dirty.value = true
}

/** 双击/回车打开节点配置抽屉 */
function onNodeOpen(id: string) {
  if (linkMode.value) return
  selectedNodeId.value = id
  drawerVisible.value = true
}

/** 粘贴节点：克隆对应 config（深拷贝 post_extract/assertions 避免共享引用） */
function onNodesPasted(mapping: { oldId: string; newId: string }[]) {
  for (const { oldId, newId } of mapping) {
    const src = configs.value.find((c) => c.node_id === oldId)
    if (src) {
      configs.value.push(JSON.parse(JSON.stringify({
        ...src,
        node_id: newId,
      })))
    }
  }
  dirty.value = true
}

function onConfigSave(_config: NodeConfig) {
  const idx = configs.value.findIndex((c) => c.node_id === _config.node_id)
  if (idx >= 0) configs.value[idx] = { ..._config }
  // 换绑接口：同步画布名称/method/path 与 data.api_id。
  // 运行时按 node_configs.api_id 取接口（dag_executor._resolve_node_config），
  // 若此处不同步，保存的 dag_config 残留旧 api_id，重开用例时 loadCase 会把名称刷回旧接口
  const nd = nodes.value.find((n) => n.id === _config.node_id)
  if (nd && _config.api_id) {
    const api = allApis.value.find((a) => a.id === _config.api_id)
    if (api) {
      nd.data.label = api.name
      nd.data.api_id = api.id
      nd.data.api_method = api.method
      nd.data.api_path = api.path
      nd.label = api.name
    }
  }
  dirty.value = true
}

function onAutoLayout() {
  canvasRef.value?.autoLayout()
  dirty.value = true
}

function onToggleLinkMode() {
  const newMode = canvasRef.value?.toggleLinkMode()
  linkMode.value = newMode
  linkSourceSelected.value = false
  if (newMode) {
    ElMessage.info('连线模式已开启：依次点击源节点和目标节点')
    // 监听源节点选择状态
    watch(
      () => canvasRef.value?.linkSourceId,
      (v) => { linkSourceSelected.value = !!v },
      { immediate: true }
    )
  } else {
    ElMessage.info('连线模式已关闭')
  }
}

// DagCanvas 内部 Esc 退出 linkMode 时同步本组件状态
function onLinkModeChange(active: boolean) {
  linkMode.value = active
  if (!active) {
    linkSourceSelected.value = false
  }
}

// 画布变更同步
watch(nodes, () => { dirty.value = true }, { deep: true })
watch(edges, () => { dirty.value = true }, { deep: true })

async function onSave(): Promise<boolean> {
  if (!caseData.value.id) {
    ElMessage.warning('请从用例管理进入编排')
    return false
  }
  saving.value = true
  try {
    // 保存前 trim 后置提取的字符串字段，防止前后空格导致后续注入失败
    const cleanedConfigs = configs.value.map((c: NodeConfig) => ({
      ...c,
      post_extract: (c.post_extract || []).map((r: any) => ({
        ...r,
        name: typeof r.name === 'string' ? r.name.trim() : r.name,
        json_path: typeof r.json_path === 'string' ? r.json_path.trim() : r.json_path,
        sql: typeof r.sql === 'string' ? r.sql.trim() : r.sql,
        field: typeof r.field === 'string' ? r.field.trim() : r.field,
      })),
    }))
    const payloadNodes = nodes.value.map((n: any) => ({
      id: n.id,
      position: n.position,
      data: n.data,
      label: n.label,
    }))
    await caseApi.update(caseData.value.id, {
      name: caseData.value.name,
      description: caseData.value.description || '',
      dag_config: { nodes: payloadNodes, edges: edges.value },
      node_configs: cleanedConfigs,
    })
    // 同步回本地，保持 UI 与已保存数据一致
    configs.value = cleanedConfigs
    dirty.value = false
    pulseSaved()
    return true
  } catch (e: any) {
    ElMessage.error(e.message)
    return false
  } finally {
    saving.value = false
  }
}

async function onRun() {
  if (!caseData.value.id) return ElMessage.warning('请先保存用例')
  // 整用例执行走用例绑定环境；保存失败即中断：避免「跑的是旧数据」
  const saved = await onSave()
  if (!saved) return
  running.value = true
  try {
    // 执行→进度消息→轮询→三态 favicon→结果提示；finally 复位 running（含成功/失败/超时）
    const cur = await runner.runWithFeedback(caseData.value.id)
    router.push(`/reports/${cur.id}`)
  } catch (e: any) {
    ElMessage.error(e.message || '轮询执行状态失败')
  } finally {
    running.value = false
  }
}

onMounted(async () => {
  await initialLoad()
  window.addEventListener('keydown', onKeydown)
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  // 执行轮询定时器由 useExecutionRunner 统一清理
})

function onKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key === 's') {
    e.preventDefault()
    onSave()
  }
}

// 全局项目切换（顶栏）：面板跟随回本项目并重拉全量接口
watch(() => store.currentProjectId, async (pid) => {
  selectedApiProject.value = pid
  await loadApis()
})
</script>

<style scoped>
.designer {
  display: flex;
  gap: var(--sp-3);
  height: calc(100vh - 100px);
}
/* 加载失败块：根容器是横向 flex，独占一行撑满宽（否则被压成窄条） */
.designer > .app-load-error {
  width: 100%;
  align-self: center;
  margin: 0 20px;
}
.api-panel {
  width: 280px;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
/* 面板头：--fs-sm/600 条，底部发丝线 */
.panel-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 10px 14px;
  font-weight: 600;
  font-size: var(--fs-sm);
  border-bottom: 1px solid var(--app-border);
}
.title-text {
  flex: 1;
}
/* 项目切换器与搜索框同宽成对出现 */
.panel-project {
  margin: var(--sp-2) 10px 0;
  width: calc(100% - 20px);
}
.panel-search {
  margin: var(--sp-2) 10px 0;
}
.api-list {
  flex: 1;
  overflow: auto;
  padding: var(--sp-2);
}
.group-block {
  margin-bottom: 4px;
}
.group-header {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  height: 32px;
  padding: 0 10px;
  cursor: pointer;
  user-select: none;
  border-radius: var(--app-radius-sm);
  transition: background 0.15s var(--app-ease);
  /* 语义化 button：清除浏览器默认外观 */
  appearance: none;
  font: inherit;
  color: inherit;
  text-align: left;
  background: transparent;
  border: none;
}
.group-header:hover {
  background: var(--app-hover);
}
.group-header:focus-visible {
  outline: 2px solid var(--app-primary);
  outline-offset: -2px;
}
/* 展开组吸顶：滚动接口列表时分组名钉在面板可视区顶部不消失
   （仅展开组 sticky——收起态列表滚动不受粘滞干扰；同 UI 平台页面域树） */
.group-header.is-open {
  position: sticky;
  top: 0;
  z-index: 2;
  background: var(--app-card);
  border-bottom: 1px solid var(--app-border);
}
.expand-icon {
  font-size: var(--fs-md);
  color: var(--app-text-muted);
  flex-shrink: 0;
  transition: transform 0.18s var(--app-ease);
}
.expand-icon.expanded {
  transform: rotate(90deg);
}
.expand-spacer {
  width: 14px;
  flex-shrink: 0;
}
.group-name {
  font-size: var(--fs-base);
  color: var(--app-text);
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.group-count {
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums;
  color: var(--app-text-faint);
  flex-shrink: 0;
}
.api-item {
  display: block;
  width: 100%;
  padding: var(--sp-2) 14px;
  cursor: pointer;
  transition: background 0.15s var(--app-ease), border-color 0.15s var(--app-ease);
  border-left: 2px solid transparent;
  /* 语义化 button：清除浏览器默认外观 */
  appearance: none;
  font: inherit;
  color: inherit;
  text-align: left;
  background: transparent;
  border-top: none;
  border-right: none;
  border-bottom: none;
}
.api-item:hover {
  background: var(--app-chip-bg);
  border-left-color: var(--app-primary);
}
.api-item:focus-visible {
  outline: 2px solid var(--app-primary);
  outline-offset: -2px;
}
.api-item-name {
  font-size: var(--fs-base);
  font-weight: 500;
}
/* 接口路径：等宽 + 制表数字，对齐读数 */
.api-item-path {
  font-size: var(--fs-xs);
  color: var(--app-text-muted);
  margin-top: 2px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-family: var(--app-font-mono, Consolas, monospace);
  font-variant-numeric: tabular-nums;
}
/* 非本项目接口的项目徽标（api-item-name 内） */
.cross-badge {
  margin-left: 6px;
  transform: translateY(-1px);
}
.canvas-wrap {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
/* 画布本体层：顶栏之外的部分（画布 + 浮动工具条 + 快捷键提示）。
   relative 交给本层——浮动工具条 top 偏移从画布顶部起算，
   不再覆盖到顶栏右侧的执行/保存按钮 */
.canvas-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  position: relative; /* 浮动工具条定位基准 */
}
/* 画布浮动工具条：贴画布右上角（自动布局/连线/拆分），顶栏因此只留主流程四件。
   浮在画布之上，是唯一保留轻投影的面板 */
.canvas-float-bar {
  position: absolute;
  top: var(--sp-3);
  right: var(--sp-3);
  z-index: 6; /* 画布内容之上；低于节点配置抽屉/弹窗 */
  display: flex;
  gap: 2px;
  padding: 3px;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-md);
  box-shadow: var(--app-shadow-sm);
}
.float-btn {
  width: 28px;
  height: 28px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: none;
  background: transparent;
  color: var(--app-text-muted);
  border-radius: var(--app-radius-sm);
  cursor: pointer;
  font-size: var(--fs-md);
}
.float-btn:hover {
  background: color-mix(in srgb, var(--app-primary) 12%, transparent);
  color: var(--app-primary);
}
/* 连线模式激活：琥珀语义（沿用原 warning 按钮含义），文字色加深保对比度 */
.float-btn.active {
  background: color-mix(in srgb, var(--app-warn-accent) 20%, transparent);
  color: color-mix(in srgb, var(--app-warn-text) 80%, black);
}
.float-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.float-btn:focus-visible {
  outline: 2px solid var(--app-primary);
  outline-offset: -2px;
}
.float-btn .spin {
  animation: float-spin 1s linear infinite;
}
@keyframes float-spin {
  to { transform: rotate(360deg); }
}
@media (prefers-reduced-motion: reduce) {
  .float-btn .spin { animation: none; }
}
/* 画布工具栏：40px 条带，实底 + 底部发丝线，标签 --fs-sm */
.canvas-toolbar {
  display: flex;
  flex-wrap: wrap; /* 平板窄视口：左右两组换行而非溢出裁剪 */
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  min-height: 40px;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-bottom-color: var(--app-border);
  border-radius: var(--app-radius);
  padding: 6px 14px;
  font-size: var(--fs-sm);
}
.toolbar-left {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-3);
}
/* 允许收缩（覆盖模板内联 260px 的刚性），窄屏降至 min-width */
.toolbar-left :deep(.el-input) {
  flex: 0 1 260px;
  min-width: 140px;
}
.toolbar-right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.toolbar-right :deep(.el-select) {
  flex: 0 1 160px;
  min-width: 128px;
}
.dirty-tip {
  white-space: nowrap;
}
/* 保存按钮成功对勾：墨绿主按钮底上成功绿无对比度，随按钮文字色（白）走；
   loading/禁用态文字色变化也一并继承，始终可读 */
.save-check {
  margin-left: 4px;
  color: inherit;
}
.dirty-tip {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
}
/* 保存按钮未保存标记：呼吸圆点 + 轻微描边强调，保存完成即消失 */
.dirty-dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--app-card);
  margin-left: 6px;
  animation: dirty-pulse 1.2s ease-in-out infinite;
}
.save-dirty {
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--el-color-warning) 45%, transparent);
}
@keyframes dirty-pulse {
  0%, 100% { opacity: 0.35; }
  50% { opacity: 1; }
}
@media (prefers-reduced-motion: reduce) {
  .dirty-dot { animation: none; opacity: 1; }
  .group-header,
  .api-item,
  .expand-icon {
    transition: none;
  }
}
:deep(.canvas-wrap .dag-canvas) {
  flex: 1;
  border: 1px solid var(--app-border);
}
/* ===== 拆分确认弹窗 ===== */
.split-tip {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  line-height: var(--lh-sm);
  margin-bottom: 10px;
}
.split-nodes {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: var(--sp-3);
}
.split-vars {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  max-height: 200px;
  overflow-y: auto;
}
.split-var-row {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  font-size: var(--fs-sm);
  line-height: var(--lh-sm);
}
.split-var-row .el-tag {
  flex-shrink: 0;
}
</style>
