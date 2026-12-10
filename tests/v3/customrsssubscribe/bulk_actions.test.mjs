import assert from 'node:assert/strict'
import { test } from 'node:test'
import * as bulk from '../../../plugins.v3/customrsssubscribe/src/bulkActions.mjs'

function history(id, extra = {}) {
  return { id, title: `节目 ${id}`, favorite_id: null, downloader: '主下载器', torrent_hash: 'a'.repeat(40),
    task_generation: 3, needs_task_preview: 0, task_identity_unconfirmed: 0, ...extra }
}
function plan(items, action, mode = 'record', view = 'history') {
  return bulk.buildBulkPlan(items, view, action, mode)
}
async function execute(entries, action, api, { mode = 'record', view = 'history', stopped = () => false } = {}) {
  const results = []
  await bulk.runBulkAction({ api, pluginId: 'RSS', view, action, mode, entries, stopped, onResult: row => results.push(row) })
  return results
}

test('selected record deletion pins each generation and never uses the old route on failure', async () => {
  const entries = plan([history(4), history(5, { task_generation: null }), history(6)], 'delete')
  const requests = []
  const api = { async delete(path) {
    const url = new URL(path, 'https://example.invalid')
    requests.push([url.pathname, Object.fromEntries(url.searchParams)])
    if (requests.length === 1) throw { response: { status: 404, data: { detail: 'https://tracker.invalid/private?pass=LEAK' } } }
    return { data: { success: true, deleted: 1 } }
  } }
  const results = await execute(entries, 'delete', api)
  assert.deepEqual(requests, [
    ['/plugin/RSS/history/4/selected', { mode: 'record', generation: '3' }],
    ['/plugin/RSS/history/6/selected', { mode: 'record', generation: '3' }],
  ])
  assert.deepEqual(results.map(r => r.status), ['failed', 'skipped', 'success'])
  assert.doesNotMatch(JSON.stringify(results), /LEAK/)
})

test('legacy task confirmations belong to one row, generation and individually reviewed preview', async () => {
  const entries = plan([1, 2, 3, 4, 5].map(id => history(id, { needs_task_preview: 1 })), 'delete', 'task_files')
  const reads = [], deletes = []
  const api = {
    async get(path, { params }) {
      reads.push([path, params]); const id = path.split('/').at(-2)
      return { status: id === '3' ? 'missing' : 'present', name: '节目', added_at: 23, save_path: '/downloads', confirmation: `proof-${id}` }
    },
    async delete(path) { deletes.push(path); return { success: true, deleted: 1, task_status: 'removed' } },
  }
  for (const entry of entries) Object.assign(entry, await bulk.readTaskPreview(api, 'RSS', entry.item, 'task_files'))
  assert.deepEqual(reads, [1, 2, 3, 4, 5].map(id => [`plugin/RSS/history/${id}/task`, { generation: 3 }]))
  entries[0].reviewed = true
  entries[3].reviewed = true
  entries[3].preview = entries[0].preview
  entries[4].reviewed = true
  entries[4].item.task_generation++
  const results = await execute(entries, 'delete', api, { mode: 'task_files' })
  assert.deepEqual(results.map(r => r.status), ['success', 'skipped', 'skipped', 'skipped', 'skipped'])
  assert.equal(deletes.length, 1)
  const url = new URL(deletes[0], 'https://example.invalid')
  assert.equal(url.pathname, '/plugin/RSS/history/1/selected')
  assert.deepEqual(Object.fromEntries(url.searchParams), { mode: 'task_files', generation: '3', confirmation: 'proof-1' })
})

test('ambiguous task identity and invalid preview cannot dispatch a task or file deletion', async () => {
  const entries = plan([history(1, { task_identity_unconfirmed: true }), history(2, { task_removed_at: 'today' }),
    history(3, { torrent_hash: 'partial' }), history(4, { downloader: '' }), history(5, { needs_task_preview: 1 })], 'delete', 'task')
  const api = { async get() { return { status: 'present', name: 'https://tracker/?key=LEAK', save_path: '/tmp', added_at: 1, confirmation: 'x' } } }
  Object.assign(entries[4], await bulk.readTaskPreview(api, 'RSS', entries[4].item, 'task'))
  const results = await execute(entries, 'delete', api, { mode: 'task' })
  assert.ok(results.every(row => row.status === 'skipped' && row.message))
  assert.doesNotMatch(JSON.stringify(results), /LEAK/)
})

test('history favorite operations use live membership when another window changed the selection', async () => {
  // Row 1 was removed from favorites. Row 2 was bookmarked after selection.
  const items = [history(1, { favorite_id: 12 }), history(2)]
  const favorites = new Map([[2, 25]])
  const api = {
    async put(path) {
      const id = Number(/^plugin\/RSS\/history\/(\d+)\/favorite$/.exec(path)[1])
      if (!favorites.has(id)) favorites.set(id, 22)
      return { success: true, favorite_id: favorites.get(id) }
    },
    async delete(path) {
      const id = Number(/^plugin\/RSS\/history\/(\d+)\/favorite\?generation=3$/.exec(path)[1])
      return { data: { success: true, deleted: Number(favorites.delete(id)) } }
    },
  }
  assert.deepEqual((await execute(plan(items, 'save'), 'save', api)).map(r => r.status), ['success', 'success'])
  assert.deepEqual([...favorites.keys()].sort(), [1, 2])
  favorites.delete(1)
  assert.deepEqual((await execute(plan(items, 'remove'), 'remove', api)).map(r => r.status), ['satisfied', 'success'])
  assert.equal(favorites.size, 0)

  const removed = await execute(plan([history(3)], 'remove', 'record', 'favorites'), 'remove', {
    async delete(path) { assert.equal(path, 'plugin/RSS/favorites/3'); return { success: true } },
  }, { view: 'favorites' })
  assert.equal(removed[0].status, 'success')
})

test('bulk redownload skips unverifiable hashes, records uncertain results, and stops dispatch after cancellation', async () => {
  const items = [history(1, { torrent_hash: '' }), history(2), history(3), history(4)]
  const paths = []
  const api = { async post(path) {
    paths.push(path)
    if (paths.length === 1) throw { response: { data: { detail: 'Authorization: Bearer LEAK' } } }
    return { success: true, reused: true }
  } }
  const results = await execute(plan(items, 'redownload', 'record', 'favorites'), 'redownload', api,
    { view: 'favorites', stopped: () => paths.length >= 2 })
  assert.deepEqual(paths, ['plugin/RSS/favorites/2/redownload', 'plugin/RSS/favorites/3/redownload'])
  assert.deepEqual(results.map(r => r.status), ['skipped', 'failed', 'success', 'skipped'])
  assert.match(results[2].message, /复用/)
  assert.doesNotMatch(JSON.stringify(results), /LEAK/)
})

test('the running item follows the pending request and excludes skipped rows', async () => {
  const items = [history(6), history(1, {task_generation: null}), history(4)]
  const entries = plan(items, 'delete')
  const events = []
  let releaseFirst
  const gate = new Promise(resolve => { releaseFirst = resolve })
  const work = bulk.runBulkAction({
    api: { async delete() { await gate; return { success: true, deleted: 1 } } },
    pluginId: 'RSS', view: 'history', action: 'delete', mode: 'record', entries, stopped: () => false,
    onStart: item => events.push(['start', item.id, item.title]),
    onResult: row => events.push(['end', row.id, row.status]),
  })
  try { assert.deepEqual(events, [['start', 6, '节目 6']]) }
  finally { releaseFirst(); await work }
  assert.deepEqual(events, [
    ['start', 6, '节目 6'], ['end', 6, 'success'], ['end', 1, 'skipped'],
    ['start', 4, '节目 4'], ['end', 4, 'success'],
  ])
})
