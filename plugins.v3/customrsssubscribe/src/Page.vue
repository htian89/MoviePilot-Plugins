<script setup>
import { computed, ref, watch } from 'vue'

const props = defineProps({ api: { type: Object, required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['close'])
const labels = {
  success: '已提交', failed: '可重试', uncertain: '待确认', submitting: '处理中',
}
const states = Object.entries(labels).map(([value, title]) => ({ value, title }))
const defaults = { search: '', status: '', feed_id: '', page: 1, page_size: 50 }
const feeds = ref([])
const filters = ref({ ...defaults })
const applied = ref({ ...defaults })
const rows = ref([])
const total = ref(0)
const busy = ref(false)
const error = ref('')
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / applied.value.page_size)))
let request = 0

async function read(endpoint, params) {
  const response = await props.api.get(`plugin/${props.pluginId}/${endpoint}`, { params, feedback: 'silent' })
  if (response?.success === false) throw new Error('请求失败')
  return response?.data ?? response
}

async function load(query) {
  const ticket = ++request
  busy.value = true
  error.value = ''
  try {
    const data = await read('history', query)
    if (ticket !== request) return
    if (data?.error || !Array.isArray(data?.items)) throw new Error('无法读取历史')
    if (query.page > 1 && !data.items.length) {
      return load({ ...query, page: Math.min(query.page - 1, Math.max(1, Math.ceil(data.total / query.page_size))) })
    }
    applied.value = { ...query }
    rows.value = data.items
    total.value = data.total
  } catch {
    if (ticket === request) error.value = '历史读取失败，请重试。'
  } finally {
    if (ticket === request) busy.value = false
  }
}

async function initialize() {
  const ticket = ++request
  busy.value = true
  error.value = ''
  rows.value = []
  total.value = 0
  feeds.value = []
  filters.value = { ...defaults }
  try {
    const options = await read('history-options')
    if (ticket !== request) return
    feeds.value = options.feeds || []
    filters.value = { ...defaults, ...options.query }
    if (filters.value.feed_id && !feeds.value.some(f => f.id === filters.value.feed_id)) {
      feeds.value.push({ id: filters.value.feed_id, name: filters.value.feed_id })
    }
    await load({ ...filters.value })
  } catch {
    if (ticket === request) {
      error.value = '历史筛选项读取失败，请重试。'
      busy.value = false
    }
  }
}

function search() {
  load({ ...filters.value, search: (filters.value.search || '').trim(), status: filters.value.status || '',
    feed_id: filters.value.feed_id || '', page: 1 })
}
function timestamp(value) {
  const date = new Date(value)
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString()
}
watch(() => props.pluginId, initialize, { immediate: true })
</script>

<template>
  <section class="rss-history">
    <header>
      <h2>下载历史</h2>
      <VBtn variant="text" size="small" @click="emit('close')">关闭</VBtn>
    </header>
    <form class="filters" @submit.prevent="search">
      <VTextField v-model="filters.search" label="搜索标题、链接或订阅" clearable hide-details density="compact" />
      <VSelect v-model="filters.feed_id" label="RSS 订阅" :items="[{ id: '', name: '全部订阅' }, ...feeds]"
        item-title="name" item-value="id" hide-details density="compact" />
      <VSelect v-model="filters.status" label="提交状态" :items="[{ value: '', title: '全部状态' }, ...states]"
        hide-details density="compact" />
      <VBtn type="submit" variant="tonal" color="primary" :disabled="busy">查询</VBtn>
    </form>
    <VAlert v-if="error" type="error" variant="tonal" role="alert">
      {{ error }} <VBtn variant="text" size="small" @click="initialize">重新加载</VBtn>
    </VAlert>
    <p v-else-if="busy" role="status">正在读取历史…</p>
    <p v-else-if="!rows.length" role="status">
      {{ applied.search || applied.status || applied.feed_id ? '没有符合条件的记录。' : '暂无下载记录。' }}
    </p>
    <div v-if="rows.length" class="entries">
      <details v-for="item in rows" :key="item.id">
        <summary>
          <strong>{{ item.title }}</strong>
          <span>{{ item.feed_name }} · {{ labels[item.status] || item.status }}</span>
          <time :datetime="item.updated_at">{{ timestamp(item.updated_at) }}</time>
        </summary>
        <dl>
          <dt>下载器</dt><dd>{{ item.downloader }}</dd>
          <dt>配置目录</dt><dd>{{ item.save_path || '由下载器决定' }}</dd>
          <dt>标签 / 分类</dt><dd>{{ item.tags || '—' }} / {{ item.category || '—' }}</dd>
          <dt>种子哈希</dt><dd>{{ item.torrent_hash || '—' }}</dd>
          <dt>下载链接</dt><dd>{{ item.url }}</dd>
          <template v-if="item.message"><dt>说明</dt><dd>{{ item.message }}</dd></template>
        </dl>
      </details>
    </div>
    <footer>
      <VSelect v-model="filters.page_size" label="每页条数" :items="[...new Set([25, 50, 100, 200, filters.page_size])]"
        hide-details density="compact" @update:model-value="search" />
      <span>共 {{ total }} 条 · 第 {{ applied.page }} / {{ pageCount }} 页</span>
      <VBtn size="small" variant="text" :disabled="busy || applied.page <= 1"
        @click="load({ ...applied, page: applied.page - 1 })">上一页</VBtn>
      <VBtn size="small" variant="text" :disabled="busy || applied.page >= pageCount"
        @click="load({ ...applied, page: applied.page + 1 })">下一页</VBtn>
    </footer>
  </section>
</template>

<style scoped>
.rss-history { padding: clamp(14px, 3vw, 28px); display: grid; gap: 16px; }
header, footer { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
header { justify-content: space-between; }
h2, p { margin: 0; }
h2 { font-size: 1.2rem; }
.filters { display: grid; grid-template-columns: minmax(0, 2fr) repeat(2, minmax(0, 1fr)) auto; gap: 8px; align-items: center; }
footer > :first-child { flex: 0 1 7rem; }
footer > span { margin-inline-end: auto; }
details { border-bottom: 1px solid rgba(var(--v-theme-on-surface), .15); }
summary { cursor: pointer; padding: 10px 0; overflow-wrap: anywhere; }
summary span, summary time { margin-inline-start: .7rem; font-size: .85rem; opacity: .8; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 4px 12px; margin: 0 0 12px; }
dd { margin: 0; overflow-wrap: anywhere; }
@media (max-width: 650px) {
  .filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .filters > :first-child { grid-column: 1 / -1; }
  .filters > button { grid-column: 1 / -1; }
  summary time { display: block; margin-inline-start: 1rem; }
}
</style>
