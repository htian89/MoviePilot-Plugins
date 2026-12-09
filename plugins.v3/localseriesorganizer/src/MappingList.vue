<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef } from 'vue'
import { actionLabels, apiData, displayValue, mappingKinds, mappingPaths, mappingQuery, numbered } from './organizer.mjs'

import SnapshotNotice from './SnapshotNotice.vue'

const props = defineProps({api:{type:Object,required:true},pluginId:{type:String,required:true},taskId:{type:String,required:true},busy:Boolean})
const emit = defineEmits(['changed'])
const removal = ref(null)
const dialog = ref(null)
const removing = ref(false)
const message = ref('')
const filters = reactive({show:'',season:'',kind:'',query:''})
const result = shallowRef(null)
const applied = shallowRef(null)
const loading = ref(false)
const error = ref('')
let ticket = 0
const pageSize = 50
const totalPages = computed(() => Math.max(1,Math.ceil((result.value?.total || 0) / (result.value?.page_size || pageSize))))
const rows = computed(() => (result.value?.rows || []).map(row => ({...row,paths:mappingPaths(row,result.value)})))
const seasons = computed(() => applied.value?.show === filters.show ? (result.value?.seasons || []) : [])
const filterChanged = computed(() => applied.value && JSON.stringify(mappingQuery(props.taskId,filters)) !== JSON.stringify(mappingQuery(props.taskId,applied.value)))
async function load(page = 1, scope = filters) {
  const requested = {...scope}
  const id = ++ticket
  loading.value = true
  error.value = ''
  try {
    const body = apiData(await props.api.post('plugin/'+props.pluginId+'/mappings',
      mappingQuery(props.taskId,requested,page,pageSize),{feedback:'silent'}))
    if (id !== ticket) return
    if (body?.ok !== true || !Array.isArray(body.rows) || !Array.isArray(body.shows) || !Array.isArray(body.seasons)
      || !Number.isInteger(body.total) || body.total < 0 || !Number.isInteger(body.page) || body.page < 1
      || !Number.isInteger(body.page_size) || body.page_size < 1) throw Error('文件映射查询结果格式异常。')
    result.value = body
    applied.value = requested
  } catch (e) {
    if (id === ticket) error.value = e?.message || '查询文件映射失败。'
  } finally {
    if (id === ticket) loading.value = false
  }
}
function refresh() {
  load(!result.value || filterChanged.value ? 1 : result.value.page)
}
function changeShow() {
  filters.season = ''
  load()
}
async function forget(confirm = false) {
  if (removing.value || loading.value || props.busy || !filters.show) return
  const show = filters.show
  const request = {task_id:props.taskId,show}
  if (confirm) {
    if (!removal.value || removal.value.show !== show) return
    request.token = removal.value.token
  }
  removing.value = true
  message.value = error.value = ''
  try {
    const body = apiData(await props.api.post('plugin/'+props.pluginId+'/forget_show',request,{feedback:'silent'}))
    if (body?.ok !== true || !Number.isInteger(body.files) || (!confirm && !body.token)) throw Error('无法核实清理结果，请刷新文件映射。')
    if (confirm) {
      removal.value = null
      message.value = '已清理「' + show + '」的 ' + body.files + ' 条文件映射。'
      Object.assign(filters,{show:'',season:'',kind:'',query:''})
      emit('changed')
      await load()
    } else {
      removal.value = {show,files:body.files,token:body.token}
      await nextTick()
      dialog.value?.showModal()
    }
  } catch (e) {
    removal.value = null
    error.value = e?.message || '清理记录失败。'
  } finally { removing.value = false }
}
function changePage(step) {
  const page = result.value.page + step
  if (!loading.value && page >= 1 && page <= totalPages.value) load(page,applied.value)
}
onMounted(() => load())
onBeforeUnmount(() => { ticket++ })
</script>

<template>
  <section class="lso-fold lso-mappings" aria-label="文件映射">
    <div class="lso-section-title"><h3>文件映射</h3><button type="button" class="lso-btn" :disabled="loading || removing" @click="refresh"><VIcon icon="mdi-refresh" size="16"/>刷新映射</button></div>
    <p>查询已整理文件的台账关系，不会启动扫描或整理，也不会重新检查磁盘文件。</p>
    <form class="lso-fold" @submit.prevent="load()">
      <div class="lso-fields">
        <label class="lso-field">剧名<select v-model="filters.show" :disabled="loading || removing" @change="changeShow"><option value="">全部剧</option><option v-for="item in result?.shows || []" :key="item.show" :value="item.show">{{item.show}}（{{item.count}}）</option></select></label>
        <label class="lso-field">季号<select v-model="filters.season" :disabled="loading || !filters.show" @change="load()"><option value="">全部季（含剧级文件）</option><option v-for="item in seasons" :key="item.season" :value="item.season">{{item.season_name || ('第 '+item.season+' 季')}}（{{item.count}}）</option></select></label>
        <label class="lso-field">文件类型<select v-model="filters.kind" :disabled="loading || removing" @change="load()"><option value="">全部类型</option><option v-for="(label,key) in mappingKinds" :key="key" :value="key">{{label}}</option></select></label>
        <label class="lso-field">搜索文件<input v-model="filters.query" type="search" :disabled="loading || removing" placeholder="文件名、标题或路径"/></label>
      </div>
      <div class="lso-buttons"><button type="submit" class="lso-btn primary" :disabled="loading || removing"><VIcon icon="mdi-magnify" size="17"/>查询</button>
        <button v-if="filters.show" type="button" class="lso-btn" :disabled="busy || loading || removing" @click="forget()">清理已删除剧的记录</button></div>
    </form>
    <dialog v-if="removal" ref="dialog" class="lso-dialog" aria-label="清理整剧记录" @close="removal=null">
      <h3>清理「{{removal.show}}」的整理记录？</h3>
      <p>将清理整部剧的 {{removal.files}} 条文件映射，并移除对应的撤销记录。磁盘文件会保留。源文件仍在时，下次扫描可重新整理。</p>
      <div class="lso-buttons"><button autofocus type="button" class="lso-btn" :disabled="removing" @click="removal=null">返回</button>
        <button type="button" class="lso-btn" :disabled="busy || removing" @click="forget(true)">确认清理整剧记录</button></div>
    </dialog>
    <p v-if="message" class="lso-hint" role="status">{{message}}</p>
    <p v-if="error" class="lso-alert error" role="alert">{{error}}<template v-if="result">；保留上次查询结果。</template></p>
    <p v-if="loading" class="lso-hint" role="status">{{result ? '正在查询；当前显示上次查询结果。' : '正在查询文件映射…'}}</p>
    <p v-if="filterChanged && !loading && !error" class="lso-hint">筛选条件已修改，请查询以更新结果。</p>
    <template v-if="result">
      <SnapshotNotice :snapshot="result"/>
      <p v-if="result.pending" class="lso-alert warn" role="status">部分记录尚未完成提交，当前仅显示已提交的台账记录。</p>
      <div class="lso-section-title"><strong>共 {{result.total.toLocaleString()}} 个文件</strong><small>第 {{result.page}} / {{totalPages}} 页</small></div>
      <div v-if="!rows.length" class="lso-empty"><strong>{{result.pending ? '暂无已提交的匹配记录' : '没有匹配的文件映射'}}</strong><p>调整筛选条件，或整理完成后再刷新。</p></div>
      <article v-for="(row,i) in rows" :key="row.dest + ':' + i" class="lso-run lso-mapping-row">
        <div class="lso-section-title"><strong>{{row.title || row.show || row.dest}}</strong><span class="lso-badge" :class="row.kind === 'duplicate' && !row.paths.target ? 'review' : ''">{{mappingKinds[row.kind] || row.kind}}</span></div>
        <small>{{row.show || '未记录剧名'}}<template v-if="row.season != null"> · {{row.episode > 0 ? numbered(row) : ('第 '+row.season+' 季')}}</template><template v-else> · 剧级文件 / 季号未记录</template></small>
        <dl class="lso-paths">
          <dt>来源关系</dt><dd>{{row.paths.relation}}</dd>
          <dt>源文件</dt><dd class="lso-mapping-path"><span>{{row.paths.source || '—'}}</span><small v-if="row.paths.sourceNote" class="lso-mapping-note">{{row.paths.sourceNote}}</small></dd>
          <template v-if="row.kind === 'duplicate'">
            <dt>重复状态</dt><dd>{{row.paths.target ? '台账引用有效（未单独发布）' : '台账引用失效或未确认（无当前有效目标）'}}</dd>
            <dt>当前引用目标</dt><dd class="lso-mapping-path">{{row.paths.target || '无当前有效目标'}}</dd>
            <template v-if="row.paths.canonicalTarget"><dt>原登记目标</dt><dd class="lso-mapping-path">{{row.paths.canonicalTarget}}</dd></template>
            <template v-if="row.duplicate_sha256"><dt>SHA-256</dt><dd class="lso-mapping-path">{{row.duplicate_sha256}}</dd></template>
            <template v-if="row.duplicate_reason"><dt>重复说明</dt><dd>{{displayValue(row.duplicate_reason)}}</dd></template>
          </template>
          <template v-else><dt>目标文件</dt><dd class="lso-mapping-path">{{row.paths.target || '—'}}</dd></template>
          <template v-if="row.paths.owner"><dt>{{row.kind === 'duplicate' ? '重复于源文件' : '关联视频'}}</dt><dd class="lso-mapping-path"><span>{{row.paths.owner}}</span><small v-if="row.paths.ownerNote" class="lso-mapping-note">{{row.paths.ownerNote}}</small></dd></template>
          <template v-if="row.action"><dt>整理方式</dt><dd>{{actionLabels[row.action] || row.action}}</dd></template>
          <template v-if="row.run"><dt>运行批次</dt><dd class="lso-mapping-path">{{row.run}}</dd></template>
        </dl>
      </article>
      <div v-if="totalPages > 1" class="lso-pagination">
        <button type="button" class="lso-btn" :disabled="loading || result.page <= 1" @click="changePage(-1)">上一页</button>
        <span>第 {{result.page}} / {{totalPages}} 页</span>
        <button type="button" class="lso-btn" :disabled="loading || result.page >= totalPages" @click="changePage(1)">下一页</button>
      </div>
    </template>
  </section>
</template>
