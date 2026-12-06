<script setup>
import { computed, getCurrentInstance, nextTick, ref } from 'vue'
import TimeRangeEditor from './TimeRangeEditor.vue'
import { cellAt, cellSegments, describeRange, paintRectangle, rectangleRange, setTimeRange, timeLabel, weekdays } from './schedule.mjs'

const props = defineProps({ week: { type: Array, required: true }, canUndo: Boolean })
const emit = defineEmits(['update:week', 'undo'])
const hintId = 'emby-schedule-hint-' + getCurrentInstance().uid
const viewport = ref(null)
const body = ref(null)
const editor = ref(null)
const focused = ref({ day: 0, slot: 0 })
const drag = ref(null)
const feedback = ref('')
const inspecting = computed(() => {
  if (!drag.value) return false
  const { start, end } = drag.value
  return start.day === end.day && start.slot === end.slot && cellSegments(props.week[start.day], start.slot).length > 1
})
const shown = computed(() => drag.value && !inspecting.value
  ? paintRectangle(props.week, drag.value.start, drag.value.end)
  : props.week)
const grid = computed(() => shown.value.map(day => Array.from({ length: 48 }, (_, slot) => {
  const segments = cellSegments(day, slot)
  const state = segments.length > 1 ? 'mixed' : segments[0].allowed ? 'allowed' : 'blocked'
  const label = segments.map(({ start, end, allowed }) =>
    timeLabel(start) + '–' + timeLabel(end) + (allowed ? ' 允许' : ' 禁止')).join('，')
  return { segments, state, label }
})))
const limit = (value, low, high) => Math.max(low, Math.min(high, value))
const permission = bit => bit === '1' ? '允许播放' : '禁止播放'
const readout = computed(() => {
  if (!drag.value) return feedback.value
  const { start, end } = drag.value
  if (inspecting.value) {
    return describeRange([start.day], start.slot * 30, (start.slot + 1) * 30) + ' · 微调允许时段'
  }
  const range = rectangleRange(start, end)
  const allowed = grid.value[start.day][start.slot].state === 'allowed'
  return describeRange(range.days, range.start, range.end) + ' · ' + permission(allowed ? '1' : '0')
})

function applyRange({ days, start, end, bit }) {
  const next = setTimeRange(props.week, days, start, end, bit)
  feedback.value = describeRange(days, start, end) + ' · ' + permission(bit)
  emit('update:week', next)
}

function fillWeek(bit) {
  feedback.value = '全周 · ' + permission(bit)
  emit('update:week', setTimeRange(props.week, [0, 1, 2, 3, 4, 5, 6], 0, 1440, bit))
}

function replaceRange({ day, original, start, end }) {
  const withoutOriginal = setTimeRange(props.week, [day], original[0], original[1], '0')
  const next = setTimeRange(withoutOriginal, [day], start, end, '1')
  feedback.value = describeRange([day], start, end) + ' · 允许播放'
  emit('update:week', next)
}

function undo() {
  emit('undo')
  feedback.value = '已撤销上一次时段修改'
}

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
  feedback.value = readout.value
  if (inspecting.value) {
    const { day, slot } = drag.value.start
    editor.value.openCell(day, slot)
  } else {
    emit('update:week', shown.value)
  }
  drag.value = null
}

function cancel(event) {
  if (drag.value?.pointer !== event.pointerId) return
  drag.value = null
  feedback.value = '已取消拖选'
}

function toggle(day, slot) {
  const state = grid.value[day][slot].state
  if (state === 'mixed') editor.value.openCell(day, slot)
  else applyRange({ days: [day], start: slot * 30, end: (slot + 1) * 30, bit: state === 'allowed' ? '0' : '1' })
}

function keyboard(event, day, slot) {
  if (event.key === 'Escape' && drag.value) {
    event.preventDefault()
    event.stopPropagation()
    const pointerId = drag.value.pointer
    cancel({ pointerId })
    if (body.value.hasPointerCapture(pointerId)) body.value.releasePointerCapture(pointerId)
    return
  }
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
    <TimeRangeEditor ref="editor" :week="week" @apply="applyRange" @replace="replaceRange" />
    <div class="grid-tools">
      <div class="legend" aria-label="格子颜色">
        <span><i class="swatch allowed"></i>允许</span>
        <span><i class="swatch blocked"></i>禁止</span>
      </div>
      <div class="bulk">
        <VBtn size="small" variant="text" @click="fillWeek('1')">全周允许</VBtn>
        <VBtn size="small" variant="text" @click="fillWeek('0')">全周禁止</VBtn>
        <VBtn size="small" variant="text" prepend-icon="mdi-undo" :disabled="!canUndo" @click="undo">撤销</VBtn>
      </div>
    </div>
    <p class="readout" role="status" aria-atomic="true">{{ readout || '按半小时拖选，点击双色格可微调到分钟。' }}</p>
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
          <tr v-for="(row, day) in grid" :key="day">
            <th class="day-label" scope="row">{{ weekdays[day] }}</th>
            <td v-for="(cell, slot) in row" :key="slot">
              <button type="button" :class="cell.state"
                :tabindex="focused.day === day && focused.slot === slot ? 0 : -1"
                :aria-pressed="cell.state === 'mixed' ? 'mixed' : cell.state === 'allowed'"
                :aria-label="weekdays[day] + ' ' + cell.label + (cell.state === 'mixed' ? '，微调允许时段' : '，切换播放权限')"
                :title="weekdays[day] + ' ' + cell.label"
                @pointerdown.prevent="begin($event, day, slot)" @keydown="keyboard($event, day, slot)"
                @click="$event.detail === 0 && toggle(day, slot)">
                <template v-if="cell.state === 'mixed'">
                  <span v-for="part in cell.segments" :key="part.start" aria-hidden="true"
                    :class="part.allowed ? 'allowed' : 'blocked'" :style="{ flexGrow: part.end - part.start }" />
                </template>
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p :id="hintId" class="grid-hint">滑动顶部刻度可横移。方向键移动，空格切换，Esc 取消拖选。</p>
  </div>
</template>

<style scoped>
.week-editor { --allow: #40a981; --block: #d36967; min-width: 0; }
.grid-tools, .legend, .legend span, .bulk { display: flex; align-items: center; }
.grid-tools { justify-content: space-between; gap: .4rem; flex-wrap: wrap; margin: .6rem 0 .2rem; }
.bulk { flex-wrap: wrap; }
.readout {
  font-size: .82rem; min-height: 1.4rem; font-variant-numeric: tabular-nums;
  white-space: nowrap; overflow-x: auto; scrollbar-width: none;
}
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
.week-table td:nth-child(12n + 14), .week-table .hour:nth-child(6n + 8) { border-inline-start: 2px solid var(--line); }
.week-table button {
  display: block; width: 100%; height: 100%; border: 0; border-radius: 3px;
  touch-action: none; user-select: none; -webkit-touch-callout: none; cursor: crosshair;
}
.week-table button:hover { filter: brightness(.9); }
.week-table button.mixed { display: flex; overflow: hidden; }
.mixed span { flex-basis: 0; pointer-events: none; }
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
