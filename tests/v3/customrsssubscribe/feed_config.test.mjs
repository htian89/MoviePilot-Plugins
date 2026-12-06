import assert from 'node:assert/strict'
import test from 'node:test'
import { createFeed, feedErrors, readConfig, saveConfig } from '../../../plugins.v3/customrsssubscribe/src/feedConfig.mjs'

const legacyFeed = {
  url: 'https://rss.example.org/feed?secret=a%2Bb&sort=desc',
  downloader: '旧下载器',
  save_path: '/下载/电影',
  whitelist: [' A ', 'A', '含\n换行'],
  blacklist: 'CAM\n TS',
  tags: [' rss ', '电影'],
}

for (const feeds of [[legacyFeed], JSON.stringify([legacyFeed])]) {
  test(`migrates ${typeof feeds} feeds, preserving signed URLs, history and existing identity`, () => {
    const model = { enabled: true, feeds, legacy_feed_ids: ['old-id'], history_page: 4, extra: true,
      downloader_options: [{ name: '另一下载器', type: 'qbittorrent' }] }
    const draft = readConfig(model)
    const saved = saveConfig(draft)
    assert.deepEqual(saved, {
      enabled: true, history_search: '', history_status: '', history_feed_id: '', history_page: 4, history_page_size: 50,
      feeds: [{ ...legacyFeed, id: 'old-id', name: 'RSS 1', enabled: true, proxy: false, interval_minutes: 30,
        whitelist: ['A', '含\n换行'], blacklist: ['CAM', 'TS'], tags: 'rss,电影', category: '' }],
    })
    draft.feeds[0].url = 'https://updated.example.org/rss'
    assert.equal(saveConfig(draft).feeds[0].id, 'old-id')
    assert.equal(legacyFeed.url, 'https://rss.example.org/feed?secret=a%2Bb&sort=desc')
    assert.deepEqual(legacyFeed.whitelist, [' A ', 'A', '含\n换行'])
  })
}

test('corrupt legacy data and missing identities cannot become an empty save', () => {
  for (const model of [{}, { feeds: null }, { feeds: '{' }, { feeds: {} }, { feeds: [false] },
    { feeds: [legacyFeed] }, { feeds: [{ ...legacyFeed, id: 'a', whitelist: ['A', 1] }] },
    { feeds: [{ ...legacyFeed, id: 'a', proxy: 'false' }] },
    { feeds: [{ ...legacyFeed, id: 'dup' }, { ...legacyFeed, id: ' dup ' }] }]) {
    assert.throws(() => readConfig(model))
  }
})

test('explicit IDs take precedence over derived IDs and each new subscription gets its own ID', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'stable' }], legacy_feed_ids: ['unused'] })
  assert.equal(draft.feeds[0].id, 'stable')
  const first = createFeed(), second = createFeed()
  assert.ok(first.id)
  assert.notEqual(first.id, second.id)
  first.whitelist.push('BluRay')
  assert.deepEqual(second.whitelist, [])
})

test('validation identifies the exact editable fields and blocks invalid submissions', () => {
  const draft = readConfig({ feeds: [] })
  const feed = createFeed()
  Object.assign(feed, { url: 'ftp://example.org/a', save_path: 'relative', interval_minutes: 0 })
  draft.feeds.push(feed)
  assert.deepEqual(Object.keys(feedErrors(feed)).sort(), ['downloader', 'interval_minutes', 'name', 'save_path', 'url'])
  assert.throws(() => saveConfig(draft))
  Object.assign(feed, { name: ' 电影 ', url: legacyFeed.url, save_path: '/downloads', downloader: 'qB', interval_minutes: '60' })
  assert.deepEqual(feedErrors(feed), {})
  assert.equal(saveConfig(draft).feeds[0].interval_minutes, 60)
  assert.equal(saveConfig(draft).feeds[0].name, '电影')
  for (const interval of ['', ' ', '1.5', '12abc', 525601, null]) {
    feed.interval_minutes = interval
    assert.ok(feedErrors(feed).interval_minutes)
  }
  feed.interval_minutes = 525600
  assert.deepEqual(feedErrors(feed), {})
})

test('requires a host immediately after the RSS URL scheme', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'existing' }] })
  for (const invalid of ['https:///missing-host/rss', 'https://?feed=1', 'https://#fragment']) {
    draft.feeds[0].url = invalid
    assert.ok(feedErrors(draft.feeds[0]).url, invalid)
  }
})

test('missing and blank save directories round-trip as downloader defaults', () => {
  for (const path of [undefined, '', '  ']) {
    const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'default-path', save_path: path }] })
    assert.deepEqual(feedErrors(draft.feeds[0]), {})
    assert.equal(saveConfig(draft).feeds[0].save_path, '')
  }
})
