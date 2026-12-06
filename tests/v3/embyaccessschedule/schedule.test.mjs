import assert from 'node:assert/strict'
import test from 'node:test'
import * as schedule from '../../../plugins.v3/embyaccessschedule/src/schedule.mjs'

const sampleAccount = { server: '示例服务器 A', server_id: 's1', user_id: 'u1', name: '测试用户' }
const remote = { ...sampleAccount, server: '示例服务器 B', server_id: 's2' }
const open = '1'.repeat(48)
const closed = '0'.repeat(48)
const openWeek = Array.from({ length: 7 }, () => [[0, 1440]])
const emptyWeek = () => Array.from({ length: 7 }, () => [])

test('new accounts start fully allowed with independent intervals for each account and day', () => {
  const a = schedule.newRule(sampleAccount)
  const b = schedule.newRule(remote)
  assert.deepEqual(a, { ...sampleAccount, week: openWeek })
  a.week[0][0][1] = 600
  assert.deepEqual(a.week[1], [[0, 1440]])
  assert.deepEqual(b.week, openWeek)
})

test('server and user IDs distinguish accounts even with identical names', () => {
  assert.notEqual(schedule.accountKey(sampleAccount), schedule.accountKey(remote))
  assert.notEqual(schedule.accountKey(sampleAccount), schedule.accountKey({ ...sampleAccount, user_id: 'u2' }))
  assert.equal(schedule.accountKey(sampleAccount), schedule.accountKey({ ...sampleAccount, name: '新名字' }))
})

test('a fast reverse diagonal drag paints the whole rectangle with the inverse starting color', () => {
  const week = [...openWeek]
  week[5] = [[0, 1115], [1132, 1440]]
  const start = { day: 6, slot: 40 }
  const end = { day: 4, slot: 35 }
  assert.deepEqual(schedule.rectangleRange(start, end), { days: [4, 5, 6], start: 1050, end: 1230 })
  const result = schedule.paintRectangle(week, start, end)
  const painted = [[0, 1050], [1230, 1440]]
  assert.deepEqual(result.slice(4), [painted, painted, painted])
  assert.deepEqual(result.slice(0, 4), openWeek.slice(0, 4))
  assert.deepEqual(week[5], [[0, 1115], [1132, 1440]])
})

test('a shrinking drag from a mixed cell restores exact intervals beyond the new rectangle', () => {
  const week = emptyWeek()
  week[0] = [[0, 2], [17, 34], [102, 105]]
  week[1] = [[32, 33]]
  const anchor = { day: 0, slot: 0 }
  const large = schedule.paintRectangle(week, anchor, { day: 1, slot: 9 })
  assert.deepEqual(large.slice(0, 2), [[[0, 300]], [[0, 300]]])
  const small = schedule.paintRectangle(week, anchor, { day: 0, slot: 2 })
  assert.deepEqual(small.slice(0, 2), [[[0, 90], [102, 105]], [[32, 33]]])
  assert.deepEqual(week[0], [[0, 2], [17, 34], [102, 105]])
})

test('pointer mapping handles half-hour boundaries and clamps outside the visible grid', () => {
  const geometry = { left: 80, top: 30, width: 960, height: 210 }
  assert.deepEqual(schedule.cellAt(geometry, 99.99, 59.99), { day: 0, slot: 0 })
  assert.deepEqual(schedule.cellAt(geometry, 100, 60), { day: 1, slot: 1 })
  assert.deepEqual(schedule.cellAt(geometry, -1000, 5000), { day: 6, slot: 0 })
  assert.deepEqual(schedule.cellAt(geometry, 5000, -1000), { day: 0, slot: 47 })
})

test('the last grid cell ends at midnight and a one-minute edit can split it', () => {
  const week = schedule.paintRectangle(emptyWeek(), { day: 6, slot: 47 }, { day: 6, slot: 47 })
  assert.deepEqual(week, [[], [], [], [], [], [], [[1410, 1440]]])
  const cut = schedule.setTimeRange(week, [6], 1438, 1439, '0')
  assert.deepEqual(cut[6], [[1410, 1438], [1439, 1440]])
  assert.equal(schedule.timeLabel(1439), '23:59')
  assert.equal(schedule.timeLabel(1440), '24:00')
})

test('exact editing joins adjacent periods and removes minutes across multiple periods on selected days', () => {
  const week = emptyWeek()
  week[1] = [[605, 617], [622, 630], [641, 645]]
  week[6] = [[612, 615], [628, 634]]
  const allowed = schedule.setTimeRange(week, [6, 1], 617, 622, '1')
  assert.deepEqual(allowed, [[], [[605, 630], [641, 645]], [], [], [], [], [[612, 615], [617, 622], [628, 634]]])
  const denied = schedule.setTimeRange(allowed, [6], 614, 630, '0')
  assert.deepEqual(denied[6], [[612, 614], [630, 634]])
  denied[1][0][0] = 608
  assert.deepEqual(allowed[1], [[605, 630], [641, 645]])
  assert.deepEqual(allowed[6], [[612, 615], [617, 622], [628, 634]])
  assert.deepEqual(week[1], [[605, 617], [622, 630], [641, 645]])
})

test('mixed grid cells show each allowed and blocked piece at the exact minute boundaries', () => {
  const day = [[595, 602], [606, 608], [625, 630], [660, 700]]
  assert.deepEqual(schedule.cellSegments(day, 20), [
    { start: 600, end: 602, allowed: true },
    { start: 602, end: 606, allowed: false },
    { start: 606, end: 608, allowed: true },
    { start: 608, end: 625, allowed: false },
    { start: 625, end: 630, allowed: true },
  ])
  assert.deepEqual(schedule.cellSegments(day, 21), [{ start: 630, end: 660, allowed: false }])
  assert.deepEqual(schedule.cellSegments(day, 22), [{ start: 660, end: 690, allowed: true }])
  assert.deepEqual(schedule.cellSegments([[1439, 1440]], 47), [
    { start: 1410, end: 1439, allowed: false }, { start: 1439, end: 1440, allowed: true },
  ])
})

test('range feedback uses calendar order and spells out disjoint weekdays and minutes', () => {
  assert.equal(schedule.describeRange([3], 493, 536), '周四 08:13–08:56')
  assert.equal(schedule.describeRange([6, 5, 4], 1439, 1440), '周五至周日 23:59–24:00')
  assert.equal(schedule.describeRange([6, 1], 0, 1), '周二、周日 00:00–00:01')
})

test('legacy half-hours round-trip as exact minute intervals in editable fields', () => {
  const legacy = [open, closed, '1101' + '0'.repeat(43) + '1', closed, closed, closed, closed]
  const config = { enabled: true, accounts: [sampleAccount], form_error: '', rules: [{ ...sampleAccount, week: legacy }] }
  const draft = schedule.configPayload(config)
  assert.deepEqual(draft, { enabled: true, rules: [{ ...sampleAccount, week: [
    [[0, 1440]], [], [[0, 60], [90, 120], [1410, 1440]], [], [], [], [],
  ] }] })
  assert.deepEqual(schedule.configPayload(draft), draft)
  assert.equal(config.rules[0].week[0], open)
})

test('a minute draft merges out-of-order, adjacent and overlapping intervals without changing the source', () => {
  const day = [[710, 799], [602, 617], [701, 710], [702, 706], [604, 623]]
  const config = { enabled: true, rules: [{ ...sampleAccount, week: [day, ...emptyWeek().slice(1)] }] }
  const draft = schedule.configPayload(config)
  assert.deepEqual(draft.rules[0].week[0], [[602, 623], [701, 799]])
  draft.rules[0].week[0][0][0] = 600
  assert.deepEqual(config.rules[0].week[0], [[710, 799], [602, 617], [701, 710], [702, 706], [604, 623]])
})

test('malformed config and duplicate targets cannot be saved as new or partially valid schedules', () => {
  for (const config of [{}, { enabled: 'false', rules: [] }, { enabled: false, rules: [{}] },
    { enabled: false, rules: [{ ...sampleAccount, week: openWeek.slice(1) }] },
    { enabled: true, rules: [{ ...sampleAccount, week: ['x'.repeat(48), ...Array(6).fill(open)] }] },
    { enabled: true, rules: [{ ...sampleAccount, week: [open, ...openWeek.slice(1)] }] },
    { enabled: true, rules: [{ ...sampleAccount, week: [[], ...Array(6).fill(closed)] }] },
    { enabled: true, rules: [{ ...sampleAccount, week: openWeek }, { ...sampleAccount, week: openWeek }] }]) {
    assert.throws(() => schedule.configPayload(config), /配置|时段|重复|账号/)
  }
})

test('malformed minute intervals are rejected without rounding or dropping invalid entries', () => {
  for (const interval of [[-1, 5], [0, 1441], [30, 30], [31, 30], [1.5, 8], [0, 9.2], ['2', 5],
    [true, 5], [null, 10], [0, 3, 10], [4], {}, '08:00', null]) {
    const week = [[[0, 5], interval], ...emptyWeek().slice(1)]
    assert.throws(() => schedule.configPayload({ enabled: true, rules: [{ ...sampleAccount, week }] }), /时段/)
  }
})

test('invalid edits are rejected before changing an existing schedule', () => {
  for (const [days, start, end, bit] of [[[0], -1, 5, '1'], [[6], 0, 1441, '0'],
    [[2], 12, 12, '0'], [[2], 12.5, 20, '1'], [[0], '3', 10, '0'], [[7], 0, 1, '1'], [[3], 0, 1, 'x']]) {
    assert.throws(() => schedule.setTimeRange(openWeek, days, start, end, bit))
  }
})

test('status loads show the server error beside rows produced by the last valid schedule', () => {
  const rows = [{ server: '示例服务器 A', name: '测试用户', state: '允许播放', next_change: '周四 14:30' }]
  const error = '时段无效，已沿用上次配置。'
  assert.deepEqual(schedule.statusResult({ data: { rows, error } }), { rows, error })
  assert.deepEqual(schedule.statusResult({ rows }), { rows, error: '' })
  assert.throws(() => schedule.statusResult({ success: false, data: {} }), /读取失败/)
  assert.throws(() => schedule.statusResult({ error: '连接中断' }), /连接中断/)
})

test('two MoviePilot connections to the same account can be selected by connection name until either is managed', () => {
  const alias = { ...sampleAccount, server: '备用连接' }
  const choices = schedule.accountOptions([sampleAccount, alias, remote], [])
  assert.deepEqual(choices.map(choice => choice.value.server), ['示例服务器 A', '备用连接', '示例服务器 B'])
  assert.deepEqual(schedule.accountOptions([sampleAccount, alias, remote], [{ ...alias, week: openWeek }]).map(choice => choice.value.server), ['示例服务器 B'])
})
