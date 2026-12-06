<script setup>
import { ref, watch } from 'vue'
import { timeLabel, weekdays } from './schedule.mjs'

const emit = defineEmits(['apply'])
const days = ref([])
const start = ref(0)
const end = ref(48)

watch(start, value => {
  if (end.value <= value) end.value = value + 1
})
</script>

<template>
  <details class="range-editor">
    <summary>按时段设置</summary>
    <div class="range-body">
      <fieldset class="days">
        <legend>选择星期（可多选）</legend>
        <label v-for="(name, day) in weekdays" :key="day">
          <input v-model="days" type="checkbox" :value="day"><span>{{ name }}</span>
        </label>
      </fieldset>
      <div class="controls">
        <label>开始时间
          <select v-model.number="start">
            <option v-for="slot in 48" :key="slot" :value="slot - 1">{{ timeLabel(slot - 1) }}</option>
          </select>
        </label>
        <label>结束时间
          <select v-model.number="end">
            <option v-for="slot in 48" :key="slot" :value="slot" :disabled="slot <= start">{{ timeLabel(slot) }}</option>
          </select>
        </label>
        <div class="range-actions">
          <VBtn size="small" variant="outlined" color="success" :disabled="!days.length"
            @click="emit('apply', { days, start, end, bit: '1' })">设为允许</VBtn>
          <VBtn size="small" variant="outlined" color="error" :disabled="!days.length"
            @click="emit('apply', { days, start, end, bit: '0' })">设为禁止</VBtn>
        </div>
      </div>
    </div>
  </details>
</template>

<style scoped>
.range-editor { border: 1px solid var(--line); border-radius: .55rem; }
summary { padding: .55rem .75rem; cursor: pointer; font-size: .87rem; font-weight: 600; }
summary::marker { color: var(--muted); }
.range-body { padding: .1rem .75rem .75rem; display: grid; gap: .7rem; }
.days { border: 0; min-width: 0; display: flex; gap: .35rem; flex-wrap: wrap; }
legend, .controls label { font-size: .8rem; color: var(--muted); }
legend { margin-bottom: .3rem; }
.days label { position: relative; display: inline-flex; cursor: pointer; }
.days input { position: absolute; opacity: 0; }
.days span, select {
  background: rgb(var(--v-theme-surface)); color: rgb(var(--v-theme-on-surface));
  border: 1px solid var(--line); border-radius: .4rem; font-size: .85rem;
}
.days span { padding: .42rem .65rem; }
.days input:checked + span {
  color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .10);
  border-color: currentColor; font-weight: 600;
}
.days input:focus-visible + span, summary:focus-visible, select:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 2px;
}
.controls, .range-actions { display: flex; align-items: flex-end; flex-wrap: wrap; gap: .5rem; }
.controls label { display: grid; gap: .25rem; }
select { appearance: auto; padding: .35rem .45rem; min-height: 2.25rem; font-variant-numeric: tabular-nums; }
.range-actions :deep(.v-btn) { min-height: 2.25rem; }
@media (max-width: 540px) {
  .days { display: grid; grid-template-columns: repeat(auto-fit, minmax(2.2rem, 1fr)); gap: .25rem; }
  .days span { width: 100%; text-align: center; padding-inline: 0; }
}
</style>
