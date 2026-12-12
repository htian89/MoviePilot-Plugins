import assert from 'node:assert/strict'
import test from 'node:test'
import { get, init } from '../../../plugins.v3/downloadercategorymanager/dist/assets/remoteEntry.js'

test('MoviePilot can import both installed category manager entry points', async t => {
  globalThis.document = { createElement: () => ({}), head: { appendChild() {} } }
  t.after(() => {
    delete globalThis.document
    delete globalThis.__federation_shared__
  })
  init({ vue: { '3.5.44': { get: async () => () => ({}) } } })
  for (const entry of ['./Page', './Config']) {
    const factory = await get(entry)
    assert.equal(typeof factory().setup, 'function', entry)
  }
})
