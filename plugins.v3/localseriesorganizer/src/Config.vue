<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { MASK, configIssue, configPayload, newTask, readConfig } from './organizer.mjs'

defineOptions({inheritAttrs:false})
const props = defineProps({initialConfig:{type:Object, default:() => ({})}, api:Object, pluginId:String})
const emit = defineEmits(['save','close'])
const draft = ref(null)
const original = ref('')
const selected = ref('')
const previousUrl = ref('')
const loadError = ref('')
const problem = ref(null)
const confirmDelete = ref(false)
const providerPanel = ref(null)
const form = ref(null)
const current = computed(() => draft.value?.tasks.find(t => t.id === selected.value))
const dirty = computed(() => draft.value && JSON.stringify(draft.value) !== original.value)
watch([() => props.initialConfig, () => props.pluginId], ([model]) => {
  try {
    const normalized = readConfig(model)
    selected.value = normalized.tasks.some(t => t.id === selected.value) ? selected.value : normalized.tasks[0]?.id || ''
    draft.value = normalized
    original.value = JSON.stringify(normalized)
    previousUrl.value = normalized.ai_url
    loadError.value = ''
  } catch (e) { draft.value = null; loadError.value = e.message }
  problem.value = null
  confirmDelete.value = false
}, {immediate:true})
function pick(id) {
  selected.value = id
  confirmDelete.value = false
}
function add() {
  const task = newTask()
  draft.value.tasks.push(task)
  pick(task.id)
  nextTick(() => form.value?.querySelector('[name="name"]')?.focus())
}
function remove() {
  const tasks = draft.value.tasks
  const i = tasks.findIndex(t => t.id === selected.value)
  if (i < 0) return
  tasks.splice(i, 1)
  pick(tasks[Math.min(i, tasks.length-1)]?.id || '')
}
function save() {
  problem.value = configIssue(draft.value, previousUrl.value)
  if (problem.value) {
    if (problem.value.id) pick(problem.value.id)
    else if (providerPanel.value) providerPanel.value.open = true
    nextTick(() => {
      const el = form.value?.querySelector('[name="' + problem.value?.field + '"]')
      if (el?.closest('details')) el.closest('details').open = true
      el?.focus()
    })
    return
  }
  emit('save', configPayload(draft.value))
}
</script>
<template>
  <section class="lso" aria-label="通用视频剧集整理配置">
    <header class="lso-head">
      <span class="lso-icon"><VIcon icon="mdi-folder-play-outline" /></span>
      <div><h2>通用视频剧集整理</h2><p>配置资料目录，在插件详情中预览和执行整理。</p></div>
    </header>
    <div v-if="loadError" class="lso-body"><p class="lso-alert error" role="alert">{{ loadError }}</p><footer class="lso-footer"><button type="button" class="lso-btn" @click="emit('close')">关闭</button></footer></div>
    <form v-if="draft" ref="form" class="lso-body" novalidate @submit.prevent="save">
      <p v-if="initialConfig?.form_error" class="lso-alert error" role="alert">{{initialConfig.form_error}}</p>
      <div class="lso-section-title">
        <h3>整理任务 <span class="lso-count">{{ draft.tasks.length }}</span></h3>
        <button type="button" class="lso-btn secondary" @click="add"><VIcon icon="mdi-plus" size="17" />添加任务</button>
      </div>
      <div v-if="!current" class="lso-empty"><VIcon icon="mdi-folder-plus-outline" size="30" /><strong>还没有整理任务</strong><p>添加第一条任务，选择要整理的源目录和 Emby 电视剧库的目标目录。</p></div>
      <div v-else class="lso-layout">
        <nav class="lso-task-list" aria-label="选择编辑任务">
          <button v-for="(task,i) in draft.tasks" :key="task.id" type="button" :aria-pressed="task.id === selected" @click="pick(task.id)">
            <VIcon icon="mdi-folder-outline" size="18"/><span>{{ task.name || '未命名任务 ' + (i+1) }}</span>
          </button>
        </nav>
        <section class="lso-panel lso-editor" :key="current.id" aria-label="任务设置">
          <div class="lso-section-title"><h4>目录与文件</h4><button type="button" class="lso-text" @click="confirmDelete = !confirmDelete">移除任务</button></div>
          <div v-if="confirmDelete" class="lso-alert warn"><p>保存后将移除这条任务及其定时计划。已有目标文件保留。</p><div class="lso-buttons"><button type="button" class="lso-btn" @click="confirmDelete=false">保留任务</button><button type="button" class="lso-btn danger" @click="remove">确认移除</button></div></div>
          <label class="lso-field">任务名称<input name="name" v-model="current.name" placeholder="例如：公开课" autocomplete="off"/></label>
          <div class="lso-fields">
            <label class="lso-field">源目录<input name="source" v-model="current.source" placeholder="/media/courses" spellcheck="false" /></label>
            <label class="lso-field">目标目录<input name="target" v-model="current.target" placeholder="/library/series" spellcheck="false" /></label>
          </div>
          <p class="lso-hint">填写 MoviePilot 容器内的绝对路径。请为输出选择独立目录。</p>
          <div class="lso-fields">
            <label class="lso-field">文件整理方式<select v-model="current.transfer"><option value="link">硬链接</option><option value="link_copy">硬链接失败时复制</option><option value="copy">复制文件</option></select></label>
            <label class="lso-field">旧格式处理<select v-model="current.compat"><option value="original">保留原文件</option><option value="remux">优先换封装</option><option value="transcode">兼容转码（H.264 / AAC）</option></select></label>
          </div>
          <details class="lso-detail"><summary>识别与定时</summary>
            <div class="lso-fold">
              <label class="lso-field">根目录散集归属<input name="root_show" v-model="current.root_show" placeholder="留空时在预览中确认" /></label>
              <label class="lso-field">视频扩展名<input name="extensions" v-model="current.extensions" placeholder="留空使用内置列表" /><small>多个扩展名以逗号分隔，例如 .mp4, .mkv, .dat。</small></label>
              <label class="lso-field">自动整理间隔（分钟）<input name="interval" type="number" min="0" step="1" v-model.number="current.interval" /><small>0 表示仅手动整理。正整数将按该间隔自动扫描并执行可整理项目。</small></label>
            </div>
          </details>
          <details class="lso-detail"><summary>封面与缩略图</summary><div class="lso-fold">
            <label class="lso-field">封面来源<select v-model="current.art"><option value="local">现有图片与本地模板</option><option value="ai">现有图片、AI 生成与本地回退</option></select></label>
            <template v-if="current.art === 'ai'">
              <label class="lso-field">发给模型的主题词<input name="ai_theme" v-model="current.ai_theme" placeholder="例如：暖色纸艺，简洁几何构图" /><small>请仅填写允许发送给图像服务的内容。</small></label>
              <label class="lso-field">每次 AI 出图上限<input name="ai_limit" type="number" min="0" step="1" v-model.number="current.ai_limit" /></label>
              <label class="lso-check"><input type="checkbox" v-model="current.ai_episodes" />允许为分集生成 AI 缩略图</label>
            </template>
            <label class="lso-check"><input type="checkbox" v-model="current.art_locked" />锁定已有图片</label>
          </div></details>
        </section>
      </div>
      <details ref="providerPanel" class="lso-provider lso-detail"><summary><VIcon icon="mdi-image-multiple-outline" size="19"/>共享图像服务</summary>
        <div class="lso-fold">
          <p>各任务共用此连接。保存后可在插件详情中测试出图。</p>
          <label class="lso-field">服务地址<input name="ai_url" v-model="draft.ai_url" type="url" placeholder="https://…/v1" autocomplete="off" spellcheck="false" /></label>
          <div class="lso-fields">
            <label class="lso-field">图像模型<input v-model="draft.ai_model" name="ai_model" placeholder="模型名称" spellcheck="false" /></label>
            <div class="lso-field"><label>服务密钥<input name="ai_key" type="password" :value="draft.ai_key === MASK ? '' : draft.ai_key" :placeholder="draft.ai_key === MASK ? '已保存 · ' + MASK : '本地服务可留空'" autocomplete="new-password" @input="draft.ai_key = $event.target.value" /></label>
              <button v-if="draft.ai_key" type="button" class="lso-text" @click="draft.ai_key=''">清除密钥</button>
            </div>
          </div>
        </div>
      </details>
      <p v-if="problem" class="lso-alert error" role="alert">{{ problem.text }}</p>
      <footer class="lso-footer"><small v-if="dirty">有未保存的修改</small><button type="button" class="lso-btn" @click="emit('close')">取消</button><button type="submit" class="lso-btn primary">保存配置</button></footer>
    </form>
  </section>
</template>
<style src="./organizer.css"></style>
