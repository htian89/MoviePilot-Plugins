<script setup>
import { onBeforeUnmount, ref, watch } from 'vue'
import { statusResult } from './schedule.mjs'

defineOptions({ inheritAttrs: false })
const props = defineProps({
  api: { type: Object, required: true },
  pluginId: { type: String, required: true },
})
const emit = defineEmits(['close'])
const rows = ref([])
const error = ref('')
const busy = ref(false)
let request = 0

async function load() {
  const current = ++request
  busy.value = true
  error.value = ''
  try {
    const response = await props.api.get(`plugin/${props.pluginId}/status`, { feedback: 'silent' })
    if (request !== current) return
    const data = statusResult(response)
    rows.value = data.rows
    error.value = data.error
  } catch (reason) {
    if (request === current) error.value = reason?.message || '账号状态读取失败，请重试。'
  } finally {
    if (request === current) busy.value = false
  }
}

watch(() => props.pluginId, () => {
  rows.value = []
  load()
}, { immediate: true })
onBeforeUnmount(() => { ++request })
</script>

<template>
  <section class="status-page" aria-label="Emby 播放时段状态">
    <header>
      <div><h2>账号播放状态</h2><p>下次切换时间按北京时间显示。</p></div>
      <VBtn variant="tonal" color="primary" size="small" prepend-icon="mdi-refresh" :loading="busy" @click="load">刷新</VBtn>
    </header>
    <div class="status-body" :aria-busy="busy">
      <VAlert v-if="error" type="error" variant="tonal" role="alert">
        {{ error }} <VBtn variant="text" size="small" @click="load">重试</VBtn>
      </VAlert>
      <p v-else-if="busy && !rows.length" role="status">正在读取账号状态…</p>
      <p v-else-if="!rows.length" role="status" class="empty">暂无受管账号或待恢复账号。</p>
      <table v-if="rows.length">
        <thead><tr><th scope="col">账号 / 服务器</th><th scope="col">当前状态</th><th scope="col">下次切换</th></tr></thead>
        <tbody>
          <tr v-for="(row, i) in rows" :key="i">
            <th scope="row"><strong>{{ row.name }}</strong><small>{{ row.server }}</small></th>
            <td>{{ row.state }}<small v-if="row.reason || row.message">{{ row.reason || row.message }}</small></td>
            <td>{{ row.next_change || '—' }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <footer><VBtn variant="text" @click="emit('close')">关闭</VBtn></footer>
  </section>
</template>

<style scoped>
.status-page {
  --line: rgba(var(--v-theme-on-surface), .15); --muted: rgba(var(--v-theme-on-surface), .7);
  min-width: 0; background: rgb(var(--v-theme-surface)); color: rgb(var(--v-theme-on-surface));
}
header, footer { display: flex; align-items: center; padding: 1rem 1.25rem; }
header { justify-content: space-between; gap: .75rem; border-bottom: 1px solid var(--line); }
h2 { margin: 0; font-size: 1.22rem; line-height: 1.4; }
header p, small { margin: .2rem 0 0; font-size: .8rem; color: var(--muted); }
.status-body { padding: .85rem 1.25rem; }
.empty { padding: 1rem .3rem; margin: 0; color: var(--muted); }
table { width: 100%; text-align: start; border-collapse: collapse; table-layout: fixed; }
th, td { text-align: start; overflow-wrap: anywhere; vertical-align: top; }
thead th { padding: .55rem .35rem; color: var(--muted); font-size: .79rem; font-weight: 500; }
tbody :is(th,td) { padding: .7rem .35rem; border-top: 1px solid var(--line); font-size: .88rem; }
tbody small { display: block; line-height: 1.5; font-weight: 400; }
footer { justify-content: flex-end; border-top: 1px solid var(--line); padding-block: .65rem; }
</style>
