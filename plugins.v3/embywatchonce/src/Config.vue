<script setup>
import { computed, h, ref, resolveComponent, shallowRef, watch } from 'vue'
import { ruleError, ruleValue } from './configRules.mjs'

defineOptions({ inheritAttrs: false })
const props = defineProps({
  initialConfig: { type: Object, required: true },
  pluginId: { type: String, required: true },
})
const emit = defineEmits(['save', 'switch', 'close'])
const schema = shallowRef([])
const draft = ref({})
const asArray = value => Array.isArray(value) ? value : []
const clone = value => JSON.parse(JSON.stringify(value))

watch([() => props.pluginId, () => props.initialConfig], ([id, config], previous) => {
  // MoviePilot echoes the submitted payload before its PUT completes, without the read-only form.
  if (!config?.watchonce_form && id === previous?.[0] && schema.value.length) return
  const { watchonce_form, ...values } = config || {}
  schema.value = asArray(watchonce_form)
  draft.value = clone(values)
  if (typeof draft.value.target === 'string') draft.value.target = [draft.value.target]
}, { immediate: true })

const nativeTags = new Set(['section', 'div', 'h3', 'h4', 'p', 'span', 'details', 'summary', 'fieldset', 'legend',
  'ol', 'li', 'dialog', 'code', 'a'])
const vuetifyTags = new Set(['VForm', 'VRow', 'VSwitch', 'VSelect', 'VTextField', 'VBtn', 'VAlert'])
const attributes = new Set(['class', 'style', 'type', 'label', 'model-value', 'readonly', 'hide-details', 'mobile-layout',
  'variant', 'color', 'density', 'min', 'max', 'step', 'hint', 'persistent-hint', 'items', 'multiple', 'chips',
  'closable-chips', 'clearable', 'no-data-text', 'no-gutters', 'role', 'aria-label', 'aria-haspopup', 'data-tag-row',
  'href', 'target', 'rel', 'disabled'])
const topFields = new Set(['enabled', 'notify', 'servers', 'target'])
const ruleFields = new Set(['completion_mode', 'progress_percent', 'required_plays', 'delay_minutes', 'libraries'])

const invalid = computed(() => asArray(draft.value.target).some(key =>
  [...ruleFields].some(field => ruleError(draft.value, key, field))))

function update(field, account, next) {
  const model = draft.value
  if (account) {
    model.account_rules ??= {}
    model.account_rules[account] = { ...model.account_rules[account], [field]: field === 'libraries' ? asArray(next) : next ?? '' }
  } else if (field === 'servers') {
    model.servers = asArray(next)
    model.target = asArray(model.target).filter(key =>
      typeof key === 'string' && model.servers.includes(key.slice(0, key.lastIndexOf('|'))))
  } else {
    model[field] = field === 'target' ? asArray(next) : next
  }
}

async function copyTag(event) {
  const dialog = event.currentTarget.closest('[data-tag-row]').querySelector('dialog')
  const tag = dialog.querySelector('code')
  const status = document.createTextNode('正在复制屏蔽标签…')
  dialog.querySelector('[role="status"]').replaceChildren(status)
  dialog.showModal()
  try {
    await navigator.clipboard.writeText(tag.textContent)
  } catch {
    if (!dialog.open || !status.isConnected) return
    const selection = window.getSelection()
    selection.selectAllChildren(tag)
    let copied = false
    try { copied = document.execCommand('copy') } catch {}
    if (!copied) {
      status.data = '请手动复制下方屏蔽标签'
      return
    }
    selection.removeAllRanges()
  }
  status.data = '屏蔽标签已复制'
}

function renderNode({ component, props: raw = {}, binding = {}, content = [], text }) {
  const account = binding.account
  const model = draft.value
  const targets = asArray(model.target)
  const visible = {
    account: () => targets.includes(account),
    targets: () => targets.length > 0,
    noTargets: () => targets.length === 0,
    progress: () => ruleValue(model, account, 'completion_mode') === 'progress',
  }
  if (binding.show && !visible[binding.show]?.()) return null

  // Only consume declarative properties. The JSON form also contains handlers for MoviePilot's legacy renderer.
  const attrs = Object.fromEntries(Object.entries(raw).filter(([key]) => attributes.has(key)))
  if (attrs.href && !/^https?:\/\//i.test(attrs.href)) delete attrs.href
  const field = binding.field || raw.model
  if ((account ? ruleFields : topFields).has(field)) {
    delete attrs['model-value']
    attrs.modelValue = account ? ruleValue(model, account, field) : model[field]
    if (account) attrs.errorMessages = ruleError(model, account, field)
    attrs['onUpdate:modelValue'] = value => update(field, account, value)
  }
  if (field === 'target') {
    const servers = asArray(model.servers)
    attrs.disabled = !servers.length
    attrs.items = asArray(binding.options).filter(option =>
      servers.includes(option.server) && (!option.savedOnly || targets.includes(option.value)))
  }
  if (binding.action === 'copyTag') attrs.onClick = copyTag
  if (binding.action === 'closeDialog') attrs.onClick = event => event.currentTarget.closest('dialog').close()
  if (component === 'dialog') attrs.onKeydown = event => { if (event.key === 'Escape') event.stopPropagation() }
  if (component === 'VForm') attrs.onSubmit = event => event.preventDefault()
  const children = () => text ?? content.map(renderNode)
  if (nativeTags.has(component)) return h(component, attrs, children())
  if (vuetifyTags.has(component)) return h(resolveComponent(component), attrs,
    text || content.length ? { default: children } : undefined)
  return null
}

const FormFields = () => schema.value.map(renderNode)
</script>

<template>
  <section class="config" aria-label="Emby 禁止复读配置">
    <h2>Emby 禁止复读配置</h2>
    <div class="content">
      <FormFields v-if="schema.length" />
      <VAlert v-else type="error" variant="tonal" role="alert">配置表单读取失败，请重新打开配置。</VAlert>
    </div>
    <footer>
      <VBtn variant="tonal" prepend-icon="mdi-database-eye-outline" @click="emit('switch')">打标记录</VBtn>
      <VSpacer />
      <VBtn variant="text" @click="emit('close')">取消</VBtn>
      <VBtn color="primary" variant="flat" :disabled="!schema.length || invalid" @click="emit('save', clone(draft))">保存</VBtn>
    </footer>
  </section>
</template>

<style scoped>
.config { --line: rgba(var(--v-theme-on-surface), .15); min-width: 0; }
h2, footer, .content { padding: 1rem 1.2rem; }
h2 { font-size: 1.22rem; border-bottom: 1px solid var(--line); }
footer { display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; border-top: 1px solid var(--line); }
@media (max-width: 480px) { h2, footer, .content { padding-inline: .85rem; } }
</style>
