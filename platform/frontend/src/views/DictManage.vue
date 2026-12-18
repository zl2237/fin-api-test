<template>
  <div class="page">
    <div class="page-head">
      <div class="head-left">
        <span class="page-title">字段字典</span>
        <el-button type="primary" @click="openCreate">+ 新建字典</el-button>
        <el-button @click="openBatch">批量导入</el-button>
      </div>
      <div class="head-right">
        <el-select
          v-model="filterCreator"
          style="width: 140px"
          placeholder="创建人"
          clearable
          filterable
          @change="page = 1"
        >
          <el-option v-for="u in users" :key="u.id" :label="u.name" :value="u.id" />
        </el-select>
        <el-select
          v-model="filterUpdater"
          style="width: 140px"
          placeholder="更新人"
          clearable
          filterable
          @change="page = 1"
        >
          <el-option v-for="u in users" :key="u.id" :label="u.name" :value="u.id" />
        </el-select>
        <el-input
          v-model="keyword"
          style="width: 240px"
          placeholder="搜索字段名 / 中文名"
          clearable
          @input="onSearchInput"
          @clear="onSearchInput"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
      </div>
    </div>
    <div class="table-wrap">
      <el-card shadow="never" class="card">
        <el-skeleton v-if="loading" :rows="5" animated class="skeleton-wrap" />
        <div v-else-if="loadError" class="app-load-error">
          <el-icon><WarningFilled /></el-icon>
          <span>{{ loadError }}</span>
          <el-button size="small" @click="load">重试</el-button>
        </div>
        <el-table v-else :data="pagedList" stripe size="small" row-key="id" @sort-change="onSortChange">
          <template #empty>
            <EmptyState :description="hasActiveFilter ? '没有匹配的字典，试试调整筛选条件' : '暂无字段字典'" :image-size="80">
              <el-button v-if="!hasActiveFilter" type="primary" @click="openCreate">新建字典</el-button>
            </EmptyState>
          </template>
          <el-table-column prop="id" label="ID" width="70" sortable="custom" />
          <el-table-column prop="key" label="字段名（英文）" min-width="200" show-overflow-tooltip sortable="custom" />
          <el-table-column prop="label" label="中文名" min-width="180" show-overflow-tooltip sortable="custom" />
          <el-table-column label="创建人" width="100" align="center">
            <template #default="{ row }">{{ row.created_by_name || '—' }}</template>
          </el-table-column>
          <el-table-column label="更新人" width="100" align="center">
            <template #default="{ row }">{{ row.updated_by_name || '—' }}</template>
          </el-table-column>
          <el-table-column prop="updated_at" label="更新时间" width="120" sortable="custom">
            <template #default="{ row }">
              <el-tooltip :content="formatTime(row.updated_at)" placement="top" popper-class="app-tip">
                <span>{{ formatRelativeTime(row.updated_at) }}</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="90" fixed="right">
            <template #default="{ row }">
              <el-tooltip content="编辑" placement="top">
                <el-button link type="primary" size="small" :icon="EditPen" @click="onEdit(row)" />
              </el-tooltip>
              <el-tooltip content="删除" placement="top">
                <el-button link type="danger" size="small" :icon="Delete" @click="onRemove(row)" />
              </el-tooltip>
            </template>
          </el-table-column>
        </el-table>
        <div class="pagination-wrap">
          <el-pagination
            v-model:current-page="page"
            v-model:page-size="pageSize"
            :total="filteredList.length"
            :page-sizes="[10, 20, 50, 100]"
            layout="total, sizes, prev, pager, next"
            small
            background
          />
        </div>
      </el-card>
    </div>

    <!-- 新增/编辑弹窗 -->
    <el-dialog v-model="dialogVisible" :title="editing ? '编辑字典' : '新增字典'" width="520px" align-center :close-on-click-modal="false">
      <el-form ref="formRef" :model="form" :rules="formRules" label-width="80px">
        <el-form-item label="字段名" prop="key">
          <el-input v-model="form.key" placeholder="如 order_id / bl_no" />
        </el-form-item>
        <el-form-item label="中文名" prop="label">
          <el-input v-model="form.label" placeholder="如 订单ID / 提单号" />
        </el-form-item>
        <el-form-item label="值映射">
          <template #label>
            <span>值映射</span>
            <HintTip content="中文→编码对照（如 报关=customs_clearance），可选。配置后节点参数可用「翻译」来源：用户填中文，执行时查表换成编码" />
          </template>
          <div class="vmap-block">
            <div v-for="(row, i) in form.valueMapRows" :key="i" class="vmap-row">
              <el-input v-model="row.cn" size="small" placeholder="中文（如 报关）" class="vmap-cn" />
              <span class="vmap-eq">=</span>
              <el-input v-model="row.code" size="small" placeholder="编码（如 customs_clearance）" class="vmap-code" />
              <el-button size="small" text type="danger" @click="form.valueMapRows.splice(i, 1)">
                <el-icon><Delete /></el-icon>
              </el-button>
            </div>
            <el-button size="small" text type="primary" @click="form.valueMapRows.push({ cn: '', code: '' })">
              + 添加映射
            </el-button>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="onSave">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量导入弹窗（宽度归档：420 / 560 / 720 三档） -->
    <el-dialog v-model="batchVisible" width="min(560px, 92vw)" align-center :close-on-click-modal="false">
      <template #header>
        <span>批量导入字典<HintTip content="每行一条：字段名=中文名（支持 =、Tab、逗号分隔）；同名字段更新中文含义，新字段新增；仅作用于当前项目" /></span>
      </template>
      <el-input
        v-model="batchText"
        type="textarea"
        :rows="10"
        placeholder="order_id=订单ID&#10;bl_no=提单号&#10;container_no=集装箱号"
      />
      <div v-if="batchPreview.count > 0" style="margin-top: 8px; font-size: var(--fs-sm); color: var(--app-text-muted)">
        已解析 {{ batchPreview.count }} 条，新增 {{ batchPreview.newCount }} 条，更新 {{ batchPreview.updateCount }} 条
      </div>
      <template #footer>
        <el-button @click="batchVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="onBatchSave">导入</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, watch, nextTick } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Search, WarningFilled, EditPen, Delete } from '@element-plus/icons-vue'
import { dictApi, userApi, type FieldDictionary, type SimpleUser } from '@/api'
import { useAppStore } from '@/stores'
import { debounce } from '@/utils/ui'
import { formatTime, formatRelativeTime } from '@/utils/format'
import { useClientSort } from '@/composables/useClientSort'
import EmptyState from '@/components/EmptyState.vue'
import HintTip from '@/components/HintTip.vue'

const store = useAppStore()
const list = ref<FieldDictionary[]>([])
const users = ref<SimpleUser[]>([])
const loading = ref(false)
const loadError = ref('')
const keyword = ref('')
const filterCreator = ref<number | null>(null)
const filterUpdater = ref<number | null>(null)
const page = ref(1)
const pageSize = ref(10)

// 空态文案区分：无数据（引导新增） vs 有筛选无匹配（引导调整条件）
const hasActiveFilter = computed(() => !!(keyword.value || filterCreator.value || filterUpdater.value))

// 客户端全量列表：创建人/更新人直接本地过滤（服务端 list 仅支持 keyword）
const filteredList = computed(() => {
  return list.value.filter(d =>
    (filterCreator.value == null || d.created_by === filterCreator.value) &&
    (filterUpdater.value == null || d.updated_by === filterUpdater.value),
  )
})

// 表头排序（sortable="custom"）：先排全量再分页切片；取消排序回到接口默认序
const { onSortChange, sorted: sortedList } = useClientSort(filteredList, {
  id: d => d.id,
  key: d => d.key,
  label: d => d.label ?? '',
  updated_at: d => d.updated_at ?? '',
}, () => { page.value = 1 })

const pagedList = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return sortedList.value.slice(start, start + pageSize.value)
})

async function load() {
  if (!store.currentProjectId) return
  loading.value = true
  loadError.value = ''
  try {
    list.value = await dictApi.list(store.currentProjectId, keyword.value || undefined)
  } catch (e: any) {
    // 页面级加载失败：内联错误块 + 重试（与其余列表页统一，不用一闪而过的 toast）
    loadError.value = e.message || '加载失败'
  } finally {
    loading.value = false
  }
}

// 搜索输入：回第 1 页 + 300ms 防抖（避免每敲一键发一次请求）
const onSearchInput = debounce(() => {
  page.value = 1
  load()
}, 300)

async function loadUsers() {
  try {
    users.value = await userApi.simple()
  } catch {
    users.value = []
  }
}

// ===== 新增/编辑 =====
const dialogVisible = ref(false)
const editing = ref<FieldDictionary | null>(null)
const form = ref({ key: '', label: '', valueMapRows: [] as { cn: string; code: string }[] })
const saving = ref(false)
// 字段级校验（el-form rules）：错误定位到输入框，替代提交时 if 判空 + toast
const formRef = ref<FormInstance>()
const formRules: FormRules = {
  key: [{ required: true, whitespace: true, message: '请输入字段名', trigger: 'blur' }],
  label: [{ required: true, whitespace: true, message: '请输入中文名', trigger: 'blur' }],
}

/** 值映射行 → value_map 对象（两边都填的行才收；全空 → undefined 清空映射） */
function valueMapFromRows(rows: { cn: string; code: string }[]) {
  const out: Record<string, string> = {}
  for (const r of rows) {
    if (r.cn.trim() && r.code.trim()) out[r.cn.trim()] = r.code.trim()
  }
  return Object.keys(out).length ? out : undefined
}

function openCreate() {
  editing.value = null
  form.value = { key: '', label: '', valueMapRows: [] }
  dialogVisible.value = true
  nextTick(() => formRef.value?.clearValidate())
}

function onEdit(row: FieldDictionary) {
  editing.value = row
  form.value = {
    key: row.key,
    label: row.label,
    valueMapRows: Object.entries(row.value_map || {}).map(([cn, code]) => ({ cn, code })),
  }
  dialogVisible.value = true
  nextTick(() => formRef.value?.clearValidate())
}

async function onSave() {
  if (!formRef.value) return
  await formRef.value.validate(async (valid) => {
    if (!valid) return
    if (!store.currentProjectId) return
    saving.value = true
    try {
      // 编辑时行全空 = 显式清空映射（null）；新增无映射则不带该字段
      const value_map = valueMapFromRows(form.value.valueMapRows) ?? (editing.value ? null : undefined)
      if (editing.value) {
        await dictApi.update(editing.value.id, { key: form.value.key.trim(), label: form.value.label.trim(), value_map })
        ElMessage.success('已更新')
      } else {
        await dictApi.create({ project_id: store.currentProjectId, key: form.value.key.trim(), label: form.value.label.trim(), value_map: value_map === null ? undefined : value_map })
        ElMessage.success('已新增')
      }
      dialogVisible.value = false
      await load()
      await store.loadFieldDict()
    } catch (e: any) {
      ElMessage.error(e.message || '保存失败')
    } finally {
      saving.value = false
    }
  })
}

async function onRemove(row: FieldDictionary) {
  try {
    await ElMessageBox.confirm(
      `确认删除「${row.key}」的字典映射？删除后相关位置仅显示字段英文名，此操作不可恢复`,
      '删除字典映射',
      { type: 'warning', confirmButtonText: '删除' },
    )
  } catch {
    return
  }
  try {
    await dictApi.remove(row.id)
    ElMessage.success('已删除')
    await load()
    await store.loadFieldDict()
  } catch (e: any) {
    ElMessage.error(e.message || '删除失败')
  }
}

// ===== 批量导入 =====
const batchVisible = ref(false)
const batchText = ref('')

const batchPreview = computed(() => {
  const lines = batchText.value.split('\n').map(l => l.trim()).filter(Boolean)
  const existingKeys = new Set(list.value.map(d => d.key))
  let newCount = 0
  let updateCount = 0
  for (const line of lines) {
    const parts = line.split(/[=\t,]/).map(s => s.trim())
    if (parts.length >= 2 && parts[0]) {
      if (existingKeys.has(parts[0])) updateCount++
      else newCount++
    }
  }
  return { count: newCount + updateCount, newCount, updateCount }
})

function openBatch() {
  batchText.value = ''
  batchVisible.value = true
}

async function onBatchSave() {
  const lines = batchText.value.split('\n').map(l => l.trim()).filter(Boolean)
  const items: { key: string; label: string }[] = []
  for (const line of lines) {
    const parts = line.split(/[=\t,]/).map(s => s.trim())
    if (parts.length >= 2 && parts[0] && parts[1]) {
      items.push({ key: parts[0], label: parts[1] })
    }
  }
  if (!items.length) {
    ElMessage.warning('未解析到有效数据，请检查格式')
    return
  }
  if (!store.currentProjectId) return
  saving.value = true
  try {
    const res = await dictApi.batch(store.currentProjectId, items)
    ElMessage.success(res.message)
    batchVisible.value = false
    await load()
    await store.loadFieldDict()
  } catch (e: any) {
    ElMessage.error(e.message || '导入失败')
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  load()
  loadUsers()
})

// 切换项目时重新加载，确保字典数据按项目隔离（筛选与页码同步重置，避免携带旧项目条件）
watch(() => store.currentProjectId, (n, old) => {
  if (n !== old) {
    page.value = 1
    keyword.value = ''
    filterCreator.value = null
    filterUpdater.value = null
    load()
  }
})
</script>

<style scoped>
/* 页面容器走全局 .page（实底面板 + 纵向 flex 满高），此处不再覆盖 */
.table-wrap {
  flex: 1;
  min-height: 0;
}
/* 表格滚动容器（底色由全局 .page 提供） */
.card {
  height: 100%;
  overflow: auto;
}
.skeleton-wrap {
  padding: 20px;
}
.pagination-wrap {
  margin-top: 12px;
  display: flex;
  justify-content: flex-end;
}
/* 值映射编辑（中文=编码 行编辑） */
.vmap-block {
  width: 100%;
}
.vmap-row {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
}
.vmap-cn {
  flex: 1;
}
.vmap-eq {
  color: var(--app-text-faint, #b0b0b0);
}
.vmap-code {
  flex: 1.2;
}

</style>
