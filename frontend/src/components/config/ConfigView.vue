<template>
  <!-- 页面5：配置。当前只有按键映射一组，后续按组追加 section -->
  <div class="config">
    <KeyMapPanel variant="desktop">
      <template #title>
        <span class="config__title">按键与命令</span>
      </template>
    </KeyMapPanel>
  </div>
</template>

<script setup lang="ts">
import KeyMapPanel from '@/components/keys/KeyMapPanel.vue'
</script>

<style scoped>
.config {
  height: 100%;
  min-height: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  gap: 0;
}

/* 标题经 #title 插槽进按键面板头部；slot 内容带本组件 scopeId，样式留在这里 */
.config__title { font-size: 12px; font-weight: 700; letter-spacing: 0.12em; color: var(--text-secondary); }
</style>
