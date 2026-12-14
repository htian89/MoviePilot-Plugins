from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import importlib
from pathlib import Path
import sys
import tempfile
from threading import Event
import types
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo


PACKAGE = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe'


class DailyReportTests(unittest.TestCase):
    def setUp(self):
        name = '_customrss_daily_report_tests'
        package = types.ModuleType(name)
        package.__path__ = [str(PACKAGE)]
        self.enterContext(patch.dict(sys.modules, {name: package}))
        self.engine = importlib.import_module(name + '.engine')
        self.module = importlib.import_module(name + '.daily_report')
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'history.sqlite3'
        self.store = self.engine.HistoryStore(self.path)
        self.report = self.module.DailyReport(self.store)
        self.zone = ZoneInfo('Asia/Shanghai')
        self.now = datetime(2026, 3, 8, 8, 10, tzinfo=self.zone)
        self.post = Mock()

    def count(self, moment, feed_id, name, **counts):
        with self.store._connection() as db:
            self.engine.record_daily_counts(db, moment.isoformat(), feed_id, name, **counts)

    def restart(self):
        return self.module.DailyReport(self.engine.HistoryStore(self.path))

    def test_report_shows_half_open_period_totals_and_each_subscription_once(self):
        feeds = [{'id': 'news', 'name': '新闻'}, {'id': 'off', 'name': '电影', 'enabled': False},
                 {'id': 'private-id', 'name': 'https://user:password@example.invalid/?passkey=LEAK'}]
        yesterday = self.now - timedelta(days=1)
        self.count(yesterday - timedelta(seconds=1), 'before', '窗口外', removed=6)
        self.count(yesterday, 'news', '旧名称', refresh_ok=1, downloaded=2)
        self.count(yesterday, 'gone', '已改名', removed=1)
        self.count(self.now - timedelta(seconds=1), 'gone', '剧集', refresh_failed=2, removed=1)
        self.count(self.now - timedelta(seconds=1), 'other', 'API_KEY private-credential', downloaded=3)
        self.count(self.now, 'after', '下个窗口', downloaded=7)
        self.assertFalse(self.report.send(feeds, self.now - timedelta(seconds=1), '08:10', self.post))
        self.assertTrue(self.report.send(feeds, self.now + timedelta(hours=2), '08:10', self.post))
        self.post.assert_called_once()
        title, body = self.post.call_args.args
        self.assertIn('日报', title)
        self.assertIn('03/07 08:10 — 03/08 08:10', body)
        self.assertIn('首次日报', body)
        self.assertIn('成功率 33.3%', body)
        self.assertIn('刷新 3 次 ｜ 失败 2 次', body)
        self.assertIn('新增下载 5 个 ｜ 删除任务 2 个', body)
        self.assertNotIn('异常订阅', body)
        self.assertEqual(body.split('刷新 / 成功 / 新增 / 删除\n')[1].splitlines(), [
            '🟢 新闻：1 / 1 / 2 / 0',
            '⚪ 电影（已停用）：0 / 0 / 0 / 0',
            '⚪ 订阅 #3：0 / 0 / 0 / 0',
            '🔴 剧集（已删除订阅）：2 / 0 / 0 / 2',
            '⚪ 订阅 #5（已删除订阅）：0 / 0 / 3 / 0',
        ])
        for secret in ('://', 'LEAK', 'password', 'private', 'API_KEY', '窗口外', '下个窗口', '旧名称', '已改名'):
            self.assertNotIn(secret, body)

    def test_partial_failure_appears_only_once_in_details(self):
        self.count(self.now - timedelta(minutes=1), 'feed', '剧集', refresh_ok=8, refresh_failed=2)
        self.report.send([{'id': 'feed', 'name': '剧集'}], self.now, '08:10', self.post)
        body = self.post.call_args.args[1]
        self.assertTrue(body.endswith('🟡 剧集：10 / 8 / 0 / 0'))
        self.assertEqual(body.count('剧集'), 1)

    def test_restarts_and_schedule_changes_do_not_replay_or_leave_a_gap(self):
        self.assertTrue(self.report.send([], self.now, '08:10', self.post))
        self.count(self.now, 'at', '边界', removed=1)
        restarted = self.restart()
        self.assertFalse(restarted.send([], self.now + timedelta(hours=9), '17:10', self.post))
        self.assertFalse(restarted.send([], self.now - timedelta(days=1), '07:00', self.post))
        tomorrow = self.now + timedelta(days=1)
        self.assertFalse(restarted.send([], tomorrow, '09:10', self.post))
        self.assertTrue(restarted.send([], tomorrow + timedelta(hours=1), '09:10', self.post))
        _, body = self.post.call_args.args
        self.assertIn('03/08 08:10 — 03/09 09:10', body)
        self.assertIn('边界（已删除订阅）', body)
        self.assertIn('删除任务 1', body)
        self.assertNotIn('首次日报', body)
        self.assertEqual(self.post.call_count, 2)

    def test_custom_names_keep_punctuation_and_emoji(self):
        names = ['电影 / 收藏', '剧集（4K）', '来源 A · 动画 🎬', '正在追：《繁花》、纪录片']
        feeds = [{'id': str(i), 'name': name} for i, name in enumerate(names)]
        self.report.send(feeds, self.now, '08:10', self.post)
        for name in names:
            self.assertIn(name + '：0 / 0 / 0 / 0', self.post.call_args.args[1])

    def test_failed_send_allows_same_day_retry_and_failed_first_day_carries_forward(self):
        failed = Mock(side_effect=RuntimeError('消息通道暂时不可用'))
        with self.assertRaises(RuntimeError):
            self.report.send([], self.now, '08:10', failed)
        with self.assertRaises(RuntimeError):
            self.restart().send([], self.now, '08:10', failed)
        self.assertEqual(failed.call_count, 2)
        self.count(self.now - timedelta(hours=20), 'r', '已删', downloaded=1)
        self.assertTrue(self.restart().send([], self.now + timedelta(days=1), '08:10', self.post))
        _, body = self.post.call_args.args
        self.assertIn('03/07 08:10 — 03/09 08:10', body)
        self.assertIn('新增下载 1', body)
        self.assertIn('首次日报', body)

    def test_concurrent_worker_does_not_lock_history_or_send_again_even_across_midnight(self):
        started, release = Event(), Event()
        def wait_in_channel(title, text):
            started.set()
            self.assertTrue(release.wait(5))
        with ThreadPoolExecutor(1) as pool:
            sent = pool.submit(self.report.send, [], self.now, '08:10', wait_in_channel)
            try:
                self.assertTrue(started.wait(5))
                self.count(self.now, 'at', '边界', downloaded=1)
                competitor = self.restart()
                self.assertFalse(competitor.send([], self.now, '08:10', self.post))
                self.assertFalse(competitor.send([], self.now + timedelta(days=1), '08:10', self.post))
            finally:
                release.set()
            self.assertTrue(sent.result(5))
        self.post.assert_not_called()
        self.assertTrue(competitor.send([], self.now + timedelta(days=1), '08:10', self.post))
        self.assertIn('新增下载 1', self.post.call_args.args[1])

    def test_unknown_delivery_after_crash_skips_repost_then_uses_last_confirmed_cutoff(self):
        self.assertTrue(self.report.send([], self.now, '08:10', self.post))
        tomorrow = self.now + timedelta(days=1)
        self.count(tomorrow - timedelta(hours=8), 'news', '新闻', refresh_ok=1)
        with self.assertRaises(SystemExit):
            self.report.send([], tomorrow, '08:10', Mock(side_effect=SystemExit))
        restarted = self.restart()
        self.assertFalse(restarted.send([], tomorrow, '08:10', self.post))
        self.assertTrue(restarted.send([], tomorrow + timedelta(days=1), '08:10', self.post))
        _, body = self.post.call_args.args
        self.assertIn('03/08 08:10 — 03/10 08:10', body)
        self.assertIn('刷新 1 次 ｜ 失败 0 次', body)

    def test_retention_after_downtime_uses_actual_available_range(self):
        self.report.send([], self.now, '08:10', self.post)
        late = self.now + timedelta(days=45, hours=3)
        self.count(late, 'current', '下期', removed=1)
        self.assertTrue(self.report.send([], late, '08:10', self.post))
        _, body = self.post.call_args.args
        self.assertIn('03/18 11:10 — 04/22 08:10', body)
        self.assertIn('35 天保留期', body)
        self.assertNotIn('下期', body)

    def test_fall_back_reports_first_occurrence_once(self):
        zone = ZoneInfo('America/New_York')
        first = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
        second = first.replace(fold=1)
        self.assertTrue(self.report.send([], first, '01:30', self.post))
        self.assertFalse(self.restart().send([], second, '01:30', self.post))
        self.assertTrue(self.report.send([], first + timedelta(days=1), '01:30', self.post))
        self.assertIn('11/01 01:30 -0400 — 11/02 01:30 -0500', self.post.call_args.args[1])

    def test_time_requires_two_digit_local_hour_and_minute(self):
        for value in ('24:00', '7:30', '12:60', '00:00:00', '', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.module.parse_report_time(value)
        self.assertEqual(self.module.parse_report_time('00:00').hour, 0)
        self.assertEqual(self.module.parse_report_time('23:59').minute, 59)
