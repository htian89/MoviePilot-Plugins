import assert from 'node:assert/strict'
import test from 'node:test'
import * as schedule from '../../../plugins.v3/embyaccessschedule/src/schedule.mjs'

const home = { server: '家用', server_id: 's1', user_id: 'u1', name: '孩子' }
const remote = { ...home, server: '另一台', server_id: 's2' }
const open = '1'.repeat(48)
const closed = '0'.repeat(48)
const openWeek = Array(7).fill(open)

test('new accounts start with all 336 slots allowed, with independent drafts', () => {
  const a = schedule.newRule(home)
  const b = schedule.newRule(remote)
  assert.deepEqual(a, { ...home, week: openWeek })
  a.week[0] = closed
  assert.deepEqual(b.week, openWeek)
})

test('server and user IDs distinguish accounts even with identical names', () => {
  assert.notEqual(schedule.accountKey(home), schedule.accountKey(remote))
  assert.notEqual(schedule.accountKey(home), schedule.accountKey({ ...home, user_id: 'u2' }))
  assert.equal(schedule.accountKey(home), schedule.accountKey({ ...home, name: '新名字' }))
})

test('a fast reverse diagonal drag paints the whole rectangle with the inverse starting color', () => {
  const week = [...openWeek]
  week[5] = '1'.repeat(37) + '0' + '1'.repeat(10)
  const result = schedule.paintRectangle(week, { day: 6, slot: 39 }, { day: 4, slot: 20 })
  const painted = '1'.repeat(20) + '0'.repeat(20) + '1'.repeat(8)
  assert.deepEqual(result.slice(4), [painted, painted, painted])
  assert.deepEqual(result.slice(0, 4), Array(4).fill(open))
  assert.equal(week[6], open)
})

test('a shrinking drag restores cells beyond the new rectangle to their original states', () => {
  const week = [...openWeek]
  week[0] = '01' + '0'.repeat(46)
  const anchor = { day: 0, slot: 0 }
  const large = schedule.paintRectangle(week, anchor, { day: 5, slot: 9 })
  assert.equal(large[0].slice(0, 10), '1111111111')
  const small = schedule.paintRectangle(week, anchor, { day: 0, slot: 2 })
  assert.deepEqual(small, ['111' + '0'.repeat(45), ...openWeek.slice(1)])
})

test('pointer mapping handles half-hour boundaries and clamps outside the visible grid', () => {
  const geometry = { left: 80, top: 30, width: 960, height: 210 }
  assert.deepEqual(schedule.cellAt(geometry, 99.99, 59.99), { day: 0, slot: 0 })
  assert.deepEqual(schedule.cellAt(geometry, 100, 60), { day: 1, slot: 1 })
  assert.deepEqual(schedule.cellAt(geometry, -1000, 5000), { day: 6, slot: 0 })
  assert.deepEqual(schedule.cellAt(geometry, 5000, -1000), { day: 0, slot: 47 })
})

test('Sunday 10:00 through 20:00 includes 19:30 and excludes 20:00', () => {
  const week = Array(7).fill(closed)
  const saved = schedule.paintRectangle(week, { day: 6, slot: 20 }, { day: 6, slot: 39 })
  assert.deepEqual(saved, [...Array(6).fill(closed), '0'.repeat(20) + '1'.repeat(20) + '0'.repeat(8)])
  assert.equal(schedule.timeLabel(47), '23:30')
  assert.equal(schedule.timeLabel(48), '24:00')
})

test('exact editing affects only the selected weekdays and excludes the ending half-hour', () => {
  const week = Array(7).fill(closed)
  const result = schedule.setTimeRange(week, [6, 1], 20, 40, '1')
  const sunday = closed.slice(0, 20) + '1'.repeat(20) + closed.slice(40)
  assert.deepEqual(result, [closed, sunday, closed, closed, closed, closed, sunday])
  assert.deepEqual(week, Array(7).fill(closed))
  const late = schedule.setTimeRange(result, [0, 6], 47, 48, '1')
  assert.equal(late[6], sunday.slice(0, 47) + '1')
  assert.deepEqual(schedule.setTimeRange(late, [0, 6], 47, 48, '0'), result)
})

test('range feedback uses calendar order and spells out disjoint weekdays and midnight', () => {
  assert.equal(schedule.describeRange([6], 20, 40), '周日 10:00–20:00')
  assert.equal(schedule.describeRange([6, 5, 4], 47, 48), '周五至周日 23:30–24:00')
  assert.equal(schedule.describeRange([6, 1], 0, 1), '周二、周日 00:00–00:30')
})

test('loaded configurations save independent weeks and only the editable fields', () => {
  const config = { enabled: true, accounts: [home, remote], form_error: '',
    rules: [{ ...home, week: openWeek }, { ...remote, week: Array(7).fill(closed) }] }
  const draft = schedule.configPayload(config)
  draft.rules[0].week[0] = closed
  assert.equal(config.rules[0].week[0], open)
  assert.deepEqual(Object.keys(draft), ['enabled', 'rules'])
  assert.deepEqual(draft.rules[1], { ...remote, week: Array(7).fill(closed) })
})

test('malformed config and duplicate targets cannot be saved as new or partially valid schedules', () => {
  for (const config of [{}, { enabled: 'false', rules: [] }, { enabled: false, rules: [{}] },
    { enabled: false, rules: [{ ...home, week: openWeek.slice(1) }] },
    { enabled: true, rules: [{ ...home, week: ['x'.repeat(48), ...openWeek.slice(1)] }] },
    { enabled: true, rules: [{ ...home, week: openWeek }, { ...home, week: openWeek }] }]) {
    assert.throws(() => schedule.configPayload(config), /配置|时段|重复|账号/)
  }
})

test('status loads show the server error beside rows produced by the last valid schedule', () => {
  const rows = [{ server: '家用', name: '孩子', state: '允许播放', next_change: '周日 20:00' }]
  const error = '时段无效，已沿用上次配置。'
  assert.deepEqual(schedule.statusResult({ data: { rows, error } }), { rows, error })
  assert.deepEqual(schedule.statusResult({ rows }), { rows, error: '' })
  assert.throws(() => schedule.statusResult({ success: false, data: {} }), /读取失败/)
  assert.throws(() => schedule.statusResult({ error: '连接中断' }), /连接中断/)
})

test('two MoviePilot connections to the same account can be selected by connection name until either is managed', () => {
  const alias = { ...home, server: '备用连接' }
  const choices = schedule.accountOptions([home, alias, remote], [])
  assert.deepEqual(choices.map(choice => choice.value.server), ['家用', '备用连接', '另一台'])
  assert.deepEqual(schedule.accountOptions([home, alias, remote], [{ ...alias, week: openWeek }]).map(choice => choice.value.server), ['另一台'])
})
