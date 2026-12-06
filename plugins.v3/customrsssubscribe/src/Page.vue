<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps({ api: { type: Object, required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['close'])
const labels = {
  success: '成功', failed: '失败', uncertain: '待确认', submitting: '处理中',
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
const failedQuery = ref(null)
const deleteItem = ref(null)
const deleteButton = ref(null)
const deleting = ref(false)
const deleteError = ref('')
const deleteNotice = ref('')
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
  failedQuery.value = null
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
    if (ticket === request) {
      failedQuery.value = query
      error.value = '历史读取失败，请重试。'
    }
  } finally {
    if (ticket === request) busy.value = false
  }
}

async function initialize() {
  const ticket = ++request
  busy.value = true
  error.value = ''
  failedQuery.value = null
  deleteItem.value = null
  deleteButton.value = null
  deleting.value = false
  deleteError.value = ''
  deleteNotice.value = ''
  applied.value = { ...defaults }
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

function itemName(item) {
  return item.kind === 'feed' ? item.feed_name : item.title
}

function askDelete(item, button) {
  deleteButton.value = button
  deleteItem.value = item
  deleteError.value = ''
  deleteNotice.value = ''
}

async function confirmDelete() {
  const item = deleteItem.value
  if (!item || deleting.value) return
  deleting.value = true
  deleteError.value = ''
  try {
    const response = await props.api.delete(`plugin/${props.pluginId}/history/${item.id}`, { feedback: 'silent' })
    if (deleteItem.value !== item) return
    const data = response?.data ?? response
    if (response?.success === false || data?.success !== true || !Number.isInteger(data.deleted) || data.deleted < 0) {
      throw new Error('删除响应无效')
    }
    deleteNotice.value = data.deleted ? `已删除 ${data.deleted} 条历史记录。` : '该历史记录已不存在。'
  } catch (reason) {
    if (deleteItem.value !== item) return
    deleteError.value = (reason?.response?.status ?? reason?.status) === 409
      ? '相关任务正在处理中，请稍后重试。' : '未能确认删除结果，请重试。'
    deleting.value = false
    return
  }
  deleting.value = false
  deleteItem.value = null
  await load({ ...applied.value })
}

function search() {
  if (deleteItem.value) return
  deleteNotice.value = ''
  load({ ...filters.value, search: (filters.value.search || '').trim(), status: filters.value.status || '',
    feed_id: filters.value.feed_id || '', page: 1 })
}
function timestamp(value) {
  const date = new Date(value)
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString()
}
function statusText(item) {
  const transfer = item.kind === 'transfer'
  if (item.status === 'success') {
    if (transfer) return '下载任务已恢复或已完成'
    return item.kind === 'feed' ? 'RSS 读取已恢复' : '已提交'
  }
  if (transfer && item.status === 'uncertain') return '恢复结果待确认'
  if (item.status !== 'failed') return labels[item.status] || item.status
  const failure = { transfer: '下载器任务出错', feed: 'RSS 读取失败' }[item.kind] || '下载失败'
  if (item.next_retry_at) return failure + (transfer ? ' · 等待恢复' : ' · 待重试')
  if (Number.isInteger(item.retry_count)) return failure + (transfer ? ' · 已停止自动恢复' : ' · 已停止重试')
  return failure
}
function transferStopped(item) {
  return item.kind === 'transfer' && item.status === 'failed' && !item.next_retry_at && /暂停|移除/.test(item.message || '')
}
function retryNote(item) {
  if (item.status === 'uncertain') return item.kind === 'transfer'
    ? '请在下载器中核对原任务的状态。' : '请先核对下载器中的任务，插件不会自动重发。'
  if (item.status === 'submitting') return '若长时间停留在处理中，请核对下载器中的任务。'
  if (item.status !== 'failed' || item.next_retry_at) return ''
  if (transferStopped(item)) return ''
  if (!Number.isInteger(item.retry_count)) return '此记录未保存重试计划。'
  if (item.retry_count === 0) return '已关闭自动重试。'
  if (item.attempts > item.retry_count) return '重试次数已用尽。'
  return '已停止自动重试。'
}
watch(() => props.pluginId, initialize, { immediate: true })
onBeforeUnmount(() => {
  ++request
  deleteItem.value = null
})
</script>

<template>
  <section class="rss-history">
    <header>
      <h2>订阅运行历史</h2>
      <VBtn variant="text" size="small" @click="emit('close')">关闭</VBtn>
    </header>
    <form class="filters" @submit.prevent="search">
      <VTextField v-model="filters.search" label="搜索标题、链接或订阅" clearable hide-details density="compact" />
      <VSelect v-model="filters.feed_id" label="RSS 订阅" :items="[{ id: '', name: '全部订阅' }, ...feeds]"
        item-title="name" item-value="id" hide-details density="compact" />
      <VSelect v-model="filters.status" label="运行状态" :items="[{ value: '', title: '全部状态' }, ...states]"
        hide-details density="compact" />
      <VBtn type="submit" variant="tonal" color="primary" :disabled="busy">查询</VBtn>
    </form>
    <VAlert v-if="error" type="error" variant="tonal" role="alert">
      {{ error }} <VBtn variant="text" size="small" @click="failedQuery ? load(failedQuery) : initialize()">重新加载</VBtn>
    </VAlert>
    <p v-else-if="busy" role="status">正在读取历史…</p>
    <p v-else-if="!rows.length" role="status">
      {{ applied.search || applied.status || applied.feed_id ? '没有符合条件的记录。' : '暂无运行记录。' }}
    </p>
    <p v-if="deleteNotice" role="status">{{ deleteNotice }}</p>
    <div v-if="rows.length && !error" class="entries">
      <div v-for="item in rows" :key="`${item.kind || 'download'}-${item.id}`" class="entry">
        <details>
          <summary>
            <strong>{{ itemName(item) }}</strong>
            <span><template v-if="item.kind !== 'feed'">{{ item.feed_name }} · </template>{{ statusText(item) }}</span>
            <time :datetime="item.updated_at">{{ timestamp(item.updated_at) }}</time>
          </summary>
          <dl>
            <template v-if="item.kind !== 'feed'">
              <dt>下载器</dt><dd>{{ item.downloader || '—' }}</dd>
              <dt>配置目录</dt><dd>{{ item.save_path || '由下载器决定' }}</dd>
              <dt>标签 / 分类</dt><dd>{{ item.tags || '—' }} / {{ item.category || '—' }}</dd>
              <dt>种子哈希</dt><dd>{{ item.torrent_hash || '—' }}</dd>
              <dt>下载链接</dt><dd>{{ item.url || '—' }}</dd>
            </template>
            <template v-else-if="item.url"><dt>RSS 地址</dt><dd>{{ item.url }}</dd></template>
            <template v-if="Number.isInteger(item.attempts)"><dt>尝试次数</dt><dd>{{ item.attempts }} 次（含首次）</dd></template>
            <template v-if="Number.isInteger(item.retry_count)"><dt>重试上限</dt><dd>{{ item.retry_count }} 次</dd></template>
            <template v-if="item.status === 'failed' && item.next_retry_at">
              <dt>{{ item.kind === 'transfer' ? '下次恢复' : '下次重试' }}</dt><dd><time :datetime="item.next_retry_at">{{ timestamp(item.next_retry_at) }}</time></dd>
            </template>
            <template v-else-if="retryNote(item)"><dt>重试说明</dt><dd>{{ retryNote(item) }}</dd></template>
            <template v-if="item.message">
              <dt>{{ transferStopped(item) ? '停止原因' : '说明' }}</dt>
              <dd>{{ item.message }}</dd>
            </template>
            <template v-if="item.attempt_log?.length">
              <dt>尝试记录</dt>
              <dd>
                <ol class="attempt-log">
                  <li v-for="entry in item.attempt_log" :key="entry.attempt">
                    第 {{ entry.attempt }} 次 · <time :datetime="entry.at">{{ timestamp(entry.at) }}</time>
                    <div>{{ entry.message }}</div>
                  </li>
                </ol>
              </dd>
            </template>
          </dl>
        </details>
        <VBtn variant="text" color="error" :disabled="busy || deleting" aria-haspopup="dialog"
          :aria-label="`删除「${itemName(item)}」的历史记录`" @click="askDelete(item, $event.currentTarget)">删除</VBtn>
      </div>
    </div>
    <VDialog :model-value="Boolean(deleteItem)" :activator="deleteButton" :open-on-click="false"
      :persistent="deleting" transition="fade-transition" max-width="440" aria-label="删除历史记录"
      @update:model-value="!$event && !deleting && (deleteItem = null)">
      <VCard v-if="deleteItem" class="delete-confirm">
        <h3>删除「{{ itemName(deleteItem) }}」的历史记录？</h3>
        <p v-if="deleteItem.kind === 'feed'">将删除这一次 RSS 读取记录，并取消对应的待重试计划。</p>
        <p v-else>将清除该种子在本插件中的历史和去重记录，包括其他 RSS 订阅中的关联记录。下次订阅匹配时可再次下载。下载器中已有的任务和文件会保留。</p>
        <VAlert v-if="deleteError" type="error" variant="tonal" role="alert">{{ deleteError }}</VAlert>
        <VCardActions>
          <VBtn variant="text" :disabled="deleting" @click="deleteItem = null">取消</VBtn>
          <VBtn variant="flat" color="error" :loading="deleting" :disabled="deleting" @click="confirmDelete">确认删除</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>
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
.entry { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; gap: 8px; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .15); }
.delete-confirm { padding: 20px; display: grid; gap: 12px; overflow-wrap: anywhere; }
.delete-confirm .v-card-actions { justify-content: flex-end; padding: 0; min-height: auto; }
summary { cursor: pointer; padding: 10px 0; overflow-wrap: anywhere; }
summary span, summary time { margin-inline-start: .7rem; font-size: .85rem; opacity: .8; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 4px 12px; margin: 0 0 12px; }
dd { margin: 0; overflow-wrap: anywhere; }
.attempt-log { list-style: none; padding: 0; }
.attempt-log li + li { margin-top: .5rem; }
@media (max-width: 650px) {
  .filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .filters > :first-child { grid-column: 1 / -1; }
  .filters > button { grid-column: 1 / -1; }
  summary time { display: block; margin-inline-start: 1rem; }
}
</style>
