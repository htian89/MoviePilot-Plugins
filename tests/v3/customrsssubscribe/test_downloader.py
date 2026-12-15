import asyncio
from contextlib import asynccontextmanager
import gzip
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
import zlib
from unittest.mock import patch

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
        self.new_task_fields = {}

    def torrents_delete_tags(self, *, tags):
        for row in self.rows:
            row['tags'] = ','.join(t for t in row.get('tags', '').split(',') if t != tags)

    def torrents_info(self, **kwargs):
        return list(self.rows)

    def _request(self, http_method, api_namespace, api_method, *, data, files, requests_args):
        assert (http_method, api_namespace, api_method) == ('post', 'torrents', 'add')
        self.added.append((data, files))
        if isinstance(self.response, Exception):
            raise self.response
        if self.appear:
            self.rows = [{'hash': HASH, 'save_path': data.get('savepath', '/qb/default'),
                          'category': data['category'], 'tags': data['tags'],
                          'added_on': 123, 'auto_tmm': data.get('autoTMM') == 'true', **self.new_task_fields}]
        result = self.response if isinstance(self.response, str) else json.dumps(self.response)
        return types.SimpleNamespace(text=result)


class Transmission:
    def __init__(self):
        self.rows = []
        self.added = []
        self.changed = []
        self.ignore_labels_on_add = False
        self.new_task_fields = {}
        self.response = {'result': 'success', 'arguments': {
            'torrent-added': {'id': 42, 'hashString': HASH.upper(), 'name': 'title'}}}

    def get_torrents(self, *, ids, arguments):
        assert ids == HASH
        result = []
        for source in self.rows:
            row = types.SimpleNamespace(**vars(source))
            row.fields = {k: v for k, v in getattr(source, 'fields', {}).items() if k in arguments}
            result.append(row)
        return result

    def _http_query(self, query):
        assert query['method'] == 'torrent-add'
        args = query['arguments']
        self.added.append(args)
        if isinstance(self.response, Exception):
            raise self.response
        if not self.rows:
            self.rows = [types.SimpleNamespace(
                id=42, hash_string=HASH, fields={'addedDate': 234, **self.new_task_fields},
                download_dir=args.get('download-dir', '/tr/default'),
                labels=[] if self.ignore_labels_on_add else args.get('labels', []))]
        return json.dumps(self.response)

    def change_torrent(self, *, ids, labels):
        assert ids == 42
        self.rows[0].labels = labels
        self.changed.append(labels)


class FavoriteStreamTests(unittest.TestCase):
    def setUp(self):
        self.module = load_downloader()
        self.responses = []
        self.requests = []
        self.open_clients = 0
        self.closed_streams = 0
        self.site = types.SimpleNamespace(url='https://rss.example', cookie='sid=fixture', ua='fixture browser')
        self.favorite = {'url': 'https://rss.example/a', 'feed_url': 'https://rss.example/feed',
                         'proxy': True, 'torrent_hash': HASH}
        case = self

        class Network:
            @staticmethod
            @asynccontextmanager
            async def create_sdk_client(**options):
                case.open_clients += 1
                try:
                    yield options
                finally:
                    case.open_clients -= 1

            def __init__(self, *, client, **options):
                self.client = client
                self.options = options

            def update_headers(self, headers):
                self.options.setdefault('headers', {}).update(headers)

            @asynccontextmanager
            async def get_stream(self, url, *, follow_redirects, raise_exception):
                case.requests.append((url, self.client, self.options, follow_redirects))
                response = case.responses.pop(0)
                try:
                    yield response
                finally:
                    case.closed_streams += 1

        self.enterContext(patch.dict(sys.modules, {
            'app.db.oper.site': types.SimpleNamespace(SiteOper=lambda: types.SimpleNamespace(
                get_by_domain=lambda domain: self.site, list=lambda: [self.site])),
            'app.domain.site': types.SimpleNamespace(is_valid_http_header_value=str.isprintable),
            'app.sdk.config': types.SimpleNamespace(settings=types.SimpleNamespace(
                PROXY={'http': 'http://proxy.example', 'https': 'http://proxy.example'})),
            'app.sdk.network': types.SimpleNamespace(AsyncRequestUtils=Network),
        }))

    def response(self, chunks=(), *, status=200, headers=None, delay=0):
        response = types.SimpleNamespace(status_code=status, headers=headers or {}, reads=0)

        async def aiter_raw(chunk_size):
            for chunk in chunks:
                if delay:
                    await asyncio.sleep(delay)
                response.reads += 1
                yield chunk

        response.aiter_raw = aiter_raw
        self.responses.append(response)
        return response

    def fetch(self):
        return self.module.DownloaderAdapter(None, hash_content=lambda content: HASH).favorite_metainfo(self.favorite)

    def test_site_ua_favorite_only_sends_credentials_before_cross_origin_redirect(self):
        self.favorite['use_site_ua'] = True
        self.response(status=302, headers={'Location': 'https://cdn.example/file'})
        self.response([b'torrent'])
        self.assertEqual(self.fetch(), b'torrent')
        self.assertEqual([r[1]['timeout'] for r in self.requests], [60, 60])
        self.assertEqual([r[2].get('cookies') for r in self.requests], ['sid=fixture', None])
        self.assertEqual([r[2].get('ua') for r in self.requests], ['fixture browser', None])

    def test_redirects_keep_credentials_only_on_initial_same_origin_chain(self):
        self.response(status=302, headers={'Location': '/b'})
        self.response(status=307, headers={'Location': 'https://cdn.example/c'})
        self.response(status=303, headers={'Location': 'https://rss.example/back'})
        self.response([b'torr', b'ent'])
        self.assertEqual(self.fetch(), b'torrent')
        self.assertEqual([r[0] for r in self.requests], ['https://rss.example/a', 'https://rss.example/b',
                                                        'https://cdn.example/c', 'https://rss.example/back'])
        self.assertEqual([r[2].get('cookies') for r in self.requests], ['sid=fixture', 'sid=fixture', None, None])
        self.assertEqual([r[2].get('ua') for r in self.requests], ['fixture browser', 'fixture browser', None, None])
        self.assertTrue(all(not r[3] for r in self.requests))
        self.assertTrue(all(r[2]['headers'].get('Accept-Encoding') == 'identity' for r in self.requests))
        self.assertTrue(all(r[1]['proxy'] == 'http://proxy.example' and r[1]['timeout'] == 30
                            for r in self.requests))
        self.assertEqual((self.closed_streams, self.open_clients), (4, 0))

    def test_rejects_declared_or_streamed_oversize_without_reading_the_rest(self):
        limit = 20 * 1024 * 1024
        chunk = b'x' * 65536
        advertised = self.response([chunk], headers={'Content-Length': str(limit + 1)})
        streamed = self.response([chunk] * (limit // len(chunk)) + [b'x', b'unread'])
        self.assertIsNone(self.fetch())
        self.assertIsNone(self.fetch())
        self.assertEqual(advertised.reads, 0)
        self.assertEqual(streamed.reads, limit // len(chunk) + 1)
        self.assertEqual((self.closed_streams, self.open_clients), (2, 0))

    def test_total_deadline_cancels_a_continuously_active_stream_and_releases_connection(self):
        with patch.object(self.module, '_FAVORITE_FETCH_TIMEOUT', 0.05, create=True):
            slow = self.response([b'x'] * 100, delay=0.005)
            self.assertIsNone(self.fetch())
            self.assertGreater(slow.reads, 0)
            self.assertLess(slow.reads, 100)
        self.assertEqual((self.closed_streams, self.open_clients), (1, 0))
        self.response([b'next torrent'])
        self.assertEqual(self.fetch(), b'next torrent')

    def test_reads_verified_gzip_and_deflate_streams(self):
        for encoding, body in (('gzip', gzip.compress(b'tor') + gzip.compress(b'rent')),
                               ('deflate', zlib.compress(b'torrent')),
                               ('deflate', zlib.compress(b'torrent', wbits=-zlib.MAX_WBITS))):
            with self.subTest(encoding=encoding, body=body):
                self.response([body[:2], body[2:]], headers={'Content-Encoding': encoding})
                self.assertEqual(self.fetch(), b'torrent')

    def test_raw_deflate_flushes_final_bytes_buffered_by_the_decoder(self):
        plain = b'x' * 65537
        self.response([zlib.compress(plain, wbits=-zlib.MAX_WBITS)], headers={'Content-Encoding': 'deflate'})
        self.assertEqual(self.fetch(), plain)

    def test_rejects_compressed_expansion_before_fetching_more_bytes(self):
        plain = b'x' * (20 * 1024 * 1024 + 1)
        for encoding, body in [('gzip', gzip.compress(plain)), ('deflate', zlib.compress(plain))]:
            with self.subTest(encoding=encoding):
                response = self.response([body, b'unread'], headers={'Content-Encoding': encoding})
                self.assertIsNone(self.fetch())
                self.assertEqual(response.reads, 1)
                self.assertEqual(self.open_clients, 0)

    def test_truncated_compressed_file_is_not_cached(self):
        self.response([gzip.compress(b'torrent')[:-4]], headers={'Content-Encoding': 'gzip'})
        self.assertIsNone(self.fetch())
        self.assertEqual(self.closed_streams, 1)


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

    def test_qb_pauses_only_when_payload_is_strictly_over_the_threshold(self):
        from torrentool.bencode import Bencode

        # A v2 tree and its v1 compatibility list describe the same files.
        v1_files = [{'path': ['a'], 'length': 1073741823},
                    {'path': ['.pad', '7'], 'attr': 'p', 'length': 7},
                    {'path': ['b'], 'length': 1}]
        tree = {'a': {'': {'length': 1073741823}}, 'dir': {'b': {'': {'length': 1}}}}
        for info, paused in [
            ({'length': 1073741825}, True),
            ({'length': 1073741824}, False),
            ({'files': v1_files}, False),
            ({'files': [*v1_files, {'path': ['c'], 'length': 1}]}, True),
            ({'meta version': 2, 'file tree': tree}, False),
            ({'meta version': 2, 'file tree': {**tree, 'c': {'': {'length': 1}}}}, True),
            ({'meta version': 2, 'file tree': tree, 'files': v1_files}, False),
            ({'length': 0}, False),
        ]:
            with self.subTest(info=info):
                self.qb.rows.clear()
                content = Bencode.encode({'info': info})
                adapter = self.adapter(fetch_content=lambda *_: content, hash_content=lambda _: HASH)
                # A contradictory RSS size must not override the fetched file table.
                item = {'size': 1 if paused else 1073741825}
                task = adapter.submit(dict(self.feed, pause_over_gib=1), item, 'https://example.test/file')
                data = self.qb.added[-1][0]
                self.assertEqual((data['paused'], data['stopped']), ('true', 'true') if paused else ('false', 'false'))
                if paused:
                    self.assertIn('暂停', task.pause_reason)
                    self.assertFalse(task.size_check_pending)
                    self.assertFalse(task.cleanup_verified)
                else:
                    self.assertEqual(task, ('qb-main', HASH))

    def test_magnet_length_then_rss_size_decides_transmission_add(self):
        client = self.transmission()
        for query, rss_size, paused in [
            ('&xl=536870913', 1, True),
            ('&xl=536870912', 1073741824, False),
            ('', '536870913', True),
            ('&xl=invalid', 536870913, True),
            ('&xl=1&xl=2', 536870913, True),
        ]:
            with self.subTest(query=query, rss_size=rss_size):
                client.rows.clear()
                task = self.adapter().submit(dict(self.feed, pause_over_gib=0.5), {'size': rss_size}, URL + query)
                self.assertIs(client.added[-1]['paused'], paused)
                if paused:
                    self.assertIn('暂停', task.pause_reason)
                    self.assertFalse(task.size_check_pending)
                else:
                    self.assertEqual(task, ('tr-main', HASH))

    def test_unknown_size_starts_with_receipt_for_a_deferred_check(self):
        self.service.config.config = {'host': 'http://127.0.0.1', 'port': 12345}
        for content in (URL + '&xl=-1', b'd4:infod5:filesld6:lengthi1eedeeee', b'not a torrent'):
            with self.subTest(content=content), patch.object(self.module.time, 'sleep'):
                self.qb.rows.clear()
                url = content if isinstance(content, str) else 'https://example.test/file'
                adapter = self.adapter(fetch_content=lambda *_: content, hash_content=lambda _: HASH)
                task = adapter.submit(dict(self.feed, pause_over_gib=1), {'size': '0'}, url)
                self.assertEqual(self.qb.added[-1][0]['stopped'], 'false')
                self.assertIsInstance(task, self.module.CreatedTask)
                self.assertTrue(task.size_check_pending)
                self.assertEqual(task.pause_reason, '')
                self.assertEqual(task.added_at, 123)
                self.assertTrue(task.service_key)
                self.assertFalse(task.cleanup_verified)

    def test_receipt_records_verified_payload_size_within_sqlite_range(self):
        from torrentool.bencode import Bencode

        for length, stored_size in ((1073741824, 1073741824), (1073741825, 1073741825),
                                    (2**63, None)):
            with self.subTest(length=length), patch.object(self.module.time, 'sleep'):
                self.qb.rows.clear()
                # Include multiple files so each individual length fits a signed 64-bit integer.
                info = {'files': [{'length': length // 2}, {'length': length - length // 2}]}
                content = Bencode.encode({'info': info})
                adapter = self.adapter(fetch_content=lambda *_: content, hash_content=lambda _: HASH)
                task = adapter.submit(dict(self.feed, pause_over_gib=1), {'size': 1},
                                      'https://example.test/file', capture_receipt=True)
                self.assertEqual(task.payload_size, stored_size)
                self.assertEqual(bool(task.pause_reason), length > 1073741824)

    def test_unverified_rss_below_limit_starts_and_checks_actual_size_once(self):
        # enclosure.length may describe the metainfo file returned by the URL.
        for content in (URL, b'd4:infod4:name7:Exampleee'):
            with self.subTest(content=content), patch.object(self.module.time, 'sleep'):
                self.qb.rows.clear()
                url = content if isinstance(content, str) else 'https://example.test/file'
                adapter = self.adapter(fetch_content=lambda *_: content, hash_content=lambda _: HASH)
                task = adapter.submit(dict(self.feed, pause_over_gib=1), {'size': 4096}, url, capture_receipt=True)
                self.assertTrue(task.size_check_pending)
                self.assertEqual(self.qb.added[-1][0]['stopped'], 'false')

    def test_favorite_replay_and_disabled_threshold_always_start_normally(self):
        for threshold, expected in ((1, HASH), (0, None)):
            with self.subTest(threshold=threshold):
                self.qb.rows.clear()
                task = self.adapter().submit(dict(self.feed, pause_over_gib=threshold),
                                             {'size': 2147483648}, URL, expected_hash=expected)
                self.assertEqual(self.qb.added[-1][0]['stopped'], 'false')
                self.assertEqual(task, ('qb-main', HASH))

    def test_bookmarks_cache_original_tracker_metadata_and_keep_magnets(self):
        from unittest.mock import Mock
        self.qb.torrents_export = Mock(return_value=b'same info, other tracker')
        source = {'torrent_hash': HASH, 'downloader': 'qb-main', 'url': 'https://example.test/seed',
                  'feed_url':'https://example.test', 'proxy':False}
        fetch = Mock(return_value=b'original tracker')
        provider = self.adapter(fetch_content=fetch, hash_content=lambda b: HASH)
        self.assertEqual(provider.favorite_metainfo(source), b'original tracker')
        fetch.side_effect = OSError()
        self.assertIsNone(provider.favorite_metainfo(source))
        self.assertIsNone(provider.favorite_metainfo(dict(source, url=URL)))
        self.qb.torrents_export.assert_not_called()

    def test_favorite_replay_validates_cached_bytes_and_avoids_fetch_for_existing_task(self):
        from unittest.mock import Mock
        fetch = Mock(side_effect=AssertionError('unexpected network access'))
        provider = self.adapter(fetch_content=fetch, hash_content=lambda content: HASH if content == b'right' else 'b'*40)
        with self.assertRaises(self.module.SubmissionRejected):
            provider.submit(self.feed, {}, 'https://example.test/x', expected_hash=HASH, metainfo=b'wrong')
        self.assertFalse(self.qb.added)
        verified = []
        result = provider.submit(self.feed, {}, 'https://example.test/x', expected_hash=HASH,
                                 metainfo=b'right', claim_hash=verified.append)
        self.assertEqual(result, ('qb-main', HASH))
        result = provider.submit(self.feed, {}, 'https://example.test/x', expected_hash=HASH, claim_hash=verified.append)
        self.assertIsInstance(result,self.module.ExistingTask)
        self.assertEqual(verified, [HASH,HASH])
        self.assertEqual(len(self.qb.added),1)
        fetch.assert_not_called()

    def test_expiry_receipt_only_for_new_tasks_on_opted_in_feed(self):
        feed = dict(self.feed, auto_remove_hours=24)
        for kind, expected_time in [('qbittorrent', 123), ('transmission', 234)]:
            self.service.type = kind
            self.service.instance.trc = Transmission()
            result = self.adapter().submit(feed, {}, URL)
            self.assertEqual(result.added_at, expected_time)
            if kind == 'qbittorrent':
                self.assertEqual(self.qb.rows[0]['tags'], feed['tags'])
            else:
                self.assertEqual(result.client_type, 'transmission')
            self.assertIsInstance(self.adapter().submit(feed, {}, URL), self.module.ExistingTask)

    def test_manual_receipt_identifies_new_task_and_skips_verification_for_duplicate(self):
        self.service.config.config = {'host': 'http://127.0.0.1', 'port': 12345}
        for kind, birth in [('qbittorrent', 123), ('transmission', 234)]:
            with self.subTest(kind=kind):
                self.service.type = kind
                self.service.instance.trc = Transmission()
                with patch.object(self.module.time, 'sleep'):
                    receipt = self.adapter().submit(self.feed, {}, URL, capture_receipt=True)
                with patch.object(self.module.time, 'sleep', side_effect=AssertionError('unexpected duplicate wait')):
                    duplicate = self.adapter().submit(self.feed, {}, URL, capture_receipt=True)
                self.assertIsInstance(receipt, self.module.CreatedTask)
                self.assertEqual((receipt.downloader, receipt.torrent_hash, receipt.added_at, receipt.client_type),
                                 ('qb-main', HASH, birth, kind))
                self.assertTrue(receipt.service_key)
                self.assertFalse(receipt.cleanup_verified)
                self.assertIsInstance(duplicate, self.module.ExistingTask)

    def test_new_and_favorite_receipts_capture_the_display_name_on_existing_reads(self):
        for kind in ('qbittorrent', 'transmission'):
            self.service.type = kind
            client = self.qb if kind == 'qbittorrent' else Transmission()
            self.service.instance.trc = client
            lookup = 'torrents_info' if kind == 'qbittorrent' else 'get_torrents'
            client.new_task_fields = {'name': '  独立任务名 S01  '}
            for expected_hash in (None, HASH):
                with self.subTest(kind=kind, favorite=bool(expected_hash)):
                    client.rows.clear()
                    with patch.object(self.module.time, 'sleep'), patch.object(
                            client, lookup, wraps=getattr(client, lookup)) as reads:
                        receipt = self.adapter().submit(self.feed, {'title': 'RSS title'}, URL,
                                                        expected_hash=expected_hash, capture_receipt=True)
                    self.assertEqual(receipt.task_name, '独立任务名 S01')
                    self.assertEqual(reads.call_count, 4 if expected_hash else 3)

    def test_unsafe_or_missing_downloader_names_never_fall_back_to_rss_title(self):
        for kind in ('qbittorrent', 'transmission'):
            self.service.type = kind
            client = self.qb if kind == 'qbittorrent' else Transmission()
            self.service.instance.trc = client
            if kind == 'transmission':
                client.response['arguments']['torrent-added']['name'] = URL
            for fields in ({}, {'name': URL}):
                with self.subTest(kind=kind, fields=fields), patch.object(self.module.time, 'sleep'):
                    client.rows.clear()
                    client.new_task_fields = fields
                    receipt = self.adapter().submit(self.feed, {'title': 'RSS title'}, URL, capture_receipt=True)
                    self.assertEqual(receipt.task_name, '')

    def test_transmission_uses_torrent_added_name_when_lookup_omits_it(self):
        client = self.transmission()
        client.response['arguments']['torrent-added']['name'] = 'Added torrent'
        with patch.object(self.module.time, 'sleep'):
            receipt = self.adapter().submit(self.feed, {'title': 'RSS title'}, URL, capture_receipt=True)
        self.assertEqual(receipt.task_name, 'Added torrent')

    def test_verified_row_can_supply_a_name_after_magnet_metadata_arrives(self):
        for kind in ('qbittorrent', 'transmission'):
            self.service.type = kind
            tr = self.service.instance.trc = Transmission()

            def metadata_ready(_):
                fields = self.qb.rows[0] if kind == 'qbittorrent' else tr.rows[0].fields
                fields['name'] = 'Late metadata'

            with self.subTest(kind=kind), patch.object(self.module.time, 'sleep', side_effect=metadata_ready):
                receipt = self.adapter().submit(self.feed, {'title': 'RSS title'}, URL, capture_receipt=True)
                self.assertEqual(receipt.task_name, 'Late metadata')

    def test_modern_qb_manual_receipt_keeps_service_without_borrowing_an_unmarked_birth(self):
        self.service.config.config = {'host': 'http://127.0.0.1', 'port': 12345}
        self.qb.response = {'success_count': 1, 'added_torrent_ids': [HASH]}
        original = self.qb._request

        def unmarked(*args, **kwargs):
            response = original(*args, **kwargs)
            self.qb.rows[0]['tags'] = self.feed['tags']
            return response

        self.qb._request = unmarked
        with patch.object(self.module.time, 'sleep', side_effect=AssertionError('no birth to verify')):
            receipt = self.adapter().submit(self.feed, {}, URL, capture_receipt=True)
        self.assertIsInstance(receipt, self.module.CreatedTask)
        self.assertIsNone(receipt.added_at)
        self.assertEqual(receipt.client_type, 'qbittorrent')
        self.assertTrue(receipt.service_key)
        self.assertFalse(receipt.cleanup_verified)

    def test_racing_legacy_qb_add_without_our_marker_reuses_task_with_or_without_cleanup(self):
        original = self.qb._request
        def race(*args, **kwargs):
            response = original(*args, **kwargs)
            self.qb.rows[0]['tags'] = self.feed['tags']
            return response
        self.qb._request = race
        for hours in (0, 1):
            with self.subTest(auto_remove_hours=hours):
                self.qb.rows.clear()
                result = self.adapter().submit(dict(self.feed, auto_remove_hours=hours, pause_over_gib=1),
                                               {'size': 2147483648}, URL)
                self.assertIsInstance(result, self.module.ExistingTask)

    def test_matching_qb_receipt_proves_creation_even_if_the_marker_is_missing(self):
        self.qb.response = {'success_count': 1, 'pending_count': 0, 'added_torrent_ids': [HASH]}
        original = self.qb._request
        def add(*args, **kwargs):
            response = original(*args, **kwargs)
            self.qb.rows[0]['tags'] = self.feed['tags']
            return response
        self.qb._request = add
        result = self.adapter().submit(dict(self.feed, auto_remove_hours=1), {}, URL)
        self.assertEqual(result, ('qb-main', HASH))
        self.assertNotIsInstance(result, self.module.ExistingTask)

    def test_same_second_replacement_during_receipt_verification_is_not_tracked(self):
        for kind in ('qbittorrent', 'transmission'):
            self.service.type = kind
            tr = self.service.instance.trc = Transmission()
            def replace(_):
                if kind == 'qbittorrent':
                    self.qb.rows[0]['tags'] = self.feed['tags']
                else:
                    tr.rows[0].id += 1
            with patch.object(self.module.time, 'sleep', side_effect=replace):
                result = self.adapter().submit(dict(self.feed, auto_remove_hours=24), {}, URL)
            self.assertEqual(result, ('qb-main', HASH))

    def test_manual_receipt_rechecks_birth_even_without_automatic_cleanup(self):
        for kind, birth in [('qbittorrent', 123), ('transmission', 234)]:
            for hours, replaced in ((0, True), (24, False), (24, True)):
                with self.subTest(kind=kind, hours=hours, replaced=replaced):
                    feed = dict(self.feed, auto_remove_hours=hours)
                    self.service.type = kind
                    self.qb.rows.clear()
                    tr = self.service.instance.trc = Transmission()

                    def after_tick(delay):
                        self.assertGreater(delay, 1)
                        if replaced and kind == 'qbittorrent':
                            self.qb.rows[0]['tags'] = feed['tags']
                        elif replaced:
                            tr.rows[0].id += 1

                    with patch.object(self.module.time, 'sleep', side_effect=after_tick):
                        receipt = self.adapter().submit(feed, {}, URL, capture_receipt=True)
                    self.assertIsInstance(receipt, self.module.CreatedTask)
                    self.assertEqual(receipt.added_at, None if replaced else birth)
                    self.assertIs(receipt.cleanup_verified, bool(hours and not replaced))

    def test_config_edits_during_submission_do_not_redirect_or_promote_the_receipt(self):
        self.service.config.config = {'host': 'http://127.0.0.1', 'port': 12345}
        original_key = self.module.downloader_service_key(self.service)

        def edit_config(_):
            self.service.config.config['port'] = 54321
            self.feed['auto_remove_hours'] = 1

        with patch.object(self.module.time, 'sleep', side_effect=edit_config):
            receipt = self.adapter().submit(self.feed, {}, URL, capture_receipt=True)
        self.assertEqual(receipt.added_at, 123)
        self.assertFalse(receipt.cleanup_verified)
        self.assertEqual(receipt.service_key, original_key)

    def test_qb_sets_category_tags_path_without_auto_management(self):
        with patch.object(self.module.time, 'sleep', side_effect=AssertionError('unexpected cleanup verification')):
            result = self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(result, ('qb-main', HASH))
        self.assertNotIsInstance(result, self.module.ExistingTask)
        args, _ = self.qb.added[0]
        self.assertEqual(args['savepath'], '/mapped/downloads/tv')
        self.assertEqual(args['category'], 'shows')
        self.assertEqual(self.qb.rows[0]['tags'], 'rss,tv')
        self.assertEqual(args['autoTMM'], 'false')

    def test_qb_blank_path_uses_category_rules_or_client_defaults(self):
        for category in ('series', ''):
            with self.subTest(category=category):
                self.qb.rows.clear()
                feed = dict(self.feed, save_path='', category=category)
                with patch.object(self.service.module, 'normalize_path') as normalize:
                    self.assertEqual(self.adapter().submit(feed, {}, URL), ('qb-main', HASH))
                    normalize.assert_not_called()
                params, _ = self.qb.added[-1]
                self.assertNotIn('savepath', params)
                self.assertEqual(params.get('autoTMM'), 'true' if category else None)
                self.assertEqual(params['category'], category)

    def test_qb_default_tags_respect_explicit_empty_selection(self):
        for config, wanted in (({}, 'MOVIEPILOT,RSS'), ({'tags': None}, 'MOVIEPILOT,RSS'), ({'tags': ''}, '')):
            with self.subTest(config=config):
                feed = {key: value for key, value in self.feed.items() if key != 'tags'}
                self.qb.rows.clear()
                self.assertEqual(self.adapter().submit({**feed, **config}, {}, URL), ('qb-main', HASH))
                self.assertEqual(self.qb.rows[0]['tags'], wanted)

    def test_qb_category_auto_management_must_take_effect(self):
        add = self.qb._request
        def manual_task(*args, **kwargs):
            result = add(*args, **kwargs)
            self.qb.rows[0]['auto_tmm'] = False
            return result
        self.qb._request = manual_task
        with self.assertRaises(RuntimeError):
            self.adapter().submit(dict(self.feed, save_path=''), {}, URL)
        self.assertEqual(len(self.qb.added), 1)

    def test_transmission_blank_path_delegates_to_session_default(self):
        client = self.transmission()
        self.feed['save_path'] = ''
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('tr-main', HASH))
        self.assertNotIn('download-dir', client.added[0])
        self.assertEqual(client.rows[0].download_dir, '/tr/default')
        self.assertEqual(client.rows[0].labels, ['rss', 'tv', 'shows'])

    def test_uppercase_magnet_scheme_is_not_fetched_as_http(self):
        def must_not_fetch(url,proxy):
            raise AssertionError('magnet must not use HTTP')
        self.assertEqual(self.adapter(fetch_content=must_not_fetch).submit(self.feed,{},URL.replace('magnet:','MAGNET:')),('qb-main',HASH))
        self.assertTrue(self.qb.added[0][1]['urls'][1].startswith('magnet:'))

    def test_new_qb_response_is_accepted_only_after_task_is_confirmed(self):
        self.qb.response = {'success_count':1,'pending_count':0,'added_torrent_ids':[HASH]}
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('qb-main', HASH))

    def test_accepted_but_unconfirmed_task_has_uncertain_outcome(self):
        self.qb.appear = False
        with self.assertRaises(RuntimeError):
            self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(len(self.qb.added), 1)

    def test_qb_racing_http_conflict_uses_existing_task_without_changing_it(self):
        class Conflict(Exception):
            response = types.SimpleNamespace(status_code=409)
        def racing_add(*args, **kwargs):
            self.qb.rows = [{'hash': HASH, 'save_path': '/elsewhere', 'tags': 'manual', 'auto_tmm': True}]
            raise Conflict
        self.qb._request = racing_add
        result = self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(result, ('qb-main', HASH))
        self.assertIsInstance(result, self.module.ExistingTask)
        self.assertEqual(self.qb.rows[0]['tags'], 'manual')

    def test_qb_explicit_http_rejections_preserve_only_the_status(self):
        for code in (400, 401, 403, 404, 405, 413, 415):
            with self.subTest(code=code):
                error = OSError('private URL and session token')
                error.response = types.SimpleNamespace(status_code=code)
                self.qb.response = error
                self.qb.added.clear()
                with self.assertRaises(self.module.SubmissionRejected) as caught:
                    self.adapter().submit(self.feed, {}, URL)
                self.assertIn(f'HTTP {code}', caught.exception.public_message or '')
                self.assertNotIn('private', str(caught.exception))
                self.assertEqual(len(self.qb.added), 1)

    def test_qb_ambiguous_add_errors_are_sanitized_and_never_resent(self):
        for code in (None, 408, 500, 502, 504):
            with self.subTest(code=code):
                error = TimeoutError('private session token')
                if code is not None:
                    error.response = types.SimpleNamespace(status_code=code)
                self.qb.response = error
                self.qb.added.clear()
                with self.assertRaises(RuntimeError) as caught:
                    self.adapter().submit(self.feed, {}, URL)
                self.assertNotIn('private', str(caught.exception))
                self.assertEqual(len(self.qb.added), 1)

    def test_new_qb_task_must_confirm_manual_path_management(self):
        original_add = self.qb._request
        def add(*args, **kwargs):
            response = original_add(*args, **kwargs)
            del self.qb.rows[0]['auto_tmm']
            return response
        self.qb._request = add
        with self.assertRaises(RuntimeError):
            self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(len(self.qb.added), 1)

    def test_modern_qb_zero_additions_with_matching_task_is_reused(self):
        self.qb.response = {'success_count': 0, 'pending_count': 0, 'failure_count': 0,
                            'added_torrent_ids': []}
        result = self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(result, ('qb-main', HASH))
        self.assertIsInstance(result, self.module.ExistingTask)

    def test_modern_qb_mismatched_response_id_is_uncertain(self):
        self.qb.response = {'success_count': 1, 'pending_count': 0, 'added_torrent_ids': ['b' * 40]}
        with self.assertRaises(RuntimeError):
            self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(len(self.qb.added), 1)

    def test_qb_accepts_full_v2_add_identity_with_truncated_task_id(self):
        full_hash = HASH + 'b' * 24
        self.qb.response = {'success_count': 1, 'failure_count': 0, 'pending_count': 0,
                            'added_torrent_ids': [full_hash]}
        result = self.adapter().submit(self.feed, {}, 'magnet:?xt=urn:btmh:1220' + full_hash)
        self.assertEqual(result, ('qb-main', HASH))
        self.assertEqual(len(self.qb.added), 1)

    def test_existing_matching_torrent_is_not_added_or_changed(self):
        self.qb.rows = [{'hash':HASH,'save_path':'/mapped/downloads/tv',
                         'category':'shows','tags':'rss,tv','auto_tmm':False}]
        result = self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(result, ('qb-main', HASH))
        self.assertIsInstance(result, self.module.ExistingTask)
        self.assertEqual(self.qb.added, [])

    def test_existing_torrent_with_other_path_is_not_modified(self):
        self.qb.rows = [{'hash':HASH,'save_path':'/other','category':'shows','tags':'rss,tv'}]
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('qb-main', HASH))
        self.assertEqual(self.qb.rows[0]['save_path'], '/other')
        self.assertEqual(self.qb.added, [])

    def test_missing_downloader_is_rejected_before_submission(self):
        self.feed['downloader'] = 'not-configured'
        with self.assertRaises(self.module.SubmissionRejected) as caught:
            self.adapter().submit(self.feed, {}, URL)
        self.assertIn('未配置或未启用', caught.exception.public_message or '')
        self.assertEqual(self.qb.added, [])

    def _submit_enclosure(self, enclosure, *, feed_url, site_url, redirects=(), status=200, body=b'torrent bytes'):
        requests = []
        lookups = []
        expected_cookie, expected_ua = 'session=fixture', 'fixture browser'
        site = types.SimpleNamespace(url=site_url, cookie=expected_cookie, ua=expected_ua)
        class Sites:
            def list(self):
                lookups.append('list')
                return [types.SimpleNamespace(url='https://other.example', ua='other', cookie='other'), site]

            def get_by_domain(self, domain):
                lookups.append(domain)
                return site
        class HttpClient:
            def __init__(self, **options):
                self.options = options
            def get_res(self, url, *, allow_redirects=True, raise_exception=False):
                requests.append((url, self.options, allow_redirects))
                if len(requests) <= len(redirects):
                    return types.SimpleNamespace(status_code=302, headers={'Location': redirects[len(requests)-1]},
                                                 content=b'')
                return types.SimpleNamespace(status_code=status, headers={}, content=body)
        dependencies = {
            'app.db.oper.site': types.SimpleNamespace(SiteOper=Sites),
            'app.domain.site': types.SimpleNamespace(is_valid_http_header_value=str.isprintable),
            'app.sdk.config': types.SimpleNamespace(settings=types.SimpleNamespace(PROXY=None)),
            'app.sdk.network': types.SimpleNamespace(RequestUtils=HttpClient),
        }
        self.feed['url'] = feed_url
        with patch.dict(sys.modules, dependencies):
            self.assertEqual(self.adapter(hash_content=lambda _:HASH).submit(self.feed, {}, enclosure),
                             ('qb-main', HASH))
        return requests, lookups

    def test_site_ua_matches_url_without_domain_lookup_and_strips_credentials_on_redirect(self):
        self.feed['use_site_ua'] = True
        requests, lookups = self._submit_enclosure('https://rss.example/a', feed_url='https://rss.example/feed',
            site_url='https://RSS.example:443/site', redirects=('/b', 'https://rss.example:444/c'))
        self.assertEqual(lookups, ['list'])
        self.assertEqual([o.get('cookies') for _, o, _ in requests], ['session=fixture', 'session=fixture', None])
        self.assertEqual([o.get('ua') for _, o, _ in requests], ['fixture browser', 'fixture browser', None])
        self.assertTrue(all(o['timeout'] == 60 for _, o, _ in requests))
        self.assertTrue(requests[0][1]['verify'])

    def test_site_ua_does_not_send_credentials_for_unmatched_or_insecure_origin(self):
        self.feed['use_site_ua'] = True
        for url, site in [('https://rss.example/a', 'https://example/'),
                          ('http://rss.example/a', 'https://rss.example/'),
                          ('https://other.example/a', 'https://rss.example/')]:
            requests, _ = self._submit_enclosure(url, feed_url='https://rss.example/feed', site_url=site)
            self.assertFalse(requests[0][1].get('cookies'))
            self.assertFalse(requests[0][1].get('ua'))

    def test_enclosure_rejection_preserves_http_status_or_empty_body_reason(self):
        for status, body, expected in ((403, b'private message', 'HTTP 403'),
                                       (503, b'private response', 'HTTP 503'), (200, b'', '空')):
            with self.subTest(status=status), self.assertRaises(self.module.SubmissionRejected) as caught:
                self._submit_enclosure('https://cdn.invalid/file?key=private', feed_url='https://rss.invalid/feed',
                                       site_url='https://rss.invalid', status=status, body=body)
            self.assertIn(expected, caught.exception.public_message or '')
            self.assertNotIn('private', str(caught.exception))
            self.assertEqual(self.qb.added, [])

    def test_trusted_private_enclosure_uses_site_cookie_ua_and_tls_per_same_origin_hop(self):
        requests, lookups = self._submit_enclosure('https://rss.example:443/a', feed_url='https://rss.example/feed',
            site_url='https://RSS.example/site', redirects=('/download',))
        self.assertEqual(lookups, ['rss.example'])
        self.assertEqual([url for url, _, _ in requests], ['https://rss.example:443/a', 'https://rss.example:443/download'])
        for _, options, redirects_enabled in requests:
            self.assertEqual(options.get('cookies'), 'session=fixture')
            self.assertEqual(options.get('ua'), 'fixture browser')
            self.assertIs(options.get('verify'), True)
            self.assertFalse(redirects_enabled)

    def test_download_redirect_to_other_host_scheme_or_port_strips_site_credentials(self):
        for redirect in ('https://cdn.example/b', 'https://rss.example:8443/b', 'http://rss.example/b'):
            with self.subTest(redirect=redirect):
                requests, _ = self._submit_enclosure('https://rss.example/a', feed_url='https://rss.example/feed',
                    site_url='https://rss.example/', redirects=(redirect,))
                self.assertEqual(len(requests), 2)
                self.assertFalse(requests[0][2])
                self.assertEqual(requests[1][0], redirect)
                self.assertFalse(requests[1][1].get('cookies'))
                self.assertFalse(requests[1][1].get('ua'))

    def test_enclosure_requires_all_three_https_origins_to_match_before_using_site_secret(self):
        for enclosure, feed_url, site_url in (
            ('https://other.example/file', 'https://rss.example/feed', 'https://rss.example'),
            ('https://rss.example:8443/file', 'https://rss.example/feed', 'https://rss.example'),
            ('https://rss.example/file', 'https://rss.example/feed', 'https://rss.example:8443'),
            ('https://rss.example/file', 'https://rss.example/feed', 'http://rss.example'),
            ('https://rss.example/file', 'http://rss.example/feed', 'https://rss.example'),
            ('http://rss.example/file', 'http://rss.example/feed', 'http://rss.example'),
            ('https://any@rss.example/file', 'https://rss.example/feed', 'https://rss.example'),
        ):
            with self.subTest(enclosure=enclosure, feed_url=feed_url, site_url=site_url):
                requests, _ = self._submit_enclosure(enclosure, feed_url=feed_url, site_url=site_url)
                self.assertFalse(requests[0][1].get('cookies'))
                self.assertFalse(requests[0][1].get('ua'))

    def test_older_host_uses_existing_torrent_helper_for_http_enclosures(self):
        class TorrentHelper:
            @staticmethod
            def get_torrent_hash(content):
                return HASH if content == b'torrent bytes' else None
        older_host = {'app.domain.torrent': types.ModuleType('app.domain.torrent'),
                      'app.application.torrent.download': types.SimpleNamespace(TorrentHelper=TorrentHelper)}
        with patch.dict(sys.modules, older_host):
            adapter = self.adapter(fetch_content=lambda url, proxy: b'torrent bytes')
            self.assertEqual(adapter.submit(self.feed, {}, 'https://site.invalid/rss.torrent'), ('qb-main', HASH))
        self.assertEqual(self.qb.added[0][1]['torrents'][1], b'torrent bytes')

    def test_v2_magnet_claims_full_hash_and_recognizes_truncated_client_id(self):
        claimed = []
        self.qb.rows = [{'hash': HASH, 'save_path': '/elsewhere', 'tags': 'manual'}]
        result = self.adapter().submit(self.feed, {}, 'magnet:?xt=urn:btmh:1220' + 'a' * 64, claim_hash=claimed.append)
        self.assertEqual(result, ('qb-main', HASH))
        self.assertEqual(claimed, ['a' * 64])
        self.assertEqual(self.qb.added, [])

    def test_http_enclosure_is_fetched_as_bytes_before_submitting(self):
        fetched=[]
        def request(url, proxy):
            fetched.append((url,proxy))
            return b'test torrent bytes'
        adapter=self.adapter(fetch_content=request, hash_content=lambda content:HASH)
        self.assertEqual(adapter.submit(self.feed, {}, 'https://site.invalid/download?passkey=secret'),('qb-main',HASH))
        self.assertEqual(self.qb.added[0][1]['torrents'][1], b'test torrent bytes')
        self.assertNotIn('urls', self.qb.added[0][1])
        self.assertEqual(len(fetched),1)

    def test_fetch_failure_does_not_mark_result_uncertain_or_call_downloader(self):
        def fail(url,proxy):
            raise OSError('private url must not escape')
        with self.assertRaises(self.module.SubmissionRejected) as caught:
            self.adapter(fetch_content=fail).submit(self.feed,{},'https://site.invalid/download?secret')
        self.assertIn('获取种子', caught.exception.public_message or '')
        self.assertNotIn('secret',str(caught.exception))
        self.assertNotIn('private', str(caught.exception))
        self.assertEqual(self.qb.added, [])

    def test_mapping_and_invalid_metainfo_failures_have_distinct_safe_reasons(self):
        def fail(*args):
            raise ValueError('private URL or path')
        with patch.object(self.service.module, 'normalize_path', fail), self.assertRaises(self.module.SubmissionRejected) as mapping:
            self.adapter().submit(self.feed, {}, URL)
        with self.assertRaises(self.module.SubmissionRejected) as metainfo:
            self.adapter(fetch_content=lambda *args: b'private html', hash_content=fail).submit(
                self.feed, {}, 'https://site.invalid/download?private')
        self.assertIn('目录映射', mapping.exception.public_message or '')
        self.assertIn('种子哈希', metainfo.exception.public_message or '')
        self.assertNotIn('private', str(mapping.exception))
        self.assertNotIn('private', str(metainfo.exception))
        self.assertEqual(self.qb.added, [])

    def transmission(self):
        client = Transmission()
        service = types.SimpleNamespace(name='tr-main', type='transmission', instance=types.SimpleNamespace(trc=client),
            config=types.SimpleNamespace(enabled=True), module=self.service.module)
        self.feed['downloader'] = 'tr-main'
        self.helper.get_service = lambda name: service if name == 'tr-main' else self.service
        return client

    def test_transmission_applies_selected_path_and_deduplicated_category_labels(self):
        client = self.transmission()
        self.feed['tags'] = 'rss, tv, shows, rss'
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('tr-main', HASH))
        self.assertEqual(client.added, [{'filename': URL, 'download-dir': '/mapped/downloads/tv',
                                       'paused': False, 'labels': ['rss', 'tv', 'shows']}])
        self.assertEqual(client.changed, [])
        self.assertEqual(self.qb.added, [])

    def test_transmission_labels_are_applied_to_proven_new_task_on_older_rpc(self):
        client = self.transmission()
        client.ignore_labels_on_add = True
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('tr-main', HASH))
        self.assertEqual(client.changed, [['rss', 'tv', 'shows']])
        self.assertEqual(len(client.added), 1)

    def test_blank_transmission_tags_use_host_default_and_feed_category(self):
        client = self.transmission()
        self.feed['tags'] = ''
        for default, wanted in [('mp, shows', ['mp', 'shows']), (None, ['shows'])]:
            runtime = types.SimpleNamespace(get_runtime_setting=lambda name, default_value: default)
            with self.subTest(default=default), patch.dict(sys.modules, {'app.runtime.settings': runtime}):
                client.rows.clear()
                self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('tr-main', HASH))
                self.assertEqual(client.added[-1]['labels'], wanted)

    def test_existing_transmission_task_with_different_settings_is_untouched(self):
        client = self.transmission()
        client.rows = [types.SimpleNamespace(hash_string=HASH, download_dir='/other', labels=['old'])]
        self.assertEqual(self.adapter().submit(self.feed, {}, URL), ('tr-main', HASH))
        self.assertEqual(client.added, [])
        self.assertEqual(client.changed, [])

    def test_transmission_racing_duplicate_is_accepted_without_label_changes(self):
        client = self.transmission()
        client.response['arguments'] = {'torrent-duplicate': {'hashString': HASH, 'name': 'title', 'id': 42}}
        client.ignore_labels_on_add = True
        result = self.adapter().submit(dict(self.feed, pause_over_gib=1), {}, URL)
        self.assertEqual(result, ('tr-main', HASH))
        self.assertIsInstance(result, self.module.ExistingTask)
        self.assertEqual(client.changed, [])

    def test_transmission_ambiguous_add_result_is_not_retried(self):
        client = self.transmission()
        for result in (TimeoutError(), {}, {'result': '  '}, {'result': 'success', 'arguments': {}},
                       {'result': 'success', 'arguments': {'torrent-added': {'id': 42, 'hashString': 'b' * 40}}},
                       {'result': 'success', 'arguments': {'torrent-added': {'hashString': HASH}}}):
            with self.subTest(result=result):
                client.response = result
                client.added.clear()
                client.rows.clear()
                with self.assertRaises(RuntimeError):
                    self.adapter().submit(self.feed, {}, URL)
                self.assertEqual(len(client.added), 1)
                self.assertEqual(client.changed, [])

    def test_explicit_qb_and_transmission_body_rejections_have_a_public_reason(self):
        self.qb.appear = False
        for reply in ('Fails.', {'failure_count': 1, 'success_count': 0, 'pending_count': 0}):
            with self.subTest(reply=reply), patch.object(self.module.time, 'sleep'):
                self.qb.response = reply
                self.qb.added.clear()
                with self.assertRaises(self.module.SubmissionRejected) as caught:
                    self.adapter().submit(self.feed, {}, URL)
                self.assertIn('拒绝', caught.exception.public_message or '')
                self.assertEqual(len(self.qb.added), 1)
        tr = self.transmission()
        tr.response = {'result': 'invalid torrent: private URL', 'arguments': {}}
        with self.assertRaises(self.module.SubmissionRejected) as caught:
            self.adapter().submit(self.feed, {}, URL)
        self.assertIn('拒绝', caught.exception.public_message or '')
        self.assertNotIn('private', str(caught.exception))
        self.assertEqual(len(tr.added), 1)

    def test_failed_duplicate_check_does_not_hide_an_explicit_qb_rejection(self):
        self.qb.response = 'Fails.'
        self.qb.appear = False
        with patch.object(self.qb, 'torrents_info', side_effect=[[], TimeoutError('private endpoint')]):
            with self.assertRaises(self.module.SubmissionRejected) as caught:
                self.adapter().submit(self.feed, {}, URL)
        self.assertIn('拒绝', caught.exception.public_message or '')
        self.assertNotIn('private', str(caught.exception))
        self.assertEqual(len(self.qb.added), 1)

    def test_claim_receives_normalized_hash_before_add_and_propagates_conflict(self):
        class Conflict(Exception):
            pass
        claims = []
        conflict = Conflict()
        def claim(torrent_hash):
            claims.append(torrent_hash)
            raise conflict
        adapter = self.adapter(hash_content=lambda _: HASH.upper())
        with self.assertRaises(Conflict) as caught:
            adapter.submit(self.feed, {}, URL, claim_hash=claim)
        self.assertIs(caught.exception, conflict)
        self.assertEqual(claims, [HASH])
        self.assertEqual(self.qb.added, [])

    def test_invalid_identity_is_rejected_before_claim(self):
        claimed = []
        for bad_hash in ('garbage', 42, 'z' * 40):
            with self.subTest(bad_hash=bad_hash), self.assertRaises(self.module.SubmissionRejected):
                self.adapter(hash_content=lambda _: bad_hash).submit(self.feed, {}, URL, claim_hash=claimed.append)
        self.assertEqual(claimed, [])
        self.assertEqual(self.qb.added, [])

    def test_unrecognized_qb_reply_is_uncertain(self):
        self.qb.response = '<html>gateway error</html>'
        self.qb.appear = False
        with self.assertRaises(RuntimeError):
            self.adapter().submit(self.feed, {}, URL)
        self.assertEqual(len(self.qb.added), 1)


if __name__=='__main__':
    unittest.main()
