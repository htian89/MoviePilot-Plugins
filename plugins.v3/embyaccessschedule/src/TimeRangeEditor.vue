<script setup>
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { timeLabel, weekdays } from './schedule.mjs'

const props = defineProps({ week: { type: Array, required: true } })
const emit = defineEmits(['apply', 'replace'])
const details = ref(null)
const startInput = ref(null)
const days = ref([])
const general = reactive({ start: '00:00', end: '00:00' })
const inspection = ref(null)
const fields = computed(() => inspection.value || general)

function minutes(value) {
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(value)) return NaN
  const [hour, minute] = value.split(':').map(Number)
  return hour * 60 + minute
}

const start = computed(() => minutes(fields.value.start))
const end = computed(() => fields.value.end === '00:00' ? 1440 : minutes(fields.value.end))
const valid = computed(() => end.value > start.value)

function choose(range) {
  Object.assign(inspection.value, {
    original: range, start: timeLabel(range[0]), end: range[1] === 1440 ? '00:00' : timeLabel(range[1]),
  })
}

function openCell(day, slot) {
  const ranges = props.week[day].filter(([a, b]) => a < (slot + 1) * 30 && b > slot * 30)
  if (!ranges.length) return
  inspection.value = { day, slot, ranges }
  choose(ranges[0])
  details.value.open = true
  nextTick(() => startInput.value?.focus())
}

function apply(bit) {
  if (!valid.value) return
  if (inspection.value) {
    const { day, original } = inspection.value
    emit('replace', { day, original, start: start.value, end: end.value })
    inspection.value = null
  } else if (days.value.length) {
    emit('apply', { days: days.value, start: start.value, end: end.value, bit })
  }
}

watch(() => props.week, () => { inspection.value = null })
defineExpose({ openCell })
</script>

<template>
  <details ref="details" class="range-editor" @toggle="!$event.target.open && (inspection = null)">
    <summary>{{ inspection ? '微调允许时段' : '按时段设置' }}</summary>
    <div class="range-body">
      <div v-if="inspection" class="inspected">
        <strong>{{ weekdays[inspection.day] }} {{ timeLabel(inspection.slot * 30) }}–{{ timeLabel((inspection.slot + 1) * 30) }}</strong>
        <div v-if="inspection.ranges.length > 1" class="range-actions" role="group" aria-label="选择要调整的允许时段">
          <VBtn v-for="range in inspection.ranges" :key="range[0]" size="small" variant="outlined"
            :color="inspection.original[0] === range[0] ? 'primary' : undefined"
            :aria-pressed="inspection.original[0] === range[0]" @click="choose(range)">
            {{ timeLabel(range[0]) }}–{{ timeLabel(range[1]) }}
          </VBtn>
        </div>
      </div>
      <fieldset v-else class="days">
        <legend>选择星期（可多选）</legend>
        <label v-for="(name, day) in weekdays" :key="day">
          <input v-model="days" type="checkbox" :value="day"><span>{{ name }}</span>
        </label>
      </fieldset>
      <div class="controls">
        <label>开始时间
          <input ref="startInput" v-model="fields.start" type="time" step="60" required>
        </label>
        <label>结束时间
          <input v-model="fields.end" type="time" step="60" required>
        </label>
        <div v-if="inspection" class="range-actions">
          <VBtn size="small" variant="outlined" color="primary" :disabled="!valid" @click="apply('1')">更新允许时段</VBtn>
          <VBtn size="small" variant="text" @click="inspection = null">返回多日设置</VBtn>
        </div>
        <div v-else class="range-actions">
          <VBtn size="small" variant="outlined" color="success" :disabled="!days.length || !valid" @click="apply('1')">设为允许</VBtn>
          <VBtn size="small" variant="outlined" color="error" :disabled="!days.length || !valid" @click="apply('0')">设为禁止</VBtn>
        </div>
      </div>
      <small v-if="!fields.start || !fields.end" role="status">请填写开始和结束时间。</small>
      <small v-else-if="!valid" role="status">结束时间需晚于开始时间。跨午夜请分两天设置。</small>
      <small v-else-if="fields.end === '00:00'">结束时间 00:00 表示当天结束（24:00）。</small>
    </div>
  </details>
</template>

<style scoped>
.range-editor { border: 1px solid var(--line); border-radius: .55rem; }
summary { padding: .55rem .75rem; cursor: pointer; font-size: .87rem; font-weight: 600; }
summary::marker { color: var(--muted); }
.range-body { padding: .1rem .75rem .75rem; display: grid; gap: .7rem; }
.inspected { display: grid; gap: .4rem; font-size: .85rem; }
.range-body small { color: var(--muted); }
.days { border: 0; min-width: 0; display: flex; gap: .35rem; flex-wrap: wrap; }
legend, .controls label { font-size: .8rem; color: var(--muted); }
legend { margin-bottom: .3rem; }
.days label { position: relative; display: inline-flex; cursor: pointer; }
.days input { position: absolute; opacity: 0; }
.days span, input[type="time"] {
  background: rgb(var(--v-theme-surface)); color: rgb(var(--v-theme-on-surface));
  border: 1px solid var(--line); border-radius: .4rem; font-size: .85rem;
}
.days span { padding: .42rem .65rem; }
.days input:checked + span {
  color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .10);
  border-color: currentColor; font-weight: 600;
}
.days input:focus-visible + span, summary:focus-visible, input[type="time"]:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 2px;
}
.controls, .range-actions { display: flex; align-items: flex-end; flex-wrap: wrap; gap: .5rem; }
.controls label { display: grid; gap: .25rem; }
input[type="time"] { padding: .35rem .45rem; min-height: 2.25rem; font-variant-numeric: tabular-nums; }
.range-actions :deep(.v-btn) { min-height: 2.25rem; }
@media (max-width: 540px) {
  .days { display: grid; grid-template-columns: repeat(auto-fit, minmax(2.2rem, 1fr)); gap: .25rem; }
  .days span { width: 100%; text-align: center; padding-inline: 0; }
}
</style>
