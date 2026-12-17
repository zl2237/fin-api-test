<template>
  <div class="page">
    <div class="page-head">
      <div class="head-left">
        <span class="page-title">环境配置</span>
        <el-button type="primary" @click="onCreate">+ 新建环境</el-button>
      </div>
      <div class="head-right">
        <el-select
          v-model="filterCreator"
          style="width: 160px"
          placeholder="创建人"
          clearable
          filterable
          @change="load"
        >
          <el-option v-for="u in users" :key="u.id" :label="u.name" :value="u.id" />
        </el-select>
        <el-select
          v-model="filterUpdater"
          style="width: 160px"
          placeholder="更新人"
          clearable
          filterable
          @change="load"
        >
          <el-option v-for="u in users" :key="u.id" :label="u.name" :value="u.id" />
        </el-select>
      </div>
    </div>
    <div class="table-wrap">
      <el-card shadow="never" class="card">
        <!-- 页面级加载失败：内联错误块 + 重试 -->
        <div v-if="loadError" class="app-load-error">
          <el-icon><WarningFilled /></el-icon>
          <span>{{ loadError }}</span>
          <el-button size="small" @click="load">重试</el-button>
        </div>
        <el-skeleton v-else-if="loading" :rows="5" animated class="skeleton-wrap" />
        <el-table
          v-else
          ref="tableRef"
          :data="pagedList"
          stripe
          size="small"
          row-key="id"
          :row-class-name="envRowClass"
          @sort-change="onSortChange"
        >
          <template #empty>
            <EmptyState description="暂无环境" :image-size="80">
              <el-button type="primary" @click="onCreate">+ 新建环境</el-button>
            </EmptyState>
          </template>
          <el-table-column width="36" align="center">
            <template #default>
              <el-tooltip content="拖拽排序" placement="top" popper-class="app-tip">
                <el-icon class="drag-handle"><Rank /></el-icon>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column prop="id" label="ID" width="70" align="center" sortable="custom" />
          <el-table-column prop="name" label="环境" width="120" show-overflow-tooltip sortable="custom">
            <template #default="{ row }">
              <!-- 环境色点徽章：环境名本身即语义（test/pre/prod），本页是色点体系的定义现场 -->
              <EnvBadge :name="row.name" :id="row.id" />
            </template>
          </el-table-column>
          <el-table-column prop="base_url" label="Base URL" min-width="200" show-overflow-tooltip />
          <el-table-column label="数据库" width="100" align="center">
            <template #default="{ row }">
              <el-tag size="small" :type="dbTag(row.db_config).type" effect="plain">
                {{ dbTag(row.db_config).text }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="登录" width="100" align="center">
            <template #default="{ row }">
              <el-tag size="small" :type="loginTag(row.login_config).type" effect="plain">
                {{ loginTag(row.login_config).text }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="通知" width="100" align="center">
            <template #default="{ row }">
              <el-tag size="small" :type="notifyTag(row.notify_config).type" effect="plain">
                {{ notifyTag(row.notify_config).text }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="默认" width="80" align="center">
            <template #default="{ row }">
              <el-tag v-if="row.is_default" size="small" type="primary">默认</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="创建人" width="100" align="center">
            <template #default="{ row }">{{ row.created_by_name || '未知' }}</template>
          </el-table-column>
          <el-table-column label="更新人" width="100" align="center">
            <template #default="{ row }">{{ row.updated_by_name || '未知' }}</template>
          </el-table-column>
          <el-table-column label="操作" width="140" fixed="right">
            <template #default="{ row }">
              <el-tooltip content="编辑" placement="top">
                <el-button link type="primary" size="small" :icon="EditPen" @click="onEdit(row)" />
              </el-tooltip>
              <el-tooltip content="复制" placement="top">
                <el-button link type="primary" size="small" :icon="CopyDocument" @click="onCopy(row)" />
              </el-tooltip>
              <!-- 删除环境：只有管理员或它所属项目的创建人（后端同口径） -->
              <el-tooltip v-if="canManageProject(store.projects.find((p) => p.id === row.project_id))"
                          content="删除" placement="top">
                <el-button link type="danger" size="small" :icon="Delete" @click="onRemove(row)" />
              </el-tooltip>
            </template>
          </el-table-column>
        </el-table>
        <div class="pagination-wrap">
          <el-pagination
            v-model:current-page="page"
            v-model:page-size="pageSize"
            :total="list.length"
            :page-sizes="[10, 20, 50, 100]"
            layout="total, sizes, prev, pager, next"
            background
            small
          />
        </div>
      </el-card>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import Sortable from 'sortablejs'
import { Rank, WarningFilled, EditPen, CopyDocument, Delete } from '@element-plus/icons-vue'
import { envApi, userApi, type Environment, type SimpleUser } from '@/api'
import { useAppStore } from '@/stores'
import { useClientSort } from '@/composables/useClientSort'
import EmptyState from '@/components/EmptyState.vue'
import EnvBadge from '@/components/EnvBadge.vue'
import { envTone } from '@/utils/envTone'
import { canManageProject } from '@/utils/permissions'

const store = useAppStore()
const router = useRouter()
const list = ref<Environment[]>([])
const users = ref<SimpleUser[]>([])
const filterCreator = ref<number | null>(null)
const filterUpdater = ref<number | null>(null)
const loading = ref(false)
const loadError = ref('')
const page = ref(1)
const pageSize = ref(10)
// 表头排序（sortable="custom"）：先排全量再分页切片；取消排序回到手动拖拽序
const { sortProp, onSortChange, sorted: sortedList } = useClientSort(list, {
  id: e => e.id,
  name: e => e.name,
}, () => { page.value = 1 })
const pagedList = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return sortedList.value.slice(start, start + pageSize.value)
})

/** 生产环境行警示：淡红底 + 行首警示条——在本页直接对生产环境做增删改是高风险操作 */
function envRowClass({ row }: { row: Environment }): string {
  return envTone(row.name) === 'prod' ? 'env-prod-row' : ''
}

// ===== 拖拽排序（SortableJS 绑定 el-table tbody）=====
const tableRef = ref<any>(null)
let sortableInst: any = null

function bindSortable() {
  const tbody = tableRef.value?.$el?.querySelector?.('.el-table__body-wrapper tbody')
  if (!tbody) return
  if (sortableInst) { sortableInst.destroy(); sortableInst = null }
  // 过滤/排序激活时禁拖：reorder 按显示顺序重写全局 sort_order，会静默打乱未过滤数据的排序
  if (filterCreator.value != null || filterUpdater.value != null || sortProp.value != null) return
  sortableInst = Sortable.create(tbody, {
    handle: '.drag-handle',
    animation: 200,
    ghostClass: 'sortable-ghost',
    onEnd: async (evt: any) => {
      if (evt.oldIndex === evt.newIndex) return
      const start = (page.value - 1) * pageSize.value
      const moved = list.value.splice(start + evt.oldIndex, 1)[0]
      list.value.splice(start + evt.newIndex, 0, moved)
      const items = list.value.map((e, i) => ({ id: e.id, sort_order: i }))
      try {
        await envApi.reorder(items)
        ElMessage.success('已保存')
        list.value.forEach((e, i) => { e.sort_order = i })
      } catch (e: any) {
        ElMessage.error(e.message || '排序保存失败')
        await load()
      }
    },
  })
}

watch([pagedList, loading], () => {
  if (!loading.value && pagedList.value.length > 0) {
    requestAnimationFrame(bindSortable)
  }
})

onBeforeUnmount(() => {
  if (sortableInst) { sortableInst.destroy(); sortableInst = null }
})

// 配置完整度三态：无 / 未完成 / 已配置
function dbTag(cfg: any): { type: 'success' | 'warning' | 'info'; text: string } {
  if (!cfg) return { type: 'info', text: '无' }
  const fields = [cfg.host, cfg.user, cfg.password, cfg.database]
  const filled = fields.filter((v) => v && String(v).trim()).length
  if (filled === 0) return { type: 'info', text: '无' }
  if (filled === fields.length) return { type: 'success', text: '已配置' }
  return { type: 'warning', text: '未完成' }
}

function loginTag(cfg: any): { type: 'success' | 'warning' | 'info'; text: string } {
  // 免登录（显式关闭）：与「无」「未完成」区分——这是配置决策而非缺失
  if (cfg?.enabled === false) return { type: 'info', text: '免登录' }
  if (!cfg) return { type: 'info', text: '无' }
  // login_body 的每个 value 也必须非空才算填完
  const bodyEntries = cfg.login_body ? Object.entries(cfg.login_body) : []
  const hasBody = bodyEntries.length > 0
  const bodyAllFilled = hasBody && bodyEntries.every(([, v]) => v !== null && v !== undefined && String(v).trim() !== '')
  // auth_header_value_template 可留空（等价于 ${token}），不参与判断
  const fields = [cfg.login_path, hasBody, cfg.token_jsonpath, cfg.auth_header_name]
  const filled = fields.filter((v) => v).length
  if (filled === 0) return { type: 'info', text: '无' }
  // login_body 有键但部分 value 为空 → 未完成
  if (hasBody && !bodyAllFilled) return { type: 'warning', text: '未完成' }
  if (filled === fields.length) return { type: 'success', text: '已配置' }
  return { type: 'warning', text: '未完成' }
}

// 通知标记：任一渠道（企微 webhook / 邮件收件人）已配置即「已配置」
function notifyTag(cfg: any): { type: 'success' | 'info'; text: string } {
  const wecom = !!cfg?.wecom_webhook
  const email = !!cfg?.email?.recipients?.length && !!cfg?.email?.smtp_host
  return wecom || email ? { type: 'success', text: '已配置' } : { type: 'info', text: '无' }
}

async function load() {
  if (!store.currentProjectId) return
  loading.value = true
  loadError.value = ''
  try {
    list.value = await envApi.list(store.currentProjectId, filterCreator.value ?? undefined, filterUpdater.value ?? undefined)
    page.value = 1
  } catch (e: any) {
    // 页面级失败：内联错误块 + 重试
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

function onCreate() {
  router.push('/envs/edit')
}

function onEdit(row: Environment) {
  router.push(`/envs/edit/${row.id}`)
}

async function onCopy(row: Environment) {
  try {
    await envApi.copy(row.id)
    ElMessage.success('已复制')
    await load()
    store.loadEnvironments()
  } catch (e: any) {
    ElMessage.error(e.message || '复制失败')
  }
}

async function onRemove(row: Environment) {
  try {
    await ElMessageBox.confirm(
      `确认删除环境「${row.name}」？绑定该环境的用例会被解绑（需重新绑定才能执行），引用该环境的定时任务会一并删除；历史执行记录保留。此操作不可恢复`,
      '删除环境',
      { type: 'warning', confirmButtonText: '删除' },
    )
    await envApi.remove(row.id)
    ElMessage.success('已删除')
    load()
    store.loadEnvironments()
  } catch (e: any) {
    if (e !== 'cancel') ElMessage.error(e.message || '删除失败')
  }
}

watch(() => store.currentProjectId, load)
onMounted(() => {
  load()
  loadUsers()
})
</script>

<style scoped>
/* 生产环境行警示：淡红底覆盖斑马纹（需够 specificity），行首 3px 警示条 */
:deep(.el-table tr.env-prod-row) > td {
  background: var(--app-env-prod-bg) !important;
}
:deep(.el-table tr.env-prod-row) > td:first-child {
  box-shadow: inset 3px 0 0 var(--app-env-prod);
}
/* 页面容器走全局 .page（实底面板 + 纵向 flex 满高），此处不再覆盖背景 */
.table-wrap {
  flex: 1;
  overflow: auto;
  padding: 16px 20px;
}
/* 卡片：实底 + 边框，无阴影 */
.card {
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
}
.pagination-wrap {
  display: flex;
  justify-content: flex-end;
  margin-top: 12px;
}
.drag-handle {
  cursor: grab;
  color: var(--app-text-faint);
}
.drag-handle:active {
  cursor: grabbing;
}
</style>
