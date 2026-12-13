import assert from 'node:assert/strict'
import test from 'node:test'
import { accountKey, accountOptions, filterRecords, readRecords, readReplayResult } from '../../../plugins.v3/embywatchonce/src/history.mjs'

const episode = { record_id: 'episode', server: '客厅', account: '小明', tag: 'MP-WatchOnce-a-1', title: '星河 S01E02 重逢', item_id: '7091' }
const changedName = { ...episode, record_id: 'movie', title: '星河：电影', account: '旧名字' }
const sameName = { ...episode, record_id: 'other-account', tag: 'MP-WatchOnce-b' }
const otherServer = { ...episode, record_id: 'other-server', server: '书房' }
const rows = [episode, changedName, otherServer, sameName]

test('account identity survives rename and strictly separates servers and tag user IDs', () => {
  const options = accountOptions(rows)
  assert.equal(options.length, 3)
  assert.deepEqual(options.map(option => option.title), ['客厅 / 小明 · a-1', '书房 / 小明', '客厅 / 小明 · b'])
  assert.equal(accountKey(changedName), accountKey(episode))
  assert.deepEqual(filterRecords(rows, accountKey(episode), ''), [episode, changedName])
})

test('title and episode terms apply to only the selected account', () => {
  assert.deepEqual(filterRecords(rows, accountKey(episode), '  s01e02  星河  '), [episode])
  assert.deepEqual(filterRecords(rows, accountKey(sameName), '重逢'), [sameName])
  assert.deepEqual(filterRecords(rows, '', '星河'), rows)
  assert.deepEqual(filterRecords(rows, accountKey(otherServer), '电影'), [])
  assert.deepEqual(filterRecords(rows, accountKey(otherServer), '7091 书房 星河'), [otherServer])
  assert.deepEqual(filterRecords(rows, '', '旧名字'), [changedName])
})

test('invalid history or ambiguous IDs cannot become selectable records', () => {
  assert.equal(readRecords({ success: true, data: rows }), rows)
  assert.throws(() => readRecords({ success: false, message: '读取失败' }), /读取失败/)
  assert.throws(() => readRecords({ success: true, data: [episode, episode] }))
})

test('a partial reply can identify precisely which original records to retry', () => {
  const submitted = [episode, sameName]
  const failure = { record_id: sameName.record_id, message: '服务器未启用' }
  const result = readReplayResult({ success: true, data: { succeeded: [episode.record_id], failed: [failure] } }, submitted)
  assert.deepEqual([...result.succeeded], [episode.record_id])
  assert.deepEqual(result.failed, [{ row: sameName, message: failure.message }])
})

test('missing, duplicated, contradictory and unrelated replay results require refresh', () => {
  const failure = { record_id: episode.record_id, message: '失败' }
  for (const data of [
    { succeeded: [], failed: [] },
    { succeeded: [episode.record_id, episode.record_id], failed: [] },
    { succeeded: [episode.record_id], failed: [failure] },
    { succeeded: [episode.record_id, 'unrelated'], failed: [] },
  ]) {
    assert.throws(() => readReplayResult({ success: true, data }, [episode, sameName]))
  }
})
