<template>
  <el-tooltip :content="text" placement="top" popper-class="app-tip" :disabled="!truncated">
    <span ref="node" v-bind="$attrs" class="ellipsis-tip"><slot>{{ text }}</slot></span>
  </el-tooltip>
</template>

<script setup lang="ts">
/**
 * 可能被省略号截断的单行文字：真的被截断了，悬浮才给完整内容的提示。
 *
 * 能放多宽取决于侧栏宽度和字号（13px 下 220px 的侧栏只放得下 9 个汉字，窄屏 5 个），
 * 按字数猜「放不放得下」猜不准：此前写的是「不超过 12 个字就不提示」，结果 9～12 个字的名称
 * 被截断了却没有提示。这里直接量元素（内容宽度 > 可见宽度），文字变了、窗口变窄了都重量。
 */
import { onBeforeUnmount, onMounted, onUpdated, ref } from 'vue'

defineOptions({ inheritAttrs: false })   // class 等属性落到文字元素上，不落到提示组件上

defineProps<{ text: string }>()

const node = ref<HTMLElement | null>(null)
const truncated = ref(false)
let observer: ResizeObserver | undefined

function measure() {
  const el = node.value
  if (el) truncated.value = el.scrollWidth > el.clientWidth + 1
}

onMounted(() => {
  measure()
  if (node.value && typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(measure)      // 窗口变窄、侧栏收起时重量
    observer.observe(node.value)
  }
})
onUpdated(measure)                             // 文字变了重量
onBeforeUnmount(() => observer?.disconnect())
</script>

<style scoped>
.ellipsis-tip {
  display: inline-block;
  max-width: 100%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
