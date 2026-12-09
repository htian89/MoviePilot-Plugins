<script setup>
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { apiData, artworkQuery, artworkScope, fanartTarget } from './organizer.mjs'

import SnapshotNotice from './SnapshotNotice.vue'

const props = defineProps({api:{type:Object,required:true},pluginId:{type:String,required:true},
  task:{type:Object,required:true},busy:Boolean,active:Boolean})
const emit = defineEmits(['poster','refreshCovers','refreshArt','testImage'])
const artShow = ref('')
const artSeason = ref('')
const confirmed = shallowRef(null)
const loading = ref(false)
const error = ref('')
let ticket = 0
const shows = computed(() => confirmed.value?.shows || [])
const hasShow = computed(() => shows.value.some(item=>item.show === artShow.value))
const seasonsReady = computed(() => hasShow.value && confirmed.value?.show === artShow.value)
const seasons = computed(() => seasonsReady.value ? confirmed.value.seasons : [])
const seasonMissing = computed(() => artSeason.value !== '' && !seasons.value.some(item=>item.season === artSeason.value))
const listReadOnly = computed(() => !confirmed.value || Boolean(error.value) || confirmed.value.stale === true)
const artworkBusy = computed(() => props.busy || loading.value || listReadOnly.value)
const scope = computed(() => loading.value ? null : artworkScope(artShow.value,artSeason.value,confirmed.value))
const backgroundTarget = computed(() => loading.value ? null : fanartTarget(artShow.value,confirmed.value))
function seasonLabel(item) {
  const label = '第 ' + item.season + ' 季'
  return label + (item.season_name && item.season_name !== label ? ' · ' + item.season_name : '')
}
async function refresh() {
  if (!props.active) return
  const show = artShow.value
  const id = ++ticket
  loading.value = true
  error.value = ''
  try {
    const body = apiData(await props.api.post('plugin/'+props.pluginId+'/mappings',
      artworkQuery(props.task.id,show),{feedback:'silent'}))
    if (id !== ticket) return
    if (body?.ok !== true || !Array.isArray(body.shows) || !Array.isArray(body.seasons)
      || !body.shows.every(item => typeof item?.show === 'string' && Number.isInteger(item.count) && item.count >= 0)
      || !body.seasons.every(item => Number.isInteger(item?.season) && item.season >= 0 && Number.isInteger(item.count) && item.count >= 0)) {
      throw Error('剧季列表格式异常。')
    }
    confirmed.value = {show,shows:body.shows.filter(item=>item.show.trim()),seasons:body.seasons,pending:body.pending,stale:body.stale,snapshot_at:body.snapshot_at}
  } catch (e) {
    if (id === ticket) error.value = e?.message || '查询剧季失败。'
  } finally {
    if (id === ticket) loading.value = false
  }
}
function changeShow() {
  artSeason.value = ''
  refresh()
}
function openPoster() {
  if (scope.value?.show) emit('poster',scope.value,listReadOnly.value)
}
function openBackground() {
  if (backgroundTarget.value) emit('poster',backgroundTarget.value,true)
}
function redoCovers() {
  if (!artworkBusy.value && !props.task.art_locked && props.task.art === 'local' && scope.value) emit('refreshCovers',scope.value)
}
function regenerateArt() {
  if (!artworkBusy.value && !props.task.art_locked && props.task.art === 'ai') emit('refreshArt',{})
}
function testImage() {
  if (!artworkBusy.value && props.task.art === 'ai') emit('testImage')
}
watch(() => props.active, active => {
  if (active) refresh()
  else {ticket++; loading.value=false}
}, {immediate:true})
onBeforeUnmount(() => { ticket++ })
defineExpose({refresh})
</script>

<template>
  <section class="lso-panel lso-editor lso-artwork" aria-label="图片管理">
    <div class="lso-section-title"><h3>已入库海报</h3><div class="lso-buttons"><span v-if="task.art_locked" class="lso-tag">图片已锁定</span><button type="button" class="lso-btn" :disabled="loading" @click="refresh"><VIcon icon="mdi-refresh" size="16"/>刷新剧季</button></div></div>
    <form class="lso-fold" @submit.prevent="openPoster">
      <div class="lso-fields">
        <label class="lso-field">剧名<select v-model="artShow" name="art_show" :disabled="!confirmed && loading" @change="changeShow">
          <option value="">整个任务</option>
          <option v-if="artShow && !hasShow" :value="artShow" disabled>{{artShow}}（未确认）</option>
          <option v-for="item in shows" :key="item.show" :value="item.show">{{item.show}}（{{item.count}} 集）</option>
        </select></label>
        <label class="lso-field">季号<select v-model="artSeason" name="art_season" :disabled="loading || !seasonsReady">
          <option value="">剧级海报 / 整剧</option>
          <option v-if="seasonMissing" :value="artSeason" disabled>第 {{artSeason}} 季（未确认）</option>
          <option v-for="item in seasons" :key="item.season" :value="item.season">{{seasonLabel(item)}}（{{item.count}} 集）</option>
        </select></label>
      </div>
      <p v-if="loading" class="lso-hint" role="status">正在查询已入库剧季…</p>
      <p v-if="error" class="lso-alert error" role="alert">{{error}}<template v-if="confirmed">；保留已确认的选项。</template> <button type="button" class="lso-text" @click="refresh">重试查询</button></p>
      <SnapshotNotice :snapshot="confirmed"/>
      <p v-if="confirmed?.stale" class="lso-hint">旧快照中的已登记海报可只读查看；刷新取得新记录后方可修改。</p>
      <p v-if="busy" class="lso-hint">任务运行期间可只读查看已核对的海报，暂不允许修改。</p>
      <p v-if="error && confirmed" class="lso-hint">可只读查看已确认的剧季海报，需重新查询成功后才可修改。</p>
      <p v-if="confirmed?.pending" class="lso-hint">仅显示已提交的剧季记录，整理完成后可刷新。</p>
      <p v-if="confirmed && !shows.length" class="lso-hint">暂无已入库剧季。</p>
      <p v-if="artShow && !loading && !scope" class="lso-hint">当前剧季尚未确认，请刷新或重新选择。</p>
      <div class="lso-buttons"><button type="submit" class="lso-btn" :disabled="!scope?.show">查看海报</button><button type="button" class="lso-btn" :disabled="!backgroundTarget" @click="openBackground">查看横版背景</button></div>
      <p class="lso-hint">横版背景为整剧共享图片，不区分季号，仅供查看。</p>
    </form>
    <div class="lso-line"></div>
    <template v-if="task.art === 'local'">
      <div class="lso-buttons"><button type="button" class="lso-btn" :disabled="artworkBusy || task.art_locked || !scope" @click="redoCovers">重做剧季封面</button></div>
      <p class="lso-hint">选择剧名和季号可缩小范围；不选剧名时重做整个任务的自动生成封面，不选季号时重做整剧。</p>
    </template>
    <div v-else-if="task.art === 'ai'" class="lso-buttons">
      <button type="button" class="lso-btn" :disabled="artworkBusy || task.art_locked" @click="regenerateArt">重新生成任务图片</button>
      <button type="button" class="lso-btn" :disabled="artworkBusy" @click="testImage">测试图像服务</button>
    </div>
  </section>
</template>
