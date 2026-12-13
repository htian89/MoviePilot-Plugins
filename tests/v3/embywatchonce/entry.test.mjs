import assert from 'node:assert/strict'
import { access } from 'node:fs/promises'
import test from 'node:test'
import { get, init } from '../../../plugins.v3/embywatchonce/dist/assets/remoteEntry.js'

test('MoviePilot can load the distributed Config, Page and their styles', async t => {
  const styles = []
  globalThis.document = {
    createElement: () => ({}),
    head: { appendChild: link => styles.push(link) },
  }
  t.after(() => {
    delete globalThis.document
    delete globalThis.__federation_shared__
  })
  init({ vue: { '3.5.44': { get: async () => () => ({}) } } })
  for (const entry of ['./Config', './Page']) {
    const factory = await get(entry)
    assert.equal(typeof factory().setup, 'function', entry)
  }
  assert.equal(styles.length, 2)
  for (const link of styles) {
    assert.equal(link.rel, 'stylesheet')
    await access(new URL(link.href))
  }
})
