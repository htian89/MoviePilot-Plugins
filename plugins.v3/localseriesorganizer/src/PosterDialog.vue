<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { apiData } from './organizer.mjs'
const props = defineProps({ api:Object, pluginId:String, target:Object, task:Object, busy:Boolean })
const emit = defineEmits(['close','refresh','updated'])
const panel = ref(null)
const picture = ref('')
const candidate = ref('')
const waiting = ref(false)
const error = ref('')
const notice = ref('')
let alive = true
let readId = 0
const route = name => 'plugin/' + props.pluginId + '/' + name
onMounted(async () => {
  panel.value.showModal()
  waiting.value = true
  try {
    const data = apiData(await props.api.post(route('art_preview'),{task_id:props.task.id,...props.target},{feedback:'silent'}))
    if (!/^data:image\/(?:jpeg|png|webp);base64,/i.test(data?.image || '')) throw Error('尚无可预览的图片。')
    if (alive) picture.value = data.image
  } catch (e) { if (alive) error.value = e.message || '图片读取失败。' }
  finally { if (alive) waiting.value = false }
})
onBeforeUnmount(() => { alive = false })
async function choose(event) {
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
  reader.onload = () => { if (alive && id === readId) candidate.value = reader.result }
  reader.onerror = () => { if (alive && id === readId) error.value = '无法读取所选图片。' }
  reader.readAsDataURL(file)
}
async function replace() {
  if (!candidate.value || waiting.value || props.busy || props.task.art_locked) return
  waiting.value = true
  error.value = ''
  try {
    const data = apiData(await props.api.post(route('art_replace'), {task_id:props.task.id,...props.target,image:candidate.value},{feedback:'silent'}))
    if (!data?.ok) throw Error('无法确认替换结果，请重新查看海报。')
    if (!alive) return
    picture.value = candidate.value
    candidate.value = ''
    notice.value = '已替换海报。'
    emit('updated')
  } catch (e) { if (alive) error.value = e.message || '替换失败。' }
  finally { if (alive) waiting.value = false }
}
</script>
<template>
  <dialog ref="panel" class="lso-dialog lso-poster" aria-label="查看海报" @close="emit('close')">
    <div class="lso-section-title"><div><h3>{{ target.season != null ? '季海报' : '剧海报' }}</h3><p>{{ target.show }}<template v-if="target.season != null"> · 第 {{target.season}} 季</template></p></div><button type="button" class="lso-btn" @click="panel.close()">关闭</button></div>
    <div class="lso-image-area"><img v-if="candidate || picture" :src="candidate || picture" :alt="candidate ? '待替换海报' : '当前海报'" /><span v-else>{{ waiting ? '正在读取海报…' : '暂无图片' }}</span></div>
    <p v-if="error" class="lso-alert error" role="alert">{{ error }}</p><p v-if="notice" class="lso-alert" role="status">{{ notice }}</p>
    <p v-if="task.art_locked" class="lso-hint">此任务已锁定图片。可在任务配置中解除锁定。</p>
    <div v-else class="lso-fold">
      <label class="lso-field">选择替换图片<input type="file" accept="image/jpeg,image/png" :disabled="waiting || busy" @change="choose"/></label>
      <div class="lso-buttons"><button type="button" class="lso-btn primary" :disabled="!candidate || waiting || busy" @click="replace">确认替换海报</button><button v-if="task.art === 'ai'" type="button" class="lso-btn" :disabled="waiting || busy" @click="emit('refresh',target)">重新生成图片</button></div>
    </div>
  </dialog>
</template>
