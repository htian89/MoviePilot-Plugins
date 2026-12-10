<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { actionLabels, aiReviewBlockers, aiReviewFilter, byteSize, canPublish, displayValue, editOverride, executionCounts, groupRows, numbered, previewApproval, previewRows, rowNeedsReview, rowState } from './organizer.mjs'
import AttachmentList from './AttachmentList.vue'
const props = defineProps({ preview:{type:Object, required:true}, busy:Boolean, ordering:{type:String,default:'rules'} })
const emit = defineEmits(['scan','execute','poster'])
const search = ref('')
const category = ref('')
const showFilter = ref('')
const seasonFilter = ref('')
const openShows = ref(new Set())
const openSeasons = ref(new Set())
const pages = ref({})
const overrides = ref({})
const reorder = ref(false)
const editing = ref(null)
const editError = ref('')
const selectedRows = ref(new Set())
const lastBatchCount = ref(0)
const size = 25
const seasonKey = (show, number) => JSON.stringify([show, number])
const rows = computed(() => previewRows(props.preview))
const strictAI = computed(() => props.preview.ai_review_required === true)
const aiBlockers = computed(() => aiReviewBlockers(props.preview))
const aiScopeCounts = computed(() => {
  const counts = new Map()
  const unknownSeasons = new Map()
  let unknownShow = 0
  for (const row of aiBlockers.value) {
    if (!row.show) { unknownShow++; continue }
    const keys = [seasonKey(row.show,undefined)]
    if (row.ai_scope_unknown === true) unknownSeasons.set(row.show,(unknownSeasons.get(row.show) || 0)+1)
    else if (row.season != null) keys.push(seasonKey(row.show,row.season))
    for (const key of keys) counts.set(key,(counts.get(key) || 0)+1)
  }
  return {counts,unknownShow,unknownSeasons}
})
function blockerCount(show, season) {
  if (!show) return aiBlockers.value.length
  const {counts,unknownShow,unknownSeasons} = aiScopeCounts.value
  return unknownShow + (counts.get(seasonKey(show,season)) || 0)
    + (season != null ? unknownSeasons.get(show) || 0 : 0)
}
const aiResolved = computed(() => Number.isFinite(props.preview.ai_review_summary?.resolved)
  ? props.preview.ai_review_summary.resolved : rows.value.filter(r=>r.ai_reviewed === true && r.ai_unresolved !== true).length)
const aiUnresolved = computed(() => Number.isFinite(props.preview.ai_review_summary?.unresolved)
  ? props.preview.ai_review_summary.unresolved : aiBlockers.value.length)
function needsAIReview(row) { return strictAI.value && row.ai_unresolved === true }
function needsReview(row) {
  if (strictAI.value && row.ai_acknowledged === true && !needsAIReview(row)) return false
  return rowNeedsReview(row) || needsAIReview(row)
}
function showAIReview(show = '', season = '') {
  search.value = ''
  const filters = aiReviewFilter(props.preview,{show,season:season === '' ? undefined : season})
  showFilter.value = filters.show
  seasonFilter.value = filters.season
  category.value = 'ai_unresolved'
}
const retryOnly = computed(() => Boolean(props.preview.retry_only))
const duplicateRows = computed(() => rows.value.filter(row => row.status === 'duplicate'))
const duplicatePending = computed(() => duplicateRows.value.filter(canPublish).length)
const duplicateRegistered = computed(() => duplicateRows.value.filter(row=>row.duplicate_registered === true && row.duplicate_blocked !== true).length)
const duplicateBlocked = computed(() => duplicateRows.value.filter(row=>row.duplicate_blocked === true).length)
const standaloneCount = computed(() => (props.preview.standalone_files || []).length)
const allGroups = computed(() => groupRows(rows.value))
const seasonOptions = computed(() => {
  const shows = allGroups.value.filter(g => !showFilter.value || g.name === showFilter.value)
  return [...new Set(shows.flatMap(g => g.seasons.map(s => s.number)).filter(n => n != null))].sort((a,b) => a-b)
})
watch(showFilter, () => { seasonFilter.value = '' }, {flush:'sync'})
watch(strictAI, active => { if (!active && category.value === 'ai_unresolved') category.value = '' })
watch(retryOnly, () => {
  search.value = ''
  category.value = ''
  showFilter.value = ''
  seasonFilter.value = ''
})
const groups = computed(() => {
  const text = search.value.trim().toLowerCase()
  const shows = allGroups.value.filter(show => !showFilter.value || showFilter.value === show.name)
  if (!text && !category.value && seasonFilter.value === '') return shows
  function matchesRow(row) {
    return (!category.value || (category.value === 'renamed' ? row.previous_dest && row.previous_dest !== row.dest : category.value === 'ai_unresolved' ? needsAIReview(row) : category.value === 'review' ? needsReview(row) : rowState(row).category === category.value))
      && (!text || [row.show,row.rel,row.dest,row.title,row.group,row.isStandalone ? '独立资料' : numbered(row),row.status === 'duplicate' ? '重复忽略' : '',row.duplicate_of,row.sha256,displayValue(row.reason),displayValue(row.retry_reason),displayValue(row.ai_review_reason),row.ai_acknowledged ? '人工确认已忽略' : ''].some(s => String(s || '').toLowerCase().includes(text)))
  }
  return shows.flatMap(show => {
    const seasons = show.seasons.filter(s => seasonFilter.value === '' || seasonFilter.value === s.number)
      .map(s => ({...s,rows:s.rows.filter(matchesRow)})).filter(s => s.rows.length)
    const visibleCount = seasons.reduce((total,s) => total + s.rows.length,0)
    return visibleCount ? [{...show,seasons,visibleCount}] : []
  })
})
const totalReady = computed(() => rows.value.filter(r => r.status === 'ready').length)
const availableApprovals = computed(() => {
  const choices = new Map()
  for (const show of groups.value) {
    for (const season of show.seasons) {
      for (const row of season.rows) {
        const choice = previewApproval(row, overrides.value[row.rel], props.preview.overrides?.[row.rel])
        if (choice) choices.set(row.rel, choice)
      }
    }
  }
  return choices
})
const selectedCount = computed(() => {
  let count = 0
  for (const rel of selectedRows.value) if (availableApprovals.value.has(rel)) count++
  return count
})
function selectAll(checked) {
  selectedRows.value = checked ? new Set(availableApprovals.value.keys()) : new Set()
}
function approveSelected() {
  if (props.busy || editing.value || !selectedCount.value) return
  const changes = {...overrides.value}
  for (const rel of selectedRows.value) {
    const choice = availableApprovals.value.get(rel)
    if (choice) changes[rel] = choice
  }
  lastBatchCount.value = selectedCount.value
  overrides.value = changes
  selectedRows.value.clear()
}
const canExecutePreview = computed(() => rows.value.some(canPublish) || (!rows.value.length && props.preview.skipped?.downloading > 0))
const executable = computed(() => {
  const scopes = new Set()
  for (const row of rows.value.filter(canPublish)) {
    scopes.add(seasonKey(row.show,undefined))
    if (row.season != null) scopes.add(seasonKey(row.show,row.season))
  }
  return scopes
})
function seasonLabel(season) {
  const standalone = season.rows.some(r=>r.isStandalone)
  const numberedRows = season.rows.some(r=>r.episode > 0 && !r.isStandalone)
  if (season.number != null && (standalone || numberedRows)) return '第 ' + season.number + ' 季'
  if (standalone) return season.rows.some(r=>!r.isStandalone) ? '剧级资料 / 待指定季号' : '剧级资料'
  return '待指定季号'
}
const reviews = computed(() => rows.value.filter(needsReview).length)
const dirty = computed(() => reorder.value !== (!retryOnly.value && Boolean(props.preview.reorder))
  || JSON.stringify(overrides.value) !== JSON.stringify(props.preview.overrides || {}))
const skipLabels = {delegated_dirs:'由其他任务整理的目录',downloading:'未下载完成',duplicate:'重复忽略',document:'文档',nonvideo:'非视频',non_video:'非视频',empty_dirs:'无视频目录',empty:'无视频目录', disc:'光盘来源',hidden:'隐藏文件',symlink:'符号链接',unsupported:'不支持的格式',ignored_dirs:'已忽略目录',ignored:'隐藏或特殊文件',probe:'探测失败',manual:'人工跳过'}
watch(() => props.preview.token, () => {
  lastBatchCount.value = 0
  overrides.value = JSON.parse(JSON.stringify(props.preview.overrides || {}))
  reorder.value = !retryOnly.value && Boolean(props.preview.reorder)
  editing.value = null
}, {immediate:true})
watch([search,category,showFilter,seasonFilter, () => props.preview.token], () => {
  selectedRows.value.clear()
  pages.value = {}
  const first = groups.value[0]
  openShows.value = new Set(first ? [first.name] : [])
  openSeasons.value = new Set(first ? [seasonKey(first.name,first.seasons[0].number)] : [])
}, {immediate:true})
function toggle(set, key) {
  if (set.has(key)) set.delete(key)
  else set.add(key)
}
function pageOf(key) { return pages.value[key] || 1 }
function pageRows(season, key) {
  const start = (pageOf(key)-1)*size
  return season.rows.slice(start,start+size)
}
function changePage(event, key, step) {
  pages.value[key] = pageOf(key) + step
  const header = event.currentTarget.closest('.lso-season')?.querySelector('.lso-disclose')
  nextTick(() => { header?.focus({preventScroll:true}); header?.scrollIntoView({block:'start'}) })
}
function beginEdit(row) {
  if (row.status === 'duplicate') return
  const saved = overrides.value[row.rel] ?? row.decision
  editing.value = { rel:row.rel, show:saved?.show ?? row.show ?? '', season:saved?.season ?? row.season ?? 1,
    episode:saved?.episode ?? row.episode ?? 1, skip:Boolean(saved?.skip),title:saved?.title ?? '',
    savedTitle:props.preview.overrides?.[row.rel]?.title || row.decision?.title || '' }
  editError.value = ''
}
function clearChoice(row) {
  if (row.status === 'duplicate') return
  lastBatchCount.value = 0
  if (props.preview.overrides?.[row.rel] || row.decision) overrides.value[row.rel] = {reset:true}
  else delete overrides.value[row.rel]
}
function stageEdit() {
  const edit = editing.value
  const decision = editOverride(edit)
  if (!decision) {
    editError.value = '请填写剧名、非负整数季号及正整数集号；可选标题不超过 512 个字符，不含斜杠、反斜杠或控制字符，且不能为 . 或 ..。'
    return
  }
  overrides.value[edit.rel] = decision
  lastBatchCount.value = 0
  selectedRows.value.delete(edit.rel)
  editing.value = null
}
function manualTitleNote(row) {
  const chosen = overrides.value[row.rel]?.title
  const saved = props.preview.overrides?.[row.rel]?.title || row.decision?.title
  return chosen ? ' · 标题：' + chosen : saved ? ' · 保留已保存标题：' + saved : ''
}
function askExecute(show, season) {
  if (blockerCount(show,season)) return
  const scope = {show,season}
  emit('execute', {scope,...executionCounts(props.preview,scope),token:props.preview.token,reorder:props.preview.reorder,retryOnly:retryOnly.value})
}
function scan() { emit('scan', {source_dir:props.preview.source_dir,overrides:overrides.value,reorder:!retryOnly.value && reorder.value}) }
</script>
<template>
  <section class="lso-preview" :aria-label="retryOnly ? '重试预览' : '扫描预览'">
    <p v-if="preview.skipped?.downloading" class="lso-alert warn" role="status">有 {{preview.skipped.downloading}} 个文件未下载完成，已跳过。其余文件可照常整理。</p>
    <div v-if="retryOnly" class="lso-alert warn">
      <strong>重试预览</strong>
      <p>只核对尚未完成或待修复的候选，保留未纳入重试的已成功映射。需要人工确认的项目请先调整并重新预览；系统过滤项不会强行复制。</p>
      <div v-if="preview.retry_summary" class="lso-tags">
        <span v-if="Number.isFinite(preview.retry_summary.duplicates_pending)">仅登记重复 · {{preview.retry_summary.duplicates_pending}}</span>
        <span v-if="Number.isFinite(preview.retry_summary.eligible)">可重试候选 · {{preview.retry_summary.eligible}}</span>
        <span v-if="Number.isFinite(preview.retry_summary.review)">需确认 · {{preview.retry_summary.review}}</span>
        <span v-if="Number.isFinite(preview.retry_summary.healthy_omitted)">已成功映射排除 · {{preview.retry_summary.healthy_omitted}}</span>
      </div>
    </div>
    <div class="lso-stats">
      <div><small>预览项目</small><strong>{{ rows.length.toLocaleString() }}</strong></div>
      <div><small>待整理</small><strong>{{ totalReady.toLocaleString() }}</strong></div>
      <div><small>待确认 / 冲突</small><strong :class="{amber:reviews}">{{ reviews }}</strong></div>
      <div><small>预计写入空间</small><strong>{{ byteSize(preview.estimated_bytes) }}</strong></div>
    </div>
    <div v-if="standaloneCount || duplicateRows.length" class="lso-tags">
      <span>视频 · {{preview.rows.length - duplicateRows.length}}</span>
      <span v-if="standaloneCount">独立资料 · {{standaloneCount}}</span>
      <span v-if="duplicateRows.length">重复待登记 · {{duplicatePending}}</span><span v-if="duplicateRows.length">重复已登记 · {{duplicateRegistered}}</span><span v-if="duplicateBlocked">重复待核对 · {{duplicateBlocked}}</span>
    </div>
    <p v-if="duplicateRows.length" class="lso-hint">重复视频沿用原视频的季集与目标，只登记重复关系，不额外发布视频或删除源文件。</p>
    <div v-if="preview.ai_ordering" class="lso-tags">
      <span>AI 建议 · {{ preview.ai_ordering.used }}</span><span>规则回退 · {{ preview.ai_ordering.fallback }}</span><span>缓存复用 · {{ preview.ai_ordering.cached }}</span>
    </div>
    <div v-if="strictAI" class="lso-alert" :class="{warn:aiBlockers.length}" role="status">
      <strong>AI 排序严格复核</strong>
      <p>AI 仅辅助排序和语义复核，不绕过真实路径、文件身份或版本冲突。执行前需解决所选范围内所有仍需核对项（包括筛选隐藏的项目）。</p>
      <div class="lso-tags"><span>AI 复核已解决 · {{aiResolved}}</span><span>仍需核对 · {{aiUnresolved}}</span></div>
      <p v-if="aiScopeCounts.unknownShow || aiScopeCounts.unknownSeasons.size">剧名或季号未确认的项目会阻断所有可能相关的范围；查看待核对项时将展开至全部剧或该剧全部季。</p>
      <div v-if="aiBlockers.length" class="lso-buttons"><button type="button" class="lso-btn" @click="showAIReview()">查看仍需核对（{{aiBlockers.length}}）</button></div>
    </div>
    <details v-if="preview.warnings?.length || Object.keys(preview.skipped || {}).length" :open="Boolean(preview.ai_ordering?.fallback)" class="lso-detail lso-insights"><summary>扫描提示与跳过统计</summary><div class="lso-fold">
      <p v-for="(warning,i) in preview.warnings" :key="i">{{ displayValue(warning) }}</p>
      <div v-if="Object.keys(preview.skipped || {}).length" class="lso-tags"><span v-for="(n,key) in preview.skipped" :key="key">{{ skipLabels[key] || key }} · {{ displayValue(n) }}</span></div>
    </div></details>
    <AttachmentList :items="preview.unassigned_attachments" unassigned/>
    <div class="lso-section-title"><h3>{{ retryOnly ? '待重试项目' : standaloneCount ? '分集及独立资料预览' : '分集预览' }}</h3>
      <button type="button" class="lso-btn primary" :disabled="busy || dirty || editing || !canExecutePreview || aiBlockers.length > 0" @click="askExecute()"><VIcon icon="mdi-play-outline" size="17"/>{{retryOnly ? '执行本次重试' : preview.source_dir ? '执行此目录' : '执行整个任务'}}</button>
    </div>
    <div class="lso-filter">
      <label class="lso-search"><VIcon icon="mdi-magnify" size="18"/><input type="search" v-model="search" :aria-label="standaloneCount ? '搜索分集及独立资料' : '搜索分集'" placeholder="搜索文件、剧名或季集号" /></label>
      <div class="lso-select-filters">
        <select v-model="showFilter" aria-label="筛选剧名"><option value="">全部剧</option><option v-for="g in allGroups.filter(g => g.name)" :key="g.name" :value="g.name">{{g.name}}</option></select>
        <select v-model="seasonFilter" aria-label="筛选季号"><option value="">全部季</option><option v-for="n in seasonOptions" :key="n" :value="n">第 {{n}} 季</option></select>
        <select v-model="category" aria-label="筛选状态"><option value="">全部状态</option><option value="ready">待整理</option><option value="review">待确认 / 冲突</option><option v-if="strictAI" value="ai_unresolved">AI 复核后仍需核对</option><option value="existing">已整理</option><option value="duplicate">重复忽略</option><option value="renamed">目标改名</option><option value="other">其他 / 跳过</option></select>
      </div>
    </div>
    <div v-if="availableApprovals.size" class="lso-bulk">
      <label class="lso-check"><input type="checkbox" :checked="selectedCount === availableApprovals.size"
        :indeterminate="selectedCount > 0 && selectedCount < availableApprovals.size" :disabled="busy || !!editing"
        @change="selectAll($event.target.checked)"/>全选筛选结果中的可确认项（{{availableApprovals.size}}）</label>
      <button type="button" class="lso-btn" :disabled="busy || !!editing || !selectedCount" @click="approveSelected">批量允许调整（{{selectedCount}}）</button>
    </div>
    <div class="lso-recheck"><div><label class="lso-check"><input type="checkbox" v-model="reorder" :disabled="busy || retryOnly" />{{ ordering === 'ai' ? '重新建议隐式季与模糊集序' : '重新按小课排列' }}</label><p v-if="retryOnly">重试模式不会重排已有季集。</p><p v-else-if="reorder">{{ ordering === 'ai' ? 'AI 将重新建议隐式季与模糊集序；明确编号及人工选择优先。重新预览并核对后再执行，重排可能影响播放记录。' : '重排将重新计算已有集号和文件名，可能影响播放记录。' }}</p>
      <p v-if="editing">正在调整 {{ editing.rel }} <button type="button" class="lso-text" @click="editing=null">放弃本项编辑</button></p><p v-if="dirty" role="status">{{lastBatchCount ? '刚刚已允许调整 ' + lastBatchCount + ' 项，请重新生成预览。' : '有待重新预览的修改，重新扫描后可以执行。'}}</p></div>
      <button type="button" class="lso-btn" :disabled="busy || editing" @click="scan">{{retryOnly ? '重新生成重试预览' : '重新生成预览'}}</button></div>
    <div v-if="!groups.length" class="lso-empty"><strong>{{ rows.length ? '没有匹配的项目' : retryOnly ? '暂无待重试的候选项目' : '没有可预览的视频或独立资料' }}</strong><p>{{ rows.length ? '请调整关键词或状态筛选。' : retryOnly ? '已成功映射的项目不会出现在此清单；系统过滤项请查看扫描提示。' : '请核对源目录、扩展名和扫描提示。' }}</p></div>
    <section v-for="show in groups" :key="String(show.name)" class="lso-show" :class="{'lso-show-complete':show.complete && !blockerCount(show.name)}">
      <div class="lso-group-head">
        <button class="lso-disclose" type="button" :aria-expanded="openShows.has(show.name)" @click="toggle(openShows,show.name)"><VIcon :icon="openShows.has(show.name) ? 'mdi-chevron-down' : 'mdi-chevron-right'" size="19"/>
          <span class="lso-show-info">
            <span class="lso-show-title"><strong>{{ show.name || '待指定剧名' }}</strong>
              <small v-if="show.complete && !blockerCount(show.name)" class="lso-complete-label"><VIcon icon="mdi-check-circle-outline" size="15" aria-hidden="true"/>全部已整理</small>
            </span>
            <small>{{ show.seasonCount }} 季 · 共 {{ show.count }} 项<template v-if="show.visibleCount != null && show.visibleCount < show.count"> · 筛选命中 {{show.visibleCount}} 项</template></small>
            <span class="lso-show-states"><span v-for="state in show.states" :key="state.label" class="lso-badge" :class="state.category">{{state.label}} {{state.count}}</span></span>
          </span>
        </button>
        <div v-if="show.name" class="lso-buttons">
          <button v-if="show.seasons.some(s=>s.rows.some(r=>!r.isStandalone))" type="button" class="lso-text" @click="emit('poster',{show:show.name})">剧海报</button>
          <button v-if="blockerCount(show.name)" type="button" class="lso-text" @click="showAIReview(show.name)">查看本剧 {{blockerCount(show.name)}} 项待核对</button>
          <button type="button" class="lso-text" :disabled="busy || dirty || editing || !executable.has(seasonKey(show.name,undefined)) || blockerCount(show.name) > 0" @click="askExecute(show.name)">执行整剧</button>
        </div>
      </div>
      <div v-if="openShows.has(show.name)">
        <div v-for="season in show.seasons" :key="String(season.number)" class="lso-season">
          <div class="lso-season-head">
            <button class="lso-disclose" type="button" :aria-expanded="openSeasons.has(seasonKey(show.name,season.number))" @click="toggle(openSeasons,seasonKey(show.name,season.number))"><VIcon :icon="openSeasons.has(seasonKey(show.name,season.number)) ? 'mdi-chevron-down' : 'mdi-chevron-right'" size="17"/>{{seasonLabel(season)}}<small>{{ season.rows.length }} 项</small></button>
            <div v-if="show.name && season.number != null && season.rows.some(r => r.episode > 0 || r.isStandalone)" class="lso-buttons"><button v-if="season.rows.some(r=>!r.isStandalone && r.episode>0)" type="button" class="lso-text" @click="emit('poster',{show:show.name,season:season.number})">季海报</button>
              <button v-if="blockerCount(show.name,season.number)" type="button" class="lso-text" @click="showAIReview(show.name,season.number)">查看本季 {{blockerCount(show.name,season.number)}} 项待核对</button>
              <button type="button" class="lso-text" :disabled="busy || dirty || editing || !executable.has(seasonKey(show.name,season.number)) || blockerCount(show.name,season.number) > 0" @click="askExecute(show.name,season.number)">执行整季</button></div>
          </div>
          <div v-if="openSeasons.has(seasonKey(show.name,season.number))">
            <div v-for="row in pageRows(season,seasonKey(show.name,season.number))" :key="row.rel" :class="{'lso-pickable-row':row.status === 'conflict' && row.can_accept_current}">
              <label v-if="row.status === 'conflict' && row.can_accept_current" class="lso-row-check">
                <input type="checkbox" :aria-label="'选择 ' + row.rel" :checked="selectedRows.has(row.rel)"
                  :disabled="busy || !!editing || !availableApprovals.has(row.rel)" @change="toggle(selectedRows,row.rel)"/>
              </label>
            <details class="lso-row" :class="{'lso-standalone-row':row.isStandalone,'lso-duplicate-row':row.status === 'duplicate'}">
              <summary><span class="lso-code">{{ row.isStandalone ? '独立资料' : numbered(row) }}</span><span class="lso-row-title"><strong>{{ row.title || row.rel }}</strong><small><template v-if="needsAIReview(row)">AI 复核后仍需核对 · </template><template v-else-if="strictAI && row.ai_acknowledged">人工确认已忽略 · </template><template v-else-if="strictAI && row.ai_reviewed">AI 已复核 · </template>{{ row.rel }}</small></span>
                <span v-if="row.can_accept_current && row.status === 'conflict' && overrides[row.rel]?.accept && !availableApprovals.has(row.rel)" class="lso-badge">已允许调整 · 待预览</span>
                <span v-else class="lso-badge" :class="[rowState(row).category,{review:needsAIReview(row) || row.status === 'duplicate' && row.duplicate_blocked === true}]">{{ rowState(row).label }}</span><VIcon icon="mdi-chevron-down" size="16"/></summary>
              <div v-if="row.status === 'duplicate'" class="lso-row-detail">
                <dl><dt>重复源文件</dt><dd>{{row.rel}}</dd><dt>重复于源文件</dt><dd>{{row.duplicate_of || '—'}}</dd><dt>引用目标路径</dt><dd>{{row.dest || '—'}}</dd><dt>归属季集</dt><dd>{{numbered(row)}}</dd>
                  <dt>登记状态</dt><dd>{{rowState(row).label}}</dd><template v-if="row.duplicate_canonical_status"><dt>原视频状态</dt><dd>{{rowState({status:row.duplicate_canonical_status}).label}}</dd></template><dt>SHA-256</dt><dd>{{row.sha256 || '—'}}</dd><dt>预计写入</dt><dd>{{byteSize(row.estimate_bytes)}}</dd>
                  <template v-if="row.retry_reason"><dt>重试原因</dt><dd>{{displayValue(row.retry_reason)}}</dd></template>
                  <template v-if="row.reason?.length"><dt>识别说明</dt><dd>{{displayValue(row.reason)}}</dd></template>
                  <template v-if="strictAI && (row.ai_unresolved || row.ai_reviewed || row.ai_review_reason || row.ai_acknowledged)">
                    <dt>AI 复核状态</dt><dd>{{needsAIReview(row) ? '仍需人工核对' : row.ai_acknowledged ? '人工确认已忽略' : row.ai_reviewed ? '已完成语义复核' : '—'}}</dd>
                    <template v-if="row.ai_scope_unknown || !row.show"><dt>归属说明</dt><dd>{{row.show ? '季号未确认' : '剧名未确认'}}<template v-if="needsAIReview(row)">；{{row.show ? '阻断该剧所有季' : '阻断所有执行范围'}}</template></dd></template>
                    <template v-if="row.ai_review_reason"><dt>AI 核对说明</dt><dd>{{displayValue(row.ai_review_reason)}}</dd></template>
                  </template>
                </dl>
                <p v-if="row.duplicate_blocked" class="lso-hint">原视频尚未通过核对，本次不会登记此重复关系。请先处理原视频。</p><p class="lso-hint">此文件不单独发布，季集编号沿用原视频，不可单独调整。</p>
              </div>
              <div v-else-if="row.isStandalone" class="lso-row-detail">
                <dl><dt>源文件</dt><dd>{{row.rel}}</dd><dt>目标路径</dt><dd>{{row.dest || '待生成'}}</dd><dt>归属</dt><dd>{{row.show}} · {{row.season == null ? '剧级资料' : '第 ' + row.season + ' 季'}}</dd>
                  <dt>预计写入</dt><dd>{{byteSize(row.estimate_bytes)}}</dd><template v-if="row.retry_reason"><dt>重试原因</dt><dd>{{displayValue(row.retry_reason)}}</dd></template><template v-if="row.reason?.length"><dt>识别说明</dt><dd>{{displayValue(row.reason)}}</dd></template>
                  <template v-if="strictAI && (row.ai_unresolved || row.ai_reviewed || row.ai_review_reason || row.ai_acknowledged)">
                    <dt>AI 复核状态</dt><dd>{{needsAIReview(row) ? '仍需人工核对' : row.ai_acknowledged ? '人工确认已忽略' : row.ai_reviewed ? '已完成语义复核' : '—'}}</dd>
                    <template v-if="row.ai_scope_unknown || !row.show"><dt>归属说明</dt><dd>{{row.show ? '季号未确认' : '剧名未确认'}}<template v-if="needsAIReview(row)">；{{row.show ? '阻断该剧所有季' : '阻断所有执行范围'}}</template></dd></template>
                    <template v-if="row.ai_review_reason"><dt>AI 核对说明</dt><dd>{{displayValue(row.ai_review_reason)}}</dd></template>
                  </template>
                </dl>
              </div>
              <div v-else class="lso-row-detail">
                <dl><dt>源文件</dt><dd>{{ row.rel }}</dd><template v-if="row.previous_rel && row.previous_rel !== row.rel"><dt>原源路径</dt><dd>{{ row.previous_rel }}</dd></template><template v-if="row.previous_dest && row.previous_dest !== row.dest"><dt>原目标路径</dt><dd>{{ row.previous_dest }}</dd></template><dt>目标路径</dt><dd>{{ row.dest || '待生成' }}</dd><dt>原始编号</dt><dd>{{ displayValue(row.original) }}</dd>
                  <template v-if="row.season_name"><dt>季目录</dt><dd>{{ row.season_name }}</dd></template><template v-if="row.group"><dt>小课</dt><dd>{{ row.group }}</dd></template><dt>处理方式</dt><dd>{{ actionLabels[row.action] || row.action || '—' }} · 源文件 {{ byteSize(row.size) }}</dd><dt>预计写入</dt><dd>{{ byteSize(row.estimate_bytes) }}</dd>
                  <template v-if="row.retry_reason"><dt>重试原因</dt><dd>{{displayValue(row.retry_reason)}}</dd></template>
                  <template v-if="row.reason?.length"><dt>识别说明</dt><dd>{{ displayValue(row.reason) }}</dd></template>
                  <template v-if="strictAI && (row.ai_unresolved || row.ai_reviewed || row.ai_review_reason || row.ai_acknowledged)">
                    <dt>AI 复核状态</dt><dd>{{needsAIReview(row) ? '仍需人工核对' : row.ai_acknowledged ? '人工确认已忽略' : row.ai_reviewed ? '已完成语义复核' : '—'}}</dd>
                    <template v-if="row.ai_scope_unknown || !row.show"><dt>归属说明</dt><dd>{{row.show ? '季号未确认' : '剧名未确认'}}<template v-if="needsAIReview(row)">；{{row.show ? '阻断该剧所有季' : '阻断所有执行范围'}}</template></dd></template>
                    <template v-if="row.ai_review_reason"><dt>AI 核对说明</dt><dd>{{displayValue(row.ai_review_reason)}}</dd></template>
                  </template>
                </dl>
                <AttachmentList :items="row.attachments"/>
                <p v-if="overrides[row.rel]" class="lso-hint">{{ overrides[row.rel].reset ? '已选择清除手工设置' : overrides[row.rel].skip ? '手工选择：跳过' : '手工选择：' + (overrides[row.rel].show || row.show) + ' · ' + numbered(overrides[row.rel]) + manualTitleNote(row) }}</p>
                <div v-if="editing?.rel !== row.rel" class="lso-buttons"><button type="button" class="lso-btn" :disabled="busy" @click="beginEdit(row)">调整此项</button><button v-if="!overrides[row.rel]?.reset && (overrides[row.rel] || row.decision)" type="button" class="lso-text" :disabled="busy" @click="clearChoice(row)">移除手工选择</button></div>
                <div v-else class="lso-editbox">
                  <label class="lso-check"><input type="checkbox" v-model="editing.skip" />跳过此项</label>
                  <div v-if="!editing.skip" class="lso-edit-fields"><label class="lso-field">归属剧名<input v-model="editing.show" /></label><label class="lso-field">季号<input type="number" min="0" v-model.number="editing.season" /></label><label class="lso-field">集号<input type="number" min="1" v-model.number="editing.episode" /></label></div>
                  <label v-if="!editing.skip" class="lso-field">标题（可选）<input name="episode_title" v-model="editing.title" placeholder="留空按识别结果或保留已有人工标题" />
                    <small>最多 512 个字符，不含斜杠、反斜杠或控制字符。</small>
                    <small v-if="editing.savedTitle && !editing.title.trim()">留空不会删除已保存的人工标题；如需删除，请取消调整、移除手工选择后重新扫描。</small>
                  </label>
                  <p v-if="editError" class="lso-alert error" role="alert">{{ editError }}</p>
                  <div class="lso-buttons"><button type="button" class="lso-btn primary" :disabled="busy" @click="stageEdit">允许调整</button><button type="button" class="lso-text" @click="editing=null">取消调整</button></div>
                </div>
              </div>
            </details>
            </div>
            <div v-if="season.rows.length > size" class="lso-pagination">
              <button type="button" class="lso-btn" :disabled="pageOf(seasonKey(show.name,season.number)) <= 1" @click="changePage($event,seasonKey(show.name,season.number),-1)">上一页</button>
              <span>第 {{ pageOf(seasonKey(show.name,season.number)) }} / {{ Math.ceil(season.rows.length/size) }} 页</span>
              <button type="button" class="lso-btn" :disabled="pageOf(seasonKey(show.name,season.number)) >= Math.ceil(season.rows.length/size)" @click="changePage($event,seasonKey(show.name,season.number),1)">下一页</button>
            </div>
          </div>
        </div>
      </div>
    </section>
  </section>
</template>
