<template>
  <div class="api-edit">
    <!-- 顶部工具栏 -->
    <div class="edit-header">
      <el-button @click="onBack">
        <el-icon><ArrowLeft /></el-icon>返回
      </el-button>
      <span class="edit-title">{{ isEdit ? '编辑接口' : '新建接口' }}</span>
      <div class="header-right">
        <span v-if="dirty" class="dirty-tip">有未保存改动</span>
        <el-button v-if="isEdit" :disabled="loading" @click="showImportFieldsDialog = true">导入覆盖字段</el-button>
        <el-button v-if="isEdit" type="success" :loading="debugging" :disabled="loading" @click="openDebug">调试</el-button>
        <el-button type="primary" :loading="saving" :disabled="loading" @click="onSave">保存</el-button>
      </div>
    </div>

    <!-- 调试弹窗 -->
    <el-dialog v-model="debugVisible" title="接口调试" width="min(780px, 92vw)" align-center :close-on-click-modal="false">
      <div class="debug-bar">
        <el-select v-model="debugEnvId" placeholder="选择环境" style="width: 200px" :disabled="debugging">
          <el-option v-for="e in store.environments" :key="e.id" :label="e.name" :value="e.id" />
        </el-select>
        <el-button type="success" :loading="debugging" :disabled="!debugEnvId" @click="onDebug">
          发送请求
        </el-button>
        <span v-if="debugResult" class="debug-meta">
          <el-tag :type="debugResult.ok ? 'success' : 'danger'" size="small" effect="plain" round>
            {{ debugResult.ok ? '成功' : '失败' }}
          </el-tag>
          <el-tag v-if="debugResult.response_status" size="small" type="info" effect="plain" round>
            HTTP {{ debugResult.response_status }}
          </el-tag>
          <el-tag size="small" type="info" effect="plain" round>
            {{ debugResult.response_time_ms }} ms
          </el-tag>
        </span>
      </div>
      <el-alert v-if="debugResult?.login_failed" type="error" :closable="false" show-icon style="margin: 8px 0">
        登录失败：{{ debugResult.error }}
      </el-alert>
      <el-alert v-else-if="debugResult?.error" type="warning" :closable="false" show-icon style="margin: 8px 0">
        {{ debugResult.error }}
      </el-alert>

      <el-tabs v-if="debugResult" v-model="debugTab" class="debug-tabs">
        <el-tab-pane label="请求" name="request">
          <div class="debug-section">
            <div class="debug-section-title">请求头</div>
            <pre class="debug-json">{{ formatJson(debugResult.request_headers) }}</pre>
          </div>
          <div class="debug-section">
            <div class="debug-section-title">请求体</div>
            <pre class="debug-json">{{ formatJson(debugResult.request_body) }}</pre>
          </div>
          <div v-if="debugResult?.cipher?.request" class="debug-section">
            <div class="debug-section-title">实际发出报文（加密/签名传输）</div>
            <pre class="debug-json">{{ truncateCipher(debugResult.cipher.request) }}</pre>
          </div>
        </el-tab-pane>
        <el-tab-pane label="响应" name="response">
          <div class="debug-section">
            <div class="debug-section-title">响应体</div>
            <pre class="debug-json">{{ formatJson(debugResult.response_body) }}</pre>
          </div>
        </el-tab-pane>
      </el-tabs>
      <EmptyState v-else description="选择环境后点「发送请求」" :image-size="60" />
    </el-dialog>

    <!-- 导入覆盖字段弹窗（cURL 粘贴 / HAR 上传 / OpenAPI 粘贴） -->
    <el-dialog v-model="showImportFieldsDialog" title="导入覆盖字段" width="min(900px, 92vw)" align-center :close-on-click-modal="false" @close="onImportFieldsClose">
      <div class="import-fields-body">
        <el-alert type="info" :closable="false" show-icon style="margin-bottom: 12px">
          按 method+path 解析字段，确认后覆盖（不自动保存，需点顶部「保存」）
        </el-alert>
        <div class="locate-row" style="margin-bottom: 12px;">
          <span class="locate-label">定位依据：</span>
          <span class="locate-info">{{ formData.method }} {{ formData.path }}</span>
        </div>
        <el-tabs v-model="importFieldsTab" class="import-fields-tabs">
          <!-- Tab 1: cURL 命令粘贴（默认） -->
          <el-tab-pane label="cURL 命令" name="curl">
            <el-form label-width="90px">
              <el-form-item label="cURL 命令">
                <el-input
                  v-model="importFieldsCurlText"
                  type="textarea"
                  :rows="8"
                  placeholder="粘贴 cURL 命令，系统按当前接口 method+path 自动匹配并解析字段"
                />
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="importFieldsCurlParsing" @click="onImportFieldsCurlParse">
                  <el-icon style="margin-right: 4px;"><Search /></el-icon>
                  解析
                </el-button>
              </el-form-item>
            </el-form>
          </el-tab-pane>

          <!-- Tab 2: HAR 文件上传 -->
          <el-tab-pane label="HAR 文件上传" name="har">
            <el-upload
              :auto-upload="true"
              :show-file-list="false"
              :before-upload="onImportFieldsHarBeforeUpload"
              :http-request="onImportFieldsHarUpload"
              accept=".har"
              style="margin-bottom: 12px;"
            >
              <el-button type="primary" :loading="importFieldsHarParsing">
                <el-icon style="margin-right: 4px;"><Upload /></el-icon>
                选择 HAR 文件
              </el-button>
              <!-- HAR 获取：浏览器开发者工具 → Network → 右键 → Save all as HAR -->
            </el-upload>
          </el-tab-pane>

          <!-- Tab 3: OpenAPI 粘贴 -->
          <el-tab-pane label="OpenAPI / Swagger" name="openapi">
            <el-form label-width="90px">
              <el-form-item label="Swagger JSON">
                <el-input
                  v-model="importFieldsSpecText"
                  type="textarea"
                  :rows="10"
                  placeholder="粘贴完整的 Swagger/OpenAPI JSON（支持 2.0 和 3.0）"
                />
              </el-form-item>
            </el-form>
          </el-tab-pane>
        </el-tabs>

        <!-- 解析结果：新旧字段对比 -->
        <div v-if="importFieldsResult" class="fields-compare">
          <div v-if="!importFieldsResult.matched" class="compare-empty">
            <el-alert type="warning" :closable="false" show-icon>
              未找到 {{ formData.method }} {{ formData.path }} 对应的接口，请检查路径是否一致。
            </el-alert>
          </div>
          <template v-else>
            <div class="compare-header">
              <span class="compare-title">
                匹配到：{{ importFieldsResult.method }} {{ importFieldsResult.path }}
                <el-tag size="small" type="info" effect="plain" round style="margin-left: 8px">
                  {{ importFieldsResult.operation_summary }}
                </el-tag>
              </span>
              <span class="compare-stat">
                新 {{ newFieldKeys.length }} 个，旧 {{ formData.fields.length }} 个，
                新增 {{ addedFieldKeys.length }}，删除 {{ removedFieldKeys.length }}，更新 {{ updatedFieldKeys.length }}
              </span>
            </div>
            <el-table :data="fieldCompareRows" size="small" border max-height="360" empty-text="暂无差异，字段定义一致">
              <el-table-column label="字段路径" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">
                  <span :class="{ 'field-added': row.status === 'added', 'field-removed': row.status === 'removed' }">
                    {{ colLabel(row.key) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag size="small" :type="compareTagType(row.status)" effect="plain" round>
                    {{ compareStatusLabel(row.status) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="新类型" width="90">
                <template #default="{ row }">{{ row.new_type || '—' }}</template>
              </el-table-column>
              <el-table-column label="旧类型" width="90">
                <template #default="{ row }">{{ row.old_type || '—' }}</template>
              </el-table-column>
              <el-table-column label="新示例值" min-width="150">
                <template #default="{ row }">{{ row.new_default || '—' }}</template>
              </el-table-column>
              <el-table-column label="旧示例值" min-width="150">
                <template #default="{ row }">{{ row.old_default || '—' }}</template>
              </el-table-column>
            </el-table>
          </template>
        </div>
      </div>
      <template #footer>
        <el-button @click="showImportFieldsDialog = false">取消</el-button>
        <el-button v-if="importFieldsTab === 'curl'" :loading="importFieldsCurlParsing" type="primary" @click="onImportFieldsCurlParse">解析</el-button>
        <el-button v-if="importFieldsTab === 'openapi'" :loading="importFieldsLoading" type="primary" @click="onParseFields">解析</el-button>
        <el-button
          v-if="importFieldsResult?.matched"
          type="primary"
          @click="onApplyFields"
        >覆盖字段（{{ newFieldKeys.length }} 个）</el-button>
      </template>
    </el-dialog>

    <!-- 主体：左右布局 -->
    <div v-if="loadError" class="app-load-error">
      <el-icon><WarningFilled /></el-icon>
      <span>{{ loadError }}</span>
      <el-button size="small" @click="initialLoad">重试</el-button>
    </div>
    <div v-else class="edit-body" v-loading="loading" element-loading-text="加载接口配置中...">
      <!-- 左侧：基础信息 -->
      <div class="basic-panel">
        <div class="panel-title">基础信息</div>
        <el-form ref="formRef" label-width="90px" :model="formData" :rules="formRules">
          <el-form-item label="接口名称" prop="name">
            <el-input v-model="formData.name" placeholder="创建订单" maxlength="100" />
          </el-form-item>
          <el-form-item label="接口编码" prop="code">
            <el-input v-model="formData.code" placeholder="order_create" maxlength="100" />
          </el-form-item>
          <el-form-item label="接口分组">
            <!-- 树形分组选择：同名分组靠层级路径区分（平铺列表无法辨别） -->
            <el-tree-select
              v-model="formData.group_id"
              :data="groupTreeData"
              node-key="id"
              :props="groupTreeProps"
              placeholder="选择分组 / 输入搜索"
              clearable
              filterable
              check-strictly
              default-expand-all
              style="width: 100%"
            />
          </el-form-item>
          <el-form-item label="请求方法">
            <el-select v-model="formData.method" style="width: 100%">
              <el-option label="GET" value="GET" />
              <el-option label="POST" value="POST" />
              <el-option label="PUT" value="PUT" />
              <el-option label="DELETE" value="DELETE" />
              <el-option label="PATCH" value="PATCH" />
            </el-select>
          </el-form-item>
          <el-form-item label="请求路径" prop="path">
            <el-input v-model="formData.path" placeholder="/api/order/orderEntrust/orderAdd" maxlength="500" />
          </el-form-item>
          <el-form-item label="描述">
            <el-input v-model="formData.description" type="textarea" :rows="2" placeholder="可选" />
          </el-form-item>
          <el-form-item label="请求体类型">
            <el-switch v-model="formData.is_array_body" active-text="数组 [{...}]" inactive-text="对象 {...}" />
          </el-form-item>
        </el-form>
      </div>

      <!-- 右侧：字段级请求模板 -->
      <div class="fields-panel">
        <!-- 字段 key 支持点号嵌套路径；示例值支持函数调用（timestamp_ms()、
             now(format=...)），调试发送时自动求值；执行取值以数据集入参为准 -->
        <div class="panel-title">
          请求字段配置
          <el-button text size="small" class="help-link" @click="store.openCoreCapability('expression')">
            <el-icon><QuestionFilled /></el-icon> 表达式帮助
          </el-button>
        </div>
        <FieldTable v-model="formData.fields" />

        <!-- 契约模板（Q2 2026-11-03）：同接口字段 key 子集，供编排节点/数据集节点绑定
             各自的契约校验口径（同接口多入参形态，如 check/submit 各建模板）。
             绑定节点按模板口径校验：模板内全 must、模板外参数按契约外判定；
             未绑定 = 全量字段 -->
        <template v-if="isEdit">
          <el-divider content-position="left">契约模板</el-divider>
          <div class="tpl-bar">
            <el-button size="small" type="primary" plain @click="openTplDialog()">新建模板</el-button>
          </div>
          <el-table :data="tplList" size="small" border empty-text="暂无模板；同接口入参形态唯一时无需维护">
            <el-table-column label="模板名称" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">{{ row.name }}</template>
            </el-table-column>
            <el-table-column label="包含字段" min-width="320">
              <template #default="{ row }">
                <el-tag v-for="k in row.field_keys" :key="k" size="small" effect="plain" round class="tpl-key-tag">
                  {{ k }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="130" align="center">
              <template #default="{ row }">
                <el-button size="small" text type="primary" @click="openTplDialog(row)">编辑</el-button>
                <el-button size="small" text type="danger" @click="removeTpl(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </template>

        <!-- 加密配置（接口级开关；密钥材料在环境「加密配置」按名称引用）
             请求 encrypt=加密信封（内层 JSON 整体 RSA 分段加密，单段上限随密钥位数、
             2048 位=245B，密文拼接后整体一次 Base64）；
             sign=参数签名（data=Base64(JSON) 不加密 + 私钥 RSA-MD5 签名）。
             仅支持 JSON 请求体（GET / DELETE、表单、文件不适用）；明文仍落报告，重放按当前
             配置自动重新加密/签名；请求/响应开关关闭 = 明文直发/明文处理；
             响应解密仅对端回密文时开（解密结果整体替换响应体，断言直接打业务
             字段）；响应验签在用例断言中配置 -->
        <el-divider content-position="left">加密配置</el-divider>
        <div class="crypto-row">
          <div class="crypto-block">
            <div class="crypto-title">
              请求加密/签名
              <el-switch v-model="cryptoForm.reqEnabled" size="small" />
            </div>
            <template v-if="cryptoForm.reqEnabled">
              <el-form label-width="100px" class="crypto-form">
                <el-form-item label="模式">
                  <el-radio-group v-model="cryptoForm.reqMode" size="small">
                    <el-radio-button value="encrypt">加密信封</el-radio-button>
                    <el-radio-button value="sign">参数签名</el-radio-button>
                  </el-radio-group>
                </el-form-item>
                <el-form-item label="密钥对名称" required>
                  <el-input v-model="cryptoForm.reqKey" placeholder="与环境「加密配置」的密钥对名称一致" />
                </el-form-item>
                <template v-if="cryptoForm.reqMode === 'encrypt'">
                  <el-form-item label="包裹字段">
                    <el-input v-model="cryptoForm.wrapperField" placeholder="requestCipher" />
                  </el-form-item>
                  <el-collapse class="crypto-adv">
                    <el-collapse-item title="高级" name="adv">
                      <!-- 分段大小默认 244；单段上限随密钥位数（2048 位=245） -->
                      <el-form-item label="分段大小">
                        <div class="seg-row">
                          <el-input-number v-model="cryptoForm.segmentSize" :min="1" :max="245" controls-position="right" />
                        </div>
                      </el-form-item>
                    </el-collapse-item>
                  </el-collapse>
                </template>
                <template v-else>
                  <el-form-item label="数据字段">
                    <el-input v-model="cryptoForm.reqDataField" placeholder="data" />
                  </el-form-item>
                  <el-form-item label="签名字段">
                    <el-input v-model="cryptoForm.reqSignField" placeholder="sign" />
                  </el-form-item>
                  <el-form-item label="取值字段">
                    <el-input v-model="cryptoForm.reqSourceField" placeholder="如 credit_codes，留空=整个请求体" />
                  </el-form-item>
                </template>
              </el-form>
            </template>
          </div>
          <div class="crypto-block">
            <div class="crypto-title">
              响应解密
              <el-switch v-model="cryptoForm.respEnabled" size="small" />
            </div>
            <template v-if="cryptoForm.respEnabled">
              <el-form label-width="100px" class="crypto-form">
                <el-form-item label="密钥对名称">
                  <el-input v-model="cryptoForm.respKey" placeholder="留空复用请求加密的密钥对" />
                </el-form-item>
                <el-form-item label="解密模式">
                  <el-radio-group v-model="cryptoForm.respMode" size="small">
                    <el-radio-button value="field">包裹字段</el-radio-button>
                    <el-radio-button value="body">整体密文</el-radio-button>
                  </el-radio-group>
                </el-form-item>
                <el-form-item v-if="cryptoForm.respMode === 'field'" label="密文字段">
                  <el-input v-model="cryptoForm.respField" placeholder="responseCipher" />
                </el-form-item>
              </el-form>
            </template>
          </div>
        </div>
      </div>
    </div>

    <!-- 契约模板新建/编辑：名称 + 从接口字段清单勾选 key（即时持久化，不走表单
         dirty 语义）。模板字段全为必配，模板外参数按契约外判定；字段清单含
         未保存改动时，新勾的未保存字段需先保存接口才生效 -->
    <el-dialog
      v-model="tplDlgVisible"
      :title="tplEditing ? '编辑契约模板' : '新建契约模板'"
      width="min(560px, 92vw)"
      align-center
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <el-form-item label="模板名称" required>
          <el-input v-model="tplForm.name" placeholder="如：精简形态（check）" maxlength="100" />
        </el-form-item>
        <el-form-item label="包含字段" required>
          <el-checkbox-group v-model="tplForm.field_keys" class="tpl-keys-group">
            <el-checkbox v-for="f in tplFieldOptions" :key="f.key" :value="f.key">
              {{ colLabel(f.key) }}
            </el-checkbox>
          </el-checkbox-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="tplDlgVisible = false">取消</el-button>
        <el-button type="primary" :loading="tplSaving" @click="saveTpl">保存</el-button>
      </template>
    </el-dialog>

    <!-- 契约同步（保存后）：字段契约变更 ↔ 引用数据集参数出入预览，许可后全量同步 -->
    <ContractSyncDialog v-model:visible="contractDlgVisible" :api-id="formData.id ?? null" :api-name="formData.name" />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, reactive, watch, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { ArrowLeft, Upload, Search, QuestionFilled, WarningFilled } from '@element-plus/icons-vue'
import { apiApi, apiGroupApi, type ApiContractTemplate, type ApiDef, type ApiField, type ApiGroup } from '@/api'
import EmptyState from '@/components/EmptyState.vue'
import ContractSyncDialog from '@/components/ContractSyncDialog.vue'
import FieldTable from '@/components/FieldTable.vue'
import { useFieldDict } from '@/composables/useFieldDict'
import { buildGroupTree } from '@/composables/useGroupTree'
import { useAppStore } from '@/stores'
import { useTabStore } from '@/stores/tabs'
import { cryptoToForm, emptyCryptoForm, formToCrypto, validateCryptoForm, type CryptoFormState } from '@/utils/cryptoConfig'
import { storeToRefs } from 'pinia'

const route = useRoute()
const router = useRouter()
const store = useAppStore()
const tabStore = useTabStore()
const { currentProjectId } = storeToRefs(store)
// 字段名统一展示约定（全站一致）：原始 key + 字典中文名（如有，含嵌套路径匹配）
const { dictLabel } = useFieldDict()
function colLabel(key: string) {
  const cn = dictLabel(key)
  return cn ? `${key}（${cn}）` : key
}

const projectId = computed(() => currentProjectId.value)
const isEdit = computed(() => !!route.params.id)
const saving = ref(false)
// 契约同步弹窗（接口保存后字段契约 ↔ 引用数据集出入预览）
const contractDlgVisible = ref(false)
const dirty = ref(false)
const loading = ref(false)
// 页面级加载失败（编辑模式拉接口配置失败）：内联错误块 + 重试，不让页面静默空壳
const loadError = ref('')

async function initialLoad() {
  loading.value = isEdit.value
  loadError.value = ''
  try {
    await loadGroups()
    await loadApi()
    await loadTemplates()
  } catch (e: any) {
    loadError.value = e?.message || '加载接口配置失败'
  } finally {
    loading.value = false
  }
}

// ===== 契约模板管理（Q2 2026-11-03）：即时持久化（独立端点），不参与表单 dirty 语义 =====
const tplList = ref<ApiContractTemplate[]>([])
const tplDlgVisible = ref(false)
const tplEditing = ref<ApiContractTemplate | null>(null)
const tplSaving = ref(false)
const tplForm = reactive({ name: '', field_keys: [] as string[] })

async function loadTemplates() {
  if (!formData.id) return
  try {
    tplList.value = await apiApi.contractTemplates(formData.id)
  } catch {
    tplList.value = [] // 拉取失败留空（表格显示暂无），不阻塞页面
  }
}

/** 字段勾选选项：跟随当前字段清单（含未保存改动；未保存 key 服务端保存时会兜底拒绝并提示） */
const tplFieldOptions = computed(() => formData.fields.filter((f) => f.key))

function openTplDialog(tpl?: ApiContractTemplate) {
  tplEditing.value = tpl ?? null
  tplForm.name = tpl?.name ?? ''
  tplForm.field_keys = tpl ? [...tpl.field_keys] : []
  tplDlgVisible.value = true
}

async function saveTpl() {
  if (!formData.id) return
  if (!tplForm.name.trim()) { ElMessage.warning('请输入模板名称'); return }
  if (!tplForm.field_keys.length) { ElMessage.warning('请至少勾选一个字段'); return }
  tplSaving.value = true
  try {
    const payload = { name: tplForm.name.trim(), field_keys: [...tplForm.field_keys] }
    if (tplEditing.value) {
      await apiApi.updateContractTemplate(tplEditing.value.id, payload)
    } else {
      await apiApi.createContractTemplate(formData.id, payload)
    }
    ElMessage.success('契约模板已保存')
    tplDlgVisible.value = false
    await loadTemplates()
  } catch (e: any) {
    // 服务端校验：名称接口内重复 / 勾选了未保存或已删除的字段 key（提示里带具体 key 清单）
    ElMessage.error({ message: e.message || '契约模板保存失败', duration: 6000 })
  } finally {
    tplSaving.value = false
  }
}

async function removeTpl(tpl: ApiContractTemplate) {
  try {
    await ElMessageBox.confirm(
      `删除模板「${tpl.name}」后，已绑定它的节点将自动解绑并回到全量字段校验口径。`,
      '删除契约模板',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch { return }
  try {
    await apiApi.removeContractTemplate(tpl.id)
    ElMessage.success('契约模板已删除（引用节点已解绑）')
    await loadTemplates()
  } catch (e: any) {
    ElMessage.error(e.message || '删除失败')
  }
}
const groups = ref<ApiGroup[]>([])
// 分组树（同名分组靠层级区分）；清空 = 未分组（与用例列表口径一致）
const groupTreeProps = { label: 'label', children: 'children' }
const groupTreeData = computed(() => buildGroupTree(groups.value))

// ===== 调试 =====
const debugVisible = ref(false)
const debugging = ref(false)
const debugEnvId = ref<number | null>(null)
const debugResult = ref<any>(null)
const debugTab = ref('request')

// ===== 导入覆盖字段（cURL 粘贴 / HAR 上传 / OpenAPI 粘贴）=====
const showImportFieldsDialog = ref(false)
const importFieldsLoading = ref(false)
const importFieldsSpecText = ref('')
const importFieldsTab = ref<'curl' | 'har' | 'openapi'>('curl')
// cURL 解析相关
const importFieldsCurlText = ref('')
const importFieldsCurlParsing = ref(false)
// HAR 解析相关
const importFieldsHarParsing = ref(false)
const importFieldsResult = ref<{
  matched: boolean; method: string; path: string; operation_summary: string | null
  fields: ApiField[]
} | null>(null)

// 新字段 key 集合
const newFieldKeys = computed(() => (importFieldsResult.value?.fields || []).map((f) => f.key))
// 旧字段 key → 字段对象 映射
const oldFieldMap = computed(() => {
  const m = new Map<string, ApiField>()
  formData.fields.forEach((f) => { if (f.key) m.set(f.key, f) })
  return m
})
// 新增：新字段中有、旧字段中没有的 key
const addedFieldKeys = computed(() =>
  newFieldKeys.value.filter((k) => !oldFieldMap.value.has(k))
)
// 删除：旧字段中有、新字段中没有的 key
const removedFieldKeys = computed(() =>
  formData.fields.filter((f) => f.key && !newFieldKeys.value.includes(f.key)).map((f) => f.key)
)
// 更新：新旧都有但类型或示例值变化的 key
const updatedFieldKeys = computed(() => {
  const result: string[] = []
  for (const nf of importFieldsResult.value?.fields || []) {
    const of = oldFieldMap.value.get(nf.key)
    if (of && (of.field_type !== nf.field_type || (of.default_value || '') !== (nf.default_value || ''))) {
      result.push(nf.key)
    }
  }
  return result
})
// 对比表格行：新增 + 删除 + 更新/不变，按新字段顺序排，删除的追加到末尾
const fieldCompareRows = computed(() => {
  const rows: any[] = []
  const newKeys = new Set<string>()
  for (const nf of importFieldsResult.value?.fields || []) {
    newKeys.add(nf.key)
    const of = oldFieldMap.value.get(nf.key)
    let status: 'added' | 'removed' | 'updated' | 'same' = 'same'
    if (!of) status = 'added'
    else if (of.field_type !== nf.field_type || (of.default_value || '') !== (nf.default_value || '')) status = 'updated'
    rows.push({
      key: nf.key, status,
      new_type: nf.field_type, old_type: of?.field_type || '',
      new_default: nf.default_value || '', old_default: of?.default_value || '',
    })
  }
  // 旧字段中已删除的追加
  for (const f of formData.fields) {
    if (f.key && !newKeys.has(f.key)) {
      rows.push({
        key: f.key, status: 'removed',
        new_type: '', old_type: f.field_type,
        new_default: '', old_default: f.default_value || '',
      })
    }
  }
  return rows
})

function compareTagType(status: string): 'success' | 'danger' | 'warning' | 'info' {
  if (status === 'added') return 'success'
  if (status === 'removed') return 'danger'
  if (status === 'updated') return 'warning'
  return 'info'
}
function compareStatusLabel(status: string): string {
  if (status === 'added') return '新增'
  if (status === 'removed') return '删除'
  if (status === 'updated') return '更新'
  return '不变'
}

// cURL 解析：按当前接口 method+path 自动匹配，解析字段并构造对比结果
async function onImportFieldsCurlParse() {
  if (!importFieldsCurlText.value.trim()) {
    ElMessage.warning('请粘贴 cURL 命令')
    return
  }
  importFieldsCurlParsing.value = true
  importFieldsResult.value = null
  try {
    const res = await apiApi.previewCurl(importFieldsCurlText.value)
    if (res.total === 0) {
      ElMessage.warning('未解析出有效接口')
      return
    }
    // 按当前接口 method + path 精确匹配
    const matched = res.previews.find(
      (p) => p.method.toUpperCase() === formData.method.toUpperCase()
        && p.path === formData.path
    )
    if (!matched) {
      importFieldsResult.value = {
        matched: false,
        method: formData.method,
        path: formData.path,
        operation_summary: null,
        fields: [],
      }
      ElMessage.warning(`未在 cURL 中找到 ${formData.method} ${formData.path}，请确认路径一致`)
      return
    }
    // 把 cURL 字段映射为 ApiField 结构（与 HAR 覆盖字段逻辑一致）
    const fields: ApiField[] = matched.fields.map((f: any, i: number) => ({
      key: f.key,
      label: '',
      field_type: f.field_type,
      required: f.required,
      default_value: f.default_value || '',
      remark: '',
      sort_order: i,
    }))
    importFieldsResult.value = {
      matched: true,
      method: matched.method,
      path: matched.path,
      operation_summary: matched.name,
      fields,
    }
    ElMessage.success(`匹配成功：${fields.length} 个字段（新增 ${addedFieldKeys.value.length}，删除 ${removedFieldKeys.value.length}，更新 ${updatedFieldKeys.value.length}）`)
  } catch (e: any) {
    ElMessage.error(e.message || 'cURL 解析失败')
  } finally {
    importFieldsCurlParsing.value = false
  }
}

// HAR 上传前校验
function onImportFieldsHarBeforeUpload(file: File): boolean {
  if (!file.name.toLowerCase().endsWith('.har')) {
    ElMessage.error('请上传 .har 文件')
    return false
  }
  if (file.size > 50 * 1024 * 1024) {
    ElMessage.error('文件超过 50MB 限制')
    return false
  }
  return true
}

// HAR 上传 + 解析：按当前接口 method+path 从 HAR 预览中匹配，构造对比结果
async function onImportFieldsHarUpload(options: any) {
  const file = options.file as File
  importFieldsHarParsing.value = true
  importFieldsResult.value = null
  try {
    const res = await apiApi.previewHar(file)
    if (res.total === 0) {
      ElMessage.warning('HAR 文件中未解析出有效接口')
      return
    }
    // 按当前接口 method + path 精确匹配
    const matched = res.previews.find(
      (p) => p.method.toUpperCase() === formData.method.toUpperCase()
        && p.path === formData.path
    )
    if (!matched) {
      importFieldsResult.value = {
        matched: false,
        method: formData.method,
        path: formData.path,
        operation_summary: null,
        fields: [],
      }
      ElMessage.warning(`未在 HAR 中找到 ${formData.method} ${formData.path}，请确认路径一致`)
      return
    }
    // 把 HAR 字段映射为 ApiField 结构
    const fields: ApiField[] = matched.fields.map((f, i) => ({
      key: f.key,
      label: '',
      field_type: f.field_type,
      required: f.required,
      default_value: f.default_value || '',
      remark: '',
      sort_order: i,
    }))
    importFieldsResult.value = {
      matched: true,
      method: matched.method,
      path: matched.path,
      operation_summary: matched.name,
      fields,
    }
    ElMessage.success(`匹配成功：${fields.length} 个字段（新增 ${addedFieldKeys.value.length}，删除 ${removedFieldKeys.value.length}，更新 ${updatedFieldKeys.value.length}）`)
  } catch (e: any) {
    ElMessage.error(e.message || 'HAR 解析失败')
  } finally {
    importFieldsHarParsing.value = false
  }
}

// 关闭导入弹窗时重置状态
function onImportFieldsClose() {
  importFieldsResult.value = null
  importFieldsSpecText.value = ''
  importFieldsCurlText.value = ''
  importFieldsTab.value = 'curl'
}

async function onParseFields() {
  if (!importFieldsSpecText.value.trim()) {
    ElMessage.warning('请粘贴 Swagger JSON')
    return
  }
  let spec: Record<string, any>
  try {
    spec = JSON.parse(importFieldsSpecText.value)
  } catch (e: any) {
    ElMessage.error('Swagger JSON 解析失败：' + e.message)
    return
  }
  if (!spec.paths) {
    ElMessage.error('未找到 paths 字段，请粘贴完整的 Swagger/OpenAPI JSON')
    return
  }
  importFieldsLoading.value = true
  try {
    const res = await apiApi.importFields(formData.id!, formData.method, formData.path, spec)
    importFieldsResult.value = res
    if (!res.matched) {
      ElMessage.warning(`未匹配到 ${formData.method} ${formData.path}，请确认路径一致`)
    } else {
      ElMessage.success(`解析成功：${res.fields.length} 个字段（新增 ${addedFieldKeys.value.length}，删除 ${removedFieldKeys.value.length}，更新 ${updatedFieldKeys.value.length}）`)
    }
  } catch (e: any) {
    ElMessage.error(e.message || '解析失败')
  } finally {
    importFieldsLoading.value = false
  }
}

function onApplyFields() {
  if (!importFieldsResult.value?.matched) return
  const newFields = importFieldsResult.value.fields.map((f, i) => ({ ...f, sort_order: i }))
  formData.fields = newFields
  ElMessage.success(`已覆盖为 ${newFields.length} 个字段，请点顶部「保存」生效`)
  showImportFieldsDialog.value = false
  importFieldsResult.value = null
  importFieldsSpecText.value = ''
  importFieldsCurlText.value = ''
}

function formatJson(v: any): string {
  try {
    return JSON.stringify(v, null, 2)
  } catch {
    return String(v)
  }
}

/** 密文展示截断：Base64 密文动辄数 KB，pre 里只放前 2000 字符 */
function truncateCipher(cipher: string): string {
  return cipher.length > 2000 ? `${cipher.slice(0, 2000)}\n…（共 ${cipher.length} 字符，已截断）` : cipher
}

function openDebug() {
  if (!isEdit.value) return
  if (!store.environments.length) {
    ElMessage.warning('当前项目暂无环境，请先到环境配置创建')
    return
  }
  debugResult.value = null
  debugTab.value = 'request'
  if (!debugEnvId.value && store.environments.length) {
    debugEnvId.value = store.environments[0].id
  }
  debugVisible.value = true
}

async function onDebug() {
  if (!debugEnvId.value || !formData.id) return
  debugging.value = true
  try {
    debugResult.value = await apiApi.debug(formData.id, debugEnvId.value)
  } catch (e: any) {
    ElMessage.error(e.message || '调试失败')
  } finally {
    debugging.value = false
  }
}

interface ApiFormData {
  id?: number
  name: string
  code: string
  group_id: number | null
  method: string
  path: string
  description: string
  fields: ApiField[]
  is_array_body: boolean
}

const formData = reactive<ApiFormData>({
  name: '',
  code: '',
  group_id: null,
  method: 'POST',
  path: '',
  description: '',
  fields: [],
  is_array_body: false,
})
// 字段级校验（el-form rules）：错误定位到输入框，替代提交时 if 判空 + toast
const formRef = ref<FormInstance>()
const formRules: FormRules = {
  name: [{ required: true, whitespace: true, message: '请输入接口名称', trigger: 'blur' }],
  code: [{ required: true, whitespace: true, message: '请输入接口编码', trigger: 'blur' }],
  path: [{ required: true, whitespace: true, message: '请输入请求路径', trigger: 'blur' }],
}

// 监听变更
watch(formData, () => { dirty.value = true }, { deep: true })

// ===== 加密配置（接口级开关，随接口保存；密钥材料在环境「加密配置」按名称引用）=====
const cryptoForm = reactive<CryptoFormState>(emptyCryptoForm())
watch(cryptoForm, () => { dirty.value = true }, { deep: true })

async function loadGroups() {
  if (!projectId.value) return
  groups.value = await apiGroupApi.list(projectId.value)
}

async function loadApi() {
  if (!isEdit.value) return
  const id = Number(route.params.id)
  const api: ApiDef = await apiApi.get(id)
  formData.id = api.id
  formData.name = api.name
  formData.code = api.code
  formData.group_id = api.group_id ?? null
  formData.method = api.method
  formData.path = api.path
  formData.description = api.description || ''
  formData.fields = (api.fields || []).map(f => ({ ...f }))
  // request_template 为 list 表示数组请求体（body 组装为 [{...}]）
  formData.is_array_body = Array.isArray(api.request_template)
  // 加密配置（null/缺省兜底为默认表单态）
  Object.assign(cryptoForm, cryptoToForm(api.crypto_config))
  // watch(formData) 是异步触发的，会在下一个 tick 把 dirty 设为 true；
  // 这里用 nextTick 等待 watch 触发后再重置，避免误判"有未保存改动"
  await nextTick()
  dirty.value = false
}

function onBack() {
  router.push('/apis')
}

// ===== 未保存改动防丢失（浏览器标签模型）：切换标签不弹窗不关签（多开并行编辑），
// dirty 上报全局登记；关闭标签（X/右键/批量）时由 MainLayout 统一弹未保存确认。
// 刷新/关闭浏览器仍由 beforeunload 原生拦截。
watch(dirty, (v) => tabStore.setDirty(route.path, v ? '接口编辑' : null), { immediate: true })

const onBeforeUnload = (e: BeforeUnloadEvent) => {
  if (dirty.value) {
    e.preventDefault()
    e.returnValue = ''
  }
}

async function onSave() {
  if (!formRef.value) return
  await formRef.value.validate(async (valid) => {
    if (!valid) return
    // trim 关键字段，避免首尾空格（rules 的 whitespace 已拦全空格，此处只清首尾）
    formData.name = formData.name.trim()
    formData.code = formData.code.trim()
    formData.path = formData.path.trim()
    // 加密配置配套校验（镜像后端报错条件，前端先拦一遍）
    const cryptoErr = validateCryptoForm(cryptoForm)
    if (cryptoErr) {
      ElMessage.warning(cryptoErr)
      return
    }
    saving.value = true
    try {
      const payload: Partial<ApiDef> = {
        project_id: projectId.value!,
        group_id: formData.group_id,
        name: formData.name,
        code: formData.code,
        method: formData.method,
        path: formData.path,
        description: formData.description,
        fields: formData.fields.filter(f => f.key),
        // 数组请求体用 [] 标记，build_request_body 据此组装为 [{...}]；
        // 普通请求体用 {} 标记
        request_template: formData.is_array_body ? [] : {},
        crypto_config: formToCrypto(cryptoForm),
      }
      if (isEdit.value) {
        await apiApi.update(formData.id!, payload)
        ElMessage.success('已保存')
        // 契约出入检测（Q4 触发点之一）：字段契约变更影响引用数据集时有出入弹同步预览；
        // 查询失败静默（不影响保存结果）
        try {
          const impact = await apiApi.contractImpact(formData.id!)
          if (impact.length) contractDlgVisible.value = true
        } catch { /* 静默 */ }
      } else {
        await apiApi.create(payload)
        ElMessage.success('已创建')
        // 先复位 dirty 再导航：watch 会据此清标签的未保存登记
        dirty.value = false
        router.push('/apis')
        return
      }
      dirty.value = false
    } catch (e: any) {
      ElMessage.error(e.message || '保存失败')
    } finally {
      saving.value = false
    }
  })
}

onMounted(async () => {
  await initialLoad()
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('beforeunload', onBeforeUnload)
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('beforeunload', onBeforeUnload)
})

function onKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key === 's') {
    e.preventDefault()
    onSave()
  }
}
</script>

<style scoped>
/* 两段式编辑器：外层 chrome 用 --app-bg，编辑区是带发丝线边框的实底面板 */
.api-edit {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--app-bg);
}
.edit-header {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: 10px 20px;
  background: var(--app-card);
  border-bottom: 1px solid var(--app-border);
}
.edit-title {
  font-size: var(--fs-lg);
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--app-text);
  flex: 1;
}
.header-right {
  display: flex;
  align-items: center;
  gap: 10px;
}
.dirty-tip {
  color: var(--app-warn-accent);
  font-size: var(--fs-sm);
}
.edit-body {
  display: flex;
  gap: var(--sp-4);
  flex: 1;
  padding: var(--sp-4);
  overflow: auto;
}
.basic-panel {
  width: 360px;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  padding: var(--sp-5);
  box-shadow: none;
  /* 右侧字段配置很长、整页往下滚时，基础信息面板吸顶跟随——不然左栏一滚就空 */
  align-self: flex-start;
  position: sticky;
  /* sticky 吸顶基准是滚动容器的 padding 边，补回 .edit-body 的 16px 内边距 */
  top: var(--sp-4);
}
.fields-panel {
  flex: 1;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  padding: var(--sp-5);
  box-shadow: none;
  min-width: 0;
  /* 滚动 flex 容器里子项默认只拉伸到容器【可视】高度：矮视口（浏览器缩放
     >100%、低分屏）下加密配置区会穿出卡片底边（实测 125% 穿出 196px）。
     fit-content 让卡片随内容长高；窗口更高时仍按拉伸填满，100% 视觉不变 */
  min-height: fit-content;
}
/* 分节标题条：--fs-sm/600 + 主色 4%（深色 10%）底 + 底部发丝线；
   el-divider 的 content-position=left 结构保留，只改视觉 */
.fields-panel :deep(.el-divider--horizontal) {
  margin: var(--sp-5) 0 var(--sp-3);
}
.fields-panel :deep(.el-divider--horizontal:first-of-type) {
  margin-top: var(--sp-2);
}
.fields-panel :deep(.el-divider__text) {
  position: relative;
  left: 0 !important;
  transform: none !important;
  display: block;
  width: 100%;
  padding: 10px 16px;
  background: color-mix(in srgb, var(--app-primary) 4%, var(--app-card));
  border-radius: var(--app-radius-sm);
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text);
}
:global(html.dark) .fields-panel :deep(.el-divider__text) {
  background: color-mix(in srgb, var(--app-primary) 10%, var(--app-card));
}
.fields-panel :deep(.el-divider__text::after) {
  content: '';
  position: absolute;
  left: 16px;
  right: 16px;
  bottom: 0;
  border-bottom: 1px solid var(--app-border);
}
.tpl-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--sp-3);
  margin-bottom: 10px;
}
.tpl-key-tag {
  margin: 2px 4px 2px 0;
  font-family: var(--app-font-mono, monospace);
}
.tpl-keys-group {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
}
/* ===== 加密配置 ===== */
.crypto-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 16px;
}
.crypto-block {
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius, 8px);
  padding: 10px 14px;
  min-width: 0;
}
.crypto-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
  padding-bottom: var(--sp-2);
  border-bottom: 1px solid var(--app-border);
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text);
}
.crypto-form .el-form-item {
  margin-bottom: 10px;
}
/* 「密钥对名称」5 字 + 必填星标 ≈ 89px：90px 在 DPI 缩放下会被挤折行，
   label-width 已提到 100px，此处再兜底禁折行 */
.crypto-form :deep(.el-form-item__label) {
  white-space: nowrap;
}
.crypto-adv {
  border: none;
  margin-bottom: 6px;
}
.crypto-adv :deep(.el-collapse-item__header) {
  height: 30px;
  line-height: 30px;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  border-bottom: none;
  background: transparent;
}
.crypto-adv :deep(.el-collapse-item__wrap) {
  border-bottom: none;
  background: transparent;
}
.seg-row {
  display: flex;
  align-items: center;
  /* 允许换行：半宽块内 label 已占 100px，窄面板时提示文字换到下一行，
     不再顶出 crypto-block 背景边框（1280/1180 宽度实测曾溢出 36/86px） */
  flex-wrap: wrap;
  gap: 4px 10px;
}
/* el-input-number 宽 150px 且原生 input 的自动最小宽不可收缩，
   双保险显式允许收缩并封顶容器宽，避免溢出 crypto-block */
.seg-row :deep(.el-input-number) {
  width: 150px;
  max-width: 100%;
  min-width: 0;
}
.seg-row :deep(.el-input-number .el-input__inner) {
  min-width: 0;
}
/* 双列仅在每块 ≥~350px 时成立；1350 以下（含 125%/150% DPI 缩放的 1920 屏）
   右栏宽度已不够两块并排，label-width 100px + 分段控件会把内容顶出块外，
   提前改单列（原 1100 断点实际复现溢出的区间是 1100~1350） */
@media (max-width: 1350px) {
  .crypto-row {
    grid-template-columns: 1fr;
  }
}
.panel-title {
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text);
  margin-bottom: var(--sp-4);
  padding-bottom: var(--sp-2);
  border-bottom: 1px solid var(--app-border);
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.help-link {
  margin-left: auto;
  padding: 2px 6px;
  font-size: var(--fs-sm);
}
.debug-bar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-bottom: var(--sp-3);
}
.debug-meta {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-variant-numeric: tabular-nums;
}
.debug-tabs {
  margin-top: var(--sp-2);
}
.debug-section {
  margin-bottom: var(--sp-3);
}
.debug-section-title {
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text);
  margin-bottom: 6px;
}
.debug-json {
  background: var(--app-canvas-bg);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  padding: var(--sp-3);
  font-size: var(--fs-sm);
  line-height: var(--lh-sm);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--app-text);
  max-height: 260px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-all;
  margin: 0;
}
.import-fields-body {
  max-height: 70vh;
  overflow-y: auto;
}
.locate-info {
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
  font-size: var(--fs-sm);
  color: var(--app-primary);
  font-weight: 600;
}
.fields-compare {
  margin-top: var(--sp-3);
}
.compare-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}
.compare-title {
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text);
}
.compare-stat {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  font-variant-numeric: tabular-nums;
}
.field-added {
  color: var(--app-success);
  font-weight: 600;
}
.field-removed {
  color: var(--app-danger);
  text-decoration: line-through;
  font-weight: 600;
}
</style>
