<script setup>
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { buildBulkPlan, readTaskPreview, runBulkAction } from './bulkActions.mjs'

const props = defineProps({
  api: { type: Object, required: true }, pluginId: { type: String, required: true },
  view: { type: String, required: true }, items: { type: Array, required: true }, disabled: Boolean,
})
const emit = defineEmits(['busy-change', 'completed'])
const labels = { save: '批量收藏', remove: '批量取消收藏', delete: '批量删除', redownload: '批量重新下载' }
const confirmLabels = { remove: '确认取消收藏', delete: '确认删除', redownload: '确认重新下载' }
const resultLabels = { success: '成功', satisfied: '已满足', failed: '失败', skipped: '跳过' }
const actions = computed(() => props.view === 'history' ? ['save', 'remove', 'delete'] : ['remove', 'redownload'])
const action = ref('')
const phase = ref('idle')
const mode = ref('record')
const entries = ref([])
const results = ref([])
const resultTitle = ref('')
const activator = shallowRef(null)
const stopping = ref(false)
const currentItem = shallowRef(null)
const previewPending = computed(() => entries.value.some(entry => entry.status === 'preview'))
const readyCount = computed(() => entries.value.filter(entry => entry.status === 'ready' || (entry.status === 'review' && entry.reviewed)).length)
const resultSummary = computed(() => {
  const counts = { success: 0, satisfied: 0, failed: 0, skipped: 0 }
  for (const row of results.value) counts[row.status]++
  return Object.entries(counts).filter(([, count]) => count).map(([status, count]) => `${resultLabels[status]} ${count} 条`).join('，')
})
let revision = 0

async function prepare(selected, nextMode) {
  const ticket = ++revision
  mode.value = nextMode
  entries.value = buildBulkPlan(selected, props.view, action.value, nextMode)
  for (const entry of entries.value) {
    if (entry.status !== 'preview') continue
    const preview = await readTaskPreview(props.api, props.pluginId, entry.item, nextMode)
    if (revision !== ticket) return
    Object.assign(entry, preview)
  }
}

function begin(nextAction, button) {
  if (props.disabled || phase.value !== 'idle' || !props.items.length) return
  action.value = nextAction
  activator.value = button
  phase.value = 'confirm'
  emit('busy-change', true)
  prepare(props.items, 'record')
  if (nextAction === 'save') execute()
}

function setMode(value) {
  if (phase.value === 'confirm' && ['record', 'task', 'task_files'].includes(value) && value !== mode.value) {
    prepare(entries.value.map(entry => entry.item), value)
  }
}

function release() {
  ++revision
  if (phase.value !== 'idle') {
    phase.value = 'idle'
    emit('busy-change', false)
  }
  entries.value = []
  currentItem.value = null
  stopping.value = false
}

async function execute() {
  if (phase.value !== 'confirm' || props.disabled || previewPending.value) return
  const ticket = ++revision
  phase.value = 'running'
  resultTitle.value = labels[action.value]
  results.value = []
  stopping.value = false
  await runBulkAction({ api: props.api, pluginId: props.pluginId, view: props.view, action: action.value,
    mode: mode.value, entries: entries.value, stopped: () => ticket !== revision || stopping.value,
    onStart: item => { if (ticket === revision) currentItem.value = item },
    onResult: row => {
      if (ticket === revision) {
        currentItem.value = null
        results.value.push(row)
      }
    },
  })
  if (ticket !== revision) return
  const succeeded = results.value.filter(row => ['success', 'satisfied'].includes(row.status)).map(row => row.id)
  release()
  emit('completed', { succeeded })
}

watch([() => props.pluginId, () => props.view, () => props.api], () => {
  release()
  results.value = []
}, { flush: 'sync' })
onBeforeUnmount(release)
</script>

<template>
  <div v-if="items.length" class="bulk-buttons" role="group" aria-label="所选记录的操作">
    <VBtn v-for="key in actions" :key="key" size="small" variant="tonal" :color="key === 'delete' ? 'error' : 'primary'"
      :disabled="disabled || phase !== 'idle'" :aria-haspopup="key === 'save' ? undefined : 'dialog'"
      @click="begin(key, $event.currentTarget)">{{ labels[key] }}</VBtn>
  </div>

  <VDialog :model-value="phase === 'confirm'" :activator="activator" :open-on-click="false" max-width="620"
    transition="fade-transition" :aria-label="labels[action]" @update:model-value="!$event && phase === 'confirm' && release()">
    <VCard v-if="phase === 'confirm'" class="bulk-confirm">
      <h3>{{ labels[action] }} · 已选 {{ entries.length }} 条</h3>
      <template v-if="action === 'delete'">
        <p>仅清除勾选的历史记录，保留收藏。同一种子还有其他提交记录时，订阅会继续去重。删除最后一条后，再次匹配时可重新下载。</p>
        <VRadioGroup :model-value="mode" aria-label="批量删除范围" density="compact" hide-details @update:model-value="setMode">
          <VRadio value="record" label="仅删除记录" />
          <VRadio value="task" label="同时删除下载任务（保留文件）" />
          <VRadio value="task_files" label="同时删除下载任务和文件" />
        </VRadioGroup>
        <p v-if="mode !== 'record'">多条记录若指向同一个下载器任务，移除该任务也会影响其他记录对应的下载或做种。</p>
        <VAlert v-if="mode === 'task_files'" type="warning" variant="tonal">
          下载器将删除对应任务的下载文件，此操作不可撤销。共用文件的其他任务也可能无法继续做种。
        </VAlert>
        <p v-else-if="mode === 'task'">将移除原下载器中的对应任务，保留下载文件。</p>
        <p v-else>保留下载器中的任务和文件。</p>
      </template>
      <p v-else-if="action === 'remove'">将移除所选记录的收藏，保留运行历史、下载任务及文件。</p>
      <p v-else>将使用每条收藏保存的种子来源和下载器设置依次提交。下载器已有同一任务时可能复用现有任务。</p>

      <ul class="bulk-rows" aria-label="待操作的记录">
        <li v-for="entry in entries" :key="entry.item.id">
          <strong>{{ entry.item.title }}</strong> <span class="record-id">#{{ entry.item.id }}</span>
          <p v-if="entry.item.feed_name">{{ entry.item.feed_name }}</p>
          <p v-if="action === 'redownload' || (action === 'delete' && mode !== 'record')">下载器：{{ entry.item.downloader || '未记录' }}</p>
          <p v-if="action === 'delete' && mode !== 'record' && entry.item.torrent_hash">种子哈希：{{ entry.item.torrent_hash }}</p>
          <p v-if="action === 'delete' && mode === 'task_files'">配置目录：{{ entry.item.save_path || '由下载器决定' }}</p>
          <p v-if="entry.message" :class="{ 'skip-reason': entry.status === 'skipped' }">
            <template v-if="entry.status === 'skipped'">跳过 · </template>{{ entry.message }}
          </p>
          <template v-if="entry.status === 'review'">
            <dl v-if="entry.preview.status === 'present'">
              <dt>任务名称</dt><dd>{{ entry.preview.name }}</dd>
              <dt>下载位置</dt><dd>{{ entry.preview.save_path }}</dd>
              <dt>添加时间</dt><dd>{{ new Date(entry.preview.added_at * 1000).toLocaleString() }}</dd>
            </dl>
            <VCheckbox v-model="entry.reviewed" density="compact" hide-details
              :aria-label="`已核对「${entry.item.title}」的任务（记录 #${entry.item.id}）`" label="已核对，按所选范围处理此记录" />
          </template>
        </li>
      </ul>
      <p role="status">{{ previewPending ? '正在核对下载器中的任务…' : `将执行 ${readyCount} 条，跳过 ${entries.length - readyCount} 条。` }}</p>
      <VCardActions>
        <VBtn variant="text" @click="release">取消</VBtn>
        <VBtn variant="flat" :color="action === 'delete' ? 'error' : 'primary'"
          :disabled="disabled || previewPending || !readyCount" @click="execute">{{ confirmLabels[action] }}</VBtn>
      </VCardActions>
    </VCard>
  </VDialog>

  <section v-if="phase === 'running' || results.length" class="bulk-results" aria-label="批量操作结果">
    <h3>{{ resultTitle }}结果</h3>
    <div class="result-summary">
      <p role="status"><template v-if="phase === 'running'">{{ stopping ? '正在停止' : '正在执行' }} · {{ results.length }} / {{ entries.length }} 条。 </template>{{ resultSummary }}</p>
      <VBtn v-if="phase === 'running'" size="small" variant="text" :disabled="stopping" @click="stopping = true">停止后续操作</VBtn>
      <VBtn v-else size="small" variant="text" @click="results = []">收起结果</VBtn>
    </div>
    <p v-if="currentItem" role="status">正在处理「{{ currentItem.title }}」</p>
    <ul v-if="results.length" class="bulk-rows">
      <li v-for="row in results" :key="row.id"><strong>{{ row.title }}</strong> <span class="record-id">#{{ row.id }}</span>
        <p :class="{ 'skip-reason': row.status === 'failed' }">{{ resultLabels[row.status] }} · {{ row.message }}</p>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.bulk-buttons, .result-summary { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.bulk-confirm, .bulk-results { padding: 16px; display: grid; gap: 12px; overflow-wrap: anywhere; }
.bulk-confirm { overflow-y: auto; }
.bulk-results { border: 1px solid rgba(var(--v-theme-on-surface), .15); border-radius: 6px; }
h3, p, dl, dd { margin: 0; }
h3 { font-size: 1rem; }
.bulk-rows { list-style: none; margin: 0; padding: 0; overflow-y: auto; max-height: 38vh; }
.bulk-rows li { padding: 8px 0; }
.bulk-rows li + li { border-top: 1px solid rgba(var(--v-theme-on-surface), .15); }
.record-id { opacity: .7; }
.skip-reason { color: rgb(var(--v-theme-error)); }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 2px 10px; }
.result-summary { justify-content: space-between; }
.bulk-confirm .v-card-actions { justify-content: flex-end; padding: 0; min-height: auto; }
</style>
