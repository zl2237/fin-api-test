<template>
  <div class="log-manage">
    <div class="page-head">
      <div class="head-left">
        <span class="page-title">操作日志</span>
      </div>
      <div class="head-right">
        <el-select v-model="filterUserId" placeholder="操作人" clearable filterable style="width: 140px" @change="load">
          <el-option v-for="u in users" :key="u.id" :label="u.name" :value="u.id" />
        </el-select>
        <el-select v-model="filterAction" placeholder="操作类型" clearable style="width: 140px" @change="load">
          <el-option v-for="a in ACTION_OPTIONS" :key="a.value" :label="a.label" :value="a.value" />
        </el-select>
        <el-select v-model="filterTarget" placeholder="目标类型" clearable style="width: 140px" @change="load">
          <el-option v-for="t in TARGET_FILTER_OPTIONS" :key="t.value" :label="t.label" :value="t.value" />
        </el-select>
        <el-date-picker
          v-model="filterRange"
          type="datetimerange"
          range-separator="至"
          start-placeholder="开始时间"
          end-placeholder="结束时间"
          format="YYYY-MM-DD HH:mm"
          value-format="YYYY-MM-DD HH:mm:ss"
          style="width: 340px"
          @change="load"
        />
        <el-button @click="resetFilter">重置</el-button>
        <el-button @click="load">刷新</el-button>
        <el-button type="warning" plain @click="openCleanup">清理旧日志</el-button>
      </div>
    </div>

    <el-card shadow="never" class="table-card">
      <div v-if="loadError" class="app-load-error">
        <el-icon><WarningFilled /></el-icon>
        <span>{{ loadError }}</span>
        <el-button size="small" @click="load">重试</el-button>
      </div>
      <el-skeleton v-else-if="loading" :rows="6" animated class="skeleton-wrap" />
      <el-table v-else :data="pagedList" stripe size="small" row-key="id" @sort-change="onSortChange">
        <template #empty>
          <EmptyState description="暂无操作记录" :image-size="80" />
        </template>
        <el-table-column prop="id" label="ID" width="70" align="center" sortable="custom">
          <!-- 机器数据等宽（app-data 全局类）：ID/目标ID/时间与文案视觉分离 -->
          <template #default="{ row }"><span class="app-data">{{ row.id }}</span></template>
        </el-table-column>
        <el-table-column label="操作人" width="120">
          <template #default="{ row }">{{ operatorName(row) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="90" align="center">
          <template #default="{ row }">
            <el-tag :type="actionTagType(row.action)" effect="light" size="small">
              {{ actionText(row.action) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="目标类型" width="110">
          <template #default="{ row }">{{ targetTypeText(row.target_type) }}</template>
        </el-table-column>
        <el-table-column prop="target_id" label="目标ID" width="80" align="center">
          <template #default="{ row }"><span class="app-data">{{ row.target_id }}</span></template>
        </el-table-column>
        <el-table-column prop="target_name" label="目标名称" min-width="160" show-overflow-tooltip />
        <el-table-column label="详情" min-width="160">
          <template #default="{ row }">
            <span v-if="row.detail" class="cell-expand" title="点击查看完整详情" @click="openDetail(row)">{{ row.detail }}</span>
            <span v-else class="detail-empty">—</span>
          </template>
        </el-table-column>
        <el-table-column prop="created_at" label="操作时间" width="120" sortable="custom">
          <template #default="{ row }">
            <el-tooltip :content="formatTime(row.created_at)" placement="top" popper-class="app-tip">
              <span class="app-data">{{ formatRelativeTime(row.created_at) }}</span>
            </el-tooltip>
          </template>
        </el-table-column>
      </el-table>
      <div class="table-tip">仅显示最近 500 条</div>
      <div class="pagination-wrap">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="logs.length"
          :page-sizes="[10, 20, 50, 100]"
          layout="total, sizes, prev, pager, next"
          small
          background
        />
      </div>
    </el-card>

    <!-- 操作详情对话框：完整文本 + 复制（表格内单行截断，长变更列表看不全） -->
    <el-dialog v-model="detailVisible" title="操作详情" width="min(560px, 92vw)" align-center>
      <div v-if="detailRow" class="detail-meta">
        <el-tag :type="actionTagType(detailRow.action)" effect="light" size="small">{{ actionText(detailRow.action) }}</el-tag>
        <span>{{ detailRow ? operatorName(detailRow) : '' }}</span>
        <span class="detail-time">{{ formatTime(detailRow.created_at) }}</span>
      </div>
      <!-- 复制 icon 悬停右上角：原 footer 按钮直用 navigator.clipboard，
           线上 http 非安全上下文该 API 不可用必报错——收敛到 CopyBtn（含降级方案 + 对勾反馈） -->
      <div class="detail-pre-wrap">
        <CopyBtn :value="detailRow?.detail" title="复制详情" class="pre-copy" />
        <pre class="detail-text">{{ detailRow?.detail }}</pre>
      </div>
      <template #footer>
        <el-button type="primary" @click="detailVisible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 清理旧日志对话框 -->
    <el-dialog v-model="cleanupVisible" title="清理旧操作日志" width="420px" align-center :close-on-click-modal="false">
      <el-alert type="warning" :closable="false" show-icon style="margin-bottom: 16px">
        将永久删除指定天数前的操作日志，此操作不可恢复。
      </el-alert>
      <el-form label-width="100px">
        <el-form-item label="保留天数">
          <el-input-number v-model="cleanupDays" :min="1" :max="365" />
          <span style="margin-left: 8px; color: var(--app-text-muted); font-size: var(--fs-sm)">天前的日志将被删除</span>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="cleanupVisible = false">取消</el-button>
        <el-button type="danger" :loading="cleanupLoading" @click="onCleanup">确认清理</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { WarningFilled } from '@element-plus/icons-vue'
import { logApi, userApi, type OperationLog, type SimpleUser } from '@/api'
import { formatTime, formatRelativeTime } from '@/utils/format'
import { useClientSort } from '@/composables/useClientSort'
import EmptyState from '@/components/EmptyState.vue'
import CopyBtn from '@/components/CopyBtn.vue'

const logs = ref<OperationLog[]>([])
const loading = ref(false)
const loadError = ref('')
const users = ref<SimpleUser[]>([])
const filterAction = ref('')
const filterTarget = ref('')
const filterUserId = ref<number | null>(null)
const filterRange = ref<[string, string] | null>(null)
const page = ref(1)
const pageSize = ref(10)
// 表头排序（sortable="custom"）：先排全量再分页切片，避免只排当前页的假象
const { onSortChange, sorted: sortedLogs } = useClientSort(logs, {
  id: l => l.id,
  created_at: l => l.created_at ?? '',
}, () => { page.value = 1 })
const pagedList = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return sortedLogs.value.slice(start, start + pageSize.value)
})

// 详情对话框
const detailVisible = ref(false)
const detailRow = ref<OperationLog | null>(null)
function openDetail(row: OperationLog) {
  detailRow.value = row
  detailVisible.value = true
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const params: { action?: string; target_type?: string; user_id?: number; limit?: number; start_time?: string; end_time?: string } = { limit: 500 }
    if (filterAction.value) params.action = filterAction.value
    if (filterTarget.value) params.target_type = filterTarget.value
    if (filterUserId.value) params.user_id = filterUserId.value
    if (filterRange.value && filterRange.value.length === 2) {
      params.start_time = filterRange.value[0]
      // 日期端点（00:00:00）补到当天末尾，保持闭区间口径
      params.end_time = filterRange.value[1].replace('00:00:00', '23:59:59')
    }
    logs.value = await logApi.list(params)
    page.value = 1
  } catch (e: any) {
    loadError.value = e?.message || '加载失败'
  } finally {
    loading.value = false
  }
}

async function loadUsers() {
  try {
    users.value = await userApi.simple()
  } catch {
    users.value = []
  }
}

function resetFilter() {
  filterAction.value = ''
  filterTarget.value = ''
  filterUserId.value = null
  filterRange.value = null
  load()
}

// 操作 / 目标类型枚举：与后端 crud.log_operation 的实际取值一一对应（筛选下拉和列表文案共用一份，
// 否则下拉里筛不到、列表里露英文——execute / rollback / import 等之前就是这样漏出去的）
const ACTION_OPTIONS = [
  { value: 'create', label: '新增' },
  { value: 'update', label: '修改' },
  { value: 'delete', label: '删除' },
  { value: 'copy', label: '复制' },
  { value: 'execute', label: '执行' },
  { value: 'export', label: '导出' },
  { value: 'import', label: '导入' },
  { value: 'batch_import', label: '批量导入' },
  { value: 'upload', label: '上传' },
  { value: 'rollback', label: '回滚' },
  { value: 'combine', label: '合并' },
  { value: 'split', label: '拆分' },
]
const ACTION_TEXT: Record<string, string> = Object.fromEntries(ACTION_OPTIONS.map((a) => [a.value, a.label]))
const TARGET_OPTIONS = [
  { value: 'project', label: '项目' },
  { value: 'project_version', label: '项目版本' },
  { value: 'environment', label: '环境' },
  { value: 'api', label: '接口' },
  { value: 'api_group', label: '接口分组' },
  { value: 'testcase', label: '用例' },
  { value: 'case', label: '用例' },
  { value: 'case_group', label: '用例分组' },
  { value: 'plan', label: '测试计划' },
  { value: 'schedule', label: '定时任务' },
  { value: 'dataset', label: '数据集' },
  { value: 'field_dictionary', label: '字段字典' },
  { value: 'file', label: '文件' },
  { value: 'file_category', label: '文件分类' },
  { value: 'user', label: '用户' },
  { value: 'api_key', label: 'API Key' },
]
const TARGET_TEXT: Record<string, string> = Object.fromEntries(TARGET_OPTIONS.map((t) => [t.value, t.label]))
// 筛选下拉按文案去重：case / testcase 都是「用例」，筛 testcase 就够了
const TARGET_FILTER_OPTIONS = TARGET_OPTIONS.filter((t, i, all) => all.findIndex((x) => x.label === t.label) === i)

function actionText(a: string) {
  return ACTION_TEXT[a] || a
}

/** 操作 tag 色收敛：审计页色彩噪音要低——中性 info 为主，
 *  品牌青只标「新增」，danger 只留不可逆的「删除」（原 success/warning 多色并存）
 *  el-tag type 需为合法值：primary / info / danger */
function actionTagType(a: string): 'primary' | 'info' | 'danger' {
  if (a === 'create') return 'primary'
  if (a === 'delete') return 'danger'
  return 'info'
}

function targetTypeText(t: string) {
  return TARGET_TEXT[t] || t
}

/** 操作人显示名：日志表存的是登录名 username，筛选下拉给的是显示名 name——
 *  同一个人两边长得不一样。按 user_id 对回下拉的显示名，对不上（用户已删）才退回 username */
function operatorName(row: { user_id?: number | null; username?: string | null }) {
  const u = users.value.find((x) => x.id === row.user_id)
  return u?.name || row.username || '未知'
}

// 清理旧日志
const cleanupVisible = ref(false)
const cleanupDays = ref(30)
const cleanupLoading = ref(false)

function openCleanup() {
  cleanupDays.value = 30
  cleanupVisible.value = true
}

async function onCleanup() {
  try {
    await ElMessageBox.confirm(
      `确认删除 ${cleanupDays.value} 天前的所有操作日志？此操作不可恢复`,
      '清理旧操作日志',
      { type: 'warning', confirmButtonText: '确认清理' },
    )
  } catch {
    return // 用户取消
  }
  cleanupLoading.value = true
  try {
    const res = await logApi.cleanup(cleanupDays.value)
    ElMessage.success(res.message || `已清理 ${res.deleted} 条日志`)
    cleanupVisible.value = false
    await load()
  } catch (e: any) {
    ElMessage.error(e.message || '清理失败')
  } finally {
    cleanupLoading.value = false
  }
}

onMounted(() => {
  load()
  loadUsers()
})
</script>

<style scoped>
.log-manage {
  display: flex;
  flex-direction: column;
  gap: 12px;
  height: 100%;
}
.detail-empty {
  color: var(--app-text-muted);
}
/* 详情单元格可点击查看完整内容（与报告页断言值展开一致） */
.cell-expand {
  cursor: pointer;
  border-bottom: 1px dashed var(--app-border);
}
.cell-expand:hover {
  color: var(--el-color-primary);
}
.detail-meta {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: var(--fs-base);
  margin-bottom: 12px;
}
.detail-time {
  color: var(--app-text-muted);
  font-size: var(--fs-sm);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}
/* 详情文本区：复制 icon 悬停右上角，点击即复制所见内容 */
.detail-pre-wrap {
  position: relative;
}
.detail-pre-wrap .pre-copy {
  position: absolute;
  top: 18px;
  right: 14px;
  z-index: 1;
  background: var(--app-hover);
  border-radius: var(--app-radius-xs, 4px);
}
.detail-text {
  margin: 0;
  padding: 12px;
  max-height: 320px;
  overflow: auto;
  font-size: var(--fs-base);
  line-height: var(--lh-lg);
  white-space: pre-wrap;
  word-break: break-all;
  background: var(--app-hover);
  border-radius: var(--app-radius);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}
.table-tip {
  margin-top: 8px;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
}
/* 表格容器：实底 + 边框，无阴影 */
.table-card {
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
}
.pagination-wrap {
  display: flex;
  justify-content: flex-end;
  margin-top: 12px;
}
</style>
