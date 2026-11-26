<template>
  <!-- 手机配置页：当前只有按键映射一组，面板内部是两列触屏网格 -->
  <section class="m-config">
    <header class="m-config__head">按键与命令</header>
    <KeyMapPanel variant="mobile" />
  </section>
</template>

<script setup lang="ts">
import KeyMapPanel from '@/components/keys/KeyMapPanel.vue'
</script>

<style scoped>
.m-config__head {
  flex: none;
  min-height: 30px;
  margin-bottom: 0;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--text-secondary);
}
</style>
