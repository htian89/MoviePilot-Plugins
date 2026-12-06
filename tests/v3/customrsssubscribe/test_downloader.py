import importlib.util
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / 'plugins.v3/customrsssubscribe'
HASH = 'a' * 40
URL = 'magnet:?xt=urn:btih:' + HASH


def load_downloader():
    namespace = '_customrss_adapter_test'
    package = types.ModuleType(namespace)
    package.__path__ = [str(PACKAGE)]
    sys.modules[namespace] = package
    spec = importlib.util.spec_from_file_location(namespace + '.downloader', PACKAGE / 'downloader.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Qb:
    def __init__(self):
        self.rows = []
        self.added = []
        self.response = 'Ok.'
        self.appear = True

    def torrents_info(self, **kwargs):
        return list(self.rows)

    def torrents_add(self, **kwargs):
        self.added.append(kwargs)
        if self.appear:
            self.rows = [{'hash': HASH, 'save_path': kwargs['save_path'],
                          'category': kwargs['category'], 'tags': kwargs['tags'],
                          'auto_tmm': False}]
        return self.response


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((PACKAGE / 'downloader.py').is_file(), 'download adapter not implemented')
        self.module = load_downloader()
        self.qb = Qb()
        self.service = types.SimpleNamespace(name='qb-main', type='qbittorrent',
            instance=types.SimpleNamespace(qbc=self.qb), config=types.SimpleNamespace(enabled=True),
            module=types.SimpleNamespace(normalize_path=lambda path, name: '/mapped' + str(path)))
        self.helper = types.SimpleNamespace(get_service=lambda name: self.service if name=='qb-main' else None)
        self.feed = {'downloader':'qb-main','save_path':'/downloads/tv','tags':'rss,tv',
                     'category':'shows','proxy':False}

    def adapter(self, **kwargs):
        return self.module.DownloaderAdapter(self.helper, **kwargs)

    def test_qb_sets_category_tags_path_without_auto_management(self):
        result = self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(result, ('qb-main', HASH))
        args = self.qb.added[0]
        self.assertEqual(args['save_path'], '/mapped/downloads/tv')
        self.assertEqual(args['category'], 'shows')
        self.assertEqual(args['tags'], 'rss,tv')
        self.assertIs(args['use_auto_torrent_management'], False)

    def test_uppercase_magnet_scheme_is_not_fetched_as_http(self):
        def must_not_fetch(url,proxy):
            raise AssertionError('magnet must not use HTTP')
        self.assertEqual(self.adapter(fetch_content=must_not_fetch).submit(self.feed,{},URL.replace('magnet:','MAGNET:')),('qb-main',HASH))
        self.assertTrue(self.qb.added[0]['urls'].startswith('magnet:'))

    def test_new_qb_response_is_accepted_only_after_task_is_confirmed(self):
        self.qb.response = {'success_count':1,'pending_count':0,'added_torrent_ids':[HASH]}
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('qb-main', HASH))

    def test_accepted_but_unconfirmed_task_has_uncertain_outcome(self):
        self.qb.appear = False
        with self.assertRaises(RuntimeError):
            self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(len(self.qb.added), 1)

    def test_existing_matching_torrent_is_not_added_or_changed(self):
        self.qb.rows = [{'hash':HASH,'save_path':'/mapped/downloads/tv',
                         'category':'shows','tags':'rss,tv','auto_tmm':False}]
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('qb-main', HASH))
        self.assertEqual(self.qb.added, [])

    def test_existing_torrent_with_other_path_is_not_modified(self):
        self.qb.rows = [{'hash':HASH,'save_path':'/other','category':'shows','tags':'rss,tv'}]
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('qb-main', HASH))
        self.assertEqual(self.qb.rows[0]['save_path'], '/other')
        self.assertEqual(self.qb.added, [])

    def test_missing_downloader_is_rejected_before_submission(self):
        self.feed['downloader'] = 'not-configured'
        with self.assertRaises(self.module.SubmissionRejected):
            self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(self.qb.added, [])

    def test_http_enclosure_is_fetched_as_bytes_before_submitting(self):
        fetched=[]
        def request(url, proxy):
            fetched.append((url,proxy))
            return b'test torrent bytes'
        adapter=self.adapter(fetch_content=request, hash_content=lambda content:HASH)
        self.assertEqual(adapter.submit(self.feed, {}, 'https://site.invalid/download?passkey=secret'),('qb-main',HASH))
        self.assertEqual(self.qb.added[0]['torrent_files'], b'test torrent bytes')
        self.assertIsNone(self.qb.added[0]['urls'])
        self.assertEqual(len(fetched),1)

    def test_fetch_failure_does_not_mark_result_uncertain_or_call_downloader(self):
        def fail(url,proxy):
            raise OSError('private url must not escape')
        with self.assertRaises(self.module.SubmissionRejected) as caught:
            self.adapter(fetch_content=fail).submit(self.feed,{},'https://site.invalid/download?secret')
        self.assertNotIn('secret',str(caught.exception))
        self.assertEqual(self.qb.added, [])

    def test_transmission_receives_its_selected_instance_and_path(self):
        calls=[]
        def download(**kwargs):
            calls.append(kwargs)
            return ('tr-main',HASH,None,'ok')
        self.service.name='tr-main'
        self.service.type='transmission'
        self.service.module.download=download
        self.helper.get_service=lambda name:self.service
        self.feed['downloader']='tr-main'
        self.assertEqual(self.adapter().submit(self.feed,{},URL),('tr-main',HASH))
        self.assertEqual(calls[0]['downloader'],'tr-main')
        self.assertEqual(calls[0]['download_dir'],Path('/downloads/tv'))
        self.assertEqual(calls[0]['label'],'rss,tv')

    def test_transmission_missing_hash_is_uncertain_not_retryable(self):
        self.service.type='transmission'
        self.service.module.download=lambda **kwargs:(None,None,None,'query timed out')
        with self.assertRaises(RuntimeError):
            self.adapter().submit(self.feed,{},URL)


if __name__=='__main__':
    unittest.main()
