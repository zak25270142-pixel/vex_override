<template>
  <div class="m-devices">
    <div class="m-devices__state" :class="backendState">
      <span class="m-devices__dot" />
      <span>{{ backendState === 'ok' ? `后端可达 · ${devices.length} 台设备`
        : backendState === 'slow' ? `后端较慢 · ${devices.length} 台设备`
        : backendState === 'offline' ? '后端不可达' : '未尝试' }}</span>
    </div>
    <div v-for="d in devices" :key="d.id" class="m-devices__card">
      <button type="button" class="m-devices__del" :title="`删除设备 ${d.name || d.id}`"
              :aria-label="`删除设备 ${d.name || d.id}`" :disabled="!backendUsable" @click="deleteDevice(d.id)">
        ×
      </button>
      <div class="m-devices__name">{{ d.name || d.id }}</div>
      <div class="m-devices__meta">{{ transportOf(d) }} · {{ d.connected ? '已连接' : d.status }}</div>
      <button class="m-devices__btn wire-btn" :class="selectedDeviceId === d.id ? 'wire-btn--danger' : 'wire-btn--accent'"
              :disabled="!backendUsable" @click="onDevice(d)">
        {{ selectedDeviceId === d.id ? '断开' : '连接' }}
      </button>
    </div>
    <p v-if="!devices.length" class="m-devices__empty">暂无设备，请先在右上角连接后端</p>
  </div>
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
.m-devices { padding: 12px; display: flex; flex-direction: column; gap: 10px; }
.m-devices__state { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 8px; font-size: 12px; }
.m-devices__dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; box-shadow: 0 0 6px currentColor; flex-shrink: 0; }
.m-devices__state.ok { color: var(--status-success); background: var(--success-soft, rgba(60,180,120,.12)); }
.m-devices__state.slow { color: var(--status-waiting); background: rgba(249, 199, 94, .14); }
.m-devices__state.offline { color: var(--status-danger); background: var(--danger-soft, rgba(220,80,80,.12)); }
.m-devices__state.idle { color: var(--text-muted); background: transparent; border: 1px dashed var(--border-subtle); }
.m-devices__card { position: relative; padding: 12px 38px 12px 12px; border: 1px solid var(--border-panel, rgba(127,127,127,.3)); border-radius: 10px; background: var(--surface-floating, rgba(127,127,127,.06)); }
.m-devices__del { position: absolute; top: 8px; right: 8px; display: inline-flex; align-items: center; justify-content: center; width: 24px; height: 24px; padding: 0; border: none; border-radius: 4px; background: var(--danger-soft); color: var(--status-danger); font-size: 17px; line-height: 1; cursor: pointer; }
.m-devices__del:disabled { opacity: .25; }
.m-devices__name { font-size: 15px; font-weight: 600; }
.m-devices__meta { font-size: 12px; opacity: .75; margin: 4px 0 10px; }
.m-devices__btn { width: 100%; padding: 8px; font-size: 14px; }
.m-devices__empty { font-size: 13px; opacity: .6; text-align: center; }
</style>
