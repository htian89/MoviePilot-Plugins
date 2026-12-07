<script setup>
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { apiData, displayValue, runKinds, runStates } from './organizer.mjs'
import PreviewList from './PreviewList.vue'
import PosterDialog from './PosterDialog.vue'

defineOptions({inheritAttrs:false})
const props = defineProps({api:{type:Object,required:true},pluginId:{type:String,required:true}})
const emit = defineEmits(['close'])
const data = shallowRef(null)
const selected = ref('')
const tab = ref('preview')
const readError = ref('')
const error = ref('')
const notice = ref('')
const loading = ref(false)
const sending = ref(false)
const confirming = ref(null)
const dialog = ref(null)
const poster = ref(null)
const artShow = ref('')
const artSeason = ref('')
const historyPage = ref(1)
const historySize = 10
let timer
let ticket = 0
let lifetime = 0
let disposed = false
const tasks = computed(() => data.value?.tasks || [])
const task = computed(() => tasks.value.find(t => t.id === selected.value))
const job = computed(() => data.value?.job)
const running = computed(() => ['running','queued'].includes(job.value?.status))
const busy = computed(() => running.value || sending.value || Boolean(readError.value))
const preview = computed(() => data.value?.preview?.task_id === selected.value ? data.value.preview : null)
const history = computed(() => (data.value?.history || []).filter(r => r.task_id === selected.value))
const historyPages = computed(() => Math.max(1,Math.ceil(history.value.length / historySize)))
const historyRows = computed(() => history.value.slice((historyPage.value-1)*historySize,historyPage.value*historySize))
const resultLabels = { written:'已写入', existing:'已存在', skipped:'跳过', failed:'失败', generated:'已生成', removed:'已撤销', restored:'已恢复', kept:'保留', processed:'已处理' }
const runName = r => runKinds[r.kind] || r.kind
const stateName = r => runStates[r.status] || r.status
const taskName = id => tasks.value.find(t => t.id === id)?.name || id
function summary(result) {
  return Object.entries(result || {}).filter(([key,n]) => resultLabels[key] && Number.isFinite(n)).map(([key,n]) => resultLabels[key] + ' ' + n).join(' · ')
}
function problems(result) {
  return [result?.errors, result?.art_errors, result?.artwork?.errors].flatMap(items => Array.isArray(items) ? items : items ? [items] : [])
}
function testImageData(run) {
  const image = run.result?.image
  return run.kind === 'test_image' && typeof image === 'string' && /^data:image\/(jpeg|png);base64,/i.test(image) ? image : ''
}
function timeLabel(value) {
  if (value == null || value === '') return ''
  const date = new Date(typeof value === 'number' && value < 1e12 ? value*1000 : value)
  return Number.isNaN(date.valueOf()) ? String(value) : date.toLocaleString('zh-CN',{hour12:false})
}
function setTimer() {
  clearTimeout(timer)
  if (!disposed) timer = setTimeout(load, running.value ? 1200 : 15000)
}
async function load() {
  if (disposed) return
  clearTimeout(timer)
  const id = ++ticket
  loading.value = true
  try {
    const body = apiData(await props.api.get('plugin/'+props.pluginId+'/status',{feedback:'silent'}))
    if (id !== ticket || disposed) return
    if (!Array.isArray(body?.tasks) || (body.preview && !Array.isArray(body.preview.rows))) throw Error('服务器返回的整理状态格式异常。')
    data.value = body
    if (!tasks.value.some(t => t.id === selected.value)) selected.value = tasks.value[0]?.id || ''
    historyPage.value = Math.min(historyPage.value, historyPages.value)
    readError.value = ''
  } catch (e) { if (id === ticket && !disposed) readError.value = e?.message || '读取插件状态失败。' }
  finally { if (id === ticket && !disposed) { loading.value = false; setTimer() } }
}
watch(() => props.pluginId, () => { lifetime++; data.value = null; error.value = ''; notice.value = ''; load() }, {immediate:true})
watch(selected, () => { error.value=''; notice.value=''; confirming.value=null; poster.value=null; historyPage.value=1; artShow.value=''; artSeason.value='' })
onBeforeUnmount(() => { disposed=true; lifetime++; ticket++; clearTimeout(timer) })
async function post(name, body) {
  if (sending.value) return
  const id = lifetime
  sending.value = true
  error.value = ''
  notice.value = ''
  try {
    const result = apiData(await props.api.post('plugin/'+props.pluginId+'/'+name,body,{feedback:'silent'}))
    if (id !== lifetime) return
    if (result?.ok !== true) throw Error('无法确认操作结果，请刷新状态。')
    notice.value = name === 'cancel' ? '已申请取消，正在等待当前操作结束。' : '已提交' + (runKinds[name] || '操作') + '。'
  } catch (e) { if (id === lifetime) error.value = e?.message || '操作失败。' }
  finally {
    if (id === lifetime) {
      await load()
      sending.value = false
    }
  }
}
function scan(options={overrides:{},reorder:false}) {
  if (!busy.value && task.value) post('preview', {task_id:task.value.id,...options})
}
function ask(name, body, title, text, button) {
  if (busy.value || !task.value) return
  confirming.value = {name,body:{task_id:task.value.id,...body},title,text,button}
  nextTick(() => dialog.value?.showModal())
}
function execute({scope,count,existing,token,reorder}) {
  const label = scope.show ? scope.show + (scope.season != null ? ' · 第 ' + scope.season + ' 季' : ' · 整剧') : task.value.name + ' · 整个任务'
  ask('execute',{...scope,token},'执行整理？','将在「' + label + '」写入 ' + count + ' 个待整理项目，并核对 ' + existing + ' 个已有项目。此范围包含被筛选隐藏的项目。' + (reorder ? '这次重排可能改变已有集号和文件名。' : ''),'确认执行')
}
function undoName(run) {
  return ['art_replace','artwork'].includes(run.kind) ? '撤销本次图片操作' : '撤销本次整理'
}
function rollback(run) {
  ask('rollback',{run_id:run.result?.run_id || run.id},undoName(run) + '？','将核对本次运行的文件记录，移除新增产物或恢复已替换的文件。已被其他程序修改的产物会跳过。','确认撤销')
}
function refreshArt(scope = {}) {
  poster.value = null
  const label = scope.show ? scope.show + (scope.season != null ? ' · 第 ' + scope.season + ' 季' : '') : task.value.name
  ask('artwork',{...scope,refresh:true},'重新生成图片？','将更新「' + label + '」范围内由插件管理且未锁定的图片。启用 AI 时会使用已配置的出图额度。','确认生成')
}
function testImage() {
  ask('test_image',{},'测试图像服务？','将使用本任务已保存的主题词向图像服务请求一次出图，服务方可能计费。','开始测试')
}
function confirmAction() {
  const choice = confirming.value
  if (!choice || busy.value || choice.body.task_id !== selected.value) return
  if (choice.name === 'execute' && preview.value?.token !== choice.body.token) {
    confirming.value=null
    error.value='预览已更新，请核对最新清单后再次执行。'
    return
  }
  confirming.value=null
  post(choice.name,choice.body)
}
function openPoster() {
  const show = artShow.value.trim()
  const season = Number(artSeason.value)
  if (!show || (artSeason.value !== '' && (!Number.isInteger(season) || season < 0))) return
  poster.value = artSeason.value !== '' ? {show,season} : {show}
}
</script>
<template>
  <section class="lso" aria-label="剧集整理工作台">
    <header class="lso-head"><span class="lso-icon"><VIcon icon="mdi-folder-play-outline"/></span>
      <div><h2>通用视频剧集整理</h2><p>将本地课程、讲座和专题整理为 Emby 剧集。</p></div>
      <button type="button" class="lso-btn lso-push" :disabled="loading || sending" @click="load"><VIcon icon="mdi-refresh" size="16"/>刷新</button>
    </header>
    <div class="lso-body">
      <p v-if="readError" class="lso-alert error" role="alert">{{ readError }} <button class="lso-text" type="button" @click="load">重试</button></p>
      <p v-if="!data && loading" role="status" class="lso-hint">正在读取整理任务…</p>
      <div v-if="data && !tasks.length" class="lso-empty"><VIcon icon="mdi-folder-plus-outline" size="30"/><strong>先配置一条整理任务</strong><p>打开本插件的配置，添加源目录和目标目录。保存后回到这里扫描预览。</p></div>
      <template v-if="task">
        <section class="lso-context">
          <div class="lso-section-title"><label class="lso-task-picker">整理任务<select v-model="selected"><option v-for="t in tasks" :key="t.id" :value="t.id">{{ t.name }}</option></select></label>
            <span class="lso-tag"><VIcon icon="mdi-clock-outline" size="14"/>{{ task.interval ? '每 ' + task.interval + ' 分钟' : '手动整理' }}</span></div>
          <dl class="lso-paths"><dt>源目录</dt><dd>{{ task.source }}</dd><dt>目标目录</dt><dd>{{ task.target }}</dd></dl>
        </section>
        <div v-if="running" class="lso-job" role="status"><div class="lso-section-title"><strong>{{runName(job)}}进行中 · {{taskName(job.task_id)}}</strong><button type="button" class="lso-btn" :disabled="sending" @click="post('cancel',{})">取消运行</button></div>
          <progress :value="job.total ? job.done : undefined" :max="job.total || 1"></progress><p>{{ job.message }} <span v-if="job.total">{{ job.done }} / {{ job.total }}</span></p></div>
        <div v-else-if="job && job.task_id === selected" :class="['lso-alert',job.status === 'error' ? 'error' : '']" role="status">
          <strong>{{runName(job)}} · {{stateName(job)}}</strong> <span v-if="job.message !== stateName(job)">{{job.message}}</span> <span>{{summary(job.result)}}</span><span v-if="job.result?.artwork"> · 图片：{{summary(job.result.artwork)}}</span>
          <details v-if="testImageData(job)"><summary>查看测试图片</summary><img class="lso-test-image" :src="testImageData(job)" alt="图像服务测试结果"/></details>
          <details v-if="problems(job.result).length"><summary>查看问题（{{problems(job.result).length}}）</summary><p v-for="(item,i) in problems(job.result)" :key="i">{{displayValue(item)}}</p></details>
        </div>
        <p v-if="error" class="lso-alert error" role="alert">{{error}}</p><p v-else-if="notice" class="lso-hint" role="status">{{notice}}</p>
        <nav class="lso-tabs" aria-label="任务视图"><button type="button" :aria-pressed="tab==='preview'" @click="tab='preview'">扫描预览</button><button type="button" :aria-pressed="tab==='history'" @click="tab='history'">运行记录 <span>{{history.length}}</span></button><button type="button" :aria-pressed="tab==='art'" @click="tab='art'">图片管理</button></nav>
        <div v-show="tab==='preview'">
          <PreviewList v-if="preview" :key="selected" :preview="preview" :busy="busy" @scan="scan" @execute="execute" @poster="poster=$event"/>
          <div v-else class="lso-empty"><VIcon icon="mdi-folder-search-outline" size="32"/><strong>尚无此任务的预览</strong><p>先扫描目录，核对季集、文件名及冲突后再执行。</p>
            <button type="button" class="lso-btn primary" :disabled="busy" @click="scan()"><VIcon icon="mdi-magnify" size="17"/>开始扫描预览</button></div>
        </div>
        <section v-if="tab==='history'" class="lso-history"><div class="lso-section-title"><h3>运行记录</h3></div>
          <div v-if="!history.length" class="lso-empty"><strong>暂无运行记录</strong><p>完成操作后可在这里查看结果。</p></div>
          <article v-for="run in historyRows" :key="run.id" class="lso-run"><div class="lso-section-title"><strong>{{runName(run)}}</strong><span class="lso-badge" :class="run.status==='error' ? 'review' : ''">{{stateName(run)}}</span></div>
            <small>{{timeLabel(run.finished_at || run.started_at)}}</small><p>{{run.message}}</p><p v-if="summary(run.result)">{{summary(run.result)}}</p><p v-if="run.result?.artwork">图片：{{summary(run.result.artwork)}}</p>
            <details v-if="testImageData(run)"><summary>查看测试图片</summary><img class="lso-test-image" :src="testImageData(run)" alt="图像服务测试结果"/></details>
            <details v-if="problems(run.result).length"><summary>查看问题（{{problems(run.result).length}}）</summary><p v-for="(item,i) in problems(run.result)" :key="i">{{displayValue(item)}}</p></details>
            <button v-if="['execute','scheduled','artwork','art_replace'].includes(run.kind) && run.result?.rollback_available !== false && run.status !== 'running'" type="button" class="lso-text" :disabled="busy" @click="rollback(run)">{{undoName(run)}}</button>
          </article>
          <div v-if="historyPages > 1" class="lso-pagination"><button type="button" class="lso-btn" :disabled="historyPage===1" @click="historyPage--">上一页</button><span>第 {{historyPage}} / {{historyPages}} 页</span><button type="button" class="lso-btn" :disabled="historyPage===historyPages" @click="historyPage++">下一页</button></div>
        </section>
        <section v-if="tab==='art'" class="lso-panel lso-editor"><div class="lso-section-title"><h3>已入库海报</h3><span v-if="task.art_locked" class="lso-tag">图片已锁定</span></div>
          <form class="lso-fold" @submit.prevent="openPoster"><div class="lso-fields"><label class="lso-field">剧名<input v-model="artShow" required placeholder="已整理的剧名"/></label><label class="lso-field">季号（可选）<input type="number" min="0" step="1" v-model="artSeason" placeholder="留空查看剧海报"/></label></div>
            <div class="lso-buttons"><button type="submit" class="lso-btn" :disabled="!artShow.trim()">查看海报</button></div></form>
          <div class="lso-line"></div><p v-if="task.art !== 'ai'" class="lso-hint">启用任务的 AI 封面来源后，可测试服务或重新生成图片。</p><div class="lso-buttons"><button type="button" class="lso-btn" :disabled="busy || task.art_locked || task.art !== 'ai'" @click="refreshArt()">重新生成任务图片</button>
            <button type="button" class="lso-btn" :disabled="busy || task.art !== 'ai'" @click="testImage">测试图像服务</button></div>
        </section>
      </template>
    </div>
    <footer class="lso-footer"><button type="button" class="lso-btn" @click="emit('close')">关闭</button></footer>
    <dialog v-if="confirming" ref="dialog" class="lso-dialog" aria-label="确认操作" @close="confirming=null">
      <h3>{{confirming.title}}</h3><p>{{confirming.text}}</p><div class="lso-buttons"><button autofocus type="button" class="lso-btn" @click="confirming=null">返回</button><button type="button" class="lso-btn primary" :disabled="busy" @click="confirmAction">{{confirming.button}}</button></div>
    </dialog>
    <PosterDialog v-if="poster && task" :api="api" :plugin-id="pluginId" :target="poster" :task="task" :busy="busy" @close="poster=null" @updated="load" @refresh="refreshArt"/>
  </section>
</template>
<style src="./organizer.css"></style>
