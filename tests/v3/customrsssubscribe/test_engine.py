import concurrent.futures
from contextlib import closing, contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ENGINE = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe/engine.py'


def feed(**updates):
    result = {'id': 'one', 'name': 'First', 'url': 'https://rss.invalid/feed?passkey=secret',
              'interval_minutes': 5, 'enabled': True, 'whitelist': [], 'blacklist': [],
              'downloader': 'qB', 'save_path': '/downloads', 'tags': 'rss',
              'category': 'Series', 'proxy': False}
    result.update(updates)
    return result


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(ENGINE.exists(), 'RSS engine is not implemented yet')
        spec = importlib.util.spec_from_file_location('rss_engine_under_test', ENGINE)
        self.engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.engine)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'history.sqlite3'
        self.store = self.engine.HistoryStore(self.db)
        self.clock = patch.object(self.engine, '_now', return_value='2026-01-01T00:00:00+00:00')
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def stored_downloads(self, store=None):
        with (store or self.store)._connection() as db:
            return db.execute('SELECT * FROM downloads ORDER BY id DESC').fetchall()

    def test_limit_counts_filtered_distinct_candidates_and_releases_retries(self):
        config = feed(max_new_per_refresh=2, blacklist=['ignore'])
        old = {'title': 'Known', 'link': 'https://rss.invalid/details.php?id=4',
               'enclosure': 'https://rss.invalid/file?signature=first'}
        record = self.store.prepare(config, old, old['enclosure'])
        self.store.finish(record, 'qB', 'ab' * 20)
        new = [{'title': f'New {n}', 'link': f'https://rss.invalid/t/{n}'} for n in range(3)]
        entries = [dict(old, enclosure=old['enclosure'] + '-renewed'), new[0], *new,
                   dict(title='ignore', link='https://rss.invalid/ignored')]
        calls = []
        def submit(feed, item, url):
            calls.append(url)
            return 'qB', hashlib.sha256(url.encode()).hexdigest()
        runner = self.engine.RssEngine(self.store, lambda _: entries, submit)
        self.assertEqual(runner.refresh(config).get('held'), 3)
        self.assertEqual((calls, self.store.query()['total']), ([], 1))
        entries.remove(new[2])
        result = runner.refresh(config)
        self.assertEqual((result['downloaded'], result['filtered'], result['duplicate']), (2, 1, 2))
        self.assertEqual(calls, [item['link'] for item in new[:2]])

    def test_limit_recognizes_existing_magnets_and_alternate_trackers_in_one_read(self):
        config = feed(max_new_per_refresh=1)
        existing, new = 'a' * 40, 'b' * 40
        record = self.store.prepare(config, {'title': 'Known'}, 'https://rss.invalid/original')
        self.store.finish(record, 'qB', existing)
        def magnet(digest, suffix):
            return {'title': 'Item', 'link': f'magnet:?xt=urn:btih:{digest}&dn={suffix}'}
        entries = [magnet(existing, 'a'), magnet(new, 'b'), magnet(new, 'c')]
        calls = []
        def submit(feed, item, url):
            calls.append(url)
            return 'qB', new
        result = self.engine.RssEngine(self.store, lambda _: entries, submit).refresh(config)
        self.assertEqual((result['downloaded'], calls), (1, [entries[1]['link']]))

    def test_blocked_feed_does_not_submit_due_download_retries(self):
        config = feed(max_new_per_refresh=1)
        original = {'title': 'Earlier', 'link': 'https://rss.invalid/earlier'}
        identifier = self.store.prepare(config, original, original['link'])
        self.store.fail(identifier, 'test failure')
        self.now.return_value = '2026-01-02T00:00:00+00:00'
        entries = [original, {'title': 'Another', 'link': 'https://rss.invalid/another'}]
        calls = []
        def submit(feed, item, url):
            calls.append(url)
            return 'qB', 'c' * 40
        runner = self.engine.RssEngine(self.store, lambda _: entries, submit)
        self.assertEqual(runner.refresh(config)['held'], 2)
        runner.retry_due(config)
        self.assertEqual(calls, [])
        entries.clear()
        runner.refresh(config)
        runner.retry_due(config)
        self.assertEqual(calls, [])
        entries.append(original)
        self.assertEqual(runner.refresh(config)['downloaded'], 1)
        self.assertEqual(calls, [original['link']])

    def test_reenabling_protected_feed_does_not_replay_evicted_failure(self):
        config = feed(max_new_per_refresh=5, retry_interval_minutes=3)
        item = {'title': 'Previously returned', 'link': 'https://rss.invalid/old'}
        self.store.configure_retries(config)
        record = self.store.prepare(config, item, item['link'])
        self.store.fail(record, 'Unable to retrieve torrent')
        self.store.cancel_inactive([])
        self.now.return_value = '2026-01-02T00:00:00+00:00'
        restarted = self.engine.HistoryStore(self.db)
        restarted.configure_retries(config)
        calls = []
        def submit(feed, item, url):
            calls.append(url)
            return 'qB', 'a' * 40
        runner = self.engine.RssEngine(restarted, lambda _: [], submit)
        runner.retry_due(config)
        for result in (False, self.engine.SKIPPED_READ, []):
            runner.refresh(config, fetch=lambda _, value=result: value)
            runner.retry_due(config)
        self.assertEqual(calls, [])
        self.assertEqual(restarted.query()['total'], 0)
        row, = self.stored_downloads(restarted)
        self.assertEqual((row['status'], row['attempts']), ('failed', 1))
        self.assertEqual(runner.refresh(config, fetch=lambda _: [item])['downloaded'], 1)
        self.assertEqual(calls, [item['link']])

    def test_bookmark_response_above_requested_rows_holds_even_one_new_item(self):
        config = feed(url='https://rss.invalid/feed?rows=10&inclbookmarked=1', max_new_per_refresh=5)
        items = [{'title': str(n), 'link': f'https://rss.invalid/file/{n}'} for n in range(20)]
        for n, item in enumerate(items[:-1]):
            record = self.store.prepare(config, item, item['link'])
            self.store.finish(record, 'qB', f'{n:040x}')
        calls, notices = [], []
        def submit(feed, item, url):
            calls.append(url)
            return 'qB', 'c' * 40
        runner = self.engine.RssEngine(self.store, lambda _: items, submit, on_event=lambda *a, **kw: notices.append(a))
        for _ in range(2):
            self.assertEqual(runner.refresh(config).get('held'), 20)
        self.assertEqual(calls, [])
        self.assertEqual(len(notices), 1)
        self.assertIn('10', notices[0][3])
        self.assertIn('20', notices[0][3])
        self.assertEqual(runner.refresh(config, fetch=lambda _: items[-1:])['downloaded'], 1)

    def test_expiry_hours_are_independent_and_default_to_disabled(self):
        a, b = self.engine.parse_feeds([feed(id='a'), feed(id='b', auto_remove_hours=72)])
        self.assertEqual((a['auto_remove_hours'], b['auto_remove_hours']), (0, 72))
        for invalid in (True, '12', -1, 0.5, 87601):
            with self.assertRaises(ValueError):
                self.engine.parse_feeds([feed(auto_remove_hours=invalid)])

    def test_batch_limit_config_bounds_and_legacy_default(self):
        self.assertEqual(self.engine.parse_feeds([feed()])[0]['max_new_per_refresh'], 0)
        for bad in (True, '10', -1, 0.5):
            with self.assertRaises(ValueError):
                self.engine.parse_feeds([feed(max_new_per_refresh=bad)])

    def test_json_feeds_have_independent_rules_and_stable_ids(self):
        first = feed()
        first.pop('id')
        second = feed(url='https://other.invalid/rss', downloader='Transmission', save_path='/other')
        second.pop('id')
        parsed = self.engine.parse_feeds(json.dumps([first, second]))
        self.assertNotEqual(parsed[0]['id'], parsed[1]['id'])
        reordered = self.engine.parse_feeds([second, first])
        self.assertEqual(parsed[0]['id'], reordered[1]['id'])
        self.assertEqual(parsed[1]['downloader'], 'Transmission')
        self.assertEqual(parsed[1]['save_path'], '/other')
        parsed[0]['whitelist'].append('new')
        self.assertEqual(parsed[1]['whitelist'], [])

    def test_missing_and_blank_paths_use_downloader_defaults(self):
        for raw in (feed(save_path=''), feed(save_path='   '), {k: v for k, v in feed().items() if k != 'save_path'}):
            parsed, = self.engine.parse_feeds([raw])
            self.assertEqual(parsed['save_path'], '')

    def test_missing_tags_allow_downloader_defaults_and_explicit_empty_disables_them(self):
        raw = feed()
        del raw['tags']
        defaulted, = self.engine.parse_feeds([raw])
        cleared, = self.engine.parse_feeds([dict(raw, tags='')])
        self.assertIsNone(defaulted['tags'])
        self.assertIsNone(self.engine.parse_feeds([dict(raw, tags=None)])[0]['tags'])
        self.assertEqual(cleared['tags'], '')

    def test_keywords_and_tags_normalize_without_regex_interpretation(self):
        parsed = self.engine.parse_feeds([feed(whitelist=' Show\n1080p\n', blacklist=[' cam ', 'TS'],
                                                tags=[' rss ', 'new', 'rss'])])[0]
        self.assertEqual(parsed['whitelist'], ['Show', '1080p'])
        self.assertEqual(parsed['blacklist'], ['cam', 'TS'])
        self.assertEqual(parsed['tags'], 'rss,new')

    def test_invalid_config_is_rejected_without_echoing_secret_urls(self):
        invalid = [feed(interval_minutes=True), feed(interval_minutes=0), feed(interval_minutes='5'),
                   feed(enabled='false'), feed(proxy='false'), feed(url='file:///etc/passwd'),
                   feed(url='https://'), feed(downloader=''), feed(save_path='relative'),
                   feed(whitelist=3), feed(tags=5)]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    self.engine.parse_feeds([feed(), dict(value, id='two')])
                self.assertNotIn('secret', str(raised.exception))
        with self.assertRaises(ValueError):
            self.engine.parse_feeds([feed(), feed()])
        with self.assertRaises(ValueError):
            self.engine.parse_feeds('{bad json passkey=secret')
        self.assertEqual(self.engine.parse_feeds('[]'), [])

    def test_success_is_persistent_across_new_store_and_feeds(self):
        row = self.store.prepare(feed(), {'title': 'One'}, 'https://torrent.invalid/a?key=a+b%2B')
        self.store.finish(row, 'qB', 'abcdef')
        another = self.engine.HistoryStore(self.db)
        self.assertIsNone(another.prepare(feed(id='different'), {'title': 'Renamed'},
                                         'https://torrent.invalid/a?key=a+b%2B'))
        item = another.query()['items'][0]
        self.assertEqual(item['status'], 'success')
        self.assertEqual(item['torrent_hash'], 'abcdef')
        self.assertEqual(item['title'], 'One')
        self.assertTrue({'url', 'attempts', 'attempt_log', 'message'}.isdisjoint(item))
        stored, = self.stored_downloads(another)
        self.assertEqual((stored['url'], stored['attempts']), ('https://torrent.invalid/a?key=a+b%2B', 1))

    def test_pending_and_uncertain_claims_never_resubmit_after_restart(self):
        for suffix, uncertain in (('pending', False), ('unknown', True)):
            url = 'https://torrent.invalid/' + suffix
            row = self.store.prepare(feed(), {'title': suffix}, url)
            if uncertain:
                self.store.fail(row, 'Result unknown', uncertain=True)
            self.assertIsNone(self.engine.HistoryStore(self.db).prepare(feed(), {'title': suffix}, url))

    def test_definite_failure_can_retry_and_increments_attempt_count(self):
        url = 'https://torrent.invalid/retry'
        row = self.store.prepare(feed(), {'title': 'Retry'}, url)
        self.store.fail(row, 'Explicit rejection')
        self.assertIsNone(self.store.prepare(feed(), {'title': 'Retry'}, url))
        self.now.return_value = '2026-01-01T00:10:00+00:00'
        retried = self.engine.HistoryStore(self.db).prepare(feed(), {'title': 'Retry'}, url)
        self.assertEqual(retried, row)
        self.store.finish(retried, 'qB', 'retry-hash')
        self.assertEqual(self.stored_downloads()[0]['attempts'], 2)

    def test_retry_settings_validate_limits_and_defaults(self):
        parsed, = self.engine.parse_feeds([feed()])
        self.assertEqual((parsed['retry_count'], parsed['retry_interval_minutes']), (1, 10))
        for count, interval in ((0, 1), (3, 10), (100, 525600)):
            parsed, = self.engine.parse_feeds([feed(retry_count=count, retry_interval_minutes=interval)])
            self.assertEqual((parsed['retry_count'], parsed['retry_interval_minutes']), (count, interval))
        for field, values in [('retry_count', (-1, 101, False, '3', 1.5)),
                              ('retry_interval_minutes', (0, 525601, True, '10', 3.5))]:
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.engine.parse_feeds([feed(**{field: value})])

    def test_due_retry_survives_restart_and_feed_eviction_with_failure_log(self):
        item = {'title': 'Show', 'description': 'HD', 'link': 'https://torrent.invalid/show'}
        config = feed(whitelist=['HD'], retry_count=3, retry_interval_minutes=3)
        calls, failures = [], []
        def log(_feed, message, *, record_id=None, error=False):
            if error:
                failures.append((record_id, self.now.return_value, message))
        def submit(config, item, url):
            calls.append((config['downloader'], item['title'], url))
            if len(calls) < 3:
                self.now.return_value = ('2026-01-01T00:02:00+00:00' if len(calls) == 1
                                         else '2026-01-01T00:06:01+00:00')
                raise self.engine.SubmissionRejected.known('下载器明确拒绝添加任务')
            return config['downloader'], 'abc'

        runner = self.engine.RssEngine(self.store, lambda _: [item], submit, log=log)
        self.assertEqual(runner.refresh(config)['failed'], 1)
        row, = self.stored_downloads()
        self.assertEqual(row['next_retry_at'], '2026-01-01T00:05:00+00:00')
        restarted = self.engine.RssEngine(self.engine.HistoryStore(self.db),
                                          lambda _: self.fail('retry fetched the feed'), submit, log=log)
        self.now.return_value = '2026-01-01T00:04:59+00:00'
        self.assertEqual(restarted.retry_due(config)['failed'], 0)
        self.now.return_value = '2026-01-01T00:05:00+00:00'
        self.assertEqual(restarted.retry_due(config)['failed'], 1)
        self.now.return_value = '2026-01-01T00:09:01+00:00'
        config['downloader'] = 'new'
        self.assertEqual(restarted.retry_due(config)['downloaded'], 1)
        row, = self.stored_downloads()
        self.assertEqual((row['status'], row['attempts'], row['retry_count'], row['next_retry_at']),
                         ('success', 3, 3, None))
        self.assertEqual([(identifier, at) for identifier, at, _ in failures], [
            (row['id'], '2026-01-01T00:02:00+00:00'), (row['id'], '2026-01-01T00:06:01+00:00')])
        for _, _, message in failures:
            self.assertIn('下载器明确拒绝添加任务', message)
        self.assertIn('2026-01-01T00:05:00+00:00', failures[0][2])
        self.assertIn('第 2 次', failures[1][2])
        self.assertEqual(calls[-1], ('new', 'Show', item['link']))

    def test_shared_url_cannot_borrow_another_feeds_time_or_retry_budget(self):
        item = {'title': 'Show', 'link': 'https://torrent.invalid/show'}
        def reject(*args):
            raise self.engine.SubmissionRejected()
        runner = self.engine.RssEngine(self.store, lambda _: [item], reject)
        config = feed(retry_interval_minutes=2)
        other = feed(id='other', retry_count=100, retry_interval_minutes=1)
        self.assertEqual(runner.refresh(config)['failed'], 1)
        for tick in ('2026-01-01T00:01:00+00:00', '2026-01-01T00:02:00+00:00'):
            self.now.return_value = tick
            self.assertEqual(runner.refresh(other)['duplicate'], 1)
            self.assertEqual(runner.retry_due(other)['failed'], 0)
        self.assertEqual(runner.refresh(config)['failed'], 1)
        self.now.return_value = '2026-01-02T00:00:00+00:00'
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.assertEqual(runner.retry_due(config)['failed'], 0)
        self.assertEqual(runner.refresh(other)['duplicate'], 1)
        row, = self.stored_downloads()
        self.assertEqual((row['feed_id'], row['attempts'], row['next_retry_at']), ('one', 2, None))
        self.assertEqual(self.store.query()['total'], 0)

    def test_policy_changes_recalculate_deadline_from_failure_and_respect_disable(self):
        item = {'title': 'Policy', 'link': 'https://torrent.invalid/policy'}
        config = feed(retry_count=0)
        identifier = self.store.prepare(config, item, item['link'])
        self.store.fail(identifier, 'Rejected')
        def next_time():
            return self.stored_downloads()[0]['next_retry_at']
        self.assertIsNone(next_time())
        self.now.return_value = '2026-01-01T00:03:00+00:00'
        config.update(retry_count=1, retry_interval_minutes=5)
        self.store.configure_retries(config)
        self.assertEqual(next_time(), '2026-01-01T00:05:00+00:00')
        self.store.configure_retries(dict(config, enabled=False))
        self.assertIsNone(next_time())
        self.store.configure_retries(config)
        self.store.cancel_inactive(['different'])
        self.assertIsNone(next_time())
        self.store.configure_retries(config)
        self.now.return_value = '2026-01-01T00:05:00+00:00'
        identifier = self.store.prepare(config, item, item['link'])
        self.assertIsNotNone(identifier)
        self.store.cancel_inactive([])
        self.store.fail(identifier, 'Failed after reload')
        self.assertIsNone(next_time())
        self.assertEqual(self.stored_downloads()[0]['attempts'], 2)

    def test_stale_due_worker_cannot_restore_policy_after_plugin_reload_or_removal(self):
        item = {'title': 'Pending', 'link': 'https://torrent.invalid/pending'}
        config = feed(retry_count=1, retry_interval_minutes=1)
        self.store.configure_retries(config)
        row = self.store.prepare(config, item, item['link'])
        self.store.fail(row, 'Offline')
        self.now.return_value = '2026-01-01T01:00:00+00:00'
        outdated = self.engine.RssEngine(self.engine.HistoryStore(self.db), lambda _: [item],
                                         lambda *args: ('qB', 'stale-job'))
        self.store.configure_retries(dict(config, retry_count=0))
        self.assertEqual(outdated.retry_due(config)['downloaded'], 0)
        self.assertEqual(outdated.refresh(config)['downloaded'], 0)
        self.store.configure_retries(config)
        self.store.cancel_inactive([])
        self.assertEqual(outdated.retry_due(config)['downloaded'], 0)
        self.assertEqual(outdated.refresh(config)['downloaded'], 0)
        row, = self.stored_downloads()
        self.assertEqual((row['attempts'], row['next_retry_at']), (1, None))

    def test_changed_source_and_filters_pause_old_snapshot_until_it_matches(self):
        item = {'title': 'Show', 'description': 'HD version', 'link': 'https://torrent.invalid/show'}
        config = feed(whitelist=['HD'])
        row = self.store.prepare(config, item, item['link'])
        self.store.fail(row, 'Offline')
        self.now.return_value = '2026-01-01T00:10:00+00:00'
        runner = self.engine.RssEngine(self.store, lambda _: [], lambda *args: ('qB', 'abc'))
        for paused in (dict(config, blacklist=['version']), dict(config, url='https://other.invalid/rss')):
            self.assertEqual(runner.retry_due(paused)['downloaded'], 0)
            self.assertIsNone(self.stored_downloads()[0]['next_retry_at'])
        self.assertEqual(runner.retry_due(config)['downloaded'], 1)

    def test_refresh_uses_fetch_override_for_feed_read_retry(self):
        item = {'title': 'New', 'link': 'https://torrent.invalid/new'}
        runner = self.engine.RssEngine(self.store, lambda _: [], lambda *args: ('qB', 'abc'))
        self.assertEqual(runner.refresh(feed(), fetch=lambda _: [item])['downloaded'], 1)

    def test_concurrent_queue_and_regular_refresh_claim_due_url_once(self):
        item = {'title': 'Concurrent', 'link': 'https://torrent.invalid/job'}
        row = self.store.prepare(feed(), item, item['link'])
        self.store.fail(row, 'Offline')
        self.now.return_value = '2026-01-01T00:10:00+00:00'
        barrier = threading.Barrier(6, timeout=10)
        def run(i):
            store = self.engine.HistoryStore(self.db)
            runner = self.engine.RssEngine(store, lambda _: [item], lambda *args: ('qB', 'abc'))
            barrier.wait()
            return (runner.retry_due if i % 2 else runner.refresh)(feed())
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(run, range(6)))
        self.assertEqual(sum(row['downloaded'] for row in results), 1)
        self.assertEqual(self.stored_downloads()[0]['attempts'], 2)

    def test_legacy_failures_wait_for_rediscovery_and_keep_only_known_history(self):
        legacy = self.db.with_name('v112.sqlite3')
        url = 'https://torrent.invalid/legacy'
        with closing(sqlite3.connect(legacy)) as connection, connection:
            connection.execute("""CREATE TABLE downloads (
                id INTEGER PRIMARY KEY, url_hash TEXT UNIQUE, url TEXT, feed_id TEXT,
                feed_name TEXT, title TEXT, downloader TEXT, save_path TEXT, tags TEXT,
                category TEXT, status TEXT, torrent_hash TEXT, created_at TEXT,
                updated_at TEXT, message TEXT, attempts INTEGER)""")
            connection.execute("""INSERT INTO downloads VALUES (
                42, ?, ?, 'one', 'First', 'Old', 'qB', '', '', '', 'failed', '',
                '2025-01-01T00:00:00+00:00', '2025-01-02T00:00:00+00:00', 'Old rejection', 2)""",
                               (hashlib.sha256(url.encode()).hexdigest(), url))
        migration = []
        def log(_feed, message, *, record_id, error):
            migration.append((record_id, error, message))
        store = self.engine.HistoryStore(legacy, log=log)
        store.configure_retries(feed())
        runner = self.engine.RssEngine(store, lambda _: [{'title': 'Old', 'link': url}],
                                       lambda *args: ('qB', 'accepted'))
        self.assertEqual(runner.retry_due(feed())['downloaded'], 0)
        self.assertEqual(store.query()['total'], 0)
        row, = self.stored_downloads(store)
        self.assertIsNone(row['next_retry_at'])
        self.assertEqual((row['attempts'], row['message']), (2, 'Old rejection'))
        (event_id, error, message), = migration
        self.assertEqual((event_id, error), (42, True))
        self.assertIn('2025-01-02', message)
        self.assertNotIn('Old rejection', message)
        self.assertEqual(runner.refresh(feed())['downloaded'], 0)
        extended = feed(retry_count=2)
        store.configure_retries(extended)
        self.assertEqual(runner.refresh(extended)['downloaded'], 1)
        migration.clear()
        restarted = self.engine.HistoryStore(legacy, log=log)
        self.assertEqual(migration, [])
        public, = restarted.query()['items']
        row, = self.stored_downloads(restarted)
        self.assertEqual((public['id'], row['attempts']), (42, 3))

    def test_atomic_reservation_allows_only_one_concurrent_submitter(self):
        barrier = threading.Barrier(8)
        def reserve(index):
            store = self.engine.HistoryStore(self.db)
            barrier.wait()
            return store.prepare(feed(id=str(index)), {'title': 'Same'}, 'https://torrent.invalid/shared')
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(reserve, range(8)))
        self.assertEqual(sum(value is not None for value in values), 1)
        self.assertEqual(len(self.stored_downloads()), 1)
        self.assertEqual(self.store.query()['total'], 0)

    def test_concurrent_first_open_recovers_from_busy_journal_mode_change(self):
        database = self.db.with_name('new.sqlite3')
        opening = threading.Event()

        class ShortWaitStore(self.engine.HistoryStore):
            @contextmanager
            def _connection(self):
                with super()._connection() as connection:
                    connection.execute('PRAGMA busy_timeout=5')
                    opening.set()
                    yield connection

        with closing(sqlite3.connect(database)) as reader, concurrent.futures.ThreadPoolExecutor(2) as pool:
            reader.execute('BEGIN')
            reader.execute('SELECT count(*) FROM sqlite_schema').fetchone()
            first = pool.submit(ShortWaitStore, database)
            self.assertTrue(opening.wait(5))
            second = pool.submit(self.engine.HistoryStore, database)
            # Keep the new database open long enough for the first WAL switch
            # to encounter SQLITE_BUSY, as competing first opens can do.
            time.sleep(0.1)
            reader.rollback()
            for worker in (first, second):
                self.assertEqual(worker.result().counts()['total'], 0)

    def test_hash_claim_is_atomic_across_feeds_urls_and_downloaders(self):
        barrier = threading.Barrier(6, timeout=10)
        submitted = []

        def refresh(idx):
            config = feed(id=str(idx), downloader='client-' + str(idx))
            item = {'title': str(idx), 'enclosure': 'https://torrent.invalid/' + str(idx)}
            store = self.engine.HistoryStore(self.db)

            def submit(config, item, url):
                barrier.wait()
                store.claim_hash(url, 'ab' * 20 if idx % 2 else 'AB' * 20)
                submitted.append(config['downloader'])
                return config['downloader'], 'downloader-local-id'

            return self.engine.RssEngine(store, lambda config: [item], submit).refresh(config)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(refresh, range(6)))
        self.assertEqual(len(submitted), 1)
        self.assertEqual(sum(r['downloaded'] for r in results), 1)
        self.assertEqual(sum(r['duplicate'] for r in results), 5)
        restarted = self.engine.HistoryStore(self.db)
        self.assertEqual(restarted.query()['total'], 1)
        self.assertEqual(restarted.query()['items'][0]['torrent_hash'], 'ab' * 20)
        for idx in range(6):
            self.assertIsNone(restarted.prepare(feed(), {'title': 'New name'}, 'https://torrent.invalid/' + str(idx)))

    def test_changed_url_remains_blocked_after_crash_or_uncertain_result(self):
        for i, status in enumerate(('submitting', 'uncertain')):
            with self.subTest(status=status):
                torrent_hash = ('a' if i == 0 else 'b') * 40
                owner = 'https://torrent.invalid/' + status
                alias = owner + '?replacement=1'
                item = {'title': 'Mirror', 'enclosure': alias}
                row = self.store.prepare(feed(), item, owner)
                self.store.claim_hash(owner, torrent_hash)
                if status == 'uncertain':
                    self.store.fail(row, 'Lost response', uncertain=True)
                restarted = self.engine.HistoryStore(self.db)
                def submit(config, item, url):
                    restarted.claim_hash(url, torrent_hash)
                    return 'other-instance', torrent_hash
                result = self.engine.RssEngine(restarted, lambda config: [item], submit).refresh(feed(id='other'))
                self.assertEqual(result['duplicate'], 1)
                self.assertEqual(sum(r['status'] == status for r in self.stored_downloads(restarted)), 1)
                self.assertEqual(restarted.query()['total'], 0)

    def test_alias_from_other_feed_cannot_take_over_failed_hash(self):
        item = {'title': 'Mirror', 'enclosure': 'https://torrent.invalid/alias'}
        owner = 'https://torrent.invalid/first'
        row = self.store.prepare(feed(), item, owner)
        self.store.claim_hash(owner, 'cd' * 20)

        def submit(config, item, url):
            self.store.claim_hash(url, 'cd' * 20)
            return config['downloader'], 'cd' * 20

        config = feed(id='mirror', downloader='other')
        runner = self.engine.RssEngine(self.store, lambda config: [item], submit)
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.assertIsNone(self.store.prepare(config, item, item['enclosure']))
        self.store.fail(row, 'Explicit rejection')
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.now.return_value = '2026-02-01T00:00:00+00:00'
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.assertEqual([r['status'] for r in self.stored_downloads()], ['failed'])
        self.assertEqual(self.store.query()['total'], 0)

    def test_new_signed_urls_share_failed_hash_budget_and_update_pending_url(self):
        config = feed(retry_count=1, retry_interval_minutes=2)
        submitted = []
        items = []
        def submit(config, item, url):
            self.store.claim_hash(url, 'ab' * 20)
            submitted.append(url)
            raise self.engine.SubmissionRejected()
        def signed(signature):
            return {'title': 'Show', 'link': 'https://example.invalid/show?sig=' + signature}
        runner = self.engine.RssEngine(self.store, lambda _: items, submit)
        items[:] = [signed('one'), signed('two')]
        self.assertEqual(runner.refresh(config)['failed'], 1)
        row, = self.stored_downloads()
        self.assertEqual((row['attempts'], row['url']), (1, signed('two')['link']))
        items[:] = [signed('one')]
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.now.return_value = '2026-01-01T00:02:00+00:00'
        self.assertEqual(runner.retry_due(config)['failed'], 1)
        items[:] = [signed('three')]
        self.now.return_value = '2026-01-02T00:00:00+00:00'
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.assertEqual(runner.retry_due(config)['failed'], 0)
        self.assertEqual(submitted, [signed('one')['link'], signed('two')['link']])
        row, = self.stored_downloads()
        self.assertEqual((row['attempts'], row['next_retry_at']), (2, None))

    def test_detail_id_survives_url_rotation_restart_and_forgetting(self):
        config = feed()
        first = 'https://rss.invalid/download.php?downhash=first'
        second = 'https://rss.invalid/download.php?downhash=second'
        entry = {'title': 'Release', 'link': 'https://rss.invalid/details.php?id=123'}
        owner = self.store.prepare(config, entry, first)
        self.store.claim_hash(first, 'ab' * 20)
        self.store.finish(owner, 'qB', 'ab' * 20)
        store = self.engine.HistoryStore(self.db)
        calls = []
        def fetch_torrent(feed, item, url):
            calls.append(url)
            raise self.engine.SubmissionRejected()
        runner = self.engine.RssEngine(store, lambda _: [dict(entry, enclosure=second)], fetch_torrent)
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.assertEqual(runner.retry_due(config)['seen'], 0)
        self.assertEqual((calls, store.query()['total']), ([], 1))
        self.assertEqual(store.delete_history(owner), 1)
        self.assertEqual(runner.refresh(config)['failed'], 1)
        self.assertEqual(calls, [second])

    def test_legacy_success_learns_detail_from_known_url_or_verified_hash_alias(self):
        for identity, mode in enumerate(('original', 'known-alias', 'new-alias'), 1):
            with self.subTest(mode=mode):
                entry = {'title': 'Same title', 'link': f'https://rss.invalid/details.php?id={identity}'}
                original = f'https://rss.invalid/download.php?downhash=old{identity}'
                renewed = original + '-renewed'
                digest = str(identity) * 40
                record = self.store.prepare(feed(), {'title': 'Same title'}, original)
                self.store.claim_hash(original, digest)
                self.store.finish(record, 'qB', digest)
                if mode != 'original':
                    item = entry if mode == 'new-alias' else {'title': 'Same title'}
                    self.store.prepare(feed(), item, renewed)
                    with self.assertRaises(self.engine.DuplicateTorrent):
                        self.store.claim_hash(renewed, digest)
                known = original if mode == 'original' else renewed
                self.assertIsNone(self.store.prepare(feed(), entry, known))
                self.assertIsNone(self.store.prepare(feed(), entry, renewed + '-again'))
                self.assertEqual(self.store.query()['total'], identity)

    def test_legacy_success_supersedes_a_rotated_url_waiting_for_metadata_retry(self):
        first, second = ('https://rss.invalid/download.php?downhash=' + key for key in ('old', 'new'))
        entry = {'title': 'Release', 'link': 'https://rss.invalid/details.php?id=77'}
        original = self.store.prepare(feed(), {'title': 'Release'}, first)
        self.store.finish(original, 'qB', 'ab' * 20)
        failed = self.store.prepare(feed(), entry, second)
        self.store.fail(failed, 'test failure')
        self.assertIsNone(self.store.prepare(feed(), entry, first))
        failure, = [row for row in self.stored_downloads() if row['id'] == failed]
        self.assertIsNone(failure['next_retry_at'])
        self.now.return_value = '2026-02-01T00:00:00+00:00'
        self.assertIsNone(self.store.prepare(feed(), entry, second + '-again'))
        self.assertEqual(self.store.due_items(feed()), [])

    def test_rotating_url_uses_latest_link_with_original_pre_hash_retry_budget(self):
        config = feed(retry_count=1, retry_interval_minutes=1)
        entry = {'title': 'Release', 'link': 'https://rss.invalid/details.php?id=321'}
        first = 'https://rss.invalid/download.php?downhash=first'
        second = 'https://rss.invalid/download.php?downhash=second'
        record = self.store.prepare(config, entry, first)
        self.store.fail(record, 'test failure')
        self.assertIsNone(self.store.prepare(config, entry, second))
        self.now.return_value = '2026-01-01T00:01:00+00:00'
        calls = []
        def submit(feed, item, url):
            calls.append(url)
            raise self.engine.SubmissionRejected()
        runner = self.engine.RssEngine(self.store, lambda _: [], submit)
        self.assertEqual(runner.retry_due(config)['failed'], 1)
        self.assertEqual(calls, [second])
        self.assertIsNone(self.store.prepare(config, entry, second + '-again'))
        self.assertEqual(len(self.stored_downloads()), 1)
        self.assertEqual(self.store.query()['total'], 0)

    def test_unrelated_links_and_distinct_detail_ids_do_not_deduplicate_by_title(self):
        config = feed()
        for n, link in enumerate(('https://rss.invalid/details.php?id=1', 'https://rss.invalid/details.php?id=2',
                                  'https://rss.invalid/', 'https://rss.invalid/',
                                  'https://other.invalid/details.php?id=1', 'https://other.invalid/details.php?id=1')):
            url = f'https://rss.invalid/download.php?downhash={n}'
            record = self.store.prepare(config, {'title': 'Release', 'link': link}, url)
            self.assertIsNotNone(record)
            self.store.finish(record, 'qB', str(n) * 40)

    def test_same_detail_page_can_publish_a_replacement_with_a_different_size(self):
        entry = {'title': 'Release', 'link': 'https://rss.invalid/details.php?id=77', 'size': 2048}
        original = self.store.prepare(feed(), entry, 'https://rss.invalid/download.php?downhash=old')
        self.store.finish(original, 'qB', 'ab' * 20)
        replacement = self.store.prepare(feed(), dict(entry, size=4096), 'https://rss.invalid/download.php?downhash=new')
        self.assertIsNotNone(replacement)

    def test_inflight_retry_keeps_previous_hash_reserved_before_metadata_fetch(self):
        url = 'https://torrent.invalid/original'
        alias = 'https://torrent.invalid/alias'
        row = self.store.prepare(feed(), {'title': 'Show'}, url)
        self.store.claim_hash(url, 'ab' * 20)
        self.store.fail(row, 'Offline')
        self.now.return_value = '2026-01-01T00:10:00+00:00'
        self.assertEqual(self.store.prepare(feed(), {'title': 'Show'}, url), row)
        self.store.prepare(feed(), {'title': 'Alias'}, alias)
        with self.assertRaises(self.engine.DuplicateTorrent):
            self.store.claim_hash(alias, 'ab' * 20)
        self.store.claim_hash(url, 'ab' * 20)
        self.store.finish(row, 'qB', 'ab' * 20)
        self.assertEqual(self.store.query(status='success')['total'], 1)

    def test_stale_engine_does_not_fetch_reconcile_or_process_later_items(self):
        items = [{'title': str(i), 'link': 'https://torrent.invalid/' + str(i)} for i in range(2)]
        current = [True]
        def submit(*args):
            current[0] = False
            return 'qB', 'abc'
        runner = self.engine.RssEngine(self.store, lambda _: items, submit, current=lambda: current[0])
        self.assertEqual(runner.refresh(feed())['downloaded'], 1)
        self.assertEqual(runner.refresh(feed(), fetch=lambda _: self.fail('old fetch'))['seen'], 0)
        self.assertEqual(runner.retry_due(feed())['seen'], 0)
        self.assertEqual(self.store.query()['total'], 1)

    def test_forget_torrent_releases_signed_aliases_and_legacy_rows_only(self):
        config = feed()
        first, retired, alias, mirror, unrelated = [
            'https://t.invalid/?key=' + key for key in ('one', 'old', 'alias', 'mirror', 'other')]
        item = {'title': 'Same title'}
        digest = 'ab' * 20
        owner = self.store.prepare(config, item, retired)
        self.store.claim_hash(retired, digest)
        self.store.fail(owner, 'Unavailable')
        self.store.prepare(config, item, first)
        with self.assertRaises(self.engine.DuplicateTorrent):
            self.store.claim_hash(first, digest)
        # An alias from a retry can identify the torrent even when its row has no hash.
        child = self.store.prepare(config, item, alias)
        self.store.fail(child, 'Unavailable')
        self.now.return_value = '2026-01-02T00:00:00+00:00'
        self.assertEqual(self.store.prepare(config, item, alias), child)
        with self.assertRaises(self.engine.DuplicateTorrent):
            self.store.claim_hash(alias, digest)
        legacy = self.store.prepare(config, item, mirror)
        self.store.finish(legacy, 'Qb', '  ' + digest.upper() + '  ')
        keep = self.store.prepare(config, item, unrelated)
        self.store.fail(keep, 'Other failure')
        self.assertEqual(self.store.delete_history(child), 3)
        remaining, = self.stored_downloads()
        self.assertEqual((remaining['id'], remaining['attempts'], remaining['message']), (keep, 1, 'Other failure'))
        self.assertEqual(self.store.query()['total'], 0)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM duplicate_urls').fetchone()[0], 0)
        submissions = []
        def submit(config, item, url):
            self.store.claim_hash(url, digest)
            submissions.append(url)
            return 'Qb', digest
        items = [dict(item, link=url) for url in (retired, first, alias, mirror, retired)]
        runner = self.engine.RssEngine(self.store, lambda _: items, submit)
        result = runner.refresh(config)
        self.assertEqual((result['downloaded'], result['duplicate'], submissions), (1, 4, [retired]))
        for old_id in (child, owner, legacy):
            self.assertEqual(self.store.delete_history(old_id), 0)
        self.assertEqual(len(self.stored_downloads()), 2)
        self.assertEqual(self.store.query()['total'], 1)

    def test_delete_while_submitting_and_after_interrupted_submission(self):
        item = {'title': 'Active', 'link': 'https://t.invalid/active'}
        started, release = threading.Event(), threading.Event()
        def submit(config, item, url):
            self.store.claim_hash(url, 'ff' * 20)
            started.set()
            release.wait(5)
            return 'Qb', 'ff' * 20
        runner = self.engine.RssEngine(self.store, lambda _: [item], submit)
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            job = pool.submit(runner.refresh, feed())
            try:
                self.assertTrue(started.wait(5))
                active, = self.stored_downloads()
                other = self.engine.HistoryStore(self.db)
                with self.assertRaises(self.engine.HistoryBusy):
                    other.delete_history(active['id'])
                interrupted = other.prepare(feed(), item, 'https://t.invalid/interrupted')
                self.assertEqual(other.delete_history(interrupted), 1)
            finally:
                release.set()
            self.assertEqual(job.result(5)['downloaded'], 1)
        self.assertEqual(self.store.delete_history(active['id']), 1)

    def test_crashed_process_releases_live_guard_without_waiting(self):
        url = 'https://t.invalid/interrupted'
        identifier = self.store.prepare(feed(), {'title': 'Interrupted'}, url)
        worker = """import sys
from engine import HistoryStore
with HistoryStore(sys.argv[1]).processing(int(sys.argv[2])) as active:
    print(int(active), flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, '-c', worker, str(self.db), str(identifier)], cwd=ENGINE.parent,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
            try:
                self.assertEqual(process.stdout.readline().strip(), '1')
                with self.assertRaises(self.engine.HistoryBusy):
                    self.store.delete_history(identifier)
            finally:
                process.kill()
                process.communicate(timeout=5)
        self.assertEqual(self.store.delete_history(identifier), 1)
        self.assertIsNotNone(self.store.prepare(feed(), {'title': 'Fresh'}, url))

    def test_stale_due_item_cannot_claim_a_new_record_at_the_same_url(self):
        config, url = feed(), 'https://t.invalid/retry'
        item = {'title': 'Item'}
        original = self.store.prepare(config, item, url)
        self.store.fail(original, 'Offline')
        self.now.return_value = '2026-01-02T00:00:00+00:00'
        stale, = self.store.due_items(config)
        self.assertEqual(self.store.delete_history(original), 1)
        replacement = self.store.prepare(config, item, url)
        self.store.fail(replacement, 'Offline again')
        self.now.return_value = '2026-01-03T00:00:00+00:00'
        self.assertIsNone(self.store.prepare(config, stale, url, rediscovered=False))
        fresh, = self.store.due_items(config)
        self.assertEqual(self.store.prepare(config, fresh, url, rediscovered=False), replacement)

    def test_upgraded_duplicate_failed_hashes_allow_single_owner_to_recover(self):
        urls = ['https://torrent.invalid/' + name for name in ('first', 'mirror')]
        for url in urls:
            row = self.store.prepare(feed(), {'title': 'Old'}, url)
            self.store.fail(row, 'Old failure')
        # 1.1.2 allowed different signed links to reach the downloader after
        # a definite rejection; both historical rows can possess the same hash.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE downloads SET torrent_hash=?", ('ac' * 20,))
        self.now.return_value = '2026-01-01T00:10:00+00:00'
        self.assertIsNone(self.store.prepare(feed(), {'title': 'Mirror'}, urls[1]))
        def submit(config, item, url):
            self.store.claim_hash(url, 'ac' * 20)
            return 'qB', 'ac' * 20
        result = self.engine.RssEngine(self.store, lambda _: [], submit).retry_due(feed())
        self.assertEqual(result['downloaded'], 1)
        self.assertEqual(self.store.query()['total'], 1)
        rows = self.stored_downloads()
        recovered, = [row for row in rows if row['status'] == 'success']
        self.assertEqual(recovered['url'], urls[0])
        self.assertEqual(sorted(row['attempts'] for row in rows), [1, 2])

    def test_upgrade_recognizes_multiple_legacy_successes_with_same_hash(self):
        item = {'title': 'Original'}
        for url in ('https://torrent.invalid/old-a', 'https://torrent.invalid/old-b'):
            row = self.store.prepare(feed(), item, url)
            # 1.0.1 only stored the returned hash after a successful submission.
            self.store.finish(row, 'qB', 'EF' * 20)
        restarted = self.engine.HistoryStore(self.db)
        item = {'title': 'Renamed', 'enclosure': 'https://torrent.invalid/new-url'}
        def submit(config, item, url):
            restarted.claim_hash(url, 'ef' * 20)
            return config['downloader'], 'ef' * 20
        result = self.engine.RssEngine(restarted, lambda config: [item], submit).refresh(feed())
        self.assertEqual(result['duplicate'], 1)
        self.assertEqual(restarted.query()['total'], 2)
        self.assertEqual(restarted.query(status='success')['total'], 2)

    def test_unavailable_hash_history_rejects_before_submission(self):
        item = {'title': 'One', 'enclosure': 'https://torrent.invalid/one'}
        archive = self.db.with_name('offline-history.sqlite3')

        def submit(config, item, url):
            self.db.rename(archive)
            self.db.mkdir()
            try:
                self.store.claim_hash(url, 'aa' * 20)
            finally:
                self.db.rmdir()
                archive.rename(self.db)
            return 'qB', 'aa' * 20

        result = self.engine.RssEngine(self.store, lambda config: [item], submit).refresh(feed())
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['uncertain'], 0)
        self.assertIsNone(self.store.prepare(feed(), item, item['enclosure']))
        self.assertIn('无法保存种子哈希', self.stored_downloads()[0]['message'])

    def test_query_paginates_filters_and_binds_search_parameters(self):
        for title in ('First', 'Second', "literal %_' OR 1=1--"):
            row = self.store.prepare(feed(), {'title': title}, 'https://torrent.invalid/' + str(len(title)))
            self.store.finish(row, 'qB', title)
        page = self.store.query(page=2, page_size=1)
        self.assertEqual(page['total'], 3)
        self.assertEqual(len(page['items']), 1)
        self.assertEqual(page['items'][0]['title'], 'Second')
        self.assertEqual(self.store.query(search="%_' OR 1=1--")['total'], 1)
        self.assertEqual(self.store.query(feed_id='missing')['total'], 0)
        self.assertEqual(self.store.query(status='failed')['total'], 0)
        for page, size in ((0, 1), (True, 1), (1, 0), (1, 201)):
            with self.assertRaises(ValueError):
                self.store.query(page=page, page_size=size)

    def test_blacklist_wins_and_white_keywords_are_literal_case_insensitive_or(self):
        items = [
            {'title': 'Show S01 CAM', 'enclosure': 'https://torrent.invalid/black'},
            {'title': 'Other', 'description': '<p>H&amp;M [1080p]</p>', 'enclosure': 'https://torrent.invalid/match'},
            {'title': 'Other', 'enclosure': 'https://torrent.invalid/filter'},
        ]
        submitted = []
        def submit(config, item, url):
            submitted.append(url)
            return 'qB', 'hash'
        engine = self.engine.RssEngine(self.store, lambda config: items, submit)
        result = engine.refresh(feed(whitelist=['SHOW', 'H&M [1080p]'], blacklist=['cam']))
        self.assertEqual(submitted, ['https://torrent.invalid/match'])
        self.assertEqual(result['downloaded'], 1)
        self.assertEqual(result['filtered'], 2)

    def test_same_title_different_links_download_but_same_link_is_skipped(self):
        items = [{'title': 'same', 'enclosure': 'https://torrent.invalid/a'},
                 {'title': 'same', 'enclosure': 'https://torrent.invalid/b'},
                 {'title': 'renamed', 'enclosure': 'https://torrent.invalid/a'}]
        submitted = []
        def submit(config, item, url):
            torrent_hash = hashlib.sha1(url.encode()).hexdigest()
            self.store.claim_hash(url, torrent_hash)
            submitted.append(url)
            return config['downloader'], torrent_hash

        engine = self.engine.RssEngine(self.store, lambda config: items, submit)
        result = engine.refresh(feed())
        self.assertEqual(len(submitted), 2)
        self.assertEqual(result['duplicate'], 1)
        self.assertEqual(self.store.query()['total'], 2)

    def test_submission_claim_is_committed_before_downloader_is_called(self):
        item = {'title': 'One', 'enclosure': 'https://torrent.invalid/one'}
        def submit(config, item, url):
            self.assertIsNone(self.engine.HistoryStore(self.db).prepare(config, item, url))
            self.assertEqual(self.stored_downloads()[0]['status'], 'submitting')
            self.assertEqual(self.store.query()['total'], 0)
            return 'qB', 'one'
        result = self.engine.RssEngine(self.store, lambda config: [item], submit).refresh(feed())
        self.assertEqual(result['downloaded'], 1)

    def test_unavailable_history_database_prevents_any_downloader_request(self):
        self.db.unlink()
        self.db.mkdir()
        calls = []
        item = {'title': 'One', 'enclosure': 'https://torrent.invalid/one'}
        result = self.engine.RssEngine(self.store, lambda config: [item],
                                      lambda *args: calls.append(args)).refresh(feed())
        self.assertEqual(calls, [])
        self.assertEqual(result['failed'], 1)

    def test_result_persistence_failure_keeps_durable_claim_for_later_process(self):
        archive = self.db.with_name('offline-history.sqlite3')
        item = {'title': 'One', 'enclosure': 'https://torrent.invalid/one'}
        def submit(config, item, url):
            # Simulate the DB becoming inaccessible after an external acceptance.
            self.db.rename(archive)
            self.db.mkdir()
            return 'qB', 'accepted-hash'
        result = self.engine.RssEngine(self.store, lambda config: [item], submit).refresh(feed())
        self.assertEqual(result['uncertain'], 1)
        self.assertEqual(result['downloaded'], 0)
        self.db.rmdir()
        archive.rename(self.db)
        restarted = self.engine.HistoryStore(self.db)
        self.assertEqual(self.stored_downloads(restarted)[0]['status'], 'submitting')
        self.assertEqual(restarted.query()['total'], 0)
        self.assertIsNone(restarted.prepare(feed(), item, item['enclosure']))

    def test_failures_do_not_block_later_items_and_unknown_results_are_not_retried(self):
        items = [{'title': name, 'enclosure': 'https://torrent.invalid/' + name}
                 for name in ('reject', 'unknown', 'ok')]
        calls = []
        def submit(config, item, url):
            calls.append(item['title'])
            if item['title'] == 'reject':
                raise self.engine.SubmissionRejected('Rejected secret URL')
            if item['title'] == 'unknown':
                raise TimeoutError('secret URL timeout')
            return 'qB', 'ok-hash'
        engine = self.engine.RssEngine(self.store, lambda config: items, submit)
        result = engine.refresh(feed())
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['uncertain'], 1)
        self.assertEqual(result['downloaded'], 1)
        engine.refresh(feed())
        self.assertEqual(calls, ['reject', 'unknown', 'ok'])
        self.now.return_value = '2026-01-02T00:00:00+00:00'
        engine.retry_due(feed())
        self.assertEqual(calls, ['reject', 'unknown', 'ok', 'reject'])
        self.assertEqual([r['title'] for r in self.store.query()['items']], ['ok'])
        for row in self.stored_downloads():
            self.assertNotIn('secret', row['message'])

    def test_invalid_downloader_result_is_uncertain_never_success(self):
        item = {'title': 'Bad result', 'link': 'magnet:?xt=urn:btih:ABC'}
        for result in (None, ('qB', None), ('', 'hash')):
            with self.subTest(result=result):
                store = self.engine.HistoryStore(Path(self.temp.name) / (str(id(result)) + '.sqlite3'))
                counters = self.engine.RssEngine(store, lambda config: [item], lambda *args: result).refresh(feed())
                self.assertEqual(counters['uncertain'], 1)
                self.assertEqual(self.stored_downloads(store)[0]['status'], 'uncertain')
                self.assertEqual(store.query()['total'], 0)

    def test_bad_links_and_items_are_ignored_without_submission(self):
        items = [None, {}, {'title': 'bad', 'link': 'file:///etc/passwd'},
                 {'title': '', 'enclosure': 'https://torrent.invalid/a'}]
        calls = []
        result = self.engine.RssEngine(self.store, lambda config: items,
                                      lambda *args: calls.append(args)).refresh(feed())
        self.assertEqual(calls, [])
        self.assertEqual(result['invalid'], 4)

    def test_fetch_failure_returns_safe_counters_and_disabled_feed_does_not_fetch(self):
        def fetch(config):
            raise RuntimeError('secret URL')
        engine = self.engine.RssEngine(self.store, fetch, lambda *args: None)
        self.assertEqual(engine.refresh(feed())['fetch_failed'], 1)
        calls = []
        disabled = self.engine.RssEngine(self.store, lambda config: calls.append(config), lambda *args: None)
        self.assertEqual(disabled.refresh(feed(enabled=False))['seen'], 0)
        self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()
