import assert from 'node:assert/strict'
import test from 'node:test'
import { createFeed, feedErrors, feedTags, readConfig, runFeedback, saveConfig } from '../../../plugins.v3/customrsssubscribe/src/feedConfig.mjs'

test('manual execution displays counters only for the requested subscription', () => {
  const response = { success: true, results: { other: { seen: 99 }, selected: { seen: 4, downloaded: 1, duplicate: 2, filtered: 1 } } }
  const status = runFeedback({ data: response }, 'selected')
  assert.equal(status.type, 'success')
  for (const part of ['读取 4', '新增下载 1', '重复 2', '过滤 1']) assert.ok(status.text.includes(part))
  assert.equal(runFeedback(response, 'absent').type, 'error')
  assert.equal(runFeedback({ success: false, data: response }, 'selected').type, 'error')
  for (const [result, type] of [[{ fetch_failed: 1 }, 'error'], [{ skipped: true }, 'warning'],
    [{ seen: 3, downloaded: 0, held: 3 }, 'warning'], [{ failed: 1 }, 'error'],
    [{ seen: 1, downloaded: 0, uncertain: 1 }, 'warning']]) {
    assert.equal(runFeedback({ success: true, results: { selected: result } }, 'selected').type, type)
  }
})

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
      enabled: true, notify: false, daily_notify: false, daily_time: '10:00',
      history_search: '', history_status: '', history_feed_id: '', history_page: 4, history_page_size: 50,
      feeds: [{ ...legacyFeed, id: 'old-id', name: 'RSS 1', enabled: true, proxy: false, use_site_ua: false, notify: true, notify_failure: false, interval_minutes: 5,
        retry_count: 1, retry_interval_minutes: 10, max_new_per_refresh: 0, pause_over_gib: 100, auto_remove_hours: 0, remove_missing_content: false, whitelist: ['A', '含\n换行'], blacklist: ['CAM', 'TS'], tags: 'rss,电影', category: '' }],
    })
    draft.feeds[0].url = 'https://updated.example.org/rss'
    assert.equal(saveConfig(draft).feeds[0].id, 'old-id')
    assert.equal(legacyFeed.url, 'https://rss.example.org/feed?secret=a%2Bb&sort=desc')
    assert.deepEqual(legacyFeed.whitelist, [' A ', 'A', '含\n换行'])
  })
}

test('master notification switch preserves independent preferences of existing and new feeds', () => {
  let draft = readConfig({ feeds: [{ ...legacyFeed, id: 'existing' }] })
  const added = createFeed('qB')
  Object.assign(added, { name: '新订阅', url: legacyFeed.url })
  draft.feeds.push(added)
  assert.equal(draft.notify, false)
  assert.deepEqual(draft.feeds.map(feed => feed.notify), [true, true])
  assert.deepEqual(draft.feeds.map(feed => feed.notify_failure), [false, false])
  draft.feeds[0].notify = false
  draft.feeds[0].notify_failure = true
  for (const master of [false, true, false]) {
    draft.notify = master
    const saved = saveConfig(draft)
    assert.equal(saved.notify, master)
    assert.deepEqual(saved.feeds.map(feed => feed.notify), [false, true])
    draft = readConfig(saved)
    assert.equal(draft.notify, master)
    assert.deepEqual(draft.feeds.map(feed => feed.notify), [false, true])
    assert.deepEqual(draft.feeds.map(feed => feed.notify_failure), [true, false])
  }
})

test('daily schedule round-trips independently of instant notification preferences', () => {
  let draft = readConfig({ feeds: [{ ...legacyFeed, id: 'existing', notify: false }] })
  for (const [notify, daily_notify, daily_time] of [[false, true, '00:00'], [true, true, '12:05'], [true, false, '23:59']]) {
    Object.assign(draft, { notify, daily_notify, daily_time })
    draft = readConfig(saveConfig(draft))
    assert.deepEqual([draft.notify, draft.daily_notify, draft.daily_time], [notify, daily_notify, daily_time])
    assert.equal(draft.feeds[0].notify, false)
  }
})

test('invalid daily times can be corrected without rebuilding any subscriptions', () => {
  for (const value of ['', '9:00', '10:5', '24:00', '10:60', '10:00:00', ' 10:00', null, 1000]) {
    const draft = readConfig({ daily_time: value, feeds: [{ ...legacyFeed, id: 'existing' }] })
    assert.throws(() => saveConfig(draft), /HH:mm/)
    draft.daily_time = '09:00'
    assert.equal(saveConfig(draft).feeds[0].id, 'existing')
  }
})

test('malformed notification flags are rejected at each level on read and save', () => {
  for (const value of ['false', 0, null]) {
    for (const convert of [readConfig, saveConfig]) {
      for (const key of ['notify', 'daily_notify']) {
        assert.throws(() => convert({ [key]: value, feeds: [] }), /通知/)
      }
      for (const key of ['notify', 'notify_failure']) {
        const feed = { ...readConfig({ feeds: [{ ...legacyFeed, id: 'a' }] }).feeds[0], [key]: value }
        assert.throws(() => convert({ feeds: [feed] }), /通知/)
      }
    }
  }
})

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

test('refresh period defaults to five minutes and round-trips minutes or five cron fields', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'existing', interval_minutes: 30 }] })
  const [feed] = draft.feeds
  assert.equal(createFeed().interval_minutes, 5)
  assert.equal(saveConfig(draft).feeds[0].interval_minutes, 30)
  for (const [input, expected] of [[' 0  1 * * * ', '0 1 * * *'], ['*/15 8-18 * jan,mar mon-fri', '*/15 8-18 * jan,mar mon-fri'], ['10', 10]]) {
    feed.interval_minutes = input
    const saved = saveConfig(draft)
    assert.equal(saved.feeds[0].interval_minutes, expected)
    assert.equal(readConfig(saved).feeds[0].interval_minutes, expected)
  }
  for (const value of ['* * * *', '* * * * * *', '0 24 * * *', '60 * * * *', '*/0 * * * *', '0 1 * * foo', '0 1 * * mon??']) {
    feed.interval_minutes = value
    assert.ok(feedErrors(feed).interval_minutes, value)
    assert.throws(() => saveConfig(draft))
  }
})

test('missing and blank save directories round-trip as downloader defaults', () => {
  for (const path of [undefined, '', '  ']) {
    const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'default-path', save_path: path }] })
    assert.deepEqual(feedErrors(draft.feeds[0]), {})
    assert.equal(saveConfig(draft).feeds[0].save_path, '')
  }
})

test('new subscriptions have their own retry limits and save numeric form values', () => {
  const first = createFeed('qB'), second = createFeed('TR')
  Object.assign(first, { name: '电影', url: legacyFeed.url, retry_count: '0', retry_interval_minutes: '1', category: '电影' })
  Object.assign(second, { name: '剧集', url: 'https://example.org/rss' })
  const { feeds } = saveConfig({ feeds: [first, second] })
  assert.deepEqual(feeds.map(feed => [feed.retry_count, feed.retry_interval_minutes]), [[0, 1], [1, 10]])
  assert.equal(feeds[0].category, '电影')
  assert.equal(feeds[0].save_path, '')
  Object.assign(second, { retry_count: '100', retry_interval_minutes: '525600' })
  assert.deepEqual(readConfig(saveConfig({ feeds: [first, second] })).feeds.map(feed =>
    [feed.retry_count, feed.retry_interval_minutes]), [[0, 1], [100, 525600]])
})

test('invalid retry limits highlight the affected field and block saving', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'retry' }] })
  const feed = draft.feeds[0]
  for (const [key, badValues] of [
    ['retry_count', [-1, 101, null, false, [], '', ' ', '1.2', '12abc']],
    ['retry_interval_minutes', [0, -1, 525601, null, true, [], '', ' ', '1.2', '12abc']],
  ]) {
    const original = feed[key]
    for (const value of badValues) {
      feed[key] = value
      assert.deepEqual(Object.keys(feedErrors(feed)), [key], key + ' = ' + JSON.stringify(value))
      assert.throws(() => saveConfig(draft))
    }
    feed[key] = original
  }
})

test('untouched subscription tags follow the selected downloader across saves', () => {
  const feed = createFeed('qB')
  Object.assign(feed, { name: '电影', url: legacyFeed.url })
  assert.equal(Object.hasOwn(feed, 'tags'), false)
  assert.equal(feedTags(feed, 'qbittorrent'), 'MOVIEPILOT,RSS')
  assert.equal(feedTags(feed, 'transmission'), '')
  const saved = saveConfig({ feeds: [feed] })
  assert.equal(Object.hasOwn(saved.feeds[0], 'tags'), false)
  const unset = readConfig({ feeds: [{ ...feed, tags: null }] }).feeds[0]
  assert.equal(feedTags(unset, 'qbittorrent'), 'MOVIEPILOT,RSS')
  const reopened = readConfig(saved).feeds[0]
  assert.equal(feedTags(reopened, 'qbittorrent'), 'MOVIEPILOT,RSS')
  assert.equal(feedTags(reopened, 'transmission'), '')
})

test('explicit subscription tags, including blank, override downloader defaults after reopening', () => {
  for (const tags of ['', 'MoviePilot', '自定义,剧集', 'MoviePilot,RSS']) {
    const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'existing', tags }] })
    const saved = saveConfig(draft)
    const reopened = readConfig(saved).feeds[0]
    assert.equal(saved.feeds[0].tags, tags)
    assert.equal(feedTags(reopened, 'qbittorrent'), tags)
    assert.equal(feedTags(reopened, 'transmission'), tags)
  }
})

test('new feed limit defaults to ten and legacy limits round-trip independently', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'old' }] })
  assert.equal(draft.feeds[0].max_new_per_refresh, 0)
  const added = Object.assign(createFeed('qB'), { name: 'New', url: 'https://rss.invalid/feed' })
  draft.feeds.push(added)
  assert.equal(added.max_new_per_refresh, 10)
  added.max_new_per_refresh = '3'
  assert.deepEqual(saveConfig(draft).feeds.map(f => f.max_new_per_refresh), [0, 3])
  for (const bad of [-1, 2.5, '', true]) {
    added.max_new_per_refresh = bad
    assert.ok(feedErrors(added).max_new_per_refresh)
    assert.throws(() => saveConfig(draft))
  }
})

test('each subscription saves its own automatic removal time in whole hours', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'a' }, { ...legacyFeed, id: 'b' }] })
  assert.equal(createFeed().auto_remove_hours, 0)
  draft.feeds[1].auto_remove_hours = '72'
  assert.deepEqual(readConfig(saveConfig(draft)).feeds.map(f => f.auto_remove_hours), [0, 72])
  for (const invalid of [-1, '', 2.5, null, true, 87601]) {
    draft.feeds[1].auto_remove_hours = invalid
    assert.throws(() => saveConfig(draft), /小时/)
  }
})

test('new and upgraded subscriptions use a 100 GiB pause threshold until edited', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'old' }] })
  const added = Object.assign(createFeed('qB'), { name: 'New', url: legacyFeed.url })
  draft.feeds.push(added)
  assert.deepEqual(draft.feeds.map(f => f.pause_over_gib), [100, 100])
  for (const [input, expected] of [[' 12.75 ', 12.75], [8388607, 8388607], [0, 0], ['', 0], ['  ', 0]]) {
    added.pause_over_gib = input
    const saved = saveConfig(draft)
    assert.deepEqual(saved.feeds.map(f => f.pause_over_gib), [100, expected])
    const reopened = readConfig(structuredClone(saved))
    assert.deepEqual(reopened.feeds.map(f => f.pause_over_gib), [100, expected])
  }
})

test('invalid pause thresholds identify the exact field and block saving or reopening', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'old' }] })
  const [feed] = draft.feeds
  for (const invalid of [-0.5, 8388607.1, Infinity, NaN, true, null, [], '1e999', '0x10', '10GB']) {
    feed.pause_over_gib = invalid
    assert.deepEqual(Object.keys(feedErrors(feed)), ['pause_over_gib'], String(invalid))
    assert.throws(() => saveConfig(draft), /GiB/)
    assert.throws(() => readConfig(draft), /GiB/)
  }
})

test('missing-content cleanup is opt-in per subscription', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'old' }, { ...legacyFeed, id: 'active', remove_missing_content: true }] })
  assert.deepEqual(saveConfig(draft).feeds.map(f => f.remove_missing_content), [false, true])
  assert.equal(createFeed().remove_missing_content, false)
  draft.feeds[0].remove_missing_content = 'false'
  assert.throws(() => saveConfig(draft))
})

test('site UA is opt-in per feed and persists independently of the proxy', () => {
  const draft = readConfig({ feeds: [{ ...legacyFeed, id: 'old' }] })
  assert.equal(draft.feeds[0].use_site_ua, false)
  assert.equal(createFeed().use_site_ua, false)
  draft.feeds[0].use_site_ua = true
  const saved = readConfig(saveConfig(draft)).feeds[0]
  assert.equal(saved.use_site_ua, true)
  assert.equal(saved.proxy, false)
  draft.feeds[0].use_site_ua = 'false'
  assert.throws(() => saveConfig(draft))
})
