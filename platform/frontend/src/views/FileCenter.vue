<template>
  <div class="file-center">
    <!-- 顶部工具栏（与接口/用例页同构：标题+主操作在左，搜索/计数在右） -->
    <div class="page-head">
      <div class="head-left">
        <span class="page-title">文件中心</span>
        <el-upload
          :show-file-list="false"
          :before-upload="handleUpload"
          :http-request="() => {}"
          multiple
        >
          <el-button type="primary" :icon="Upload" :loading="pendingUploads > 0"
            :title="`单个文件不超过 ${MAX_UPLOAD_MB}MB；网页、SVG 文件不能上传`">
            {{ pendingUploads > 0 ? `上传中（${pendingUploads}）` : '上传文件' }}
          </el-button>
        </el-upload>
        <el-button type="danger" plain @click="openBatchDelete">批量删除</el-button>
      </div>
      <div class="head-right">
        <el-input
          v-model="filter.keyword"
          placeholder="搜索文件名"
          clearable
          style="width: 220px"
          @input="onKeywordInput"
          @clear="onKeywordInput"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <!-- 显示当前过滤结果数（全量计数只在左侧树），避免「筛后 5 行却写共 120 个」的误导 -->
        <span class="muted">共 {{ files.length }} 个文件</span>
      </div>
    </div>

    <!-- 左侧：分类导航树（单选互斥，文件夹隐喻） -->
    <div class="file-body">
      <div class="file-sidebar">
        <div class="sidebar-section">
          <div class="sidebar-header">
            <span class="sidebar-title">分类</span>
            <el-button link type="primary" size="small" @click="openCategoryDialog(null)">
              <el-icon><Plus /></el-icon>
            </el-button>
          </div>
          <!-- 固定导航项：全部文件 / 未分类（树顶常驻，与分类同级单选） -->
          <div class="quick-filter" :class="{ active: filter.category_id === undefined }" @click="setCategoryFilter(undefined)">
            <el-icon><Files /></el-icon>
            <span>全部文件</span>
            <span class="count">{{ totalFiles }}</span>
          </div>
          <div class="quick-filter" :class="{ active: filter.category_id === 0 }" @click="setCategoryFilter(0)">
            <el-icon><FolderOpened /></el-icon>
            <span>未分类</span>
            <span class="count">{{ uncategorizedCount }}</span>
          </div>
          <el-tree
            :data="categoryTree"
            node-key="id"
            :props="{ label: 'label', children: 'children' }"
            :expand-on-click-node="false"
            :current-node-key="filter.category_id === null ? -1 : filter.category_id"
            @node-click="onCategoryClick"
            empty-text="暂无分类"
          >
            <template #default="{ node, data }">
              <span class="tree-node">
                <span class="tree-node-label">{{ node.label }}</span>
                <span class="tree-node-count">{{ countFilesInCategory(data.id) }}</span>
                <span class="tree-node-actions">
                  <el-icon @click.stop="openCategoryDialog(data)"><Edit /></el-icon>
                  <el-icon @click.stop="confirmDeleteCategory(data)"><Delete /></el-icon>
                </span>
              </span>
            </template>
          </el-tree>
        </div>
      </div>

      <!-- 右侧：文件列表（支持拖拽文件到此处上传） -->
      <div
        class="file-main"
        :class="{ 'drag-active': dragOver }"
        @dragover.prevent="dragOver = true"
        @dragleave="onDragLeave"
        @drop.prevent="onDrop"
      >
        <div v-if="dragOver" class="drop-overlay">
          <el-icon :size="40"><Upload /></el-icon>
          <span>松开鼠标，上传到{{ filter.category_id ? '当前分类' : '文件中心' }}</span>
        </div>
        <div v-if="loadError" class="app-load-error">
          <el-icon><WarningFilled /></el-icon>
          <span>{{ loadError }}</span>
          <el-button size="small" @click="loadFiles">重试</el-button>
        </div>
        <el-table v-else v-loading="loading" :data="pagedFiles" stripe size="small" row-key="id" @sort-change="onSortChange">
          <template #empty>
            <EmptyState description="暂无文件" :image-size="80">
              <span class="empty-hint">点击左上角「上传文件」，或直接把文件拖到这里</span>
            </EmptyState>
          </template>
          <el-table-column prop="id" label="ID" width="70" sortable="custom" />
          <el-table-column prop="name" label="文件名" min-width="220" show-overflow-tooltip sortable="custom">
            <template #default="{ row }">
              <el-icon class="file-icon" :style="{ color: fileIconColor(row.content_type) }">
                <component :is="fileIcon(row.content_type)" />
              </el-icon>
              <span>{{ row.name }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="size" label="大小" width="100" sortable="custom">
            <template #default="{ row }">{{ formatSize(row.size) }}</template>
          </el-table-column>
          <el-table-column label="类型" width="140" show-overflow-tooltip>
            <template #default="{ row }">{{ formatContentType(row.content_type) }}</template>
          </el-table-column>
          <el-table-column prop="created_by_name" label="上传人" width="100" />
          <el-table-column prop="created_at" label="上传时间" width="120" sortable="custom">
            <template #default="{ row }">
              <el-tooltip :content="formatTime(row.created_at)" placement="top" popper-class="app-tip">
                <span>{{ formatRelativeTime(row.created_at) }}</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="160" fixed="right">
            <template #default="{ row }">
              <el-tooltip v-if="isPreviewable(row.content_type)" content="预览" placement="top">
                <el-button link type="primary" size="small" :icon="View" aria-label="预览" @click="previewFile(row)" />
              </el-tooltip>
              <el-tooltip content="下载" placement="top">
                <el-button link type="primary" size="small" :icon="Download" @click="downloadFile(row)" />
              </el-tooltip>
              <el-tooltip content="编辑" placement="top">
                <el-button link type="primary" size="small" :icon="EditPen" @click="openRenameDialog(row)" />
              </el-tooltip>
              <el-tooltip content="删除" placement="top">
                <el-button link type="danger" size="small" :icon="Delete" @click="confirmDeleteFile(row)" />
              </el-tooltip>
            </template>
          </el-table-column>
        </el-table>
        <div v-if="files.length" class="pagination-wrap">
          <el-pagination
            v-model:current-page="page"
            v-model:page-size="pageSize"
            :total="files.length"
            :page-sizes="[10, 20, 50, 100]"
            layout="total, sizes, prev, pager, next"
            small
            background
          />
        </div>
      </div>
    </div>

    <!-- 预览弹窗 -->
    <el-dialog v-model="previewVisible" :title="previewFileObj?.name" width="80%" align-center destroy-on-close @close="closePreview">
      <div class="preview-container" v-loading="previewLoading">
        <img v-if="previewType === 'image' && previewUrl" :src="previewUrl" width="800" height="600" class="preview-img" :alt="previewFileObj?.name || '文件预览'" />
        <iframe v-else-if="previewType === 'pdf' && previewUrl" :src="previewUrl" class="preview-iframe"></iframe>
      </div>
    </el-dialog>

    <!-- 重命名/改分类 弹窗 -->
    <el-dialog v-model="renameVisible" title="编辑文件" width="420px" align-center :close-on-click-modal="false">
      <el-form v-if="editingFile" ref="renameFormRef" :model="editingFile" :rules="nameRules" label-width="80px">
        <el-form-item label="文件名" prop="name">
          <el-input v-model="editingFile.name" />
        </el-form-item>
        <el-form-item label="分类">
          <el-tree-select
            v-model="editingFile.category_id"
            :data="categoryTreeForSelect"
            :props="{ label: 'label', children: 'children', value: 'id' }"
            check-strictly
            clearable
            placeholder="未分类"
            style="width: 100%"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="renameVisible = false">取消</el-button>
        <el-button type="primary" :loading="renameSaving" @click="saveRename">保存</el-button>
      </template>
    </el-dialog>

    <!-- 分类编辑弹窗 -->
    <el-dialog v-model="categoryDialog.visible" :title="categoryDialog.editing ? '编辑分类' : '新建分类'" width="420px" align-center :close-on-click-modal="false">
      <el-form ref="categoryFormRef" :model="categoryDialog" :rules="nameRules" label-width="80px">
        <el-form-item label="名称" prop="name">
          <el-input v-model="categoryDialog.name" placeholder="如 身份证/合同/发票" />
        </el-form-item>
        <el-form-item label="父分类">
          <el-tree-select
            v-model="categoryDialog.parent_id"
            :data="categoryTreeForSelect"
            :props="{ label: 'label', children: 'children', value: 'id' }"
            check-strictly
            clearable
            placeholder="顶层分类"
            style="width: 100%"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="categoryDialog.visible = false">取消</el-button>
        <el-button type="primary" :loading="categorySaving" @click="saveCategory">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量删除弹窗：多条件组合 → 预览命中 → 确认删除（引用计数安全，与 UI 平台同款） -->
    <el-dialog v-model="batchDel.visible" title="批量删除" width="620px" align-center :close-on-click-modal="false">
      <div class="batch-del-tip">
        条件为「与」组合且至少一项；建议先「预览匹配」再删。有副本的文件每执行一次删一份副本
      </div>
      <el-form label-width="90px">
        <el-form-item label="文件 ID">
          <el-input v-model="batchDel.idsText" placeholder="多个用逗号或换行分隔，如 12, 35, 88" />
        </el-form-item>
        <el-form-item label="名称包含">
          <el-input v-model="batchDel.name" placeholder="如 报告截图（文件名前缀/关键字）" clearable />
        </el-form-item>
        <el-form-item label="类型">
          <el-select v-model="batchDel.typePrefix" clearable placeholder="全部类型" style="width: 100%">
            <el-option label="图片（image/*）" value="image/" />
            <el-option label="PDF（application/pdf）" value="application/pdf" />
            <el-option label="文本（text/）" value="text/" />
            <el-option label="视频（video/）" value="video/" />
          </el-select>
        </el-form-item>
        <el-form-item label="分类">
          <el-tree-select
            v-model="batchDel.categoryId"
            :data="categoryTreeForSelect"
            :props="{ label: 'label', children: 'children', value: 'id' }"
            check-strictly clearable placeholder="全部分类" style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="上传人">
          <el-select v-model="batchDel.userId" clearable filterable placeholder="全部上传人" style="width: 100%">
            <el-option v-for="u in batchDel.users" :key="u.id" :label="u.name" :value="u.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="上传时间">
          <el-date-picker
            v-model="batchDel.timeRange"
            type="datetimerange"
            range-separator="至"
            start-placeholder="开始时间"
            end-placeholder="结束时间"
            value-format="YYYY-MM-DDTHH:mm:ss"
            style="width: 100%"
          />
        </el-form-item>
      </el-form>

      <!-- 预览结果 -->
      <div v-if="batchDel.preview !== null" class="batch-del-preview">
        <template v-if="batchDel.preview.count > 0">
          <div class="batch-del-count">匹配 <b>{{ batchDel.preview.count }}</b> 个文件，前 {{ batchDel.preview.sample.length }} 条：</div>
          <ul class="batch-del-sample">
            <li v-for="s in batchDel.preview.sample" :key="s.id">
              <code>#{{ s.id }}</code> {{ s.name }} · {{ s.content_type }}<span v-if="s.ref_count > 1">（副本×{{ s.ref_count }}）</span>
            </li>
          </ul>
        </template>
        <div v-else class="batch-del-count">没有匹配的文件</div>
      </div>

      <template #footer>
        <el-button @click="batchDel.visible = false">取消</el-button>
        <el-button :loading="batchDel.loading" @click="previewBatchDelete">预览匹配</el-button>
        <el-button type="danger" :disabled="!batchDel.preview || batchDel.preview.count === 0"
                   :loading="batchDel.loading" @click="confirmBatchDelete">
          确认删除{{ batchDel.preview ? `（${batchDel.preview.count} 个）` : '' }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, watch, onMounted, nextTick } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import {
  Plus, Edit, Delete, Files, FolderOpened, Search, Upload,
  Picture, Document, VideoPlay, Files as FilesIcon, WarningFilled,
  EditPen, View, Download,
} from '@element-plus/icons-vue'
import { useAppStore } from '@/stores'
import { buildGroupTree, collectDescendantIds, type GroupTreeNode } from '@/composables/useGroupTree'
import { fileApi, fileCategoryApi, userApi, type TestFile, type FileCategory, type SimpleUser } from '@/api'
import { debounce } from '@/utils/ui'
import { formatTime, formatRelativeTime } from '@/utils/format'
import { useClientSort } from '@/composables/useClientSort'
import EmptyState from '@/components/EmptyState.vue'

const store = useAppStore()
const projectId = computed(() => store.currentProjectId)

// ===== 文件列表 =====
const files = ref<TestFile[]>([])
// 全量文件列表（不带过滤条件），用于侧边栏各分类计数
const allFiles = ref<TestFile[]>([])
const loading = ref(false)
const loadError = ref('')
const filter = ref<{ category_id?: number | null; keyword?: string }>({})
const page = ref(1)
const pageSize = ref(10)
// 表头排序（sortable="custom"）：先排全量再分页切片，避免只排当前页的假象
const { onSortChange, sorted: sortedFiles } = useClientSort(files, {
  id: f => f.id,
  name: f => f.name,
  size: f => f.size,
  created_at: f => f.created_at ?? '',
}, () => { page.value = 1 })
const pagedFiles = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return sortedFiles.value.slice(start, start + pageSize.value)
})

const totalFiles = computed(() => allFiles.value.length)
const uncategorizedCount = computed(() => allFiles.value.filter(f => f.category_id == null).length)

/** 统计分类下文件数量（含所有子分类，子孙 ID 收集复用公共 collectDescendantIds） */
function countFilesInCategory(catId: number): number {
  const ids = [catId, ...collectDescendantIds(categoryTree.value, catId)]
  return allFiles.value.filter(f => f.category_id != null && ids.includes(f.category_id)).length
}

async function loadFiles() {
  if (!projectId.value) return
  loading.value = true
  loadError.value = ''
  try {
    const params = {
      category_id: filter.value.category_id,
      keyword: filter.value.keyword,
    }
    files.value = await fileApi.list(projectId.value, params)
    // 同时加载全量文件用于侧边栏计数（仅在无 keyword 过滤时复用 files 避免重复请求）
    const hasFilter = params.keyword
    if (!hasFilter && params.category_id === undefined) {
      allFiles.value = files.value
    } else {
      allFiles.value = await fileApi.list(projectId.value, {})
    }
  } catch (e: any) {
    // 页面级加载失败：内联错误块 + 重试（与其余列表页统一，不用一闪而过的 toast）
    loadError.value = e.message || '加载文件失败'
  } finally {
    loading.value = false
  }
}

// 搜索输入：300ms 防抖统一搜索范式（与 DictManage 一致，替代原「回车才触发」）
const onKeywordInput = debounce(() => {
  page.value = 1
  loadFiles()
}, 300)

// ===== 分类树（树构建/子孙计数复用 useGroupTree 公共纯函数，消除第 4 份平行实现） =====
const categories = ref<FileCategory[]>([])
const categoryTree = computed(() => buildGroupTree(categories.value))

const categoryTreeForSelect = categoryTree

async function loadCategories() {
  if (!projectId.value) return
  categories.value = await fileCategoryApi.list(projectId.value)
}

function onCategoryClick(data: any) {
  setCategoryFilter(data.id)
}

// 分类切换（含「全部/未分类」固定项）：回第 1 页再加载
function setCategoryFilter(categoryId: number | undefined) {
  filter.value.category_id = categoryId
  page.value = 1
  loadFiles()
}

const categoryDialog = ref<{ visible: boolean; editing: GroupTreeNode | null; name: string; parent_id: number | null }>({
  visible: false, editing: null, name: '', parent_id: null,
})
// 字段级校验（el-form rules）：错误定位到输入框，替代提交时 if 判空 + toast
const renameFormRef = ref<FormInstance>()
const categoryFormRef = ref<FormInstance>()
const nameRules: FormRules = {
  name: [{ required: true, whitespace: true, message: '请输入名称', trigger: 'blur' }],
}
const renameSaving = ref(false)
const categorySaving = ref(false)

function openCategoryDialog(cat: GroupTreeNode | null) {
  categoryDialog.value.editing = cat
  categoryDialog.value.name = cat?.name || ''
  categoryDialog.value.parent_id = cat?.parent_id ?? null
  categoryDialog.value.visible = true
  nextTick(() => categoryFormRef.value?.clearValidate())
}

async function saveCategory() {
  if (!categoryFormRef.value) return
  await categoryFormRef.value.validate(async (valid) => {
    if (!valid) return
    categorySaving.value = true
    try {
      if (categoryDialog.value.editing) {
        await fileCategoryApi.update(categoryDialog.value.editing.id, {
          name: categoryDialog.value.name,
          parent_id: categoryDialog.value.parent_id,
        })
        ElMessage.success('已保存')
      } else {
        await fileCategoryApi.create({
          project_id: projectId.value!,
          name: categoryDialog.value.name,
          parent_id: categoryDialog.value.parent_id,
        })
        ElMessage.success('已创建')
      }
      categoryDialog.value.visible = false
      await loadCategories()
    } catch (e: any) {
      ElMessage.error(e.message || '保存失败')
    } finally {
      categorySaving.value = false
    }
  })
}

async function confirmDeleteCategory(cat: GroupTreeNode) {
  try {
    await ElMessageBox.confirm(
      `确认删除分类「${cat.name}」？它的子分类会一并删除；分类里（含子分类）还有文件时不会删除`,
      '删除分类',
      { type: 'warning', confirmButtonText: '删除' },
    )
    await fileCategoryApi.remove(cat.id)
    ElMessage.success('已删除')
    if (filter.value.category_id === cat.id) filter.value.category_id = undefined
    await loadCategories()
    await loadFiles()
  } catch (e: any) {
    if (e !== 'cancel') ElMessage.error(e.message || '删除失败')
  }
}

// ===== 上传（多文件 + 拖拽 + 前端预校验；上限与后端 MAX_UPLOAD_SIZE_MB 默认值对齐） =====
const MAX_UPLOAD_MB = 50
const pendingUploads = ref(0)
const dragOver = ref(false)

// el-upload 多选时 before-upload 逐个触发：统一走 uploadOne，计数归零后刷新列表
function handleUpload(file: File) {
  void uploadOne(file)
  return false // 阻止 el-upload 默认上传
}

async function uploadOne(file: File) {
  // 计数含校验不通过的文件：统一在 finally 递减，避免多入口计数错位
  pendingUploads.value++
  try {
    if (!projectId.value) {
      ElMessage.warning('请先选择项目')
      return
    }
    // 前端预校验：空文件 / 超限直接跳过，不发起请求（后端同样校验兜底）
    if (file.size === 0) {
      ElMessage.warning(`「${file.name}」是空文件，已跳过`)
      return
    }
    if (file.size > MAX_UPLOAD_MB * 1024 * 1024) {
      ElMessage.error(`「${file.name}」超过 ${MAX_UPLOAD_MB}MB 上限，已跳过`)
      return
    }
    await fileApi.upload(file, projectId.value, filter.value.category_id ?? null)
    ElMessage.success(`${file.name} 上传成功`)
  } catch (e: any) {
    ElMessage.error(e.message || `「${file.name}」上传失败`)
  } finally {
    pendingUploads.value--
    if (pendingUploads.value === 0) await loadFiles()
  }
}

// 拖拽上传：拖入文件区（file-main）即上传，落点在当前分类
function onDrop(e: DragEvent) {
  dragOver.value = false
  const dropped = e.dataTransfer?.files
  if (!dropped?.length) return
  Array.from(dropped).forEach(f => void uploadOne(f))
}

// dragleave 在经过子元素时也会触发：仅当真正离开容器时才取消高亮
function onDragLeave(e: DragEvent) {
  const target = e.currentTarget as Node | null
  if (!target?.contains(e.relatedTarget as Node | null)) dragOver.value = false
}

// ===== 预览/下载 =====
const previewVisible = ref(false)
const previewLoading = ref(false)
const previewFileObj = ref<TestFile | null>(null)
const previewUrl = ref<string>('')
const previewType = ref<'image' | 'pdf' | ''>('')

// 与后端 services/file_helpers.py 的预览口径一致：位图图片和 PDF。SVG 是 XML 文档，内嵌脚本能同源执行，不预览
const IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/bmp']

function isPreviewable(contentType: string): boolean {
  return IMAGE_TYPES.includes(contentType) || contentType === 'application/pdf'
}

async function previewFile(file: TestFile) {
  if (!isPreviewable(file.content_type)) {
    ElMessage.warning('该类型不支持预览')
    return
  }
  previewFileObj.value = file
  previewVisible.value = true
  previewLoading.value = true
  try {
    const { url } = await fileApi.fetchBlob(file.id, true)
    previewUrl.value = url
    previewType.value = IMAGE_TYPES.includes(file.content_type) ? 'image' : 'pdf'
  } catch (e: any) {
    ElMessage.error(e.message || '预览失败')
    previewVisible.value = false
  } finally {
    previewLoading.value = false
  }
}

function closePreview() {
  if (previewUrl.value) {
    URL.revokeObjectURL(previewUrl.value)
    previewUrl.value = ''
  }
  previewType.value = ''
  previewFileObj.value = null
}

async function downloadFile(file: TestFile) {
  try {
    const { url } = await fileApi.fetchBlob(file.id, false)
    const a = document.createElement('a')
    a.href = url
    a.download = file.name
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (e: any) {
    ElMessage.error(e.message || '下载失败')
  }
}

// ===== 重命名/编辑 =====
const renameVisible = ref(false)
const editingFile = ref<TestFile | null>(null)

function openRenameDialog(file: TestFile) {
  editingFile.value = { ...file }
  renameVisible.value = true
  nextTick(() => renameFormRef.value?.clearValidate())
}

async function saveRename() {
  if (!editingFile.value || !renameFormRef.value) return
  await renameFormRef.value.validate(async (valid) => {
    if (!valid) return
    renameSaving.value = true
    try {
      await fileApi.update(editingFile.value!.id, {
        name: editingFile.value!.name.trim(),
        category_id: editingFile.value!.category_id ?? null,
      })
      ElMessage.success('已保存')
      renameVisible.value = false
      await loadFiles()
    } catch (e: any) {
      ElMessage.error(e.message || '保存失败')
    } finally {
      renameSaving.value = false
    }
  })
}

async function confirmDeleteFile(file: TestFile) {
  try {
    // ref_count 是同一份内容重复上传的计数：删除删的是一份，副本删完文件才从列表里消失。
    // 最后一份删掉时，别的项目还在用同一份内容的话服务器上的文件会保留——确认框里先说清
    const consequence = (file.ref_count ?? 1) > 1
      ? `这份内容上传过 ${file.ref_count} 次，每删一次去掉一份；副本全部删完，文件才会从列表里消失`
      : '文件将从列表里删除；没有别的项目使用同一份内容时，服务器上的文件一并删除'
    await ElMessageBox.confirm(
      `确认删除「${file.name}」？${consequence}，此操作不可恢复`,
      '删除文件',
      { type: 'warning', confirmButtonText: '删除' },
    )
    const res = await fileApi.remove(file.id)
    ElMessage.success(res.message || '已删除')
    await loadFiles()
  } catch (e: any) {
    if (e !== 'cancel') ElMessage.error(e.message || '删除失败')
  }
}

// ===== 批量删除：多条件组合 → 预览命中 → 确认（与单删同一引用计数语义，与 UI 平台同款） =====
const batchDel = reactive({
  visible: false,
  loading: false,
  idsText: '',
  name: '',
  typePrefix: '',
  categoryId: null as number | null,
  userId: null as number | null,
  timeRange: null as [string, string] | null,
  users: [] as SimpleUser[],
  preview: null as { count: number; sample: { id: number; name: string; content_type: string; created_at: string; ref_count: number }[] } | null,
})

async function openBatchDelete() {
  if (!projectId.value) return ElMessage.warning('请先选择项目')
  // 重置条件与预览结果（上次会话不带入）
  Object.assign(batchDel, {
    idsText: '', name: '', typePrefix: '', categoryId: null,
    userId: null, timeRange: null, preview: null,
  })
  batchDel.visible = true
  // 上传人下拉：懒加载一次，失败不阻断（仍可按其他条件删除）
  if (!batchDel.users.length) {
    try {
      batchDel.users = await userApi.simple()
    } catch { /* ignore */ }
  }
}

/** 组装请求体：空值归一为 null；ID 列表支持逗号/中文逗号/换行分隔 */
function buildBatchDeletePayload(dryRun: boolean) {
  const ids = batchDel.idsText
    .split(/[,，\n]/).map(s => s.trim()).filter(Boolean)
    .map(Number).filter(n => Number.isInteger(n) && n > 0)
  return {
    project_id: projectId.value!,
    ids: ids.length ? ids : null,
    category_id: batchDel.categoryId ?? null,
    name_contains: batchDel.name.trim() || null,
    content_type_prefix: batchDel.typePrefix || null,
    created_by: batchDel.userId ?? null,
    created_after: batchDel.timeRange?.[0] ?? null,
    created_before: batchDel.timeRange?.[1] ?? null,
    dry_run: dryRun,
  }
}

/** 是否至少一个有效条件（与后端 400 校验对齐，前端先拦一道） */
function hasBatchCondition(payload: ReturnType<typeof buildBatchDeletePayload>): boolean {
  return Boolean(payload.ids || payload.category_id || payload.name_contains
    || payload.content_type_prefix || payload.created_by
    || payload.created_after || payload.created_before)
}

async function previewBatchDelete() {
  const payload = buildBatchDeletePayload(true)
  if (!hasBatchCondition(payload)) return ElMessage.warning('请至少填写一个删除条件')
  batchDel.loading = true
  try {
    const res = await fileApi.batchDelete(payload)
    batchDel.preview = { count: res.count ?? 0, sample: res.sample ?? [] }
  } catch (e: any) {
    ElMessage.error(e.message || '预览失败')
  } finally {
    batchDel.loading = false
  }
}

async function confirmBatchDelete() {
  const count = batchDel.preview?.count ?? 0
  if (!count) return
  try {
    await ElMessageBox.confirm(
      `确认删除匹配的 ${count} 个文件？有副本的每次删一份，副本删完才会从列表里消失；没有副本的直接删除，此操作不可恢复`,
      '批量删除',
      { type: 'warning', confirmButtonText: '删除' },
    )
  } catch { return }
  batchDel.loading = true
  try {
    const res = await fileApi.batchDelete(buildBatchDeletePayload(false))
    const left = res.decremented ? `，${res.decremented} 个还有副本（再执行一次可继续删除）` : ''
    ElMessage.success(`已删除 ${res.deleted ?? 0} 个文件${left}`)
    batchDel.visible = false
    await loadFiles()
  } catch (e: any) {
    ElMessage.error(e.message || '删除失败')
  } finally {
    batchDel.loading = false
  }
}

// ===== 工具函数 =====
function formatSize(bytes: number): string {
  if (!bytes) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

// 简化过长的 MIME 类型显示：如 application/vnd.openxmlformats-officedocument.spreadsheetml.sheet → xlsx
function formatContentType(ct: string): string {
  if (!ct) return '未知'
  const SHORT: Record<string, string> = {
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'pptx',
    'application/vnd.ms-excel': 'xls',
    'application/msword': 'doc',
    'application/vnd.ms-powerpoint': 'ppt',
    'application/vnd.rar': 'rar',
    'application/x-rar-compressed': 'rar',
    'application/x-7z-compressed': '7z',
    'application/gzip': 'gz',
    'application/x-tar': 'tar',
    'application/zip': 'zip',
    'text/plain': 'txt',
    'text/csv': 'csv',
    'text/html': 'html',
    'text/xml': 'xml',
    'application/json': 'json',
    'application/xml': 'xml',
    'application/octet-stream': 'bin',
  }
  if (SHORT[ct]) return SHORT[ct]
  // 截断过长的类型字符串
  if (ct.length > 18) return ct.slice(0, 16) + '...'
  return ct
}

function fileIcon(contentType: string) {
  if (contentType.startsWith('image/')) return Picture
  if (contentType === 'application/pdf') return Document
  if (contentType.startsWith('video/')) return VideoPlay
  return FilesIcon
}

function fileIconColor(contentType: string): string {
  if (contentType.startsWith('image/')) return 'var(--app-success)'
  if (contentType === 'application/pdf') return 'var(--app-danger)'
  if (contentType.startsWith('video/')) return 'var(--app-warn-text)'
  return 'var(--app-text-muted)'
}

// ===== 监听项目变化 =====
watch(projectId, () => {
  filter.value = {}
  loadFiles()
  loadCategories()
})

onMounted(() => {
  loadFiles()
  loadCategories()
})
</script>

<style scoped>
.file-center {
  display: flex;
  flex-direction: column;
  gap: 12px;
  height: 100%;
  min-height: 0;
}
/* 左树右列表主体区（与接口/用例页 group-layout 同构） */
.file-body {
  flex: 1;
  min-height: 0;
  display: flex;
  gap: 16px;
}
/* 侧栏：与全局 .group-side 同宽（224px）、同口径（实底 + 边框，无阴影） */
.file-sidebar {
  width: 224px;
  flex-shrink: 0;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  padding: 12px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.sidebar-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.sidebar-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.sidebar-title {
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--app-text-muted);
}
.tree-node {
  flex: 1;
  display: flex;
  align-items: center;
  gap: 6px;
  padding-right: 8px;
}
.tree-node-label {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tree-node-count {
  font-size: var(--fs-xs);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--app-text-muted);
  background: var(--app-chip-bg);
  border-radius: var(--app-radius-sm);
  padding: 0 6px;
  min-width: 18px;
  text-align: center;
  flex-shrink: 0;
}
.tree-node-actions {
  display: none;
  gap: 4px;
}
.tree-node:hover .tree-node-actions {
  display: inline-flex;
}
.tree-node-actions .el-icon {
  font-size: var(--fs-sm);
  cursor: pointer;
  color: var(--app-text-muted);
}
.tree-node-actions .el-icon:hover {
  color: var(--app-primary);
}
/* 快捷筛选行：与全局 .side-node 同口径（圆角、hover、active 加粗） */
.quick-filter {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  border-radius: var(--app-radius-sm);
  cursor: pointer;
  font-size: var(--fs-base);
  color: var(--app-text);
  transition: background-color 0.15s var(--app-ease);
}
.quick-filter:hover {
  background: var(--app-hover);
}
.quick-filter.active {
  background: var(--app-active);
  color: var(--app-primary);
  font-weight: 600;
}
.quick-filter .count {
  margin-left: auto;
  font-size: var(--fs-xs);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--app-text-faint);
}

/* 主列表：实底 + 边框，无阴影 */
.file-main {
  position: relative;
  flex: 1;
  min-width: 0;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow: auto;
}
/* 拖拽上传反馈：虚线高亮 + 居中遮罩提示 */
.file-main.drag-active {
  outline: 2px dashed var(--app-primary);
  outline-offset: -6px;
}
.drop-overlay {
  position: absolute;
  inset: 0;
  z-index: 5;
  display: flex;
  flex-direction: column;
  justify-content: center;
  align-items: center;
  gap: 10px;
  border-radius: var(--app-radius);
  background: var(--app-active);
  color: var(--app-primary);
  font-size: var(--fs-md);
  pointer-events: none;
}
.empty-hint {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
}
.pagination-wrap {
  display: flex;
  justify-content: flex-end;
}
.muted {
  color: var(--app-text-muted);
  font-size: var(--fs-base);
}
.file-icon {
  margin-right: 6px;
  vertical-align: middle;
}

.preview-container {
  display: flex;
  justify-content: center;
  align-items: center;
  min-height: 400px;
}
.preview-img {
  max-width: 100%;
  max-height: 70vh;
  object-fit: contain;
}
.preview-iframe {
  width: 100%;
  height: 70vh;
  border: none;
}
/* 批量删除弹窗：条件提示 + 预览结果 */
.batch-del-tip {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  background: var(--app-chip-bg);
  border-radius: var(--app-radius-sm);
  padding: 8px 10px;
  margin-bottom: 12px;
  line-height: var(--lh-md);
}
.batch-del-preview {
  margin-top: 12px;
  border-top: 1px solid var(--app-border);
  padding-top: 10px;
}
.batch-del-count {
  font-size: var(--fs-base);
  color: var(--app-text);
}
.batch-del-count b {
  color: var(--app-danger);
  font-variant-numeric: tabular-nums;
}
.batch-del-sample {
  margin: 8px 0 0;
  padding-left: 18px;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  line-height: var(--lh-lg);
}
.batch-del-sample code {
  color: var(--app-primary);
  margin-right: 2px;
}
@media (prefers-reduced-motion: reduce) {
  .quick-filter {
    transition: none;
  }
}
</style>
