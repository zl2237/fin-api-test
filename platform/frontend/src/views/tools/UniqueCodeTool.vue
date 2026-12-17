<template>
  <ToolPage title="不重复码生成">
    <div class="rule">
      <span class="lbl">字符种类</span>
      <div class="ctrl">
        <el-checkbox-group v-model="form.kinds" size="small">
          <el-checkbox v-for="k in KIND_OPTIONS" :key="k.value" :value="k.value">{{ k.label }}</el-checkbox>
        </el-checkbox-group>
        <el-input
          v-if="form.kinds.includes('custom')"
          v-model="form.custom"
          size="small"
          class="mono-input custom-input"
          maxlength="256"
          placeholder="输入参与生成的字符"
        />
      </div>

      <span class="lbl" />
      <div class="ctrl">
        <el-checkbox v-model="form.noAmbiguous" size="small">排除易混淆字符</el-checkbox>
        <HintTip :content="`剔除 ${AMBIGUOUS_LIST}`" />
      </div>

      <span class="lbl">长度</span>
      <div class="ctrl">
        <el-input-number v-model="form.length" :min="1" :max="MAX_LENGTH" size="small" class="num" controls-position="right" />
        <span class="lbl">前缀</span>
        <el-input v-model="form.prefix" size="small" class="mono-input affix" maxlength="32" placeholder="可选" />
        <span class="lbl">后缀</span>
        <el-input v-model="form.suffix" size="small" class="mono-input affix" maxlength="32" placeholder="可选" />
      </div>

      <span class="lbl">分组</span>
      <div class="ctrl">
        <el-checkbox v-model="form.groupOn" size="small">每</el-checkbox>
        <el-input-number v-model="form.groupSize" :min="1" :max="MAX_LENGTH" size="small" class="num" controls-position="right" :disabled="!form.groupOn" />
        <span class="lbl">位，分隔符</span>
        <el-input v-model="form.groupSep" size="small" class="mono-input sep" maxlength="8" :disabled="!form.groupOn" />
      </div>

      <span class="lbl">生成个数</span>
      <div class="ctrl">
        <el-input-number v-model="form.count" :min="1" :max="MAX_COUNT" size="small" class="num-wide" controls-position="right" />
        <el-checkbox v-model="form.dedupe" size="small" :disabled="!ledgerAvailable">跨批次去重</el-checkbox>
        <HintTip content="已生成的码记录在本浏览器，下次生成自动避开" />
        <div class="grow" />
        <!-- 账本读数只在去重开启时有意义：关着还显示「已记录」会让人误以为仍在记录 -->
        <template v-if="form.dedupe && ledgerSize > 0">
          <span class="muted">已记录 {{ ledgerSize.toLocaleString() }} 个</span>
          <el-button link type="danger" size="small" @click="clearLedger">清空记录</el-button>
        </template>
        <el-button size="small" @click="resetRule">重置</el-button>
        <el-button type="primary" size="small" :disabled="!!ruleError" @click="generate">生成</el-button>
      </div>

      <!-- 状态警示：只在异常态出现（规则非法 / 本地存储不可用 / 账本写过满），不属于常驻说明 -->
      <el-alert v-if="ruleError" class="span" type="error" :closable="false" show-icon :title="ruleError" />
      <el-alert
        v-else-if="form.dedupe && ledgerStatus === 'unavailable'"
        class="span"
        type="warning"
        :closable="false"
        show-icon
        title="当前环境不支持本地存储，只能保证批次内不重复"
      />
      <el-alert
        v-if="form.dedupe && ledgerStatus === 'full'"
        class="span"
        type="warning"
        :closable="false"
        show-icon
        :title="`去重记录已满，最早的 ${ledgerEvicted.toLocaleString()} 个码不再参与跨批次去重`"
      />

      <!-- 规则读数：随输入实时变化，替代静态说明文字 -->
      <div v-if="rule" class="readout span">
        <span>示例 <span class="mono sample">{{ sample }}</span></span>
        <span :title="charset">字符集 {{ charset.length }} 个 <span class="mono">{{ charsetPreview }}</span></span>
        <span>组合空间 {{ charset.length }}^{{ form.length }} {{ spaceOp }} {{ spaceText }}</span>
        <span v-if="usage !== null">本规则已生成 {{ usage.toLocaleString() }} 个</span>
      </div>
    </div>

    <template v-if="output.length">
      <div class="out-head">
        <span class="muted">共 {{ output.length.toLocaleString() }} 个</span>
        <el-select v-model="outFormat" size="small" class="fmt-select" aria-label="复制格式">
          <el-option v-for="f in FORMAT_OPTIONS" :key="f.value" :value="f.value" :label="f.label" />
        </el-select>
        <div class="grow" />
        <el-button size="small" @click="copyAll">复制全部</el-button>
        <el-button size="small" @click="download">下载</el-button>
        <el-button size="small" @click="output = []">清空结果</el-button>
      </div>
      <pre class="mono-pre">{{ outputText }}</pre>
    </template>
    <EmptyState v-else description="点「生成」批量产出不重复码" :image-size="50" />
  </ToolPage>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import ToolPage from './ToolPage.vue'
import HintTip from '@/components/HintTip.vue'
import EmptyState from '@/components/EmptyState.vue'
import { copyText } from '@/utils/clipboard'
import {
  AMBIGUOUS_CHARS, MAX_COUNT, MAX_LENGTH, SMALL_SPACE_LIMIT,
  countIssuedInSpace, formatCodes, formatSpace, generateUniqueCodes, parseRuleForm, resolveCharset,
  sampleRule, spaceSize, validateRule,
  type CharsetKind, type OutputFormat, type RuleForm, type UniqueCodeRule,
} from '@/utils/uniqueCode'
import { UniqueCodeLedger, getLedgerStorage, isLedgerKey, type LedgerStatus } from '@/utils/uniqueCodeLedger'

/** 上次使用的规则（localStorage 记忆）：常用规则不必每次重填 */
const RULE_KEY = 'toolbox:unique-code:rule'
const CHARSET_PREVIEW_LENGTH = 40

const KIND_OPTIONS: { value: CharsetKind; label: string }[] = [
  { value: 'digit', label: '数字' },
  { value: 'lower', label: '小写字母' },
  { value: 'upper', label: '大写字母' },
  { value: 'symbol', label: '符号' },
  { value: 'custom', label: '自定义' },
]
const FORMAT_OPTIONS: { value: OutputFormat; label: string }[] = [
  { value: 'newline', label: '每行一个' },
  { value: 'comma', label: '逗号分隔' },
  { value: 'space', label: '空格分隔' },
  { value: 'json', label: 'JSON 数组' },
]
const AMBIGUOUS_LIST = AMBIGUOUS_CHARS.split('').join(' ')

// ---------------------------------------------------------------------------
// 规则表单
// ---------------------------------------------------------------------------

function loadForm(): RuleForm {
  try {
    const raw = window.localStorage.getItem(RULE_KEY)
    return parseRuleForm(raw ? JSON.parse(raw) : null)
  } catch {
    return parseRuleForm(null)
  }
}

const form = ref<RuleForm>(loadForm())
watch(form, (v) => {
  try {
    window.localStorage.setItem(RULE_KEY, JSON.stringify(v))
  } catch {
    // 存储不可用：规则只在本次会话内保留
  }
}, { deep: true })

/** 规则编译结果：要么是可生成的规则，要么是给用户看的原因 */
const compiled = computed<{ rule: UniqueCodeRule } | { reason: string }>(() => {
  const res = resolveCharset({
    kinds: form.value.kinds,
    custom: form.value.custom,
    noAmbiguous: form.value.noAmbiguous,
  })
  if (!res.ok) return { reason: res.reason }
  const candidate: UniqueCodeRule = {
    charset: res.charset,
    length: form.value.length,
    prefix: form.value.prefix,
    suffix: form.value.suffix,
    groupSize: form.value.groupOn ? form.value.groupSize : 0,
    groupSep: form.value.groupSep,
  }
  const reason = validateRule(candidate)
  return reason ? { reason } : { rule: candidate }
})
const rule = computed<UniqueCodeRule | null>(() => ('rule' in compiled.value ? compiled.value.rule : null))
const ruleError = computed(() => ('rule' in compiled.value ? '' : compiled.value.reason))

const sample = computed(() => (rule.value ? sampleRule(rule.value) : ''))
const charset = computed(() => rule.value?.charset ?? '')
const charsetPreview = computed(() =>
  charset.value.length > CHARSET_PREVIEW_LENGTH ? `${charset.value.slice(0, CHARSET_PREVIEW_LENGTH)}…` : charset.value,
)
const space = computed(() => (rule.value ? spaceSize(rule.value.charset.length, rule.value.length) : 0n))
const spaceText = computed(() => formatSpace(space.value))
const spaceOp = computed(() => (space.value > 999999999n ? '≈' : '='))

// ---------------------------------------------------------------------------
// 跨批次去重账本
// ---------------------------------------------------------------------------

// 账本对象不纳入响应式（内含大集合，深层代理开销大且无意义）；读数单独同步成响应式
const ledger = new UniqueCodeLedger(getLedgerStorage())
const ledgerAvailable = ledger.available
const ledgerSize = ref(ledger.size)
const ledgerEvicted = ref(ledger.evictedCount)
const ledgerStatus = ref<LedgerStatus>(ledger.status)

function syncLedger() {
  ledgerSize.value = ledger.size
  ledgerEvicted.value = ledger.evictedCount
  ledgerStatus.value = ledger.status
}

/** 本规则已生成的个数。只有小码空间值得展示（大空间的占用读数没有信息量） */
const usage = computed(() => {
  if (!rule.value || !form.value.dedupe || ledgerSize.value === 0) return null
  if (space.value > BigInt(SMALL_SPACE_LIMIT)) return null
  return countIssuedInSpace(ledger.codes, rule.value)
})

/** 其他标签页改了账本：同步读数（生成前还会 reload，这里只为展示不失真） */
function onStorage(e: StorageEvent) {
  if (!isLedgerKey(e.key)) return
  ledger.reload()
  syncLedger()
}
onMounted(() => window.addEventListener('storage', onStorage))
onBeforeUnmount(() => window.removeEventListener('storage', onStorage))

// ---------------------------------------------------------------------------
// 生成 / 输出
// ---------------------------------------------------------------------------

const output = ref<string[]>([])
const outFormat = ref<OutputFormat>('newline')
const outputText = computed(() => formatCodes(output.value, outFormat.value))
const NO_ISSUED: ReadonlySet<string> = new Set()

function generate() {
  const r = rule.value
  if (!r) {
    ElMessage.warning(ruleError.value)
    return
  }
  const useLedger = form.value.dedupe && ledger.available
  if (useLedger) ledger.reload() // 以存储为准：别的标签页可能已经记过码
  const res = generateUniqueCodes(r, form.value.count, useLedger ? ledger.codes : NO_ISSUED)
  if (!res.ok) {
    ElMessage.error(res.reason)
    return
  }
  output.value = res.codes
  if (useLedger) {
    const { evictedNow } = ledger.append(res.codes)
    syncLedger()
    if (evictedNow > 0) {
      ElMessage.warning(`去重记录已满，最早的 ${evictedNow.toLocaleString()} 个码不再参与跨批次去重`)
    }
  }
}

function resetRule() {
  form.value = parseRuleForm(null)
}

async function clearLedger() {
  try {
    await ElMessageBox.confirm(
      `将清空本浏览器已记录的 ${ledgerSize.value.toLocaleString()} 个码，之后生成的码可能与它们重复`,
      '清空去重记录',
      // 平台未配置 EP 中文 locale：弹窗按钮文案需显式传，否则取消键显示英文 Cancel
      { type: 'warning', confirmButtonText: '清空', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  ledger.clear()
  syncLedger()
  ElMessage.success('已清空去重记录')
}

function copyAll() {
  copyText(outputText.value, `已复制 ${output.value.length.toLocaleString()} 个码`)
}

function download() {
  const blob = new Blob([outputText.value], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `unique_codes_${localStamp()}.${outFormat.value === 'json' ? 'json' : 'txt'}`
  link.click()
  URL.revokeObjectURL(url)
}

/** 文件名时间戳取本地时间（用户按文件名对得上号） */
function localStamp(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`
}
</script>

<style scoped>
.rule {
  display: grid;
  grid-template-columns: 64px minmax(0, 1fr);
  row-gap: var(--sp-3);
  align-items: center;
}
.span {
  grid-column: 1 / -1;
}
.lbl {
  font-size: var(--fs-base);
  color: var(--app-text-muted);
  white-space: nowrap;
}
.ctrl {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2) 10px;
  min-width: 0;
}
.grow {
  flex: 1;
}
.muted {
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
}
.mono {
  font-family: var(--app-font-mono, Consolas, monospace);
  font-variant-numeric: tabular-nums;
}
.mono-input :deep(.el-input__inner) {
  font-family: var(--app-font-mono, Consolas, monospace);
  font-variant-numeric: tabular-nums;
}
.num {
  width: 96px;
}
.num-wide {
  width: 120px;
}
.custom-input {
  width: 240px;
}
.affix {
  width: 120px;
}
.sep {
  width: 72px;
}
.readout {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  margin-top: 2px;
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  background: var(--app-canvas-bg);
  font-size: var(--fs-sm);
  color: var(--app-text-muted);
  font-variant-numeric: tabular-nums;
}
.readout .sample {
  color: var(--app-text);
  font-weight: 600;
}
.out-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin: var(--sp-4) 0 6px;
}
.fmt-select {
  width: 112px;
}
.mono-pre {
  margin: 0;
  padding: 10px var(--sp-3);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  background: var(--app-canvas-bg);
  font-size: var(--fs-sm);
  font-family: var(--app-font-mono, Consolas, monospace);
  font-variant-numeric: tabular-nums;
  line-height: var(--lh-md);
  /* 逗号/JSON 等单行格式需要折行；换行格式保持一行一个 */
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 460px;
  overflow: auto;
}
</style>
