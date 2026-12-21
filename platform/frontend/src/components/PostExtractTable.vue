<template>
  <div class="cfg-table">
    <el-table :data="modelValue" size="small" border empty-text="暂无提取规则，点击「添加」提取变量到上下文">
      <el-table-column label="变量名" width="140">
        <template #default="{ row }">
          <el-input v-model="row.name" size="small" placeholder="order_id" />
        </template>
      </el-table-column>
      <el-table-column label="来源" width="100">
        <template #default="{ row }">
          <el-select v-model="row.source" size="small" style="width: 100%" @change="onSourceChange(row)">
            <el-option label="响应体" value="response" />
            <el-option label="数据库" value="db" />
          </el-select>
        </template>
      </el-table-column>
      <el-table-column label="JSON Path" min-width="200" v-if="hasResponse">
        <template #default="{ row }">
          <el-input
            v-if="row.source === 'response'"
            v-model="row.json_path"
            size="small"
            placeholder="$.data.order_id"
          />
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="SQL" min-width="220" v-if="hasDb">
        <template #default="{ row }">
          <SqlCell
            v-if="row.source === 'db'"
            v-model="row.sql"
            :ref-groups="refGroups"
            placeholder="SELECT order_id FROM sys_order WHERE bl_no='{{n_create.bl_no}}'"
          />
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="字段" width="120" v-if="hasDb">
        <template #default="{ row }">
          <el-input
            v-if="row.source === 'db'"
            v-model="row.field"
            size="small"
            placeholder="order_id（可选）"
          />
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="全部" width="60" align="center" v-if="hasResponse || hasDb">
        <template #default="{ row }">
          <el-tooltip
            content="多命中全要：响应体提取命中多个值时提取为列表（如 $.data[*].order_self_fee_id → 多个费用id）；数据库提取返回整列列表（field 必填，如按单据查费用 id 列与 symbol 列、排序一致即按下标对应）。关闭只取第一个/首行（默认）"
            placement="top"
          >
            <el-switch
              v-if="row.source === 'response' || row.source === 'db'"
              v-model="row.all"
              size="small"
            />
            <span v-else class="muted">—</span>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column label="可选" width="60" align="center">
        <template #default="{ row }">
          <el-tooltip
            content="开启后未取到不判节点失败：注册 None 继续，报告灰显「未取到（可选）」；关闭则未取到即节点失败（默认，防配置错误静默）"
            placement="top"
          >
            <el-switch v-model="row.optional" size="small" />
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="70" fixed="right">
        <template #default="{ $index }">
          <el-button link type="danger" size="small" @click="remove($index)">删除</el-button>
        </template>
      </el-table-column>
    </el-table>
    <el-button class="add-btn" size="small" @click="add">+ 添加提取</el-button>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import SqlCell from '@/components/SqlCell.vue'
import type { RefVarGroup } from '@/components/VarRefSelect.vue'

const props = defineProps<{ modelValue: any[]; refGroups?: RefVarGroup[] }>()
const emit = defineEmits<{ (e: 'update:modelValue', v: any[]): void }>()

const hasResponse = computed(() => props.modelValue.some((r) => r.source === 'response' || !r.source))
const hasDb = computed(() => props.modelValue.some((r) => r.source === 'db'))

function onSourceChange(row: any) {
  // 切换来源时清理无关字段，避免脏数据
  if (row.source === 'db') {
    row.json_path = ''
  } else {
    row.sql = ''
    row.field = ''
  }
}

function add() {
  emit('update:modelValue', [...props.modelValue, { name: '', source: 'response', json_path: '', all: false, sql: '', field: '', optional: false }])
}
function remove(idx: number) {
  const next = [...props.modelValue]
  next.splice(idx, 1)
  emit('update:modelValue', next)
}
</script>
