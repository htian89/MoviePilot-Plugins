import test from 'node:test'
import assert from 'node:assert/strict'
import { MASK, newTask, readConfig, configPayload, configIssue, groupRows, rowState, canPublish, numbered, byteSize } from '../src/organizer.mjs'

const task = {...newTask(), name:'讲座', source:'/in', target:'/out'}
test('task round trip keeps options and normalizes extension input', () => {
  const original = {tasks:[{...task, extensions:['.dat','.mkv'], art_locked:true}], ai_key:MASK, ai_url:'https://art.example/v1', ai_model:'m'}
  const draft = readConfig(original)
  draft.tasks[0].extensions = 'DAT, .MKV，dat'
  assert.deepEqual(configPayload(draft), original)
  assert.notEqual(newTask().id, newTask().id)
  assert.throws(() => readConfig({tasks:'bad'}))
})
test('changing the provider cannot reuse a saved credential silently', () => {
  const config = {tasks:[task], ai_url:'https://new.example/v1',ai_key:MASK}
  assert.equal(configIssue(config, 'https://old.example/v1').field,'ai_key')
  assert.equal(configIssue({...config,ai_key:''}, 'https://old.example/v1'),null)
})
test('groups seasons without mixing similarly named shows, supports four-digit episodes', () => {
  const rows = [{show:'A',season:2,episode:1000,status:'ready'}, {show:'A',season:1,episode:7,status:'review'}, {show:'B',season:2,status:'existing'}]
  const groups = groupRows(rows)
  assert.equal(groups.length,2)
  assert.deepEqual(groups[0].seasons.map(s=>s.number),[1,2])
  assert.equal(numbered(rows[0]),'S02E1000')
  assert.equal(rowState(rows[1]).label,'待确认')
  assert.equal(canPublish(rows[0]),true)
  assert.equal(canPublish(rows[1]),false)
  assert.equal(byteSize(1536),'1.5 KiB')
})
test('only reviewed ready and published rows can enter execution; unnumbered rows have a neutral label', () => {
  assert.equal(canPublish({status:'existing'}), true)
  assert.equal(canPublish({status:'skipped'}), false)
  assert.equal(numbered({season:0,episode:0}),'待分配')
  assert.equal(numbered({season:0,episode:5}),'S00E05')
})
test('config rejects overlapping output paths before submitting to the host', () => {
  const changed = {...task,id:'2',source:'/other',target:'/in/unit'}
  assert.equal(configIssue({tasks:[task,changed]},'').id, '2')
  assert.equal(configIssue({tasks:[{...task,target:'/in/../'}]},'').field, 'target')
  assert.equal(configIssue({tasks:[{...task,target:'/inextra'}]},''), null)
})
