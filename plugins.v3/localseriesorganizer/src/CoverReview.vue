<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { apiData } from './organizer.mjs'

const props = defineProps({api:Object,pluginId:String,choice:Object,task:Object,submitting:Boolean,submitError:String})
const emit = defineEmits(['close','confirm'])
const panel = ref(null)
const busy = ref(false)
const message = ref('')
const error = ref('')
const view = ref(null)
const show = ref('')
const prompt = ref(props.task.ai_theme)
const seasonOnly = props.choice.name === 'artwork' && props.choice.body.season != null
const kinds = seasonOnly ? [{key:'poster',label:'季海报'}] : [{key:'poster',label:'竖图'},{key:'fanart',label:'横图'}]
let jobId = ''
let viewJobId = ''
const edited = computed(() => view.value?.show && !seasonOnly && prompt.value !== view.value.prompt)
let disposed = false
let timer
const call = async (route,body) => apiData(await props.api.post('plugin/'+props.pluginId+'/'+route,body,{feedback:'silent'}))

function cancelJob(id) {
  if (id) call('cancel',{task_id:props.task.id,job_id:id}).catch(()=>{})
}
onBeforeUnmount(() => { disposed=true; clearTimeout(timer); if (busy.value) cancelJob(jobId) })

async function read() {
  try {
    const response = await call('cover_preview',{task_id:props.task.id,job_id:jobId,cover_show:show.value})
    if (disposed) return
    if (response.status === 'running') {
      message.value=response.message
      timer=setTimeout(read,1000)
      return
    }
    viewJobId=jobId
    view.value=response
    show.value=response.show
    prompt.value=response.prompt
    error.value=''
    busy.value=false
  } catch (e) {
    if (!disposed) { error.value=e.message; busy.value=false }
  }
}

async function generate(redo=false) {
  if (busy.value) return
  busy.value=true
  error.value=''
  message.value=seasonOnly ? '正在读取剧竖图…' : '正在请求图像服务…'
  jobId=''
  try {
    const payload = {...props.choice.body,cover_mode:props.choice.name,prompt:prompt.value,send_titles:!seasonOnly}
    if (redo) Object.assign(payload,{cover_id:view.value.cover_id,cover_show:show.value})
    const result=await call('prepare_covers',payload)
    if (disposed) { cancelJob(result.job_id); return }
    jobId=result.job_id
    await read()
  } catch (e) {
    if (!disposed) { error.value=e.message; busy.value=false }
  }
}

function selectShow(name) {
  if (busy.value || show.value===name) return
  show.value=name
  jobId=viewJobId
  busy.value=true
  message.value='正在读取预览…'
  read()
}

onMounted(() => {panel.value.showModal(); generate()})
</script>
<template>
  <dialog ref="panel" class="lso-dialog lso-cover-review" aria-labelledby="lso-cover-heading" @close="emit('close')">
    <h3 id="lso-cover-heading">确认 AI 封面</h3>
    <p v-if="seasonOnly">确认后，将这张剧竖图原样用作本季海报。</p>
    <p v-else>请核对两张图中的剧名和构图。确认后，各季复用入库的剧竖图，手动更换和受保护的图片会保留。</p>
    <label v-if="view?.shows.length>1" class="lso-field">选择剧查看
      <select :value="show" :disabled="busy" @change="selectShow($event.target.value)"><option v-for="name in view.shows" :key="name">{{name}}</option></select>
    </label>
    <strong v-else-if="view?.show">{{seasonOnly ? view.show + ' · ' + view.title : view.show}}</strong>
    <div v-if="view?.show" class="lso-cover-pair" :class="{'lso-cover-single':seasonOnly}">
      <section v-for="kind in kinds" :key="kind.key">
        <h4>{{kind.label}} <small v-if="view.sizes?.[kind.key]">{{view.sizes[kind.key].join(' × ')}} px</small></h4>
        <img :src="view.images[kind.key]" :alt="view.show+'的'+kind.label" />
      </section>
    </div>
    <p v-else-if="view && !busy">本次范围内没有需要生成封面的视频。</p>
    <template v-if="view?.show && !seasonOnly">
      <label class="lso-field">横竖封面共用提示词<textarea v-model="prompt" rows="2" maxlength="4000" :disabled="busy || submitting"/></label>
      <button type="button" class="lso-btn" :disabled="submitting || busy || !prompt?.trim()" @click="generate(true)">重新生成横竖图</button>
    </template>
    <p v-if="edited && !busy" class="lso-hint">提示词已修改，点击「重新生成横竖图」即可查看新图。</p>
    <p v-if="submitError" role="alert" class="lso-alert error">{{submitError}}</p>
    <p v-if="busy" role="status" aria-live="polite">{{message}}</p>
    <p v-if="error" role="alert" class="lso-alert error">{{error}}</p>
    <label v-if="!view && error && !seasonOnly" class="lso-field">生图提示词<textarea v-model="prompt" rows="2" maxlength="4000"/></label>
    <p v-if="view?.shows.length>1" class="lso-hint">本次将使用以上 {{view.shows.length}} 部剧的封面。</p>
    <div class="lso-buttons">
      <button type="button" class="lso-btn" :disabled="submitting" @click="panel.close()">取消</button>
      <button v-if="error && !view" type="button" class="lso-btn" :disabled="busy || !prompt?.trim()" @click="generate()">重新生成预览</button>
      <button type="button" class="lso-btn primary" :disabled="!view || busy || submitting || edited || view.show !== show"
              @click="emit('confirm',view.cover_id)">{{choice.name==='execute' ? '确认封面并执行整理' : '确认并更新图片'}}</button>
    </div>
  </dialog>
</template>
