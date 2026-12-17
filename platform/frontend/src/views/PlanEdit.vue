<template>
  <div class="page">
    <!-- 顶栏：返回 + 方案名编辑 + 保存/执行 -->
    <div class="page-head">
      <div class="head-left">
        <el-button @click="router.push('/plans')">
          <el-icon><ArrowLeft /></el-icon>返回
        </el-button>
        <span class="page-title">方案编辑</span>
        <el-input v-if="plan" v-model="name" style="width: 260px" placeholder="方案名称" maxlength="200" @input="dirty = true" />
        <el-tag v-if="plan" type="primary" effect="plain">方案 #{{ planId }}</el-tag>
      </div>
      <div class="head-right">
        <el-button :disabled="!dirty" :loading="saving" @click="onSave()">保存 (Ctrl+S)<DrawCheck v-if="justSaved" :size="13" class="save-check" /></el-button>
        <el-button type="success" :loading="running" @click="onExecute">一键执行</el-button>
      </div>
    </div>

    <div v-loading="loading" class="edit-body">
      <div v-if="loadError" class="app-load-error">
        <el-icon><WarningFilled /></el-icon>
        <span>{{ loadError }}</span>
        <el-button size="small" @click="load">重试</el-button>
      </div>

      <template v-else-if="plan">
        <!-- 成员编排：并发与描述收进轻量条，正文只留成员与添加 -->
        <el-card shadow="never" class="member-card">
          <template #header>
            <div class="card-head">
              <div class="head-title">
                <span>方案成员</span>
                <span class="member-count">{{ items.length }} 个</span>
              </div>
              <el-button type="primary" size="small" :icon="Plus" @click="addVisible = true">添加成员</el-button>
            </div>
          </template>

          <!-- 并发 + 描述：一行轻量条，说明文字全部收进 ? 提示 -->
          <div class="meta-strip">
            <span class="strip-label">并发上限</span>
            <el-input-number v-model="concurrency" :min="1" :max="16" size="small" controls-position="right" style="width: 92px" @change="dirty = true" />
            <el-tooltip :content="comboTip" placement="top" popper-class="app-tip">
              <el-icon class="strip-help"><QuestionFilled /></el-icon>
            </el-tooltip>
            <el-input v-model="description" class="strip-desc" placeholder="方案描述（可选）" maxlength="500" @input="dirty = true" />
          </div>

          <!-- 成员编辑：拖拽仅影响记录生成序 -->
          <div v-if="items.length" ref="listRef" class="member-list">
            <div v-for="(m, i) in items" :key="m.case_id + '-' + i" class="member-row">
              <el-tooltip content="拖拽排序" placement="top" popper-class="app-tip">
                <el-icon class="drag-handle"><Rank /></el-icon>
              </el-tooltip>
              <span class="member-order">{{ i + 1 }}</span>
              <el-tag size="small" effect="plain" type="info">{{ projectName(m.project_id) }}</el-tag>
              <span class="member-name" :title="m.case_name">{{ m.case_name || `用例#${m.case_id}` }}</span>
              <el-tag v-if="m.case_missing" size="small" type="danger">用例已删除</el-tag>
              <el-tag v-else-if="!m.env_id" size="small" type="danger">环境未绑定</el-tag>

              <div class="member-right">
                <!-- 数据集多选（不选 = 用例默认绑定集合；选中则整组覆盖）：选项懒加载（按用例隔离归属） -->
                <el-select
                  v-if="!m.case_missing"
                  :model-value="m.dataset_ids ?? []"
                  multiple collapse-tags collapse-tags-tooltip
                  style="width: 260px"
                  size="small"
                  :loading="!dsOptions[m.case_id]"
                  placeholder="用例默认绑定"
                  @visible-change="(v: boolean) => v && loadDsOptions(m)"
                  @change="(v: any) => onPickDatasets(m, v)"
                >
                  <el-option
                    v-for="o in dsOptions[m.case_id] || []"
                    :key="o.id"
                    :label="o.label"
                    :value="o.id"
                    :disabled="o.disabled"
                  />
                </el-select>
                <el-tooltip v-if="m.dataset_missing" content="选中的部分数据集已删除，保存前请重选" placement="top">
                  <el-tag size="small" type="danger">数据集悬空</el-tag>
                </el-tooltip>

                <span class="run-count-box">
                  <span class="run-count-label">×N</span>
                  <el-input-number v-model="m.run_count" :min="1" :max="9999" size="small" style="width: 96px" controls-position="right" @change="dirty = true" />
                </span>
                <el-button link type="danger" size="small" @click="removeItem(i)">移除</el-button>
              </div>
            </div>
          </div>
          <EmptyState v-else :image-size="70" description="暂无成员">
            <el-button type="primary" @click="addVisible = true">添加成员</el-button>
          </EmptyState>
        </el-card>

        <!-- 定时执行：未配置只留一行入口；已配置折叠为摘要行，点「编辑」才展开单行表单 -->
        <el-card shadow="never" class="schedule-card">
          <template #header>
            <div class="card-head">
              <div class="head-title">
                <span>定时执行</span>
                <el-tooltip content="保存后由调度器接管；上轮未结束自动跳过，错过 60s 不补跑" placement="top" popper-class="app-tip">
                  <el-icon class="strip-help"><QuestionFilled /></el-icon>
                </el-tooltip>
              </div>
              <div class="schedule-head-right">
                <template v-if="scheduleConfigured">
                  <span class="schedule-summary">{{ scheduleSummaryText }}</span>
                  <el-tag v-if="plan.next_run_at && scheduleEnabled" size="small" effect="plain" type="info">
                    下次 {{ formatTime(plan.next_run_at) }}
                  </el-tag>
                  <el-tooltip :content="switchTip" placement="top" popper-class="app-tip">
                    <el-switch
                      :model-value="!!plan.schedule_type && scheduleEnabled"
                      :disabled="!plan.schedule_type"
                      size="small"
                      @change="onToggleSchedule"
                    />
                  </el-tooltip>
                  <el-button link type="primary" size="small" @click="scheduleEditing = !scheduleEditing">
                    {{ scheduleEditing ? '收起' : '编辑' }}
                  </el-button>
                  <el-button v-if="plan.schedule_type" link type="danger" size="small" @click="onClearSchedule">清除</el-button>
                </template>
                <el-button v-else link type="primary" size="small" @click="onStartScheduleConfig">＋ 配置定时</el-button>
              </div>
            </div>
          </template>
          <div v-if="scheduleConfigured && scheduleEditing" class="schedule-form">
            <el-radio-group v-model="scheduleType" size="small" @change="onScheduleTouched">
              <el-radio-button value="interval">间隔执行</el-radio-button>
              <el-radio-button value="daily">每日定时</el-radio-button>
            </el-radio-group>
            <template v-if="scheduleType === 'interval'">
              <el-input-number v-model="scheduleMinutes" :min="1" :max="525600" size="small" controls-position="right" style="width: 110px" @change="onScheduleTouched" />
              <span class="strip-label">分钟</span>
            </template>
            <el-time-picker v-else v-model="scheduleDaily" format="HH:mm" value-format="HH:mm" size="small" placeholder="08:30" style="width: 110px" @change="onScheduleTouched" />
          </div>
          <div v-else-if="!scheduleConfigured" class="schedule-empty">未配置 —— 方案仅手动执行</div>
        </el-card>
      </template>
    </div>

    <!-- 添加成员：项目 → 分组勾选 + 搜索，一次可加多个 -->
    <PlanMemberAddDialog
      v-model="addVisible"
      :exclude-case-ids="items.map((m) => m.case_id)"
      :default-project-id="store.currentProjectId"
      @confirm="onAddMembers"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, nextTick, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import Sortable from 'sortablejs'
import { ArrowLeft, Plus, QuestionFilled, Rank, WarningFilled } from '@element-plus/icons-vue'
import { caseApi, datasetApi, planApi, type TestCase } from '@/api'
import { useAppStore } from '@/stores'
import { useTabStore } from '@/stores/tabs'
import { useExecutionRunner } from '@/composables/useExecutionRunner'
import { useTransientFlag } from '@/composables/useTransientFlag'
import DrawCheck from '@/components/DrawCheck.vue'
import { formatTime } from '@/utils/format'
import EmptyState from '@/components/EmptyState.vue'
import PlanMemberAddDialog from '@/components/PlanMemberAddDialog.vue'

const route = useRoute()
const router = useRouter()
const store = useAppStore()
const tabStore = useTabStore()
const runner = useExecutionRunner()

const planId = Number(route.params.id)
const plan = ref<Awaited<ReturnType<typeof planApi.get>> | null>(null)
const loading = ref(false)
const loadError = ref('')
const dirty = ref(false)
const saving = ref(false)
/** 保存成功就地反馈：按钮内对勾按笔画绘制 1.5s（仅手动保存；silent 自动保存不打扰） */
const { active: justSaved, trigger: pulseSaved } = useTransientFlag(1500)
const running = ref(false)

const name = ref('')
const description = ref('')
const concurrency = ref(4)

// 执行说明（tooltip 文案集中在此，界面不再铺文字）
const comboTip = '成员独立并行执行，失败互不影响；并发为提交上限（1=串行）'

// 内嵌定时本地态（保存时随基础字段一并提交；清除走 schedule_off）
const scheduleType = ref<'interval' | 'daily'>('interval')
const scheduleMinutes = ref(30)
const scheduleDaily = ref('08:00')
const scheduleEnabled = ref(true)
// 本次编辑是否动过定时表单：决定保存时是否提交定时四件套
// （未配置的方案不得因普通保存被隐式配上默认 30 分钟定时；清除后不得随保存复活）
const scheduleTouched = ref(false)
// 定时表单展开态：已配置时默认折叠成摘要行，点「编辑」才展开
const scheduleEditing = ref(false)

// 是否处于「已配置（或本次正在配置）」态：未配置时整卡只留一行入口
const scheduleConfigured = computed(() => !!plan.value?.schedule_type || scheduleTouched.value)

// 摘要文案反映本地值（编辑未保存也能实时预览）
const scheduleSummaryText = computed(() => {
  const base = scheduleType.value === 'interval' ? `每 ${scheduleMinutes.value} 分钟` : `每日 ${scheduleDaily.value}`
  return plan.value?.schedule_type && !scheduleEnabled.value ? `已停用 · ${base}` : base
})

const switchTip = computed(() => !plan.value?.schedule_type
  ? '尚未保存定时配置：先编辑并保存，之后可在此开关'
  : scheduleEnabled.value
    ? '停用后调度器跳过本轮（配置保留）· 保存后生效'
    : '开启后由调度器接管定时执行 · 保存后生效')

function onScheduleTouched() {
  scheduleTouched.value = true
  dirty.value = true
}

function onStartScheduleConfig() {
  scheduleTouched.value = true
  scheduleEditing.value = true
  dirty.value = true
}

function onToggleSchedule(v: string | number | boolean) {
  scheduleEnabled.value = !!v
  onScheduleTouched()
}

// 本地成员行（保存时整体替换提交）；env/project 信息由 caseApi.get 补全展示
interface ItemRow {
  case_id: number
  case_name: string
  project_id: number | null
  env_id: number | null
  dataset_ids: number[] | null  // 选中数据集（null = 用例默认绑定集合，整组覆盖语义）
  case_dataset_ids: number[]    // 用例自身绑定集合（dataset_ids 空时实际生效）
  run_count: number
  case_missing: boolean
  dataset_missing: boolean
}
const items = ref<ItemRow[]>([])

// 数据集选项（按成员用例懒加载；单套语义：一个数据集 = 一套完整取值，无行选择）
interface DsOpt { id: number; label: string; disabled?: boolean }
const dsOptions = ref<Record<number, DsOpt[]>>({})
// 已拉全量选项的用例集合：与「详情预置的种子选项」区分——种子存在但不能拦住下拉打开拉全量
const dsLoadedCaseIds = new Set<number>()

function projectName(pid: number | null): string {
  if (pid == null) return '未知项目'
  return store.projects.find(p => p.id === pid)?.name || `项目#${pid}`
}

// ===== 加载 =====
async function load() {
  if (!planId) return
  loading.value = true
  loadError.value = ''
  try {
    plan.value = await planApi.get(planId)
    name.value = plan.value.name
    description.value = plan.value.description || ''
    concurrency.value = plan.value.concurrency
    scheduleType.value = plan.value.schedule_type || 'interval'
    scheduleMinutes.value = plan.value.schedule_interval_minutes || 30
    scheduleDaily.value = plan.value.schedule_daily_time || '08:00'
    scheduleEnabled.value = plan.value.schedule_enabled
    scheduleTouched.value = false
    scheduleEditing.value = false
    // 成员行回填 + caseApi.get 补全 env/project 展示（并行，成员数通常个位数）
    items.value = await Promise.all(plan.value.items.map(async (it) => {
      const base: ItemRow = {
        case_id: it.case_id, case_name: it.case_name || '',
        project_id: null, env_id: null,
        dataset_ids: it.dataset_ids ?? null,
        case_dataset_ids: it.case_dataset_ids ?? [],
        run_count: it.run_count || 1,
        case_missing: !!it.case_missing, dataset_missing: !!it.dataset_missing,
      }
      if (base.case_missing) return base
      try {
        const c = await caseApi.get(it.case_id)
        base.case_name = c.name
        base.project_id = c.project_id
        base.env_id = c.env_id ?? null
        base.case_dataset_ids = c.bound_dataset_ids ?? []
      } catch { /* 用例详情取失败不阻塞编辑（执行预检兜底） */ }
      // 选中数据集选项 label 立即用详情回填：选项是懒加载（下拉打开才拉全量），
      // 未回填时 el-select 值无匹配 option 会直接显示裸 dataset_id（如「103」）
      if (base.dataset_ids?.length && !base.dataset_missing
          && !dsOptions.value[base.case_id]?.length) {
        const names = it.dataset_names || []
        dsOptions.value[base.case_id] = base.dataset_ids.map((id, j) => ({
          id,
          label: (names[j] || `数据集#${id}`) + (base.case_dataset_ids.includes(id) ? '（用例绑定）' : ''),
        }))
      }
      return base
    }))
    dirty.value = false
    nextTick(initSortable)
  } catch (e: any) {
    loadError.value = e?.message || '加载失败'
  } finally {
    loading.value = false
  }
}

// ===== 拖拽排序 =====
const listRef = ref<HTMLElement | null>(null)
let sortable: Sortable | null = null

function initSortable() {
  destroySortable()
  if (!listRef.value) return
  sortable = Sortable.create(listRef.value, {
    handle: '.drag-handle',
    animation: 200,
    ghostClass: 'sortable-ghost',
    onEnd: (evt: any) => {
      const { oldIndex, newIndex } = evt
      if (oldIndex == null || newIndex == null || oldIndex === newIndex) return
      const arr = items.value
      const [moved] = arr.splice(oldIndex, 1)
      arr.splice(newIndex, 0, moved)
      dirty.value = true
    },
  })
}
function destroySortable() {
  if (sortable) { sortable.destroy(); sortable = null }
}

// ===== 添加成员（弹窗多选，confirm 返回选中的用例对象；与 UI 平台同款交互） =====
const addVisible = ref(false)

function onAddMembers(cases: TestCase[]) {
  const exist = new Set(items.value.map((m) => m.case_id))
  const fresh = cases.filter((c) => !exist.has(c.id))
  for (const c of fresh) {
    items.value.push({
      case_id: c.id, case_name: c.name,
      project_id: c.project_id, env_id: c.env_id ?? null,
      dataset_ids: null, case_dataset_ids: c.bound_dataset_ids ?? [], run_count: 1,
      case_missing: false, dataset_missing: false,
    })
  }
  if (fresh.length) {
    dirty.value = true
    ElMessage.success(`已添加 ${fresh.length} 个成员`)
  }
}

function removeItem(i: number) {
  items.value.splice(i, 1)
  dirty.value = true
}

// ===== 数据集选项（同执行面板「换套数据执行」口径：按用例隔离归属） =====
async function loadDsOptions(m: ItemRow) {
  if (dsLoadedCaseIds.has(m.case_id)) return
  try {
    // with_rows：判断「（无数据）」置灰必须有行数据（list 缺省不带 rows）
    const list = await datasetApi.list({ case_id: m.case_id, with_rows: true })
    dsOptions.value[m.case_id] = list.map(ds => ({
      id: ds.id,
      label: ds.rows.length
        ? ds.name + (m.case_dataset_ids.includes(ds.id) ? '（用例绑定）' : '')
        : `${ds.name}（无数据）`,
      disabled: !ds.rows.length,
    }))
    dsLoadedCaseIds.add(m.case_id)
  } catch {
    // 加载失败保留详情预置的种子选项（若有），避免选中值回落成裸 ID；
    // 未成功不记已加载——重开下拉即重试
    if (!dsOptions.value[m.case_id]?.some((o) => o.id >= 0)) {
      dsOptions.value[m.case_id] = [{ id: -1, label: '数据集加载失败', disabled: true }]
    }
  }
}

function onPickDatasets(m: ItemRow, v: number[]) {
  // 多选整组覆盖：清空 = 回归用例默认绑定集合
  m.dataset_ids = v.length ? v : null
  m.dataset_missing = false
  dirty.value = true
}

// ===== 保存（基础 + 定时一并提交，成员整体替换） =====
async function onSave(silent = false) {
  if (!name.value.trim()) return ElMessage.warning('请输入方案名称')
  saving.value = true
  try {
    plan.value = await planApi.update(planId, {
      name: name.value.trim(),
      description: description.value,
      concurrency: concurrency.value,
      // 已配置或本次动过定时才提交四件套：未配置不得隐式配上默认定时，清除后不得随保存复活
      ...(plan.value?.schedule_type || scheduleTouched.value
        ? {
            schedule_type: scheduleType.value,
            schedule_interval_minutes: scheduleType.value === 'interval' ? scheduleMinutes.value : null,
            schedule_daily_time: scheduleType.value === 'daily' ? scheduleDaily.value : null,
            schedule_enabled: scheduleEnabled.value,
          }
        : {}),
    })
    plan.value = await planApi.updateItems(planId, items.value.map((m, i) => ({
      case_id: m.case_id,
      dataset_ids: m.dataset_ids,
      run_count: m.run_count,
      sort_order: i,
    })))
    dirty.value = false
    if (!silent) pulseSaved()
  } catch (e: any) {
    ElMessage.error(e.message || '保存失败')
    throw e
  } finally {
    saving.value = false
  }
}

// 清除定时：schedule_off 显式语义（schedule_type=null 在局部更新里表示「未提供」）
async function onClearSchedule() {
  try {
    plan.value = await planApi.update(planId, { schedule_off: true })
    // 本地表单一并复位，防后续普通保存让定时以默认值复活
    scheduleType.value = 'interval'
    scheduleMinutes.value = 30
    scheduleDaily.value = '08:00'
    scheduleEnabled.value = plan.value.schedule_enabled
    scheduleTouched.value = false
    scheduleEditing.value = false
    ElMessage.success('已清除定时')
  } catch (e: any) {
    ElMessage.error(e.message || '清除失败')
  }
}

// ===== 一键执行：先落盘未保存的编辑，再走统一执行入口 =====
async function onExecute() {
  if (!items.value.length) return ElMessage.warning('请先添加成员用例')
  if (running.value) return
  try {
    if (dirty.value) await onSave(true)
  } catch {
    return // 保存失败已在 onSave 内提示
  }
  running.value = true
  try {
    await runner.runPlanWithFeedback(planId, name.value)
    await load() // 回写 last_run_at/next_run_at
  } catch (e: any) {
    ElMessage.error(e.message || '执行失败')
  } finally {
    running.value = false
  }
}

// ===== 未保存改动防丢失（与其余编辑器对齐） =====
watch(dirty, (v) => tabStore.setDirty(route.path, v ? '方案编辑' : null), { immediate: true })

const onBeforeUnload = (e: BeforeUnloadEvent) => {
  if (dirty.value) {
    e.preventDefault()
    e.returnValue = ''
  }
}
function onKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key === 's') {
    e.preventDefault()
    onSave()
  }
}
onMounted(() => {
  window.addEventListener('beforeunload', onBeforeUnload)
  window.addEventListener('keydown', onKeydown)
})
onUnmounted(() => {
  window.removeEventListener('beforeunload', onBeforeUnload)
  window.removeEventListener('keydown', onKeydown)
})

onMounted(load)
onUnmounted(destroySortable)
</script>

<style scoped>
/* 两段式：外层 chrome 用 --app-bg（覆盖全局 .page 的实底），卡片是带边框的面板 */
.page {
  background: var(--app-bg);
}
/* 保存按钮成功对勾：墨绿主按钮底上成功绿无对比度，随按钮文字色（白）走；
   保存后按钮随 dirty=false 禁用，文字色变化一并继承，始终可读 */
.save-check {
  margin-left: 4px;
  color: inherit;
}
.edit-body {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: var(--sp-3) 20px 20px;
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.member-card,
.schedule-card {
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  box-shadow: none;
}
.member-card :deep(.el-card__header),
.schedule-card :deep(.el-card__header) {
  padding: 10px 16px;
  border-bottom: 1px solid var(--app-border);
}
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
/* 卡头标题：--fs-sm/600（全局卡头已是该口径，这里只兜底字号） */
.head-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text);
}
.member-count {
  font-size: var(--fs-sm);
  font-weight: 400;
  color: var(--app-text-muted);
  font-variant-numeric: tabular-nums;
}
/* 模式/批量策略 + 描述：轻量条承载，说明收进 ? 提示 */
.meta-strip {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: var(--sp-2) var(--sp-3);
  margin-bottom: var(--sp-3);
  background: var(--app-canvas-bg);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
}
.strip-label {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  white-space: nowrap;
}
.strip-help {
  color: var(--app-text-faint);
  font-size: var(--fs-lg);
  cursor: help;
  flex-shrink: 0;
}
.strip-desc {
  flex: 1;
  min-width: 180px;
}
/* 成员列表 */
.member-list {
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  max-height: 420px;
  overflow-y: auto;
}
/* 成员行：34px 定高 + 发丝线 */
.member-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 34px;
  padding: 6px 12px;
  border-bottom: 1px solid var(--app-border);
  background: var(--app-card);
  transition: background 0.15s var(--app-ease);
}
.member-row:hover {
  background: var(--app-hover);
}
.member-row:last-child {
  border-bottom: none;
}
.drag-handle {
  cursor: grab;
  color: var(--app-text-muted);
  font-size: var(--fs-lg);
  flex-shrink: 0;
}
.drag-handle:active {
  cursor: grabbing;
}
.sortable-ghost {
  opacity: 0.4;
  background: var(--app-active) !important;
}
.member-order {
  width: 20px;
  height: 20px;
  line-height: 20px;
  border-radius: 50%;
  background: var(--app-hover);
  text-align: center;
  font-size: var(--fs-2xs);
  color: var(--app-text-muted);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
.member-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-base);
}
.member-right {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-shrink: 0;
}
.run-count-box {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.run-count-label {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
}
/* 定时卡：未配置一行入口；已配置摘要行 + 按需展开的编辑行 */
.schedule-head-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.schedule-summary {
  font-size: var(--fs-base);
  color: var(--app-text);
  font-variant-numeric: tabular-nums;
}
.schedule-form {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.schedule-empty {
  font-size: var(--fs-sm);
  color: var(--app-text-faint);
}
@media (prefers-reduced-motion: reduce) {
  .member-row {
    transition: none;
  }
}
</style>
