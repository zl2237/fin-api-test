<template>
  <div class="home-page">
    <!-- 无项目：引导创建（首登主路径） -->
    <el-card v-if="!store.currentProjectId" shadow="never" class="card empty-project">
      <EmptyState description="还没有项目。创建一个项目，把要测的接口和用例装进来" :image-size="110">
        <el-button type="primary" @click="router.push('/projects')">创建项目</el-button>
        <el-button @click="openGuide">先看上手指南</el-button>
      </EmptyState>
    </el-card>

    <template v-else>
      <!-- ===== 欢迎条：问候 + 当前上下文 + 上次执行 + 主操作 ===== -->
      <section class="welcome">
        <div class="welcome-text">
          <h1 class="welcome-title">{{ greeting }}，{{ displayName }}<span class="welcome-project"> · {{ currentProjectName }}</span></h1>
          <p v-if="lastExec" class="welcome-sub">
            上次执行：{{ formatRelativeTime(lastExec.started_at) }} · {{ lastExec.case_name || `#${lastExec.case_id}` }}
            <span :class="['last-status', `is-${lastExec.status}`]">{{ statusText(lastExec.status) }}</span>
            <span v-if="lastExec.summary?.total">（{{ lastExec.summary.passed ?? 0 }}/{{ lastExec.summary.total }} 步通过）</span>
          </p>
          <p v-else class="welcome-sub">当前项目还没有执行记录</p>
        </div>
        <!-- 品牌 DAG 插画缩小版（与 favicon/登录页同视觉语言） -->
        <svg class="welcome-art" viewBox="0 0 150 100" fill="none" aria-hidden="true">
          <path d="M30 26 C 48 26, 44 50, 62 50" class="dag-edge" />
          <path d="M30 74 C 48 74, 44 50, 62 50" class="dag-edge" />
          <path d="M96 50 C 110 50, 106 26, 124 26" class="dag-edge" />
          <rect x="6" y="12" width="34" height="28" rx="2" class="dag-node" />
          <rect x="6" y="60" width="34" height="28" rx="2" class="dag-node" />
          <rect x="62" y="36" width="36" height="28" rx="2" class="dag-node dag-node-main" />
          <rect x="120" y="12" width="22" height="28" rx="2" class="dag-badge" />
          <path d="M126 24 l3.5 4.5 l6 -7.5" class="dag-check" />
        </svg>
      </section>

      <!-- ===== 统计行：当前项目概览（点击直达对应页面；语义化 <button> 保证键盘可达） ===== -->
      <!-- 数字滚动（微交互提示词 7）：加载后从 0 计数到目标值，reduce motion 直接落定 -->
      <section class="stats">
        <button type="button" class="stat" @click="router.push('/apis')">
          <b>{{ loading ? '…' : apiDisplay }}</b>
          <span>接口</span>
        </button>
        <button type="button" class="stat" @click="router.push('/cases')">
          <b>{{ loading ? '…' : caseDisplay }}</b>
          <span>用例</span>
        </button>
        <button type="button" class="stat" @click="router.push('/executions')">
          <b>{{ loading ? '…' : weekCountDisplay }}</b>
          <span>7 天执行</span>
        </button>
        <button type="button" class="stat" @click="router.push('/executions')">
          <b :class="{ 'is-pass': (weekStats.rate ?? 0) >= 90 }">{{ loading ? '…' : (weekRateDisplay === null ? '—' : weekRateDisplay + '%') }}</b>
          <span>7 天通过率</span>
        </button>
      </section>

      <!-- ===== 主区：最近执行 + 快速执行/指南 ===== -->
      <div class="workbench">
        <!-- 最近执行 -->
        <section class="panel">
          <header class="panel-head">
            <h3>最近执行</h3>
            <div class="panel-tools">
              <el-tooltip content="刷新" placement="top" popper-class="app-tip">
                <el-button text size="small" aria-label="刷新" @click="loadHome">
                  <el-icon><Refresh /></el-icon>
                </el-button>
              </el-tooltip>
              <el-button text type="primary" size="small" @click="router.push('/executions')">
                全部记录<el-icon class="go-icon"><ArrowRight /></el-icon>
              </el-button>
            </div>
          </header>

          <!-- 加载失败：内联错误块 + 重试（全局 .app-load-error） -->
          <div v-if="loadError" class="app-load-error">
            <el-icon><WarningFilled /></el-icon>
            <span>{{ loadError }}</span>
            <el-button size="small" @click="loadHome">重试</el-button>
          </div>

          <el-skeleton v-else-if="loading" :rows="8" animated class="skeleton-wrap" />

          <EmptyState
            v-else-if="!recentExecs.length"
            description="当前项目还没有执行记录"
            :image-size="80"
          >
            <el-button type="primary" @click="router.push('/cases')">去执行用例</el-button>
          </EmptyState>

          <!-- 卡片堆叠（微交互提示词 11）：顶层完整卡片，第 2/3 层缩放下移露边；
               点下层卡片翻到顶层（FLIP 平滑换位），点顶层进报告；更深层进入下方「更早」列表 -->
          <div v-else class="exec-deck">
            <TransitionGroup name="deck">
              <button
                v-for="(r, i) in deck"
                :key="r.id"
                v-show="i < 3"
                type="button"
                :class="['deck-card', `deck-depth-${Math.min(i, 2)}`, `is-${r.status}`, { 'deck-arrived': r.id === arrivedId }]"
                :style="{ zIndex: 10 - i }"
                :title="i === 0 ? '查看报告' : '点击翻到最前'"
                @click="onDeckCard(r)"
              >
                <span :class="['exec-dot', `is-${r.status}`]">
                  <el-icon v-if="isExecutionActive(r.status)" class="is-loading"><Loading /></el-icon>
                </span>
                <el-tooltip :content="r.case_name || `#${r.case_id}`" placement="top" popper-class="app-tip">
                  <span class="exec-name">{{ r.case_name || `#${r.case_id}` }}</span>
                </el-tooltip>
                <el-tooltip :content="r.env_name || `环境#${r.env_id}`" placement="top" popper-class="app-tip">
                  <span class="exec-env">{{ r.env_name || `环境#${r.env_id}` }}</span>
                </el-tooltip>
                <span class="exec-summary" :class="`is-${r.status}`">
                  {{ execSummaryText(r) }}
                </span>
                <el-tooltip :content="formatTime(r.started_at)" placement="top" popper-class="app-tip">
                  <span class="exec-time">{{ formatRelativeTime(r.started_at) }}</span>
                </el-tooltip>
                <!-- 执行编号：每条记录唯一。同名用例/同状态的数据（如批量跑「123」）
                     翻牌后名字状态全同，编号是唯一必变的可辨识差异 -->
                <span class="exec-id">#{{ r.id }}</span>
              </button>
            </TransitionGroup>
          </div>

          <!-- 更早的执行：堆叠第 4 层起以紧凑行速览（点击直达报告）；
               翻牌把某条翻到顶层后，被换下去的记录会回到这里 -->
          <template v-if="!loading && !loadError && deck.length > 3">
            <div class="earlier-head">更早</div>
            <div class="earlier-list">
              <button
                v-for="r in deck.slice(3)"
                :key="'row-' + r.id"
                type="button"
                class="exec-row"
                title="查看报告"
                @click="router.push(`/reports/${r.id}`)"
              >
                <span :class="['exec-dot', `is-${r.status}`]">
                  <el-icon v-if="isExecutionActive(r.status)" class="is-loading"><Loading /></el-icon>
                </span>
                <el-tooltip :content="r.case_name || `#${r.case_id}`" placement="top" popper-class="app-tip">
                  <span class="exec-name">{{ r.case_name || `#${r.case_id}` }}</span>
                </el-tooltip>
                <el-tooltip :content="r.env_name || `环境#${r.env_id}`" placement="top" popper-class="app-tip">
                  <span class="exec-env">{{ r.env_name || `环境#${r.env_id}` }}</span>
                </el-tooltip>
                <span class="exec-summary" :class="`is-${r.status}`">
                  {{ execSummaryText(r) }}
                </span>
                <el-tooltip :content="formatTime(r.started_at)" placement="top" popper-class="app-tip">
                  <span class="exec-time">{{ formatRelativeTime(r.started_at) }}</span>
                </el-tooltip>
                <span class="exec-id">#{{ r.id }}</span>
              </button>
            </div>
          </template>
        </section>

        <!-- 右栏：快速执行 + 指南入口 -->
        <div class="side-col">
          <section class="panel">
            <header class="panel-head">
              <h3>快速执行</h3>
              <el-button text type="primary" size="small" @click="router.push('/cases')">全部用例</el-button>
            </header>
            <div v-if="!recentCases.length" class="quick-empty">还没有执行过的用例，去 <el-button text type="primary" size="small" @click="router.push('/cases')">用例列表</el-button>运行一次</div>
            <ul v-else class="quick-list">
              <li v-for="c in recentCases" :key="c.id" class="quick-row">
                <el-tooltip :content="c.name" placement="top" popper-class="app-tip">
                  <span class="quick-name">{{ c.name }}</span>
                </el-tooltip>
                <el-button
                  link
                  type="primary"
                  size="small"
                  :loading="runningId === c.id"
                  :disabled="runningId !== null && runningId !== c.id"
                  @click="runCase(c)"
                >
                  <el-icon v-if="runningId !== c.id"><VideoPlay /></el-icon>运行
                </el-button>
              </li>
            </ul>
          </section>

          <section class="panel guide-panel">
            <header class="panel-head"><h3>上手指南</h3></header>
            <div class="guide-links">
              <el-button text type="primary" @click="openGuide">六步上手流程</el-button>
              <el-button text type="primary" @click="store.openCoreCapability('expression')">表达式语法</el-button>
              <el-button text type="primary" @click="store.openCoreCapability('assertion')">18 种断言</el-button>
            </div>
            <div class="guide-kbd">
              <span><kbd>Ctrl</kbd>/<kbd>⌘</kbd> + <kbd>K</kbd> 全局搜索</span>
              <span><kbd>Ctrl</kbd> + <kbd>Enter</kbd> 执行选中用例</span>
            </div>
          </section>
        </div>
      </div>
    </template>

    <!-- ===== 上手指南抽屉（自包含组件：v-model 显隐，首登自动展示与常量内聚） ===== -->
    <HomeGuideDrawer v-model="guideVisible" />
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowRight, Refresh, VideoPlay, Loading, WarningFilled } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { useAppStore } from '@/stores'
import { homeApi } from '@/api'
import type { HomeRecentExec } from '@/api'
import { formatTime, formatRelativeTime, execStatusText as statusText, execStatusType as statusTagType, isExecutionActive } from '@/utils/format'
import { quickRun, quickRunLocation, quickRunMessage } from '@/utils/runCase'
import { useCountUp } from '@/composables/useCountUp'
import EmptyState from '@/components/EmptyState.vue'
import HomeGuideDrawer from '@/components/HomeGuideDrawer.vue'

const router = useRouter()
const store = useAppStore()

// ===== 数据（单请求聚合：一个 /home/summary 替代旧的 4 个重列表全量拉取——
// GET /apis 全量字段表、testcases 全量 dag_config、executions limit=200） =====
const loading = ref(false)
const loadError = ref('')
const apiCount = ref(0)
const caseCount = ref(0)
const recentCases = ref<{ id: number; name: string }[]>([])
const recentExecs = ref<HomeRecentExec[]>([])

const displayName = computed(() => store.user?.name || store.user?.username || '用户')
const currentProjectName = computed(() => store.projects.find(p => p.id === store.currentProjectId)?.name || '当前项目')
const lastExec = computed(() => recentExecs.value[0])
const greeting = computed(() => {
  const h = new Date().getHours()
  if (h < 6) return '夜深了'
  if (h < 12) return '早上好'
  if (h < 14) return '中午好'
  if (h < 18) return '下午好'
  return '晚上好'
})

// 7 天执行量与通过率：聚合接口内的数据库端 group_by（全量口径）
const weekStats = ref<{ count: number; rate: number | null }>({ count: 0, rate: null })

// ===== 统计数字滚动（微交互提示词 7）：源值变化时从当前值续滚到新值 =====
// 通过率为 null（窗口内无执行）时不滚，模板显示「—」
const { display: apiDisplay } = useCountUp(apiCount)
const { display: caseDisplay } = useCountUp(caseCount)
const { display: weekCountDisplay } = useCountUp(computed(() => weekStats.value.count))
const { display: weekRateDisplay } = useCountUp(computed(() => weekStats.value.rate))

// ===== 最近执行卡片堆叠（微交互提示词 11）=====
// deck 是 recentExecs 的可重排视图：点下层卡片翻到最前（TransitionGroup FLIP）；
// 欢迎条「上次执行」仍读 recentExecs[0]（真实最近，不随翻牌变化）
const deck = ref<HomeRecentExec[]>([])
watch(recentExecs, (v) => { deck.value = [...v] })

// 翻到顶层后短暂高亮（arrivedId）：连续执行的记录内容常高度相似（同名用例/同状态），
// 没有到达反馈时翻牌视觉上像「没反应」——高亮一下明确告知已置顶
const arrivedId = ref<number | null>(null)
let arrivedTimer: ReturnType<typeof setTimeout> | null = null

/** 卡片摘要：进行中结果未出——排队中连总步数都还没有（卡面无状态文字，直接报状态）；
 *  执行中只报总步数；已结束报 通过数/总数。已结束却没有汇总数的（排队时被中断、登录就失败）同样只报状态：
 *  那个红色的「0/0」看起来像「一步都没通过」，其实是一步都没跑 */
function execSummaryText(r: HomeRecentExec): string {
  if (r.status === 'queued') return statusText(r.status)
  if (isExecutionActive(r.status)) return `${r.summary?.total ?? '?'} 步`
  if (r.summary?.total == null) return statusText(r.status)
  return `${r.summary.passed ?? 0}/${r.summary.total}`
}

function onDeckCard(r: HomeRecentExec) {
  const idx = deck.value.findIndex(d => d.id === r.id)
  if (idx > 0) {
    deck.value = [r, ...deck.value.slice(0, idx), ...deck.value.slice(idx + 1)]
    if (arrivedTimer) clearTimeout(arrivedTimer)
    arrivedId.value = r.id
    arrivedTimer = setTimeout(() => { arrivedId.value = null }, 900)
  } else {
    router.push(`/reports/${r.id}`)
  }
}

async function loadHome() {
  if (!store.currentProjectId) return
  loading.value = true
  loadError.value = ''
  try {
    const s = await homeApi.summary(store.currentProjectId)
    apiCount.value = s.api_count
    caseCount.value = s.case_count
    recentCases.value = s.recent_cases
    recentExecs.value = s.recent_execs
    weekStats.value = { count: s.stats.count, rate: s.stats.rate }
  } catch (e: any) {
    loadError.value = e?.message || '加载失败'
  } finally {
    loading.value = false
  }
}

// 项目切换即刷新工作台（immediate 兜底首次挂载时序）
watch(() => store.currentProjectId, () => { loadHome() }, { immediate: true })

// ===== 快速执行（候选=最近执行过的用例） =====
const runningId = ref<number | null>(null)
async function runCase(c: { id: number; name: string }) {
  runningId.value = c.id
  try {
    // 分流见 utils/runCase：未绑定数据集直达报告；绑定了数据集则全部绑定集各跑一次，
    // 到执行记录看结果（此前一律单次执行，绑定多套数据集的用例必然报错）
    const run = await quickRun(c.id)
    ElMessage.success(quickRunMessage(run))
    router.push(quickRunLocation(c.id, run))
  } catch (e: any) {
    ElMessage.error(e?.message || '执行失败')
  } finally {
    runningId.value = null
  }
}

// ===== 上手指南（显隐状态留父级供入口按钮使用；内容与首登逻辑内聚在 HomeGuideDrawer） =====
const guideVisible = ref(false)
function openGuide() {
  guideVisible.value = true
}
</script>

<style scoped>
.home-page {
  max-width: 1080px;
  margin: 0 auto;
  padding: var(--sp-4) var(--sp-5);
  background: var(--app-bg);
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.empty-project { border-radius: var(--app-radius); }

/* ===== 欢迎条：实底面板 + 左侧主色状态轨（页面唯一焦点，无阴影靠左轨给分量） ===== */
.welcome {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-6);
  padding: var(--sp-5) var(--sp-6);
  border-radius: var(--app-radius);
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-left: 3px solid var(--app-primary);
  overflow: hidden;
}
.welcome-text { min-width: 0; }
.welcome-title {
  font-size: var(--fs-2xl);
  line-height: var(--lh-2xl);
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--app-text);
  margin: 0 0 var(--sp-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.welcome-project { font-size: var(--fs-md); font-weight: 500; color: var(--app-text-muted); }
.welcome-sub {
  font-size: var(--fs-base);
  line-height: var(--lh-base);
  color: var(--app-text-muted);
  margin: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.welcome-art { flex-shrink: 0; width: 150px; height: 100px; }
/* 上次执行状态徽标（Welcome 副标题内；is-* 状态类由模板绑定） */
.last-status {
  font-size: var(--fs-sm);
  line-height: var(--lh-sm);
  font-weight: 500;
  padding: 0 6px;
  border-radius: var(--app-radius-sm);
  color: var(--app-text-muted);
  background: var(--app-chip-bg);
}
.last-status.is-success { color: var(--app-success-text); background: var(--app-success-bg); }
.last-status.is-failed,
.last-status.is-interrupted { color: var(--app-danger-text); background: var(--app-danger-bg); }
.last-status.is-queued,
.last-status.is-running { color: var(--app-warn-text); background: var(--app-warn-bg); }
.dag-node {
  fill: color-mix(in srgb, var(--app-primary) 8%, var(--app-card));
  stroke: var(--app-primary);
  stroke-width: 1.4;
}
.dag-node-main { fill: color-mix(in srgb, var(--app-primary) 16%, var(--app-card)); }
.dag-edge {
  stroke: var(--app-primary);
  stroke-width: 1.4;
  stroke-dasharray: 5 4;
  opacity: 0.6;
  fill: none;
}
.dag-badge { fill: var(--app-success); opacity: 0.18; }
.dag-check { stroke: var(--app-success); stroke-width: 2.2; stroke-linecap: round; stroke-linejoin: round; fill: none; }

/* ===== 统计行：台账条（单一面板 + 列间发丝线，无卡片盒子，Linear 式密度） ===== */
.stats {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
}
.stat {
  padding: var(--sp-3) var(--sp-5);
  min-height: 60px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 2px;
  cursor: pointer;
  border-radius: var(--app-radius-sm);
  transition: background-color 0.15s var(--app-ease);
}
.stat:hover {
  background: var(--app-hover);
}
.stat + .stat {
  border-left: 1px solid var(--app-border);
}
.stat b {
  font-size: var(--fs-2xl);
  line-height: var(--lh-2xl);
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--app-text);
  /* 机器数据 mono 身份：计数/百分比用等宽表格数字 */
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}
.stat b.is-pass { color: var(--app-success-text); }
.stat span {
  font-size: var(--fs-xs);
  line-height: var(--lh-xs);
  letter-spacing: 0.02em;
  color: var(--app-text-muted);
}
/* .stat / .deck-card / .exec-row 为语义化 <button>：清除浏览器默认按钮外观 */
.stat,
.deck-card,
.exec-row {
  appearance: none;
  font: inherit;
  color: inherit;
  text-align: left;
  background: transparent;
  border: none;
  width: 100%;
}
/* 键盘焦点可见（规范：focus-visible 焦点环） */
.stat:focus-visible,
.deck-card:focus-visible,
.exec-row:focus-visible {
  outline: 2px solid var(--app-primary);
  outline-offset: -2px;
}

/* ===== 主区两栏 =====
   两栏等高（grid 默认 stretch） */
.workbench {
  display: grid;
  grid-template-columns: 1.65fr 1fr;
  gap: var(--sp-3);
  align-items: stretch;
}
/* 面板走全局 .panel 基准（实底 + 发丝线 + 无阴影），此处只补布局 */
.panel {
  padding: var(--sp-3) var(--sp-4);
  min-width: 0; /* grid item：防行内长内容（环境名等）把列宽撑破 */
  display: flex;
  flex-direction: column;
}
.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: var(--sp-2);
  min-height: 28px;
}
.panel-head h3 {
  font-size: var(--fs-sm);
  line-height: var(--lh-sm);
  font-weight: 600;
  color: var(--app-text);
  margin: 0;
}
.panel-tools { display: flex; align-items: center; gap: 2px; }
.go-icon { margin-left: 2px; }

/* ===== 最近执行：卡片堆叠 =====
   顶层完整卡片，第 2/3 层缩放下移露边（透明度递减） */
.exec-deck {
  position: relative;
  height: 62px;
  flex-shrink: 0;
}
.deck-card {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 42px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 10px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  background: var(--app-card);
  cursor: pointer;
  font-size: var(--fs-base);
  line-height: var(--lh-base);
}
/* 卡面状态识别：左侧 4px 色条 + 状态色底。色条用 ::before 而非 border/box-shadow */
.deck-card::before {
  content: '';
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 4px;
  border-radius: calc(var(--app-radius-sm) - 1px) 0 0 calc(var(--app-radius-sm) - 1px);
  background: var(--app-border);
}
.deck-card.is-success {
  border-color: color-mix(in srgb, var(--app-success) 45%, var(--app-border));
  background: color-mix(in srgb, var(--app-success) 12%, var(--app-card));
}
.deck-card.is-success::before { background: var(--app-success); }
.deck-card.is-failed {
  border-color: color-mix(in srgb, var(--app-danger) 45%, var(--app-border));
  background: color-mix(in srgb, var(--app-danger) 12%, var(--app-card));
}
.deck-card.is-failed::before { background: var(--app-danger); }
.deck-card.is-queued,
.deck-card.is-running {
  border-color: color-mix(in srgb, var(--app-warn-accent) 60%, var(--app-border));
  background: color-mix(in srgb, var(--app-warn-accent) 16%, var(--app-card));
}
.deck-card.is-queued::before,
.deck-card.is-running::before { background: var(--app-warn-accent); }
/* 已中断：灰底取「被外力停下」之意，红条红字保留「未通过」 */
.deck-card.is-interrupted {
  border-color: color-mix(in srgb, var(--app-danger) 45%, var(--app-border));
  background: color-mix(in srgb, var(--app-text-faint) 10%, var(--app-card));
}
.deck-card.is-interrupted::before { background: var(--app-danger); }
.deck-card.is-terminated {
  border-color: color-mix(in srgb, var(--app-text-faint) 45%, var(--app-border));
  background: color-mix(in srgb, var(--app-text-faint) 8%, var(--app-card));
}
.deck-card.is-terminated::before { background: var(--app-text-faint); }
.deck-card:hover { border-color: color-mix(in srgb, var(--app-primary) 40%, var(--app-border)); }
.deck-depth-1 { transform: translateY(10px) scale(0.97); opacity: 0.8; }
.deck-depth-2 { transform: translateY(20px) scale(0.94); opacity: 0.6; }
/* TransitionGroup FLIP：点下层卡片换位时平滑滑到新层位（≤200ms，统一缓动） */
.deck-move {
  transition: transform 0.18s var(--app-ease), opacity 0.15s var(--app-ease);
}
/* 翻到顶层的到达高亮：主色描边（900ms 内由 JS 摘除 deck-arrived） */
.deck-card.deck-arrived {
  border-color: var(--app-primary);
}
@media (prefers-reduced-motion: reduce) {
  .deck-move { transition: none; }
  .stat { transition: none; }
  .exec-row { transition: none; }
  .quick-row { transition: none; }
}

/* ===== 更早的执行：堆叠第 4 层起的紧凑行（发丝线分隔） ===== */
.earlier-head {
  margin-top: var(--sp-3);
  padding-top: 10px;
  border-top: 1px solid var(--app-border);
  font-size: var(--fs-xs);
  color: var(--app-text-faint);
  flex-shrink: 0;
}
.earlier-list {
  flex: 1;
  min-height: 0;
  overflow: auto;
  margin-top: var(--sp-1);
}
.exec-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 36px;
  padding: 0 var(--sp-2);
  cursor: pointer;
  font-size: var(--fs-base);
  line-height: var(--lh-base);
  border-bottom: 1px solid var(--app-border);
  transition: background-color 0.15s var(--app-ease);
}
.exec-row:last-child { border-bottom: none; }
.exec-row:hover { background: var(--app-hover); }
.exec-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.exec-dot.is-success { background: var(--app-success); }
.exec-dot.is-failed { background: var(--app-danger); }
/* 已中断：空心红环（未填满＝没跑完），与失败的实心红点区分 */
.exec-dot.is-interrupted { background: transparent; box-shadow: inset 0 0 0 2px var(--app-danger); }
.exec-dot.is-queued,
.exec-dot.is-running { background: transparent; }
.exec-dot.is-queued .el-icon,
.exec-dot.is-running .el-icon { font-size: var(--fs-base); color: var(--app-warn-text); }
.exec-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--app-text);
}
.exec-env {
  flex-shrink: 0;
  max-width: 150px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  padding: 1px 6px;
}
.exec-summary {
  flex-shrink: 0;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}
.exec-summary.is-failed,
.exec-summary.is-interrupted { color: var(--app-danger-text); }
.exec-summary.is-success { color: var(--app-success-text); }
.exec-time {
  flex-shrink: 0;
  min-width: 64px;
  text-align: right;
  font-size: var(--fs-sm);
  color: var(--app-text-faint);
  font-variant-numeric: tabular-nums;
}
/* 执行编号：等宽数字右对齐 */
.exec-id {
  flex-shrink: 0;
  min-width: 34px;
  text-align: right;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
}

/* 右栏：min-width:0 斩断 grid min-content 传播；指南面板吸掉等高差量 */
.side-col { display: flex; flex-direction: column; gap: var(--sp-3); min-width: 0; }
.side-col .panel { width: 100%; }
/* 快速执行：页面唯一主操作面板，左侧主色轨给分量（不靠阴影） */
.side-col .panel:not(.guide-panel) { border-left: 3px solid var(--app-primary); }
.side-col .guide-panel { flex: 1; }
.guide-panel .guide-kbd { margin-top: auto; padding-top: 10px; }
.quick-list { list-style: none; margin: 0; padding: 0; min-width: 0; }
.quick-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  min-height: 36px;
  padding: 0 10px;
  border-bottom: 1px solid var(--app-border);
  min-width: 0;
  transition: background-color 0.15s var(--app-ease);
}
.quick-row:last-child { border-bottom: none; }
.quick-row:hover { background: var(--app-hover); }
.quick-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-base);
  color: var(--app-text);
}
.quick-empty { font-size: var(--fs-base); color: var(--app-text-muted); padding: var(--sp-2) 0; }

/* 指南面板 */
.guide-links { display: flex; flex-direction: column; align-items: flex-start; gap: 2px; }
.guide-kbd {
  margin-top: var(--sp-3);
  padding-top: 10px;
  border-top: 1px solid var(--app-border);
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
}
kbd {
  font-family: var(--app-font-mono);
  font-size: var(--fs-xs);
  background: var(--app-bg);
  border: 1px solid var(--app-border);
  border-bottom-width: 2px;
  border-radius: var(--app-radius-sm);
  padding: 0 5px;
  color: var(--app-text);
}

/* ===== 指南抽屉样式已随 HomeGuideDrawer 组件内聚 ===== */

/* ===== 窄屏 ===== */
@media (max-width: 960px) {
  .workbench { grid-template-columns: 1fr; }
  .stats { grid-template-columns: repeat(2, 1fr); }
  .stat:nth-child(odd) { border-left: none; }
  .welcome-art { display: none; }
}
</style>
