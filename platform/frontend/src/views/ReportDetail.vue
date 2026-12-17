<template>
  <div class="report" v-loading="loading">
    <!-- 进行中提示条：排队中 / 执行中自动轮询，与列表页行为一致 -->
    <el-alert
      v-if="isExecutionActive(record?.status)"
      class="running-banner"
      type="info"
      :closable="false"
      show-icon
    >
      <template #title>
        用例{{ statusText(record?.status) }}，每 3 秒自动刷新…
        <el-icon class="is-loading"><Loading /></el-icon>
      </template>
    </el-alert>
    <!-- 执行级错误横幅：登录失败/环境异常等无步骤产出的失败，原因只在 summary.error -->
    <el-alert
      v-if="record && unsuccessful && record.summary?.error"
      class="exec-error-banner"
      type="error"
      :closable="false"
      show-icon
    >
      <template #title>执行{{ record?.status === 'interrupted' ? '中断' : '失败' }}原因：{{ record.summary.error }}</template>
    </el-alert>
    <!-- 页面级加载失败：内联错误块 + 重试（详情页失败后不能只剩空壳） -->
    <div v-if="loadError" class="app-load-error">
      <el-icon><WarningFilled /></el-icon>
      <span>{{ loadError }}</span>
      <el-button size="small" @click="load()">重试</el-button>
    </div>
    <!-- 顶部：紧凑摘要横带（结论 + 分数 + 迷你趋势 + meta/动作），垂直空间让给下方工作区 -->
    <el-card shadow="never" class="summary-card">
      <!-- 结论章：本页唯一 bold 处。票据审核章式 verdict（双线框 + 结论色 + 记录号） -->
      <div :class="['verdict-stamp', verdictClass]" aria-label="执行结论">
        <!-- 全通过粒子迸发（微交互提示词 4，克制版）：以结论章为中心一次性庆祝 -->
        <BurstFx :active="burstActive" />
        <span class="stamp-text">{{ stampText }}</span>
        <span class="stamp-id">#{{ record?.id ?? '-' }}</span>
      </div>
      <!-- 结论数字：断言/步骤两组分数（排障第一眼要看的两件事） -->
      <div class="verdict-nums">
        <div class="vnum">
          <span class="vnum-label">断言</span>
          <span class="vnum-value app-data">
            <span :class="numClass">{{ assertionPassed }}</span>
            <span class="sep">/</span>
            <span>{{ assertionTotal }}</span>
          </span>
        </div>
        <div class="vnum-divider" aria-hidden="true"></div>
        <div class="vnum">
          <span class="vnum-label">步骤</span>
          <span class="vnum-value app-data">
            <span :class="numClass">{{ passedCount }}</span>
            <span class="sep">/</span>
            <span>{{ totalCount }}</span>
          </span>
        </div>
      </div>
      <!-- 迷你趋势：横带内 sparkline（悬浮提示/点击选步骤与全尺寸版一致） -->
      <StepTrendChart v-if="steps.length" :steps="steps" compact class="summary-trend" @select="currentStepId = $event" />
      <!-- 右侧：上下文 meta + 动作 -->
      <div class="summary-side">
        <!-- meta 结构化：环境色点一眼辨风险，时间/耗时等机器数据等宽对齐 -->
        <div class="summary-meta" :title="metaText">
          <span class="meta-case">{{ record?.case_name || `#${record?.case_id}` || '-' }}</span>
          <EnvBadge :name="record?.env_name" :id="record?.env_id" />
          <span class="app-data">{{ record?.started_at ?? '-' }}</span>
          <span class="app-data">{{ durationText }}</span>
        </div>
        <div class="summary-actions">
          <el-button
            size="small"
            type="success"
            :loading="rerunning"
            :disabled="!record?.case_id"
            @click="onRerun"
          >
            重新执行
          </el-button>
          <!-- 断点续跑：从首个失败节点用当前配置+数据集重新执行（改参数调试的主路径）；
               已中断与失败同义（都没跑完），同样可续 -->
          <el-button
            v-if="unsuccessful && resumable"
            size="small"
            type="warning"
            :loading="resuming"
            @click="onResume"
          >
            断点续跑
          </el-button>
          <!-- 终止对进行中（排队中/执行中）开放：后端终止接口两者都受理，排队中的记录开跑前会被跳过 -->
          <el-button
            v-if="isExecutionActive(record?.status)"
            size="small"
            type="danger"
            :loading="terminating"
            @click="onTerminate"
          >
            终止
          </el-button>
          <el-button size="small" @click="exportCsv" :disabled="!steps.length">导出 CSV</el-button>
          <el-button size="small" @click="exportHtml" :disabled="!steps.length">导出 HTML</el-button>
          <el-button text @click="router.back()">返回</el-button>
        </div>
      </div>
    </el-card>

    <!-- 失败摘要卡：与导出 HTML 报告同构（仅失败时渲染，点击跳转对应步骤） -->
    <el-card v-if="failedSteps.length" shadow="never" class="fail-summary">
      <div class="fail-summary-head">
        <el-icon class="fail-icon"><CircleCloseFilled /></el-icon>
        失败摘要 · {{ failedCount }} 个步骤失败<template v-if="notRunCount">，{{ notRunCount }} 个被阻断未执行</template>（点击跳转）
      </div>
      <div
        v-for="fs in failedSteps"
        :key="fs.id"
        class="fail-summary-item"
        @click="jumpToStep(fs)"
      >
        <span class="fs-idx">#{{ fs.index + 1 }}</span>
        <el-tooltip :content="fs.api_name || fs.node_id || '未命名步骤'" placement="top" popper-class="app-tip">
          <span class="fs-name">{{ fs.api_name || fs.node_id || '未命名步骤' }}</span>
        </el-tooltip>
        <span class="fs-why">{{ fs.why }}</span>
        <span v-if="fs.note" class="fs-count">{{ fs.note }}</span>
      </div>
    </el-card>

    <!-- 主体：时间轴 + 详情 -->
    <div class="body">
      <!-- 左侧时间轴 -->
      <el-card shadow="never" class="steps-card">
        <div class="steps-head">
          步骤时间轴（{{ displaySteps.length }}<template v-if="onlyFailed">/{{ steps.length }}</template>）
          <el-checkbox
            v-if="failedStepCount > 0"
            v-model="onlyFailed"
            size="small"
            class="only-failed"
          >只看失败</el-checkbox>
        </div>
        <!-- 导航搜索：与导出报告同构（按名称/方法/路径过滤） -->
        <div class="steps-search">
          <el-input
            v-model="stepKeyword"
            size="small"
            clearable
            placeholder="搜索步骤 / 路径…"
            :prefix-icon="Search"
          />
        </div>
        <el-scrollbar class="steps-scroll">
          <el-timeline>
            <el-timeline-item
              v-for="s in displaySteps"
              :key="s.id"
              :type="stepType(s.status)"
              :timestamp="stepTimeText(s)"
              :hollow="currentStepId !== s.id"
              placement="top"
              @click="currentStepId = s.id"
            >
              <div
                class="step-item"
                :class="{ active: currentStepId === s.id }"
                @click="currentStepId = s.id"
              >
                <div class="step-idx">#{{ stepNo(s) }}</div>
                <div class="step-main">
                  <div class="step-title">{{ s.api_name || s.node_id || '未命名步骤' }}</div>
                  <div class="step-sub app-mono">{{ s.api_method }} {{ s.api_path }}</div>
                  <div class="step-tags">
                    <!-- 状态由时间轴节点色表达（去三重冗余）；tag 只承载增量信息：
                         HTTP 码（非 2xx 升 danger 警示）与耗时（mono 机器数据） -->
                    <el-tag v-if="s.response_status" size="small" :type="httpStatusType(s.response_status)" effect="light">
                      HTTP {{ s.response_status }}
                    </el-tag>
                    <el-tag v-if="s.response_time_ms != null" size="small" type="info" effect="light">
                      <span class="mono">{{ s.response_time_ms }} ms</span>
                    </el-tag>
                    <!-- 失败自动重试徽标：>0 表示该步骤经过环境级重试；悬浮看逐次失败原因时间线 -->
                    <el-tooltip v-if="s.retry_count" placement="top" popper-class="app-tip">
                      <template #content>
                        <div v-for="h in s.retry_history || []" :key="h.attempt" class="retry-tip-line">
                          第{{ h.attempt }}次失败：HTTP {{ h.status_code }} · {{ h.elapsed_ms }}ms · {{ retryErrBrief(h.error) }}
                        </div>
                        <div v-if="!s.retry_history?.length" class="retry-tip-line">
                          重试 {{ s.retry_count }} 次后{{ s.status === 'success' ? '成功' : '仍失败' }}；历史版本执行，失败尝试未留存
                        </div>
                      </template>
                      <el-tag size="small" type="warning" effect="light">重试×{{ s.retry_count }}</el-tag>
                    </el-tooltip>
                    <!-- 断点续跑徽标：本步骤由续跑段重新执行产出 -->
                    <el-tag v-if="s.resumed" size="small" type="info" effect="plain">续跑</el-tag>
                    <!-- 加密传输徽标：接口开加密时密文另存 cipher_snapshot，正文保持明文 -->
                    <el-tooltip
                      v-if="s.cipher_snapshot"
                      content="该接口启用加密传输：请求/响应正文为明文，实际收发密文见详情「传输密文」"
                      placement="top" popper-class="app-tip"
                    >
                      <el-tag size="small" type="info" effect="plain">加密</el-tag>
                    </el-tooltip>
                    <!-- 重放验证通过徽标：手改请求体重放断言全过（等待同步数据集后续跑实证） -->
                    <el-tooltip
                      v-if="s.replay_passed_at && s.status !== 'success'"
                      :content="'重放验证已通过（' + (s.replay_passed_at || '').replace('T', ' ').slice(0, 19) + '）：请把正确参数同步到数据集后断点续跑'"
                      placement="top" popper-class="app-tip"
                    >
                      <el-tag size="small" type="success" effect="light">已重放通过</el-tag>
                    </el-tooltip>
                  </div>
                </div>
              </div>
            </el-timeline-item>
            <EmptyState v-if="!steps.length" description="暂无步骤" :image-size="60" />
          </el-timeline>
        </el-scrollbar>
      </el-card>

      <!-- 右侧详情 -->
      <el-card shadow="never" class="detail-card">
        <template v-if="currentStep">
          <div class="detail-head">
            <div class="detail-title">
              {{ currentStep.api_name || currentStep.node_id || '未命名步骤' }}
            </div>
            <div class="detail-sub">
              <span class="muted">{{ currentStep.api_method }} {{ currentStep.api_path }}</span>
            </div>
          </div>
          <!-- 尝试历史：重试途中被顶替的失败快照（重试成功后首次失败原因只在此） -->
          <el-collapse v-if="currentStep.retry_history?.length" class="retry-history">
            <el-collapse-item name="retries">
              <template #title>
                <span class="retry-history-title">
                  失败尝试 ×{{ currentStep.retry_history.length }}（重试后被顶替，展开查看原因）
                </span>
              </template>
              <div v-for="h in currentStep.retry_history" :key="h.attempt" class="retry-item">
                <div class="retry-item-head">
                  第 {{ h.attempt }} 次尝试 · HTTP {{ h.status_code }} · {{ h.elapsed_ms }} ms · {{ (h.ts || '').replace('T', ' ') }}
                </div>
                <div class="retry-item-err">{{ h.error }}</div>
                <template v-if="h.response != null">
                  <VueJsonPretty v-if="isJsonObject(h.response)" :data="h.response" />
                  <div v-else class="retry-item-resp">{{ h.response }}</div>
                </template>
              </div>
            </el-collapse-item>
          </el-collapse>
          <el-tabs v-model="activeTab" class="detail-tabs">
            <el-tab-pane label="请求" name="request">
              <div class="section">
                <div class="section-title">
                  请求头
                  <CopyBtn v-if="currentStep.request_headers" :value="currentStep.request_headers" class="section-copy" />
                </div>
                <div class="json-panel">
                  <VueJsonPretty v-if="currentStep.request_headers" :data="currentStep.request_headers" />
                  <EmptyState v-else description="无请求头" :image-size="40" />
                </div>
              </div>
              <div class="section">
                <div class="section-title">
                  请求体
                  <el-button text size="small" class="json-expand-btn" @click="openReplay">编辑并重放…</el-button>
                  <CopyBtn v-if="currentStep.request_body" :value="currentStep.request_body" />
                </div>
                <div class="json-panel">
                  <VueJsonPretty v-if="currentStep.request_body" :data="currentStep.request_body" :deep="jsonDeep" />
                  <EmptyState v-else description="无请求体" :image-size="40" />
                </div>
              </div>
              <div v-if="currentStep.cipher_snapshot?.request" class="section">
                <div class="section-title">
                  传输密文
                  <el-tag size="small" type="info" effect="plain">已加密传输</el-tag>
                  <!-- 正文保持明文；重放按当前加密配置重新加密 -->
                  <span class="cipher-hint">实际发出的密文</span>
                </div>
                <pre class="cipher-pre">{{ truncateCipher(currentStep.cipher_snapshot.request) }}</pre>
              </div>
            </el-tab-pane>

            <el-tab-pane label="响应" name="response">
              <div class="section">
                <div class="section-title">状态码</div>
                <el-tag :type="httpStatusType(currentStep.response_status)" effect="light">
                  {{ currentStep.response_status ?? '-' }}
                </el-tag>
              </div>
              <div class="section">
                <div class="section-title">响应耗时</div>
                <span class="app-mono">{{ currentStep.response_time_ms ?? '-' }} ms</span>
              </div>
              <div v-if="currentStep.retry_count" class="section">
                <div class="section-title">失败重试</div>
                <el-tag type="warning" effect="light">重试×{{ currentStep.retry_count }}</el-tag>
                <span class="muted" style="margin-left: 8px">
                  {{ currentStep.status === 'success' ? '重试后成功（耗时含各次尝试与间隔等待）' : '重试后仍失败' }}
                </span>
              </div>
              <div class="section">
                <div class="section-title">
                  响应体
                  <el-button
                    v-if="signVerifyTarget"
                    text
                    size="small"
                    class="json-expand-btn"
                    @click="goCallbackVerify"
                  >去验签…</el-button>
                  <el-button
                    v-if="currentStep.response_body != null && typeof currentStep.response_body === 'object'"
                    text
                    size="small"
                    class="json-expand-btn"
                    @click="jsonDeep = jsonDeep === 2 ? Number.POSITIVE_INFINITY : 2"
                  >{{ jsonDeep === 2 ? '展开全部' : '收起' }}</el-button>
                  <CopyBtn v-if="currentStep.response_body != null" :value="currentStep.response_body" />
                </div>
                <div class="json-panel">
                  <VueJsonPretty v-if="currentStep.response_body != null" :data="currentStep.response_body" :deep="jsonDeep" />
                  <EmptyState v-else description="无响应体" :image-size="40" />
                </div>
              </div>
              <div v-if="currentStep.cipher_snapshot?.response" class="section">
                <div class="section-title">
                  响应密文
                  <el-tag size="small" type="info" effect="plain">已加密传输</el-tag>
                  <span class="cipher-hint">解密前的原始密文（上方响应体为解密后明文）</span>
                </div>
                <pre class="cipher-pre">{{ truncateCipher(currentStep.cipher_snapshot.response) }}</pre>
              </div>
            </el-tab-pane>

            <el-tab-pane :label="`提取 (${currentStep.post_extract?.length || 0})`" name="extract">
              <template v-if="currentStep.post_extract?.length">
                <el-table :data="currentStep.post_extract" size="small" border>
                  <el-table-column label="变量名" min-width="110">
                    <template #default="{ row }">
                      <div class="cell-copy-row">
                        <span class="mono">{{ row.name || '—' }}</span>
                        <CopyBtn v-if="row.name" :value="row.name" />
                      </div>
                    </template>
                  </el-table-column>
                  <el-table-column label="来源" width="80">
                    <template #default="{ row }">{{ extractSourceText(row.source) }}</template>
                  </el-table-column>
                  <el-table-column label="规则" min-width="240" show-overflow-tooltip>
                    <template #default="{ row }">
                      <span class="mono">{{ extractRuleText(row) }}</span>
                      <el-tag v-if="row.optional" size="small" type="info" effect="plain" style="margin-left: 6px">可选</el-tag>
                    </template>
                  </el-table-column>
                  <el-table-column label="提取结果" min-width="180" show-overflow-tooltip>
                    <template #default="{ row }">
                      <!-- 可选未取到：容错口径灰显（不判失败）；必选未取到才是红色失败 -->
                      <span v-if="extractMissOf(row.name)" class="muted">未取到（可选）：{{ extractMissOf(row.name) }}</span>
                      <span v-else-if="extractErrorOf(row.name)" class="extract-fail">未提取到：{{ extractErrorOf(row.name) }}</span>
                      <!-- 提取值复制一步到位（原「点击弹窗再复制」偏重）：值点击仍可看完整长值，icon 点击即复制 -->
                      <div v-else-if="extractActual(row.name) !== undefined" class="cell-copy-row">
                        <span class="mono pre-val cell-expand"
                          title="点击查看完整值" @click="openValue(`提取 ${row.name}`, extractActual(row.name))">
                          {{ preValueText(extractActual(row.name)) }}
                        </span>
                        <CopyBtn :value="extractActual(row.name)" />
                      </div>
                      <span v-else class="muted">未提取到</span>
                    </template>
                  </el-table-column>
                </el-table>
              </template>
              <EmptyState v-else description="该步骤无提取规则" :image-size="60" />
            </el-tab-pane>

            <el-tab-pane :label="`断言 (${currentStep.assertions.length})`" name="assertions">
              <el-table :data="currentStep.assertions" size="small" border :row-class-name="assertionRowClass">
                <el-table-column label="结果" width="80">
                  <template #default="{ row }">
                    <el-tag :type="row.result ? 'success' : 'danger'" effect="light" size="small">
                      {{ row.result ? '通过' : '失败' }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="rule_type" label="断言类型" min-width="130" />
                <el-table-column label="规则配置" min-width="260">
                  <template #default="{ row }">
                    <div class="config-cell">
                      <VueJsonPretty v-if="row.rule_config" :data="row.rule_config" :deep="2" />
                      <span v-else class="muted">—</span>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="实际值" min-width="130" show-overflow-tooltip>
                  <template #default="{ row }">
                    <div class="cell-copy-row">
                      <!-- 失败行 + 短标量：行内 diff，新增片段绿底——失败原因一眼可见，无需逐字对比 -->
                      <span v-if="canInlineDiff(row)" class="mono actual-bad cell-expand"
                        @click="openValue('断言实际值', row.actual_value, row.expected_value)">
                        <DiffValue :expected="row.expected_value" :actual="row.actual_value" side="actual" />
                      </span>
                      <!-- 失败行（长值/JSON）：实际值升结论红 + 加重；点击弹窗查看对照 diff -->
                      <span class="mono actual-bad cell-expand" v-else-if="!row.result"
                        @click="openValue('断言实际值', row.actual_value, row.expected_value)">{{ row.actual_value ?? '—' }}</span>
                      <span v-else class="mono cell-expand"
                        @click="openValue('断言实际值', row.actual_value)">{{ row.actual_value ?? '—' }}</span>
                      <CopyBtn v-if="row.actual_value != null && row.actual_value !== ''" :value="row.actual_value" />
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="期望值" min-width="130" show-overflow-tooltip>
                  <template #default="{ row }">
                    <div class="cell-copy-row">
                      <!-- 期望侧与实际侧共用同一次 diff 计算：被删片段红底划线 -->
                      <span v-if="canInlineDiff(row)" class="mono cell-expand"
                        @click="openValue('断言期望值', row.expected_value)">
                        <DiffValue :expected="row.expected_value" :actual="row.actual_value" side="expected" />
                      </span>
                      <span v-else class="mono cell-expand" @click="openValue('断言期望值', row.expected_value)">{{ row.expected_value ?? '—' }}</span>
                      <CopyBtn v-if="row.expected_value != null && row.expected_value !== ''" :value="row.expected_value" />
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="消息" min-width="160" show-overflow-tooltip>
                  <template #default="{ row }">
                    <!-- 失败原因是一页报告里最重要的信息，不再弱化为灰色小字 -->
                    <span :class="row.result ? 'muted' : 'fail-msg'">{{ row.message ?? '—' }}</span>
                  </template>
                </el-table-column>
              </el-table>
              <EmptyState v-if="!currentStep.assertions.length" description="该步骤无断言" :image-size="60" />
            </el-tab-pane>
          </el-tabs>
        </template>
        <EmptyState v-else description="请选择左侧步骤查看详情" :image-size="80" />
      </el-card>
    </div>

    <!-- 断言值完整查看：长 JSON 期望/实际值单元格截断难读，点击弹窗格式化展示 + 一键复制 -->
    <el-dialog v-model="valueDialog.visible" :title="valueDialog.title" width="min(720px, 92vw)">
      <!-- 失败断言带对照值：先给双行 diff 结论，再看完整值 -->
      <DiffValue
        v-if="valueDialog.diffExpected != null"
        class="value-diff"
        :expected="valueDialog.diffExpected"
        :actual="valueDialog.diffActual"
      />
      <div class="value-pre-wrap">
        <CopyBtn :value="prettyValue" title="复制完整值" class="pre-copy" />
        <pre class="value-pre">{{ prettyValue }}</pre>
      </div>
      <template #footer>
        <el-button @click="valueDialog.visible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 节点编辑重放（左右布局与重放编排收敛在 ReplayDialog） -->
    <ReplayDialog
      v-model:visible="replayVisible"
      :step-id="currentStep?.id ?? null"
      :initial-body="currentStep?.request_body ?? {}"
      :step-cipher="currentStep?.cipher_snapshot ?? null"
      @replayed="(passed) => passed && load(true)"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Loading, Search, CircleCloseFilled, WarningFilled } from '@element-plus/icons-vue'
import VueJsonPretty from 'vue-json-pretty'
import 'vue-json-pretty/lib/styles.css'
import EmptyState from '@/components/EmptyState.vue'
import CopyBtn from '@/components/CopyBtn.vue'
import ReplayDialog from '@/components/ReplayDialog.vue'
import DiffValue from '@/components/DiffValue.vue'
import EnvBadge from '@/components/EnvBadge.vue'
import StepTrendChart from '@/components/StepTrendChart.vue'
import BurstFx from '@/components/BurstFx.vue'
import { execApi, caseApi, type ExecutionRecord, type StepRecord } from '@/api'
import { CALLBACK_PREFILL_KEY } from '@/constants/tools'
import { generateReportFilename } from '@/utils/reportFilename'
import { quickRun, quickRunLocation, quickRunMessage } from '@/utils/runCase'
import { execStatusType as stepType, execStatusText as statusText, isExecutionActive } from '@/utils/format'
import { useExecutionRunner } from '@/composables/useExecutionRunner'

const route = useRoute()
const router = useRouter()
const record = ref<ExecutionRecord | null>(null)
const loading = ref(false)
const loadError = ref('')
const currentStepId = ref<number | null>(null)
const activeTab = ref('request')
const rerunning = ref(false)
/** JSON 查看器默认展开层级：2 层防大响应刷屏，可一键全展开/收起 */
const jsonDeep = ref<number>(2)

// ===== 节点编辑重放（调试口径：按原环境重发一次，不写回报告） =====
const replayVisible = ref(false)

function openReplay() {
  if (!currentStep.value) return
  replayVisible.value = true
}

// ===== 断点续跑：从首个失败节点用当前配置+当前数据集重新执行 =====
/**
 * 未通过的终态：failed（断言/请求失败）与 interrupted（进程重启或停机时执行被打断）。
 * 两者对用户同义——都没跑完，都可断点续跑，结论章同按失败色呈现。
 */
const unsuccessful = computed(() => {
  const s = record.value?.status
  return s === 'failed' || s === 'interrupted'
})
/**
 * 有可续的起点才给「断点续跑」，口径与后端一致：
 * - 摘要里有「未执行节点」清单（执行线程收尾时写；被重启 / 停机打断的由停机流程补算）→ 清单非空才可续
 * - 摘要里没有这份清单（老报告、登录就失败的那种）→ 看有没有没通过的步骤（续跑从它起）
 * 排队时被中断的记录一步都没跑：两样都没有，只能重新执行
 */
const resumable = computed(() => {
  const leftover = record.value?.summary?.leftover
  if (Array.isArray(leftover)) return leftover.length > 0
  return (record.value?.steps ?? []).some((s) => s.status !== 'success')
})
const resuming = ref(false)
async function onResume() {
  const id = Number(route.params.id)
  if (!id || !record.value) return
  try {
    await ElMessageBox.confirm(
      '从首个未通过的节点按当前配置与数据集续跑，已通过的节点不重跑，结果覆盖本记录。',
      '断点续跑',
      { type: 'warning', confirmButtonText: '续跑', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  resuming.value = true
  try {
    record.value = await execApi.resume(id)
    // 续跑和普通执行走同一条路：先排队，真正开跑才变执行中
    ElMessage.success(record.value.status === 'queued' ? '已提交续跑，排队等执行线程…' : '已从断点续跑，执行中…')
    schedulePollIfRunning()
  } catch (e: any) {
    ElMessage.error(e.message || '续跑失败')
  } finally {
    resuming.value = false
  }
}

async function onRerun() {
  if (!record.value?.case_id) {
    ElMessage.warning('缺少用例信息，无法重跑')
    return
  }
  rerunning.value = true
  try {
    // 分流见 utils/runCase：未绑定数据集直达新报告；绑定了数据集则按当前绑定全部各跑一次，
    // 到执行记录看结果（此前一律单次执行，绑定多套数据集的用例在这里必然报错）
    const caseId = record.value.case_id
    const run = await quickRun(caseId)
    ElMessage.success(quickRunMessage(run))
    router.replace(quickRunLocation(caseId, run))
  } catch (e: any) {
    ElMessage.error(e.message || '重跑失败')
  } finally {
    rerunning.value = false
  }
}

// ===== 手动终止：僵尸记录（进程重启致线程丢失）直接落状态；活动执行由 =====
// ===== runner 节点/成员间检查点感知后提前退出，轮询自动刷到最终状态   =====
const terminating = ref(false)
async function onTerminate() {
  const id = Number(route.params.id)
  if (!id || !record.value) return
  try {
    // 后果确认按实际情况列全：排队中的记录还没开始跑，没有在途请求；正在跑的请求不会被强杀，
    // 但不再进入下一次重试。方案成员会连带终止**同一次**方案执行里的其余成员——批量执行时多数
    // 成员都在排队，从任何一个成员的报告页点终止都是整批停（同一个方案另跑的一遍不受影响）
    const inPlan = !!record.value.plan_id
    const scope = inPlan ? '同一次方案执行里其余排队中 / 执行中的成员一并终止。' : ''
    await ElMessageBox.confirm(
      record.value.status === 'queued'
        ? `本次执行仍在排队、尚未开始，终止后将不再执行。${scope}`
        : `确认终止本次执行？正在运行的请求不会被强杀，但不再重试，剩余节点将不再执行。${scope}`,
      '终止执行',
      { type: 'warning', confirmButtonText: '终止', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  terminating.value = true
  try {
    await execApi.terminate(id)
    ElMessage.success('已发出终止指令')
    await load(true)
  } catch (e: any) {
    ElMessage.error(e.message || '终止失败')
  } finally {
    terminating.value = false
  }
}

const steps = computed<StepRecord[]>(() => record.value?.steps ?? [])
const currentStep = computed<StepRecord | null>(() =>
  steps.value.find((s) => s.id === currentStepId.value) ?? null
)

// 失败可见性：失败步骤计数 + 「只看失败」过滤 + 导航搜索（与导出报告同构）
const failedStepCount = computed(() => steps.value.filter((s) => s.status !== 'success').length)
const onlyFailed = ref(false)
const stepKeyword = ref('')
const displaySteps = computed(() => {
  let list = onlyFailed.value ? steps.value.filter((s) => s.status !== 'success') : steps.value
  const kw = stepKeyword.value.trim().toLowerCase()
  if (kw) {
    list = list.filter((s) =>
      (s.api_name || s.node_id || '').toLowerCase().includes(kw)
      || (s.api_method || '').toLowerCase().includes(kw)
      || (s.api_path || '').toLowerCase().includes(kw),
    )
  }
  return list
})

// 失败摘要卡数据：未通过的步骤 + 原始序号 + 首条原因（与导出报告 fail-card 同构）。
// 「失败」与「未执行（被阻断 / 跳过）」分开数：一条登录失败会让后面所有被阻断的步骤
// 都进这张卡，合并成「31 个步骤未通过」会让人以为有 31 个问题。
const failedSteps = computed(() =>
  steps.value
    .map((s, index) => {
      if (s.status === 'success') return null
      const notRun = s.status === 'skipped' || s.status === 'blocked'
      const failedAsserts = (s.assertions ?? []).filter((a) => !a.result)
      // 没有断言记录的失败多半是请求层失败（超时 / 连接 / 业务码 / 鉴权）：原因在响应体的 error 里
      const requestError = (s.response_body as { error?: unknown } | null)?.error
      const errorText = typeof requestError === 'string' && requestError ? requestError : ''
      const why = notRun
        ? statusText(s.status)
        : failedAsserts.length
          ? (failedAsserts[0].message || failedAsserts[0].rule_type)
          : (errorText || (s.status ? statusText(s.status) : '失败'))
      const note = notRun ? '未执行' : failedAsserts.length ? `${failedAsserts.length} 条断言失败` : errorText ? '请求失败' : ''
      return { ...s, index, why, failCount: failedAsserts.length, notRun, note }
    })
    .filter((x): x is NonNullable<typeof x> => x !== null),
)
const failedCount = computed(() => failedSteps.value.filter((s) => !s.notRun).length)
const notRunCount = computed(() => failedSteps.value.filter((s) => s.notRun).length)

/** 失败摘要卡跳转：清筛选保可见 + 选中 + 联动详情 Tab 定位到断言 */
function jumpToStep(fs: (typeof failedSteps.value)[number]) {
  onlyFailed.value = false
  stepKeyword.value = ''
  currentStepId.value = fs.id
  activeTab.value = 'assertions'
}

/** 时间轴序号：过滤/搜索后仍显示原始步骤序号（与失败摘要卡、导出报告一致） */
function stepNo(s: StepRecord) {
  return steps.value.indexOf(s) + 1
}

/** 断言表行样式：失败行浅红底，扫一眼就能定位 */
function assertionRowClass({ row }: { row: any }) {
  return row.result ? '' : 'assert-fail-row'
}

// ===== 值完整查看弹窗（长 JSON 不再被单元格截断；提取结果/断言值点击进入） =====
const valueDialog = ref({
  visible: false,
  title: '',
  raw: '' as any,
  /** 失败断言的对照期望值：非空时弹窗顶部渲染期望 vs 实际双行 diff */
  diffExpected: null as any,
  diffActual: null as any,
})

function openValue(title: string, v: any, diffWith?: any) {
  if (v == null || v === '') return
  valueDialog.value = { visible: true, title, raw: v, diffExpected: null, diffActual: null }
  if (diffWith !== undefined) {
    valueDialog.value.diffExpected = diffWith
    valueDialog.value.diffActual = v
  }
}

/** 行内 diff 适用条件：失败断言且期望/实际都是短标量（≤60 字符、无换行）——
 *  长值与 JSON 留给弹窗对照视图，行内保持省略截断的可读性 */
function canInlineDiff(row: any): boolean {
  if (row.result) return false
  const e = row.expected_value
  const a = row.actual_value
  if (e == null || a == null || e === '' || a === '') return false
  const es = String(e)
  const as = String(a)
  return es.length <= 60 && as.length <= 60 && !es.includes('\n') && !as.includes('\n')
}

/** JSON 值格式化缩进展示；普通字符串原样（保留换行） */
const prettyValue = computed(() => {
  const v = valueDialog.value.raw
  if (typeof v === 'object') return JSON.stringify(v, null, 2)
  if (typeof v === 'string') {
    const s = v.trim()
    if (s.startsWith('{') || s.startsWith('[')) {
      try {
        return JSON.stringify(JSON.parse(s), null, 2)
      } catch {
        // 非合法 JSON 原样展示
      }
    }
    return v
  }
  return String(v)
})
// 值弹窗与各区块复制均由 CopyBtn icon 承担（点击即复制 + 对勾反馈，复制内容=展示内容）

const passedCount = computed(() => steps.value.filter((s) => s.status === 'success').length)
const totalCount = computed(() => steps.value.length)

const assertionTotal = computed(() =>
  steps.value.reduce((acc, s) => acc + (s.assertions?.length ?? 0), 0)
)
const assertionPassed = computed(() =>
  steps.value.reduce(
    (acc, s) => acc + (s.assertions?.filter((a) => a.result).length ?? 0),
    0
  )
)

// 摘要指标：排障工具页数据即显（不做 count-up 滚动演出）
// 耗时格式化：<1s 显示整数 ms，否则秒两位小数
const durationMs = computed(() => {
  if (!record.value?.started_at || !record.value?.ended_at) return 0
  return new Date(record.value.ended_at).getTime() - new Date(record.value.started_at).getTime()
})
function formatDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(2)} s`
}
const durationText = computed(() => formatDuration(durationMs.value))

// ===== 结论章（verdict）：状态 → 章文案/配色；进行中（排队中/执行中）为静态琥珀章（不做脉冲动画） =====
const verdictClass = computed(() => {
  const s = record.value?.status
  if (s === 'success') return 'is-success'
  if (unsuccessful.value) return 'is-failed'
  if (isExecutionActive(s)) return 'is-running'
  return 'is-unknown'
})
const stampText = computed(() => {
  const s = record.value?.status
  if (s === 'success') return '通过'
  if (s === 'failed') return '未通过'
  if (s === 'interrupted') return '已中断'
  if (isExecutionActive(s)) return statusText(s)
  if (s === 'terminated') return '已终止'
  return '—'
})
/** 结论分子配色：通过=绿、未通过（失败/已中断）=红、进行中/未知=墨色 */
const numClass = computed(() => {
  const s = record.value?.status
  if (s === 'success') return 'num-ok'
  if (unsuccessful.value) return 'num-bad'
  return ''
})

// ===== 全通过庆祝迸发（微交互提示词 4，克制版）=====
// 触发条件：success 且步骤总数 > 0 且全数通过；轮询每轮整体替换 record，watch 随之触发。
// burstFiredForId 防重：同一记录只迸发一次（轮询刷新/重复到达终态不重放）。
const burstActive = ref(false)
let burstFiredForId: number | null = null
watch(record, (r) => {
  if (!r) return
  const total = r.summary?.total ?? 0
  const allPassed = r.status === 'success' && total > 0 && (r.summary?.passed ?? 0) === total
  if (allPassed && burstFiredForId !== r.id) {
    burstFiredForId = r.id
    burstActive.value = true
  }
})
/** 上下文 meta 单行：用例 / 环境 / 开始时间 / 耗时（空格分隔，title 提供全文） */
const metaText = computed(() => {
  const r = record.value
  return [
    r?.case_name || `#${r?.case_id}` || '-',
    r?.env_name || `#${r?.env_id}` || '-',
    r?.started_at ?? '-',
    durationText.value,
  ].join('   ')
})

// 状态映射统一走 utils/format（记录级与步骤级共用 execStatusType/execStatusText，含 skipped）

/** 重试徽标 tooltip 里的失败原因单行摘要（截断防撑爆悬浮框；完整内容在详情面板） */
function retryErrBrief(err: string): string {
  const t = (err || '').replace(/\s+/g, ' ').trim()
  return t.length > 60 ? t.slice(0, 60) + '…' : t
}

/** 加密传输密文展示截断：Base64 密文动辄数 KB，pre 里只放前 2000 字符 */
// ===== 去验签：响应体含签名协议字段（根或 $.data 下有字符串 sign）时的一键跳转 =====
// 报文经 sessionStorage 交接（query 传长 JSON 会顶 URL 上限）；验签页读后即焚
const signVerifyTarget = computed<{ where: string; payload: Record<string, any> } | null>(() => {
  const body = currentStep.value?.response_body
  if (!body || typeof body !== 'object' || Array.isArray(body)) return null
  const candidates: [string, Record<string, any>][] = [
    ['响应体', body as Record<string, any>],
    ['$.data', (body as Record<string, any>).data],
  ]
  for (const [where, obj] of candidates) {
    if (obj && typeof obj === 'object' && !Array.isArray(obj)
        && typeof (obj as Record<string, any>).sign === 'string'
        && (obj as Record<string, any>).sign) {
      return { where, payload: obj as Record<string, any> }
    }
  }
  return null
})

function goCallbackVerify() {
  const target = signVerifyTarget.value
  if (!target) return
  sessionStorage.setItem(CALLBACK_PREFILL_KEY, JSON.stringify(target.payload))
  router.push('/tools/callback-verify')
  ElMessage.success('已带入报文，选环境后验签')
}

function truncateCipher(cipher: string): string {
  return cipher.length > 2000 ? `${cipher.slice(0, 2000)}\n…（共 ${cipher.length} 字符，已截断）` : cipher
}

/** 失败快照响应是否为可渲染的 JSON 对象（VueJsonPretty 需窄类型收窄） */
function isJsonObject(v: unknown): v is Record<string, any> {
  return typeof v === 'object' && v !== null
}

function httpStatusType(code?: number) {
  if (code == null) return 'info'
  if (code >= 200 && code < 300) return 'success'
  // 接口测试语义：非 2xx 即请求层面失败（原 4xx 归 warning 与失败层级冲突）
  if (code >= 400) return 'danger'
  return 'info'
}

// ===== 后置提取展示辅助（文案与配置端一致；preValueText 供提取值展示复用） =====
/** 快照值为执行时规则原文：字符串原样（可含 ${} 引用），对象/数组 JSON 化 */
function preValueText(v: any): string {
  if (v == null) return '—'
  if (typeof v === 'string') return v
  try {
    return JSON.stringify(v)
  } catch {
    return String(v)
  }
}

function extractSourceText(s?: string) {
  return s === 'db' ? '数据库' : '响应'
}

/** db 规则展示 SQL + 取值字段；response 规则展示 JSONPath */
function extractRuleText(r: any): string {
  if (r?.source === 'db') {
    const sql = r.sql || '—'
    return r.field ? `${sql} → ${r.field}` : sql
  }
  return r?.json_path || '—'
}

/** 从实际提取结果中取变量值；undefined 表示未提取到（规则失败或值缺失） */
function extractActual(name?: string) {
  if (!name) return undefined
  const vars = currentStep.value?.extracted_vars
  return vars && Object.prototype.hasOwnProperty.call(vars, name) ? vars[name] : undefined
}

/** 提取未取到的失败原因：值为 {__error__: 原因} 时返回原因（引擎据此判节点失败） */
function extractErrorOf(name?: string): string | undefined {
  const v = extractActual(name)
  if (v && typeof v === 'object' && !Array.isArray(v) && '__error__' in (v as Record<string, unknown>)) {
    return String((v as Record<string, unknown>).__error__)
  }
  return undefined
}

/** 可选提取未取到的原因：值为 {__miss__: 原因}（optional 规则软化标记，不判节点失败） */
function extractMissOf(name?: string): string | undefined {
  const v = extractActual(name)
  if (v && typeof v === 'object' && !Array.isArray(v) && '__miss__' in (v as Record<string, unknown>)) {
    return String((v as Record<string, unknown>).__miss__)
  }
  return undefined
}

function stepTimeText(s: StepRecord) {
  const start = s.started_at ?? '-'
  const dur = s.started_at && s.ended_at
    ? `${new Date(s.ended_at).getTime() - new Date(s.started_at).getTime()} ms`
    : ''
  return dur ? `${start} · ${dur}` : start
}

// ===== 导出 CSV / HTML（后端组装：/reports/executions/{id}/export，视图只负责下载） =====
async function exportCsv() {
  await downloadExport('csv', '已导出 CSV')
}

async function exportHtml() {
  await downloadExport('html', '已导出 HTML 报告')
}

async function downloadExport(format: 'csv' | 'html', okMsg: string) {
  if (!steps.value.length || !record.value?.id) return
  try {
    const blob = await execApi.exportReport(record.value.id, format)
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = generateReportFilename({
      caseName: record.value?.case_name,
      envName: record.value?.env_name,
      status: record.value?.status,
      ext: format,
    })
    link.click()
    URL.revokeObjectURL(url)
    ElMessage.success(okMsg)
  } catch (e: any) {
    ElMessage.error(e.message || '导出失败')
  }
}

// 进行中（排队中/执行中）轮询：单次触发静默刷新，load 内部再决定是否续排（保持原递归语义）
const runner = useExecutionRunner()
let stopRefresh: (() => void) | null = null

function stopPolling() {
  stopRefresh?.()
  stopRefresh = null
}

/** 进行中自动轮询直到出结果；终态即停（含页面失活兜底） */
function schedulePollIfRunning() {
  stopPolling()
  if (!isExecutionActive(record.value?.status)) return
  stopRefresh = runner.refreshWhileRunning(async () => {
    // 成功：load 内部会再调 schedulePollIfRunning（它会先停掉本循环），由它决定续排与否，这里返回 false。
    // 失败：保留已有数据，本循环下一拍再试——服务重启的那几秒接口不通，一次失败就停的话，
    // 页面会一直停在「执行中」，再也刷不到重启之后的「已中断」（连续失败的上限由循环兜底）
    return !(await load(true))
  }, { interval: 3000 })
}

/** 加载报告。返回是否成功——静默轮询靠它决定下一拍还要不要试 */
async function load(silent = false): Promise<boolean> {
  const id = Number(route.params.id)
  if (!id) return false
  if (!silent) {
    loading.value = true
    loadError.value = ''
  }
  try {
    record.value = await execApi.report(id)
    if (steps.value.length && currentStepId.value == null) {
      // 默认定位首个失败步骤（排障第一诉求）；无失败则回第 1 步
      const firstFailed = steps.value.find((s) => s.status !== 'success')
      currentStepId.value = (firstFailed ?? steps.value[0]).id
    }
    schedulePollIfRunning()
    return true
  } catch (e: any) {
    // 静默轮询失败不清已有数据、不打错误块（瞬时网络抖动）；首次加载失败才展示错误块 + 重试
    if (!silent) loadError.value = e?.message || '加载失败'
    return false
  } finally {
    if (!silent) loading.value = false
  }
}

watch(
  () => route.params.id,
  () => {
    // keep-alive 缓存下，其他带 :id 参数的路由变化也会触发本 watch；
    // 仅当前路由确实是报告详情页时才加载，避免把用例 ID 当执行记录 ID 请求 404
    if (route.name !== 'ReportDetail') return
    load()
  }
)

onMounted(load)
onUnmounted(stopPolling)
</script>

<style scoped>
.report {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  height: 100%;
  min-height: 0;
  background: var(--app-bg);
}

/* ===== 摘要横带：紧凑单行（窄窗口自动换行防裁切），垂直空间让给工作区 =====
   审计文档式：页头条（实底 + 底部发丝线，无阴影） */
.summary-card {
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-bottom: 1px solid var(--app-border-strong);
  border-radius: var(--app-radius);
  overflow: hidden;
  flex-shrink: 0;
}

.summary-card :deep(.el-card__body) {
  /* grid 四列定死：章 | 分数 | 迷你趋势(弹性) | meta/动作。不用 flex-wrap——
     上一版 flex-basis 与换行叠加把趋势卡拉伸到 260px，撑爆横带挤死工作区 */
  display: grid;
  grid-template-columns: auto auto minmax(200px, 1fr) auto;
  align-items: center;
  column-gap: var(--sp-4);
  padding: 10px 20px;
}

/* 结论章：小型审计章（双线框 = border 外线 + inset outline 内线），结论色经 currentColor 派生 */
.verdict-stamp {
  position: relative; /* 粒子迸发（BurstFx）绝对定位锚点 */
  flex-shrink: 0;
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  gap: 1px;
  padding: 4px 10px;
  border: 1.5px solid currentColor;
  outline: 1px solid currentColor;
  outline-offset: -4px;
  border-radius: 2px;
  letter-spacing: 0.04em;
}
.verdict-stamp.is-success {
  color: var(--app-success-text);
  background: color-mix(in srgb, var(--app-success) 10%, var(--app-card));
}
.verdict-stamp.is-failed {
  color: var(--app-danger-text);
  background: color-mix(in srgb, var(--app-danger) 10%, var(--app-card));
}
.verdict-stamp.is-running {
  color: var(--app-warn-text);
  background: color-mix(in srgb, var(--app-warn-accent) 14%, var(--app-card));
}
.verdict-stamp.is-unknown {
  color: var(--app-text-muted);
  background: var(--app-chip-bg);
}
.stamp-text {
  font-size: var(--fs-sm);
  line-height: var(--lh-sm);
  font-weight: 600;
  letter-spacing: 0.04em;
  padding-left: 0.04em; /* 抵消末字间距，视觉居中 */
}
.stamp-id {
  /* 记录号无需语义色：中性 muted 全对比度（原 accent 78% 透明仅 ~3:1） */
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
  font-size: var(--fs-2xs);
  color: var(--app-text-muted);
}

/* 结论数字：断言/步骤两组 mono 分数 */
.verdict-nums {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: var(--sp-4);
}
.vnum {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.vnum-label {
  font-size: var(--fs-xs);
  color: var(--app-text-muted);
  letter-spacing: 0.02em;
}
.vnum-value {
  font-size: var(--fs-xl);
  line-height: var(--lh-xl);
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--app-text);
  white-space: nowrap;
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}
.vnum-value .num-ok { color: var(--app-success-text); }
.vnum-value .num-bad { color: var(--app-danger-text); }
.vnum-value .sep {
  color: var(--app-text-faint);
  font-weight: 500;
  margin: 0 2px;
}
.vnum-divider {
  width: 1px;
  height: 30px;
  background: var(--app-border);
}

/* 迷你趋势：硬定高 68px（head 19 + svg 40 + 呼吸），杜绝任何子项把横带撑高 */
.summary-trend {
  height: 68px;
  min-width: 0;
  border-left: 1px solid var(--app-border);
  border-right: 1px solid var(--app-border);
  padding: 0 var(--sp-4);
}

/* 窄窗口：趋势降级隐藏（信息非关键），其余三列照常 */
@media (max-width: 1280px) {
  .summary-card :deep(.el-card__body) {
    grid-template-columns: auto auto auto;
  }
  .summary-trend {
    display: none;
  }
}

/* 右侧列：meta（上）+ 动作（下） */
.summary-side {
  justify-self: end;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
}

/* 上下文 meta：结构化单行（用例名 + 环境色点 + 等宽时间/耗时；省略号 + title 全文） */
.summary-meta {
  display: flex;
  align-items: center;
  gap: 10px;
  max-width: 360px;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  white-space: nowrap;
  overflow: hidden;
}
/* 用例名是 meta 里的主体，可压缩截断；其余片段保持完整 */
.meta-case {
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}

.summary-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-shrink: 0;
}

.body {
  flex: 1;
  display: grid;
  grid-template-columns: 360px 1fr;
  gap: var(--sp-3);
  min-height: 0;
  overflow: hidden;
}

.steps-card,
.detail-card {
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  display: flex;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
}

.steps-head {
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--app-text);
  margin-bottom: var(--sp-2);
  display: flex;
  align-items: center;
  justify-content: space-between;
}

/* 导航搜索框（与导出报告同构） */
.steps-search {
  margin-bottom: var(--sp-2);
}

/* ===== 失败摘要卡（与导出报告 fail-card 同构） ===== */
.fail-summary {
  flex-shrink: 0;
  border-left: 4px solid var(--app-danger);
}
.fail-summary :deep(.el-card__body) {
  padding: 0;
}
.fail-summary-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 10px 18px;
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--app-danger);
  background: color-mix(in srgb, var(--app-danger) 8%, transparent);
}
.fail-icon {
  font-size: var(--fs-md);
}
.fail-summary-item {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
  padding: 9px 18px;
  border-top: 1px solid var(--app-border);
  cursor: pointer;
  transition: background-color 0.15s var(--app-ease);
}
.fail-summary-item:hover {
  /* 失败列表的悬停保持中性底（原主色淡底会让失败语义跑色） */
  background: var(--app-hover);
}
.fs-idx {
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-danger);
  flex-shrink: 0;
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}
.fs-name {
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--app-text);
  /* 超长步骤名单行截断（title 悬浮全文），防摘要卡被撑高 */
  max-width: 40%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.fs-why {
  flex: 1;
  min-width: 200px;
  font-size: var(--fs-sm);
  color: var(--app-danger);
}
.fs-count {
  font-size: var(--fs-xs);
  color: var(--app-text-muted);
  flex-shrink: 0;
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}

.only-failed {
  font-weight: 400;
}

/* 失败断言行：浅红底 + 红色消息文字（失败原因是排障第一信息，不再弱化） */
:deep(.assert-fail-row) {
  background: color-mix(in srgb, var(--el-color-danger) 7%, transparent);
}
.fail-msg {
  color: var(--el-color-danger);
  font-size: var(--fs-sm);
}
/* 断言失败行实际值：结论红 + 加重（与期望值构成 diff 对比） */
.actual-bad {
  color: var(--app-danger-text);
  font-weight: 600;
}

.steps-scroll {
  flex: 1;
}

/* 步骤行：审计台账式紧凑行（发丝线分隔，选中态用 active 底，不改类名） */
.step-item {
  display: flex;
  gap: var(--sp-2);
  cursor: pointer;
  min-height: 34px;
  padding: 6px var(--sp-2);
  border-bottom: 1px solid var(--app-border);
  border-radius: 0;
  transition: background-color 0.15s var(--app-ease);
}

.step-item:last-child { border-bottom: none; }

.step-item:hover {
  background: var(--app-hover);
}

.step-item.active {
  background: var(--app-active);
}

.step-idx {
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text-muted);
  min-width: 28px;
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}

.step-main {
  flex: 1;
  min-width: 0;
}

.step-title {
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--app-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.step-sub {
  font-size: var(--fs-xs);
  color: var(--app-text-muted);
  margin-top: 2px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.step-tags {
  margin-top: 6px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.detail-head {
  margin-bottom: var(--sp-3);
  flex-shrink: 0;
}

/* 加密传输密文块：正文保持明文，密文另存折叠展示 */
.cipher-hint {
  font-size: var(--fs-sm);
  font-weight: 400;
  color: var(--app-text-muted, var(--el-text-color-secondary));
}
.cipher-pre {
  background: var(--app-canvas-bg);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  padding: 10px 12px;
  font-size: var(--fs-xs);
  line-height: var(--lh-xs);
  font-family: var(--app-font-mono, Consolas, monospace);
  max-height: 180px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-all;
  margin: 0;
}
/* 尝试历史折叠区（重试被顶替的失败快照；紧凑贴详情头，不与 tabs 抢空间） */
.retry-history {
  margin-bottom: 10px;
  border-top: none;
  border-bottom: 1px solid var(--app-border);
}
.retry-history-title {
  font-size: var(--fs-base);
  color: var(--app-warn-text);
}
.retry-item {
  padding: var(--sp-2) 10px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  margin-bottom: var(--sp-2);
}
.retry-item-head {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  margin-bottom: 4px;
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}
.retry-item-err {
  font-size: var(--fs-base);
  color: var(--app-danger-text);
  white-space: pre-wrap;
  word-break: break-all;
  margin-bottom: 4px;
}
.retry-item-resp {
  font-size: var(--fs-sm);
  color: var(--app-text);
  white-space: pre-wrap;
  word-break: break-all;
}
/* 徽标 tooltip 里的逐次失败行（app-tip 全局 popper 内，全局样式穿透） */
.app-tip .retry-tip-line {
  font-size: var(--fs-sm);
  line-height: var(--lh-sm);
}

.detail-title {
  font-size: var(--fs-lg);
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--app-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.detail-sub {
  margin-top: 4px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}

.detail-tabs {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

/* 右侧详情 Tab 内容区独立滚动，不再随整页滚 */
:deep(.detail-tabs .el-tabs__content) {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding-right: 4px;
}

.section {
  margin-bottom: var(--sp-4);
}

.section-title {
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--app-text);
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin-bottom: 6px;
}
.json-expand-btn {
  margin-left: auto;
  padding: 0 4px;
}
/* 请求/响应 JSON 视图：审计文档的附件框（画布底 + 发丝线，无阴影） */
.json-panel {
  background: var(--app-canvas-bg);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  padding: var(--sp-2) var(--sp-3);
  overflow: auto;
  max-height: 56vh;
}
/* 区块标题右侧的复制 icon（无其他右置按钮时由它推到行尾） */
.section-copy {
  margin-left: auto;
}

/* 单元格「值 + 复制」行：值可截断省略，复制 icon 不被挤压换行 */
.cell-copy-row {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}
.cell-copy-row .mono {
  flex: 0 1 auto;
  min-width: 0;
}

/* 提取值/规则原文展示（后置提取区复用） */
.pre-val {
  color: var(--app-text);
  max-width: 420px;
  vertical-align: middle;
}


.muted {
  color: var(--app-text-muted);
  font-size: var(--fs-sm);
}

.extract-fail {
  color: var(--app-danger-text);
  font-size: var(--fs-sm);
}

.mono {
  font-family: var(--app-font-mono);
  font-size: var(--fs-sm);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  display: inline-block;
  max-width: 100%;
}
/* 可点击展开的值单元格：截断内容点击弹窗看全量 */
.cell-expand {
  cursor: pointer;
  border-bottom: 1px dashed var(--app-border);
}
.cell-expand:hover {
  color: var(--el-color-primary);
}
/* 弹窗内对照 diff：置顶展示，与完整值之间留呼吸 */
.value-diff {
  margin-bottom: var(--sp-3);
}
/* 完整值展示区：复制 icon 悬停右上角，点击即复制所见内容 */
.value-pre-wrap {
  position: relative;
}
.value-pre-wrap .pre-copy {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 1;
  background: var(--app-bg);
  border-radius: var(--app-radius-xs, 4px);
}
.value-pre {
  font-family: var(--app-font-mono);
  font-size: var(--fs-sm);
  line-height: var(--lh-sm);
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 60vh;
  overflow: auto;
  margin: 0;
  background: var(--app-canvas-bg);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  padding: var(--sp-3);
}

.config-cell {
  max-height: 120px;
  overflow: auto;
}

:deep(.el-card__body) {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

/* 顶部摘要卡内容不撑满（避免趋势图卡被拉高） */
:deep(.summary-card .el-card__body) {
  flex: 0 0 auto;
}

:deep(.el-timeline-item__tail) {
  left: 6px;
}

:deep(.el-timeline-item__node) {
  cursor: pointer;
}

@media (prefers-reduced-motion: reduce) {
  .step-item,
  .fail-summary-item {
    transition: none;
  }
}
</style>
