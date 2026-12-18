<template>
  <el-dialog v-model="show" title="导出 Excel：选择要导出的参数" width="600px" align-center>
    <p class="dialog-tip">
      勾选要写进 Excel 的参数（只含常量来源，引用/函数/SQL 的取值来源不进 Excel）。
      每个节点一个 sheet，勾选会按数据集记住，下次导出自动恢复。
    </p>
    <EmptyState v-if="!hasAnyConstant" description="该数据集没有常量参数可导出（Excel 只会有节点表头）" :image-size="60" />
    <div v-else class="node-list">
      <div v-for="n in nodes" :key="n.node_id" class="node-block">
        <div class="node-head">
          <el-checkbox
            :model-value="nodeAllChecked(n)"
            :indeterminate="nodeSomeChecked(n) && !nodeAllChecked(n)"
            :disabled="!constantParams(n).length"
            @change="toggleNode(n, $event as boolean)"
          >
            <span class="node-label">{{ n.label || n.node_id }}</span>
          </el-checkbox>
          <span class="node-api">{{ n.api_name }}</span>
        </div>
        <el-checkbox-group v-if="constantParams(n).length" v-model="picked[n.node_id]" class="param-list">
          <el-checkbox v-for="p in constantParams(n)" :key="p.key" :value="p.key">
            <span class="param-key">{{ p.key }}</span>
            <span v-if="p.label" class="param-label"> · {{ p.label }}</span>
          </el-checkbox>
        </el-checkbox-group>
        <div v-else class="no-params">无常量参数</div>
      </div>
    </div>
    <template #footer>
      <el-button @click="show = false">取消</el-button>
      <el-button type="primary" :loading="exporting" @click="doExport">导出</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
/**
 * 导出 Excel 自选参数弹窗：按节点分组勾选常量参数，勾选按数据集记住（上次选择自动恢复）。
 * 导出动作在弹窗内完成（选好即存记忆，再调导出接口下载文件）。
 */
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { datasetApi, type DatasetNodeView } from '@/api'
import EmptyState from '@/components/EmptyState.vue'
import {
  constantParams, exportPayload, initSelection, readSelection, saveSelection,
} from '@/utils/excelExportSelection'
import type { ExportSelection } from '@/utils/excelExportSelection'

const props = defineProps<{
  visible: boolean
  datasetId: number
  datasetName: string
  nodes: DatasetNodeView[]
}>()

const emit = defineEmits<{ 'update:visible': [value: boolean] }>()

const show = computed({
  get: () => props.visible,
  set: (v) => emit('update:visible', v),
})

const picked = reactive<ExportSelection>({})
const exporting = ref(false)

const hasAnyConstant = computed(() => props.nodes.some((n) => constantParams(n).length > 0))

function nodeAllChecked(n: DatasetNodeView): boolean {
  const keys = constantParams(n)
  return keys.length > 0 && (picked[n.node_id] || []).length === keys.length
}
function nodeSomeChecked(n: DatasetNodeView): boolean {
  return (picked[n.node_id] || []).length > 0
}
function toggleNode(n: DatasetNodeView, checked: boolean) {
  picked[n.node_id] = checked ? constantParams(n).map((p) => p.key) : []
}

// 每次打开重建勾选：有记忆 = 记忆 ∩ 当前常量键，无记忆 = 全选
watch(() => props.visible, (v) => {
  if (!v) return
  const saved = readSelection(props.datasetId)
  Object.keys(picked).forEach((k) => delete picked[k])
  Object.assign(picked, initSelection(props.nodes, saved))
})

async function doExport() {
  exporting.value = true
  try {
    const selected = exportPayload(picked)
    saveSelection(props.datasetId, selected)
    const blob = await datasetApi.exportExcel(props.datasetId, selected)
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `${props.datasetName || '数据集'}.xlsx`
    a.click()
    URL.revokeObjectURL(url)
    show.value = false
  } catch (e: any) {
    ElMessage.error(e.message || '导出失败')
  } finally {
    exporting.value = false
  }
}
</script>

<style scoped>
.dialog-tip {
  margin: 0 0 10px;
  color: var(--app-text-secondary, #909399);
  font-size: 12px;
}
.node-list {
  max-height: 55vh;
  overflow: auto;
}
.node-block {
  padding: 8px 4px;
  border-top: 1px solid var(--app-border-lighter, #f0f0f0);
}
.node-block:first-child {
  border-top: none;
}
.node-head {
  display: flex;
  align-items: center;
  gap: 10px;
}
.node-label {
  font-weight: 600;
}
.node-api {
  color: var(--app-text-faint, #b0b0b0);
  font-size: 12px;
}
.param-list {
  display: flex;
  flex-direction: column;
  padding-left: 24px;
  gap: 2px;
}
.param-key {
  font-family: var(--app-mono, monospace);
}
.param-label {
  color: var(--app-text-secondary, #909399);
}
.no-params {
  padding-left: 24px;
  color: var(--app-text-faint, #b0b0b0);
  font-size: 12px;
}
</style>
