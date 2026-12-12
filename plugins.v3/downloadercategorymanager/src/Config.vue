<script setup>
import { computed, onMounted, ref, watch } from 'vue'

const props = defineProps({ pluginId: String, api: Object })
const emit = defineEmits(['close'])
const media = { movie: '电影', tv: '电视剧', music: '音乐' }
const status = {
  create: '待创建', update: '待更新', unchanged: '已一致', missing_root: '待填写根目录',
  conflict: '同名冲突', disabled: '已停用', unsupported_update: '需在 qB 更新',
  applied: '已写入', failed: '失败', unverified: '待核对',
}
const options = ref([])
const saved = ref({})
const catalog = ref([])
const selected = ref('')
const profile = ref({ roots: {}, categories: [] })
const expanded = ref('movie')
const additions = ref({})
const plan = ref(null)
const updates = ref([])
const results = ref([])
const busy = ref(false)
const error = ref('')
const notice = ref('')
const dirty = ref(false)
const pendingSelection = ref('')
const confirmSwitch = ref(false)
const endpoint = action => `plugin/${props.pluginId}/${action}`
const keyOf = row => JSON.stringify([row.kind, row.path])

function responseData(response) {
  if (response?.success === false) throw new Error(response.message || '')
  return response?.data ?? response
}

function loadDraft(name) {
  const prior = saved.value[name] || { roots: {}, categories: [] }
  const byKey = new Map(prior.categories.map(row => [keyOf(row), row]))
  const categories = catalog.value.map(row => {
    const savedRow = byKey.get(keyOf(row))
    byKey.delete(keyOf(row))
    return { ...row, alias: savedRow?.alias || '', enabled: savedRow?.enabled ?? row.enabled, custom: savedRow?.custom ?? false }
  })
  for (const row of byKey.values()) {
    if (row.custom) categories.push({ ...row, name: row.path, source: '自定义' })
  }
  profile.value = { roots: { ...prior.roots }, categories }
  dirty.value = false
}

watch(selected, name => {
  loadDraft(name)
  plan.value = null
  results.value = []
  updates.value = []
  additions.value = {}
  error.value = notice.value = ''
})

const groups = computed(() => Object.entries(media).map(([kind, title]) => ({
  kind, title, rows: profile.value.categories.filter(row => row.kind === kind),
})))
function namesFor(action) {
  const rows = plan.value?.rows || []
  return [...new Set(rows.filter(row => row.status === action).map(row => row.name))]
}

const updateNames = computed(() => namesFor('update'))
const createCount = computed(() => namesFor('create').length)
const confirmUpdates = ref(false)
const blockedReason = computed(() => {
  const rows = plan.value?.rows || []
  if (rows.some(row => row.status === 'conflict')) return '请为同名冲突项设置不同的 qB 分类名，或取消勾选冲突项后重新预览。'
  if (createCount.value || updates.value.length) return ''
  if (updateNames.value.length) return '请在更新列勾选要修改的分类，或点击「全选更新」。'
  if (rows.some(row => row.status === 'unsupported_update')) return '带自定义做种限制的分类需在 qB 客户端中更新。'
  if (rows.some(row => row.status === 'missing_root')) return '请填写启用分类的下载根目录后重新预览。'
  if (rows.every(row => row.status === 'disabled')) return '请勾选要同步的分类后重新预览。'
  return '所选分类的路径已一致。'
})
const showMoveWarning = computed(() => plan.value && plan.value.relocation !== false && updates.value.length > 0)

function payload() {
  const categories = profile.value.categories.map(({ kind, path, alias, enabled, custom }) =>
    ({ kind, path, alias: (alias || '').trim(), enabled, custom }))
  return { downloader: selected.value, profile: { roots: { ...profile.value.roots }, categories } }
}

function changed() {
  dirty.value = true
  plan.value = null
  results.value = []
  updates.value = []
  error.value = notice.value = ''
}

function add(kind) {
  const path = (additions.value[kind] || '').split('/').map(part => part.trim()).join('/')
  if (!path || path.split('/').some(part => !part || part === '.' || part === '..')) {
    error.value = '请输入有效的子分类路径。'
    return
  }
  if (profile.value.categories.some(row => row.kind === kind && row.path === path)) {
    error.value = '此子分类已存在。'
    return
  }
  profile.value.categories.push({ kind, path, name: path, alias: '', source: '自定义', enabled: true, custom: true })
  additions.value[kind] = ''
  changed()
}

function remove(row) {
  profile.value.categories = profile.value.categories.filter(item => item !== row)
  changed()
}

function selectDownloader(name) {
  if (name === selected.value) return
  if (dirty.value) {
    pendingSelection.value = name
    confirmSwitch.value = true
  } else {
    selected.value = name
  }
}

async function perform(action, fallback) {
  busy.value = true
  error.value = notice.value = ''
  try {
    await action()
  } catch (failure) {
    const reply = failure?.response?.data
    const detail = reply?.detail || reply?.message
    error.value = typeof detail === 'string' ? detail : failure?.message || fallback
  } finally {
    busy.value = false
  }
}

function load() {
  return perform(async () => {
    const data = responseData(await props.api.get(endpoint('settings'), { feedback: 'silent' }))
    options.value = data.downloaders
    saved.value = data.profiles
    catalog.value = data.catalog
    selected.value = options.value[0] || ''
  }, '无法读取下载器或分类配置。')
}

function save() {
  return perform(async () => {
    const body = payload()
    const data = responseData(await props.api.post(endpoint('save'), body, { feedback: 'silent' }))
    saved.value[body.downloader] = data.profile
    loadDraft(body.downloader)
    dirty.value = false
    notice.value = '已保存此下载器的分类设置。'
  }, '无法保存分类设置。')
}

function loadPreview() {
  plan.value = null
  results.value = []
  updates.value = []
  return perform(async () => {
    plan.value = responseData(await props.api.post(endpoint('preview'), payload(), { feedback: 'silent', timeout: 60000 }))
    updates.value = [...updateNames.value]
  }, '无法预览分类变更。')
}

function apply() {
  confirmUpdates.value = false
  if (busy.value || !plan.value || blockedReason.value) return
  const body = { ...payload(), revision: plan.value.revision, updates: [...updates.value] }
  plan.value = null
  updates.value = []
  return perform(async () => {
    const data = responseData(await props.api.post(endpoint('apply'), body, { feedback: 'silent', timeout: 300000 }))
    results.value = data.results
    const succeeded = data.results.filter(row => row.status === 'applied').length
    notice.value = `已核实 ${succeeded} 项写入，${data.results.length - succeeded} 项需要核对。`
  }, '未收到执行结果，请重新预览并核对 qB 中的分类。')
}

onMounted(load)
</script>

<template>
  <section class="manager" aria-label="下载器分类管理">
    <VSelect :model-value="selected || null" :items="options" label="qBittorrent 下载器"
      variant="outlined" density="comfortable" :disabled="busy" @update:model-value="selectDownloader" />
    <VAlert v-if="error" type="error" variant="tonal" density="compact" role="alert">{{ error }}</VAlert>
    <VAlert v-if="notice" type="info" variant="tonal" density="compact" role="status">{{ notice }}</VAlert>
    <VAlert v-if="!options.length && !busy && !error" type="info" variant="tonal">
      请先在 MoviePilot 的下载器设置中配置并启用 qBittorrent。
    </VAlert>
    <fieldset v-if="selected" class="editor" :disabled="busy">
      <VExpansionPanels v-model="expanded" variant="accordion">
        <VExpansionPanel v-for="{ kind, title, rows } in groups" :key="kind" :value="kind">
          <VExpansionPanelTitle>{{ title }} · {{ rows.filter(row => row.enabled).length }} 项启用</VExpansionPanelTitle>
          <VExpansionPanelText>
            <VTextField :model-value="profile.roots[kind] || ''" :label="title + '下载根目录'"
              placeholder="填写 qBittorrent 内可见的绝对路径" variant="outlined" density="compact"
              @update:model-value="value => { profile.roots[kind] = value || ''; changed() }" />
            <div v-for="row in rows" :key="keyOf(row)" class="category">
              <input v-model="row.enabled" type="checkbox" :aria-label="'同步 ' + row.name" @change="changed" />
              <div class="category-name"><strong>{{ row.name }}</strong><small>{{ row.path }} · {{ row.source }}</small></div>
              <VTextField v-model="row.alias" :aria-label="row.name + ' 的 qB 分类名'" placeholder="沿用分类路径"
                label="qB 分类名（可选）" hide-details variant="outlined" density="compact"
                @update:model-value="changed" />
              <VBtn v-if="row.custom" icon="mdi-delete-outline" variant="text" size="small"
                :aria-label="'移除 ' + row.name" @click="remove(row)" />
            </div>
            <div class="add">
              <VTextField v-model="additions[kind]" placeholder="例如 国产电影 或 专辑/现场"
                label="子分类路径" hide-details variant="outlined" density="compact" @keydown.enter.prevent="add(kind)" />
              <VBtn variant="tonal" prepend-icon="mdi-plus" @click="add(kind)">添加子分类</VBtn>
            </div>
          </VExpansionPanelText>
        </VExpansionPanel>
      </VExpansionPanels>
      <div class="actions">
        <VBtn variant="text" @click="emit('close')">关闭</VBtn>
        <VBtn variant="tonal" :disabled="busy" @click="save">保存配置</VBtn>
        <VBtn color="primary" :disabled="busy" @click="loadPreview">预览变更</VBtn>
      </div>
      <section v-if="plan || results.length" class="preview" aria-label="同步详情">
        <div class="preview-head">
          <h3>{{ plan ? '分类变更预览' : '同步结果' }}</h3>
          <template v-if="plan">
            <span>创建 {{ createCount }} 项 · 更新 {{ updates.length }} / {{ updateNames.length }} 项</span>
            <VBtn v-if="updateNames.length" variant="tonal" size="small"
              @click="updates = updates.length === updateNames.length ? [] : [...updateNames]">
              {{ updates.length === updateNames.length ? '取消全选更新' : '全选更新' }}
            </VBtn>
            <VBtn color="primary" :disabled="!!blockedReason || busy"
              @click="updates.length ? confirmUpdates = true : apply()">应用到此下载器</VBtn>
          </template>
        </div>
        <VAlert v-if="plan && blockedReason" type="info" variant="tonal" density="compact">{{ blockedReason }}</VAlert>
        <VAlert v-if="showMoveWarning" type="warning" variant="tonal" density="compact">
          {{ plan?.relocation ? '此 qB 的自动管理设置可能在分类路径更新后移动现有任务。' : '无法读取 qB 的自动迁移设置，更新分类路径可能移动现有任务。' }}
        </VAlert>
        <div class="table-wrap">
          <table>
            <thead><tr><th>更新</th><th>资源</th><th>qB 分类</th><th>当前路径</th><th>目标路径</th><th>状态</th></tr></thead>
            <tbody>
              <tr v-for="row in plan?.rows || results" :key="keyOf(row)">
                <td><input v-if="row.status === 'update'" v-model="updates" type="checkbox"
                  :value="row.name" :aria-label="'更新 '+ row.name" /></td>
                <td>{{ media[row.kind] }}</td><td>{{ row.name }}</td><td>{{ row.current || '—' }}</td>
                <td>{{ row.target || '—' }}</td><td>{{ status[row.status] }}<small v-if="row.message">{{ row.message }}</small></td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </fieldset>
    <VProgressLinear v-if="busy" indeterminate color="primary" aria-label="正在处理请求" />
    <VDialog v-model="confirmUpdates" max-width="460">
      <VCard title="确认更新分类路径">
        <VCardText>
          将在「{{ selected }}」中创建 {{ createCount }} 个分类，并修改 {{ updates.length }} 个已有分类的保存路径。
          <p v-if="showMoveWarning">qB 自动管理可能移动已有任务的文件。</p>
        </VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn @click="confirmUpdates = false">返回预览</VBtn>
          <VBtn color="primary" :disabled="busy" @click="apply">确认应用</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>
    <VDialog v-model="confirmSwitch" max-width="420">
      <VCard title="切换下载器？" text="此下载器有尚未保存的配置。">
        <VCardActions><VSpacer /><VBtn @click="confirmSwitch = false">继续编辑</VBtn>
          <VBtn color="primary" @click="selected = pendingSelection; confirmSwitch = false">放弃编辑并切换</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>
  </section>
</template>

<style scoped>
.manager { display: grid; gap: 12px; padding: 16px; }
input[type="checkbox"] { appearance: auto; width: 18px; height: 18px; cursor: pointer; accent-color: rgb(var(--v-theme-primary)); }
.editor { border: 0; margin: 0; padding: 0; min-width: 0; display: grid; gap: 16px; }
.category { display: grid; grid-template-columns: auto minmax(100px, 1fr) minmax(125px, 1fr) auto; gap: 8px; align-items: center; padding: 8px 0; border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.category-name { min-width: 0; overflow-wrap: anywhere; }
small { display: block; opacity: .72; }
.add, .actions, .preview-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.add { margin-top: 12px; }
.add :first-child { flex: 1; min-width: 150px; }
.actions { justify-content: flex-end; }
.preview { display: grid; gap: 10px; }
.preview-head { justify-content: space-between; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; text-align: left; }
th, td { border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); padding: 8px; vertical-align: top; }
td:nth-child(4), td:nth-child(5) { overflow-wrap: anywhere; min-width: 105px; }
@media (max-width: 480px) { .category { grid-template-columns: auto minmax(0, 1fr) auto; } .category-name + .v-input { grid-column: 2 / 3; grid-row: 2; } }
</style>
