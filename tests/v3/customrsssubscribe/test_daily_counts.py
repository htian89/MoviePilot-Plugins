from datetime import datetime
import importlib
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch


PACKAGE = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe'


class DailyCountsTests(unittest.TestCase):
    def setUp(self):
        name = '_rss_daily_counts_test'
        package = types.ModuleType(name)
        package.__path__ = [str(PACKAGE)]
        self.enterContext(patch.dict(sys.modules, {name: package}))
        self.engine = importlib.import_module(name + '.engine')
        self.reads_module = importlib.import_module(name + '.feed_reads')
        self.monitor_module = importlib.import_module(name + '.transfer_monitor')
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = self.engine.HistoryStore(Path(temp) / 'history.sqlite3')
        self.feed, = self.engine.parse_feeds([{'id': 'a', 'name': 'A', 'url': 'https://example.test/rss',
                                               'downloader': 'client', 'retry_interval_minutes': 1}])
        self.now = '2026-01-01T00:00:59+00:00'
        self.minute = int(datetime.fromisoformat(self.now).timestamp()) // 60
        self.clock = self.enterContext(patch.object(self.engine, '_now', return_value=self.now))
        self.read_clock = self.enterContext(patch.object(self.reads_module, '_now', return_value=self.now))
        self.enterContext(patch.object(self.monitor_module, '_now', return_value=self.now))

    def counts(self):
        with self.store._connection() as db:
            return [tuple(row) for row in db.execute("""SELECT minute,feed_id,feed_name,refresh_ok,
                refresh_failed,downloaded,removed FROM rss_daily_counts ORDER BY minute,feed_id""")]

    def create(self, letter):
        record = self.store.prepare(self.feed, {'title': letter}, 'https://example.test/' + letter)
        self.store.finish(record, 'client', letter * 40, added_at=100, client_type='qbittorrent')
        return record

    def test_failure_notify_is_independent_and_strictly_boolean(self):
        self.assertTrue(self.feed['notify'])
        self.assertFalse(self.feed['notify_failure'])
        feed, = self.engine.parse_feeds([dict(self.feed, notify=False, notify_failure=True)])
        self.assertTrue(feed['notify_failure'])
        for invalid in (None, 0, 'false'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.engine.parse_feeds([dict(self.feed, notify_failure=invalid)])

    def test_only_accepted_feeds_count_including_due_retries_and_disabled_manual_reads(self):
        reads = self.reads_module.FeedReads(self.store)
        disabled = dict(self.feed, id='b', name='B', enabled=False)
        reads.configure([self.feed], configured=[self.feed, disabled])
        reads.read(self.feed, lambda _: [])
        reads.read(self.feed, lambda _: False)
        self.assertIs(reads.read(self.feed, self.fail, retry_only=True), self.engine.SKIPPED_READ)
        self.assertIs(reads.read(disabled, self.fail), self.engine.SKIPPED_READ)
        reads.read(disabled, lambda _: [], manual=True)
        self.assertEqual(self.counts(), [(self.minute, 'a', 'A', 1, 1, 0, 0),
                                         (self.minute, 'b', 'B', 1, 0, 0, 0)])
        self.read_clock.return_value = '2026-01-01T00:01:59+00:00'
        reads.read(self.feed, lambda _: [], retry_only=True)

        def replace_source(_):
            self.assertIs(reads.read(self.feed, self.fail), self.engine.SKIPPED_READ)
            reads.configure([], configured=[disabled])
            return False

        self.assertIs(reads.read(self.feed, replace_source), self.engine.SKIPPED_READ)
        self.assertEqual(self.counts()[-1], (self.minute + 1, 'a', 'A', 1, 0, 0, 0))

    def test_download_receipts_include_retry_and_favorite_creation_but_skip_reuse(self):
        create = self.engine.CreatedTask('client', 'a' * 40, 100, 'qbittorrent')
        existing = self.engine.ExistingTask('client', 'b' * 40)
        items = [{'title': k, 'enclosure': 'https://example.test/' + k} for k in ('a', 'b', 'c', 'd')]
        submit = Mock(side_effect=[create, existing, self.engine.SubmissionRejected(), TimeoutError(),
                                   create._replace(torrent_hash='c' * 40)])
        engine = self.engine.RssEngine(self.store, lambda _: [*items, items[0]], submit)
        first = engine.refresh(self.feed)
        self.assertEqual((first['downloaded'], first['duplicate'], first['failed'], first['uncertain']),
                         (1, 2, 1, 1))
        self.clock.return_value = '2026-01-01T00:01:59+00:00'
        self.assertEqual(engine.retry_due(self.feed)['downloaded'], 1)
        row = next(r for r in self.store.query()['items'] if r['title'] == 'a')
        favorite = self.store.add_favorite(row['id'])['id']

        def replay(task):
            def submit_favorite(snapshot, verify):
                verify(snapshot['torrent_hash'])
                return task
            return self.store.redownload_favorite(favorite, submit_favorite)

        self.assertTrue(replay(self.engine.ExistingTask('client', 'a' * 40))['reused'])
        self.assertTrue(replay(create)['success'])
        self.assertEqual(self.counts(), [(self.minute, 'a', 'A', 0, 0, 1, 0),
                                         (self.minute + 1, 'a', 'A', 0, 0, 2, 0)])

    def test_confirmed_manual_and_bulk_removal_survive_forgetting_history_and_restart(self):
        first, second, absent, forgotten = [self.create(letter) for letter in 'abcd']
        self.store.delete_with_task(first, 1, lambda _: 'removed')
        self.store.delete_with_task(second, 1, lambda _: 'removed', selected_only=True)
        self.store.delete_with_task(second, 1, self.fail, selected_only=True)
        with self.assertRaises(TimeoutError):
            self.store.delete_with_task(absent, 1, Mock(side_effect=TimeoutError()))
        self.store.delete_with_task(absent, 1, lambda _: 'missing')
        self.store.delete_history(forgotten)
        self.store = self.engine.HistoryStore(self.store.path)
        self.assertEqual(self.store.query()['total'], 0)
        self.assertEqual(self.counts(), [(self.minute, 'a', 'A', 0, 0, 4, 2)])

    def test_expiry_and_missing_content_count_once_after_successful_removal(self):
        self.feed.update(auto_remove_hours=1, remove_missing_content=True)
        client = Mock()
        monitor = self.monitor_module.TransferMonitor(self.store, client)
        monitor.configure([self.feed])
        for letter in 'abcd':
            self.create(letter)
        client.expiry_states.return_value = {'a' * 40: 'due', 'b' * 40: 'detached'}
        client.remove_expired.side_effect = [False, True]
        monitor.expire(self.feed)
        monitor.expire(self.feed)
        monitor.expire(self.feed)
        client.content_states.side_effect = [
            {'c' * 40: ('present', 'baseline'), 'd' * 40: ('detached', None)},
            {'c' * 40: ('missing', 'baseline')},
            {'c' * 40: ('missing', 'baseline')},
            {'c' * 40: ('missing', 'baseline')},
        ]
        client.remove_missing.side_effect = [False, True]
        for when in [100, 160, 220, 280, 340]:
            monitor.clean_missing(self.feed, now=when)
        self.assertEqual(client.remove_expired.call_count, 2)
        self.assertEqual(client.remove_missing.call_count, 2)
        self.assertEqual(self.counts(), [(self.minute, 'a', 'A', 0, 0, 4, 2)])

    def test_upgrade_starts_empty_and_minutes_expire_after_retention(self):
        self.create('a')
        with self.store._connection() as db:
            db.execute('DROP TABLE rss_daily_counts')
        self.store = self.engine.HistoryStore(self.store.path)
        self.assertEqual(self.counts(), [])
        reads = self.reads_module.FeedReads(self.store)
        reads.configure([self.feed])
        reads.read(self.feed, lambda _: [])
        self.read_clock.return_value = '2026-02-05T08:01:00+08:00'
        reads.read(self.feed, lambda _: [])
        self.assertEqual(self.counts(), [(self.minute + 35 * 1440 + 1, 'a', 'A', 1, 0, 0, 0)])
