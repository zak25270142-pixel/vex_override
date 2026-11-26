<template>
  <section class="devices">
    <header class="devices__head">
      <span class="devices__title">设备</span>
      <span class="devices__state" :class="`is-${backendState}`">
        <span class="devices__state-dot" />
        {{ backendState === 'ok' ? `后端可达 · 已登记 ${devices.length} 台设备`
          : backendState === 'slow' ? `后端响应较慢 · 已登记 ${devices.length} 台设备`
          : backendState === 'offline' ? '后端不可达'
          : '未尝试' }}
      </span>
    </header>
    <div class="devices__panel">
      <p v-if="!devices.length" class="devices__empty">暂无设备</p>
      <div v-for="d in devices" :key="d.id" class="device" :class="{ 'device--active': selectedDeviceId === d.id }">
        <div class="device__info">
          <div class="device__name">{{ d.name || d.id }}</div>
          <div class="device__meta">
            <span>连接方式：{{ transportOf(d) }}</span>
            <span>状态：{{ d.connected ? '已连接' : d.status }}</span>
            <span>ID：{{ d.id }}</span>
          </div>
        </div>
        <button class="device__btn wire-btn" :class="selectedDeviceId === d.id ? 'wire-btn--danger' : 'wire-btn--accent'"
                :disabled="!backendUsable" @click="onDevice(d)">
          {{ selectedDeviceId === d.id ? '断开' : '连接' }}
        </button>
        <button type="button" class="device__del" :title="`删除设备 ${d.name || d.id}`"
                :aria-label="`删除设备 ${d.name || d.id}`" :disabled="!backendUsable" @click="deleteDevice(d.id)">
          ×
        </button>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import {
  backendState, backendUsable, devices, selectedDeviceId, connectDevice, disconnectDevice, deleteDevice,
} from '@/stores/globle'
import type { DeviceInfo } from '@/stores/globle'

function transportOf(d: DeviceInfo): string {
  const link = d.transport ?? '未知'
  return d.peer ? `${link} ${d.peer[0]}:${d.peer[1]}` : link
}
async function onDevice(d: DeviceInfo): Promise<void> {
  if (selectedDeviceId.value === d.id) await disconnectDevice()
  else await connectDevice(d.id)
}
</script>

<style scoped>
.devices { padding: 0; height: 100%; min-height: 0; display: flex; flex-direction: column; }
.devices__head { flex: none; display: flex; align-items: flex-end; gap: 14px; padding: 0 4px 3px; }
.devices__title { font-size: 12px; font-weight: 700; letter-spacing: 0.12em; color: var(--text-secondary); }
.devices__panel { flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 10px; padding: 10px; border: var(--border-panel); border-radius: var(--radius); background: var(--surface-panel); }
/* 框外小字注解：只留圆点和文字色，不画第二层底框 */
.devices__state { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; }
.devices__state-dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; box-shadow: 0 0 6px currentColor; flex-shrink: 0; }
.devices__state.is-ok { color: var(--status-success); }
.devices__state.is-slow { color: var(--status-waiting); }
.devices__state.is-offline { color: var(--status-danger); }
.devices__state.is-idle { color: var(--text-muted); }
.devices__empty { font-size: 13px; opacity: .6; }
.device { position: relative; display: flex; align-items: center; gap: 12px; padding: 12px 36px 12px 12px; border: 1px solid var(--border-panel, rgba(127,127,127,.3)); border-radius: 10px; background: var(--surface-floating, rgba(127,127,127,.06)); }
.device--active { border-color: var(--accent, #4a9); }
.device__info { flex: 1; min-width: 0; }
.device__name { font-size: 14px; font-weight: 600; margin-bottom: 4px; }
.device__meta { display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; opacity: .75; }
.device__btn { padding: 6px 16px; font-size: 13px; }
/* 删除图标：hover / 键盘聚焦才露出，位置常驻不出错；触屏设备常显 */
.device__del { position: absolute; top: 50%; right: 8px; transform: translateY(-50%); display: inline-flex; align-items: center; justify-content: center; width: 20px; height: 20px; padding: 0; opacity: 0; border: none; border-radius: 3px; background: var(--danger-soft); color: var(--status-danger); font-size: 15px; line-height: 1; cursor: pointer; transition: opacity .12s, background .12s; }
.device:hover .device__del, .device:focus-within .device__del { opacity: 1; }
.device__del:hover:not(:disabled) { background: var(--status-danger); color: #fff; }
.device:hover .device__del:disabled, .device:focus-within .device__del:disabled { opacity: .25; cursor: default; }
@media (hover: none) { .device__del { opacity: .8; } }
</style>
