from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe'
pkg = types.ModuleType('_rss_size_test')
pkg.__path__ = [str(ROOT)]
sys.modules[pkg.__name__] = pkg
from _rss_size_test.engine import CreatedTask, ExistingTask, HistoryStore, RssEngine, parse_feeds
from _rss_size_test.transfer_monitor import TransferMonitor


class SizePolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'history.sqlite3'
        self.store = HistoryStore(self.path)
        self.raw = dict(id='feed', name='Feed', url='https://example.invalid/rss', downloader='client')
        self.feed, = parse_feeds([self.raw])
        self.client = Mock()
        self.log = Mock()
        self.monitor = TransferMonitor(self.store, self.client, log=self.log)
        self.monitor.configure([self.feed])
        self.hash = 'a' * 40

    def submit(self, *, reason='', pending=False, reused=False):
        receipt = (ExistingTask('client', self.hash) if reused else
                   CreatedTask('client', self.hash, 100, 'transmission', 'endpoint',
                               pause_reason=reason, size_check_pending=pending))
        event = Mock()
        engine = RssEngine(self.store, lambda _: [dict(title='file', enclosure='https://example.invalid/file')],
                           lambda *_: receipt, on_event=event)
        engine.refresh(self.feed)
        return event

    def test_threshold_defaults_and_input(self):
        self.assertEqual(self.feed['pause_over_gib'], 100)
        for value in (0, 0.25, 8388607):
            self.assertEqual(parse_feeds([dict(self.raw, pause_over_gib=value)])[0]['pause_over_gib'], value)
        for value in (-1, 8388608, True, float('inf'), float('nan'), None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_feeds([dict(self.raw, pause_over_gib=value)])

    def test_immediate_reason_in_submission_and_notification(self):
        reason = '超过阈值，已暂停添加'
        event = self.submit(reason=reason)
        self.assertEqual(self.store.query()['items'][0]['pause_reason'], reason)
        self.assertEqual(event.call_args.args[3], reason)
        self.monitor.check_sizes(self.feed)
        self.client.size_observation.assert_not_called()

    def test_unknown_survives_restart_until_one_pause(self):
        self.submit(pending=True)
        self.monitor = TransferMonitor(HistoryStore(self.path), self.client, log=self.log)
        self.client.size_observation.side_effect = [OSError(), ('waiting', None), ('active', 100*2**30+1)]
        def pause(*args, authorize, **kwargs):
            self.assertEqual(kwargs['limit_bytes'], 100*2**30)
            self.assertEqual(kwargs['added_at'], 100)
            self.assertTrue(authorize())
            return 'paused'
        self.client.pause_large.side_effect = pause
        for _ in range(5):
            self.monitor.check_sizes(self.feed)
        self.assertEqual(self.client.size_observation.call_count, 3)
        self.client.pause_large.assert_called_once()
        history = self.store.query()['items'][0]
        self.assertEqual(history['size'], 100*2**30+1)
        self.assertIn('暂停', history['pause_reason'])

    def test_equal_and_changed_and_manually_stopped_finish_check(self):
        for state, size in [('active', 100*2**30), ('changed', None), ('paused', 102*2**30)]:
            with self.subTest(state=state):
                self.submit(pending=True)
                self.client.size_observation.return_value = (state, size)
                self.monitor.check_sizes(self.feed)
                self.monitor.check_sizes(self.feed)
                self.client.size_observation.assert_called_once()
                self.client.pause_large.assert_not_called()
                self.store.delete_history(self.store.query()['items'][0]['id'])
                self.client.reset_mock()

    def test_reads_can_retry_but_uncertain_pause_is_never_resent(self):
        self.submit(pending=True)
        self.client.size_observation.return_value = ('active', 101*2**30)
        def uncertain(*args, authorize, **kwargs):
            self.assertTrue(authorize())
            raise TimeoutError()
        self.client.pause_large.side_effect = [OSError()]
        self.monitor.check_sizes(self.feed)
        self.client.pause_large.side_effect = uncertain
        self.monitor.check_sizes(self.feed)
        self.monitor.check_sizes(self.feed)
        self.assertEqual(self.client.pause_large.call_count, 2)
        self.assertIn('待确认', self.store.query()['items'][0]['pause_reason'])

    def test_disabled_limit_and_duplicate_do_not_pause(self):
        self.submit(reused=True)
        self.monitor.check_sizes(self.feed)
        self.assertEqual(self.store.query()['total'], 0)
        self.client.size_observation.assert_not_called()
        with self.store._connection() as db:
            db.execute('DELETE FROM downloads')
        self.submit(pending=True)
        self.monitor.configure([dict(self.feed, pause_over_gib=0)])
        self.monitor.configure([self.feed])
        self.monitor.check_sizes(self.feed)
        self.client.size_observation.assert_not_called()

    def test_concurrent_configuration_change_before_command(self):
        self.submit(pending=True)
        larger = dict(self.feed, pause_over_gib=200)
        self.client.size_observation.return_value = ('active', 150*2**30)
        def reload_before_rpc(*args, authorize, **kwargs):
            TransferMonitor(HistoryStore(self.path), self.client).configure([larger])
            self.assertFalse(authorize())
            return 'waiting'
        self.client.pause_large.side_effect = reload_before_rpc
        self.monitor.check_sizes(self.feed)
        self.monitor.check_sizes(self.feed)
        self.monitor.check_sizes(larger)
        self.client.pause_large.assert_called_once()
        self.assertEqual(self.store.query()['items'][0]['pause_reason'], '')

    def test_disabling_limit_during_submission_cancels_deferred_check(self):
        self.monitor.configure([dict(self.feed, pause_over_gib=0)])
        self.submit(pending=True)
        self.monitor.configure([self.feed])
        self.monitor.check_sizes(self.feed)
        self.client.size_observation.assert_not_called()

    def test_downloader_corrects_its_size_before_pause(self):
        self.submit(pending=True)
        self.client.size_observation.side_effect = [('active', 101*2**30), ('active', 99*2**30)]
        self.client.pause_large.return_value = 'not_needed'
        self.monitor.check_sizes(self.feed)
        self.monitor.check_sizes(self.feed)
        self.monitor.check_sizes(self.feed)
        row = self.store.query()['items'][0]
        self.assertEqual(row['size'], 99*2**30)
        self.assertEqual(row['pause_reason'], '')
        self.client.pause_large.assert_called_once()
