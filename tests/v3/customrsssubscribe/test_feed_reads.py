import concurrent.futures
import importlib
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch


PACKAGE = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe'


class FeedReadTests(unittest.TestCase):
    def setUp(self):
        name = '_customrss_read_tests'
        package = types.ModuleType(name)
        package.__path__ = [str(PACKAGE)]
        self.enterContext(patch.dict(sys.modules, {name: package}))
        engine = importlib.import_module(name + '.engine')
        reads = importlib.import_module(name + '.feed_reads')
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = engine.HistoryStore(Path(directory) / 'history.sqlite3')
        self.reads = reads.FeedReads(self.store)
        self.skipped = engine.SKIPPED_READ
        self.config, = engine.parse_feeds([{
            'id': 'news', 'url': 'https://news.invalid/?key=my-private-key',
            'name': 'News', 'downloader': 'qB', 'retry_count': 1, 'retry_interval_minutes': 3}])
        self.clock = self.enterContext(patch.object(reads, '_now', return_value='2026-01-01T00:00:00+00:00'))
        self.reads.configure([self.config])

    def test_third_consecutive_failure_across_retry_restart_and_new_cycle(self):
        events = []
        def on_event(feed, event, title, detail, downloader):
            failures = sum(len(row['attempt_log']) for row in self.store.query()['items'])
            events.append((feed['id'], event, detail, failures))

        reads = type(self.reads)(self.store, on_event=on_event)
        self.assertIs(reads.read(self.config, lambda _: None), False)
        self.assertIs(reads.read(self.config, lambda _: self.fail('not due'), retry_only=True), self.skipped)
        self.clock.return_value = '2026-01-01T00:03:00+00:00'
        self.assertIs(reads.read(self.config, lambda _: False, retry_only=True), False)
        self.assertEqual(events, [])
        reads.configure([])
        reads = type(self.reads)(type(self.store)(self.store.path), on_event=on_event)
        reads.configure([self.config])
        self.assertIs(reads.read(self.config, lambda _: False), False)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][:2], ('news', 'RSS 读取失败'))
        self.assertIn('连续失败 3 次', events[0][2])
        self.assertEqual(events[0][3], 3)

    def test_sources_count_independently_and_empty_success_resets_the_streak(self):
        feed = dict(self.config, retry_count=0)
        other = dict(feed, id='other')
        events = []
        reads = type(self.reads)(self.store, on_event=lambda f, *args: events.append(f['id']))
        reads.configure([feed, other])
        for f in (feed, other, feed, other):
            reads.read(f, lambda _: False)
        self.assertEqual(events, [])
        reads.read(feed, lambda _: [])
        reads.read(other, lambda _: False)
        self.assertEqual(events, ['other'])
        for _ in range(3):
            reads.read(feed, lambda _: False)
        self.assertEqual(events, ['other', 'news'])
        for _ in range(3):
            reads.read(feed, lambda _: False)
        self.assertEqual(events, ['other', 'news', 'news'])


    def test_expired_read_uses_completion_deadline_and_keeps_earlier_failed_cycles(self):
        def expire(_):
            self.clock.return_value = '2026-01-01T00:05:04+00:00'
        self.assertIs(self.reads.read(self.config, expire), False)
        first, = self.store.query()['items']
        self.assertEqual(first['next_retry_at'], '2026-01-01T00:08:04+00:00')
        self.assertIn('过期', first['message'])
        self.assertNotIn('my-private-key', str(first))
        self.reads.configure([dict(self.config, retry_interval_minutes=2)])
        self.clock.return_value = '2026-01-01T00:07:03+00:00'
        self.assertIs(self.reads.read(self.config, lambda _: self.fail('too early')), self.skipped)
        self.clock.return_value = '2026-01-01T00:07:04+00:00'
        self.assertIs(self.reads.read(self.config, lambda _: False, retry_only=True), False)
        self.assertIs(self.reads.read(self.config, lambda _: self.fail('spent'), retry_only=True), self.skipped)
        self.assertIs(self.reads.read(self.config, lambda _: False), False)
        latest, previous = self.store.query()['items']
        self.assertEqual([e['attempt'] for e in latest['attempt_log']], [1])
        self.assertEqual([e['attempt'] for e in previous['attempt_log']], [1, 2])
        self.assertIsNone(previous['next_retry_at'])

    def test_concurrent_read_and_changed_source_discard_stale_results(self):
        started = threading.Event()
        release = threading.Event()
        self.reads = type(self.reads)(self.store, on_event=lambda *args: self.fail('stale RSS notification'))
        def fetch(_):
            started.set()
            self.assertTrue(release.wait(5))
            return False
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.reads.read, self.config, fetch)
            self.assertTrue(started.wait(5))
            self.assertIs(self.reads.read(self.config, lambda _: self.fail('concurrent read')), self.skipped)
            changed = dict(self.config, url='https://other.invalid/rss')
            self.reads.configure([changed])
            release.set()
            self.assertIs(worker.result(5), self.skipped)
        self.assertEqual(self.reads.read(changed, lambda _: []), [])
        self.assertEqual(self.store.query()['total'], 0)

    def test_deleting_feed_history_cancels_only_its_inflight_retry(self):
        seed = self.store.prepare(self.config, {'title': 'Seed'}, 'https://news.invalid/seed')
        self.store.fail(seed, 'Seed failed')
        self.assertIs(self.reads.read(self.config, lambda _: False), False)
        history, = self.store.query(search='RSS 读取')['items']
        self.clock.return_value = '2026-01-01T00:03:00+00:00'
        def delete_during_retry(_):
            self.assertEqual(self.store.delete_history(history['id']), 1)
            return [{'title': 'Stale'}]
        self.assertIs(self.reads.read(self.config, delete_during_retry, retry_only=True), self.skipped)
        self.assertIs(self.reads.read(self.config, lambda _: self.fail('unexpected retry'), retry_only=True), self.skipped)
        self.assertEqual(self.reads.read(self.config, lambda _: ['new']), ['new'])
        remaining, = self.store.query()['items']
        self.assertEqual((remaining['id'], len(remaining['attempt_log'])), (seed, 1))
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM download_failures').fetchone()[0], 1)

    def test_deleting_a_spent_cycle_keeps_new_normal_poll_in_flight(self):
        self.reads.configure([dict(self.config, retry_count=0)])
        self.assertIs(self.reads.read(self.config, lambda _: False), False)
        history, = self.store.query()['items']
        def delete_previous(_):
            self.store.delete_history(history['id'])
            return ['new']
        self.assertEqual(self.reads.read(self.config, delete_previous), ['new'])

    def test_interrupted_read_recovers_after_restart_and_old_worker_cannot_overwrite_it(self):
        started = threading.Event()
        release = threading.Event()
        def wait_for_restart(_):
            started.set()
            self.assertTrue(release.wait(5))
            return [{'title': 'Late'}]
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            old = pool.submit(self.reads.read, self.config, wait_for_restart)
            self.assertTrue(started.wait(5))
            restarted = type(self.reads)(self.store)
            restarted.configure([self.config])
            self.clock.return_value = '2026-01-02T00:00:00+00:00'
            self.assertIs(restarted.read(self.config, lambda _: False), False)
            release.set()
            self.assertIs(old.result(5), self.skipped)
        row, = self.store.query()['items']
        self.assertEqual((row['status'], row['attempts']), ('failed', 1))


if __name__ == '__main__':
    unittest.main()
