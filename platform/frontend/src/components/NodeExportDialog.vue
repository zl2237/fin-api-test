<template>
  <el-dialog
    :model-value="visible"
    title="导出节点入参"
    width="min(780px, 92vw)"
    @update:model-value="(v: boolean) => emit('update:visible', v)"
  >
    <template v-if="exported">
      <div class="export-meta">
        <span>用例「{{ exported.case }}」</span>
        <span>数据集「{{ exported.dataset }}」</span>
        <span>节点「{{ exported.node_label }}」</span>
        <span v-if="exported.api" class="export-api">{{ exported.api }}</span>
      </div>
      <el-input
        v-if="hasParams"
        :model-value="text"
        type="textarea"
        :rows="14"
        readonly
        class="export-json"
        @click="selectAll"
      />
      <EmptyState v-else description="该节点还没有配置参数，没有可导出的内容" />
      <div class="export-bar">
        <span v-if="summary" class="export-sum">{{ summary }}</span>
        <el-tag v-if="dirty" size="small" type="warning">含未保存的改动</el-tag>
      </div>
    </template>
    <template #footer>
      <el-button @click="emit('update:visible', false)">关闭</el-button>
      <el-button :disabled="!hasParams" @click="download">下载</el-button>
      <el-button type="primary" :disabled="!hasParams" @click="copy">复制</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
/**
 * 导出数据集里一个节点的入参（DatasetManage 节点页签的「导出」）。
 * 内容取当前草稿——有未保存的改动时如实标出。复制或下载之后，到目标用例的数据集、
 * 同一个节点点「导入」，粘贴即可还原（JSON 的组装与格式见 utils/nodeTransfer）。
 */
import { computed } from 'vue'
import { nodeParamsFilename, serializeNodeExport, summarizeParams, type NodeExport } from '@/utils/nodeTransfer'
import { copyText } from '@/utils/clipboard'
import EmptyState from './EmptyState.vue'

const props = defineProps<{
  visible: boolean
  exported: NodeExport | null
  /** 导出时该节点的草稿有未保存的改动 */
  dirty: boolean
}>()
const emit = defineEmits<{
  (e: 'update:visible', v: boolean): void
}>()

const text = computed(() => (props.exported ? serializeNodeExport(props.exported) : ''))
const hasParams = computed(() => !!props.exported && Object.keys(props.exported.params).length > 0)
const summary = computed(() => (props.exported ? summarizeParams(props.exported.params) : ''))

async function copy() {
  await copyText(text.value, '已复制。到目标用例的数据集、同一个节点点「导入」，粘贴后即可还原')
}

function download() {
  if (!props.exported) return
  const blob = new Blob([text.value], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = nodeParamsFilename(props.exported)
  link.click()
  URL.revokeObjectURL(url)
}

/** 点一下文本框就全选：复制按钮失败时（浏览器不让写剪贴板）可以直接手动复制 */
function selectAll(event: Event) {
  const textarea = event.target as HTMLTextAreaElement | null
  textarea?.select()
}
</script>

<style scoped>
.export-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  margin-bottom: 10px;
  font-size: 13px;
  color: var(--app-text-muted);
}
.export-api {
  font-family: ui-monospace, Consolas, monospace;
  color: var(--app-text-faint);
}
.export-json :deep(textarea) {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
  cursor: text;
}
.export-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 24px;
  margin-top: 8px;
}
.export-sum {
  font-size: 12px;
  color: var(--app-text-muted);
}
</style>
