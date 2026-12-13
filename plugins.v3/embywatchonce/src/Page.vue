<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { accountOptions, filterRecords, readRecords, readReplayResult } from './history.mjs'

defineOptions({ inheritAttrs: false })
const props = defineProps({
  api: { type: Object, required: true },
  pluginId: { type: String, required: true },
  show_switch: Boolean,
})
const emit = defineEmits(['switch', 'close'])
const rows = ref([])
const allAccounts = { title: '全部账号', value: '' }
const account = ref(allAccounts)
const search = ref('')
const selected = ref(new Set())
const pending = ref([])
const loading = ref(false)
const submitting = ref(false)
const loadError = ref('')
const notice = ref('')
const failures = ref([])
const processed = ref(0)
const uncertain = ref(false)
let generation = 0

const accounts = computed(() => [allAccounts, ...accountOptions(rows.value)])
const visible = computed(() => filterRecords(rows.value, account.value?.value, search.value))
const chosen = computed(() => visible.value.filter(row => selected.value.has(row.record_id)))
const retryRows = computed(() => {
  const ids = new Set(failures.value.map(f => f.row.record_id))
  return visible.value.filter(row => ids.has(row.record_id))
})
const allChecked = computed(() => visible.value.length > 0 && chosen.value.length === visible.value.length)
const locked = computed(() => loading.value || submitting.value || pending.value.length > 0)
const endpoint = path => `plugin/${props.pluginId}/history/${path}`

function clearResult() {
  notice.value = ''
  uncertain.value = false
  failures.value = []
}

watch([account, search], () => {
  selected.value = new Set()
  clearResult()
}, { flush: 'sync' })

async function load() {
  const ticket = generation
  loading.value = true
  loadError.value = ''
  selected.value = new Set()
  try {
    const result = await props.api.get(endpoint('records'), { feedback: 'silent' })
    if (ticket === generation) rows.value = readRecords(result)
  } catch (reason) {
    if (ticket === generation) loadError.value = reason?.message || '无法读取打标记录。'
  } finally {
    if (ticket === generation) loading.value = false
  }
}

watch(() => props.pluginId, () => {
  generation++
  account.value = allAccounts
  search.value = ''
  rows.value = []
  pending.value = []
  submitting.value = false
  clearResult()
  load()
}, { immediate: true })
onBeforeUnmount(() => { generation++ })

function toggle(items, checked) {
  if (locked.value || loadError.value) return
  const next = new Set(selected.value)
  for (const row of items) {
    if (checked) next.add(row.record_id)
    else next.delete(row.record_id)
  }
  selected.value = next
}

function confirmReplay(items) {
  if (locked.value || loadError.value) return
  const ids = new Set(items.map(row => row.record_id))
  pending.value = visible.value.filter(row => ids.has(row.record_id))
}

async function replay() {
  if (submitting.value || !pending.value.length) return
  const ticket = generation
  const submitted = pending.value
  submitting.value = true
  clearResult()
  processed.value = 0
  let succeededCount = 0
  let sentCount = 0
  try {
    // Each item requires several Emby requests. Bound the time spent in a single host request.
    while (sentCount < submitted.length) {
      const batch = submitted.slice(sentCount, sentCount + 3)
      sentCount += batch.length
      const response = await props.api.post(endpoint('replay-batch'), {
        record_ids: batch.map(row => row.record_id),
      }, { feedback: 'silent', timeout: 90000 })
      if (ticket !== generation) return
      const result = readReplayResult(response, batch)
      rows.value = rows.value.filter(row => !result.succeeded.has(row.record_id))
      selected.value = new Set([...selected.value].filter(id => !result.succeeded.has(id)))
      failures.value.push(...result.failed)
      succeededCount += result.succeeded.size
      processed.value += batch.length
    }
    notice.value = `已删除 ${succeededCount} 条记录并允许重播。`
  } catch (reason) {
    if (ticket !== generation) return
    // A disconnected response may already have taken effect. Stop submitting and reconcile with the stored records.
    uncertain.value = true
    const remaining = submitted.length - sentCount
    notice.value = `已确认成功 ${succeededCount} 条，本批结果待核对。` +
      (remaining ? `另有 ${remaining} 条尚未提交。` : '') +
      `请核对刷新后的记录再试。${reason?.message || ''}`
    await load()
  } finally {
    if (ticket === generation) {
      submitting.value = false
      pending.value = []
    }
  }
}

function refresh() {
  if (locked.value) return
  clearResult()
  load()
}
</script>

<template>
  <section class="history" aria-label="打标记录">
    <header class="bar">
      <h2>打标记录</h2>
      <VBtn variant="text" prepend-icon="mdi-refresh" :disabled="locked" :loading="loading" @click="refresh">刷新</VBtn>
    </header>
    <div class="body">
      <div class="filters">
        <VSelect v-model="account" :items="accounts" label="Emby 账号" return-object density="compact"
          variant="outlined" hide-details :mobile-layout="false" :disabled="locked" />
        <VTextField v-model="search" label="搜索打标记录" placeholder="影视名称、集数、账号或条目 ID"
          prepend-inner-icon="mdi-magnify" density="compact" variant="outlined" hide-details
          clearable :mobile-layout="false" :disabled="locked" />
      </div>

      <VAlert v-if="loadError" type="error" variant="tonal" role="alert">
        {{ loadError }} <VBtn variant="text" size="small" :disabled="locked" @click="refresh">重新读取</VBtn>
      </VAlert>
      <VAlert v-if="notice" :type="failures.length || uncertain ? 'warning' : 'success'"
        variant="tonal" role="status">
        {{ notice }}
        <template v-if="failures.length">
          有 {{ failures.length }} 条处理失败。
          <ul class="failure-list">
            <li v-for="failure in failures" :key="failure.row.record_id">
              {{ failure.row.server }} / {{ failure.row.account }} · {{ failure.row.title }} — {{ failure.message }}
            </li>
          </ul>
          <VBtn size="small" variant="text" :disabled="locked || !!loadError || !retryRows.length" @click="confirmReplay(retryRows)">重试失败记录</VBtn>
        </template>
      </VAlert>
      <template v-if="!loadError">
        <p v-if="loading" class="empty" role="status">正在读取打标记录…</p>
        <p v-else-if="!rows.length" class="empty" role="status">暂无打标记录。Emby 确认添加标签后，记录会显示在这里。</p>
        <p v-else-if="!visible.length" class="empty" role="status">
          没有符合筛选条件的记录。
          <VBtn size="small" variant="text" :disabled="locked" @click="account = allAccounts; search = ''">清除筛选</VBtn>
        </p>
        <template v-else>
          <div class="selection">
            <label>
              <input type="checkbox" :checked="allChecked" :indeterminate="chosen.length > 0 && !allChecked"
                :disabled="locked" @change="toggle(visible, $event.target.checked)">
              全选当前 {{ visible.length }} 条
            </label>
            <VBtn variant="tonal" color="error" size="small" :disabled="!chosen.length || locked"
              @click="confirmReplay(chosen)">删除所选<span v-if="chosen.length">（{{ chosen.length }}）</span></VBtn>
          </div>
          <ul class="records">
            <li v-for="row in visible" :key="row.record_id">
              <input type="checkbox" :aria-label="'选择 ' + row.server + ' / ' + row.account + ' · ' + row.title"
                :checked="selected.has(row.record_id)" :disabled="locked" @change="toggle([row], $event.target.checked)">
              <div class="record">
                <h3>{{ row.title }}</h3>
                <p>{{ row.type }} · {{ row.mode }} · {{ row.time_display }}</p>
                <p>{{ row.server }} / {{ row.account }} · <code>{{ row.tag }}</code></p>
              </div>
              <VBtn variant="text" color="error" size="small" :disabled="locked" @click="confirmReplay([row])">删除</VBtn>
            </li>
          </ul>
        </template>
      </template>
    </div>
    <footer class="bar">
      <VBtn v-if="show_switch" variant="tonal" :disabled="locked" prepend-icon="mdi-cog-outline" @click="emit('switch')">插件配置</VBtn>
      <VBtn variant="text" :disabled="submitting" @click="emit('close')">关闭</VBtn>
    </footer>

    <VDialog :model-value="pending.length > 0" :persistent="submitting" max-width="32rem"
      aria-label="删除并允许重播" @update:model-value="open => { if (!open && !submitting) pending = [] }">
      <VCard title="删除并允许重播？">
        <VCardText>
          将为以下 {{ pending.length }} 条记录移除对应账号的屏蔽标签，把电影或单集设为未看，并删除成功处理的打标记录。
          <p v-if="submitting" role="status">已处理 {{ processed }} / {{ pending.length }} 条</p>
          <ul class="confirm-list">
            <li v-for="row in pending" :key="row.record_id">
              <strong>{{ row.title }}</strong><br>{{ row.server }} / {{ row.account }} · {{ row.tag }}
            </li>
          </ul>
        </VCardText>
        <VCardActions>
          <VSpacer /><VBtn variant="text" :disabled="submitting" @click="pending = []">取消</VBtn>
          <VBtn color="error" variant="tonal" :loading="submitting" @click="replay">删除并允许重播</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>
  </section>
</template>

<style scoped>
.history { --line: rgba(var(--v-theme-on-surface), .15); min-width: 0; }
.bar, .selection { display: flex; align-items: center; justify-content: space-between; gap: .7rem; flex-wrap: wrap; }
.bar { padding: .8rem 1.2rem; }
header { border-bottom: 1px solid var(--line); }
h2 { font-size: 1.22rem; }
.body { display: grid; gap: .9rem; padding: 1rem 1.2rem; }
.filters { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 16rem), 1fr)); gap: .8rem; }
.selection label { display: inline-flex; align-items: center; gap: .65rem; cursor: pointer; font-size: .9rem; }
input[type="checkbox"] { width: 1.1rem; height: 1.1rem; accent-color: rgb(var(--v-theme-primary)); cursor: pointer; flex-shrink: 0; }
.records { list-style: none; padding: 0; }
.records li { display: flex; align-items: start; gap: .65rem; padding: .75rem 0; border-top: 1px solid var(--line); }
.records input { margin-top: .25rem; }
.record { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.record h3 { font-size: .97rem; font-weight: 600; }
.record p { margin: .12rem 0 0; font-size: .82rem; color: rgba(var(--v-theme-on-surface), .74); }
.record code { font-size: .75rem; }
.empty { padding: 1rem 0; }
footer { border-top: 1px solid var(--line); }
footer > :last-child { margin-inline-start: auto; }
.confirm-list, .failure-list { overflow: auto; max-height: 15rem; overflow-wrap: anywhere; padding-inline-start: 1.2rem; }
.confirm-list { margin-block-start: .8rem; }
.confirm-list li + li { margin-top: .45rem; }
@media (max-width: 480px) { .bar, .body { padding-inline: .85rem; } }
</style>
