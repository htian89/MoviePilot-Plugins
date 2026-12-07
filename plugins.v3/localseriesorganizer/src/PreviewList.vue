<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { actionLabels, byteSize, canPublish, displayValue, groupRows, numbered, rowState } from './organizer.mjs'
const props = defineProps({ preview:{type:Object, required:true}, busy:Boolean })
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
const size = 25
const seasonKey = (show, number) => JSON.stringify([show, number])
const rows = computed(() => props.preview.rows || [])
const allGroups = computed(() => groupRows(rows.value))
const seasonOptions = computed(() => {
  const shows = allGroups.value.filter(g => !showFilter.value || g.name === showFilter.value)
  return [...new Set(shows.flatMap(g => g.seasons.map(s => s.number)).filter(n => n != null))].sort((a,b) => a-b)
})
watch(showFilter, () => { seasonFilter.value = '' })
const groups = computed(() => {
  const text = search.value.trim().toLowerCase()
  return groupRows(rows.value.filter(row => (!showFilter.value || showFilter.value === row.show) && (seasonFilter.value === '' || seasonFilter.value === row.season)
    && (!category.value || (category.value === 'renamed' ? row.previous_dest && row.previous_dest !== row.dest : rowState(row).category === category.value))
    && (!text || [row.show,row.rel,row.dest,row.title,row.group,numbered(row),displayValue(row.reason)].some(s => String(s || '').toLowerCase().includes(text)))))
})
const totalReady = computed(() => rows.value.filter(r => r.status === 'ready').length)
const hasExecutable = computed(() => rows.value.some(canPublish))
const reviews = computed(() => rows.value.filter(r => rowState(r).category === 'review').length)
const dirty = computed(() => reorder.value !== Boolean(props.preview.reorder)
  || JSON.stringify(overrides.value) !== JSON.stringify(props.preview.overrides || {}))
const skipLabels = {document:'文档',nonvideo:'非视频',non_video:'非视频',empty_dirs:'无视频目录',empty:'无视频目录', disc:'光盘来源',hidden:'隐藏文件',symlink:'符号链接',unsupported:'不支持的格式',ignored_dirs:'已忽略目录',ignored:'隐藏或特殊文件',probe:'探测失败',manual:'人工跳过'}
watch(() => props.preview.token, () => {
  overrides.value = JSON.parse(JSON.stringify(props.preview.overrides || {}))
  reorder.value = Boolean(props.preview.reorder)
  editing.value = null
}, {immediate:true})
watch([search,category,showFilter,seasonFilter, () => props.preview.token], () => {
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
  const saved = overrides.value[row.rel] ?? row.decision
  editing.value = { rel:row.rel, show:saved?.show ?? row.show ?? '', season:saved?.season ?? row.season ?? 1,
    episode:saved?.episode ?? row.episode ?? 1, skip:Boolean(saved?.skip) }
  editError.value = ''
}
function clearChoice(row) {
  if (props.preview.overrides?.[row.rel] || row.decision) overrides.value[row.rel] = {reset:true}
  else delete overrides.value[row.rel]
}
function stageEdit() {
  const edit = editing.value
  const show = edit.show.trim()
  const season = Number(edit.season)
  const episode = Number(edit.episode)
  if (!edit.skip && (!show || !Number.isInteger(season) || season < 0 || !Number.isInteger(episode) || episode < 1)) {
    editError.value = '请填写剧名、非负整数季号及正整数集号。'
    return
  }
  overrides.value[edit.rel] = edit.skip ? {skip:true} : {show,season,episode,accept:true}
  editing.value = null
}
function askExecute(show, season) {
  const scopeRows = rows.value.filter(r => canPublish(r) && (show === undefined || r.show === show)
    && (season === undefined || r.season === season))
  const count = scopeRows.filter(r => r.status === 'ready').length
  const existing = scopeRows.length - count
  emit('execute', {scope:{show,season},count,existing,token:props.preview.token,reorder:props.preview.reorder})
}
function scan() { emit('scan', {overrides:overrides.value,reorder:reorder.value}) }
</script>
<template>
  <section class="lso-preview" aria-label="扫描预览">
    <div class="lso-stats">
      <div><small>预览项目</small><strong>{{ rows.length.toLocaleString() }}</strong></div>
      <div><small>待整理</small><strong>{{ totalReady.toLocaleString() }}</strong></div>
      <div><small>待确认 / 冲突</small><strong :class="{amber:reviews}">{{ reviews }}</strong></div>
      <div><small>预计写入空间</small><strong>{{ byteSize(preview.estimated_bytes) }}</strong></div>
    </div>
    <details v-if="preview.warnings?.length || Object.keys(preview.skipped || {}).length" class="lso-detail lso-insights"><summary>扫描提示与跳过统计</summary><div class="lso-fold">
      <p v-for="(warning,i) in preview.warnings" :key="i">{{ displayValue(warning) }}</p>
      <div v-if="Object.keys(preview.skipped || {}).length" class="lso-tags"><span v-for="(n,key) in preview.skipped" :key="key">{{ skipLabels[key] || key }} · {{ displayValue(n) }}</span></div>
    </div></details>
    <div class="lso-section-title"><h3>分集预览</h3>
      <button type="button" class="lso-btn primary" :disabled="busy || dirty || editing || !hasExecutable" @click="askExecute()"><VIcon icon="mdi-play-outline" size="17"/>执行整个任务</button>
    </div>
    <div class="lso-filter">
      <label class="lso-search"><VIcon icon="mdi-magnify" size="18"/><input type="search" v-model="search" aria-label="搜索分集" placeholder="搜索文件、剧名或季集号" /></label>
      <div class="lso-select-filters">
        <select v-model="showFilter" aria-label="筛选剧名"><option value="">全部剧</option><option v-for="g in allGroups.filter(g => g.name)" :key="g.name" :value="g.name">{{g.name}}</option></select>
        <select v-model="seasonFilter" aria-label="筛选季号"><option value="">全部季</option><option v-for="n in seasonOptions" :key="n" :value="n">第 {{n}} 季</option></select>
        <select v-model="category" aria-label="筛选状态"><option value="">全部状态</option><option value="ready">待整理</option><option value="review">待确认 / 冲突</option><option value="existing">已整理</option><option value="renamed">目标改名</option><option value="other">其他 / 跳过</option></select>
      </div>
    </div>
    <div class="lso-recheck"><div><label class="lso-check"><input type="checkbox" v-model="reorder" :disabled="busy" />重新按小课排列</label><p v-if="reorder">重排将重新计算已有集号和文件名，可能影响播放记录。</p>
      <p v-if="editing">正在调整 {{ editing.rel }} <button type="button" class="lso-text" @click="editing=null">放弃本项编辑</button></p><p v-if="dirty" role="status">有待重新预览的修改，重新扫描后可以执行。</p></div>
      <button type="button" class="lso-btn" :disabled="busy || editing" @click="scan">重新生成预览</button></div>
    <div v-if="!groups.length" class="lso-empty"><strong>{{ rows.length ? '没有匹配的分集' : '没有可预览的视频' }}</strong><p>{{ rows.length ? '请调整关键词或状态筛选。' : '请核对源目录、扩展名和扫描提示。' }}</p></div>
    <section v-for="show in groups" :key="String(show.name)" class="lso-show">
      <div class="lso-group-head">
        <button class="lso-disclose" type="button" :aria-expanded="openShows.has(show.name)" @click="toggle(openShows,show.name)"><VIcon :icon="openShows.has(show.name) ? 'mdi-chevron-down' : 'mdi-chevron-right'" size="19"/>
          <span><strong>{{ show.name || '待指定剧名' }}</strong><small>{{ show.seasons.length }} 季 · {{ show.count }} 项</small></span>
        </button>
        <div v-if="show.name" class="lso-buttons">
          <button type="button" class="lso-text" @click="emit('poster',{show:show.name})">剧海报</button>
          <button type="button" class="lso-text" :disabled="busy || dirty || editing || !show.seasons.some(s => s.rows.some(canPublish))" @click="askExecute(show.name)">执行整剧</button>
        </div>
      </div>
      <div v-if="openShows.has(show.name)">
        <div v-for="season in show.seasons" :key="String(season.number)" class="lso-season">
          <div class="lso-season-head">
            <button class="lso-disclose" type="button" :aria-expanded="openSeasons.has(seasonKey(show.name,season.number))" @click="toggle(openSeasons,seasonKey(show.name,season.number))"><VIcon :icon="openSeasons.has(seasonKey(show.name,season.number)) ? 'mdi-chevron-down' : 'mdi-chevron-right'" size="17"/>{{season.number != null && season.rows.some(r => r.episode > 0) ? '第 ' + season.number + ' 季' : '待指定季号'}}<small>{{ season.rows.length }} 项</small></button>
            <div v-if="show.name && season.number != null && season.rows.some(r => r.episode > 0)" class="lso-buttons"><button type="button" class="lso-text" @click="emit('poster',{show:show.name,season:season.number})">季海报</button>
              <button type="button" class="lso-text" :disabled="busy || dirty || editing || !season.rows.some(canPublish)" @click="askExecute(show.name,season.number)">执行整季</button></div>
          </div>
          <div v-if="openSeasons.has(seasonKey(show.name,season.number))">
            <details v-for="row in pageRows(season,seasonKey(show.name,season.number))" :key="row.rel" class="lso-row">
              <summary><span class="lso-code">{{ numbered(row) }}</span><span class="lso-row-title"><strong>{{ row.title || row.rel }}</strong><small>{{ row.rel }}</small></span>
                <span class="lso-badge" :class="rowState(row).category">{{ rowState(row).label }}</span><VIcon icon="mdi-chevron-down" size="16"/></summary>
              <div class="lso-row-detail">
                <dl><dt>源文件</dt><dd>{{ row.rel }}</dd><template v-if="row.previous_rel && row.previous_rel !== row.rel"><dt>原源路径</dt><dd>{{ row.previous_rel }}</dd></template><template v-if="row.previous_dest && row.previous_dest !== row.dest"><dt>原目标路径</dt><dd>{{ row.previous_dest }}</dd></template><dt>目标路径</dt><dd>{{ row.dest || '待生成' }}</dd><dt>原始编号</dt><dd>{{ displayValue(row.original) }}</dd>
                  <template v-if="row.season_name"><dt>季目录</dt><dd>{{ row.season_name }}</dd></template><template v-if="row.group"><dt>小课</dt><dd>{{ row.group }}</dd></template><dt>处理方式</dt><dd>{{ actionLabels[row.action] || row.action || '—' }} · 源文件 {{ byteSize(row.size) }}</dd><dt>预计写入</dt><dd>{{ byteSize(row.estimate_bytes) }}</dd>
                  <template v-if="row.reason?.length"><dt>识别说明</dt><dd>{{ displayValue(row.reason) }}</dd></template>
                </dl>
                <p v-if="overrides[row.rel]" class="lso-hint">{{ overrides[row.rel].reset ? '已选择清除手工设置' : overrides[row.rel].skip ? '手工选择：跳过' : '手工选择：' + (overrides[row.rel].show || row.show) + ' · ' + numbered(overrides[row.rel]) }}</p>
                <div v-if="editing?.rel !== row.rel" class="lso-buttons"><button type="button" class="lso-btn" :disabled="busy" @click="beginEdit(row)">调整此项</button><button v-if="!overrides[row.rel]?.reset && (overrides[row.rel] || row.decision)" type="button" class="lso-text" :disabled="busy" @click="clearChoice(row)">移除手工选择</button></div>
                <div v-else class="lso-editbox">
                  <label class="lso-check"><input type="checkbox" v-model="editing.skip" />跳过此项</label>
                  <div v-if="!editing.skip" class="lso-edit-fields"><label class="lso-field">归属剧名<input v-model="editing.show" /></label><label class="lso-field">季号<input type="number" min="0" v-model.number="editing.season" /></label><label class="lso-field">集号<input type="number" min="1" v-model.number="editing.episode" /></label></div>
                  <p v-if="editError" class="lso-alert error" role="alert">{{ editError }}</p>
                  <div class="lso-buttons"><button type="button" class="lso-btn primary" :disabled="busy" @click="stageEdit">暂存调整</button><button type="button" class="lso-text" @click="editing=null">取消调整</button></div>
                </div>
              </div>
            </details>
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
