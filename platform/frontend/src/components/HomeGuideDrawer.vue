<template>
  <!-- 上手指南抽屉：从 Home 提取的自包含组件（defineModel 控制显隐；常量/首登逻辑/跳转全部内聚） -->
  <el-drawer v-model="visible" title="上手指南" size="480px" :close-on-click-modal="false">
    <div class="guide-body">
      <h4 class="guide-section">六步跑通第一个测试</h4>
      <ol class="guide-steps">
        <li v-for="(s, i) in guideSteps" :key="s.title">
          <span class="g-num" aria-hidden="true">{{ i + 1 }}</span>
          <div class="g-text">
            <b>{{ s.title }}</b>
            <p>{{ s.desc }}</p>
          </div>
          <el-button text type="primary" size="small" @click="router.push(s.to); visible = false">{{ s.go }}</el-button>
        </li>
      </ol>

      <h4 class="guide-section">核心能力</h4>
      <div class="guide-caps">
        <!-- 可跳转项用 button（键盘可达）；纯说明项用 div -->
        <template v-for="cap in guideCaps" :key="cap.title">
          <button
            v-if="cap.tab"
            type="button"
            class="cap-item clickable"
            @click="store.openCoreCapability(cap.tab)"
          >
            <b>{{ cap.title }}</b>
            <p>{{ cap.desc }}</p>
          </button>
          <div v-else class="cap-item">
            <b>{{ cap.title }}</b>
            <p>{{ cap.desc }}</p>
          </div>
        </template>
      </div>

      <h4 class="guide-section">容易踩的规则</h4>
      <div class="guide-caps">
        <!-- 只收「不知道就会做错」的隐含规则：界面不再各处常驻说明小字（界面约定） -->
        <div v-for="rule in guideRules" :key="rule.title" class="cap-item">
          <b>{{ rule.title }}</b>
          <p>{{ rule.desc }}</p>
        </div>
      </div>
    </div>
  </el-drawer>
</template>

<script setup lang="ts">
import { onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { useAppStore } from '@/stores'

/** 显隐由父级持有（v-model），首登自动展示逻辑在组件内部完成 */
const visible = defineModel<boolean>({ default: false })

const router = useRouter()
const store = useAppStore()

// ===== 首登自动展示一次（localStorage 记忆） =====
const GUIDE_SEEN_KEY = 'fin_home_guide_seen'
onMounted(() => {
  if (!localStorage.getItem(GUIDE_SEEN_KEY)) {
    visible.value = true
    localStorage.setItem(GUIDE_SEEN_KEY, '1')
  }
})

const guideSteps = [
  { title: '建一个项目', desc: '项目把一个系统的接口和用例装在一起，右上角随时切换', go: '去创建', to: '/projects' },
  { title: '配置环境', desc: '被测系统地址、登录账号、数据库连接，可即时测试连通性', go: '去配置', to: '/envs' },
  { title: '录入接口', desc: '手动新建或粘贴 cURL 自动识别，参数像填表格一样配置', go: '去录入', to: '/apis' },
  { title: '编排用例', desc: '画布上把接口连成流程，双击节点添加断言', go: '去编排', to: '/cases' },
  // 数据集为主流程的可选第五步：行数据承载各节点入参，多场景复制数据集切换
  { title: '调整数据（可选）', desc: '数据集行承载各节点入参，改参数值即参数化；多场景复制多个数据集切换执行', go: '去看看', to: '/datasets' },
  { title: '执行看报告', desc: '选环境点执行，每一步请求与校验结果全留档；支持编辑节点参数后重放', go: '去看', to: '/executions' },
]

const guideCaps = [
  { title: '执行方案', desc: '多条用例打包一次跑完：成员各配「多选数据集 × 执行次数」独立并行，可定时触发；跨系统依赖用融合用例串联', tab: null },
  { title: '数据集执行', desc: '数据集行承载各节点入参，改参数值即参数化；每个数据集一套数据，多场景切换执行', tab: 'dataset' as const },
  { title: '数据自动生成', desc: '随机单号、日期格式化、唯一 ID：参数来源选「函数」下拉挑选，无需手写表达式', tab: 'expression' as const },
  { title: '18 种结果校验', desc: 'JSONPath、状态码、DB 交叉校验、响应验签，支持失败重试', tab: 'assertion' as const },
  { title: '批量导入接口', desc: 'cURL 粘贴即用，HAR 抓包文件、Swagger 文档批量导入', tab: null },
]

// 与后端执行口径一一对应（services/request_sender.py、token_cache、persistence、files_center）；
// 改了这些行为要同步这里——冒烟脚本 scripts/ui_smoke.py 也守着其中几条
const guideRules = [
  { title: '请求方法决定参数去向', desc: 'GET / DELETE 的入参走查询串，POST / PUT / PATCH 走请求体；改了方法记得检查参数位置' },
  { title: '2xx 都算成功', desc: '不只 200：HTTP 200~299 都按成功记，真实状态码保留在步骤记录里' },
  { title: '批量执行用各自的环境', desc: '批量跑多个用例时每个严格用它自己绑定的环境，一个批次可以混环境' },
  { title: '密钥只显示 ******', desc: '环境里的口令、授权码等下发时被遮蔽；保存时保持 ****** 就是「不改」，只有填了新值才覆盖' },
  { title: '步骤记录有大小上限', desc: '请求 / 响应体超上限会被截断留标记：被截的请求体不能重放，也不进续跑的上下文' },
  { title: '文件删除删的是「一份引用」', desc: '同一内容传过几次就有几份引用：删一次只减一份，物理文件到最后一份被删时才移除' },
  { title: '删除前看清连带范围', desc: '删项目 / 用例 / 环境的确认框会列全一起删掉的东西（数据集、定时任务、执行记录等）' },
  { title: '环境配置先警告不拦截', desc: '保存时类型可疑（端口不是数字、键名不认识）照常保存，警告在保存后弹出提醒' },
]
</script>

<style scoped>
.guide-body { display: flex; flex-direction: column; gap: 6px; }
.guide-section { font-size: 14px; font-weight: 600; color: var(--app-text); margin: 8px 0 6px; }
.guide-steps { list-style: none; margin: 0; padding: 0; }
.guide-steps li {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 0;
  border-bottom: 1px solid var(--app-border);
}
.guide-steps li:last-child { border-bottom: none; }
.g-num {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: color-mix(in srgb, var(--app-primary) 12%, transparent);
  color: var(--app-primary);
  font-size: 12px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 1px;
}
.g-text { flex: 1; min-width: 0; }
.g-text b { font-size: 13px; font-weight: 600; color: var(--app-text); display: block; margin-bottom: 2px; }
.g-text p { font-size: 12px; line-height: 1.6; color: var(--app-text-muted); margin: 0; }
.guide-caps { display: flex; flex-direction: column; gap: 8px; }
.cap-item {
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-sm);
  padding: 10px 12px;
  font: inherit;
  color: inherit;
  text-align: left;
  width: 100%;
  background: transparent;
}
.cap-item.clickable { cursor: pointer; transition: border-color 0.15s; }
.cap-item.clickable:hover { border-color: color-mix(in srgb, var(--app-primary) 45%, var(--app-border)); }
.cap-item.clickable:focus-visible { outline: 2px solid var(--app-primary); outline-offset: -2px; }
.cap-item b { font-size: 13px; font-weight: 600; color: var(--app-text); display: block; margin-bottom: 3px; }
.cap-item p { font-size: 12px; line-height: 1.6; color: var(--app-text-muted); margin: 0; }
</style>
