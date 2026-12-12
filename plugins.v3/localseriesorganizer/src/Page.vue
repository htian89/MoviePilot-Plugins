<script setup>
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { aiReviewBlockers, apiData, displayValue, executionDirectories, reviewTitle, previewRequest, resultSummary, runKinds, runStates } from './organizer.mjs'
import PreviewList from './PreviewList.vue'
import SourceDirectories from './SourceDirectories.vue'
import DirectoryRecords from './DirectoryRecords.vue'
import AttachmentList from './AttachmentList.vue'
import PosterDialog from './PosterDialog.vue'
import MappingList from './MappingList.vue'
import CoverReview from './CoverReview.vue'
import ArtworkPanel from './ArtworkPanel.vue'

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
const titleEntries = computed(() => (confirming.value?.directories || []).map(reviewTitle))
const needsTitleReview = computed(() => titleEntries.value.some(e => e.rename || e.reasons.length))
const invalidTitle = computed(() => titleEntries.value.some(e => e.invalid))
const coverChoice = ref(null)
const reviewAI = computed(() => task.value?.art === 'ai' && !task.value.art_locked)
const poster = ref(null)
const posterReadOnly = ref(false)
const artworkPanel = ref(null)
const historyPage = ref(1)
const historySize = 10
let timer
let ticket = 0
let lifetime = 0
let disposed = false
const tasks = computed(() => data.value?.tasks || [])
const sourceAssignments = computed(() => JSON.stringify(tasks.value.map(t => [t.id,t.source,t.name])))
const task = computed(() => tasks.value.find(t => t.id === selected.value))
const job = computed(() => data.value?.job)
const running = computed(() => ['running','queued'].includes(job.value?.status))
const busy = computed(() => running.value || sending.value || Boolean(readError.value))
const livePreview = computed(() => data.value?.preview?.task_id === selected.value ? data.value.preview : null)
const selectedDirectory = ref(undefined)
const browsing = ref(false)
const currentDirectory = computed(() => selectedDirectory.value === undefined ? livePreview.value?.source_dir : selectedDirectory.value)
const matchingPreview = computed(() => livePreview.value && (livePreview.value.source_dir || null) === (currentDirectory.value || null))
const preview = computed(() => !browsing.value && matchingPreview.value ? livePreview.value : null)
function selectDirectory(name) {
  selectedDirectory.value = name
  browsing.value = true
}
watch([() => props.pluginId, selected, () => task.value?.source, () => task.value?.target, sourceAssignments], () => {
  selectedDirectory.value = undefined
  browsing.value = false
})
const history = computed(() => (data.value?.history || []).filter(r => r.task_id === selected.value))
const historyPages = computed(() => Math.max(1,Math.ceil(history.value.length / historySize)))
const historyRows = computed(() => history.value.slice((historyPage.value-1)*historySize,historyPage.value*historySize))
const runName = r => runKinds[r.kind] || r.kind
const stateName = r => runStates[r.status] || r.status
const taskName = id => tasks.value.find(t => t.id === id)?.name || id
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
  if (!disposed && running.value && !readError.value) timer = setTimeout(() => load(true),1200)
}
async function load(background = false) {
  if (disposed) return
  clearTimeout(timer)
  const id = ++ticket
  loading.value = background !== true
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
function refreshPage() { load(); artworkPanel.value?.refresh() }
watch(() => props.pluginId, () => { lifetime++; data.value = null; error.value = ''; notice.value = ''; confirming.value=null; coverChoice.value=null; poster.value=null; load() }, {immediate:true})
watch(selected, () => { error.value=''; notice.value=''; confirming.value=null; coverChoice.value=null; poster.value=null; historyPage.value=1 })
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
    return true
  } catch (e) { if (id === lifetime) error.value = e?.message || '操作失败。' }
  finally {
    if (id === lifetime) {
      await load()
      sending.value = false
    }
  }
}
async function scan(options={}, retryOnly=false) {
  if (busy.value || !task.value) return
  tab.value = 'preview'
  const {route,payload} = previewRequest(task.value.id,options,retryOnly)
  const directory = options.source_dir || null
  selectedDirectory.value = directory
  browsing.value = false
  const ok = await post(route,payload)
  if (!ok && directory && selectedDirectory.value === directory) browsing.value = true
}
function ask(name, body, title, text, button) {
  if (busy.value || !task.value) return
  confirming.value = {name,body:{task_id:task.value.id,...body},title,text,button}
  nextTick(() => dialog.value?.showModal())
}
function execute({scope,count,existing,standaloneCount=0,standaloneExisting=0,duplicatePending=0,duplicateRegistered=0,duplicateBlocked=0,token,reorder,retryOnly=false}) {
  const blockers = aiReviewBlockers(preview.value,scope)
  if (blockers.length) {
    error.value = '该执行范围仍有 ' + blockers.length + ' 项需人工核对，请先处理并重新预览。'
    return
  }
  const label = scope.show ? scope.show + (scope.season != null ? ' · 第 ' + scope.season + ' 季' : ' · 整剧') : preview.value?.source_dir || task.value.name + ' · 整个任务'
  const scopeNote = retryOnly ? '仅执行本次重试预览中可整理的候选（包含被筛选隐藏的候选）；未纳入重试的已成功映射保持不变，待确认或系统过滤的文件不会强行复制。' : '此范围包含被筛选隐藏的项目。'
  const duplicateNote = duplicatePending || duplicateRegistered ? '重复忽略：待登记 ' + duplicatePending + ' 项、已登记 ' + duplicateRegistered + ' 项（保持不变）。仅登记重复关系，不新增视频或删除源文件。' : ''
  ask('execute',{...scope,token},retryOnly ? '执行重试整理？' : '执行整理？','将在「' + label + '」写入 ' + count + ' 个待整理项目，并核对 ' + existing + ' 个已有项目。' + (standaloneCount || standaloneExisting ? '其中独立资料：待写入 ' + standaloneCount + ' 项、已存在 ' + standaloneExisting + ' 项。' : '') + duplicateNote + (duplicateBlocked ? '另有 ' + duplicateBlocked + ' 项重复待核对，本次不登记。' : '') + scopeNote + (preview.value?.ai_review_required ? '所选范围无 AI 复核遗留阻断项。' : '') + (reorder && !retryOnly ? '这次重排可能改变已有集号和文件名。' : ''),'确认执行')
  if (confirming.value?.name === 'execute') {
    confirming.value.directories = executionDirectories(preview.value, scope)
    confirming.value.reviewing = false
  }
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
  ask('artwork',{...scope,refresh:true},'重新生成图片？',scope.season != null
    ? '使用「' + label + '」所属剧的竖图，确认后原样复制为本季海报。'
    : '将为「' + label + '」成对生成横竖图。确认后同步该剧与各季的受管封面。','生成封面预览')
}
function refreshCovers(scope) {
  if (!scope || task.value?.art !== 'local' || task.value.art_locked || busy.value) return
  const label = scope.show ? scope.show + (scope.season != null ? ' · 第 ' + scope.season + ' 季' : ' · 整剧') : task.value.name + ' · 整个任务'
  ask('artwork',{...scope,refresh:true,covers_only:true},'重做剧季封面？','仅重做「' + label + '」范围内自动生成的剧、季封面，保留源素材、分集缩略图和手工图片。','确认重做')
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
  if (choice.name === 'execute' && aiReviewBlockers(preview.value,choice.body).length) {
    confirming.value=null
    error.value='该执行范围仍有需人工核对的项目，请先处理并重新预览。'
    return
  }
  if (choice.name === 'execute' && choice.directories?.length) {
    if (invalidTitle.value) return
    if (needsTitleReview.value && !choice.reviewing) {
      choice.reviewing = true
      nextTick(() => dialog.value?.querySelector('[data-review-back]')?.focus())
      return
    }
    choice.body.directory_titles = Object.fromEntries(choice.directories.map(e => [e.key,e.name.trim()]))
    if (choice.reviewing) {
      choice.body.confirm_titles = true
      choice.body.confirm_reorganize = titleEntries.value.some(e => e.rename)
    }
  }
  confirming.value=null
  if (reviewAI.value && ['execute','artwork'].includes(choice.name)) coverChoice.value=choice
  else post(choice.name,choice.body)
}
async function useCovers(id) {
  const choice=coverChoice.value
  if (choice && await post(choice.name,{...choice.body,cover_id:id})) coverChoice.value=null
}
function openPoster(scope, contextReadOnly = false) {
  if (!scope?.show || !task.value) return
  posterReadOnly.value = contextReadOnly
  poster.value = scope
}
</script>
<template>
  <section class="lso" aria-label="剧集整理工作台">
    <header class="lso-head"><span class="lso-icon"><VIcon icon="mdi-folder-play-outline"/></span>
      <div><h2>通用视频剧集整理</h2><p>将本地课程、讲座和专题整理为 Emby 剧集。</p></div>
      <button type="button" class="lso-btn lso-push" :disabled="loading || sending" @click="refreshPage"><VIcon icon="mdi-refresh" size="16"/>刷新</button>
    </header>
    <div class="lso-body">
      <p v-if="readError" class="lso-alert error" role="alert">{{ readError }} <button class="lso-text" type="button" @click="load">重试</button></p>
      <p v-else-if="data?.history_delayed" class="lso-hint" role="status">正在写入运行记录，历史列表将在下次刷新时更新。</p>
      <p v-if="!data && loading" role="status" class="lso-hint">正在读取整理任务…</p>
      <div v-if="data && !tasks.length" class="lso-empty"><VIcon icon="mdi-folder-plus-outline" size="30"/><strong>先配置一条整理任务</strong><p>打开本插件的配置，添加源目录和目标目录。保存后回到这里扫描预览。</p></div>
      <template v-if="task">
        <section class="lso-context">
          <div class="lso-section-title"><label class="lso-task-picker">整理任务<select v-model="selected"><option v-for="t in tasks" :key="t.id" :value="t.id">{{ t.name }}</option></select></label>
            <span class="lso-tag"><VIcon icon="mdi-clock-outline" size="14"/>{{ task.interval ? '每 ' + task.interval + ' 分钟' : '手动整理' }}</span></div>
          <dl class="lso-paths"><dt>源目录</dt><dd>{{ task.source }}</dd><dt>目标目录</dt><dd>{{ task.target }}</dd></dl>
          <div class="lso-buttons"><button type="button" class="lso-btn" :disabled="busy" @click="scan({source_dir:currentDirectory},true)">{{currentDirectory ? '重试此目录的忽略与失败项' : '重试忽略与失败项'}}</button></div>
        </section>
        <div v-if="running" class="lso-job" role="status"><div class="lso-section-title"><strong>{{runName(job)}}进行中 · {{taskName(job.task_id)}}</strong><button type="button" class="lso-btn" :disabled="sending" @click="post('cancel',{})">取消运行</button></div>
          <progress :value="job.total ? job.done : undefined" :max="job.total || 1"></progress><p>{{ job.message }} <span v-if="job.total">{{ job.done }} / {{ job.total }}</span></p></div>
        <div v-else-if="job && job.task_id === selected" :class="['lso-alert',job.status === 'error' ? 'error' : '']" role="status">
          <strong>{{runName(job)}} · {{stateName(job)}}</strong> <span v-if="job.message !== stateName(job)">{{job.message}}</span> <span>{{resultSummary(job.result)}}</span><span v-if="job.result?.artwork"> · 图片：{{resultSummary(job.result.artwork)}}</span>
          <p v-if="job.result?.retained_directories?.length" class="lso-alert warn">旧目录仍有内容，已保留：{{job.result.retained_directories.join('、')}}</p>
          <AttachmentList :items="job.result?.unassigned_attachments" unassigned/>
          <details v-if="testImageData(job)"><summary>查看测试图片</summary><img class="lso-test-image" :src="testImageData(job)" alt="图像服务测试结果"/></details>
          <details v-if="problems(job.result).length"><summary>查看问题（{{problems(job.result).length}}）</summary><p v-for="(item,i) in problems(job.result)" :key="i">{{displayValue(item)}}</p></details>
        </div>
        <p v-if="error" class="lso-alert error" role="alert">{{error}}</p><p v-else-if="notice" class="lso-hint" role="status">{{notice}}</p>
        <nav class="lso-tabs" aria-label="任务视图"><button type="button" :aria-pressed="tab==='preview'" @click="tab='preview'">扫描预览</button><button type="button" :aria-pressed="tab==='mappings'" @click="tab='mappings'">文件映射</button><button type="button" :aria-pressed="tab==='history'" @click="tab='history'">运行记录 <span>{{history.length}}</span></button><button type="button" :aria-pressed="tab==='art'" @click="tab='art'">图片管理</button></nav>
        <div v-show="tab==='preview'">
          <SourceDirectories :key="sourceAssignments" :api="api" :plugin-id="pluginId" :task="task" :active="tab==='preview'" :busy="busy" :current="currentDirectory"
            :last-update="history.find(r=>r.finished_at)?.id" @select="selectDirectory" @scan="scan($event)"/>
          <template v-if="browsing && currentDirectory && tab==='preview'">
            <DirectoryRecords :key="JSON.stringify([pluginId,selected,task.source,task.target,currentDirectory])" :api="api" :plugin-id="pluginId"
              :task-id="selected" :directory="currentDirectory" :last-update="history.find(r=>r.finished_at)?.id"/>
            <button v-if="matchingPreview" type="button" class="lso-btn" @click="browsing=false">打开上次可执行预览</button>
          </template>
          <p v-if="preview" class="lso-preview-scope">当前预览范围 · <strong>{{preview.source_dir || '整个源目录'}}</strong></p>
          <PreviewList v-if="preview" :key="selected" :preview="preview" :busy="busy" :ordering="task.ordering" @scan="scan($event,Boolean(preview.retry_only))" @execute="execute" @poster="openPoster"/>
        </div>
        <MappingList v-if="tab==='mappings'" :key="pluginId + ':' + selected" :api="api" :plugin-id="pluginId" :task-id="selected" :busy="busy" @changed="load()"/>
        <section v-if="tab==='history'" class="lso-history"><div class="lso-section-title"><h3>运行记录</h3></div>
          <div v-if="!history.length" class="lso-empty"><strong>暂无运行记录</strong><p>完成操作后可在这里查看结果。</p></div>
          <article v-for="run in historyRows" :key="run.id" class="lso-run"><div class="lso-section-title"><strong>{{runName(run)}}</strong><span class="lso-badge" :class="run.status==='error' ? 'review' : ''">{{stateName(run)}}</span></div>
            <small>{{timeLabel(run.finished_at || run.started_at)}}</small><p>{{run.message}}</p><p v-if="resultSummary(run.result)">{{resultSummary(run.result)}}</p><p v-if="run.result?.artwork">图片：{{resultSummary(run.result.artwork)}}</p>
            <p v-if="run.result?.retained_directories?.length" class="lso-alert warn">旧目录仍有内容，已保留：{{run.result.retained_directories.join('、')}}</p>
          <AttachmentList :items="run.result?.unassigned_attachments" unassigned/>
            <details v-if="testImageData(run)"><summary>查看测试图片</summary><img class="lso-test-image" :src="testImageData(run)" alt="图像服务测试结果"/></details>
            <details v-if="problems(run.result).length"><summary>查看问题（{{problems(run.result).length}}）</summary><p v-for="(item,i) in problems(run.result)" :key="i">{{displayValue(item)}}</p></details>
            <small v-if="run.result?.backup_expired">撤销备份已到期清理</small>
            <button v-if="['execute','scheduled','artwork','art_replace'].includes(run.kind) && run.result?.rollback_available !== false && run.status !== 'running'" type="button" class="lso-text" :disabled="busy" @click="rollback(run)">{{undoName(run)}}</button>
          </article>
          <div v-if="historyPages > 1" class="lso-pagination"><button type="button" class="lso-btn" :disabled="historyPage===1" @click="historyPage--">上一页</button><span>第 {{historyPage}} / {{historyPages}} 页</span><button type="button" class="lso-btn" :disabled="historyPage===historyPages" @click="historyPage++">下一页</button></div>
        </section>
        <ArtworkPanel v-show="tab==='art'" ref="artworkPanel" :key="pluginId + ':' + selected" :api="api" :plugin-id="pluginId" :task="task" :busy="busy" :active="tab==='art'"
          @poster="openPoster" @refresh-covers="refreshCovers" @refresh-art="refreshArt" @test-image="testImage"/>
      </template>
    </div>
    <footer class="lso-footer"><button type="button" class="lso-btn" @click="emit('close')">关闭</button></footer>
    <dialog v-if="confirming" ref="dialog" class="lso-dialog" :class="{'lso-title-dialog':confirming.directories?.length}" aria-labelledby="lso-action-title"  @close="confirming=null">
      <h3 id="lso-action-title">{{confirming.reviewing ? '再次确认剧名' : confirming.directories?.length ? '设置剧名并执行整理' : confirming.title}}</h3>
      <p v-if="!confirming.reviewing">{{confirming.text}}</p>
      <p v-else>请核对下面的剧名。需要调整时，可返回修改。</p>
      <div v-if="confirming.directories?.length" class="lso-title-list">
        <div v-for="(entry,i) in confirming.directories" :key="entry.key" class="lso-field">
          <label :for="'lso-name-'+i">源目录 · {{entry.folder}}</label>
          <strong v-if="confirming.reviewing">{{entry.name.trim()}}</strong>
          <input v-else :id="'lso-name-'+i" v-model="entry.name" :aria-describedby="'lso-name-help-'+i" :aria-invalid="titleEntries[i].invalid" maxlength="512" autocomplete="off"/>
          <div :id="'lso-name-help-'+i">
            <small v-if="titleEntries[i].invalid" class="lso-alert error">请输入有效剧名，避开开头的点、路径分隔符和控制字符。</small>
            <p v-if="titleEntries[i].reasons.length" class="lso-alert warn"><span class="lso-warning-mark" aria-hidden="true">⚠</span>目录名或剧名{{titleEntries[i].reasons.join('、')}}，请确认是否沿用。</p>
            <p v-if="titleEntries[i].rename" class="lso-alert warn"><span class="lso-warning-mark" aria-hidden="true">⚠</span>「{{entry.previous.join('、') || entry.current}}」改为「{{entry.name.trim()}}」将重新整理整个源目录，包括其他季、分集及资料。成功后清理本任务可核实的旧文件和记录，旧目录中的其余内容会保留。</p>
          </div>
        </div>
      </div>
      <p v-if="reviewAI && (confirming.name === 'execute' || confirming.name === 'artwork' && confirming.body.season == null)" class="lso-hint">点击生成会把剧名和提示词发送给图像服务。每部剧生成两张，各季复用剧竖图。</p>
      <div class="lso-buttons">
        <button v-if="confirming.reviewing" type="button" class="lso-btn" data-review-back @click="confirming.reviewing=false">返回修改剧名</button>
        <button v-else autofocus type="button" class="lso-btn" @click="confirming=null">{{confirming.directories?.length ? '取消' : '返回'}}</button>
        <button type="button" class="lso-btn primary" :disabled="busy || invalidTitle" @click="confirmAction">{{!confirming.reviewing && needsTitleReview ? '下一步，核对剧名' : reviewAI && ['execute','artwork'].includes(confirming.name) ? (confirming.name === 'artwork' && confirming.body.season != null ? '预览季海报' : '生成横竖封面预览') : confirming.reviewing ? '确认使用并执行' : confirming.button}}</button>
      </div>
    </dialog>
    <CoverReview v-if="coverChoice && task" :api="api" :plugin-id="pluginId" :choice="coverChoice" :task="task" :submitting="sending" :submit-error="error" @close="coverChoice=null; load()" @confirm="useCovers"/>
    <PosterDialog v-if="poster && task" :api="api" :plugin-id="pluginId" :target="poster" :task="task" :busy="busy" :context-read-only="posterReadOnly" @close="poster=null" @updated="load" @refresh="refreshArt"/>
  </section>
</template>
<style src="./organizer.css"></style>
