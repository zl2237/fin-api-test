<template>
  <div class="toolbox">
    <el-card shadow="never" class="main-card">
      <template #header>
        <div class="card-head">
          <span class="title">工具箱</span>
        </div>
      </template>
      <div class="tool-grid">
        <div
          v-for="t in TOOLS"
          :key="t.path"
          class="tool-card"
          role="link"
          :tabindex="0"
          @click="router.push(t.path)"
          @keydown.enter="router.push(t.path)"
        >
          <div class="tool-icon">
            <el-icon :size="22"><component :is="t.icon" /></el-icon>
          </div>
          <div class="tool-main">
            <div class="tool-name">{{ t.name }}</div>
            <div class="tool-desc">{{ t.desc }}</div>
          </div>
          <el-icon class="tool-arrow"><ArrowRight /></el-icon>
        </div>
      </div>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { useRouter } from 'vue-router'
import { ArrowRight } from '@element-plus/icons-vue'
import { TOOLS } from '@/constants/tools'

const router = useRouter()
</script>

<style scoped>
.toolbox {
  padding: var(--sp-4);
  height: 100%;
  overflow: auto;
  background: var(--app-bg);
}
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
  gap: 10px;
  flex-wrap: wrap;
}
.card-head .title {
  font-size: var(--fs-md);
  font-weight: 600;
  letter-spacing: -0.005em;
  color: var(--app-text);
}
.tool-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: var(--sp-3);
}
.tool-card {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: 14px 16px;
  background: var(--app-card);
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  cursor: pointer;
  transition: border-color 0.18s var(--app-ease), background 0.18s var(--app-ease);
}
.tool-card:hover,
.tool-card:focus-visible {
  border-color: var(--app-border-strong);
  background: var(--app-hover);
  outline: none;
}
.tool-card:focus-visible {
  border-color: var(--app-primary);
  box-shadow: inset 0 0 0 2px color-mix(in srgb, var(--app-primary) 45%, transparent);
}
.tool-icon {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: var(--app-radius-sm);
  color: var(--app-primary);
  background: color-mix(in srgb, var(--app-primary) 10%, transparent);
}
.tool-icon :deep(.el-icon) {
  font-size: 20px;
}
.tool-main {
  flex: 1;
  min-width: 0;
}
.tool-name {
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--app-text);
}
.tool-desc {
  margin-top: 2px;
  font-size: var(--fs-xs);
  line-height: var(--lh-xs);
  color: var(--app-text-muted);
  /* 两行截断：长描述不撑爆卡片 */
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.tool-arrow {
  flex-shrink: 0;
  color: var(--app-text-faint);
  transition: transform 0.18s var(--app-ease), color 0.18s var(--app-ease);
}
.tool-card:hover .tool-arrow {
  transform: translateX(3px);
  color: var(--app-primary);
}
@media (prefers-reduced-motion: reduce) {
  .tool-arrow,
  .tool-card {
    transition: none;
  }
}
</style>
