from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe'
PACKAGE = '_rss_monitor_test'
H = 'a' * 40


class TransferMonitorTests(unittest.TestCase):
    def setUp(self):
        pkg = types.ModuleType(PACKAGE)
        pkg.__path__ = [str(ROOT)]
        sys.modules[PACKAGE] = pkg
        self.assertTrue((ROOT / 'transfer_monitor.py').exists(), 'missing durable transfer error monitor')
        from _rss_monitor_test.engine import HistoryStore, parse_feeds
        from _rss_monitor_test.transfer_monitor import TransferMonitor
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = HistoryStore(Path(temp.name) / 'history.sqlite3')
        self.feed, = parse_feeds([{'id': 'rss', 'name': 'source', 'url': 'https://example.test/rss',
                                   'downloader': 'Qb', 'retry_count': 1, 'retry_interval_minutes': 7}])
        self.state = 'error'
        self.repairs = []
        self.client = types.SimpleNamespace(inspect=self.inspect, recover=lambda n, h, **kwargs: self.repairs.append((n, h)))
        self.logs = []
        self.monitor = TransferMonitor(self.store, self.client, log=lambda f, m, **kwargs: self.logs.append(m))
        self.monitor.configure([self.feed])
        row = self.store.prepare(self.feed, {'title': 'file'}, 'https://example.test/t.torrent')
        self.store.finish(row, 'Qb', H)

    def inspect(self, name, hashes):
        self.assertEqual(name, 'Qb')
        return {h: (self.state, '下载器报告本地文件错误' if self.state == 'error' else '') for h in hashes}

    def scan(self):
        self.monitor.scan(self.feed)

    def issue(self):
        with self.store._connection() as db:
            return db.execute("SELECT * FROM downloads WHERE kind='transfer'").fetchone()

    def due(self):
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET next_retry_at='2000-01-01T00:00:00+00:00' WHERE kind='transfer'")

    def test_missing_payload_requires_a_positive_baseline_two_scans_and_current_policy(self):
        from unittest.mock import Mock
        from _rss_monitor_test.engine import CreatedTask, RssEngine, parse_feeds
        feed, = parse_feeds([dict(self.feed, remove_missing_content=True)])
        self.assertTrue(feed['remove_missing_content'])
        self.monitor.configure([feed])
        digest = 'b' * 40
        url = 'https://example.test/owned'
        engine = RssEngine(self.store, lambda f: [{'title': 'owned', 'enclosure': url}],
                           lambda *args: CreatedTask('Qb', digest, 100, 'qbittorrent'))
        self.assertEqual(engine.refresh(feed)['downloaded'], 1)
        observation = ('missing', None)
        self.client.content_states = Mock(side_effect=lambda n, tasks: {digest: observation})
        self.client.remove_missing = Mock(return_value=True)
        def observe(now):
            self.monitor.clean_missing(feed, now=now)
        observe(10)
        observation = ('present', 'verified')
        observe(70)
        observation = ('missing', 'verified')
        observe(130)
        observation = ('unknown', None)
        observe(190)
        observation = ('missing', 'verified')
        observe(250)
        observe(251)
        self.client.remove_missing.assert_not_called()
        self.monitor.configure([dict(feed, remove_missing_content=False)])
        observe(315)
        self.client.remove_missing.assert_not_called()
        self.monitor.configure([feed])
        observe(400)
        observe(465)
        self.client.remove_missing.assert_called_once()
        observe(530)
        self.client.remove_missing.assert_called_once()
        record = next(r for r in self.store.query()['items'] if r['title']=='owned')
        self.assertEqual(record['status'], 'success')
        self.assertTrue(any('移除下载任务' in m for m in self.logs))

        self.assertEqual(engine.refresh(feed)['duplicate'], 1)

    def test_lost_cleanup_response_keeps_history_and_records_uncertainty(self):
        from _rss_monitor_test.engine import CreatedTask, RssEngine
        digest = 'c' * 40
        feed = dict(self.feed, remove_missing_content=True)
        self.monitor.configure([feed])
        engine = RssEngine(self.store, lambda f: [{'title': 'lost reply', 'enclosure':'https://example.test/lost'}],
                           lambda *args: CreatedTask('Qb', digest, 123, 'qbittorrent'))
        engine.refresh(feed)
        states = iter([('present','baseline'),('missing','baseline'),('missing','baseline'),('detached',None)])
        self.client.content_states = lambda *args: {digest: next(states)}
        def lost(name, digest, added, baseline, authorize, **kwargs):
            self.assertTrue(authorize())
            raise TimeoutError()
        self.client.remove_missing = lost
        for when in [100,160]:
            self.monitor.clean_missing(feed, now=when)
        with self.assertRaises(RuntimeError):
            self.monitor.clean_missing(feed, now=220)
        self.monitor.clean_missing(feed, now=280)
        record = next(r for r in self.store.query()['items'] if r['title']=='lost reply')
        self.assertTrue(any('自动移除结果待确认' in m for m in self.logs))
        self.assertIsNone(record['task_removed_at'])
        self.assertEqual(engine.refresh(feed)['duplicate'],1)

    def test_expiry_keeps_dedup_and_skips_legacy_foreign_and_disabled_tasks(self):
        from unittest.mock import Mock
        from _rss_monitor_test.engine import CreatedTask, RssEngine, parse_feeds
        feed, = parse_feeds([dict(self.feed, auto_remove_hours=2)])
        self.monitor.configure([feed])
        engine = RssEngine(self.store, lambda f: [], lambda f, i, url: CreatedTask('Qb', 'b'*40, 100, 'qbittorrent'))
        url = 'https://example.test/owned'
        item = {'title': 'owned', 'enclosure': url}
        engine.refresh(feed, fetch=lambda f: [item])
        self.client.expiry_states = Mock(return_value={'b'*40: 'due'})
        self.client.remove_expired = Mock(side_effect=[RuntimeError(), True])
        for skipped in [self.feed, dict(feed, url='https://example.test/other'), dict(feed, id='other')]:
            self.monitor.expire(skipped)
        self.client.expiry_states.assert_not_called()
        self.monitor.configure([dict(feed, auto_remove_hours=24)])
        self.monitor.expire(feed)
        self.client.expiry_states.assert_not_called()
        self.monitor.configure([feed])
        with self.assertRaisesRegex(RuntimeError, '重试'):
            self.monitor.expire(feed)
        self.monitor.expire(dict(feed, downloader='replacement'))
        self.monitor.expire(feed)
        self.assertEqual(self.client.remove_expired.call_count, 2)
        self.assertEqual(self.client.expiry_states.call_count, 2)
        args = self.client.remove_expired.call_args.args
        self.assertEqual(args[:3], ('Qb', 'b'*40, 100))
        owned = next(r for r in self.store.query()['items'] if r['title'] == 'owned')
        self.assertEqual(owned['status'], 'success')
        self.assertTrue(any('下载文件已保留' in m for m in self.logs))
        self.assertIsNone(self.store.prepare(feed, item, url))

    def test_disabling_expiry_while_submitting_does_not_enroll_the_receipt(self):
        from _rss_monitor_test.engine import CreatedTask, RssEngine
        feed = dict(self.feed, auto_remove_hours=24)
        self.monitor.configure([feed])
        def submit(*args):
            self.monitor.configure([self.feed])
            return CreatedTask('Qb', 'd'*40, 100, 'qbittorrent')
        engine = RssEngine(self.store, lambda _: [{'title': 'item', 'enclosure': 'https://example.test/stale'}], submit)
        self.assertEqual(engine.refresh(feed)['downloaded'], 1)
        self.monitor.configure([feed])
        with self.store._connection() as db:
            self.assertIsNone(db.execute("SELECT expiry_added_at FROM downloads WHERE title='item'").fetchone()[0])

    def test_error_record_due_once_then_recovery_preserves_history_and_dedup(self):
        self.scan()
        self.scan()
        issue = self.issue()
        self.assertEqual((issue['status'], issue['attempts'], issue['retry_count']), ('failed', 1, 1))
        self.assertTrue(issue['next_retry_at'])
        self.assertEqual(self.repairs, [])
        self.due()
        with ThreadPoolExecutor(4) as workers:
            list(workers.map(lambda _: self.scan(), range(4)))
        self.assertEqual(self.repairs, [('Qb', H)])
        self.state = 'checking'
        self.scan()
        self.state = 'active'
        self.scan()
        self.assertIsNone(self.issue())
        for expected in ('出错', '校验', '恢复'):
            self.assertTrue(any(expected in m for m in self.logs), (expected, self.logs))
        self.assertIsNone(self.store.prepare(self.feed, {'title':'again'}, 'https://example.test/t.torrent'))
        self.assertEqual(self.store.query()['total'], 1)

    def test_delete_from_submission_history_removes_working_and_completed_state(self):
        self.scan()
        self.state = 'active'
        self.scan()
        submission, = self.store.query()['items']
        self.assertIsNone(self.issue())
        self.state = 'error'
        self.scan()
        self.state = 'done'
        self.scan()
        self.assertIsNone(self.issue())
        self.assertTrue(any('完成' in message for message in self.logs))
        self.assertEqual(self.store.delete_history(submission['id']), 1)
        with self.store._connection() as db:
            for table in ('downloads', 'completed_transfers'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
        self.assertEqual(self.repairs, [])

    def test_stale_inspection_cannot_recreate_deleted_or_readded_task_history(self):
        self.monitor = type(self.monitor)(self.store, self.client,
                                          on_event=lambda *args: self.fail('stale transfer notification'))
        task, = self.store.query()['items']
        def stale_result(name, hashes):
            self.store.delete_history(task['id'])
            new = self.store.prepare(self.feed, {'title': 'Again'}, 'https://example.test/t.torrent')
            self.store.finish(new, name, H)
            return {H: ('error', 'Old snapshot')}
        self.client.inspect = stale_result
        self.scan()
        new, = self.store.query()['items']
        self.assertEqual(new['title'], 'Again')
        self.assertFalse(self.repairs)

    def test_delete_is_busy_during_recovery_rpc_even_after_issue_resolves(self):
        from _rss_monitor_test.engine import HistoryBusy
        self.scan()
        task, = self.store.query()['items']
        self.due()
        busy = []
        def recover(*args, **kwargs):
            self.state = 'active'
            self.scan()
            self.assertIsNone(self.issue())
            try:
                self.store.delete_history(task['id'])
            except HistoryBusy:
                busy.append(True)
        self.client.recover = recover
        self.scan()
        self.assertEqual(busy, [True])
        self.assertEqual(self.store.delete_history(task['id']), 1)

    def test_exhausted_error_is_not_reopened_or_reissued(self):
        events = []

        def on_event(feed, event, title, detail, downloader, *, record_id):
            events.append((feed, event, title, detail, downloader, self.issue()['attempts']))

        self.monitor = type(self.monitor)(self.store, self.client, on_event=on_event)
        self.feed = dict(self.feed, downloader='Replacement')
        self.monitor.configure([self.feed])
        self.scan()
        self.scan()
        self.due()
        self.scan()
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET updated_at='2000-01-01T00:00:00+00:00' WHERE kind='transfer'")
        self.scan()
        self.scan()
        entry = self.issue()
        self.assertEqual((entry['attempts'], entry['status']), (2, 'failed'))
        self.assertFalse(entry['next_retry_at'])
        self.assertEqual(len(self.repairs), 1)
        self.assertEqual(events, [
            (self.feed, '下载任务出错', 'file', '下载器报告本地文件错误', 'Qb', 1),
            (self.feed, '下载任务出错', 'file', '下载器报告本地文件错误', 'Qb', 2),
        ])

    def test_zero_budget_records_and_paused_and_removed_never_repair(self):
        self.feed['retry_count'] = 0
        self.monitor.configure([self.feed])
        self.scan()
        self.assertFalse(self.issue()['next_retry_at'])
        self.state = 'paused'
        self.scan()
        self.assertIsNone(self.issue())
        self.assertTrue(any('暂停' in message for message in self.logs))
        self.state = 'missing'
        self.scan()
        self.state = 'error'
        self.scan()
        self.assertEqual(self.store.query()['total'], 1)
        self.assertFalse(self.repairs)

    def test_disabling_or_changing_source_cancels_due_repair(self):
        self.scan()
        changed = dict(self.feed, url='https://other.test/source')
        self.monitor.configure([changed])
        self.assertFalse(self.issue()['next_retry_at'])
        self.monitor.scan(changed)
        self.monitor.configure([])
        self.monitor.scan(self.feed, current=lambda: False)
        self.assertFalse(self.repairs)

    def test_unknown_query_result_cannot_retire_or_repair_task(self):
        original = self.client.inspect
        self.client.inspect = lambda *args: {}
        self.scan()
        self.client.inspect = original
        self.scan()
        self.assertIsNotNone(self.issue()['next_retry_at'])
        self.assertFalse(self.repairs)
