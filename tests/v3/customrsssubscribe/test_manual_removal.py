import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock


path = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe/engine.py'
spec = importlib.util.spec_from_file_location('removal_engine', path)
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)

FEED = dict(id='jobs', name='Jobs', url='https://example.test/rss', downloader='client',
            save_path='', tags='', category='')
DIGEST = 'ab' * 20


class ManualRemovalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = engine.HistoryStore(Path(temp.name) / 'history.sqlite3')
        self.url = 'https://example.test/item'
        self.row = self.store.prepare(FEED, {'title':'Film'}, self.url)
        self.store.finish(self.row, 'client', DIGEST)
        self.bookmark = self.store.add_favorite(self.row)['id']

    def test_outer_request_has_only_its_target_keeps_bookmark_and_other_jobs_can_write(self):
        store = self.store
        concurrent = engine.HistoryStore(store.path)
        generation = store.query()['items'][0]['task_generation']
        def remove(target):
            self.assertEqual((target['downloader'],target['torrent_hash']), ('client', DIGEST))
            self.assertTrue(target['submitted_at'])
            with self.assertRaises(engine.HistoryBusy):
                concurrent.delete_history(self.row)
            with self.assertRaises(engine.HistoryBusy):
                concurrent.delete_with_task(self.row, generation, self.fail)
            with self.assertRaises(engine.HistoryBusy):
                concurrent.redownload_favorite(self.bookmark, self.fail)
            self.assertIsNone(concurrent.prepare(FEED, {'title':'Film'}, self.url))
            other = concurrent.prepare(FEED, {'title':'Other'}, self.url+'2')
            concurrent.finish(other, 'client', 'e'*40)
            return 'removed'
        self.assertEqual(store.delete_with_task(self.row, generation, remove), (1, 'removed'))
        self.assertEqual(store.delete_with_task(self.row, generation, self.fail), (0,'record_missing'))
        self.assertEqual(store.query()['items'][0]['title'],'Other')
        self.assertIsNone(store.get_favorite(self.bookmark)['current_history_id'])
        self.assertTrue(store.prepare(FEED, {'title':'Film'}, self.url))

    def test_manual_receipt_survives_restart_and_replay_without_enabling_auto_cleanup(self):
        from types import SimpleNamespace
        service=SimpleNamespace(type='qbittorrent',config=SimpleNamespace(config={'host':'http://example.test:8080', 'password':'old'}))
        key=engine.downloader_service_key(service)
        service.config.config['password']='new'
        self.assertEqual(key,engine.downloader_service_key(service))
        service.config.config['host']='http://different.test:8080'
        self.assertNotEqual(key,engine.downloader_service_key(service))
        created=engine.CreatedTask('client',DIGEST,555,'qbittorrent',key,False)
        runner=engine.RssEngine(self.store,lambda _: [{'title':'New','enclosure':self.url+'2'}],lambda *args:created)
        self.assertEqual(runner.refresh(FEED)['downloaded'],1)
        item=self.store.query(search='New')['items'][0]
        fid=self.store.add_favorite(item['id'])['id']
        def replay(snap,verify):
            verify(DIGEST)
            return created._replace(added_at=556)
        new=engine.HistoryStore(self.store.path)
        self.assertTrue(new.redownload_favorite(fid,replay)['success'])
        captured=[]
        def remove(target):
            captured.append(target)
            return 'removed'
        self.assertGreater(new.delete_with_task(item['id'],item['task_generation']+1,remove)[0],0)
        self.assertEqual((captured[0]['added_at'],captured[0]['client_type'],captured[0]['service_key']), (556,'qbittorrent',key))

    def test_unconfirmed_does_not_forget_or_hold_activity(self):
        for error in (TimeoutError(), RuntimeError('unavailable')):
            with self.assertRaises(type(error)):
                self.store.delete_with_task(self.row, 1, Mock(side_effect=error))
            self.assertEqual(self.store.query()['total'],1)
            self.assertIsNone(self.store.prepare(FEED, {'title':'Film'}, self.url))
        with self.assertRaises((ValueError,RuntimeError)):
            self.store.delete_with_task(self.row, 1, Mock(return_value=None))
        self.assertEqual(self.store.delete_with_task(self.row, 1, lambda _: 'missing'), (1,'missing'))

    def test_busy_related_task_is_detected_before_remote_mutation(self):
        other = self.store.prepare(FEED, {'title':'Other'}, self.url+'2')
        with self.store._connection() as db:
            db.execute('UPDATE downloads SET torrent_hash=? WHERE id=?',(DIGEST,other))
        with self.store.processing(other) as active:
            self.assertTrue(active)
            with self.assertRaises(engine.HistoryBusy):
                self.store.delete_with_task(self.row,1,self.fail)
        self.assertEqual(self.store.delete_with_task(self.row,1,lambda _: 'removed'),(2,'removed'))

    def test_stale_generation_hidden_or_detached_never_calls_downloader(self):
        with self.assertRaises((ValueError,engine.HistoryBusy)):
            self.store.delete_with_task(self.row,0,self.fail)
        other = self.store.prepare(FEED, {'title':'Pending'}, self.url+'2')
        with self.assertRaises((ValueError,engine.HistoryBusy)):
            self.store.delete_with_task(other,0,self.fail)
        with self.store._connection() as db:
            db.execute("UPDATE downloads SET task_removed_at=updated_at WHERE id=?", (self.row,))
        with self.assertRaises((ValueError,engine.HistoryBusy)):
            self.store.delete_with_task(self.row,1,self.fail)
        self.assertEqual(self.store.query()['total'],1)
