<script setup>
import { computed, reactive, ref, watch } from 'vue'
import WeekGrid from './WeekGrid.vue'
import { accountKey, accountOptions, configPayload, newRule } from './schedule.mjs'

defineOptions({ inheritAttrs: false })
const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) },
  pluginId: String,
  api: Object,
})
const emit = defineEmits(['save', 'close'])
const draft = ref(null)
const accounts = ref([])
const selected = ref('')
const loadError = ref('')
const discoveryWarning = ref('')
const original = ref('')
const history = reactive(new Map())
const revision = ref(0)
let lastSave = ''

watch([() => props.initialConfig, () => props.pluginId], ([model, id], previous) => {
  // MoviePilot echoes the submitted config before its PUT finishes. It omits discovery fields.
  if (id === previous?.[1] && !model?.accounts && !model?.form_error && JSON.stringify(model) === lastSave) return
  lastSave = ''
  history.clear()
  revision.value++
  discoveryWarning.value = model?.form_error || ''
  accounts.value = Array.isArray(model?.accounts) ? model.accounts : []
  try {
    draft.value = configPayload(model)
    original.value = JSON.stringify(draft.value)
    selected.value = draft.value.rules.length ? accountKey(draft.value.rules[0]) : ''
    loadError.value = ''
  } catch (error) {
    draft.value = null
    selected.value = ''
    loadError.value = error.message
  }
}, { immediate: true })

const current = computed(() => draft.value?.rules.find(rule => accountKey(rule) === selected.value))
const choices = computed(() => accountOptions(accounts.value, draft.value?.rules || []))
const dirty = computed(() => draft.value && JSON.stringify(draft.value) !== original.value)

function add(account) {
  if (!account || !draft.value) return
  const key = accountKey(account)
  if (draft.value.rules.some(rule => accountKey(rule) === key)) return
  draft.value.rules.push(newRule(account))
  selected.value = key
}

function remove() {
  const rules = draft.value.rules
  const index = rules.findIndex(rule => accountKey(rule) === selected.value)
  if (index < 0) return
  history.delete(selected.value)
  rules.splice(index, 1)
  selected.value = rules.length ? accountKey(rules[Math.min(index, rules.length - 1)]) : ''
}

function changeWeek(week) {
  const rule = current.value
  if (JSON.stringify(week) === JSON.stringify(rule.week)) return
  if (!history.has(selected.value)) history.set(selected.value, [])
  history.get(selected.value).push(rule.week)
  rule.week = week
}

function undo() {
  const previous = history.get(selected.value)?.pop()
  if (previous) current.value.week = previous
}

function save() {
  if (!draft.value) return
  const payload = configPayload(draft.value)
  lastSave = JSON.stringify(payload)
  emit('save', payload)
}
</script>

<template>
  <section class="config" aria-label="Emby 播放时段控制配置">
    <header class="config-title">
      <div class="title-icon" aria-hidden="true"><VIcon icon="mdi-calendar-clock-outline" /></div>
      <h2>Emby 播放时段控制</h2>
    </header>
    <div class="form-body">
      <VAlert v-if="loadError" type="error" variant="tonal" role="alert">{{ loadError }}</VAlert>
      <template v-if="draft">
        <div class="master">
          <div><h3>启用时段控制</h3><p>时段外将禁用受管账号，影响所有 Emby 客户端。Emby 原有访问计划仍会生效。</p></div>
          <VSwitch v-model="draft.enabled" color="primary" hide-details inset aria-label="启用时段控制" />
        </div>
        <section class="accounts" aria-label="受管账号">
          <div class="accounts-head">
            <h3>受管账号</h3>
            <VSelect v-if="choices.length" :model-value="null" :items="choices" label="添加受管账号"
              variant="outlined" density="compact" hide-details prepend-inner-icon="mdi-account-plus-outline"
              @update:model-value="add" />
          </div>
          <p>「添加受管账号」只列出 Emby 普通账号。受管账号升为管理员后，插件会跳过该账号，以免时段限制影响管理员登录。</p>
          <VAlert v-if="discoveryWarning" type="warning" variant="tonal" density="compact" role="alert">{{ discoveryWarning }}</VAlert>
          <div v-if="draft.rules.length" class="account-list" role="group" aria-label="选择要编辑的账号">
            <button v-for="rule in draft.rules" :key="accountKey(rule)" type="button" class="account"
              :aria-pressed="accountKey(rule) === selected" @click="selected = accountKey(rule)">
              <VIcon icon="mdi-account-outline" size="19" />
              <span><strong>{{ rule.name }}</strong><small>{{ rule.server }}</small></span>
            </button>
          </div>
          <div v-else class="empty">
            <VIcon icon="mdi-account-clock-outline" size="28" /><strong>尚未添加受管账号</strong>
            <p>{{ choices.length ? '从上方选择 Emby 账号，设置它的每周播放时段。' : '请确认 MoviePilot 已连接 Emby，且服务器上有普通账号。' }}</p>
          </div>
        </section>
        <section v-if="current" class="schedule" :aria-label="current.name + ' 的播放时段'">
          <div class="schedule-head">
            <div><h3>每周播放时段</h3><p>{{ current.name }} · {{ current.server }} · 北京时间</p></div>
            <VBtn variant="text" size="small" prepend-icon="mdi-account-remove-outline" @click="remove">移除账号</VBtn>
          </div>
          <WeekGrid :key="revision + selected" :week="current.week" :can-undo="Boolean(history.get(selected)?.length)"
            @update:week="changeWeek" @undo="undo" />
        </section>
      </template>
    </div>
    <footer class="form-actions">
      <span v-if="dirty">有未保存的修改</span>
      <VBtn variant="text" @click="emit('close')">取消</VBtn>
      <VBtn color="primary" variant="flat" :disabled="!draft" @click="save">保存配置</VBtn>
    </footer>
  </section>
</template>

<style scoped>
.config {
  --line: rgba(var(--v-theme-on-surface), .15);
  --muted: rgba(var(--v-theme-on-surface), .7);
  background: rgb(var(--v-theme-surface)); color: rgb(var(--v-theme-on-surface)); min-width: 0;
}
.config :is(h2,h3,p) { margin: 0; }
.config h2 { font-size: 1.22rem; line-height: 1.35; }
.config h3 { font-size: 1rem; line-height: 1.45; }
.config p { font-size: .85rem; line-height: 1.55; color: var(--muted); }
.config-title, .form-actions, .master, .accounts-head, .account, .schedule-head { display: flex; align-items: center; }
.config-title { padding: 1rem 1.25rem; border-bottom: 1px solid var(--line); gap: .75rem; }
.title-icon {
  display: grid; place-items: center; width: 2.35rem; height: 2.35rem; border-radius: .65rem;
  color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .10);
}
.form-body { padding: 1.15rem 1.25rem; display: grid; gap: 1.15rem; }
.master, .schedule { border: 1px solid var(--line); border-radius: .75rem; }
.master, .schedule-head, .accounts-head { justify-content: space-between; gap: .8rem; }
.master, .schedule { padding: .9rem 1rem; }
.master :deep(.v-switch) { flex: none; }
.master p, .schedule-head p { margin-top: .2rem; overflow-wrap: anywhere; }
.accounts { display: grid; min-width: 0; gap: .65rem; }
.accounts-head :deep(.v-select) { flex: 0 1 18rem; min-width: 0; }
.account-list { display: flex; flex-wrap: wrap; gap: .45rem; }
.account {
  border: 1px solid var(--line); border-radius: .6rem; text-align: start; gap: .5rem; padding: .45rem .7rem;
  max-width: 100%; line-height: 1.35; overflow-wrap: anywhere;
}
.account span { display: grid; }
.account strong { font-size: .87rem; }
.account small { font-size: .75rem; color: var(--muted); }
.account[aria-pressed="true"] {
  border-color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .07); color: rgb(var(--v-theme-primary));
}
.account:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 2px; }
.empty {
  display: grid; justify-items: center; text-align: center; gap: .3rem; padding: 1.4rem .8rem;
  border: 1px dashed var(--line); border-radius: .7rem; color: var(--muted);
}
.empty strong { font-size: .94rem; color: rgb(var(--v-theme-on-surface)); }
.schedule { min-width: 0; }
.schedule-head { padding-bottom: .65rem; }
.form-actions { justify-content: flex-end; padding: .8rem 1.25rem; border-top: 1px solid var(--line); gap: .45rem; }
.form-actions span { margin-inline-end: auto; font-size: .77rem; color: var(--muted); }
@media (max-width: 540px) {
  .form-body { padding: .9rem; gap: .95rem; }
  .master, .schedule { padding: .75rem; }
  .config-title, .form-actions { padding-inline: .9rem; }
  .accounts-head { flex-wrap: wrap; gap: .6rem; }
  .accounts-head :deep(.v-select) { flex: 1 1 11rem; }
}
</style>
