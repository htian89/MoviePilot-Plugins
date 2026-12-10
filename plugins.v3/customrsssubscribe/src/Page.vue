<script setup>
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'

const props = defineProps({ api: { type: Object, required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['close'])
const labels = {
  success: '成功', failed: '失败', uncertain: '待确认', submitting: '处理中',
}
const allStates = { value: '', title: '全部状态' }
const favoriteStates = [allStates, ...Object.entries(labels).map(([value, title]) => ({ value, title }))]
const removed = { value: 'removed', title: '任务已自动移除' }
const replaySources = { cached: '已保存种子文件', magnet: '已保存磁力链接', link: '原下载链接（需仍然有效）' }
const historyStates = [allStates, { value: 'success', title: '已提交' }, removed]
const defaults = { search: '', status: '', feed_id: '', tag: '', category: '', page: 1, page_size: 50 }
const view = ref('history')
const isHistory = computed(() => view.value === 'history')
const statusOptions = computed(() => isHistory.value ? historyStates : favoriteStates)
const statusLabel = computed(() => isHistory.value ? '运行状态' : '收藏时的下载状态')
const queries = ref({})
const filters = computed(() => queries.value[view.value])
const feeds = ref([])
const tags = ref([])
const categories = ref([])
const rows = ref([])
const total = ref(0)
const ready = ref(false)
const busy = ref(false)
const error = ref('')
const deleteItem = ref(null)
const deleteButton = ref(null)
const deleting = ref(false)
const deleteError = ref('')
const deleteMode = ref('record')
const taskPreview = ref(null)
const deleteLabels = { record: '确认删除', task: '删除记录和任务', task_files: '删除记录、任务和文件' }
const taskDeleteReason = computed(() => {
  const item = deleteItem.value
  if (!item) return ''
  if (item.task_removed_at) return '该任务已自动移除，只能删除记录。'
  if (item.task_identity_unconfirmed) return '提交时未能确认下载器中的原任务，只能删除记录。'
  if (typeof item.torrent_hash !== 'string' || !/^(?:[a-f\d]{40}|[a-f\d]{64})$/i.test(item.torrent_hash.trim())) {
    return '缺少完整种子哈希，只能删除记录。'
  }
  if (!item.downloader || !Number.isSafeInteger(item.task_generation) || item.task_generation < 0) {
    return '缺少下载器或任务标识，只能删除记录。'
  }
  return ''
})
const needsTaskPreview = computed(() =>
  !!deleteItem.value?.needs_task_preview && deleteMode.value !== 'record' && !taskDeleteReason.value)
const confirmDisabled = computed(() => {
  if (deleting.value || (deleteMode.value !== 'record' && taskDeleteReason.value)) return true
  if (!needsTaskPreview.value) return false
  const status = taskPreview.value?.status
  return status !== 'present' && !(status === 'missing' && deleteMode.value === 'task')
})
const notice = ref('')
const actionError = ref('')
const pendingAction = shallowRef(null)
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / filters.value.page_size)))
const hasFilters = computed(() => Boolean(filters.value.search || filters.value.status || filters.value.feed_id || filters.value.tag || filters.value.category))
let request = 0
let previewRequest = 0
let searchTimer

function endpoint(path) {
  return `plugin/${props.pluginId}/${path}`
}

async function read(path, params) {
  const response = await props.api.get(endpoint(path), { params, feedback: 'silent' })
  if (response?.success === false) throw response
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
    rows.value = data.items.map(item => ({ ...item, detail_url: detailLink(item.detail_url) }))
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
  queries.value = { history: { ...defaults }, favorites: { ...defaults } }
  view.value = 'history'
  rows.value = []
  total.value = 0
  feeds.value = []
  tags.value = []
  categories.value = []
  try {
    const options = await read('history-options')
    if (ticket !== request) return
    feeds.value = options.feeds || []
    tags.value = options.tags || []
    categories.value = options.categories || []
    Object.assign(filters.value, options.query)
    if (!historyStates.some(state => state.value === filters.value.status)) filters.value.status = ''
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
    notice.value = `「${item.title}」${result}。`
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

function detailLink(value) {
  if (!value) return ''
  try {
    const url = new URL(value)
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) return url.href
  } catch {
    // Older records can contain a malformed or relative URL.
  }
  return ''
}

function askDelete(item, button) {
  deleteButton.value = button
  deleteMode.value = 'record'
  deleteItem.value = item
  deleteError.value = ''
  actionError.value = ''
  notice.value = ''
}

function safeApiDetail(reason) {
  const body = reason?.response?.data ?? reason?.data ?? reason?.response ?? reason
  const detail = body?.detail
  return typeof detail === 'string' && detail.trim() && !/[/?#&=%<>\\\r\n]/.test(detail) ? detail : ''
}

function deleteErrorMessage(reason, mode) {
  const detail = safeApiDetail(reason)
  if (detail) return detail
  if (mode !== 'record') return '未能确认删除结果，请先核对下载器中的任务和文件。'
  return (reason?.response?.status ?? reason?.status) === 409
    ? '相关任务正在处理中，请稍后重试。' : '未能确认删除结果，请重试。'
}

function previewFieldValid(value) {
  return typeof value === 'string' && value.trim() && !/(?:https?:\/\/|magnet:\?|[?&][^\s&=]+=)/i.test(value)
}

async function refreshTaskPreview() {
  const ticket = ++previewRequest
  taskPreview.value = null
  if (!needsTaskPreview.value) return
  const item = deleteItem.value
  deleteError.value = ''
  taskPreview.value = { status: 'loading' }
  try {
    const target = await read(`history/${item.id}/task`, { generation: item.task_generation })
    if (ticket !== previewRequest) return
    if (typeof target?.confirmation !== 'string' || !target.confirmation.trim() ||
        !['present', 'missing'].includes(target.status)) throw target
    if (target.status === 'present' && (
      !previewFieldValid(target.name) || !previewFieldValid(target.save_path) ||
      !Number.isSafeInteger(target.added_at) || target.added_at <= 0 ||
      !Number.isFinite(new Date(target.added_at * 1000).valueOf())
    )) {
      throw target
    }
    taskPreview.value = target
  } catch (reason) {
    if (ticket === previewRequest) {
      taskPreview.value = { status: 'error', message: safeApiDetail(reason) || '无法读取当前任务的信息，请检查下载器后重新核对。' }
    }
  }
}

async function confirmDelete() {
  const item = deleteItem.value
  const mode = deleteMode.value
  if (!item || confirmDisabled.value) return
  deleting.value = true
  deleteError.value = ''
  try {
    let url = endpoint(`history/${item.id}`)
    if (mode !== 'record') {
      const query = new URLSearchParams({ mode, generation: String(item.task_generation) })
      if (needsTaskPreview.value) query.set('confirmation', taskPreview.value.confirmation)
      url += `?${query}`
    }
    const response = await props.api.delete(url, { feedback: 'silent' })
    if (deleteItem.value !== item) return
    const data = response?.data ?? response
    if (response?.success === false || data?.success !== true || !Number.isInteger(data.deleted) || data.deleted < 0 ||
      (mode !== 'record' && !(data.deleted ? ['removed', 'missing'] : ['record_missing']).includes(data.task_status))) {
      throw response
    }
    notice.value = data.deleted ? `已删除 ${data.deleted} 条历史记录。` : '该历史记录已不存在。'
    if (mode !== 'record' && data.deleted) {
      if (data.task_status === 'missing') {
        notice.value += '下载器中未找到该任务。'
        if (mode === 'task_files') notice.value += '请到下载目录核实文件是否已删除。'
      } else {
        notice.value += mode === 'task' ? '已移除下载任务并保留文件。' : '已请求下载器移除任务并删除文件。'
      }
    }
  } catch (reason) {
    if (deleteItem.value !== item) return
    deleteError.value = deleteErrorMessage(reason, mode)
    if (needsTaskPreview.value) taskPreview.value = null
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
function recordTime(item) {
  return isHistory.value ? item.submitted_at || item.updated_at : item.updated_at
}
watch([deleteItem, needsTaskPreview], refreshTaskPreview, { flush: 'sync' })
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
      <VSelect :model-value="filters.tag || null" label="标签" :menu-props="selectMenu('标签')" :items="tags"
        clearable hide-details density="compact" :disabled="!ready" @update:model-value="changeFilter('tag', $event)" />
      <VSelect :model-value="filters.category || null" label="分类" :menu-props="selectMenu('分类')" :items="categories"
        clearable hide-details density="compact" :disabled="!ready" @update:model-value="changeFilter('category', $event)" />
      <VBtn type="button" variant="text" :disabled="!ready || !hasFilters" @click="resetFilters">重置筛选</VBtn>
    </form>
    <VAlert v-if="error" type="error" variant="tonal" role="alert">
      {{ error }} <VBtn variant="text" size="small" @click="ready ? load() : initialize()">重新加载</VBtn>
    </VAlert>
    <p v-else-if="busy" role="status">{{ isHistory ? '正在读取历史…' : '正在读取收藏…' }}</p>
    <p v-else-if="!rows.length" role="status">
      {{ hasFilters ? '没有符合条件的记录。' : isHistory ? '暂无已提交的下载。' : '暂无收藏。可在运行历史中收藏种子提交记录。' }}
    </p>
    <VAlert v-if="actionError" type="error" variant="tonal" role="alert">{{ actionError }}</VAlert>
    <p v-if="notice" role="status">{{ notice }}</p>
    <div v-if="rows.length && !error" class="entries">
      <div v-for="item in rows" :key="item.id" class="entry">
        <details>
          <summary>
            <strong>{{ item.title }}</strong>
            <span v-if="!isHistory">{{ item.feed_name }} · 收藏时{{ labels[item.status] || item.status }}</span>
            <span v-else>{{ item.feed_name }} · {{ item.task_removed_at ? removed.title : '已提交' }}</span>
            <time :datetime="recordTime(item)">{{ timestamp(recordTime(item)) }}</time>
          </summary>
          <dl>
            <dt>下载器</dt><dd>{{ item.downloader || '—' }}</dd>
            <dt>配置目录</dt><dd>{{ item.save_path || '由下载器决定' }}</dd>
            <dt>标签 / 分类</dt><dd>{{ item.tags || '—' }} / {{ item.category || '—' }}</dd>
            <dt>种子哈希</dt><dd>{{ item.torrent_hash || '—' }}</dd>
            <template v-if="isHistory && item.task_removed_at">
              <dt>自动移除时间</dt><dd><time :datetime="item.task_removed_at">{{ timestamp(item.task_removed_at) }}</time></dd>
            </template>
            <template v-if="!isHistory">
              <dt>重新下载来源</dt><dd>{{ replaySources[item.source_mode] || '来源待确认' }}</dd>
              <template v-if="item.created_at"><dt>收藏时间</dt><dd>{{ timestamp(item.created_at) }}</dd></template>
              <template v-if="item.replay_status">
                <dt>上次重新下载</dt><dd>{{ item.replay_message || labels[item.replay_status] || item.replay_status }}</dd>
              </template>
            </template>
          </dl>
        </details>
        <div class="entry-actions">
          <VBtn v-if="item.detail_url" :href="item.detail_url" target="_blank" rel="noopener noreferrer"
            variant="text" color="primary" size="small">种子详情</VBtn>
          <VBtn v-if="isHistory && !item.favorite_id"
            variant="text" color="primary" size="small" :loading="favoriteActionRunning(item, 'save')"
            :disabled="busy || !!pendingAction || deleting" :aria-label="`收藏「${item.title}」`"
            @click="favoriteAction(item, 'save')">收藏</VBtn>
          <VBtn v-if="!isHistory" variant="tonal" color="primary" size="small"
            :disabled="busy || !!pendingAction || !item.torrent_hash" :loading="favoriteActionRunning(item, 'redownload')"
            :aria-label="`重新下载「${item.title}」`" @click="favoriteAction(item, 'redownload')">重新下载</VBtn>
          <VBtn v-if="!isHistory || item.favorite_id" variant="text" size="small" :loading="favoriteActionRunning(item, 'remove')"
            :disabled="busy || !!pendingAction || deleting" :aria-label="`取消收藏「${item.title}」`"
            @click="favoriteAction(item, 'remove')">取消收藏</VBtn>
          <VBtn v-if="isHistory" variant="text" color="error" size="small" :disabled="busy || !!pendingAction || deleting" aria-haspopup="dialog"
            :aria-label="`删除「${item.title}」的历史记录`" @click="askDelete(item, $event.currentTarget)">删除</VBtn>
        </div>
        <small v-if="!isHistory && !item.torrent_hash" class="hash-note">缺少种子哈希，无法校验并重新下载。</small>
      </div>
    </div>
    <VDialog :model-value="Boolean(deleteItem)" :activator="deleteButton" :open-on-click="false"
      :persistent="deleting" transition="fade-transition" max-width="480" aria-label="删除历史记录"
      @update:model-value="!$event && !deleting && (deleteItem = null)">
      <VCard v-if="deleteItem" class="delete-confirm">
        <h3>删除「{{ deleteItem.title }}」的历史记录？</h3>
        <p>将清除该种子在各 RSS 订阅中的关联历史和去重记录。已收藏的种子会保留，下次订阅匹配时可再次下载。</p>
        <p>下载器：{{ deleteItem.downloader || '未记录' }}</p>
        <VRadioGroup v-model="deleteMode" aria-label="删除范围" density="compact" hide-details :disabled="deleting"
          @update:model-value="deleteError = ''">
          <VRadio value="record" label="仅删除记录" />
          <VRadio value="task" label="同时删除下载任务（保留文件）" :disabled="deleting || !!taskDeleteReason" />
          <VRadio value="task_files" label="同时删除下载任务和文件" :disabled="deleting || !!taskDeleteReason" />
        </VRadioGroup>
        <p v-if="taskDeleteReason">{{ taskDeleteReason }}</p>
        <VAlert v-else-if="deleteMode === 'task_files' && taskPreview?.status !== 'missing'" type="warning" variant="tonal">
          下载器将删除此任务的下载文件，操作不可撤销。其他共用这些文件的任务也可能无法继续做种。
        </VAlert>
        <p v-else-if="deleteMode === 'record'">保留下载器中的任务和文件。</p>
        <template v-if="needsTaskPreview">
          <p v-if="taskPreview?.status === 'loading'" role="status">正在核对下载器中的任务…</p>
          <template v-else-if="taskPreview?.status === 'present'">
            <p>这条旧记录缺少完整的任务创建凭据。请核对下载器中当前任务的信息，确认要删除的就是此任务。</p>
            <dl>
              <dt>任务名称</dt><dd>{{ taskPreview.name }}</dd>
              <dt>下载位置</dt><dd>{{ taskPreview.save_path }}</dd>
              <dt>添加时间</dt><dd>{{ timestamp(taskPreview.added_at * 1000) }}</dd>
            </dl>
          </template>
          <p v-else-if="taskPreview?.status === 'missing'" role="status">下载器中未找到该任务。{{ deleteMode === 'task_files' ? '无法通过下载器删除文件。' : '确认后将清除关联记录。' }}</p>
          <VAlert v-else-if="taskPreview?.message" type="error" variant="tonal" role="alert">{{ taskPreview.message }}</VAlert>
        </template>
        <VAlert v-if="deleteError" type="error" variant="tonal" role="alert">{{ deleteError }}</VAlert>
        <VBtn v-if="needsTaskPreview && (!taskPreview || taskPreview.status === 'error')" variant="tonal" @click="refreshTaskPreview">重新核对任务</VBtn>
        <VCardActions>
          <VBtn variant="text" :disabled="deleting" @click="deleteItem = null">取消</VBtn>
          <VBtn variant="flat" color="error" :loading="deleting" :disabled="confirmDisabled" @click="confirmDelete">{{ deleteLabels[deleteMode] }}</VBtn>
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
@media (max-width: 800px) {
  .filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .filters > :first-child { grid-column: 1 / -1; }
  .filters > button { grid-column: 1 / -1; }
  .entry { grid-template-columns: minmax(0, 1fr); gap: 0; }
  .entry-actions { justify-content: flex-end; }
  summary time { display: block; margin-inline-start: 1rem; }
}
</style>
