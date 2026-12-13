import assert from 'node:assert/strict'
import test from 'node:test'
import { ruleError, ruleValue } from '../../../plugins.v3/embywatchonce/src/configRules.mjs'

const defaults = { completion_mode: 'watched', progress_percent: 90, required_plays: 2, delay_minutes: 0 }
const account = '客厅|abc'
const model = overrides => ({ ...defaults, account_rules: { [account]: overrides } })

test('existing settings are inherited field by field and library selections stay per account', () => {
  const draft = model({ delay_minutes: 3, libraries: ['25'] })
  assert.equal(ruleValue(draft, account, 'required_plays'), 2)
  assert.equal(ruleValue(draft, account, 'delay_minutes'), 3)
  assert.deepEqual(ruleValue(draft, account, 'libraries'), ['25'])
  assert.deepEqual(ruleValue(draft, '书房|abc', 'libraries'), [])
})

test('selected accounts need nonempty, finite play counts and delays', () => {
  for (const required_plays of ['', ' ', 0, 1.7, '1e2', false, 'Infinity']) {
    assert.ok(ruleError(model({ required_plays }), account, 'required_plays'))
  }
  for (const delay_minutes of ['', ' ', -1, 1e308, 'Infinity']) {
    assert.ok(ruleError(model({ delay_minutes }), account, 'delay_minutes'))
  }
  assert.equal(ruleError(model({ delay_minutes: 0 }), account, 'delay_minutes'), '')
  assert.equal(ruleError(model({ required_plays: '2.0' }), account, 'required_plays'), '')
})

test('progress must be 1–100 only when the matching rule uses a progress threshold', () => {
  for (const progress_percent of ['', 0, 100.01]) {
    assert.ok(ruleError(model({ completion_mode: 'progress', progress_percent }), account, 'progress_percent'))
    assert.equal(ruleError(model({ completion_mode: 'watched', progress_percent }), account, 'progress_percent'), '')
  }
  assert.equal(ruleError(model({ completion_mode: 'progress', progress_percent: '75.5' }), account, 'progress_percent'), '')
})
