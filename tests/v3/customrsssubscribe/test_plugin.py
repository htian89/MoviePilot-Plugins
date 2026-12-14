from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import importlib.util
import inspect
import json
import sqlite3
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

PACKAGE=Path(__file__).resolve().parents[3]/'plugins.v3/customrsssubscribe'


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((PACKAGE/'__init__.py').is_file(),'plugin adapter not implemented')
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data=Path(self.temp.name)
        class Base:
            def get_data_path(self):
                return data
        def module(name,**values):
            result=types.ModuleType(name)
            result.__dict__.update(values)
            return result
        class HttpError(Exception):
            def __init__(self,status_code,detail):
                self.status_code=status_code
                super().__init__(detail)
        self.http_error=HttpError
        modules={
            'app':module('app',__path__=[]),'app.plugins':module('app.plugins',_PluginBase=Base),
            'app.sdk':module('app.sdk',__path__=[]),
            'app.sdk.config':module('app.sdk.config',settings=types.SimpleNamespace(TZ='Asia/Shanghai')),
            'app.sdk.network':module('app.sdk.network',RssHelper=lambda:None),
            'app.sdk.services':module('app.sdk.services',DownloaderHelper=lambda:types.SimpleNamespace(get_configs=lambda:{})),
            'app.sdk.logging':module('app.sdk.logging',logger=types.SimpleNamespace(info=lambda *a:None,error=lambda *a:None,warning=lambda *a:None)),
            'app.schemas':module('app.schemas',__path__=[]),
            'app.schemas.types':module('app.schemas.types',MessageType=types.SimpleNamespace(Plugin='Plugin')),
            'app.api':module('app.api',__path__=[]),'app.api.dependencies':module('app.api.dependencies',__path__=[]),
            'app.api.dependencies.auth':module('app.api.dependencies.auth',get_current_active_superuser=lambda:None),
            'fastapi':module('fastapi',Depends=lambda fn:types.SimpleNamespace(dependency=fn),HTTPException=HttpError),
        }
        context=patch.dict(sys.modules,modules)
        context.start()
        self.addCleanup(context.stop)
        name='_customrss_plugin_test'
        spec=importlib.util.spec_from_file_location(name,PACKAGE/'__init__.py',submodule_search_locations=[str(PACKAGE)])
        plugin=importlib.util.module_from_spec(spec)
        sys.modules[name]=plugin
        spec.loader.exec_module(plugin)
        self.plugin_module=plugin
        self.plugin=plugin.CustomRssSubscribe()
        self.addCleanup(self.plugin.stop_service)
        self.enterContext(patch.object(plugin.SwarmNotifications, 'TIMEOUT', .3))
        self.enterContext(patch.object(plugin.SwarmNotifications, 'POLL_INTERVAL', .025))
        self.feeds=[{'id':'first','name':'A','url':'https://example.test/a','interval_minutes':5,'downloader':'qb','save_path':'/data/a'},
                    {'id':'second','name':'B','url':'https://example.test/b','interval_minutes':17,'downloader':'tr','save_path':'/data/b'}]

    def wait_for_messages(self, count):
        deadline = time.monotonic() + 1.5
        while self.plugin.post_message.call_count < count and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertEqual(self.plugin.post_message.call_count, count)

    def test_history_task_name_reads_legacy_receipts_without_a_removal_preview(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        route = next((r for r in self.plugin.get_api() if r['path'] == '/history/{record_id}/task-name'), None)
        self.assertIsNotNone(route, 'missing read-only history task name route')
        self.assertEqual((route['methods'], route['auth']), (['GET'], 'bear'))
        read_name = route['endpoint']
        self.assertIs(inspect.signature(read_name).parameters['_user'].default.dependency,
                      self.plugin_module.get_current_active_superuser)
        feed = self.plugin._feeds[0]
        store = self.plugin._store
        item = store.prepare(feed, {'title': 'RSS 标题'}, 'https://example.test/dl?passkey=EXAMPLE')
        digest = 'ab' * 20
        store.finish(item, 'qb', digest, client_type='qbittorrent', added_at=None)
        generation = self.plugin.history()['items'][0]['task_generation']
        qb = Mock()
        qb.torrents_info.return_value = [{'hash': digest.upper(), 'name': '下载器任务名称'}]
        service = types.SimpleNamespace(name='qb', type='qbittorrent', config=types.SimpleNamespace(enabled=True),
                                        instance=types.SimpleNamespace(qbc=qb))
        with patch.object(self.plugin_module, 'DownloaderHelper') as helper:
            helper.return_value.get_service.side_effect = lambda name: service if name == 'qb' else None
            self.assertEqual(read_name(item, generation), {'status': 'present', 'name': '下载器任务名称'})
            # Even an old receipt can rule out a same-hash task added after this submission.
            qb.torrents_info.return_value[0]['added_on'] = 4102444800
            self.assertEqual(read_name(item, generation), {'status': 'missing'})
            with self.assertRaises(self.http_error) as stale:
                read_name(item, generation + 1)
            self.assertEqual(stale.exception.status_code, 409)
            with self.assertRaises(self.http_error) as absent:
                read_name(item + 1, generation)
            self.assertEqual(absent.exception.status_code, 404)
            qb.torrents_info.side_effect = OSError('https://private.test/?passkey=EXAMPLE')
            with self.assertRaises(self.http_error) as offline:
                read_name(item, generation)
            self.assertEqual(offline.exception.status_code, 502)
            self.assertNotIn('EXAMPLE', str(offline.exception))
            with store._connection() as db:
                db.execute('UPDATE downloads SET task_removed_at=updated_at WHERE id=?', (item,))
            self.assertEqual(read_name(item, generation), {'status': 'removed'})
            self.assertEqual(qb.torrents_info.call_count, 3)

    def test_first_name_search_backfills_old_history_and_can_use_offline_snapshot(self):
        self.plugin.init_plugin({'enabled': False, 'feeds': self.feeds})
        store = self.plugin._store
        for index, feed in enumerate(self.plugin._feeds):
            record = store.prepare(feed, {'title': f'RSS {index}'}, f'https://example.test/{index}.torrent')
            store.finish(record, feed['downloader'], str(index + 1)*40)

        def resolve(client, targets):
            if client == 'tr':
                raise OSError('offline')
            return {r['id']: '下载器中改过的名称' for r in targets}

        resolver = Mock(side_effect=resolve)
        self.plugin._monitor.client.history_task_names = resolver
        result = self.plugin.history(search='改过', page_size=1)
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['title'], 'RSS 0')
        self.assertEqual(result['items'][0]['task_name'], '下载器中改过的名称')
        self.assertEqual(resolver.call_count, 2)
        self.assertEqual(self.plugin.history(search='RSS')['total'], 2)
        self.assertEqual(resolver.call_count, 2)
        self.plugin.init_plugin({'enabled': False, 'feeds': []})
        self.assertEqual(self.plugin.history(search='改过')['total'], 1)
        with patch.object(self.plugin._monitor, 'refresh_history_names', side_effect=sqlite3.OperationalError('locked')):
            self.assertEqual(self.plugin.history(search='改过')['total'], 1)

    def test_manual_removal_modes_forward_only_stored_identity_and_keep_record_on_failure(self):
        self.plugin.init_plugin({'enabled':True,'feeds':self.feeds})
        feed=self.plugin._feeds[0]
        digest='a'*40
        def make():
            row=self.plugin._store.prepare(feed, {'title':'Test'}, 'https://example.test/item')
            from _customrss_plugin_test.engine import CreatedTask
            receipt=CreatedTask('qb',digest,120,'qbittorrent','original',False)
            self.plugin._store.finish(row, 'qb', digest,receipt=receipt)
            return row
        with patch.object(self.plugin_module, 'TransferClient') as factory:
            row=make()
            self.assertTrue(self.plugin.delete_history(row)['success'])
            factory.assert_not_called()
            row=make()
            remove=factory.return_value.remove_history_task
            for mode,gen in [('other',1),('task',None),('task',-1),('task_files',0)]:
                with self.assertRaises(self.http_error):
                    self.plugin.delete_history(row, mode=mode, generation=gen)
            remove.assert_not_called()
            remove.return_value='missing'
            with self.assertRaises(self.http_error) as missing:
                self.plugin.delete_history(row,mode='task_files',generation=1)
            self.assertEqual(missing.exception.status_code,409)
            remove.side_effect=RuntimeError('private user URL')
            with self.assertRaises(self.http_error) as uncertain:
                self.plugin.delete_history(row,mode='task',generation=1)
            self.assertEqual(uncertain.exception.status_code,502)
            self.assertNotIn('private',str(uncertain.exception))
            self.assertEqual(self.plugin.history()['total'],1)
            remove.side_effect=None
            remove.return_value='removed'
            self.assertEqual(self.plugin.delete_history(row,mode='task_files',generation=1)['task_status'],'removed')
            self.assertEqual(remove.call_args.args,('qb',digest))
            self.assertIs(remove.call_args.kwargs['delete_files'],True)
            row=make()
            remove.return_value='missing'
            self.assertEqual(self.plugin.delete_history(row,mode='task',generation=1)['task_status'],'missing')
            self.assertIs(remove.call_args.kwargs['delete_files'],False)

    def delete_endpoint(self, path):
        routes = {route['path']: route for route in self.plugin.get_api() if 'DELETE' in route['methods']}
        self.assertIn(path, routes)
        route = routes[path]
        self.assertEqual((route['methods'], route['auth']), (['DELETE'], 'bear'))
        administrator = inspect.signature(route['endpoint']).parameters['_user'].default.dependency
        self.assertIs(administrator, self.plugin_module.get_current_active_superuser)
        return route['endpoint']

    def test_selected_record_preserves_other_submission_and_dedup_until_last_owner(self):
        delete = self.delete_endpoint('/history/{record_id}/selected')
        self.plugin.init_plugin({'feeds': self.feeds})
        store = self.plugin._store
        first, second = self.plugin._feeds
        digest = 'a' * 40
        selected_url = 'https://example.test/first.torrent'
        selected_item = {'title': 'First', 'link': 'https://example.test/details.php?id=1'}
        selected = store.prepare(first, selected_item, selected_url)
        store.finish(selected, 'qb', digest)
        keep_url = 'https://example.test/second.torrent'
        keep = store.prepare(second, {'title': 'Second'}, keep_url)
        store.finish(keep, 'tr', digest.upper())
        hidden = store.prepare(first, {'title': 'Already present'}, 'https://example.test/hidden')
        store.finish(hidden, 'qb', digest, submitted=False)
        saved = store.add_favorite(selected)['id']
        saved_keep = store.add_favorite(keep)['id']
        alias = 'magnet:?xt=urn:btih:' + digest
        self.assertIsNone(store.prepare(first, {}, alias))

        with patch.object(self.plugin_module, 'TransferClient') as client:
            self.assertEqual(delete(selected, generation=1), {'success': True, 'deleted': 1})
            self.assertEqual(delete(selected, generation=1), {'success': True, 'deleted': 0})
            self.assertEqual([row['id'] for row in self.plugin.history()['items']], [keep])
            self.assertIsNone(store.get_favorite(saved)['current_history_id'])
            self.assertEqual(store.get_favorite(saved_keep)['current_history_id'], keep)
            for url in (selected_url, keep_url, alias):
                self.assertIsNone(store.prepare(first, {}, url))
            self.assertIsNone(store.prepare(first, selected_item, selected_url + '?new=1'))
            self.assertEqual(delete(keep, generation=1), {'success': True, 'deleted': 1})
            with store._connection() as db:
                self.assertIsNone(db.execute('SELECT id FROM downloads WHERE id=?', (hidden,)).fetchone())
            self.assertIsNone(store.get_favorite(saved_keep)['current_history_id'])
            self.assertIsNotNone(store.prepare(first, selected_item, selected_url + '?new=1'))
            self.assertIsNotNone(store.prepare(first, {}, alias))
            client.assert_not_called()

    def test_selected_delete_rejects_hidden_and_stale_rows_but_can_forget_removed_tasks(self):
        delete = self.delete_endpoint('/history/{record_id}/selected')
        self.plugin.init_plugin({'feeds': self.feeds})
        store = self.plugin._store
        feed = self.plugin._feeds[0]
        visible = store.prepare(feed, {}, 'https://example.test/visible')
        store.finish(visible, 'qb', 'b' * 40)
        pending = store.prepare(feed, {}, 'https://example.test/pending')
        hidden = store.prepare(feed, {}, 'https://example.test/hidden')
        store.finish(hidden, 'qb', 'c' * 40, submitted=False)
        with patch.object(self.plugin_module, 'TransferClient') as client:
            for row, generation in ((visible, 0), (pending, 0), (hidden, 0)):
                for mode in ('record', 'task', 'task_files'):
                    with self.assertRaises(self.http_error) as error:
                        delete(row, mode=mode, generation=generation, confirmation='token')
                    self.assertEqual(error.exception.status_code, 409)
            with store._connection() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM downloads').fetchone()[0], 3)
                db.execute('UPDATE downloads SET task_removed_at=updated_at WHERE id=?', (visible,))
            self.assertEqual(delete(visible, generation=1)['deleted'], 1)
            client.assert_not_called()

    def test_selected_task_removal_uses_legacy_confirmation_and_only_the_original_client(self):
        delete = self.delete_endpoint('/history/{record_id}/selected')
        self.plugin.init_plugin({'feeds': self.feeds})
        store = self.plugin._store
        selected = store.prepare(self.plugin._feeds[0], {}, 'https://example.test/first')
        keep = store.prepare(self.plugin._feeds[1], {}, 'https://example.test/second')
        digest = 'd' * 40
        store.finish(selected, 'qb', digest)
        store.finish(keep, 'tr', digest)
        with patch.object(self.plugin_module, 'TransferClient') as factory:
            client = factory.return_value
            with self.assertRaises(self.http_error) as unconfirmed:
                delete(selected, mode='task_files', generation=1)
            self.assertEqual(unconfirmed.exception.status_code, 409)
            client.remove_history_task.assert_not_called()

            def remove(downloader, task_hash, *, delete_files, confirmation, **identity):
                self.assertEqual((downloader, task_hash, delete_files, confirmation),
                                 ('qb', digest, True, 'token'))
                with self.assertRaises(self.http_error) as busy:
                    delete(selected, generation=1)
                self.assertEqual(busy.exception.status_code, 409)
                return 'removed'

            client.remove_history_task.side_effect = ['missing', TimeoutError()]
            for code in (409, 502):
                with self.assertRaises(self.http_error) as failure:
                    delete(selected, mode='task_files', generation=1, confirmation='token')
                self.assertEqual(failure.exception.status_code, code)
                self.assertEqual(self.plugin.history()['total'], 2)
            client.remove_history_task.side_effect = remove
            response = delete(selected, mode='task_files', generation=1, confirmation='token')
            self.assertEqual(response, {'success': True, 'deleted': 1, 'task_status': 'removed'})
            self.assertEqual([row['id'] for row in self.plugin.history()['items']], [keep])
            self.assertEqual(delete(selected, mode='task', generation=1)['task_status'], 'record_missing')
            self.assertEqual(client.remove_history_task.call_count, 3)

    def test_history_unfavorite_finds_replacement_id_and_concurrent_requests_are_idempotent(self):
        remove = self.delete_endpoint('/history/{record_id}/favorite')
        self.plugin.init_plugin({'feeds': self.feeds})
        store = self.plugin._store
        feed = self.plugin._feeds[0]
        selected = store.prepare(feed, {}, 'https://example.test/selected')
        keep = store.prepare(feed, {}, 'https://example.test/keep')
        for row in (selected, keep):
            store.finish(row, 'qb', 'e' * 40)
        old = store.add_favorite(selected)['id']
        keep_id = store.add_favorite(keep)['id']
        store.delete_favorite(old)
        current = store.add_favorite(selected)['id']
        self.assertNotEqual(old, current)

        barrier = threading.Barrier(2)
        def remove_once():
            barrier.wait(timeout=5)
            return remove(selected, generation=1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(remove_once) for _ in range(2)]
            responses = [request.result(timeout=5) for request in requests]
        self.assertCountEqual(responses, [{'success': True, 'deleted': 1}, {'success': True, 'deleted': 0}])
        self.assertIsNone(store.get_favorite(current))
        self.assertEqual(store.get_favorite(keep_id)['current_history_id'], keep)
        self.assertEqual(self.plugin.history()['total'], 2)

    def test_history_unfavorite_preserves_live_replay_stale_hidden_and_detached_favorites(self):
        remove = self.delete_endpoint('/history/{record_id}/favorite')
        self.plugin.init_plugin({'feeds': self.feeds})
        store = self.plugin._store
        feed = self.plugin._feeds[0]
        row = store.prepare(feed, {}, 'https://example.test/submitted')
        digest = 'f' * 40
        store.finish(row, 'qb', digest)
        saved = store.add_favorite(row)['id']
        hidden = store.prepare(feed, {}, 'https://example.test/existing')
        store.finish(hidden, 'qb', 'a' * 40, submitted=False)
        hidden_saved = store.add_favorite(hidden)['id']

        def replay(snapshot, verify):
            verify(digest)
            with self.assertRaises(self.http_error) as busy:
                remove(row, generation=1)
            self.assertEqual(busy.exception.status_code, 409)
            return 'qb', digest

        self.assertTrue(store.redownload_favorite(saved, replay)['success'])
        for record_id, generation in ((row, 1), (hidden, 0)):
            with self.assertRaises(self.http_error) as rejected:
                remove(record_id, generation=generation)
            self.assertEqual(rejected.exception.status_code, 409)
        self.assertEqual(store.get_favorite(hidden_saved)['current_history_id'], hidden)
        self.assertEqual(store.get_favorite(saved)['current_history_id'], row)
        store.delete_history(row)
        self.assertEqual(remove(row, generation=2), {'success': True, 'deleted': 0})
        self.assertIsNone(store.get_favorite(saved)['current_history_id'])

    def test_legacy_task_deletion_requires_preview_of_actual_target(self):
        self.plugin.init_plugin({'feeds': self.feeds})
        rec = self.plugin._store.prepare(self.plugin._feeds[0],{'title':'Old'},'https://example.test/job')
        self.plugin._store.finish(rec, 'qb', 'b'*40)
        item, = self.plugin.history()['items']
        self.assertTrue(item['needs_task_preview'])
        with patch.object(self.plugin_module, 'TransferClient') as factory:
            client = factory.return_value
            client.preview_history_task.return_value = dict(status='present', name='Actual',save_path='/test',
                                                            added_at=123, confirmation='token')
            reply = self.plugin.history_task(rec,generation=item['task_generation'])
            self.assertEqual(reply['name'], 'Actual')
            with self.assertRaises(self.http_error) as blocked:
                self.plugin.delete_history(rec,mode='task_files',generation=item['task_generation'])
            self.assertEqual(blocked.exception.status_code, 409)
            client.remove_history_task.assert_not_called()
            client.remove_history_task.return_value='removed'
            self.plugin.delete_history(rec,mode='task_files',generation=item['task_generation'],confirmation=reply['confirmation'])
            self.assertEqual(client.remove_history_task.call_args.kwargs['confirmation'],'token')
            response=self.plugin.delete_history(rec,mode='task_files',generation=item['task_generation'],confirmation='token')
            self.assertEqual(response['task_status'],'record_missing')
            self.assertEqual(client.remove_history_task.call_count,1)

    def test_favorite_routes_remain_admin_only_and_survive_history_deletion(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        paths = {(r['path'], method): r for r in self.plugin.get_api() for method in r['methods']}
        for path, method in [('/history/{record_id}/favorite','PUT'), ('/favorites','GET'),
                             ('/favorites/{favorite_id}','DELETE'), ('/favorites/{favorite_id}/redownload','POST')]:
            self.assertEqual((paths[path, method]['auth'], paths[path, method]['methods']), ('bear', [method]))
        feed = self.plugin._feeds[0]
        url = 'https://example.test/saved.torrent'
        store = self.plugin._store
        row = store.prepare(feed, {'title':'A saved film'}, url)
        store.finish(row, 'qb', 'd'*40)
        with patch.object(self.plugin_module.DownloaderAdapter, 'favorite_metainfo', return_value=b'fixture'):
            saved = self.plugin.add_favorite(row)
            self.wait_for_cached(store, 1)
        fid = saved['favorite_id']
        self.assertEqual(self.plugin.history(kind='download')['items'][0]['favorite_id'], fid)
        self.plugin.delete_history(row)
        self.assertEqual(self.plugin.favorites(search='film', feed_id='first')['total'], 1)
        class Provider:
            def submit(_, snapshot, item, url, *, expected_hash, metainfo, claim_hash, capture_receipt):
                self.assertTrue(capture_receipt)
                self.assertEqual(metainfo, b'fixture')
                self.assertEqual(expected_hash,'d'*40)
                claim_hash(expected_hash)
                return 'qb', expected_hash
        with patch.object(self.plugin_module, 'DownloaderAdapter', return_value=Provider()):
            self.assertTrue(self.plugin.redownload_favorite(fid)['success'])
        self.assertTrue(self.plugin.delete_favorite(fid)['success'])
        self.assertEqual(self.plugin.favorites()['total'],0)
        self.assertEqual(store.query()['total'],1)

    def test_five_favorites_finish_while_first_cache_fetch_is_blocked(self):
        self.plugin.init_plugin({'feeds': self.feeds})
        store = self.plugin._store
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        rows = []
        for i in range(5):
            url = f'https://example.test/saved/{i}'
            record = store.prepare(self.plugin._feeds[0], {}, url)
            store.finish(record, 'qb', f'{i:040x}')
            rows.append(record)
        fetched = []
        def fetch(item):
            fetched.append(item['id'])
            if len(fetched) == 1:
                entered.set()
                release.wait(5)
            return b'cached'
        def save_all():
            for record in [*rows, rows[0]]:
                self.plugin.add_favorite(record)
            finished.set()
        with patch.object(self.plugin_module.DownloaderAdapter, 'favorite_metainfo', side_effect=fetch):
            with ThreadPoolExecutor(1) as pool:
                call = pool.submit(save_all)
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertTrue(finished.wait(1), 'a slow metainfo source blocked bookmark acknowledgements')
                    saved = store.query_favorites()['items']
                    self.assertEqual(len(saved), 5)
                    self.assertEqual(len(fetched), 1)
                    self.assertEqual({row['source_mode'] for row in saved}, {'link'})
                    deleted = next(row['id'] for row in saved if row['history_id'] == rows[2])
                    self.plugin.delete_favorite(deleted)
                finally:
                    release.set()
                call.result(3)
            self.wait_for_cached(store, 4)
            self.assertEqual(len(fetched), 4)
            self.assertNotIn(deleted, fetched)

    def test_pending_cache_survives_reload_and_failed_source_keeps_original_link(self):
        self.plugin.init_plugin({'feeds': self.feeds})
        store = self.plugin._store
        self.plugin.stop_service()
        rows = []
        for i in range(3):
            row = store.prepare(self.plugin._feeds[0], {}, f'https://example.test/pending/{i}')
            store.finish(row, 'qb', f'{i:040x}')
            rows.append(store.add_favorite(row)['id'])
        calls = []
        def fetch(item):
            calls.append(item['id'])
            if item['id'] == rows[0]:
                raise OSError('fixture')
            return b'cached'
        with patch.object(self.plugin_module.DownloaderAdapter, 'favorite_metainfo', side_effect=fetch):
            self.plugin.init_plugin({'feeds': self.feeds})
            self.wait_for_cached(store, 2)
        self.assertEqual(calls, rows)
        self.assertIsNone(store.next_favorite_to_cache())
        self.assertEqual({item['id']: item['source_mode'] for item in store.query_favorites()['items']},
                         {rows[0]: 'link', rows[1]: 'cached', rows[2]: 'cached'})

    def test_cache_recovers_bookmark_committed_by_a_stopped_instance(self):
        self.plugin.init_plugin({'feeds': self.feeds})
        old_store = self.plugin._store
        row = old_store.prepare(self.plugin._feeds[0], {}, 'https://example.test/late')
        old_store.finish(row, 'qb', 'd' * 40)
        self.plugin.stop_service()
        with patch.object(self.plugin_module.FavoriteCache, 'RESCAN_SECONDS', .05, create=True), patch.object(
                self.plugin_module.DownloaderAdapter, 'favorite_metainfo', return_value=b'fixture'):
            self.plugin.init_plugin({'feeds': self.feeds})
            # An old request commits after the new worker checked its startup queue.
            old_store.add_favorite(row)
            self.wait_for_cached(old_store, 1)

    def wait_for_cached(self, store, count):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if sum(row['has_metainfo'] for row in store.query_favorites()['items']) == count:
                return
            time.sleep(.01)
        self.fail('favorite cache did not finish')

    def test_refresh_limit_blocks_whole_batch_and_notifies_once_until_recovered(self):
        config = {'enabled': True, 'notify': True, 'feeds': [dict(self.feeds[0], max_new_per_refresh=10)]}
        entries = [{'title': f'Item {i}', 'link': f'https://example.test/torrent/{i}'} for i in range(20)]
        self.plugin._fetch = lambda _: entries
        self.plugin._submit = Mock(return_value=('qb', 'a' * 40))
        self.plugin.post_message = Mock()
        self.plugin.init_plugin(config)
        self.assertEqual(self.plugin.refresh_feed('first').get('held'), 20)
        self.plugin.retry_pending()  # An idle retry scan must not release the hold.
        self.plugin.init_plugin(config)
        self.assertEqual(self.plugin.run(feed_id='first')['results']['first'].get('held'), 20)
        self.plugin._submit.assert_not_called()
        self.assertEqual(self.plugin._store.query()['total'], 0)
        self.plugin.post_message.assert_called_once()
        notice = self.plugin.post_message.call_args.kwargs
        self.assertIn('整批暂缓', notice['title'])
        self.assertIn('20', notice['text'])
        self.assertIn('10', notice['text'])
        entries.clear()
        self.plugin.refresh_feed('first')  # An actual successful empty read ends the episode.
        entries.extend({'title': 'Next', 'link': f'https://example.test/new/{i}'} for i in range(11))
        self.assertEqual(self.plugin.refresh_feed('first')['held'], 11)
        self.assertEqual(self.plugin.post_message.call_count, 2)

    def test_install_defaults_cannot_start_downloads(self):
        self.plugin.init_plugin()
        self.assertFalse(self.plugin.get_state())
        self.assertEqual(self.plugin.get_service(),[])
        self.assertFalse(self.plugin.run()['success'])

    def test_notification_switches_gate_new_and_failed_tasks_independently(self):
        first = dict(self.feeds[0], blacklist=['blocked'])
        second = dict(self.feeds[1], notify=False, notify_failure=True)
        third = dict(self.feeds[1], id='third', notify=True, notify_failure=True)
        self.plugin.post_message = Mock()
        def run(feed_id):
            self.plugin._fetch = lambda feed: [{'title':'Episode', 'link': 'https://site.test/' + feed_id},
                                                {'title':'blocked', 'link':'https://site.test/ignore'}]
            return self.plugin.refresh_feed(feed_id)
        self.plugin._submit = lambda *a: ('qb', '1' * 40)
        self.plugin.init_plugin({'enabled': True, 'feeds':[first]})
        self.assertIs(self.plugin.get_form()[1]['notify'], False)
        self.assertIs(self.plugin._feeds[0]['notify'], True)
        self.assertEqual(run('first')['downloaded'], 1)
        self.plugin.post_message.assert_not_called()
        self.plugin.init_plugin({'enabled':True, 'notify':True, 'feeds':[first,second,third]})
        self.plugin._submit = Mock(side_effect=RuntimeError('https://secret.test/token?passkey=private'))
        self.assertEqual(run('second')['uncertain'], 2)
        self.plugin.post_message.assert_not_called()
        self.plugin._fetch = lambda _: [{'title':'New episode https://site.test/page?passkey=private',
                                        'link':'https://site.test/new?passkey=private'}]
        self.plugin._submit = lambda *a: ('qb', '2' * 40)
        self.assertEqual(self.plugin.run(feed_id='first')['results']['first']['downloaded'], 1)
        self.wait_for_messages(1)
        message = self.plugin.post_message.call_args.kwargs
        self.assertEqual(message['mtype'], 'Plugin')
        self.assertIn('新增下载', message['title'])
        self.assertIn('New episode', message['text'])
        self.assertIn('qb', message['text'])
        self.assertIn(first['name'], message['text'])
        self.assertNotIn('private', str(message))
        self.plugin.run(feed_id='first')
        self.assertEqual(self.plugin.post_message.call_count, 1)
        self.plugin._fetch = lambda _: [{'title':'Reused','link':'https://site.test/reuse'}]
        engine = sys.modules[self.plugin_module.__name__ + '.engine']
        self.plugin._submit = lambda *a: engine.ExistingTask('tr', '4' * 40)
        self.assertEqual(self.plugin.refresh_feed('third')['duplicate'], 1)
        self.assertEqual(self.plugin.post_message.call_count, 1)
        self.plugin._fetch = lambda _: [{'title':'Ambiguous','link':'https://site.test/uncertain'}]
        self.plugin._submit = Mock(side_effect=RuntimeError('arbitrary private text'))
        self.assertEqual(self.plugin.refresh_feed('third')['uncertain'], 1)
        self.assertIn('待确认', self.plugin.post_message.call_args.kwargs['title'])
        self.assertNotIn('arbitrary private', str(self.plugin.post_message.call_args))

    def test_default_failure_switch_mutes_only_that_subscription(self):
        self.plugin.post_message = Mock()
        self.plugin.init_plugin({'enabled': True, 'notify': True, 'feeds': [
            dict(self.feeds[0], retry_count=0), dict(self.feeds[1], retry_count=0, notify_failure=True)]})
        self.assertFalse(self.plugin._feeds[0]['notify_failure'])
        self.plugin._fetch = lambda _: False
        for feed in self.plugin._feeds:
            for _ in range(3):
                self.plugin.refresh_feed(feed['id'])
        self.plugin.post_message.assert_called_once()
        self.assertIn('订阅：B', self.plugin.post_message.call_args.kwargs['text'])
        self.plugin._fetch = lambda _: [{'title': 'Rejected', 'link': 'https://example.test/rejected'}]
        self.plugin._submit = Mock(side_effect=self.plugin_module.SubmissionRejected.known('拒绝'))
        self.assertEqual(self.plugin.run('first')['results']['first']['failed'], 1)
        self.plugin.post_message.assert_called_once()

    def test_report_only_mode_keeps_downloads_off_and_uses_host_timezone(self):
        from zoneinfo import ZoneInfo
        config = {'daily_notify': True, 'feeds': self.feeds}
        self.plugin.init_plugin(config)
        self.assertTrue(self.plugin.get_state())
        self.assertFalse(self.plugin.run('first')['success'])
        self.plugin._fetch = Mock()
        self.assertTrue(self.plugin.refresh_feed('first')['skipped'])
        self.plugin.retry_pending()
        self.plugin._fetch.assert_not_called()
        report, = self.plugin.get_service()
        self.assertEqual((report['trigger'], report['kwargs']['hour'], report['kwargs']['minute']), ('cron', 10, 0))
        self.plugin.post_message = Mock()
        with patch.object(self.plugin_module, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 15, 10, 0, tzinfo=ZoneInfo('Asia/Shanghai'))
            report['func'](**report['func_kwargs'])
            report['func'](**report['func_kwargs'])
            clock.now.assert_called_with(ZoneInfo('Asia/Shanghai'))
        self.plugin.post_message.assert_called_once()
        message = self.plugin.post_message.call_args.kwargs
        self.assertIn('日报', message['title'])
        self.assertEqual(message['mtype'], 'Plugin')
        self.plugin.init_plugin(dict(config, daily_time='17:45'))
        job, = self.plugin.get_service()
        self.assertEqual((job['kwargs']['hour'], job['kwargs']['minute']), (17, 45))
        self.plugin.init_plugin(dict(config, enabled=True, daily_notify=False))
        report['func'](**report['func_kwargs'])
        self.plugin.post_message.assert_called_once()
        self.assertNotIn(report['id'], [j['id'] for j in self.plugin.get_service()])

    def test_daily_schedule_is_opt_in_and_ignores_invalid_time(self):
        self.plugin.init_plugin({'enabled': True, 'notify': True, 'feeds': self.feeds})
        form = self.plugin.get_form()[1]
        self.assertEqual((form['daily_notify'], form['daily_time']), (False, '10:00'))
        jobs = self.plugin.get_service()
        self.plugin.init_plugin({'enabled': True, 'daily_notify': True, 'daily_time': '24:90', 'feeds': self.feeds})
        self.assertEqual([j['id'] for j in self.plugin.get_service()], [j['id'] for j in jobs])

    def test_notification_errors_do_not_change_attempts_or_retry_new_download(self):
        self.plugin.init_plugin({'enabled':True, 'notify':True, 'feeds':[dict(self.feeds[0], notify_failure=True)]})
        self.plugin.post_message = Mock(side_effect=OSError('channel failed'))
        self.plugin._fetch = lambda _: [{'title':'Example','link':'https://site.test/item'}]
        self.plugin._submit = Mock(side_effect=[self.plugin_module.SubmissionRejected.known('下载器明确拒绝'),
                                               ('qb', '5' * 40)])
        self.assertEqual(self.plugin.refresh_feed('first')['failed'], 1)
        self.assertIn('下载器明确拒绝', self.plugin.post_message.call_args.kwargs['text'])
        with closing(sqlite3.connect(self.plugin._store.path)) as db, db:
            db.execute("UPDATE downloads SET next_retry_at='2000-01-01T00:00:00+00:00'")
        self.plugin.retry_pending()
        self.plugin.retry_pending()
        self.assertEqual(self.plugin.refresh_feed('first')['duplicate'], 1)
        item, = self.plugin.history()['items']
        self.assertEqual(item['status'], 'success')
        with self.plugin._store._connection() as db:
            self.assertEqual(db.execute('SELECT attempts FROM downloads WHERE id=?', (item['id'],)).fetchone()[0], 2)
        self.assertEqual(self.plugin._submit.call_count, 2)
        self.wait_for_messages(2)
        self.assertIn('新增下载', self.plugin.post_message.call_args.kwargs['title'])

    def test_download_notification_prefers_client_data_and_falls_back_to_rss(self):
        self.plugin.init_plugin({'enabled': True, 'notify': True, 'feeds': [self.feeds[0]]})
        self.plugin.post_message = Mock()
        self.plugin._monitor.client.statistics = Mock(return_value={'size': 1536, 'seeders': 0})
        self.plugin._submit = lambda *a: ('qb', '1' * 40)
        self.plugin._fetch = lambda _: [{'title': 'Fixture', 'link': 'https://site.test/item',
                                         'size': 1024, 'leechers': 14}]
        self.assertEqual(self.plugin.refresh_feed('first')['downloaded'], 1)
        self.wait_for_messages(1)
        msg = self.plugin.post_message.call_args.kwargs['text']
        for field in ('文件大小：1.5 KiB', '做种人数：0', '下载人数：14'):
            self.assertIn(field, msg)
        self.assertEqual(self.plugin._monitor.client.statistics.call_args.args, ('qb', '1' * 40))
        self.plugin.refresh_feed('first')
        self.assertEqual(self.plugin.post_message.call_count, 1)

    def test_counts_arrive_on_second_read_without_delaying_other_downloads(self):
        self.plugin.init_plugin({'enabled': True, 'notify': True, 'feeds': [self.feeds[0]]})
        self.plugin.post_message = Mock()
        both_submitted = threading.Event()
        seed = 'a' * 40
        def submit(feed, item, url, generation):
            if item['title'] == 'second':
                both_submitted.set()
                return 'qb', 'b' * 40
            return 'qb', seed
        self.plugin._submit = submit
        self.plugin._fetch = lambda _: [{'title': n, 'link': 'https://site.test/' + n} for n in ('first','second')]
        self.plugin._monitor.client.statistics = Mock(side_effect=lambda downloader, digest, **kw:
            {'size': 1024, 'seeders': 5, 'leechers': 0} if both_submitted.is_set() else {'size': 1024})
        self.assertEqual(self.plugin.refresh_feed('first')['downloaded'], 2)
        self.wait_for_messages(2)
        self.assertTrue(all('下载人数：0' in call.kwargs['text'] and '做种人数：5' in call.kwargs['text']
                            for call in self.plugin.post_message.call_args_list))

    def test_blocked_statistics_sends_once_at_deadline_with_partial_rss_data(self):
        self.plugin.init_plugin({'enabled': True, 'notify': True, 'feeds': [self.feeds[0]]})
        self.plugin.post_message = Mock()
        release = threading.Event()
        self.addCleanup(release.set)
        def blocked(*args, on_partial):
            on_partial({'size': 2048, 'seeders': 3})
            release.wait(2)
            return {'seeders': 77, 'leechers': 4}
        self.plugin._monitor.client.statistics = Mock(side_effect=blocked)
        self.plugin._fetch = lambda _: [{'title':'fixture', 'link':'https://site.test/item', 'seeders': 0}]
        self.plugin._submit = lambda *a: ('qb', 'a' * 40)
        self.plugin.refresh_feed('first')
        self.wait_for_messages(1)
        self.assertIn('做种人数：3', self.plugin.post_message.call_args.kwargs['text'])
        self.assertIn('文件大小：2 KiB', self.plugin.post_message.call_args.kwargs['text'])
        self.assertIn('下载人数：暂未上报', self.plugin.post_message.call_args.kwargs['text'])
        release.set()
        time.sleep(0.05)
        self.assertEqual(self.plugin.post_message.call_count, 1)

    def test_complete_rss_counts_send_immediately_without_a_tracker_query(self):
        self.plugin.init_plugin({'enabled': True, 'notify': True, 'feeds': [self.feeds[0]]})
        self.plugin.post_message = Mock()
        self.plugin._monitor.client.statistics = Mock()
        self.plugin._submit = lambda *a: ('qb', '1' * 40)
        self.plugin._fetch = lambda _: [{'title': 'fixture', 'link': 'https://site.test/m',
                                         'seeders': 0, 'leechers': 0, 'size': 1}]
        self.plugin.refresh_feed('first')
        self.plugin.post_message.assert_called_once()
        self.plugin._monitor.client.statistics.assert_not_called()
        msg = self.plugin.post_message.call_args.kwargs['text']
        self.assertIn('做种人数：0', msg)
        self.assertIn('下载人数：0', msg)

    def test_disabling_notifications_cancels_pending_message(self):
        cfg = {'enabled': True, 'notify': True, 'feeds': [self.feeds[0]]}
        self.plugin.init_plugin(cfg)
        querying, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def pending(*args, **kwargs):
            querying.set()
            release.wait(2)
            finished.set()
            return {'seeders': 7, 'leechers': 0}
        self.plugin.post_message = Mock()
        self.plugin._monitor.client.statistics = pending
        self.plugin._submit = lambda *a: ('qb', '1' * 40)
        self.plugin._fetch = lambda _: [{'title': 'fixture', 'link': 'https://site.test/m'}]
        self.plugin.refresh_feed('first')
        self.assertTrue(querying.wait(1))
        self.plugin.init_plugin(dict(cfg, notify=False))
        release.set()
        self.assertTrue(finished.wait(1))
        self.plugin.post_message.assert_not_called()

    def test_reload_during_submit_suppresses_notification_from_old_settings(self):
        config = {'enabled': True, 'notify': True, 'feeds': [self.feeds[0]]}
        self.plugin.init_plugin(config)
        self.plugin.post_message = Mock()
        self.plugin._fetch = lambda _: [{'title': 'Example', 'link': 'https://site.test/item'}]
        def finish_after_reload(*args):
            self.plugin.init_plugin(dict(config, notify=False))
            return 'qb', '1' * 40
        self.plugin._submit = finish_after_reload
        self.assertEqual(self.plugin.refresh_feed('first'), {'skipped': True})
        self.assertEqual(self.plugin.history()['items'][0]['status'], 'success')
        self.plugin.post_message.assert_not_called()

    def test_read_and_transfer_errors_notify_once_per_new_failure(self):
        first = dict(self.feeds[0], retry_count=0, notify_failure=True)
        self.plugin.init_plugin({'enabled': True, 'notify': True, 'feeds': [first]})
        self.plugin.post_message = Mock()
        self.plugin._fetch = lambda _: False
        for _ in range(2):
            self.plugin.refresh_feed('first')
        self.plugin.post_message.assert_not_called()
        self.plugin.refresh_feed('first')
        self.assertEqual(self.plugin.post_message.call_count, 1)
        self.assertIn('RSS 读取失败', self.plugin.post_message.call_args.kwargs['title'])
        self.assertNotIn('文件大小', self.plugin.post_message.call_args.kwargs['text'])
        feed = self.plugin._feeds[0]
        row = self.plugin._store.prepare(feed, {'title':'Fixture', 'size': 2048, 'seeders': 0}, 'https://site.test/task?passkey=private')
        self.plugin._store.finish(row, 'original-client', '7' * 40)
        self.plugin._monitor.client.inspect = lambda *a: {'7' * 40: ('error', '磁盘错误')}
        self.plugin.retry_pending()
        self.plugin.retry_pending()
        self.wait_for_messages(2)
        self.assertIn('下载任务出错', self.plugin.post_message.call_args.kwargs['title'])
        self.assertIn('original-client', self.plugin.post_message.call_args.kwargs['text'])
        self.assertIn('文件大小：2 KiB', self.plugin.post_message.call_args.kwargs['text'])
        self.assertIn('做种人数：0', self.plugin.post_message.call_args.kwargs['text'])
        self.assertIn('下载人数：暂未上报', self.plugin.post_message.call_args.kwargs['text'])
        self.assertNotIn('passkey', str(self.plugin.post_message.call_args_list))

    def test_cron_and_interval_feeds_use_moviepilot_scheduler_and_keep_the_retry_job(self):
        from apscheduler.schedulers.background import BackgroundScheduler
        from zoneinfo import ZoneInfo

        zone = ZoneInfo('Asia/Shanghai')
        scheduler = BackgroundScheduler(timezone=zone)
        default = {key: value for key, value in self.feeds[0].items() if key != 'interval_minutes'}
        self.plugin.init_plugin({'enabled': True, 'feeds': [
            default, dict(self.feeds[1], interval_minutes=' 0  1 * * * '),
            dict(default, id='off', enabled=False, interval_minutes='*/15 * * * *'),
        ]})
        regular, daily, retry = self.plugin.get_service()
        self.assertEqual((regular['trigger'], regular['kwargs']['minutes']), ('interval', 5))
        self.assertEqual((retry['trigger'], retry['kwargs']['minutes']), ('interval', 1))
        self.assertEqual((daily['id'], daily['func_kwargs']['feed_id']), ('CustomRssSubscribe_second', 'second'))
        job = scheduler.add_job(daily['func'], daily['trigger'], kwargs=daily['func_kwargs'], **daily['kwargs'])
        self.assertEqual((job.max_instances, job.coalesce), (1, True))
        now = datetime(2026, 12, 6, 23, 50, tzinfo=zone)
        self.assertEqual(job.trigger.get_next_fire_time(None, now), datetime(2026, 12, 7, 1, tzinfo=zone))
        self.plugin.init_plugin({'enabled': True, 'feeds': [dict(default, interval_minutes='0 24 * * *')]})
        self.assertEqual(self.plugin.get_service(), [])

    def test_preview_unsaved_source_uses_draft_rules_without_running_plugin(self):
        route = next(r for r in self.plugin.get_api() if r['path'] == '/preview')
        self.assertEqual((route['methods'], route['auth']), (['POST'], 'bear'))
        seen = []
        date = datetime(2026, 5, 1, tzinfo=timezone.utc)
        private = 'https://rss.example/feed?passkey=private'
        def fetch(feed):
            seen.append((feed['url'], feed['proxy']))
            return [
                {'title': 'A', 'description': '<b>Movie</b>', 'enclosure': private, 'size': 123, 'pubdate': date},
                {'title': 'Movie CAM', 'link': private}, {'title': 'Movie 2', 'link': 'invalid'},
                None, {'title': '   '},
                *[{'title': 'Movie', 'link': private} for _ in range(55)],
            ]
        self.plugin._fetch = fetch
        result = route['endpoint']({'url': ' ' + private, 'proxy': True,
                                    'whitelist': 'movie', 'blacklist': ['cam']})
        self.assertEqual(seen, [(private, True)])
        self.assertEqual((result['total'], result['matched'], len(result['items'])), (58, 56, 50))
        self.assertEqual(result['items'][0], {'title': 'A', 'size': 123, 'published_at': date.isoformat(),
                         'matched': True, 'downloadable': True})
        self.assertEqual([(i['matched'], i['downloadable']) for i in result['items'][1:3]],
                         [(False, True), (False, False)])
        self.assertNotIn('passkey', json.dumps(result))

    def test_preview_empty_and_read_errors_do_not_create_history(self):
        self.plugin.init_plugin()
        payload = {'url': 'https://example.test/rss'}
        for entries in ([], False, None, OSError('passkey=private')):
            with self.subTest(entries=type(entries)):
                with patch.object(self.plugin, '_fetch') as fetch:
                    if isinstance(entries, OSError):
                        fetch.side_effect = entries
                    else:
                        fetch.return_value = entries
                    if entries == []:
                        self.assertEqual(self.plugin.preview(payload), {'items': [], 'total': 0, 'matched': 0})
                    else:
                        with self.assertRaises(self.http_error) as error:
                            self.plugin.preview(payload)
                        self.assertEqual(error.exception.status_code, 502)
                        self.assertNotIn('passkey', str(error.exception))
        self.assertEqual(self.plugin.history()['total'], 0)
        with patch.object(self.plugin, '_fetch') as fetch:
            for invalid in ({}, {'url': 'file:///tmp/file'}, dict(payload, proxy='false'),
                            dict(payload, whitelist=[123])):
                with self.assertRaises(self.http_error) as error:
                    self.plugin.preview(invalid)
                self.assertEqual(error.exception.status_code, 400)
            fetch.assert_not_called()

    def test_delete_history_api_maps_outcomes(self):
        route = next(r for r in self.plugin.get_api() if r['path'] == '/history/{record_id}')
        self.assertEqual((route['methods'], route['auth']), (['DELETE'], 'bear'))
        self.plugin.init_plugin()
        with patch.object(self.plugin._store, 'delete_history') as delete:
            delete.side_effect = [3, 0, self.plugin_module.HistoryBusy(), sqlite3.OperationalError('private')]
            self.assertEqual(route['endpoint'](1), {'success': True, 'deleted': 3})
            self.assertEqual(route['endpoint'](1), {'success': True, 'deleted': 0})
            for code in (409, 503):
                with self.assertRaises(self.http_error) as error:
                    route['endpoint'](1)
                self.assertEqual(error.exception.status_code, code)
                self.assertNotIn('private', str(error.exception))
            with self.assertRaises(self.http_error) as error:
                route['endpoint'](0)
            self.assertEqual(error.exception.status_code, 400)
            self.assertEqual(delete.call_count, 4)

    def test_each_feed_has_its_own_interval_and_callback(self):
        self.plugin.init_plugin({'enabled':True,'feeds':json.dumps(self.feeds)})
        jobs=self.plugin.get_service()
        self.assertEqual([job['kwargs']['minutes'] for job in jobs],[5,17,1])
        self.assertNotEqual(jobs[0]['id'],jobs[1]['id'])
        seen=[]
        self.plugin._fetch=lambda feed:(seen.append(feed['id']) or [])
        result=jobs[1]['func'](**jobs[1]['func_kwargs'])
        self.assertEqual(result['seen'],0)
        self.assertEqual(seen,['second'])

    def test_scheduler_logs_failures_skips_and_reuse_without_exposing_feed_secrets(self):
        feed = dict(self.feeds[0], id='Cookie: session=private', name='Authorization: Bearer private',
                    url='https://example.test/?passkey=private', blacklist=['blocked'], retry_count=0)
        self.plugin.post_message = Mock()
        self.plugin.init_plugin({'enabled': True, 'notify': False, 'feeds': [feed]})
        log = Mock()
        self.plugin._fetch = lambda _: None
        def run():
            return self.plugin.refresh_feed(feed['id'])
        from _customrss_plugin_test.engine import ExistingTask
        with patch.object(self.plugin_module, 'logger', log):
            self.assertEqual(run()['fetch_failed'], 1)
            self.plugin._fetch = lambda _: [
                {'title': f'{title} private', 'link': f'https://site.test/{title}?token=private'}
                for title in ('existing', 'refused', 'unknown', 'blocked')
            ] + [None]
            self.plugin._submit = Mock(side_effect=[ExistingTask('qb', '1'*40),
                self.plugin_module.SubmissionRejected('private'), TimeoutError('private')])
            result = run()
            self.assertEqual((result['duplicate'], result['failed'], result['uncertain'],
                              result['filtered'], result['invalid']), (1, 1, 1, 1, 1))
            self.assertEqual(result['downloaded'], 0)
            feed['max_new_per_refresh'] = 1
            self.plugin.init_plugin({'enabled': True, 'notify': False, 'feeds': [feed]})
            self.plugin._fetch = lambda _: [{'title': 'private', 'link': f'https://site.test/new{i}'} for i in range(2)]
            self.assertEqual(run()['held'], 2)
        self.plugin.post_message.assert_not_called()
        output = str(log.method_calls)
        for event in ('过期', '读取已恢复', '复用', '下载提交失败', '提交结果待确认', '过滤=1', '无效=1', '整批暂缓'):
            self.assertIn(event, output)
        for secret in ('private', 'site.test', 'example.test', 'Authorization', 'Cookie:'):
            self.assertNotIn(secret, output)

    def test_site_ua_is_optional_and_applies_to_saved_and_preview_reads(self):
        feed = dict(self.feeds[0], use_site_ua=True, proxy=True)
        sites = Mock()
        sites.list.return_value = [
            types.SimpleNamespace(url='https://sub.example.test/', ua='other'),
            types.SimpleNamespace(url='https://example.test:8080/', ua='other'),
            types.SimpleNamespace(url='https://EXAMPLE.test:443/', ua='Browser/1', cookie='private'),
        ]
        self.enterContext(patch.dict(sys.modules, {
            'app.db.oper.site': types.SimpleNamespace(SiteOper=lambda: sites),
            'app.domain.site': types.SimpleNamespace(is_valid_http_header_value=lambda ua: ua.isprintable()),
        }))
        parse = self.enterContext(patch.object(self.plugin_module, 'RssHelper')).return_value.parse
        parse.return_value = []
        self.plugin.init_plugin({'enabled': True, 'feeds': [feed, self.feeds[1]]})
        self.plugin.refresh_feed('second')
        parse.assert_called_once_with(self.feeds[1]['url'], proxy=False)
        sites.list.assert_not_called()
        self.plugin.run('first')
        parse.assert_called_with(feed['url'], proxy=True, timeout=60, ua='Browser/1')
        self.plugin.preview(feed)
        parse.assert_called_with(feed['url'], proxy=True, timeout=60, ua='Browser/1')
        sites.list.return_value[-1].ua = 'invalid\nheader'
        self.plugin.refresh_feed('first')
        parse.assert_called_with(feed['url'], proxy=True, timeout=60)
        sites.list.side_effect = OSError()
        self.plugin.preview(feed)
        parse.assert_called_with(feed['url'], proxy=True, timeout=60)
        with self.assertRaises(self.http_error):
            self.plugin.preview(dict(feed, use_site_ua='false'))
        with self.assertRaises(ValueError):
            self.plugin_module.parse_feeds([dict(feed, use_site_ua=1)])

    def test_host_rss_error_is_reported_as_fetch_failure(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        helper = types.SimpleNamespace(parse=lambda *args, **kwargs: False)
        with patch.object(self.plugin_module, 'RssHelper', return_value=helper):
            self.assertEqual(self.plugin.refresh_feed('first')['fetch_failed'], 1)

    def test_rss_read_failures_are_recorded_and_due_retry_processes_recovered_feed(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': [dict(self.feeds[0], retry_count=1)]})
        fetched = []
        def read(feed):
            fetched.append(feed['id'])
            if len(fetched) == 1:
                raise OSError('private signed URL')
            return [{'title': 'Recovered item', 'link': 'https://example.test/item'}]
        self.plugin._fetch = read
        self.plugin._submit = lambda *args: ('qb', 'a' * 40)
        self.assertEqual(self.plugin.refresh_feed('first')['fetch_failed'], 1)
        self.assertEqual(self.plugin.history(status='failed')['total'], 0)
        with self.plugin._store._connection() as db:
            entry = db.execute("SELECT * FROM rss_reads WHERE feed_id='first'").fetchone()
            self.assertEqual((entry['attempts'], entry['retry_count']), (1, 1))
            self.assertTrue(entry['next_retry_at'])
        self.plugin.refresh_feed('first')
        self.plugin.retry_pending()
        self.assertEqual(fetched, ['first'])
        with closing(sqlite3.connect(self.plugin._store.path)) as db, db:
            db.execute("UPDATE rss_reads SET next_retry_at='2000-01-01T00:00:00+00:00' WHERE feed_id='first'")
        self.plugin.retry_pending()
        history = self.plugin.history()['items']
        self.assertEqual([(r['kind'], r['status']) for r in history], [('download', 'success')])
        with self.plugin._store._connection() as db:
            self.assertEqual(tuple(db.execute("SELECT attempts,failure_streak,next_retry_at FROM rss_reads WHERE feed_id='first'").fetchone()), (0, 0, None))
        self.plugin.retry_pending()
        self.assertEqual(fetched, ['first', 'first'])

    def test_rss_failure_budget_exhaustion_allows_next_regular_poll(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': [dict(self.feeds[0], retry_count=0)]})
        self.plugin._fetch = lambda feed: None
        self.assertEqual(self.plugin.refresh_feed('first')['fetch_failed'], 1)
        self.assertEqual(self.plugin.history()['total'], 0)
        with self.plugin._store._connection() as db:
            self.assertIsNone(db.execute("SELECT next_retry_at FROM rss_reads WHERE feed_id='first'").fetchone()[0])
        self.assertEqual(len(self.plugin.get_service()), 2)
        self.plugin._fetch = lambda feed: []
        self.plugin.retry_pending()
        self.assertEqual(self.plugin.history()['total'], 0)
        result = self.plugin.refresh_feed('first')
        self.assertEqual(result['fetch_failed'], 0)
        self.assertEqual(self.plugin.history()['total'], 0)

    def test_changing_rss_source_cancels_its_pending_read_retry(self):
        config = dict(self.feeds[0], retry_count=3, retry_interval_minutes=12)
        self.plugin.init_plugin({'enabled': True, 'feeds': [config]})
        self.plugin._fetch = lambda feed: False
        self.plugin.refresh_feed('first')
        with self.plugin._store._connection() as db:
            self.assertTrue(db.execute("SELECT next_retry_at FROM rss_reads WHERE feed_id='first'").fetchone()[0])
        self.plugin.init_plugin({'enabled': True, 'feeds': [dict(config, url='https://example.test/new')]})
        with self.plugin._store._connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM rss_reads WHERE next_retry_at IS NOT NULL").fetchone())
        self.plugin._fetch = lambda feed: self.fail('new source was never scheduled for retry')
        self.plugin.retry_pending()
        self.assertEqual(self.plugin.history()['total'], 0)

    def test_default_tags_only_for_identified_qbittorrent_and_missing_tags(self):
        feeds = [
            self.feeds[0], self.feeds[1], dict(self.feeds[0], id='empty', tags=''),
            dict(self.feeds[0], id='custom', tags='tv'), dict(self.feeds[0], id='unknown', downloader='gone'),
        ]
        configs = {name: types.SimpleNamespace(type=kind) for name, kind in [('qb','qbittorrent'), ('tr','transmission')]}
        with patch.object(self.plugin_module, 'DownloaderHelper') as helper:
            helper.return_value.get_configs.return_value = configs
            self.plugin.init_plugin({'enabled': True, 'feeds': feeds})
        self.assertEqual([feed['tags'] for feed in self.plugin._feeds], ['MoviePilot,RSS', None, '', 'tv', None])
        with patch.object(self.plugin_module, 'DownloaderHelper') as helper:
            helper.return_value.get_configs.side_effect = OSError('offline')
            self.plugin.init_plugin({'enabled': True, 'feeds': feeds})
        self.assertEqual([feed['tags'] for feed in self.plugin._feeds], [None, None, '', 'tv', None])
        self.assertTrue(self.plugin.get_state())

    def test_old_jobs_cannot_run_after_reload_and_retry_job_id_is_reserved(self):
        feeds = [dict(self.feeds[0], id='retry_pending'), dict(self.feeds[1], id='pending')]
        self.plugin.init_plugin({'enabled': True, 'feeds': feeds})
        jobs = self.plugin.get_service()
        self.assertEqual(len({j['id'] for j in jobs}), 3)
        self.plugin.init_plugin({'enabled': True, 'feeds': feeds})
        self.plugin._fetch = lambda feed: self.fail('old refresh accessed RSS')
        for job in jobs:
            self.assertEqual(job['func'](**job['func_kwargs']), {'skipped': True})

    def test_pending_work_is_isolated_by_feed_and_phase_even_with_no_retries(self):
        no_retry = dict(self.feeds[0], id='observe-only', retry_count=0, auto_remove_hours=12)
        self.plugin.init_plugin({'enabled': True, 'feeds': [*self.feeds, no_retry]})
        events = []
        def retry(feed):
            events.append(('download', feed['id']))
            if feed['id'] == 'first':
                raise OSError('storage offline')
        def read(feed, fetch, *, retry_only=False):
            self.assertTrue(retry_only)
            events.append(('rss', feed['id']))
            raise OSError('RSS unavailable')
        def scan(feed, *, current):
            self.assertTrue(current())
            events.append(('transfer', feed['id']))
        self.plugin._engine.retry_due = retry
        self.plugin._reads.read = read
        self.plugin._monitor.scan = scan
        def expire(feed, *, current):
            self.assertTrue(current())
            events.append(('expiry', feed['id']))
        self.plugin._monitor.expire = expire
        self.plugin._monitor.check_sizes = lambda feed, *, current: events.append(('size', feed['id']))
        self.plugin.retry_pending()
        expected = [(phase, feed['id']) for feed in self.feeds for phase in ('download', 'rss', 'transfer', 'size')]
        self.assertCountEqual(events, [*expected, ('transfer', 'observe-only'), ('size', 'observe-only'), ('expiry', 'observe-only')])

    def test_transfer_scan_can_detect_a_stop_before_contacting_downloader(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        seen = []
        def scan(feed, *, current):
            self.assertTrue(current())
            self.plugin.stop_service()
            self.assertFalse(current())
            seen.append(feed['id'])
        self.plugin._monitor.scan = scan
        self.plugin.retry_pending()
        self.assertEqual(seen, ['first'])

    def test_invalid_or_disabled_config_cancels_persisted_retry_deadlines(self):
        configs = [{'enabled': False, 'feeds': self.feeds}, {'enabled': True, 'feeds': 'broken'}]
        for config in configs:
            with self.subTest(config=config):
                self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
                self.plugin._fetch = lambda feed: False
                self.plugin.refresh_feed('first')
                feed = self.plugin._feeds[0]
                url = 'https://example.test/' + str(config['enabled'])
                pending = self.plugin._store.prepare(feed, {'title': 'failed'}, url)
                self.plugin._store.fail(pending, '拒绝')
                due = """SELECT next_retry_at FROM downloads WHERE next_retry_at IS NOT NULL
                         UNION ALL SELECT next_retry_at FROM rss_reads WHERE next_retry_at IS NOT NULL"""
                with self.plugin._store._connection() as db:
                    self.assertGreaterEqual(len(db.execute(due).fetchall()), 2)
                self.plugin.init_plugin(config)
                self.assertFalse(self.plugin.get_state())
                with self.plugin._store._connection() as db:
                    self.assertFalse(db.execute(due).fetchall())

    def test_disabled_feed_runs_once_with_filters_batch_limit_and_dedup(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        first = dict(self.feeds[0], enabled=False, whitelist=['match'], max_new_per_refresh=1)
        self.plugin.init_plugin({'enabled': True, 'feeds': [first, self.feeds[1]]})
        items = [{'title': title, 'link': f'https://example.test/item/{i}'}
                 for i, title in enumerate(['Match A', 'Match B', 'Excluded'])]
        self.plugin._fetch = Mock(return_value=items)
        self.plugin._submit = Mock(return_value=('qb', 'a' * 40))
        self.assertEqual(self.plugin.run('first')['results']['first']['held'], 2)
        self.plugin._submit.assert_not_called()
        items.pop(1)
        result = self.plugin.run('first')['results']['first']
        self.assertEqual((result['downloaded'], result['filtered']), (1, 1))
        self.assertEqual(self.plugin.run('first')['results']['first']['duplicate'], 1)
        self.plugin._submit.assert_called_once()
        self.assertFalse(self.plugin._submit.call_args.args[0]['enabled'])
        self.assertEqual({call.args[0]['id'] for call in self.plugin._fetch.call_args_list}, {'first'})
        self.assertTrue(self.plugin.refresh_feed('first')['skipped'])
        self.assertEqual(set(self.plugin.run()['results']), {'second'})
        self.assertEqual([j['func_kwargs'].get('feed_id') for j in self.plugin.get_service()], ['second', None])

    def test_only_disabled_feeds_manual_failures_never_schedule_retries(self):
        feed = dict(self.feeds[0], enabled=False, retry_count=3)
        self.plugin.init_plugin({'enabled': True, 'feeds': [feed]})
        items = [{'title': 'A', 'link': 'https://example.test/item'}]
        self.plugin._fetch = Mock(side_effect=[False, items, items])
        adapter = self.enterContext(patch.object(self.plugin_module, 'DownloaderAdapter')).return_value
        adapter.submit.side_effect = [self.plugin_module.SubmissionRejected.known('拒绝'), ('qb', 'b' * 40)]
        self.assertEqual(self.plugin.run('first')['results']['first']['fetch_failed'], 1)
        self.assertEqual(self.plugin.run('first')['results']['first']['failed'], 1)
        with self.plugin._store._connection() as db:
            self.assertEqual(tuple(db.execute('SELECT enabled,next_retry_at FROM rss_reads').fetchone()), (0, None))
            self.assertEqual(tuple(db.execute('SELECT retry_enabled,next_retry_at FROM downloads').fetchone()), (0, None))
        self.plugin.retry_pending()
        self.assertFalse(self.plugin.run()['success'])
        self.assertFalse(self.plugin.run('missing')['success'])
        self.assertEqual(self.plugin._fetch.call_count, 2)
        self.assertEqual(self.plugin.run('first')['results']['first']['downloaded'], 1)
        self.plugin.init_plugin({'enabled': False, 'feeds': [feed]})
        self.assertFalse(self.plugin.run('first')['success'])

    def test_disabled_manual_download_still_checks_unknown_size_only_for_that_task(self):
        from _customrss_plugin_test.engine import CreatedTask
        raw = self.feeds[0]
        feed = dict(raw, enabled=False)
        self.plugin.init_plugin({'enabled': True, 'feeds': [raw]})
        self.plugin._fetch = Mock(side_effect=[[{'title': k, 'link': 'https://example.test/' + k}] for k in ('old', 'once')])
        self.plugin._submit = Mock(side_effect=[
            CreatedTask('qb', k * 40, 123, 'qbittorrent', 'service', size_check_pending=True) for k in 'ab'])
        self.assertEqual(self.plugin.run('first')['results']['first']['downloaded'], 1)
        self.plugin.init_plugin({'enabled': True, 'feeds': [feed]})
        self.assertEqual(self.plugin.run('first')['results']['first']['downloaded'], 1)
        self.plugin.init_plugin({'enabled': True, 'feeds': [feed]})
        client = self.plugin._monitor.client = Mock()
        client.size_observation.return_value = ('active', 101 * 2**30)
        def pause(*args, authorize, **kwargs):
            self.assertTrue(authorize())
            return 'paused'
        client.pause_large.side_effect = pause
        job, = self.plugin.get_service()
        self.assertNotIn('feed_id', job['func_kwargs'])
        for _ in range(2):
            job['func'](**job['func_kwargs'])
        self.assertEqual(client.pause_large.call_count, 1)
        self.assertEqual(client.pause_large.call_args.args[:2], ('qb', 'b' * 40))
        self.assertEqual(self.plugin._fetch.call_count, 2)

    def test_manual_run_reads_only_selected_feed_immediately_during_retry_wait(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        seen = []
        entries = [{'title': 'One', 'link': 'https://example.test/item'}]
        def fetch(feed):
            seen.append(feed['id'])
            return None if len(seen) == 1 else entries
        self.plugin._fetch = fetch
        self.plugin._submit = Mock(return_value=('qb', 'a' * 40))
        self.assertEqual(self.plugin.refresh_feed('first')['fetch_failed'], 1)
        self.plugin.refresh_feed('first')
        self.assertEqual(seen, ['first'])
        result = self.plugin.run('first')
        self.assertEqual(list(result['results']), ['first'])
        self.assertEqual(result['results']['first']['downloaded'], 1)
        self.assertEqual(self.plugin.run('first')['results']['first']['duplicate'], 1)
        self.assertEqual(seen, ['first'] * 3)
        self.plugin._submit.assert_called_once()

    def test_manual_run_reports_a_read_already_in_progress(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        started, release = threading.Event(), threading.Event()
        def fetch(feed):
            started.set()
            self.assertTrue(release.wait(5))
            return []
        self.plugin._fetch = Mock(side_effect=fetch)
        with ThreadPoolExecutor(1) as pool:
            scheduled = pool.submit(self.plugin.refresh_feed, 'first')
            try:
                self.assertTrue(started.wait(5))
                self.assertTrue(self.plugin.run('first')['results']['first'].get('skipped'))
            finally:
                release.set()
            self.assertEqual(scheduled.result()['seen'], 0)
        self.plugin._fetch.assert_called_once()

    def test_invalid_config_disables_all_jobs_and_preserves_data(self):
        self.plugin.init_plugin({'enabled':True,'feeds':self.feeds})
        path=self.plugin._store.path
        self.plugin.init_plugin({'enabled':True,'feeds':'[{secret-url invalid JSON'})
        self.assertFalse(self.plugin.get_state())
        self.assertEqual(self.plugin.get_service(),[])
        self.assertTrue(Path(path).exists())
        self.assertNotIn('secret-url',str(self.plugin.get_form()))

    def test_stop_disables_callbacks_until_reinitialized(self):
        self.plugin.init_plugin({'enabled':True,'feeds':self.feeds})
        job=self.plugin.get_service()[0]
        self.plugin.stop_service()
        self.assertEqual(self.plugin.get_service(),[])
        self.assertTrue(job['func'](**job['func_kwargs'])['skipped'])

    def test_history_api_filters_paginates_and_survives_new_plugin_instance(self):
        self.plugin.init_plugin({'enabled':True,'feeds':self.feeds})
        self.plugin._fetch=lambda feed:[{'title':'Example','enclosure':'https://site.test/torrent'}]
        self.plugin._submit=lambda feed,item,url,generation=None:('qb','a'*40)
        self.plugin.refresh_feed('first')
        result=self.plugin.history(search='Example',page=1,page_size=25)
        self.assertEqual(result['total'],1)
        self.assertNotIn('url', result['items'][0])
        self.assertEqual(result['items'][0]['detail_url'], '')
        rebuilt=type(self.plugin)()
        rebuilt.init_plugin({'enabled':False,'feeds':'[]'})
        self.assertEqual(rebuilt.history(status='success')['total'],1)

    def test_saved_history_query_is_used_by_detail_page(self):
        self.plugin.init_plugin({'history_search':'needle','history_status':'success','history_feed_id':'first',
                                 'history_page':2,'history_page_size':25})
        self.assertEqual(self.plugin.history_options()['query'], {
            'search': 'needle', 'status': 'success', 'feed_id': 'first', 'page': 2, 'page_size': 25,
        })

    def test_visual_editor_options_contain_only_supported_instance_names_and_types(self):
        legacy = dict(self.feeds[0])
        del legacy['id']
        self.plugin.init_plugin({'feeds': json.dumps([legacy])})
        configs = {name: types.SimpleNamespace(type=kind, password='sensitive')
                   for name, kind in [('qb-office', 'qbittorrent'), ('tr', 'transmission'), ('other', 'rtorrent')]}
        helper = types.SimpleNamespace(get_configs=lambda: configs)
        with patch.object(self.plugin_module, 'DownloaderHelper', return_value=helper):
            layout, model = self.plugin.get_form()
        self.assertEqual(self.plugin.get_render_mode(), ('vue', 'dist/assets'))
        self.assertFalse(layout)
        self.assertEqual(model['downloader_options'], [
            {'name': 'qb-office', 'type': 'qbittorrent'}, {'name': 'tr', 'type': 'transmission'},
        ])
        self.assertEqual(model['legacy_feed_ids'], [self.plugin._feeds[0]['id']])
        self.assertNotIn('sensitive', str(model))
        self.assertEqual(self.plugin.history_options()['feeds'], [
            {'id': self.plugin._feeds[0]['id'], 'name': 'A'}
        ])

    def test_categories_read_only_from_selected_qb_even_when_plugin_disabled(self):
        self.plugin.init_plugin({})
        entries = {name: {'savePath': '/private/path'} for name in ('TV/剧集', '01-test', 'anime')}
        qb = types.SimpleNamespace(torrents_categories=lambda: entries)
        service = types.SimpleNamespace(type='qbittorrent', config=types.SimpleNamespace(enabled=True),
                                        instance=types.SimpleNamespace(qbc=qb))
        with patch.object(self.plugin_module, 'DownloaderHelper') as helper:
            resolver = helper.return_value.get_service
            resolver.return_value = service
            route = next((r for r in self.plugin.get_api() if r['path'] == '/categories'), None)
            self.assertIsNotNone(route, 'missing qB category lookup')
            self.assertEqual((route['methods'], route['auth']), (['GET'], 'bear'))
            self.assertEqual(route['endpoint']('qb-office'), {'categories': ['01-test', 'anime', 'TV/剧集']})
            resolver.assert_called_once_with(name='qb-office', type_filter='qbittorrent')

    def test_categories_distinguish_empty_missing_and_failed_downloader(self):
        def offline():
            raise OSError('private address')
        service = types.SimpleNamespace(type='qbittorrent', config=types.SimpleNamespace(enabled=True),
                                        instance=types.SimpleNamespace(qbc=types.SimpleNamespace(torrents_categories=offline)))
        with patch.object(self.plugin_module, 'DownloaderHelper') as helper:
            helper.return_value.get_service.return_value = service
            with self.assertRaises(self.http_error) as err:
                self.plugin.categories('qb')
            self.assertEqual(err.exception.status_code, 502)
            self.assertNotIn('private address', str(err.exception))
            service.instance.qbc.torrents_categories = lambda: {}
            self.assertEqual(self.plugin.categories('qb'), {'categories': []})
            service.config.enabled = False
            with self.assertRaises(self.http_error) as err:
                self.plugin.categories('qb')
            self.assertEqual(err.exception.status_code, 404)
            helper.return_value.get_service.return_value = None
            with self.assertRaises(self.http_error) as err:
                self.plugin.categories('tr')
            self.assertEqual(err.exception.status_code, 404)

    def test_removed_subscription_remains_in_history_filter(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        feed = self.plugin._feeds[0]
        old = self.plugin._store.prepare(feed, {'title': 'previous'}, 'https://example.test/old')
        self.plugin._store.finish(old, 'qb', 'a'*40)
        self.plugin.init_plugin({'feeds': self.feeds[1:]})
        self.assertEqual(self.plugin.history_options()['feeds'],
                         [{'id': 'second', 'name': 'B'}, {'id': 'first', 'name': 'A'}])

    def test_adapter_claims_infohash_in_same_store_as_feed_history(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        self.plugin._fetch = lambda feed: [{'title': 'one', 'enclosure': 'https://example.test/one'}]
        def submit(feed, item, url, *, claim_hash, capture_receipt):
            self.assertTrue(capture_receipt)
            claim_hash('a' * 40)
            return feed['downloader'], 'a' * 40
        adapter = types.SimpleNamespace(submit=submit)
        with patch.object(self.plugin_module, 'DownloaderAdapter', return_value=adapter), \
                patch.object(self.plugin._store, 'claim_hash', create=True) as claim:
            self.assertEqual(self.plugin.refresh_feed('first')['downloaded'], 1)
        claim.assert_called_once_with('https://example.test/one', 'a' * 40)

    def test_invalid_history_parameters_return_http_400(self):
        self.plugin.init_plugin()
        for kwargs in ({'status':'invalid'}, {'page':0}, {'page_size':201}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(self.http_error) as caught:
                    self.plugin.history(**kwargs)
                self.assertEqual(caught.exception.status_code,400)

    def test_stop_during_first_download_does_not_claim_later_items(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        self.plugin._fetch = lambda feed: [
            {'title': title, 'enclosure': 'https://example.test/' + title} for title in ('one', 'two')]
        submitted = []
        def submit(feed, item, url, generation):
            submitted.append(item['title'])
            self.plugin.stop_service()
            return 'qb', 'a' * 40
        self.plugin._submit = submit
        self.assertEqual(self.plugin.refresh_feed('first'), {'skipped': True})
        self.assertEqual(submitted, ['one'])
        self.assertEqual(self.plugin.history()['total'], 1)

    def test_inflight_fetch_cannot_submit_after_stop_or_config_change(self):
        for change_config in (False,True):
            with self.subTest(change_config=change_config):
                self.plugin.init_plugin({'enabled':True,'feeds':self.feeds})
                def fetch(feed):
                    if change_config:
                        changed=[dict(item,save_path='/changed') for item in self.feeds]
                        self.plugin.init_plugin({'enabled':True,'feeds':changed})
                    else:
                        self.plugin.stop_service()
                    return [{'title':'Example','enclosure':'https://site.test/after-change-'+str(change_config)}]
                self.plugin._fetch=fetch
                adapter=types.SimpleNamespace(submit=lambda *args:self.fail('must not submit stale feed'))
                with patch.object(self.plugin_module,'DownloaderAdapter',return_value=adapter) as factory:
                    result=self.plugin.refresh_feed('first')
                self.assertEqual(result, {'skipped': True})
                self.assertEqual(self.plugin.history()['total'], 0)
                factory.assert_not_called()


if __name__=='__main__':
    unittest.main()
