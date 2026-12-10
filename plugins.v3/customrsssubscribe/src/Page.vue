<script setup>
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'

const props = defineProps({ api: { type: Object, required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['close'])
const labels = {
  success: '成功', failed: '失败', uncertain: '待确认', submitting: '处理中',
}
const states = [{ value: '', title: '全部状态' }, ...Object.entries(labels).map(([value, title]) => ({ value, title }))]
const removed = { value: 'removed', title: '任务已自动移除' }
const replaySources = { cached: '已保存种子文件', magnet: '已保存磁力链接', link: '原下载链接（需仍然有效）' }
const kinds = [
  { value: '', title: '全部类型' }, { value: 'download', title: '种子提交' },
  { value: 'feed', title: 'RSS 读取' }, { value: 'transfer', title: '下载器任务' },
]
const defaults = { search: '', status: '', feed_id: '', page: 1, page_size: 50 }
const view = ref('history')
const isHistory = computed(() => view.value === 'history')
const statusOptions = computed(() => isHistory.value ? [...states, removed] : states)
const statusLabel = computed(() => isHistory.value ? '运行状态' : '收藏时的下载状态')
const queries = ref({})
const filters = computed(() => queries.value[view.value])
const feeds = ref([])
const rows = ref([])
const total = ref(0)
const ready = ref(false)
const busy = ref(false)
const error = ref('')
const deleteItem = ref(null)
const deleteButton = ref(null)
const deleting = ref(false)
const deleteError = ref('')
const notice = ref('')
const actionError = ref('')
const pendingAction = shallowRef(null)
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / filters.value.page_size)))
const hasFilters = computed(() => Boolean(filters.value.search || filters.value.status || filters.value.feed_id || filters.value.kind))
let request = 0
let searchTimer

function endpoint(path) {
  return `plugin/${props.pluginId}/${path}`
}

async function read(path, params) {
  const response = await props.api.get(endpoint(path), { params, feedback: 'silent' })
  if (response?.success === false) throw new Error('请求失败')
  return response?.data ?? response
}

async function load(page = filters.value.page) {
  clearTimeout(searchTimer)
  const ticket = ++request
  filters.value.page = page
  const query = { ...filters.value, search: filters.value.search.trim() }
  busy.value = true
  error.value = ''
  try {
    const data = await read(view.value, query)
    if (ticket !== request) return
    if (data?.error || !Array.isArray(data?.items) || !Number.isInteger(data.total) || data.total < 0) {
      throw new Error('列表响应无效')
    }
    if (page > 1 && !data.items.length) {
      return load(Math.min(page - 1, Math.max(1, Math.ceil(data.total / query.page_size))))
    }
    rows.value = data.items
    total.value = data.total
  } catch {
    if (ticket === request) error.value = isHistory.value ? '历史读取失败，请重试。' : '收藏读取失败，请重试。'
  } finally {
    if (ticket === request) busy.value = false
  }
}

async function initialize() {
  clearTimeout(searchTimer)
  const ticket = ++request
  ready.value = false
  busy.value = true
  error.value = ''
  deleteItem.value = null
  deleteButton.value = null
  deleting.value = false
  deleteError.value = ''
  notice.value = ''
  actionError.value = ''
  pendingAction.value = null
  queries.value = { history: { ...defaults, kind: '' }, favorites: { ...defaults } }
  view.value = 'history'
  rows.value = []
  total.value = 0
  feeds.value = []
  try {
    const options = await read('history-options')
    if (ticket !== request) return
    feeds.value = options.feeds || []
    Object.assign(filters.value, options.query)
    if (filters.value.feed_id && !feeds.value.some(f => f.id === filters.value.feed_id)) {
      feeds.value.push({ id: filters.value.feed_id, name: filters.value.feed_id })
    }
    queries.value.favorites.page_size = filters.value.page_size
    ready.value = true
    await load()
  } catch {
    if (ticket === request) {
      error.value = '历史筛选项读取失败，请重试。'
      busy.value = false
    }
  }
}

function changeView(next) {
  if (!ready.value || next === view.value || deleteItem.value) return
  view.value = next
  rows.value = []
  total.value = 0
  actionError.value = ''
  notice.value = ''
  load()
}

function changeFilter(key, value) {
  filters.value[key] = value ?? ''
  filters.value.page = 1
  notice.value = ''
  actionError.value = ''
  if (key !== 'search' || !value) return load(1)
  ++request
  busy.value = true
  error.value = ''
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => load(1), 300)
}

function resetFilters() {
  Object.assign(filters.value, defaults, { page_size: filters.value.page_size })
  if (isHistory.value) filters.value.kind = ''
  notice.value = ''
  actionError.value = ''
  load(1)
}

function selectMenu(label) {
  return { activatorProps: { 'aria-label': label } }
}

function favoriteActionRunning(item, action) {
  const pending = pendingAction.value
  return pending?.view === view.value && pending.id === item.id && pending.action === action
}

async function favoriteAction(item, action) {
  if (pendingAction.value || busy.value || deleteItem.value) return
  const pending = { view: view.value, id: item.id, action }
  pendingAction.value = pending
  notice.value = ''
  actionError.value = ''
  const options = { feedback: 'silent' }
  try {
    let response
    if (action === 'save') {
      response = await props.api.put(endpoint(`history/${item.id}/favorite`), null, options)
    } else if (action === 'remove') {
      const id = isHistory.value ? item.favorite_id : item.id
      response = await props.api.delete(endpoint(`favorites/${id}`), options)
    } else {
      response = await props.api.post(endpoint(`favorites/${item.id}/redownload`), null, options)
    }
    if (pendingAction.value !== pending) return
    const data = response?.data ?? response
    if (response?.success === false || data?.success !== true || (action === 'save' && !data.favorite_id)) {
      throw new Error('操作响应无效')
    }
    const result = action === 'save' ? '已收藏' : action === 'remove' ? '已取消收藏' : data.message || '已提交重新下载'
    notice.value = `「${itemName(item)}」${result}。`
  } catch (reason) {
    if (pendingAction.value !== pending) return
    const detail = reason?.response?.data?.detail
    actionError.value = typeof detail === 'string' ? detail : action === 'redownload'
      ? '未能确认重新下载结果，请先检查下载器中的任务。' : '收藏操作失败，请重试。'
  } finally {
    if (pendingAction.value === pending) {
      pendingAction.value = null
      await load()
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
  actionError.value = ''
  notice.value = ''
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
    notice.value = data.deleted ? `已删除 ${data.deleted} 条历史记录。` : '该历史记录已不存在。'
  } catch (reason) {
    if (deleteItem.value !== item) return
    deleteError.value = (reason?.response?.status ?? reason?.status) === 409
      ? '相关任务正在处理中，请稍后重试。' : '未能确认删除结果，请重试。'
    deleting.value = false
    return
  }
  deleting.value = false
  deleteItem.value = null
  await load()
}

function timestamp(value) {
  const date = new Date(value)
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString()
}
function statusText(item) {
  if (item.task_removed_at) return removed.title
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
  clearTimeout(searchTimer)
  pendingAction.value = null
  deleteItem.value = null
})
</script>

<template>
  <section class="rss-history">
    <header>
      <h2>RSS 订阅记录</h2>
      <VBtn variant="text" size="small" @click="emit('close')">关闭</VBtn>
    </header>
    <VTabs :model-value="view" aria-label="订阅记录视图" color="primary" @update:model-value="changeView">
      <VTab value="history" :disabled="!ready">运行历史</VTab>
      <VTab value="favorites" :disabled="!ready">收藏</VTab>
    </VTabs>
    <form class="filters" @submit.prevent="load(1)">
      <VTextField :model-value="filters.search" label="搜索标题、订阅、哈希等" clearable hide-details density="compact"
        :disabled="!ready" @update:model-value="changeFilter('search', $event)" @keydown.enter.prevent="load(1)" />
      <VSelect :model-value="filters.feed_id" label="RSS 订阅" :menu-props="selectMenu('RSS 订阅')" :items="[{ id: '', name: '全部订阅' }, ...feeds]"
        item-title="name" item-value="id" hide-details density="compact" :disabled="!ready" @update:model-value="changeFilter('feed_id', $event)" />
      <VSelect :model-value="filters.status" :label="statusLabel" :menu-props="selectMenu(statusLabel)"
        :items="statusOptions" hide-details density="compact" :disabled="!ready"
        @update:model-value="changeFilter('status', $event)" />
      <VSelect v-if="isHistory" :model-value="filters.kind" label="记录类型" :menu-props="selectMenu('记录类型')" :items="kinds" hide-details density="compact"
        :disabled="!ready" @update:model-value="changeFilter('kind', $event)" />
      <VBtn type="button" variant="text" :disabled="!ready || !hasFilters" @click="resetFilters">重置筛选</VBtn>
    </form>
    <VAlert v-if="error" type="error" variant="tonal" role="alert">
      {{ error }} <VBtn variant="text" size="small" @click="ready ? load() : initialize()">重新加载</VBtn>
    </VAlert>
    <p v-else-if="busy" role="status">{{ isHistory ? '正在读取历史…' : '正在读取收藏…' }}</p>
    <p v-else-if="!rows.length" role="status">
      {{ hasFilters ? '没有符合条件的记录。' : isHistory ? '暂无运行记录。' : '暂无收藏。可在运行历史中收藏种子提交记录。' }}
    </p>
    <VAlert v-if="actionError" type="error" variant="tonal" role="alert">{{ actionError }}</VAlert>
    <p v-if="notice" role="status">{{ notice }}</p>
    <div v-if="rows.length && !error" class="entries">
      <div v-for="item in rows" :key="`${item.kind || 'download'}-${item.id}`" class="entry">
        <details>
          <summary>
            <strong>{{ itemName(item) }}</strong>
            <span v-if="!isHistory">{{ item.feed_name }} · 收藏时{{ labels[item.status] || item.status }}</span>
            <span v-else><template v-if="item.kind !== 'feed'">{{ item.feed_name }} · </template>{{ statusText(item) }}</span>
            <time :datetime="item.updated_at">{{ timestamp(item.updated_at) }}</time>
          </summary>
          <dl>
            <template v-if="item.kind !== 'feed'">
              <dt>下载器</dt><dd>{{ item.downloader || '—' }}</dd>
              <dt>配置目录</dt><dd>{{ item.save_path || '由下载器决定' }}</dd>
              <dt>标签 / 分类</dt><dd>{{ item.tags || '—' }} / {{ item.category || '—' }}</dd>
              <dt>种子哈希</dt><dd>{{ item.torrent_hash || '—' }}</dd>
              <template v-if="isHistory"><dt>下载链接</dt><dd>{{ item.url || '—' }}</dd></template>
              <template v-if="!isHistory">
                <dt>重新下载来源</dt><dd>{{ replaySources[item.source_mode] || '来源待确认' }}</dd>
              </template>
              <template v-if="!isHistory && item.created_at"><dt>收藏时间</dt><dd>{{ timestamp(item.created_at) }}</dd></template>
              <template v-if="!isHistory && item.replay_status">
                <dt>上次重新下载</dt><dd>{{ item.replay_message || labels[item.replay_status] || item.replay_status }}</dd>
              </template>
            </template>
            <template v-else-if="item.url"><dt>RSS 地址</dt><dd>{{ item.url }}</dd></template>
            <template v-if="isHistory && item.task_removed_at">
              <dt>自动移除时间</dt><dd><time :datetime="item.task_removed_at">{{ timestamp(item.task_removed_at) }}</time></dd>
            </template>
            <template v-if="Number.isInteger(item.attempts)"><dt>尝试次数</dt><dd>{{ item.attempts }} 次（含首次）</dd></template>
            <template v-if="Number.isInteger(item.retry_count)"><dt>重试上限</dt><dd>{{ item.retry_count }} 次</dd></template>
            <template v-if="item.status === 'failed' && item.next_retry_at">
              <dt>{{ item.kind === 'transfer' ? '下次恢复' : '下次重试' }}</dt><dd><time :datetime="item.next_retry_at">{{ timestamp(item.next_retry_at) }}</time></dd>
            </template>
            <template v-else-if="isHistory && retryNote(item)"><dt>重试说明</dt><dd>{{ retryNote(item) }}</dd></template>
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
        <div class="entry-actions">
          <VBtn v-if="isHistory && (item.kind || 'download') === 'download' && !item.favorite_id"
            variant="text" color="primary" size="small" :loading="favoriteActionRunning(item, 'save')"
            :disabled="busy || !!pendingAction || deleting" :aria-label="`收藏「${itemName(item)}」`"
            @click="favoriteAction(item, 'save')">收藏</VBtn>
          <VBtn v-if="!isHistory" variant="tonal" color="primary" size="small"
            :disabled="busy || !!pendingAction || !item.torrent_hash" :loading="favoriteActionRunning(item, 'redownload')"
            :aria-label="`重新下载「${itemName(item)}」`" @click="favoriteAction(item, 'redownload')">重新下载</VBtn>
          <VBtn v-if="!isHistory || item.favorite_id" variant="text" size="small" :loading="favoriteActionRunning(item, 'remove')"
            :disabled="busy || !!pendingAction || deleting" :aria-label="`取消收藏「${itemName(item)}」`"
            @click="favoriteAction(item, 'remove')">取消收藏</VBtn>
          <VBtn v-if="isHistory" variant="text" color="error" size="small" :disabled="busy || !!pendingAction || deleting" aria-haspopup="dialog"
            :aria-label="`删除「${itemName(item)}」的历史记录`" @click="askDelete(item, $event.currentTarget)">删除</VBtn>
        </div>
        <small v-if="!isHistory && !item.torrent_hash" class="hash-note">缺少种子哈希，无法校验并重新下载。</small>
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
      <VSelect :model-value="filters.page_size" label="每页条数" :menu-props="selectMenu('每页条数')" :items="[...new Set([25, 50, 100, 200, filters.page_size])]"
        hide-details density="compact" :disabled="!ready" @update:model-value="changeFilter('page_size', $event)" />
      <span>共 {{ total }} 条 · 第 {{ filters.page }} / {{ pageCount }} 页</span>
      <VBtn size="small" variant="text" :disabled="busy || !!error || filters.page <= 1"
        @click="load(filters.page - 1)">上一页</VBtn>
      <VBtn size="small" variant="text" :disabled="busy || !!error || filters.page >= pageCount"
        @click="load(filters.page + 1)">下一页</VBtn>
    </footer>
  </section>
</template>

<style scoped>
.rss-history { padding: clamp(14px, 3vw, 28px); display: grid; gap: 16px; }
header, footer { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
header { justify-content: space-between; }
h2, p { margin: 0; }
h2 { font-size: 1.2rem; }
.filters { display: grid; grid-template-columns: minmax(12rem, 2fr) repeat(auto-fit, minmax(7.5rem, 1fr)); gap: 8px; align-items: center; }
footer > :first-child { flex: 0 1 7rem; }
footer > span { margin-inline-end: auto; }
.entry { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; gap: 8px; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .15); }
.entry-actions { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; padding-block: 5px; }
.hash-note { grid-column: 1 / -1; margin-bottom: 8px; }
.delete-confirm { padding: 20px; display: grid; gap: 12px; overflow-wrap: anywhere; }
.delete-confirm .v-card-actions { justify-content: flex-end; padding: 0; min-height: auto; }
summary { cursor: pointer; padding: 10px 0; overflow-wrap: anywhere; }
summary span, summary time { margin-inline-start: .7rem; font-size: .85rem; opacity: .8; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 4px 12px; margin: 0 0 12px; }
dd { margin: 0; overflow-wrap: anywhere; }
.attempt-log { list-style: none; padding: 0; }
.attempt-log li + li { margin-top: .5rem; }
@media (max-width: 800px) {
  .filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .filters > :first-child { grid-column: 1 / -1; }
  .filters > button { grid-column: 1 / -1; }
  .entry { grid-template-columns: minmax(0, 1fr); gap: 0; }
  .entry-actions { justify-content: flex-end; }
  summary time { display: block; margin-inline-start: 1rem; }
}
</style>
