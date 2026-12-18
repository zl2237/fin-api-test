<template>
  <div ref="rootEl" class="psf">
    <div class="psf-src-row">
      <el-radio-group :model-value="source" size="small" @update:model-value="onSourceChange">
        <el-radio-button value="constant">常量</el-radio-button>
        <el-radio-button value="ref">引用</el-radio-button>
        <el-radio-button value="func">函数</el-radio-button>
        <el-radio-button value="translate">翻译</el-radio-button>
        <el-radio-button v-if="!banSql" value="sql">SQL</el-radio-button>
      </el-radio-group>
      <el-tooltip v-if="source === 'ref' || source === 'func'" content='解析值包成单元素数组（如接口要求 ["值"] 形态）' placement="top">
        <span class="psf-arr">
          <el-switch :model-value="!!spec.as_array" size="small" @update:model-value="(v: any) => patch({ as_array: !!v })" />
          <span class="psf-arr-label">数组包裹</span>
        </span>
      </el-tooltip>
    </div>

    <!-- 来源1：手动常量。对象/数组值 JSON 文本编辑（数组内可嵌 {source:...} spec，运行时递归求值） -->
    <template v-if="source === 'constant'">
      <!-- 文件字段：文件中心选择器（常量值 = file_id），选中文件比手输 ID 直观 -->
      <div v-if="fileField" class="psf-file">
        <div class="psf-file-cur">
          <span v-if="fileInfo" :title="fileInfo.name" class="psf-file-name">{{ fileInfo.name }}</span>
          <span v-else-if="fileInfoMissing" class="psf-file-miss">文件 #{{ spec.value }} 已不存在，请重新选择</span>
          <span v-else-if="hasFileValue" class="psf-file-name">文件 #{{ spec.value }}</span>
          <span v-else class="psf-hint">未选择文件</span>
          <el-button size="small" type="primary" @click="emit('open-picker')">
            {{ hasFileValue ? '更换文件' : '选择文件' }}
          </el-button>
        </div>
      </div>
      <el-input
        v-if="isPlainValue"
        v-model="textValue"
        size="small"
        :autosize="{ minRows: 1, maxRows: 4 }"
        type="textarea"
        :placeholder="fileField ? '或直接填文件ID' : (placeholder || '输入常量值')"
        @change="commitConstantText"
      />
      <!-- 空值语义切换（2026-10-10 定案 Q10）：值为空时可显式声明发空串还是
           JSON null（null 穿透类型强转；清空文本默认回空串，NULL 走此切换） -->
      <div v-if="isPlainValue && !fileField && isEmptyValue" class="psf-null-row">
        <span class="psf-arg-name">空值语义</span>
        <el-radio-group
          :model-value="isNullValue ? 'null' : 'string'"
          size="small"
          @update:model-value="(k: any) => patch({ value: k === 'null' ? null : '' })"
        >
          <el-radio-button value="string">空串 ''</el-radio-button>
          <el-radio-button value="null">NULL（JSON null）</el-radio-button>
        </el-radio-group>
      </div>
      <template v-else>
        <el-input
          v-model="textValue"
          size="small"
          type="textarea"
          :autosize="{ minRows: 2, maxRows: 10 }"
          placeholder='JSON 值，如 [{"user_id":"60"}]'
          @change="commitConstantText"
        />
        <!-- 对象/数组常量按合法 JSON 保存；数组元素可为 {"source":"ref",...}
             引用（运行时逐元素求值） -->
      </template>
    </template>

    <!-- 来源3：上游变量引用（下拉，禁手输） -->
    <VarRefSelect
      v-else-if="source === 'ref'"
      :model-value="{ node_id: spec.node_id, var_path: spec.var_path }"
      :groups="refGroups"
      @update:model-value="(v) => patch(v)"
    />

    <!-- 来源2：内置函数（下拉选函数，入参可为常量或引用） -->
    <template v-else-if="source === 'func'">
      <el-select
        :model-value="spec.func"
        size="small"
        filterable
        placeholder="选择函数"
        style="width: 100%"
        :teleported="false"
        @update:model-value="onFuncChange"
      >
        <el-option v-for="f in FUNC_REGISTRY" :key="f.name" :value="f.name" :label="`${f.label}（${f.name}）`" />
      </el-select>
      <div v-if="activeParams.length" class="psf-args">
        <div v-for="p in activeParams" :key="p.name" class="psf-arg-row">
          <span class="psf-arg-name">{{ p.label || p.name }}</span>
          <el-radio-group :model-value="argOf(p.name).kind" size="small" @update:model-value="(k: any) => setArgKind(p.name, k)">
            <el-radio-button value="const">常量</el-radio-button>
            <el-radio-button value="ref">引用</el-radio-button>
          </el-radio-group>
          <div class="psf-arg-ctrl">
            <el-input
              v-if="argOf(p.name).kind !== 'ref'"
              :model-value="argOf(p.name).value ?? ''"
              size="small"
              :placeholder="p.placeholder"
              @update:model-value="(v: string) => patchArg(p.name, { value: v })"
            />
            <VarRefSelect
              v-else
              :model-value="{ node_id: argOf(p.name).node_id, var_path: argOf(p.name).var_path }"
              :groups="refGroups"
              :placeholder="`选择变量作 ${p.name} 入参`"
              @update:model-value="(v) => patchArg(p.name, v)"
            />
          </div>
        </div>
      </div>
    </template>

    <!-- 来源5：中文查表翻译（Excel/数据集只存中文，执行时按映射换编码） -->
    <template v-else-if="source === 'translate'">
      <el-input
        :model-value="typeof spec.value === 'string' ? spec.value : ''"
        size="small"
        :placeholder="translateHint || '填用户可读的中文，如 报关费 / 报关'"
        @update:model-value="(v: string) => patch({ value: v })"
      />
      <div class="psf-null-row">
        <span class="psf-arg-name">映射来源</span>
        <el-radio-group
          :model-value="spec.map && Object.keys(spec.map).length ? 'map' : 'ref'"
          size="small"
          @update:model-value="(k: any) => patch(k === 'map' ? { map: spec.map || {}, ref: undefined } : { ref: spec.ref || {}, map: undefined })"
        >
          <el-radio-button value="map">内联映射</el-radio-button>
          <el-radio-button value="ref">上游映射变量</el-radio-button>
        </el-radio-group>
        <el-button
          v-if="dictValueMapForField"
          size="small"
          type="primary"
          link
          @click="patch({ map: { ...dictValueMapForField } })"
        >带入字段字典映射（{{ Object.keys(dictValueMapForField).length }} 项）</el-button>
      </div>
      <template v-if="spec.map && Object.keys(spec.map).length">
        <el-input
          v-model="translateMapText"
          size="small"
          type="textarea"
          :autosize="{ minRows: 2, maxRows: 8 }"
          placeholder='映射 JSON，如 {"报关": "customs_clearance"}'
          @change="commitTranslateMap"
        />
        <div class="psf-hint">可选值：{{ Object.keys(spec.map).join(' / ') }}</div>
      </template>
      <VarRefSelect
        v-else-if="spec.ref"
        :model-value="{ node_id: spec.ref.node_id, var_path: spec.ref.var_path }"
        :groups="refGroups"
        placeholder="选择上游 list_match 提取的映射变量"
        @update:model-value="(v) => patch({ ref: v })"
      />
    </template>

    <!-- 来源4：参数级标量 SQL（前 3 类参数解析完后执行；{{节点.变量}} 引用已产出值） -->
    <template v-else-if="source === 'sql' && !banSql">
      <el-input
        :model-value="spec.sql"
        size="small"
        type="textarea"
        :autosize="{ minRows: 2, maxRows: 6 }"
        placeholder="SELECT order_id FROM sys_order WHERE bl_no = {{n_create.bl_no}}"
        @update:model-value="(v: string) => patch({ sql: v })"
        @focus="onSqlFocus"
      />
      <div class="psf-sql-extra">
        <span class="psf-arg-name">结果列</span>
        <el-input
          :model-value="spec.column"
          size="small"
          placeholder="缺省取首行首列"
          style="width: 180px"
          @update:model-value="(v: string) => patch({ column: v })"
        />
        <span class="psf-sql-ins">
          <!-- nested：本表单宿主在 ParamSourceBadge 的 popover 内，弹层不 teleport
               才能免于被宿主 popover 的外部点击判定连累关闭 -->
          <SqlRefMenu :groups="refGroups" nested @insert="onSqlInsert" />
        </span>
      </div>
      <!-- SQL 在其余参数解析完成后执行，结果注册为 本节点.参数路径 供下游引用 -->
    </template>
  </div>
</template>

<script setup lang="ts">
/** 四来源参数完整表单：constant/func/ref/sql 单选编辑。
 *  modelValue 兼容三类输入——spec dict / 裸字面量（规范化为 constant）/ 容器内嵌 spec（JSON 文本编辑）。 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import type { ParamSpec, TestFile } from '@/api'
import { fileApi } from '@/api'
import { FUNC_REGISTRY, funcMeta } from '@/constants/funcRegistry'
import { isParamSpec, toFileId } from '@/utils/paramSource'
import VarRefSelect from './VarRefSelect.vue'
import type { RefVarGroup } from './VarRefSelect.vue'
import SqlRefMenu from './SqlRefMenu.vue'
import { useSqlInsert } from '@/composables/useSqlInsert'

const props = withDefaults(defineProps<{
  modelValue: any
  refGroups?: RefVarGroup[]
  banSql?: boolean
  placeholder?: string
  /** 字段类型为 file：常量分支提供文件中心选择器（值 = file_id） */
  fileField?: boolean
  /** 项目字段字典值映射集（字段路径 → {中文: 编码}）：translate 一键带入 */
  dictValueMaps?: Record<string, Record<string, string>>
  /** 当前编辑的字段路径（headers 行为空） */
  fieldKey?: string
  /** translate 值输入框提示（Excel 说明列的候选文案透传） */
  translateHint?: string
}>(), {
  refGroups: () => [],
  banSql: false,
  placeholder: '',
  fileField: false,
  dictValueMaps: () => ({}),
  fieldKey: '',
  translateHint: '',
})
const emit = defineEmits<{
  (e: 'update:modelValue', v: ParamSpec): void
  /** 文件字段：请求打开文件中心选择器（FilePicker 由外层持有，避免被 popover 关闭连累） */
  (e: 'open-picker'): void
}>()

const isSpec = isParamSpec

const spec = computed<ParamSpec>(() => {
  if (isSpec(props.modelValue)) return props.modelValue
  return { source: 'constant', value: props.modelValue }
})
const source = computed(() => (props.banSql && spec.value.source === 'sql' ? 'constant' : spec.value.source))

function emitSpec(next: ParamSpec) {
  emit('update:modelValue', next)
}
function patch(part: Partial<ParamSpec>) {
  emitSpec({ ...spec.value, ...part })
}
function onSourceChange(src: string) {
  if (src === spec.value.source) return
  // 切换来源重建 spec，不携带旧来源字段（防脏数据进保存校验）
  const next: ParamSpec = { source: src as ParamSpec['source'] }
  if (src === 'constant') next.value = ''
  if (src === 'ref') Object.assign(next, { node_id: '', var_path: '' })
  if (src === 'func') next.func = FUNC_REGISTRY[0].name
  if (src === 'sql') next.sql = ''
  if (src === 'translate') next.value = ''
  emitSpec(next)
}

// ===== translate 编辑 =====
/** 字段在项目值映射集里的映射（完整路径 → 数组通配形式都认） */
const dictValueMapForField = computed<Record<string, string> | null>(() => {
  const maps = props.dictValueMaps || {}
  const key = props.fieldKey || ''
  if (!key) return null
  const wild = key.replace(/\.\d+(?=\.|$)/g, '.*')
  return maps[key] || maps[wild] || null
})
const translateMapText = ref('')
watch(
  () => [props.modelValue, source.value] as const,
  () => {
    if (source.value !== 'translate') return
    const m = spec.value.map
    translateMapText.value = m && Object.keys(m).length ? JSON.stringify(m, null, 2) : ''
  },
  { immediate: true },
)
function commitTranslateMap(text: string) {
  const s = (text ?? '').trim()
  if (!s) {
    patch({ map: undefined, ref: spec.value.ref || {} })
    return
  }
  try {
    const parsed = JSON.parse(s)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      patch({ map: parsed, ref: undefined })
      return
    }
  } catch { /* 非法 JSON 原样留在输入框，下次 change 再试 */ }
}

// ===== constant 编辑 =====
const isPlainValue = computed(() => {
  const v = spec.value.value
  return v === null || v === undefined || typeof v !== 'object'
})
const isNullValue = computed(() => spec.value.value === null)
const isEmptyValue = computed(() => {
  const v = spec.value.value
  return v === null || v === ''
})

// ===== 文件字段（fileField）：常量值 = 文件中心 file_id =====
const fileInfo = ref<TestFile | null>(null)
const fileInfoMissing = ref(false)
const hasFileValue = computed(() =>
  source.value === 'constant' && spec.value.value !== '' && spec.value.value != null)
const fileIdNum = computed(() => toFileId(spec.value.value))
// 组件随 popover 打开才挂载：此处只发一次单查请求，文件名回显
watch(() => [props.modelValue, source.value, props.fileField] as const, async () => {
  fileInfo.value = null
  fileInfoMissing.value = false
  if (!props.fileField || source.value !== 'constant') return
  const id = fileIdNum.value
  if (!id) return
  try {
    fileInfo.value = await fileApi.get(id)
  } catch {
    fileInfoMissing.value = true
  }
}, { immediate: true })

const textValue = ref('')
watch(
  () => [props.modelValue, source.value] as const,
  () => {
    if (source.value !== 'constant') return
    const v = spec.value.value
    if (v === null || v === undefined) textValue.value = ''
    else if (typeof v === 'object') textValue.value = JSON.stringify(v, null, 2)
    else textValue.value = String(v)
  },
  { immediate: true },
)
function commitConstantText(text: string) {
  const s = (text ?? '').trim()
  if (!s) {
    patch({ value: '' })
    return
  }
  if (s.startsWith('[') || s.startsWith('{')) {
    try {
      patch({ value: JSON.parse(s) })
    } catch {
      // 非法 JSON 原样保留为字符串，保存校验兜底提示
      patch({ value: s })
    }
    return
  }
  // 数字/布尔自动转类型，其余按字符串（与旧字面量行为一致）
  if (/^-?\d+(\.\d+)?$/.test(s)) patch({ value: Number(s) })
  else if (s === 'true' || s === 'false') patch({ value: s === 'true' })
  else patch({ value: s })
}

// ===== func 参数 =====
const activeParams = computed(() => funcMeta(spec.value.func || '')?.params || [])
function argOf(name: string) {
  return (spec.value.args || []).find((a) => a && a.name === name) || { name, kind: 'const' as const, value: '' }
}
function onFuncChange(fn: string) {
  patch({ func: fn, args: [] })
}
function patchArg(name: string, part: Record<string, any>) {
  const args = [...(spec.value.args || []).filter((a) => a && a.name !== name)]
  args.push({ ...argOf(name), ...part, name })
  patch({ args })
}
function setArgKind(name: string, kind: 'const' | 'ref') {
  if (argOf(name).kind === kind) return
  if (kind === 'ref') patchArg(name, { kind, value: undefined, node_id: '', var_path: '' })
  else patchArg(name, { kind, node_id: undefined, var_path: undefined, value: '' })
}

// ===== SQL：插入 {{节点.变量}} 引用到光标位置（未聚焦时追加末尾） =====
const { onSqlFocus, onSqlInsert } = useSqlInsert(
  (next) => patch({ sql: next }),
  () => spec.value.sql || '',
)

// ===== 自动聚焦：popover 打开（组件挂载）与切换来源后，聚焦当前来源第一个输入控件 =====
const rootEl = ref<HTMLElement | null>(null)
function focusFirstControl() {
  nextTick(() => {
    // 跳过顶部的来源单选钮，直接命中面板内第一个可聚焦元素
    rootEl.value
      ?.querySelector<HTMLElement>('textarea, .el-select__wrapper, input.el-input__inner:not(.el-radio-button__original-radio)')
      ?.focus()
  })
}
onMounted(focusFirstControl)
watch(source, focusFirstControl)
</script>

<style scoped>
.psf {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.psf-src-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.psf-arr {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.psf-arr-label {
  font-size: 12px;
  color: var(--app-text-muted);
}
.psf-hint {
  margin: 0;
  font-size: 12px;
  color: var(--app-text-muted);
  line-height: 1.5;
}
.psf-hint code {
  background: var(--app-hover);
  padding: 0 4px;
  border-radius: 3px;
}
.psf-null-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.psf-args {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px;
  border: 1px dashed var(--app-border);
  border-radius: 6px;
}
.psf-arg-row {
  display: grid;
  grid-template-columns: 64px auto 1fr;
  align-items: center;
  gap: 8px;
}
.psf-arg-name {
  font-size: 12px;
  color: var(--app-text-muted);
}
.psf-arg-ctrl {
  min-width: 0;
}
.psf-sql-extra {
  display: flex;
  align-items: center;
  gap: 8px;
}
.psf-sql-ins {
  margin-left: auto;
}
.psf-file {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.psf-file-cur {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 8px;
  border: 1px dashed var(--app-border);
  border-radius: 5px;
  background: var(--app-hover);
}
.psf-file-name {
  font-size: 12px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.psf-file-miss {
  font-size: 12px;
  color: var(--el-color-danger);
}
</style>
