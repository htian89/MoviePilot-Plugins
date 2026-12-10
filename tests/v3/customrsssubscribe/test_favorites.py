import concurrent.futures
import importlib.util
from pathlib import Path
import tempfile
import threading
import unittest


ENGINE = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe/engine.py'
spec = importlib.util.spec_from_file_location('favorite_engine', ENGINE)
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)

HASH = 'abcd' * 16
URL = 'https://tracker.invalid/download?id=54&secret=ABC'
FEED = {'id': 'tv1', 'name': 'TV news', 'url': 'https://tracker.invalid/rss?secret=RSS',
        'downloader': 'QB server', 'save_path': '/downloads', 'tags': None, 'category': 'Series',
        'proxy': True, 'enabled': True}
ITEM = {'title': 'Spring (100%)', 'size': 345}


class FavoritesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'history.sqlite3'
        self.store = engine.HistoryStore(self.path)
        self.record = self.store.prepare(FEED, ITEM, URL)
        self.store.claim_hash(URL, HASH)
        self.store.finish(self.record, FEED['downloader'], HASH[:40])

    def bookmark(self):
        return self.store.add_favorite(self.record)['id']

    def test_snapshot_survives_forget_and_restart_without_public_private_fields(self):
        favorite_id = self.bookmark()
        self.assertEqual(self.bookmark(), favorite_id)
        self.assertEqual(self.store.query()['items'][0]['favorite_id'], favorite_id)
        self.assertTrue(self.store.save_metainfo(favorite_id, HASH, b'verified content'))
        self.assertFalse(self.store.save_metainfo(favorite_id, '0' * 40, b'changed'))
        self.store.delete_history(self.record)
        store = engine.HistoryStore(self.path)
        self.assertEqual(store.query()['total'], 0)
        self.assertEqual(store.historical_feeds(), [('tv1', 'TV news')])
        snapshot = store.get_favorite(favorite_id)
        self.assertEqual((snapshot['url'], snapshot['torrent_hash'], snapshot['tags'], snapshot['feed_url'],
                          snapshot['proxy'], snapshot['metainfo']),
                         (URL, HASH, None, 'https://tracker.invalid', True, b'verified content'))
        for search in ('100%', URL, HASH.upper(), 'tv1', 'tv news', 'QB server', 'Series'):
            row, = store.query_favorites(search=search, status='success', feed_id='tv1')['items']
            self.assertEqual((row['history_id'], row['has_metainfo']), (self.record, True))
            self.assertNotIn('secret', str(row))
            self.assertNotIn('metainfo', row)
        self.assertEqual(store.delete_favorite(favorite_id), 1)
        self.assertEqual(store.delete_favorite(favorite_id), 0)
        self.assertIsNone(store.get_favorite(favorite_id))

    def test_disallow_bookmarks_for_other_history_kinds_and_search_downloads(self):
        for value in (HASH, 'server', 'Series', 'tv1', '100%'):
            self.assertEqual(self.store.query(kind='download', search=value)['total'], 1)
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET kind='transfer' WHERE id=?", (self.record,))
        with self.assertRaises(ValueError):
            self.bookmark()
        with self.assertRaises(KeyError):
            self.store.add_favorite(self.record + 1)
        self.assertEqual(self.store.query(kind='download')['total'], 0)
        self.assertEqual(self.store.query(kind='transfer')['total'], 0)
        with self.assertRaises(ValueError):
            self.store.query(kind='sql')
        with self.assertRaises(ValueError):
            self.store.query_favorites(page=2 ** 64)
        with self.assertRaises(ValueError):
            self.store.query_favorites(page_size=201)

    def test_legacy_snapshot_only_uses_current_feed_origin_when_fingerprint_matches(self):
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET favorite_settings=NULL")
        wrong = dict(FEED, url='https://other.invalid/private')
        fid = self.store.add_favorite(self.record, [wrong])['id']
        self.assertFalse(self.store.get_favorite(fid)['feed_url'])
        self.store.delete_favorite(fid)
        fid = self.store.add_favorite(self.record, [FEED])['id']
        self.assertEqual(self.store.get_favorite(fid)['feed_url'], 'https://tracker.invalid')
        self.assertTrue(self.store.get_favorite(fid)['proxy'])

    def test_replay_existing_history_keeps_dedup_and_records_new_incarnation(self):
        fid = self.bookmark()
        with self.store._connection() as db:
            db.execute('INSERT INTO completed_transfers VALUES (?)', (self.record,))
            db.execute('INSERT INTO expiry_policies(feed_id,url_hash,hours) VALUES (?, ?, 24)',
                       ('tv1', engine._digest(FEED['url'])))
        def submit(fav, verify):
            verify(fav['torrent_hash'])
            return engine.CreatedTask('QB server', HASH[:40], 400, 'qbittorrent')
        result = self.store.redownload_favorite(fid, submit)
        self.assertEqual((result['status'], result['reused'], result['record_id']), ('success', False, self.record))
        self.assertEqual(self.store.query()['total'], 1)
        self.assertIsNone(self.store.prepare(FEED, ITEM, URL))
        with self.store._connection() as db:
            self.assertFalse(db.execute('SELECT 1 FROM completed_transfers').fetchone())
            row = db.execute('SELECT torrent_hash,expiry_added_at FROM downloads').fetchone()
            self.assertEqual(tuple(row), (HASH, 400))
        def reuse(fav, verify):
            verify(HASH)
            return engine.ExistingTask('QB server', HASH[:40])
        result = self.store.redownload_favorite(fid, reuse)
        self.assertTrue(result['success'] and result['reused'])
        self.assertEqual(self.store.get_favorite(fid)['replay_status'], 'success')

    def test_concurrent_replay_after_history_deletion_excludes_rss_and_second_worker(self):
        fid = self.bookmark()
        self.store.delete_history(self.record)
        worker = engine.HistoryStore(self.path)
        started, release = threading.Event(), threading.Event()
        def submit(fav, verify):
            verify(HASH)
            started.set()
            release.wait(5)
            return ('QB server', HASH[:40])
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(worker.redownload_favorite, fid, submit)
            try:
                self.assertTrue(started.wait(2))
                with self.assertRaises(engine.HistoryBusy):
                    self.store.redownload_favorite(fid, submit)
                with self.assertRaises(engine.HistoryBusy):
                    self.store.delete_favorite(fid)
                self.assertEqual(self.store.query()['total'], 0)
                new_id = self.store.get_favorite(fid)['current_history_id']
                with self.assertRaises(engine.HistoryBusy):
                    self.store.delete_history(new_id)
                self.assertIsNone(self.store.prepare(FEED, ITEM, URL))
                other = 'https://other.invalid/alternate'
                self.assertIsNotNone(self.store.prepare(FEED, ITEM, other))
                with self.assertRaises(engine.DuplicateTorrent):
                    self.store.claim_hash(other, HASH)
            finally:
                release.set()
            self.assertEqual(result.result()['status'], 'success')
        row, = self.store.query()['items']
        self.assertEqual((row['favorite_id'], row['status'], row['torrent_hash']), (fid, 'success', HASH))
        self.assertEqual(self.store.add_favorite(row['id'])['id'], fid)

    def test_wrong_content_is_rejected_and_uncertain_replay_blocks_until_forget(self):
        fid = self.bookmark()
        def wrong(fav, verify):
            verify('7' * 40)
            self.fail('a changed source must never reach downloader')
        result = self.store.redownload_favorite(fid, wrong)
        self.assertEqual((result['status'], self.store.query()['items'][0]['status']), ('failed', 'success'))
        def ambiguous(fav, verify):
            verify(HASH)
            raise TimeoutError('private URL')
        self.assertEqual(self.store.redownload_favorite(fid, ambiguous)['status'], 'uncertain')
        self.assertNotIn('private URL', str(self.store.query_favorites()))
        with self.assertRaises(engine.HistoryBusy):
            engine.HistoryStore(self.path).redownload_favorite(fid, ambiguous)
        self.assertIsNone(self.store.prepare(FEED, ITEM, URL))
        self.store.delete_history(self.record)
        self.assertEqual(self.store.redownload_favorite(fid, wrong)['status'], 'failed')

    def test_unknown_hash_requires_identity_and_original_pending_request_blocks_replay(self):
        fid = self.bookmark()
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET status='uncertain'")
        with self.assertRaises(engine.HistoryBusy):
            self.store.redownload_favorite(fid, lambda *_: self.fail('submitted'))
        new_id = self.store.prepare(FEED, ITEM, 'https://tracker.invalid/unknown')
        self.store.fail(new_id, 'failed')
        unknown_fid = self.store.add_favorite(new_id)['id']
        with self.assertRaises(ValueError):
            self.store.redownload_favorite(unknown_fid, lambda *_: self.fail('submitted'))

    def test_source_replacement_and_reuse_require_full_hash_verification(self):
        fid = self.bookmark()
        def truncated(fav, verify):
            verify(HASH[:40])
            self.fail('hash prefixes must not authenticate the original torrent')
        self.assertEqual(self.store.redownload_favorite(fid, truncated)['status'], 'failed')
        unverified = lambda *_: engine.ExistingTask('QB server', HASH[:40])
        self.assertEqual(self.store.redownload_favorite(fid, unverified)['status'], 'uncertain')

    def test_replay_does_not_reassign_accepted_history_to_a_different_feed(self):
        fid = self.bookmark()
        self.store.delete_history(self.record)
        changed = dict(FEED, id='other', name='Other', downloader='Other server')
        other = self.store.prepare(changed, ITEM, URL)
        self.store.claim_hash(URL, HASH)
        self.store.finish(other, 'Other server', HASH)
        def cannot_account_for_foreign_task(fav, verify):
            verify(HASH)
            self.fail('must check the other downloader before submitting')
        result = self.store.redownload_favorite(fid, cannot_account_for_foreign_task)
        self.assertEqual(result['status'], 'failed')
        def submit(fav, verify):
            self.assertEqual(fav['other_downloaders'], ['Other server'])
            verify(HASH, absent_downloaders=['Other server'])
            return engine.ExistingTask(fav['downloader'], HASH[:40])
        result = self.store.redownload_favorite(fid, submit)
        self.assertTrue(result['success'])
        self.assertEqual(self.store.query(feed_id='other')['items'][0]['downloader'], 'Other server')
        self.assertEqual(self.store.query(feed_id='tv1')['total'], 0)
        favorite = self.store.get_favorite(fid)
        self.assertEqual((favorite['current_history_id'], favorite['downloader']), (result['record_id'], 'QB server'))
        self.assertTrue(result['reused'])

    def test_favorite_before_acceptance_learns_confirmed_hash_only_for_original_source(self):
        url = 'https://tracker.invalid/later'
        identifier = self.store.prepare(FEED, ITEM, url)
        fid = self.store.add_favorite(identifier)['id']
        self.assertFalse(self.store.get_favorite(fid)['torrent_hash'])
        digest = '11' * 32
        self.store.claim_hash(url, digest)
        self.store.finish(identifier, 'QB server', digest[:40])
        self.assertEqual(self.store.get_favorite(fid)['torrent_hash'], digest)
        self.store.delete_history(identifier)
        self.assertEqual(self.store.get_favorite(fid)['torrent_hash'], digest)

    def test_removed_task_filter_is_history_only_and_reused_task_clears_it(self):
        fid = self.bookmark()
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET task_removed_at='2026-12-10T06:30:00+00:00' WHERE id=?", (self.record,))
        self.assertEqual(self.store.query(status='removed')['total'], 1)
        self.assertEqual(self.store.query(status='success')['total'], 0)
        with self.assertRaises(ValueError):
            self.store.query_favorites(status='removed')
        def reuse(fav, verify):
            verify(HASH)
            return engine.ExistingTask(fav['downloader'], HASH[:40])
        self.assertTrue(self.store.redownload_favorite(fid, reuse)['success'])
        self.assertEqual(self.store.query(status='removed')['total'], 0)
        self.assertEqual(self.store.query(status='success')['total'], 1)

    def test_old_inflight_cache_write_does_not_leave_a_bookmark_blocking_the_queue(self):
        fid = self.bookmark()
        # A request that started before upgrade used the previous UPDATE, which only wrote the bytes.
        with self.store._connection() as db:
            db.execute("UPDATE rss_favorites SET metainfo=? WHERE id=?", (b'old cache', fid))
        self.assertIsNone(self.store.next_favorite_to_cache())

    def test_source_mode_identifies_cached_magnet_and_signed_link_without_urls(self):
        fid = self.bookmark()
        self.assertEqual(self.store.query_favorites()['items'][0]['source_mode'], 'link')
        self.store.save_metainfo(fid, HASH, b'validated file')
        self.assertEqual(self.store.query_favorites()['items'][0]['source_mode'], 'cached')
        url = 'magnet:?xt=urn:btih:' + '23' * 20
        identifier = self.store.prepare(FEED, {'title': 'Magnet'}, url)
        self.store.add_favorite(identifier)
        row, = self.store.query_favorites(search='Magnet')['items']
        self.assertEqual(row['source_mode'], 'magnet')
        self.assertNotIn(url, str(row))
