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
        self.logs = []
        self.reads = reads.FeedReads(self.store, log=lambda f, m, **kwargs: self.logs.append(m))
        self.skipped = engine.SKIPPED_READ
        self.config, = engine.parse_feeds([{
            'id': 'news', 'url': 'https://news.invalid/?key=my-private-key',
            'name': 'News', 'downloader': 'qB', 'retry_count': 1, 'retry_interval_minutes': 3}])
        self.clock = self.enterContext(patch.object(reads, '_now', return_value='2026-01-01T00:00:00+00:00'))
        self.reads.configure([self.config])

    def test_third_consecutive_failure_across_retry_restart_and_new_cycle(self):
        events = []
        def on_event(feed, event, title, detail, downloader):
            with self.store._connection() as db:
                failures = db.execute('SELECT failure_streak FROM rss_reads WHERE enabled=1').fetchone()[0]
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


    def test_failures_exhausting_budget_start_new_cycle_and_log_once_per_actual_read(self):
        def expire(_):
            self.clock.return_value = '2026-01-01T00:05:04+00:00'
        self.assertIs(self.reads.read(self.config, expire), False)
        with self.store._connection() as db:
            first = db.execute('SELECT * FROM rss_reads').fetchone()
        self.assertEqual(first['next_retry_at'], '2026-01-01T00:08:04+00:00')
        self.assertIn('过期', self.logs[-1])
        self.reads.configure([dict(self.config, retry_interval_minutes=2)])
        self.clock.return_value = '2026-01-01T00:07:03+00:00'
        self.assertIs(self.reads.read(self.config, lambda _: self.fail('too early')), self.skipped)
        self.clock.return_value = '2026-01-01T00:07:04+00:00'
        self.assertIs(self.reads.read(self.config, lambda _: False, retry_only=True), False)
        self.assertIs(self.reads.read(self.config, lambda _: self.fail('spent'), retry_only=True), self.skipped)
        self.assertIs(self.reads.read(self.config, lambda _: False), False)
        with self.store._connection() as db:
            current = db.execute('SELECT * FROM rss_reads').fetchone()
            self.assertEqual((current['attempts'], current['failure_streak']), (1, 3))
            self.assertEqual(db.execute('SELECT count(*) FROM downloads').fetchone()[0], 0)
        self.assertEqual(len(self.logs), 3)
        self.clock.return_value = '2026-01-01T00:10:00+00:00'
        self.assertEqual(self.reads.read(self.config, lambda _: []), [])
        self.assertIn('恢复', self.logs[-1])
        self.reads.read(self.config, lambda _: [])
        self.assertEqual(len(self.logs), 4)
        self.assertNotIn('my-private-key', str(self.logs))
        with self.store._connection() as db:
            current = db.execute('SELECT * FROM rss_reads').fetchone()
            self.assertEqual((current['attempts'], current['failure_streak'], current['failed_at'],
                              current['next_retry_at']), (0, 0, None, None))

    def test_disabled_manual_read_shares_lease_and_discards_result_after_reenable(self):
        feed = dict(self.config, enabled=False)
        self.reads.configure([], configured=[feed])
        def reenable_during_read(_):
            unexpected = lambda _: self.fail('second read while disabled')
            self.assertIs(self.reads.read(feed, unexpected, manual=True), self.skipped)
            self.assertIs(self.reads.read(feed, unexpected, retry_only=True), self.skipped)
            self.reads.configure([self.config], configured=[self.config])
            return False
        self.assertIs(self.reads.read(feed, reenable_during_read, manual=True), self.skipped)
        with self.store._connection() as db:
            self.assertEqual(tuple(db.execute('SELECT enabled,failure_streak,next_retry_at FROM rss_reads').fetchone()),
                             (1, 0, None))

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

    def test_removing_source_during_retry_invalidates_only_the_old_worker(self):
        self.assertIs(self.reads.read(self.config, lambda _: False), False)
        self.clock.return_value = '2026-01-01T00:03:00+00:00'
        def remove_during_retry(_):
            self.reads.configure([])
            return [{'title': 'Stale'}]
        self.assertIs(self.reads.read(self.config, remove_during_retry, retry_only=True), self.skipped)
        self.assertIs(self.reads.read(self.config, lambda _: self.fail('removed'), retry_only=True), self.skipped)
        self.reads.configure([self.config])
        self.assertEqual(self.reads.read(self.config, lambda _: ['new']), ['new'])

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
        with self.store._connection() as db:
            row = db.execute('SELECT attempts,failure_streak FROM rss_reads').fetchone()
        self.assertEqual(tuple(row), (1, 1))


if __name__ == '__main__':
    unittest.main()
