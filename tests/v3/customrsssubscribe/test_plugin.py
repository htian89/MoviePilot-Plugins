import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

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
            'app.sdk.network':module('app.sdk.network',RssHelper=lambda:None),
            'app.sdk.services':module('app.sdk.services',DownloaderHelper=lambda:types.SimpleNamespace(get_configs=lambda:{})),
            'app.sdk.logging':module('app.sdk.logging',logger=types.SimpleNamespace(info=lambda *a:None,error=lambda *a:None)),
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
        self.feeds=[{'id':'first','name':'A','url':'https://example.test/a','interval_minutes':5,'downloader':'qb','save_path':'/data/a'},
                    {'id':'second','name':'B','url':'https://example.test/b','interval_minutes':17,'downloader':'tr','save_path':'/data/b'}]

    def test_install_defaults_cannot_start_downloads(self):
        self.plugin.init_plugin()
        self.assertFalse(self.plugin.get_state())
        self.assertEqual(self.plugin.get_service(),[])
        self.assertFalse(self.plugin.run()['success'])

    def test_each_feed_has_its_own_interval_and_callback(self):
        self.plugin.init_plugin({'enabled':True,'feeds':json.dumps(self.feeds)})
        jobs=self.plugin.get_service()
        self.assertEqual([job['kwargs']['minutes'] for job in jobs],[5,17])
        self.assertNotEqual(jobs[0]['id'],jobs[1]['id'])
        seen=[]
        self.plugin._fetch=lambda feed:(seen.append(feed['id']) or [])
        result=jobs[1]['func'](**jobs[1]['func_kwargs'])
        self.assertEqual(result['seen'],0)
        self.assertEqual(seen,['second'])

    def test_host_rss_error_is_reported_as_fetch_failure(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        helper = types.SimpleNamespace(parse=lambda *args, **kwargs: False)
        with patch.object(self.plugin_module, 'RssHelper', return_value=helper):
            self.assertEqual(self.plugin.refresh_feed('first')['fetch_failed'], 1)

    def test_disabled_feed_has_no_job_and_cannot_run_manually(self):
        self.feeds[0]['enabled']=False
        self.plugin.init_plugin({'enabled':True,'feeds':self.feeds})
        self.assertEqual(len(self.plugin.get_service()),1)
        self.assertFalse(self.plugin.run('first')['success'])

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
        self.assertEqual(result['items'][0]['url'],'https://site.test/torrent')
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
        self.plugin._store.prepare(feed, {'title': 'previous'}, 'https://example.test/old')
        self.plugin.init_plugin({'feeds': self.feeds[1:]})
        self.assertEqual(self.plugin.history_options()['feeds'],
                         [{'id': 'second', 'name': 'B'}, {'id': 'first', 'name': 'A'}])

    def test_adapter_claims_infohash_in_same_store_as_feed_history(self):
        self.plugin.init_plugin({'enabled': True, 'feeds': self.feeds})
        self.plugin._fetch = lambda feed: [{'title': 'one', 'enclosure': 'https://example.test/one'}]
        def submit(feed, item, url, *, claim_hash):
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
                self.assertEqual(result['failed'],1)
                factory.assert_not_called()


if __name__=='__main__':
    unittest.main()
