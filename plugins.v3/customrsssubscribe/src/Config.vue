<script setup>
import { computed, getCurrentInstance, nextTick, onBeforeUnmount, ref, toRaw, watch } from 'vue'
import { createFeed, dailyTimeError, feedErrors, feedHostname, feedTags, readConfig, refreshLabel, runFeedback, saveConfig } from './feedConfig.mjs'

defineOptions({ inheritAttrs: false })
const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) },
  api: { type: Object, required: true },
  pluginId: { type: String, required: true },
})
const emit = defineEmits(['save', 'close'])
const prefix = `rss-config-${getCurrentInstance().uid}`
const root = ref(null)
const draft = ref(null)
const original = ref('')
const loadError = ref('')
const options = ref([])
const formWarning = ref('')
const openId = ref(null)
const attemptedSave = ref(false)
const confirmation = ref(null)
const runs = ref(new Map())
let lastSent

watch(() => props.initialConfig, model => {
  // The host echoes the save payload into this prop before the PUT completes.
  if (toRaw(model) === lastSent) return
  runs.value.clear()
  options.value = (Array.isArray(model?.downloader_options) ? model.downloader_options : [])
    .filter(option => typeof option?.name === 'string' && option.name)
  formWarning.value = model?.form_error || ''
  openId.value = null
  attemptedSave.value = false
  confirmation.value = null
  try {
    draft.value = readConfig(model)
    original.value = JSON.stringify(draft.value)
    loadError.value = ''
  } catch (error) {
    draft.value = null
    loadError.value = error.message
  }
}, { immediate: true })

const dirty = computed(() => draft.value && JSON.stringify(draft.value) !== original.value)
const activeCount = computed(() => draft.value?.feeds.filter(feed => feed.enabled).length || 0)
const canRebuild = computed(() => props.initialConfig && Object.hasOwn(props.initialConfig, 'feeds'))
const errors = computed(() => attemptedSave.value && draft.value
  ? new Map(draft.value.feeds.map(feed => [feed.id, feedErrors(feed)])) : new Map())
const timeError = computed(() => attemptedSave.value && draft.value ? dailyTimeError(draft.value.daily_time) : '')
const field = { variant: 'outlined', density: 'comfortable', hideDetails: 'auto', mobileLayout: false }

const savedConfig = computed(() => original.value ? JSON.parse(original.value) : null)
const runBlocks = computed(() => {
  const saved = savedConfig.value
  const savedFeeds = new Map(saved?.feeds.map(feed => [feed.id, feed]))
  const blocks = new Map()
  for (const feed of draft.value?.feeds || []) {
    const prior = savedFeeds.get(feed.id)
    let reason = ''
    if (!prior) reason = '保存此订阅后可执行。'
    else if (draft.value.enabled !== saved.enabled || draft.value.notify !== saved.notify ||
      JSON.stringify(feed) !== JSON.stringify(prior)) reason = '请先保存修改，再执行此订阅。'
    else if (!saved.enabled) reason = '启用自动下载后可执行。'
    if (reason) blocks.set(feed.id, reason)
  }
  return blocks
})
watch(() => props.pluginId, () => runs.value.clear())
onBeforeUnmount(() => runs.value.clear())

async function runFeed(feed) {
  const id = feed.id
  if (!id || runBlocks.value.has(id) || runs.value.get(id)?.pending) return
  const pending = Symbol()
  runs.value.set(id, { pending, text: '正在读取订阅并处理匹配条目…' })
  let result
  try {
    const query = new URLSearchParams({ feed_id: id })
    const response = await props.api.post(`plugin/${props.pluginId}/run?${query}`, null,
      { feedback: 'silent', timeout: 300000 })
    result = runFeedback(response, id)
  } catch {
    result = { type: 'error', text: '未收到执行结果，请先在运行历史或插件日志中核对。' }
  }
  if (runs.value.get(id)?.pending === pending) runs.value.set(id, result)
}

function downloaderType(feed) {
  return String(options.value.find(option => option.name === feed.downloader)?.type || '').toLowerCase()
}
function downloaderItems(feed) {
  const items = options.value.map(option => ({ title: option.name, value: option.name }))
  if (feed.downloader && !items.some(item => item.value === feed.downloader)) {
    items.push({ title: `${feed.downloader}（当前不可用）`, value: feed.downloader, props: { disabled: true } })
  }
  return items
}
const openFeed = computed(() => draft.value?.feeds.find(item => item.id === openId.value))
const openQb = computed(() => {
  const feed = openFeed.value
  return feed && downloaderType(feed) === 'qbittorrent' ? feed.downloader : ''
})
const previewInput = computed(() => {
  const feed = openFeed.value
  if (!feed) return null
  return {
    url: (feed.url || '').trim(), proxy: feed.proxy, use_site_ua: feed.use_site_ua,
    whitelist: feed.whitelist.map(word => word.trim()).filter(Boolean),
    blacklist: feed.blacklist.map(word => word.trim()).filter(Boolean),
  }
})
const preview = ref(null)
let previewRequest = 0
function resetPreview() {
  ++previewRequest
  preview.value = null
}
watch([previewInput, () => props.pluginId], resetPreview, { flush: 'sync' })
onBeforeUnmount(resetPreview)

async function readPreview() {
  const input = previewInput.value
  if (!feedHostname(input?.url)) {
    preview.value = { error: '请输入完整的 HTTP 或 HTTPS 地址。' }
    return
  }
  const request = ++previewRequest
  preview.value = { loading: true }
  try {
    const options = { feedback: 'silent' }
    if (input.use_site_ua) options.timeout = 75000
    const response = await props.api.post(`plugin/${props.pluginId}/preview`, input, options)
    if (request !== previewRequest) return
    const data = response?.data ?? response
    if (response?.success === false || !Array.isArray(data?.items)
      || !Number.isInteger(data.total) || !Number.isInteger(data.matched)) throw new Error()
    preview.value = { items: data.items.slice(0, 50), total: data.total, matched: data.matched }
  } catch {
    if (request === previewRequest) preview.value = { error: 'RSS 读取失败，请检查订阅地址和代理设置后重试。' }
  }
}
function previewSize(bytes) {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB']
  const index = Math.min(units.length - 1, Math.floor(Math.log2(bytes) / 10))
  return `${Number((bytes / 1024 ** index).toFixed(2))} ${units[index]}`
}
const categories = ref([])
const categoryStatus = ref('')
watch([openQb, () => props.pluginId], async ([downloader, pluginId], _, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  categories.value = []
  categoryStatus.value = ''
  if (!downloader) return
  categoryStatus.value = 'loading'
  try {
    const response = await props.api.get(`plugin/${pluginId}/categories`, {
      params: { downloader }, feedback: 'silent',
    })
    if (!current) return
    const names = (response?.data ?? response)?.categories
    if (!Array.isArray(names)) throw new Error()
    categories.value = names
    categoryStatus.value = names.length ? 'ready' : 'empty'
  } catch {
    if (current) categoryStatus.value = 'failed'
  }
})
function categoryHint(feed) {
  const type = downloaderType(feed)
  if (type.includes('transmission') || type === 'tr') return 'Transmission 会把分类作为一个额外标签。'
  if (type === 'qbittorrent') {
    if (categoryStatus.value === 'loading') return '正在读取 qBittorrent 分类…'
    if (categoryStatus.value === 'failed') return '分类读取失败，可手动填写已有分类名称。'
    if (categoryStatus.value === 'empty') return '该实例暂无分类，可先在 qBittorrent 中创建。'
    return '选择或输入该 qBittorrent 实例已有的分类。'
  }
  return 'qBittorrent 使用已有分类，Transmission 将分类作为额外标签。'
}
async function focusField(name) {
  await nextTick()
  const group = root.value?.querySelector(`[data-field="${name}"]`)
  group?.querySelector('input, textarea, [tabindex="0"]')?.focus()
}
function addFeed() {
  const feed = createFeed(options.value.length === 1 ? options.value[0].name : '')
  draft.value.feeds.push(feed)
  openId.value = feed.id
  focusField('name')
}
function save() {
  if (!draft.value) return
  attemptedSave.value = true
  if (timeError.value) {
    focusField('daily_time')
    return
  }
  for (const feed of draft.value.feeds) {
    const [invalid] = Object.keys(feedErrors(feed))
    if (invalid) {
      openId.value = feed.id
      focusField(invalid)
      return
    }
  }
  lastSent = saveConfig(draft.value)
  emit('save', lastSent)
}
function close() {
  if (dirty.value) confirmation.value = { action: 'discard', title: '放弃未保存的修改？', button: '放弃修改' }
  else closeForm()
}
function closeForm() {
  resetPreview()
  emit('close')
}
function requestDelete(feed) {
  confirmation.value = { action: 'delete', feed, title: `删除「${feed.name || '未命名订阅'}」？`,
    message: '保存配置后，这条订阅会停止刷新。已有下载历史将保留。', button: '删除订阅' }
}
function requestRebuild() {
  confirmation.value = { action: 'rebuild', title: '重新建立订阅列表？',
    message: '将从空列表开始编辑。点击「保存配置」后，原订阅列表将被替换。', button: '重新建立' }
}
function confirmAction() {
  const choice = confirmation.value
  confirmation.value = null
  if (choice.action === 'discard') closeForm()
  if (choice.action === 'delete') {
    const index = draft.value.feeds.findIndex(feed => feed.id === choice.feed.id)
    if (index >= 0) draft.value.feeds.splice(index, 1)
    if (openId.value === choice.feed.id) openId.value = null
    nextTick(() => root.value?.querySelector('.add-feed')?.focus())
  }
  if (choice.action === 'rebuild') {
    draft.value = readConfig({ ...props.initialConfig, enabled: false, notify: props.initialConfig.notify === true,
      daily_notify: props.initialConfig.daily_notify === true, feeds: [] })
    original.value = ''
    loadError.value = ''
    formWarning.value = ''
    addFeed()
  }
}
function backupOriginal() {
  const value = props.initialConfig.feeds
  const blob = new Blob([typeof value === 'string' ? value : JSON.stringify(value, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = 'customrsssubscribe-feeds.json'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
</script>

<template>
  <section ref="root" class="rss-config" :aria-labelledby="`${prefix}-title`">
    <header class="config-head">
      <span class="brand-icon"><VIcon icon="mdi-rss" size="25" /></span>
      <h2 :id="`${prefix}-title`">RSS 收割机</h2>
    </header>

    <div v-if="loadError" class="config-body">
      <VAlert type="error" variant="tonal" title="无法载入订阅配置">{{ loadError }}</VAlert>
      <div v-if="canRebuild" class="recovery-actions">
        <VBtn variant="tonal" prepend-icon="mdi-download-outline" @click="backupOriginal">备份原列表</VBtn>
        <VBtn variant="text" @click="requestRebuild">重新建立列表</VBtn>
      </div>
    </div>
    <div v-else-if="draft" class="config-body">
      <VAlert v-if="formWarning" type="warning" variant="tonal">{{ formWarning }}</VAlert>
      <div class="master-switch">
        <div><h3>自动下载</h3><p>按各订阅的刷新周期抓取 RSS，并将匹配条目提交给下载器。</p></div>
        <VSwitch v-model="draft.enabled" aria-label="启用自动下载" color="primary" density="compact" hide-details inset />
      </div>
      <div class="master-switch">
        <div>
          <h3><label :for="`${prefix}-notify`">即时通知</label></h3>
          <p :id="`${prefix}-notify-hint`">为开启即时通知的订阅推送新增下载和整批暂缓提醒。</p>
        </div>
        <VSwitch v-model="draft.notify" :id="`${prefix}-notify`" :aria-describedby="`${prefix}-notify-hint`" color="primary" density="compact" hide-details inset />
      </div>
      <div class="master-switch daily-settings">
        <div>
          <h3><label :for="`${prefix}-daily`">每日订阅报告</label></h3>
          <p :id="`${prefix}-daily-hint`">每日汇总各订阅的刷新、下载和任务删除次数。关闭即时通知也可收到日报。</p>
        </div>
        <VSwitch v-model="draft.daily_notify" :id="`${prefix}-daily`" :aria-describedby="`${prefix}-daily-hint`" color="primary" density="compact" hide-details inset />
        <VTextField v-model="draft.daily_time" v-bind="field" label="每日发送时间（MoviePilot 时区）" type="time" step="60"
          required data-field="daily_time" :aria-invalid="Boolean(timeError)" :error-messages="timeError" />
      </div>

      <section class="subscriptions" :aria-labelledby="`${prefix}-feeds`">
        <div class="list-heading">
          <div class="list-heading-text"><h3 :id="`${prefix}-feeds`">订阅列表</h3><span v-if="draft.feeds.length">已启用 {{ activeCount }} / {{ draft.feeds.length }}</span></div>
          <VBtn v-if="draft.feeds.length" class="add-feed" variant="tonal" color="primary" prepend-icon="mdi-plus" @click="addFeed">添加订阅</VBtn>
        </div>
        <div v-if="!draft.feeds.length" class="empty-list">
          <VIcon icon="mdi-rss-box" size="32" color="primary" />
          <h4>还没有 RSS 订阅</h4>
          <p>添加订阅地址，并选择下载器。</p>
          <VBtn class="add-feed" variant="tonal" color="primary" prepend-icon="mdi-plus" @click="addFeed">添加订阅</VBtn>
        </div>
        <article v-for="(feed, index) in draft.feeds" :key="feed.id" class="feed-card" :class="{ expanded: openId === feed.id }">
          <div class="feed-heading">
            <button type="button" class="feed-toggle" :id="`${prefix}-toggle-${index}`" :aria-expanded="openId === feed.id"
              :aria-controls="`${prefix}-panel-${index}`" @click="openId = openId === feed.id ? null : feed.id">
              <span class="feed-icon"><VIcon icon="mdi-rss" size="20" /></span>
              <span class="feed-summary">
                <strong>{{ feed.name || '未命名订阅' }}</strong>
                <span class="feed-meta"><span v-if="feedHostname(feed.url)">{{ feedHostname(feed.url) }}</span><span>{{ refreshLabel(feed.interval_minutes) }}</span><span v-if="feed.downloader">{{ feed.downloader }}</span></span>
              </span>
              <span class="feed-status" :class="{ active: feed.enabled }">{{ feed.enabled ? '已启用' : '已停用' }}</span>
              <VIcon :icon="openId === feed.id ? 'mdi-chevron-up' : 'mdi-chevron-down'" size="20" />
            </button>
            <VBtn type="button" variant="tonal" color="primary" size="small" prepend-icon="mdi-play"
              :aria-label="`立即执行：${feed.name || '未命名订阅'}`" :aria-describedby="`${prefix}-run-${index}`"
              :disabled="runBlocks.has(feed.id) || Boolean(runs.get(feed.id)?.pending)"
              :loading="Boolean(runs.get(feed.id)?.pending)" @click="runFeed(feed)">立即执行</VBtn>
          </div>
          <p :id="`${prefix}-run-${index}`" role="status" class="run-feedback" :class="runs.get(feed.id)?.type">{{
            runBlocks.get(feed.id) || runs.get(feed.id)?.text
          }}</p>
          <div v-if="openId === feed.id" :id="`${prefix}-panel-${index}`" role="region" :aria-labelledby="`${prefix}-toggle-${index}`" class="feed-editor">
            <fieldset>
              <legend>基本设置</legend>
              <div class="fields">
                <VTextField v-model="feed.name" v-bind="field" label="订阅名称" placeholder="例如：纪录片" data-field="name" :error-messages="errors.get(feed.id)?.name" />
                <VTextField v-model="feed.interval_minutes" v-bind="field" label="刷新周期" placeholder="5 或 0 1 * * *"
                  hint="填分钟数或五段 Cron。5 表示每 5 分钟，0 1 * * * 表示每天凌晨 1 点（MoviePilot 时区）。" persistent-hint
                  autocomplete="off" :spellcheck="false" data-field="interval_minutes" :error-messages="errors.get(feed.id)?.interval_minutes" />
                <div class="full feed-url">
                  <VTextField v-model="feed.url" v-bind="field" label="RSS 地址" placeholder="https://…" type="url" autocomplete="off" :spellcheck="false" data-field="url" :error-messages="errors.get(feed.id)?.url" />
                  <VBtn variant="tonal" color="primary" :loading="preview?.loading" :disabled="!previewInput?.url || preview?.loading"
                    @click="readPreview">{{ preview?.error ? '重试预览' : '读取预览' }}</VBtn>
                </div>
              </div>
              <div v-if="preview" class="feed-preview">
                <p v-if="preview.loading" role="status">正在读取 RSS…</p>
                <p v-else-if="preview.error" role="alert">{{ preview.error }}</p>
                <template v-else>
                  <p role="status">
                    <template v-if="preview.total">共 {{ preview.total }} 条，命中 {{ preview.matched }} 条<span v-if="preview.total > preview.items.length"> · 显示前 {{ preview.items.length }} 条</span></template>
                    <template v-else>RSS 暂无条目。</template>
                  </p>
                  <ul v-if="preview.items.length" class="preview-list" aria-label="RSS 预览条目" tabindex="0">
                    <li v-for="(item, position) in preview.items" :key="position">
                      <strong>{{ item.title || '无标题' }}</strong>
                      <div class="preview-meta">
                        <span :class="{ matched: item.matched }">{{ item.matched ? '命中' : '已过滤' }}</span>
                        <span v-if="!item.downloadable">无下载链接</span>
                        <span v-if="item.size > 0">{{ previewSize(item.size) }}</span>
                        <time v-if="item.published_at" :datetime="item.published_at">{{ new Date(item.published_at).toLocaleString() }}</time>
                      </div>
                    </li>
                  </ul>
                </template>
              </div>
              <div class="feed-switches">
                <VSwitch v-model="feed.enabled" label="启用此订阅" color="primary" density="compact" :mobile-layout="false" hide-details inset />
                <VSwitch v-model="feed.proxy" label="使用系统代理" color="primary" density="compact" :mobile-layout="false" hide-details inset />
                <VSwitch v-model="feed.use_site_ua" label="使用站点 UA" :aria-describedby="`${prefix}-ua-hint`" color="primary" density="compact" :mobile-layout="false" hide-details inset />
              </div>
              <p :id="`${prefix}-ua-hint`" class="section-hint">开启后，RSS 读取超时延长至 60 秒，并使用站点管理中同源站点的浏览器标识。未匹配到时使用默认标识。</p>
            </fieldset>
            <fieldset>
              <legend>订阅通知</legend>
              <p :id="`${prefix}-failure-hint`" class="section-hint">全局和此订阅的即时通知均开启时，可额外推送 RSS 读取失败、下载提交失败或待确认、下载器任务报错。</p>
              <div class="feed-switches">
                <VSwitch v-model="feed.notify" label="此订阅发送即时通知" color="primary" density="compact" :mobile-layout="false" hide-details inset />
                <VSwitch v-model="feed.notify_failure" label="包含失败通知" :aria-describedby="`${prefix}-failure-hint`" color="primary" density="compact" :mobile-layout="false" hide-details inset />
              </div>
            </fieldset>
            <fieldset>
              <legend>失败重试</legend>
              <p class="section-hint">RSS 读取或种子提交明确失败后，按此间隔重试。下载器报告任务错误时，尝试恢复原任务。次数从首次失败后算起，填 0 可关闭重试。</p>
              <div class="fields">
                <VTextField v-model="feed.retry_count" v-bind="field" label="最多重试次数" type="number" min="0" max="100" step="1"
                  suffix="次" data-field="retry_count" :error-messages="errors.get(feed.id)?.retry_count" />
                <VTextField v-model="feed.retry_interval_minutes" v-bind="field" label="重试间隔" type="number" min="1" max="525600" step="1"
                  suffix="分钟" data-field="retry_interval_minutes" :error-messages="errors.get(feed.id)?.retry_interval_minutes" />
              </div>
            </fieldset>
            <fieldset>
              <legend>关键词过滤</legend>
              <p class="section-hint">匹配标题和描述，忽略大小写。每行一个关键词，留空表示不限。</p>
              <div class="fields">
                <VTextarea :model-value="feed.whitelist.join('\n')" @update:model-value="feed.whitelist = ($event || '').split('\n')" v-bind="field" label="白名单 · 命中任一词" placeholder="1080p" rows="2" data-field="whitelist" :error-messages="errors.get(feed.id)?.whitelist" />
                <VTextarea :model-value="feed.blacklist.join('\n')" @update:model-value="feed.blacklist = ($event || '').split('\n')" v-bind="field" label="黑名单 · 优先排除" placeholder="抢先版" rows="2" data-field="blacklist" :error-messages="errors.get(feed.id)?.blacklist" />
              </div>
            </fieldset>
            <fieldset>
              <legend>下载设置</legend>
              <div v-if="!options.length || (feed.downloader && !downloaderType(feed))" class="download-warning" role="status">
                <VIcon icon="mdi-alert-circle-outline" size="18" />
                <span>{{ !options.length ? '暂无可用下载器，请在 MoviePilot 设置中启用 qBittorrent 或 Transmission 实例。' : '原下载器当前不可用。可保留原设置，或重新选择实例。' }}</span>
              </div>
              <div class="fields">
                <VTextField v-model="feed.max_new_per_refresh" v-bind="field" label="单次新增上限" type="number" min="0" max="10000" step="1"
                  suffix="条" hint="超过上限时整批暂缓，开启即时通知可收到提醒。填 0 表示不限。" persistent-hint
                  data-field="max_new_per_refresh" :error-messages="errors.get(feed.id)?.max_new_per_refresh" />
                <VTextField v-model="feed.auto_remove_hours" v-bind="field" label="下载完成后自动删种" type="number" min="0" max="87600" step="1"
                  suffix="小时" hint="填 0 关闭。仅处理开启后由本订阅新建的任务，到期保留文件和下载历史。" persistent-hint
                  data-field="auto_remove_hours" :error-messages="errors.get(feed.id)?.auto_remove_hours" />
                <VSelect v-model="feed.downloader" v-bind="field" :items="downloaderItems(feed)" label="下载器实例" no-data-text="暂无可用下载器" data-field="downloader" :error-messages="errors.get(feed.id)?.downloader" />
                <VCombobox v-if="openQb" :model-value="feed.category" @update:model-value="feed.category = $event ?? ''"
                  v-bind="field" :items="categories" :loading="categoryStatus === 'loading'" :return-object="false" clearable
                  label="分类（选填）" :hint="categoryHint(feed)" persistent-hint data-field="category" :error-messages="errors.get(feed.id)?.category" />
                <VTextField v-else v-model="feed.category" v-bind="field" label="分类（选填）" :hint="categoryHint(feed)" persistent-hint data-field="category" :error-messages="errors.get(feed.id)?.category" />
                <VTextField v-model="feed.save_path" v-bind="field" label="保存目录（选填）" placeholder="/downloads/tv"
                  :hint="openQb ? '留空时按 qBittorrent 的分类和默认目录保存。可填写 MoviePilot 侧的绝对目录。' : '留空时使用下载器默认目录。可填写 MoviePilot 侧的绝对目录。'" persistent-hint data-field="save_path" :error-messages="errors.get(feed.id)?.save_path" />
                <VTextField :model-value="feedTags(feed, downloaderType(feed))" @update:model-value="feed.tags = $event ?? ''"
                  v-bind="field" label="标签（选填）" clearable :hint="openQb ? '可修改或清空默认标签，多个标签用英文逗号分隔。' : '多个标签用英文逗号分隔。'"
                  persistent-hint data-field="tags" :error-messages="errors.get(feed.id)?.tags" />
                <VTextField v-model="feed.pause_over_gib" v-bind="field" label="超大任务暂停阈值" inputmode="decimal" suffix="GiB"
                  hint="默认 100 GiB。超过此值的任务会暂停。大小未知时先下载，确认超出后暂停。填 0 或留空可关闭。"
                  persistent-hint data-field="pause_over_gib" :error-messages="errors.get(feed.id)?.pause_over_gib" />
                <VSwitch v-model="feed.remove_missing_content" color="primary" density="compact" label="下载内容删除后移除任务"
                  hint="仅跟踪开启后新建并已完成的任务。种子目录或单文件连续两次确认已删除时移除任务，保留历史和收藏。"
                  persistent-hint data-field="remove_missing_content" />
              </div>
            </fieldset>
            <div class="edit-actions">
              <VBtn color="error" variant="text" size="small" prepend-icon="mdi-trash-can-outline" @click="requestDelete(feed)">删除订阅</VBtn>
            </div>
          </div>
        </article>
      </section>
    </div>

    <footer class="config-actions">
      <span v-if="dirty" class="dirty-indicator">有未保存的修改</span>
      <VBtn variant="text" @click="close">取消</VBtn>
      <VBtn color="primary" variant="flat" prepend-icon="mdi-content-save-outline" :disabled="!draft" @click="save">保存配置</VBtn>
    </footer>

    <VDialog :model-value="Boolean(confirmation)" max-width="410" :aria-labelledby="`${prefix}-confirm`" @update:model-value="!$event && (confirmation = null)">
      <VCard v-if="confirmation" class="confirm-card">
        <h3 :id="`${prefix}-confirm`">{{ confirmation.title }}</h3>
        <p v-if="confirmation.message">{{ confirmation.message }}</p>
        <div class="confirm-actions">
          <VBtn variant="text" @click="confirmation = null">返回</VBtn>
          <VBtn color="error" variant="flat" @click="confirmAction">{{ confirmation.button }}</VBtn>
        </div>
      </VCard>
    </VDialog>
  </section>
</template>

<style scoped>
.rss-config {
  --line: rgba(var(--v-theme-on-surface), .15);
  --muted: rgba(var(--v-theme-on-surface), .72);
  color: rgb(var(--v-theme-on-surface));
  background: rgb(var(--v-theme-surface));
}
.rss-config :is(h2,h3,h4,p), .confirm-card :is(h3,p) { margin: 0; }
.config-head, .config-actions, .master-switch, .list-heading, .list-heading-text, .feed-toggle, .feed-meta, .feed-switches, .download-warning, .confirm-actions, .recovery-actions { display: flex; align-items: center; }
.config-head { padding: 1.15rem 1.5rem; gap: .75rem; border-bottom: 1px solid var(--line); }
.brand-icon, .feed-icon { flex: none; display: inline-grid; place-items: center; border-radius: .65rem; }
.brand-icon { width: 2.5rem; height: 2.5rem; background: rgba(var(--v-theme-primary), .12); color: rgb(var(--v-theme-primary)); }
.config-head h2 { font-size: 1.28rem; line-height: 1.4; }
.config-body { padding: 1.35rem 1.5rem; display: grid; gap: 1.45rem; }
.master-switch { justify-content: space-between; gap: 1rem; border: 1px solid var(--line); border-radius: .8rem; padding: 1rem 1.15rem; }
.master-switch :deep(.v-switch) { flex: none; }
.master-switch h3, .list-heading h3 { font-size: 1rem; }
.master-switch p, .empty-list p, .section-hint, .confirm-card p { color: var(--muted); font-size: .86rem; line-height: 1.65; }
.master-switch p { margin-top: .2rem; }
.master-switch.daily-settings { display: grid; grid-template-columns: minmax(0, 1fr) auto; }
.daily-settings [data-field="daily_time"] { grid-column: 1 / -1; width: min(100%, 19rem); min-width: 0; }
.subscriptions { display: grid; gap: .6rem; min-width: 0; }
.list-heading { justify-content: space-between; gap: .6rem; margin-bottom: .2rem; }
.list-heading-text { flex-wrap: wrap; gap: .5rem; }
.list-heading-text span, .dirty-indicator { color: var(--muted); font-size: .8rem; }
.empty-list { display: grid; justify-items: center; text-align: center; padding: 2rem 1rem; gap: .4rem; border: 1px dashed var(--line); border-radius: .8rem; background: rgba(var(--v-theme-primary), .025); }
.empty-list h4 { margin-top: .15rem; font-size: 1rem; }
.empty-list .v-btn { margin-top: .5rem; }
.feed-card { min-width: 0; border: 1px solid var(--line); border-radius: .8rem; }
.feed-card.expanded { border-color: rgba(var(--v-theme-primary), .55); }
.feed-heading { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; padding-inline-end: .8rem; border-radius: inherit; }
.run-feedback:not(:empty) { margin: 0 1rem .65rem; color: var(--muted); font-size: .8rem; overflow-wrap: anywhere; }
.run-feedback.error { color: rgb(var(--v-theme-error)); }
.run-feedback.warning { color: rgb(var(--v-theme-warning)); }
.feed-toggle { width: 100%; gap: .75rem; padding: .8rem 1rem; text-align: start; color: inherit; border-radius: inherit; }
.feed-toggle:is(:hover, :focus-visible), .expanded > .feed-heading { background: rgba(var(--v-theme-primary), .05); }
.feed-toggle:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 2px; }
.feed-icon { width: 2.15rem; height: 2.15rem; color: var(--muted); background: rgba(var(--v-theme-on-surface), .06); }
.feed-summary { display: grid; flex: 1; min-width: 0; gap: .15rem; }
.feed-summary strong { overflow-wrap: anywhere; font-size: .98rem; }
.feed-meta { flex-wrap: wrap; gap: 0 .45rem; color: var(--muted); font-size: .78rem; }
.feed-meta span { overflow-wrap: anywhere; }
.feed-meta span + span::before { content: '·'; margin-inline-end: .45rem; }
.feed-status { color: var(--muted); font-size: .76rem; flex: none; }
.feed-status::before { content: ''; display: inline-block; margin-inline-end: .35rem; width: .43rem; height: .43rem; border-radius: 50%; background: currentColor; }
.feed-status.active::before { background: rgb(var(--v-theme-success)); }
.feed-editor { padding: 1.15rem; border-top: 1px solid var(--line); display: grid; gap: 1.35rem; }
.feed-editor fieldset { border: 0; padding: 0; min-width: 0; }
.feed-editor legend, .empty-list h4 { font-weight: 600; }
.feed-editor legend { font-size: .93rem; margin-bottom: .75rem; padding: 0; }
.feed-editor .section-hint { margin: -.45rem 0 .75rem; }
.fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .85rem 1rem; }
.fields > * { min-width: 0; }
.fields .full { grid-column: 1 / -1; }
.feed-url { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; gap: .55rem; }
.feed-url .v-btn { margin-top: .35rem; }
.feed-preview { border: 1px solid var(--line); border-radius: .55rem; margin-top: .65rem; padding: .7rem .85rem; font-size: .85rem; }
.feed-preview [role="alert"] { color: rgb(var(--v-theme-error)); }
.preview-list { list-style: none; margin: .5rem 0 0; padding: 0; overflow: auto; max-height: 17rem; }
.preview-list li { padding: .45rem 0; border-top: 1px solid var(--line); overflow-wrap: anywhere; }
.preview-meta { display: flex; flex-wrap: wrap; gap: .1rem .7rem; color: var(--muted); font-size: .78rem; }
.preview-meta .matched { color: rgb(var(--v-theme-success)); }
.feed-switches { flex-wrap: wrap; gap: .2rem 1.25rem; margin-top: .45rem; }
.feed-switches > * { flex: none; }
.download-warning { gap: .45rem; align-items: flex-start; font-size: .83rem; color: var(--muted); margin: -.15rem 0 .9rem; }
.edit-actions { border-top: 1px solid var(--line); padding-top: .6rem; }
.config-actions { position: sticky; bottom: 0; z-index: 1; justify-content: flex-end; gap: .55rem; background: rgb(var(--v-theme-surface)); border-top: 1px solid var(--line); padding: .8rem 1.5rem; }
.dirty-indicator { margin-inline-end: auto; }
.confirm-card { padding: 1.25rem; overflow-wrap: anywhere; }
.confirm-card h3 { font-size: 1.05rem; }
.confirm-card p { color: rgba(var(--v-theme-on-surface), .72); margin-top: .45rem; }
.confirm-actions { gap: .5rem; justify-content: flex-end; margin-top: 1.25rem; }
.recovery-actions { flex-wrap: wrap; gap: .5rem; }
@media (max-width: 600px) {
  .config-head, .config-body, .config-actions { padding-inline: 1rem; }
  .config-body { gap: 1.1rem; }
  .fields { grid-template-columns: minmax(0, 1fr); }
  .master-switch, .feed-editor { padding: .85rem; }
  .feed-toggle { gap: .45rem; padding: .75rem; }
  .feed-icon { display: none; }
  .list-heading-text { gap: .1rem .45rem; }
  .feed-meta { line-height: 1.5; }
  .config-actions { flex-wrap: wrap; }
}
</style>
