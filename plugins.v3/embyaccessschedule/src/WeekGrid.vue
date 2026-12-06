<script setup>
import { computed, getCurrentInstance, nextTick, ref } from 'vue'
import { cellAt, paintRectangle, timeLabel, weekdays } from './schedule.mjs'

const props = defineProps({ week: { type: Array, required: true } })
const emit = defineEmits(['update:week'])
const hintId = 'emby-schedule-hint-' + getCurrentInstance().uid
const viewport = ref(null)
const body = ref(null)
const focused = ref({ day: 0, slot: 0 })
const drag = ref(null)
const shown = computed(() => drag.value
  ? paintRectangle(props.week, drag.value.start, drag.value.end)
  : props.week)
const timeSpan = slot => timeLabel(slot) + '–' + timeLabel(slot + 1)
const limit = (value, low, high) => Math.max(low, Math.min(high, value))

function begin(event, day, slot) {
  if (!event.isPrimary || event.button !== 0 || drag.value) return
  const start = { day, slot }
  focused.value = start
  event.currentTarget.focus({ preventScroll: true })
  body.value.setPointerCapture(event.pointerId)
  drag.value = { pointer: event.pointerId, start, end: start }
}

function move(event) {
  if (drag.value?.pointer !== event.pointerId) return
  const first = body.value.rows[0].cells[1].getBoundingClientRect()
  const area = body.value.getBoundingClientRect()
  const view = viewport.value.getBoundingClientRect()
  const dayLabel = body.value.rows[0].cells[0].getBoundingClientRect()
  // Clamp to the visible cells when the pointer crosses a sticky label or the scrollport.
  const x = limit(event.clientX, Math.max(first.left, dayLabel.right), Math.min(area.right, view.right) - 0.01)
  const end = cellAt({ left: first.left, top: area.top, width: area.right - first.left, height: area.height }, x, event.clientY)
  if (end.day !== drag.value.end.day || end.slot !== drag.value.end.slot) drag.value.end = end
}

function finish(event) {
  if (drag.value?.pointer !== event.pointerId) return
  move(event)
  emit('update:week', shown.value)
  drag.value = null
}

function cancel(event) {
  if (drag.value?.pointer === event.pointerId) drag.value = null
}

function toggle(day, slot) {
  const cell = { day, slot }
  emit('update:week', paintRectangle(props.week, cell, cell))
}

function keyboard(event, day, slot) {
  switch (event.key) {
    case 'ArrowRight': slot++; break
    case 'ArrowLeft': slot--; break
    case 'ArrowDown': day++; break
    case 'ArrowUp': day--; break
    case 'Home': slot = 0; break
    case 'End': slot = 47; break
    default: return
  }
  event.preventDefault()
  day = limit(day, 0, 6)
  slot = limit(slot, 0, 47)
  focused.value = { day, slot }
  nextTick(() => body.value.rows[day].cells[slot + 1].firstElementChild.focus())
}
</script>

<template>
  <div class="week-editor">
    <div class="grid-tools">
      <div class="legend" aria-label="格子颜色">
        <span><i class="swatch allowed"></i>允许</span>
        <span><i class="swatch blocked"></i>禁止</span>
      </div>
      <div class="bulk">
        <VBtn size="small" variant="text" @click="emit('update:week', Array(7).fill('1'.repeat(48)))">全周允许</VBtn>
        <VBtn size="small" variant="text" @click="emit('update:week', Array(7).fill('0'.repeat(48)))">全周禁止</VBtn>
      </div>
    </div>
    <div ref="viewport" class="grid-scroll">
      <table class="week-table" aria-label="每周播放时段（北京时间，每格半小时）" :aria-describedby="hintId">
        <colgroup><col class="day-col"><col v-for="slot in 48" :key="slot"></colgroup>
        <thead>
          <tr><th scope="col" class="day-label">星期</th>
            <th v-for="hour in 24" :key="hour" colspan="2" scope="colgroup" class="hour">
              {{ String(hour - 1).padStart(2, '0') }}
            </th>
          </tr>
        </thead>
        <tbody ref="body" @pointermove="move" @pointerup="finish" @pointercancel="cancel" @lostpointercapture="cancel">
          <tr v-for="(row, day) in shown" :key="day">
            <th class="day-label" scope="row">{{ weekdays[day] }}</th>
            <td v-for="(bit, slot) in row" :key="slot">
              <button type="button" :class="bit === '1' ? 'allowed' : 'blocked'"
                :tabindex="focused.day === day && focused.slot === slot ? 0 : -1"
                :aria-pressed="bit === '1'" :aria-label="weekdays[day] + ' ' + timeSpan(slot) + ' 允许播放'"
                :title="weekdays[day] + ' ' + timeSpan(slot) + (bit === '1' ? ' 允许' : ' 禁止')"
                @pointerdown.prevent="begin($event, day, slot)" @keydown="keyboard($event, day, slot)"
                @click="$event.detail === 0 && toggle(day, slot)" />
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p :id="hintId" class="grid-hint">每格半小时。点击切换，按住拖动可修改一片时段。滑动顶部刻度可横移。键盘可用方向键移动、空格切换。</p>
  </div>
</template>

<style scoped>
.week-editor { --allow: #40a981; --block: #d36967; min-width: 0; }
.grid-tools, .legend, .legend span, .bulk { display: flex; align-items: center; }
.grid-tools { justify-content: space-between; gap: .4rem; flex-wrap: wrap; margin-bottom: .4rem; }
.legend { gap: .9rem; font-size: .82rem; }
.legend span { gap: .36rem; }
.swatch { width: .84rem; height: .84rem; border-radius: .17rem; display: inline-block; }
.allowed { background-color: var(--allow); }
.blocked {
  background-color: var(--block);
  background-image: repeating-linear-gradient(135deg, transparent 0 5px, rgba(0,0,0,.16) 5px 6.5px);
}
.grid-scroll { width: 100%; overflow-x: auto; overscroll-behavior-x: contain; scroll-padding-inline-start: 3.2rem; }
.week-table { width: 100%; min-width: 53rem; border-collapse: separate; border-spacing: 0; table-layout: fixed; }
.day-col { width: 3.2rem; }
.week-table th, .week-table td { padding: 0; }
.week-table th { font: inherit; }
.week-table thead { touch-action: pan-x pan-y; user-select: none; }
.week-table .hour {
  height: 2.1rem; text-align: left; padding-left: 2px; vertical-align: middle;
  font-size: .72rem; font-variant-numeric: tabular-nums; color: var(--muted);
}
.week-table .day-label {
  position: sticky; left: 0; z-index: 1; background: rgb(var(--v-theme-surface));
  font-size: .78rem; font-weight: 600; text-align: start;
}
.week-table thead .day-label { color: var(--muted); font-weight: 400; }
.week-table td { height: 2rem; padding: 1px; }
.week-table td:nth-child(2n) { padding-left: 2px; }
.week-table button {
  display: block; width: 100%; height: 100%; border: 0; border-radius: 3px;
  touch-action: none; user-select: none; -webkit-touch-callout: none; cursor: crosshair;
}
.week-table button:hover { filter: brightness(.9); }
.week-table button:focus-visible {
  outline: 2px solid rgb(var(--v-theme-on-surface)); outline-offset: -2px; box-shadow: inset 0 0 0 4px white;
}
.grid-hint { margin: .65rem 0 0; color: var(--muted); font-size: .8rem; line-height: 1.6; }
@media (pointer: coarse) {
  .week-table { min-width: 78rem; }
  .week-table td { height: 2.5rem; }
  .week-table .hour { height: 2.5rem; }
}
</style>
