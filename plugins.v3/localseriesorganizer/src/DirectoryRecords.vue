<script setup>
import { computed, ref, watch } from 'vue'
import { apiData, directoryStateLabels, numbered } from './organizer.mjs'

const props = defineProps({api:Object, pluginId:String, taskId:String, directory:String, lastUpdate:String})
const page = ref(1)
const revision = ref(0)
const result = ref(null)
const error = ref('')
const pages = computed(() => Math.max(1, Math.ceil((result.value?.total || 0) / (result.value?.page_size || 50))))
watch([page, revision, () => props.lastUpdate], async (_, __, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  error.value = ''
  result.value = null
  try {
    const data = apiData(await props.api.post('plugin/'+props.pluginId+'/directory_records',
      {task_id:props.taskId, source_dir:props.directory, page:page.value}, {feedback:'silent'}))
    if (!Array.isArray(data?.rows)) throw Error('目录记录格式异常')
    if (!current) return
    result.value = data
    if (page.value > pages.value) page.value = pages.value
  } catch (e) {
    if (current) error.value = e?.message || '读取目录记录失败'
  }
}, {immediate:true})
</script>
<template>
  <section class="lso-saved-records" aria-label="已存记录">
    <div class="lso-section-title"><h3>{{directory}} · 已存记录</h3>
      <span v-if="result" class="lso-tag">共 {{result.total}} 项</span></div>
    <p v-if="error" class="lso-alert error" role="alert">{{error}} <button type="button" class="lso-text" @click="revision++">重新读取记录</button></p>
    <p v-else-if="!result" class="lso-hint" role="status">正在读取已存记录…</p>
    <template v-else>
      <p v-if="result.stale" class="lso-hint">这些记录待复查，扫描此目录可核对文件现状。</p>
      <p v-if="!result.total" class="lso-hint">暂无已存记录。点击「扫描此目录」可生成预览。</p>
      <template v-else>
        <p v-if="result.source==='ledger'" class="lso-hint">显示已登记的文件映射。扫描此目录后也会保存待整理项。</p>
        <ul class="lso-saved-list"><li v-for="row in result.rows" :key="row.kind + '/' + row.rel">
          <div><strong>{{row.title || row.rel.split('/').pop()}}</strong><small>{{row.rel}}</small>
            <small v-if="row.reason">{{row.reason}}</small></div>
          <span class="lso-tag">{{row.kind === 'episode' ? numbered(row) : row.kind === 'standalone' ? '独立资料' : '附件'}}</span>
          <span>{{directoryStateLabels[row.state] || row.state}}</span>
        </li></ul>
        <div v-if="pages>1" class="lso-pagination">
          <button type="button" class="lso-btn" :disabled="page===1" @click="page--">上一页</button>
          <span>第 {{page}} / {{pages}} 页</span>
          <button type="button" class="lso-btn" :disabled="page===pages" @click="page++">下一页</button>
        </div>
      </template>
    </template>
  </section>
</template>
