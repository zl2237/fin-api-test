<template>
  <div class="psb-wrap">
    <el-popover
      placement="bottom"
      :width="420"
      trigger="click"
      :persistent="false"
      popper-class="psb-popover"
    >
      <template #reference>
        <div class="psb" :class="{ 'psb-empty': isEmpty }" title="点击配置取值来源">
          <el-tag :type="tagType" size="small" disable-transitions class="psb-tag">{{ tagLabel }}</el-tag>
          <span class="psb-summary" v-html="summary" />
        </div>
      </template>
      <ParamSourceForm
        :model-value="modelValue"
        :ref-groups="refGroups"
        :ban-sql="banSql"
        :placeholder="placeholder"
        :file-field="fileField"
        :dict-value-maps="dictValueMaps"
        :field-key="fieldKey"
        @update:model-value="(v) => emit('update:modelValue', v)"
        @open-picker="filePickerVisible = true"
      />
    </el-popover>
    <!-- 文件选择器挂在徽标层（popover 组件树之外）：放 popover 内容里时，点击
         弹窗会被判定 popover 外部点击 → popover 关闭连累弹窗被销毁、选择丢失 -->
    <FilePicker
      v-if="fileField"
      v-model="filePickerVisible"
      :model-file-id="fileIdNum"
      @select="onFileSelect"
    />
  </div>
</template>

<script setup lang="ts">
/** 表格内联四来源编辑：来源徽标 + 摘要，点击弹层完整编辑（ParamSourceForm）。 */
import { computed, ref } from 'vue'
import type { ParamSpec, TestFile } from '@/api'
import FilePicker from './FilePicker.vue'
import ParamSourceForm from './ParamSourceForm.vue'
import type { RefVarGroup } from './VarRefSelect.vue'
import { buildParamSummary } from '@/utils/paramSummary'
import { isParamSpec, toFileId } from '@/utils/paramSource'

const props = withDefaults(defineProps<{
  modelValue: any
  refGroups?: RefVarGroup[]
  banSql?: boolean
  placeholder?: string
  /** 字段类型为 file：常量摘要显示「文件#ID」，编辑表单提供文件选择器 */
  fileField?: boolean
  /** 项目字段字典值映射集（translate 一键带入，NodeParamsTable 透传） */
  dictValueMaps?: Record<string, Record<string, string>>
  /** 当前字段路径（translate 匹配字典映射用） */
  fieldKey?: string
}>(), {
  refGroups: () => [],
  banSql: false,
  placeholder: '输入常量值',
  fileField: false,
  dictValueMaps: () => ({}),
  fieldKey: '',
})
const emit = defineEmits<{ (e: 'update:modelValue', v: ParamSpec): void }>()

const isSpec = isParamSpec

const spec = computed<ParamSpec>(() => {
  if (isSpec(props.modelValue)) return props.modelValue
  return { source: 'constant', value: props.modelValue }
})

const tagType = computed(() =>
  ({ constant: 'info', ref: 'success', func: 'warning', sql: 'danger', translate: 'primary' })[spec.value.source] || 'info')
const tagLabel = computed(() =>
  ({ constant: '常量', ref: '引用', func: '函数', sql: 'SQL', translate: '翻译' })[spec.value.source] || spec.value.source)

// 常量容器（整组对象/数组，单行可达几十 KB）的 stringify 摘要缓存：
// value 引用不变（未编辑）时重渲染免重算——200 行表的全表重渲染热点
const summaryCache = new WeakMap<object, string>()

function containerSummary(v: object): string {
  let s = summaryCache.get(v)
  if (s === undefined) {
    s = JSON.stringify(v) ?? ''
    summaryCache.set(v, s)
  }
  return s
}

/** 引用摘要显示节点中文名（node_id 形如 node_178xxxx 可读性差）；
 * refGroups 查不到时回退 node_id（跨页面引用等场景） */
const refLabelCache = computed(() => {
  const m: Record<string, string> = {}
  for (const g of props.refGroups || []) {
    for (const it of g.items || []) {
      if (it.node_id && !(it.node_id in m)) m[it.node_id] = it.node_label || it.node_id
    }
  }
  return m
})

// 摘要是 HTML 片段（模板里 v-html 渲染）：拼装与转义统一在 utils/paramSummary，
// 每个来源的用户数据（常量值 / 节点名 / 变量路径 / 函数名 / 入参）都必须转义后才能进入这里
const summary = computed(() =>
  buildParamSummary(spec.value, {
    fileField: props.fileField,
    refLabels: refLabelCache.value,
    containerText: containerSummary,
  }),
)

const isEmpty = computed(() => {
  const s = spec.value
  if (s.source === 'constant') return s.value === '' || s.value === null || s.value === undefined
  return false
})

// ===== 文件字段：文件中心选择器（弹层外持有，选中后以 constant file_id 提交） =====
const filePickerVisible = ref(false)
const fileIdNum = computed(() =>
  spec.value.source === 'constant' ? toFileId(spec.value.value) : null)
function onFileSelect(f: TestFile) {
  emit('update:modelValue', { source: 'constant', value: String(f.id) })
}
</script>

<style scoped>
.psb-wrap {
  display: flex;
  align-items: center;
  min-width: 0;
}
.psb {
  display: flex;
  flex: 1;
  min-width: 0;
  align-items: center;
  gap: 6px;
  min-height: 24px;
  padding: 2px 6px;
  border: 1px solid var(--app-border);
  border-radius: 5px;
  cursor: pointer;
  background: var(--app-bg, #fff);
  overflow: hidden;
}
.psb:hover {
  border-color: var(--app-primary);
}
.psb-empty {
  border-style: dashed;
}
.psb-tag {
  flex-shrink: 0;
}
.psb-summary {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  line-height: 1.4;
}
</style>
<style>
.psb-popover .psb-dim {
  color: var(--app-text-muted);
  font-style: normal;
  font-size: 12px;
}
</style>
