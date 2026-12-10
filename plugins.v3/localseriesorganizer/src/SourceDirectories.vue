<script setup>
import { ref, watch } from 'vue'
import { apiData, directorySummary } from './organizer.mjs'

const props = defineProps({api:Object,pluginId:String,task:Object,busy:Boolean,active:Boolean,current:String,lastUpdate:String})
const emit = defineEmits(['select','scan'])
const directories = ref([])
const loading = ref(false)
const error = ref('')
const revision = ref(0)
const timeFormat = new Intl.DateTimeFormat('zh-CN',{dateStyle:'short',timeStyle:'short'})
watch([() => props.pluginId,() => props.task.id,() => props.task.source,() => props.task.target,
  () => props.active,() => props.lastUpdate,revision], async (values,previous,onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  if (values.slice(0,4).some((value,i) => value !== previous?.[i])) directories.value = []
  if (!props.active) return
  error.value = ''
  loading.value = true
  try {
    const result = apiData(await props.api.post('plugin/'+props.pluginId+'/source_directories',{task_id:props.task.id},{feedback:'silent'}))
    if (!Array.isArray(result?.directories)) throw Error('目录列表格式异常')
    if (current) directories.value = result.directories.filter(dir => !/^@?eadir$/i.test(dir.name)).map(dir => ({
      ...dir, ...directorySummary(dir.summary),
      recorded:dir.summary?.updated_at ? timeFormat.format(new Date(dir.summary.updated_at)) : '',
    }))
  } catch (e) {
    if (current) error.value = e?.message || '读取源目录失败'
  } finally {
    if (current) loading.value = false
  }
},{immediate:true})
</script>
<template>
  <section class="lso-source-dirs" aria-label="选择扫描目录">
    <div class="lso-section-title"><h3>选择扫描目录</h3><div class="lso-buttons">
      <button type="button" class="lso-text" :disabled="loading" @click="revision++">刷新目录</button>
      <button type="button" class="lso-btn" :disabled="busy" @click="emit('scan',{})">扫描全部</button>
    </div></div>
    <p v-if="loading && !directories.length" role="status">正在读取一级子目录…</p>
    <p v-else-if="error" role="alert" class="lso-alert error">{{error}}</p>
    <template v-else-if="directories.length">
      <p>选择目录可查看已存记录。</p>
      <div class="lso-directory-grid">
        <button v-for="dir in directories" :key="dir.name" type="button" class="lso-btn" :class="{'lso-directory-complete':dir.kind==='directory' && dir.complete,'lso-delegated':dir.kind==='delegated'}"
          :aria-current="dir.name === current ? 'true' : undefined" :disabled="dir.kind !== 'directory'"
          @click="emit('select',dir.name)">
          <VIcon :icon="dir.complete ? 'mdi-folder-check-outline' : 'mdi-folder-outline'" size="17"/>
          <span class="lso-directory-info"><strong>{{dir.name}}</strong>
            <small v-if="dir.kind === 'delegated'">由 {{dir.managed_by.join('、')}} 整理</small>
            <small v-else-if="dir.kind !== 'directory'">{{dir.kind === 'disc' ? '光盘目录' : '已忽略'}}</small>
            <template v-else>
              <small><b v-if="dir.label">{{dir.label}}</b>{{dir.label && dir.detail ? ' · ' : ''}}{{dir.detail}}</small>
              <small v-for="child in dir.delegated_subdirs" :key="child.path">{{child.path}} · 由 {{child.tasks.join('、')}} 整理</small>
              <time v-if="dir.recorded" :datetime="dir.summary.updated_at">{{dir.recorded}}</time>
            </template>
          </span>
        </button>
      </div>
      <div v-if="current" class="lso-section-title lso-directory-action">
        <strong>{{current}}</strong>
        <button type="button" class="lso-btn primary" :disabled="busy || !directories.some(d=>d.name===current && d.kind==='directory')"
          @click="$event.detail < 2 && emit('scan',{source_dir:current})">扫描此目录</button>
      </div>
    </template>
    <p v-else>源目录下没有子目录。点击「扫描全部」可扫描根目录中的文件。</p>
  </section>
</template>
