<template>
  <div class="tool-page">
    <el-card shadow="never" class="main-card">
      <template #header>
        <div class="card-head">
          <router-link to="/tools" class="back-link" aria-label="返回工具箱">
            <el-icon><ArrowLeft /></el-icon>
          </router-link>
          <span class="title">{{ title }}</span>
          <span class="sub">{{ sub }}</span>
        </div>
      </template>
      <slot />
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { ArrowLeft } from '@element-plus/icons-vue'

defineProps<{ title: string; sub?: string }>()
</script>

<style scoped>
.tool-page {
  padding: var(--sp-4);
  height: 100%;
  overflow: auto;
  background: var(--app-bg);
}
/* 工具页容器：实底面板 + 发丝线，无阴影（浮层之外不留投影） */
.main-card {
  max-width: 1100px;
  margin: 0 auto;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  box-shadow: none;
}
.main-card :deep(.el-card__header) {
  padding: 10px 16px;
  border-bottom: 1px solid var(--app-border);
}
.main-card :deep(.el-card__body) {
  padding: var(--sp-4);
}
.card-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
/* 返回链接与基线对齐的图标竖直居中 */
.back-link {
  align-self: center;
  display: inline-flex;
  padding: 3px;
  border-radius: var(--app-radius-sm);
  color: var(--app-text-muted);
  transition: color 0.15s var(--app-ease), background 0.15s var(--app-ease);
}
.back-link:hover,
.back-link:focus-visible {
  color: var(--app-primary);
  background: var(--app-active);
  outline: none;
}
.card-head .title {
  font-size: var(--fs-md);
  font-weight: 600;
  letter-spacing: -0.005em;
  color: var(--app-text);
}
.card-head .sub {
  font-size: var(--fs-xs);
  color: var(--app-text-muted);
}
@media (prefers-reduced-motion: reduce) {
  .back-link {
    transition: none;
  }
}
</style>
