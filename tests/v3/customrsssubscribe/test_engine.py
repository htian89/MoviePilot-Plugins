import concurrent.futures
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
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
        engine = self.engine.RssEngine(self.store, lambda config: items,
                                      lambda config, item, url: (submitted.append(url) or ('qB', 'hash')))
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
