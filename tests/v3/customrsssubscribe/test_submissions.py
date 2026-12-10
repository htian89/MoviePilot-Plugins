import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe/engine.py'
spec = importlib.util.spec_from_file_location('submission_engine', path)
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class SubmissionHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'history.sqlite3'
        self.store = engine.HistoryStore(self.path)

    def reserve(self, n, tags='', category='Movies'):
        feed = dict(id='archive', name='Archive', url='https://example.invalid/rss', downloader='qb',
                    save_path='', tags=tags, category=category, enabled=True)
        return self.store.prepare(feed, {'title': 'Item ' + str(n)}, f'https://example.invalid/download/{n}?secret=private')

    def test_combined_filters_exclude_work_and_match_exact_tags_even_after_forgetting(self):
        one = self.reserve(1, 'AB,  A_%, Another')
        two = self.reserve(2, 'A_%x', 'Movies-HD')
        self.store.finish(one, 'qb', 'a'*40)
        self.store.finish(two, 'qb', 'b'*40)
        self.store.finish(self.reserve(3, 'Existing'), 'qb', 'c'*40, submitted=False)
        self.store.fail(self.reserve(4, 'Failed'), 'failed')
        self.store.fail(self.reserve(5, 'Unknown'), 'uncertain', uncertain=True)
        self.assertEqual(self.store.query()['total'], 2)
        options = self.store.filter_options()
        self.assertEqual(set(options['tags']), {'AB', 'Another', 'A_%', 'A_%x'})
        self.assertEqual(set(options['categories']), {'Movies-HD','Movies'})
        result = self.store.query(tag='A_%', category='Movies', feed_id='archive', search='Item')
        self.assertEqual([row['id'] for row in result['items']], [one])
        self.assertTrue({'submitted_at', 'detail_url'} <= result['items'][0].keys())
        self.assertFalse({'url','attempt_log','message','next_retry_at'} & result['items'][0].keys())
        self.assertEqual(self.store.query(tag='A_%', category='Movies-HD')['total'], 0)
        self.store.add_favorite(one)
        self.store.delete_history(one)
        self.assertEqual(self.store.query(tag='A_%')['total'], 0)
        self.assertEqual(self.store.query_favorites(tag='A_%',category='Movies')['total'], 1)
        self.assertEqual(self.store.filter_options(), options)
        self.assertEqual(engine.HistoryStore(self.path).query()['total'], 1)

    def test_cleanup_does_not_change_submission_time_or_order(self):
        one, two = self.reserve(1), self.reserve(2)
        for row, day in ((two, '02'), (one, '03')):
            with patch.object(engine,'_now', return_value=f'2026-01-{day}T01:00:00+00:00'):
                self.store.finish(row, 'qb', str(row)*40)
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET updated_at='2026-04-04',task_removed_at='2026-04-04' WHERE id=?", (two,))
        self.assertEqual([r['id'] for r in self.store.query()['items']], [one,two])
        self.assertEqual(self.store.query(status='removed')['items'][0]['submitted_at'], '2026-01-02T01:00:00+00:00')

    def test_search_saved_task_name_before_pagination_and_after_removal(self):
        ids = []
        for n in range(3):
            row = self.reserve(n, 'Tag' if n != 1 else 'Other')
            digest = str(n) * 40
            receipt = engine.CreatedTask('qb', digest, 100, 'qbittorrent', task_name=f'纪录片.Assignment_% {n}')
            self.store.finish(row, 'qb', digest, receipt=receipt)
            ids.append(row)
        self.store.add_favorite(ids[0])
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET task_removed_at=updated_at WHERE id=?", (ids[0],))
        reopened = engine.HistoryStore(self.path)
        results = reopened.query(search='assignment_%', tag='Tag', category='Movies', page_size=1, page=2)
        self.assertEqual(results['total'], 2)
        self.assertEqual([(r['id'], r['task_name']) for r in results['items']], [(ids[0], '纪录片.Assignment_% 0')])
        self.assertEqual(reopened.query(search='纪录片', status='removed')['total'], 1)
        self.assertEqual(reopened.query(search='assignment?%')['total'], 0)
        self.assertEqual(reopened.query_favorites(search='assignment')['total'], 0)

    def test_name_backfill_guards_generation_and_skips_unsafe_or_empty_names(self):
        row = self.reserve(1)
        self.store.finish(row, 'qb', 'a'*40)
        original, = self.store.history_name_targets()
        self.store.save_history_names([(original, 'Old Name')])
        self.store.save_history_names([(original, 'Stale Read')])
        target, = self.store.history_name_targets()
        for invalid in ('', None, 'https://example.invalid/?secret=x', 'magnet:?xt=urn', 'one\ntwo'):
            self.store.save_history_names([(target, invalid)])
        self.assertEqual(self.store.query()['items'][0]['task_name'], 'Old Name')
        with self.store._connection() as db:
            db.execute('UPDATE downloads SET task_generation=task_generation+1 WHERE id=?', (row,))
        self.store.save_history_names([(target, 'Wrong generation')])
        self.assertEqual(self.store.query(search='Old Name')['total'], 1)
        self.store.delete_history(row)
        self.store.save_history_names([(target, 'Deleted')])
        self.assertEqual(self.store.query()['total'], 0)

    def test_upgrade_preserves_proven_submission_and_recognizes_detached_favorite_reuse(self):
        original = self.reserve(1)
        self.store.finish(original, 'qb', 'a'*40)
        favorite = self.store.add_favorite(original)['id']
        self.store.delete_history(original)
        def reuse(favorite, verify):
            verify(favorite['torrent_hash'])
            return engine.ExistingTask('qb', favorite['torrent_hash'])
        replay = self.store.redownload_favorite(favorite, reuse)['record_id']
        kept = self.reserve(2)
        self.store.finish(kept, 'qb', 'b'*40)
        with self.store._connection() as db:
            db.execute('DROP TABLE rss_submissions')
            db.execute("UPDATE downloads SET message='下载内容已恢复，原任务仍在下载器中' WHERE id=?", (kept,))
        log = Mock()
        upgraded = engine.HistoryStore(self.path, log=log)
        self.assertEqual([r['id'] for r in upgraded.query()['items']], [kept])
        self.assertEqual(upgraded.get_favorite(favorite)['current_history_id'], replay)
        self.assertIn('下载内容已恢复', str(log.mock_calls))
        self.assertIn('复用', str(log.mock_calls))

    def test_upgrade_migrates_read_retry_and_logs_old_events_once(self):
        one, failure, closed = [self.reserve(i) for i in range(3)]
        self.store.finish(one, 'qb', 'a'*40)
        with self.store._connection() as db:
            db.execute('DROP TABLE rss_submissions')
            db.execute("UPDATE downloads SET kind='feed',status='failed',attempts=2,next_retry_at='2027-01-01',message='private' WHERE id=?", (failure,))
            db.execute("UPDATE downloads SET kind='transfer', status='success' WHERE id=?", (closed,))
            db.execute("INSERT INTO rss_reads(feed_id,source,history_id,retry_count,interval_minutes,failure_streak) VALUES ('archive','dummy',?,3,5,2)", (failure,))
            db.execute('CREATE TABLE IF NOT EXISTS download_failures(download_id, attempt, at, message)')
            db.execute("INSERT INTO download_failures VALUES (?,2,'2026-10-01','private')", (failure,))
        log = Mock()
        store = engine.HistoryStore(self.path, log=log)
        self.assertEqual([r['id'] for r in store.query()['items']], [one])
        with store._connection() as db:
            row = db.execute('SELECT attempts,next_retry_at,failure_streak,history_id FROM rss_reads').fetchone()
            self.assertEqual(tuple(row), (2,'2027-01-01',2,None))
            self.assertFalse(db.execute("SELECT count(*) FROM downloads WHERE kind!='download'").fetchone()[0])
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='download_failures'").fetchone())
        self.assertGreaterEqual(log.call_count, 2)
        self.assertNotIn('private', str(log.mock_calls))
        log.reset_mock()
        engine.HistoryStore(self.path, log=log)
        log.assert_not_called()
