<script setup>
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { apiData, posterMutationBlocked, posterViewRequest } from './organizer.mjs'
import SnapshotNotice from './SnapshotNotice.vue'

const props = defineProps({ api:Object, pluginId:String, target:Object, task:Object, busy:Boolean, contextReadOnly:Boolean })
const emit = defineEmits(['close','refresh','updated'])
const panel = ref(null)
const picker = ref(null)
const picture = ref('')
const landscape = ref('')
const landscapeError = ref('')
const sizes = ref({})
const candidate = ref('')
const waiting = ref(false)
const readFailed = ref(true)
const snapshot = shallowRef(null)
const error = ref('')
const notice = ref('')
let alive = true
let readId = 0
const route = name => 'plugin/' + props.pluginId + '/' + name
const series = computed(() => props.target.season == null && props.target.episode == null)
const imageLabel = computed(() => series.value ? '剧海报' : props.target.episode != null ? '分集图片' : '季海报')
const mutationBlocked = computed(() => posterMutationBlocked({
  busy:props.busy,locked:props.task.art_locked,contextReadOnly:props.contextReadOnly,
  readFailed:readFailed.value,snapshot:snapshot.value,imageKind:props.target.image_kind,
}))
const editingBlocked = computed(() => waiting.value || mutationBlocked.value)

function clearSelection() {
  readId++
  candidate.value = ''
  if (picker.value) picker.value.value = ''
}
watch(mutationBlocked, blocked => { if (blocked) clearSelection() })

async function readPicture(keepNotice = false) {
  if (waiting.value) return
  waiting.value = true
  clearSelection()
  picture.value = ''
  landscape.value = landscapeError.value = ''
  sizes.value = {}
  snapshot.value = null
  readFailed.value = true
  error.value = ''
  if (!keepNotice) notice.value = ''
  try {
    const response = apiData(await props.api.post(route('art_preview'),posterViewRequest(props.task.id,props.target),{feedback:'silent'}))
    if (!alive) return
    if (response?.ok !== true) throw Error('无法确认海报读取结果。')
    if (series.value) {
      const wide = response.fanart
      sizes.value.fanart=wide?.size
      if (wide?.ok && /^data:image\/(?:jpeg|png|webp);base64,/i.test(wide.image || '')) landscape.value=wide.image
      else landscapeError.value=wide?.error || '暂无横图'
    }
    const data = series.value ? response.poster : response
    if (!data?.ok) throw Error(data?.error || '暂无竖图')
    snapshot.value = {stale:data.stale,snapshot_at:data.snapshot_at,pending:data.pending,read_only:data.read_only}
    if (!/^data:image\/(?:jpeg|png|webp);base64,/i.test(data.image || '')) throw Error('尚无可预览的图片。')
    sizes.value.poster=data.size
    picture.value = data.image
    readFailed.value = false
  } catch (e) { if (alive) error.value = e.message || '图片读取失败。' }
  finally { if (alive) waiting.value = false }
}
onMounted(() => {
  panel.value.showModal()
  readPicture()
})
onBeforeUnmount(() => { alive = false; readId++ })

function choose(event) {
  if (editingBlocked.value) { clearSelection(); return }
  const file = event.target.files?.[0]
  const id = ++readId
  candidate.value = ''
  notice.value = ''
  error.value = ''
  if (!file) return
  if (file.size > 8 * 1024 * 1024 || !['image/jpeg','image/png'].includes(file.type)) {
    error.value = '请选择不超过 8 MiB 的 JPEG 或 PNG 图片。'
    event.target.value = ''
    return
  }
  const reader = new FileReader()
  reader.onload = () => { if (alive && id === readId && !editingBlocked.value) candidate.value = reader.result }
  reader.onerror = () => { if (alive && id === readId) error.value = '无法读取所选图片。' }
  reader.readAsDataURL(file)
}
async function replace() {
  if (!candidate.value || editingBlocked.value) return
  const image = candidate.value
  waiting.value = true
  error.value = ''
  let replaced = false
  try {
    const data = apiData(await props.api.post(route('art_replace'), {task_id:props.task.id,...props.target,image},{feedback:'silent'}))
    if (!data?.ok) throw Error('无法确认替换结果，请重新查看海报。')
    if (!alive) return
    replaced = true
    notice.value = '已替换海报。'
    emit('updated')
  } catch (e) { if (alive) error.value = e.message || '替换失败。' }
  finally { if (alive) waiting.value = false }
  if (replaced && alive) await readPicture(true)
}
function imageFailed() {
  if (candidate.value) {
    clearSelection()
    error.value = '所选图片无法预览，请重新选择。'
  } else if (picture.value) {
    picture.value = ''
    readFailed.value = true
    error.value = '海报无法显示，请刷新后重试。'
  }
}
function regenerate() {
  if (!editingBlocked.value && props.task.art === 'ai') emit('refresh',props.target)
}
</script>
<template>
  <dialog ref="panel" class="lso-dialog lso-poster" :class="{'lso-series-poster':series}" aria-label="查看海报" @close="emit('close')">
    <div class="lso-section-title"><div><h3>{{imageLabel}}</h3><p>{{target.show}}<template v-if="target.season != null"> · 第 {{target.season}} 季</template></p></div><button type="button" class="lso-btn" @click="panel.close()">关闭</button></div>
    <div :class="{'lso-cover-pair':series}">
      <section><h4 v-if="series || sizes.poster">{{series ? '竖图' : imageLabel}} <small v-if="sizes.poster && !candidate">{{sizes.poster.join(' × ')}} px</small></h4><div class="lso-image-area">
        <img v-if="candidate || picture" :src="candidate || picture" :alt="candidate ? '待替换海报' : '当前海报'" @error="imageFailed"/>
        <span v-else>{{waiting ? '正在读取海报…' : '暂无海报'}}</span>
      </div></section>
      <section v-if="series"><h4>横图 <small v-if="sizes.fanart">{{sizes.fanart.join(' × ')}} px</small></h4><div class="lso-image-area"><img v-if="landscape" :src="landscape" alt="当前横版海报" @error="landscape='';landscapeError='横图无法显示'"/><span v-else>{{waiting ? '正在读取横图…' : landscapeError}}</span></div></section>
    </div>
    <div class="lso-buttons"><button type="button" class="lso-btn" :disabled="waiting" @click="readPicture()"><VIcon icon="mdi-refresh" size="16"/>刷新海报</button></div>
    <SnapshotNotice :snapshot="snapshot"/>
    <p v-if="snapshot?.pending" class="lso-hint">仅显示已提交且核对通过的海报，正在提交的记录暂不可查看。</p>
    <p v-if="error" class="lso-alert error" role="alert">{{ error }}</p><p v-if="notice" class="lso-alert" role="status">{{ notice }}</p>
    <p v-if="task.art_locked" class="lso-hint">此任务已锁定图片。可在任务配置中解除锁定。</p>
    <div v-else class="lso-fold">
      <p v-if="mutationBlocked" class="lso-hint">当前仅可只读查看。任务结束且列表、海报读取均确认安全后方可修改。</p>
      <p v-if="contextReadOnly" class="lso-hint">剧季列表未确认最新记录，请关闭海报并重新查询剧季后再修改。</p>
      <label class="lso-field">{{series ? '选择替换竖图' : '选择替换图片'}}<input ref="picker" type="file" accept="image/jpeg,image/png" :disabled="editingBlocked" @change="choose"/></label>
      <div class="lso-buttons"><button type="button" class="lso-btn primary" :disabled="!candidate || editingBlocked" @click="replace">确认替换海报</button><button v-if="task.art === 'ai'" type="button" class="lso-btn" :disabled="editingBlocked" @click="regenerate">{{series ? '重新生成横竖海报' : '重新生成海报'}}</button></div>
    </div>
  </dialog>
</template>
