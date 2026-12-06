import concurrent.futures
from contextlib import closing, contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest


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
        self.assertEqual(item['url'], 'https://torrent.invalid/a?key=a+b%2B')
        self.assertEqual(item['title'], 'One')
        self.assertEqual(item['attempts'], 1)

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
        retried = self.engine.HistoryStore(self.db).prepare(feed(), {'title': 'Retry'}, url)
        self.assertEqual(retried, row)
        self.store.finish(retried, 'qB', 'retry-hash')
        self.assertEqual(self.store.query()['items'][0]['attempts'], 2)

    def test_atomic_reservation_allows_only_one_concurrent_submitter(self):
        barrier = threading.Barrier(8)
        def reserve(index):
            store = self.engine.HistoryStore(self.db)
            barrier.wait()
            return store.prepare(feed(id=str(index)), {'title': 'Same'}, 'https://torrent.invalid/shared')
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(reserve, range(8)))
        self.assertEqual(sum(value is not None for value in values), 1)
        self.assertEqual(self.store.query()['total'], 1)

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
                self.assertEqual(restarted.query(status=status)['total'], 1)

    def test_alias_skipped_during_submission_can_take_over_after_definite_rejection(self):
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
        self.assertEqual(runner.refresh(config)['downloaded'], 1)
        self.assertEqual(runner.refresh(config)['duplicate'], 1)
        self.assertEqual(self.store.query(status='failed')['total'], 1)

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
        self.assertIsNotNone(self.store.prepare(feed(), item, item['enclosure']))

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
            self.assertEqual(self.engine.HistoryStore(self.db).query()['items'][0]['status'], 'submitting')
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
        self.assertEqual(restarted.query()['items'][0]['status'], 'submitting')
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
        self.assertEqual(calls, ['reject', 'unknown', 'ok', 'reject'])
        self.assertNotIn('secret', json.dumps(self.store.query()['items']))

    def test_invalid_downloader_result_is_uncertain_never_success(self):
        item = {'title': 'Bad result', 'link': 'magnet:?xt=urn:btih:ABC'}
        for result in (None, ('qB', None), ('', 'hash')):
            with self.subTest(result=result):
                store = self.engine.HistoryStore(Path(self.temp.name) / (str(id(result)) + '.sqlite3'))
                counters = self.engine.RssEngine(store, lambda config: [item], lambda *args: result).refresh(feed())
                self.assertEqual(counters['uncertain'], 1)
                self.assertEqual(store.query()['items'][0]['status'], 'uncertain')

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
