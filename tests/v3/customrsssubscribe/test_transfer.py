import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe/transfer.py'
ENGINE_SPEC = importlib.util.spec_from_file_location('rss_transfer_test.engine', MODULE.with_name('engine.py'))
ENGINE = importlib.util.module_from_spec(ENGINE_SPEC)
ENGINE_SPEC.loader.exec_module(ENGINE)


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(MODULE.exists(), 'transfer inspection is not implemented')
        spec = importlib.util.spec_from_file_location('rss_transfer_test.transfer', MODULE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.module = module
        self.qb, self.tr = Mock(), Mock()
        services = {
            'qb': SimpleNamespace(name='qb', type='qbittorrent', instance=SimpleNamespace(qbc=self.qb)),
            'tr': SimpleNamespace(name='tr', type='transmission', instance=SimpleNamespace(trc=self.tr)),
        }
        for name, service in services.items():
            service.config = SimpleNamespace(enabled=True, config={'host': name + '.test', 'password': 'secret'})
        self.enterContext(patch.dict(sys.modules, {'rss_transfer_test.engine': ENGINE}))
        self.client = module.TransferClient(SimpleNamespace(get_service=lambda name: services[name]))

    def size_receipt(self, name):
        service = self.client.services.get_service(name)
        return dict(added_at=123, client_type=service.type, service_key=ENGINE.downloader_service_key(service))

    def test_size_observation_reports_metadata_progress_and_paused_seeders(self):
        digest = 'e' * 40
        qb_row = dict(hash=digest, added_on=123, state='metaDL', total_size=0)
        tr_row = SimpleNamespace(hash_string=digest, status='downloading',
                                 fields={'addedDate': 123, 'totalSize': 0, 'metadataPercentComplete': 0})
        self.qb.torrents_info.return_value = [qb_row]
        self.tr.get_torrents.return_value = [tr_row]
        for name in ('qb', 'tr'):
            with self.subTest(name=name):
                receipt = self.size_receipt(name)
                self.assertEqual(self.client.size_observation(name, digest, **receipt), ('waiting', None))
        qb_row.update(state='stalledUP', total_size=501, size=319)
        tr_row.status = 'seeding'
        tr_row.fields.update(totalSize=501, metadataPercentComplete=1)
        for name in ('qb', 'tr'):
            self.assertEqual(self.client.size_observation(name, digest, **self.size_receipt(name)), ('active', 501))
        qb_row.update(state='stoppedUP')
        tr_row.status = 'stopped'
        for name in ('qb', 'tr'):
            self.assertEqual(self.client.size_observation(name, digest, **self.size_receipt(name)), ('paused', 501))
        self.assertNotIn('trackerStats', self.tr.get_torrents.call_args.kwargs['arguments'])

    def test_size_pause_refuses_replacements_and_only_authorizes_an_active_oversize_task(self):
        digest = 'a' * 64
        qb_row = dict(hash=digest[:40], infohash_v2=digest, added_on=123, state='stalledUP', total_size=501)
        receipt = self.size_receipt('qb')
        allowed = Mock(return_value=True)
        self.qb.torrents_info.return_value = [qb_row]
        self.qb._request.return_value = SimpleNamespace(status_code=200, text='Ok.')
        for version, verb in [('2.8.2', 'pause'), ('2.11.0', 'stop')]:
            self.qb.app_web_api_version.return_value = version
            self.assertEqual(self.client.pause_large('qb', digest, limit_bytes=500, **receipt, authorize=allowed), 'paused')
            self.qb._request.assert_called_with('post', 'torrents', verb, data={'hashes': digest[:40]},
                                                requests_args={'allow_redirects': False})
        self.assertEqual(allowed.call_count, 2)
        self.qb._request.reset_mock()
        disallowed = Mock(return_value=False)
        def pause(**overrides):
            evidence = dict(receipt, **overrides)
            return self.client.pause_large('qb', digest, limit_bytes=500, **evidence, authorize=disallowed)
        self.assertEqual(pause(), 'waiting')
        disallowed.assert_called_once()
        disallowed.reset_mock()
        for size in (500, 499):
            qb_row.update(total_size=size)
            self.assertEqual(pause(), 'not_needed')
        qb_row.update(state='pausedUP', total_size=501)
        self.assertEqual(pause(), 'already_paused')
        qb_row.update(state='metaDL', total_size=0)
        self.assertEqual(pause(), 'waiting')
        qb_row.update(state='stalledUP', total_size=501, added_on=124)
        self.assertEqual(pause(), 'changed')
        qb_row.update(added_on=123)
        self.assertEqual(pause(service_key='replaced'), 'changed')
        self.assertEqual(pause(client_type='transmission'), 'changed')
        qb_row.update(infohash_v2=digest[:40] + 'b' * 24)
        self.assertEqual(pause(), 'changed')
        self.qb.torrents_info.return_value = []
        self.assertEqual(pause(), 'missing')
        disallowed.assert_not_called()
        self.qb._request.assert_not_called()

    def test_size_pause_transmission_requires_fresh_size_identity_and_approved_intent(self):
        # The SDK accepts only a 40-character RPC selector even for a verified v2 task.
        digest = 'd' * 64
        fields = {'addedDate': 123, 'totalSize': 501, 'metadataPercentComplete': 1}
        row = SimpleNamespace(hash_string=digest, status='seeding', fields=fields)
        self.tr.get_torrents.return_value = [row]
        receipt = self.size_receipt('tr')
        self.assertEqual(self.client.size_observation('tr', digest, **receipt), ('active', 501))
        allowed = Mock(return_value=True)
        def pause():
            return self.client.pause_large('tr', digest, **receipt, limit_bytes=500, authorize=allowed)
        fields['totalSize'] = 500
        self.assertEqual(pause(), 'not_needed')
        fields['totalSize'] = 501
        fields['addedDate'] = 124
        self.assertEqual(pause(), 'changed')
        fields['addedDate'] = 123
        row.status = 'stopped'
        self.assertEqual(pause(), 'already_paused')
        self.tr.get_torrents.side_effect = TimeoutError('private endpoint')
        with self.assertRaises(RuntimeError):
            pause()
        allowed.assert_not_called()
        self.tr.stop_torrent.assert_not_called()
        self.tr.get_torrents.side_effect = None
        row.status = 'seeding'
        self.assertEqual(pause(), 'paused')
        self.tr.stop_torrent.assert_called_once_with(ids=digest[:40])
        allowed.assert_called_once()

    def test_history_name_uses_the_original_client_and_full_hash_without_removal_evidence(self):
        v2 = 'a' * 40 + 'b' * 24
        self.qb.torrents_info.return_value = [
            {'hash': v2[:40], 'infohash_v2': v2, 'name': '下载器已重命名'}]
        read_name = getattr(self.client, 'history_task_name', None)
        self.assertTrue(callable(read_name), 'missing read-only name lookup')
        self.assertEqual(read_name('qb', v2.upper()), {'status': 'present', 'name': '下载器已重命名'})
        self.qb.torrents_info.assert_called_once_with(torrent_hashes=[v2[:40]], requests_args={'timeout': 2})
        self.assertNotEqual(read_name('qb', v2[:40]).get('status'), 'present')
        self.qb.torrents_info.return_value[0]['infohash_v2'] = v2[:40] + 'c' * 24
        self.assertNotEqual(read_name('qb', v2).get('status'), 'present')
        # Transmission can reassign numeric IDs. The current row must match the complete hash.
        task = SimpleNamespace(id=1, hash_string=v2.upper(), fields={'name': '当前任务'})
        self.tr.get_torrents.return_value = [task]
        self.assertEqual(read_name('tr', v2), {'status': 'present', 'name': '当前任务'})
        self.assertEqual(self.tr.get_torrents.call_args.kwargs['ids'], [v2[:40]])
        task.hash_string = v2[:40] + 'f' * 24
        self.assertNotEqual(read_name('tr', v2)['status'], 'present')
        self.tr.remove_torrent.assert_not_called()
        self.qb._request.assert_not_called()

    def test_history_name_distinguishes_a_later_replacement_from_an_old_task(self):
        digest = 'b' * 40
        row = {'hash': digest, 'added_on': 121, 'name': '正在下载'}
        self.qb.torrents_info.return_value = [row]
        # This record has no creation receipt. The recorded submission still predates a replacement.
        saved = '1970-01-01T00:02:00.900000+00:00'
        read_name = self.client.history_task_name
        self.assertEqual(read_name('qb', digest, submitted_at=saved), {'status': 'missing'})
        for birth in (119, 120, None):
            row['added_on'] = birth
            self.assertEqual(read_name('qb', digest, submitted_at=saved), {'status': 'present', 'name': '正在下载'})
        # When a birth was recorded, only return a live name with matching evidence.
        for birth in (None, 0, False):
            row['added_on'] = birth
            self.assertEqual(read_name('qb', digest, added_at=120), {'status': 'unavailable'})

    def test_history_name_checks_available_identity_and_does_not_expose_private_text(self):
        read_name = getattr(self.client, 'history_task_name', None)
        self.assertTrue(callable(read_name), 'missing read-only name lookup')
        digest = 'e' * 40
        row = {'hash': digest, 'name': '电影', 'added_on': 123}
        self.qb.torrents_info.return_value = [row]
        self.assertEqual(read_name('qb', 'bad'), {'status': 'unavailable'})
        self.assertEqual(read_name('qb', digest, service_key='other-daemon'), {'status': 'unavailable'})
        self.assertEqual(read_name('qb', digest, client_type='transmission'), {'status': 'unavailable'})
        self.qb.torrents_info.assert_not_called()
        self.assertNotEqual(read_name('qb', digest, added_at=122)['status'], 'present')
        for unsafe in ('', ' ', None, 'magnet:?xt=private', 'movie https://tracker.test/path?passkey=secret'):
            row['name'] = unsafe
            self.assertEqual(read_name('qb', digest), {'status': 'unavailable'})
        self.qb.torrents_info.return_value = []
        self.assertEqual(read_name('qb', digest), {'status': 'missing'})
        self.qb.torrents_info.side_effect = OSError('https://private.test/?token=EXAMPLE')
        with self.assertRaises(RuntimeError) as error:
            read_name('qb', digest)
        self.assertNotIn('EXAMPLE', str(error.exception))

    def test_history_names_batch_verifies_each_receipt_and_requests_only_matching_endpoints(self):
        v2, old, moved, wrong_type = 'a' * 64, 'b' * 40, 'c' * 40, 'd' * 40
        receipt = self.size_receipt('qb')
        legacy = dict(added_at=None, submitted_at='1970-01-01T00:02:00+00:00')
        targets = [dict(id=1, task_generation=0, torrent_hash=v2.upper(), **receipt),
                   dict(id=2, task_generation=0, torrent_hash=old, **legacy),
                   dict(id=3, task_generation=1, torrent_hash=v2[:40], **receipt),
                   dict(id=4, task_generation=0, torrent_hash=v2, **dict(receipt, added_at=124)),
                   dict(id=5, task_generation=0, torrent_hash=moved, **dict(receipt, service_key='other-daemon')),
                   dict(id=6, task_generation=0, torrent_hash=wrong_type, **dict(receipt, client_type='transmission')),
                   dict(id=7, task_generation=0, torrent_hash=v2, **legacy)]
        self.qb.torrents_info.return_value = [
            dict(hash=v2[:40], infohash_v2=v2, added_on=123, name='当前任务'),
            dict(hash=old, added_on=120, name='旧任务')]
        names = self.client.history_task_names('qb', targets)
        self.assertEqual(names, {1: '当前任务', 2: '旧任务'})
        self.qb.torrents_info.assert_called_once_with(torrent_hashes=sorted([old, v2[:40]]),
                                                     requests_args={'timeout': 2})
        self.assertEqual(len(self.qb.mock_calls), 1)

    def test_history_names_isolates_ambiguous_invalid_unsafe_and_missing_candidates(self):
        good, duplicate, conflict, unsafe, missing, bad_row = [c * 40 for c in 'abcdef']
        targets = [dict(id=i, task_generation=0, torrent_hash=digest, added_at=123)
                   for i, digest in enumerate((good, duplicate, conflict, unsafe, missing, bad_row), 1)]
        targets.extend([dict(id=7, task_generation=0, torrent_hash=good),
                        dict(id=7, task_generation=1, torrent_hash=missing),
                        dict(id=8, task_generation=0, torrent_hash='all'), None])
        self.qb.torrents_info.return_value = [
            dict(hash=good, name='家庭 👨‍👩‍👧', added_on=123),
            dict(hash=duplicate, name='first', added_on=123),
            dict(hash=duplicate, name='second', added_on=123),
            dict(hash='1' * 40, infohash_v1=conflict, name='wrong identity', added_on=123),
            dict(hash=unsafe, name='movie https://tracker.test/path?passkey=secret', added_on=123),
            dict(hash=bad_row, infohash_v2=123, name='malformed', added_on=123), None]
        self.assertEqual(self.client.history_task_names('qb', targets), {1: '家庭 👨‍👩‍👧'})

    def test_transmission_history_names_requests_minimal_fields_and_propagates_connection_failure(self):
        v1, v2 = 'a' * 40, 'b' * 64
        targets = [dict(id=1, task_generation=0, torrent_hash=v1, added_at=123),
                   dict(id=2, task_generation=0, torrent_hash=v2, added_at=123)]
        self.tr.get_torrents.return_value = [
            SimpleNamespace(hash_string=v1, fields={'addedDate': 123, 'name': 'A'}),
            SimpleNamespace(hash_string=v2[:40], fields={'addedDate': 123, 'name': 'unverified'})]
        self.assertEqual(self.client.history_task_names('tr', targets), {1: 'A'})
        self.tr.get_torrents.assert_called_once_with(ids=[v1, v2[:40]], arguments=['hashString', 'name', 'addedDate'],
                                                    timeout=2)
        self.assertEqual(len(self.tr.mock_calls), 1)
        self.tr.get_torrents.side_effect = TimeoutError('private endpoint')
        with self.assertRaises(RuntimeError) as caught:
            self.client.history_task_names('tr', targets)
        self.assertNotIn('private', str(caught.exception))

    def test_history_names_ignores_malformed_reported_hashes_and_keeps_other_results(self):
        digest, other = 'a' * 40, 'b' * 40
        targets = [dict(id=1, task_generation=0, torrent_hash=digest),
                   dict(id=2, task_generation=0, torrent_hash=other)]
        # A 40-character "v2" declaration cannot establish a v1 identity.
        self.qb.torrents_info.return_value = [
            dict(hash=digest, infohash_v2=digest, name='invalid v2'),
            dict(hash=other, name='OK')]
        self.assertEqual(self.client.history_task_names('qb', targets), {2: 'OK'})

        class IncompleteTorrent:
            fields = {}

            @property
            def hash_string(self):
                return self.fields['hashString']

        self.tr.get_torrents.return_value = [IncompleteTorrent(),
                                            SimpleNamespace(hash_string=other, fields={'name': 'OK'})]
        self.assertEqual(self.client.history_task_names('tr', targets), {2: 'OK'})

    def test_preview_binds_the_preexisting_qb_task_the_admin_sees(self):
        digest = 'a' * 40
        evidence = dict(submitted_at='1970-01-01T00:10:00+00:00', started_at='1970-01-01T00:09:55+00:00')
        row = dict(hash=digest, added_on=123, name='家庭 👨‍👩‍👧', save_path='/seed/film')
        self.qb.torrents_info.return_value = [row]
        first = self.client.preview_history_task('qb', digest.upper(), **evidence)
        self.assertEqual({k: v for k, v in first.items() if k != 'confirmation'},
                         dict(status='present', name='家庭 👨‍👩‍👧', save_path='/seed/film', added_at=123))
        self.assertRegex(first['confirmation'], r'^[a-f0-9]{64}$')
        self.client.services.get_service('qb').config.config['password'] = 'rotated'
        self.assertEqual(first, self.client.preview_history_task('qb', digest, **evidence))
        self.qb._request.assert_not_called()
        self.qb.torrents_info.side_effect = [[row], []]
        self.qb._request.return_value = SimpleNamespace(status_code=200, text='Ok.')
        self.assertEqual(self.client.remove_history_task('qb', digest, delete_files=True,
                         confirmation=first['confirmation'], **evidence), 'removed')
        self.assertEqual(self.qb._request.call_args.kwargs['data'], {'hashes': digest, 'deleteFiles': 'true'})

    def test_qb_confirmation_rejects_changes_to_name_directory_birth_endpoint_or_presence(self):
        digest = 'a' * 40
        evidence = dict(submitted_at='1970-01-01T00:10:00+00:00')
        row = dict(hash=digest, added_on=123, name='Film', save_path='/seed/film')
        self.qb.torrents_info.return_value = [row]
        token = self.client.preview_history_task('qb', digest, **evidence)['confirmation']
        for change in ({'name': 'Another film'}, {'save_path': '/other'}, {'added_on': 122}, None):
            with self.subTest(change=change), self.assertRaises(self.module.ManualRemovalConflict):
                self.qb.torrents_info.return_value = [] if change is None else [dict(row, **change)]
                self.client.remove_history_task('qb', digest, delete_files=True, confirmation=token, **evidence)
        self.qb.torrents_info.return_value = [row]
        self.client.services.get_service('qb').config.config['host'] = 'another.test'
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('qb', digest, delete_files=True, confirmation=token, **evidence)
        self.qb._request.assert_not_called()

    def test_missing_preview_is_bound_to_the_hash_and_rejects_a_new_transmission_task(self):
        digest = 'a' * 40
        evidence = dict(submitted_at='1970-01-01T00:10:00+00:00')
        self.tr.get_torrents.return_value = []
        missing = self.client.preview_history_task('tr', digest, **evidence)
        self.assertEqual(missing['status'], 'missing')
        token = missing['confirmation']
        self.assertEqual(self.client.remove_history_task('tr', digest, confirmation=token, delete_files=False,
                                                        **evidence), 'missing')
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('tr', 'b' * 40, confirmation=token, delete_files=False, **evidence)
        row = SimpleNamespace(hash_string=digest, id=11,
                              fields={'name': 'Film', 'downloadDir': '/pool', 'addedDate': 55})
        self.tr.get_torrents.return_value = [row]
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('tr', digest, delete_files=True, confirmation=token, **evidence)
        present = self.client.preview_history_task('tr', digest, **evidence)
        self.assertEqual((present['name'], present['save_path'], present['added_at']), ('Film', '/pool', 55))
        self.assertTrue({'name', 'downloadDir'} <= set(self.tr.get_torrents.call_args.kwargs['arguments']))
        row.id = 12
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('tr', digest, delete_files=True, confirmation=present['confirmation'], **evidence)
        self.tr.remove_torrent.assert_not_called()

    def test_confirmation_checks_disappearance_on_the_previewed_endpoint(self):
        digest = 'a' * 40
        row = dict(hash=digest, added_on=123, name='Film', save_path='/seed')
        self.qb.torrents_info.side_effect = [[row], [row], []]
        target = self.client.preview_history_task('qb', digest, added_at=123)
        def reconfigure(*args, **kwargs):
            self.client.services.get_service('qb').config.config['host'] = 'another.test'
            return SimpleNamespace(status_code=200, text='Ok.')
        self.qb._request.side_effect = reconfigure
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('qb', digest, delete_files=True, added_at=123,
                                            confirmation=target['confirmation'])
        self.qb._request.assert_called_once()

    def test_preview_requires_readable_target_and_honors_known_birth_type_and_submission_time(self):
        digest = 'a' * 40
        row = dict(hash=digest, added_on=100, name='Film', save_path='/pool')
        for changes, evidence in [
                ({'name': ' '}, {}), ({'save_path': None}, {}), ({'added_on': None}, {}),
                ({'added_on': 101}, {'submitted_at': '1970-01-01T00:01:40+00:00'}),
                ({}, {'added_at': 99}), ({}, {'added_at': 100, 'client_type': 'transmission'}),
                ({'hash': 'b' * 40}, {'added_at': 100})]:
            self.qb.torrents_info.return_value = [dict(row, **changes)]
            with self.subTest(changes=changes, evidence=evidence), self.assertRaises(self.module.ManualRemovalConflict):
                self.client.preview_history_task('qb', digest, **evidence)
        self.qb.torrents_info.return_value = [row]
        preview = self.client.preview_history_task('qb', digest, added_at=100, client_type='qbittorrent')
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('qb', digest, delete_files=True, added_at=99,
                                            confirmation=preview['confirmation'])
        self.qb._request.assert_not_called()

    def test_expiry_verifies_original_completed_task_and_preserves_files(self):
        digest = 'd' * 40
        qb_row = dict(hash=digest, state='stalledUP', progress=1, added_on=100, completion_on=200)
        tr_row = SimpleNamespace(id=17, hash_string=digest, status='seeding', error=0, percent_done=1,
                                 fields={'addedDate': 100, 'doneDate': 200})
        self.qb.torrents_info.return_value = [qb_row]
        self.qb._request.return_value = SimpleNamespace(status_code=200, text='')
        self.tr.get_torrents.return_value = [tr_row]
        for name, kind in [('qb', 'qbittorrent'), ('tr', 'transmission')]:
            self.assertFalse(self.client.remove_expired(name, digest, 100, 199, lambda: True, client_type=kind))
            self.assertFalse(self.client.remove_expired(name, digest, 99, 200, lambda: True, client_type=kind))
            self.assertFalse(self.client.remove_expired(name, digest, 100, 200, lambda: False, client_type=kind))
            self.assertTrue(self.client.remove_expired(name, digest, 100, 200, lambda: True, client_type=kind))
        self.qb._request.assert_called_once()
        self.assertEqual(self.qb._request.call_args.args, ('post', 'torrents', 'delete'))
        self.assertEqual(self.qb._request.call_args.kwargs['data'], {'hashes': digest, 'deleteFiles': 'false'})
        self.tr.remove_torrent.assert_called_once_with(ids=digest, delete_data=False)
        tr_row.id = 18
        self.assertTrue(self.client.remove_expired('tr', digest, 100, 200, lambda: True, client_type='transmission'))
        self.tr.remove_torrent.assert_called_with(ids=digest, delete_data=False)
        self.assertFalse(self.client.remove_expired('tr', digest, 100, 200, lambda: True, client_type='qbittorrent'))
        for state, progress, completed in [('downloading', .5, 200), ('moving', 1, 200),
                                           ('checkingUP', 1, 200), ('stalledUP', 1, 0)]:
            qb_row.update(state=state, progress=progress, completion_on=completed)
            self.assertFalse(self.client.remove_expired('qb', digest, 100, 200, lambda: True, client_type='qbittorrent'))
        self.qb._request.assert_called_once()

    def test_manual_removal_checks_disappearance_and_sends_selected_file_flag_once(self):
        digest = 'd' * 40
        full_v2 = digest + 'e' * 24
        qb_row = dict(hash=digest, infohash_v2=full_v2, added_on=100)
        tr_row = SimpleNamespace(id=31, hash_string=digest, fields={'addedDate': 100})
        self.qb.torrents_info.side_effect = [[qb_row], [qb_row], []]
        self.qb._request.return_value = SimpleNamespace(status_code=200, text='Ok.')
        self.tr.get_torrents.side_effect = [[tr_row], []]
        self.assertEqual(self.client.remove_history_task('qb', full_v2.upper(), delete_files=True,
                         added_at=100, client_type='qbittorrent'), 'removed')
        self.qb._request.assert_called_once()
        self.assertEqual(self.qb._request.call_args.args, ('post', 'torrents', 'delete'))
        self.assertEqual(self.qb._request.call_args.kwargs['data'], {'hashes': digest, 'deleteFiles': 'true'})
        self.assertEqual(self.qb.torrents_info.call_count, 3)
        self.assertEqual(self.client.remove_history_task('tr', digest, delete_files=False,
                         submitted_at='1970-01-01T00:01:40+00:00'), 'removed')
        self.tr.remove_torrent.assert_called_once_with(ids=digest, delete_data=False)
        self.assertEqual(self.tr.get_torrents.call_count, 2)
        self.assertIn('addedDate', self.tr.get_torrents.call_args.kwargs['arguments'])

    def test_missing_task_is_distinct_from_invalid_identity_and_unavailable_downloader(self):
        digest = 'a' * 40
        self.qb.torrents_info.return_value = []
        self.assertEqual(self.client.remove_history_task('qb', digest, delete_files=True), 'missing')
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('qb', 'all', delete_files=False)
        self.qb.torrents_info.assert_called_once()
        self.client.services.get_service('qb').config.enabled = False
        with self.assertRaises(RuntimeError):
            self.client.remove_history_task('qb', digest, delete_files=False)
        self.qb.torrents_info.assert_called_once()
        self.qb._request.assert_not_called()

    def test_manual_removal_rejects_mismatched_or_ambiguous_full_hash(self):
        digest = 'a' * 40
        full = digest + 'b' * 24
        for expected, rows in [
                (digest, [dict(hash='c' * 40)]),
                (digest, [dict(hash='all')]),
                (full, [dict(hash=digest)]),
                (digest, [dict(hash=digest, infohash_v2=full)]),
                (full, [dict(hash=digest, infohash_v2=digest + 'c' * 24)]),
                (digest, [dict(hash='c' * 40, infohash_v1=digest)]),
                (digest, [dict(hash=digest), dict(hash=digest)])]:
            with self.subTest(expected=expected, rows=rows):
                self.qb.torrents_info.return_value = [dict(row, added_on=100) for row in rows]
                with self.assertRaises(self.module.ManualRemovalConflict):
                    self.client.remove_history_task('qb', expected, added_at=100, delete_files=True)
        self.qb._request.assert_not_called()
        self.tr.get_torrents.return_value = [SimpleNamespace(hash_string=digest, fields={'addedDate': 100})]
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('tr', full, added_at=100, delete_files=True)
        self.tr.remove_torrent.assert_not_called()

    def test_manual_removal_rejects_replaced_task_and_incomplete_birth_evidence(self):
        digest = 'a' * 40
        submitted = '1970-01-01T00:01:40+00:00'
        for live, evidence in [(101, {'added_at': 100}), (None, {'added_at': 100}),
                               (100, {'client_type': 'transmission', 'added_at': 100}),
                               (101, {'submitted_at': submitted}), (100, {'submitted_at': 'invalid'})]:
            with self.subTest(live=live, evidence=evidence):
                self.qb.torrents_info.return_value = [dict(hash=digest, added_on=live)]
                with self.assertRaises(self.module.ManualRemovalConflict):
                    self.client.remove_history_task('qb', digest, delete_files=True, **evidence)
        self.qb._request.assert_not_called()

    def test_legacy_removal_requires_birth_during_an_observed_and_bounded_submission_window(self):
        digest = 'a' * 40
        submitted = '1970-01-01T00:05:00+00:00'
        for live, started, allowed in [
                (299, None, False), (300, None, True), (301, None, False),
                (285, '1970-01-01T00:04:45+00:00', True), (284, '1970-01-01T00:04:45+00:00', False),
                (180, '1970-01-01T00:00:00+00:00', True), (179, '1970-01-01T00:00:00+00:00', False),
                (300, '1970-01-01T00:05:01+00:00', False), (300, 'invalid', False)]:
            with self.subTest(live=live, started=started):
                self.qb.reset_mock()
                self.qb.torrents_info.side_effect = [[dict(hash=digest, added_on=live)], []]
                self.qb._request.return_value = SimpleNamespace(status_code=200, text='Ok.')
                options = dict(submitted_at=submitted, started_at=started, delete_files=True)
                if allowed:
                    self.assertEqual(self.client.remove_history_task('qb', digest, **options), 'removed')
                    self.qb._request.assert_called_once()
                else:
                    with self.assertRaises(self.module.ManualRemovalConflict):
                        self.client.remove_history_task('qb', digest, **options)
                    self.qb._request.assert_not_called()

    def test_saved_endpoint_fingerprint_must_match_before_reporting_a_missing_task_or_deleting(self):
        digest = 'a' * 40
        service = self.client.services.get_service('qb')
        service.config.endpoint_key = 'new'
        engine = SimpleNamespace(downloader_service_key=lambda service: service.config.endpoint_key)
        with patch.dict(sys.modules, {'rss_transfer_test.engine': engine}):
            for tasks in ([], [dict(hash=digest, added_on=100)]):
                self.qb.torrents_info.return_value = tasks
                with self.assertRaises(self.module.ManualRemovalConflict):
                    self.client.remove_history_task('qb', digest, delete_files=True, added_at=100, service_key='old')
            self.qb._request.assert_not_called()
            self.qb.torrents_info.side_effect = [[dict(hash=digest, added_on=100)], []]
            self.qb._request.return_value = SimpleNamespace(status_code=200, text='Ok.')
            self.assertEqual(self.client.remove_history_task(
                'qb', digest, delete_files=False, added_at=100, service_key='new'), 'removed')

    def test_manual_removal_cannot_claim_success_after_uncertain_reply_or_verification(self):
        digest = 'd' * 40
        row = SimpleNamespace(id=32, hash_string=digest, fields={'addedDate': 100})
        submitted = '1970-01-01T00:01:40+00:00'
        for request_error, after in [
                (TimeoutError('private URL'), []), (None, TimeoutError('private URL')), (None, [row])]:
            with self.subTest(request_error=request_error, after=after):
                self.tr.reset_mock()
                self.tr.get_torrents.side_effect = [[row], after, after, after]
                self.tr.remove_torrent.side_effect = request_error
                with self.assertRaises(RuntimeError) as caught:
                    self.client.remove_history_task('tr', digest, delete_files=True, submitted_at=submitted)
                self.assertNotIn('private', str(caught.exception))
                self.tr.remove_torrent.assert_called_once_with(ids=digest, delete_data=True)

    def test_manual_transmission_removal_uses_hash_selector_after_matching_the_full_v2_hash(self):
        digest = 'a' * 64
        row = SimpleNamespace(id=918, hash_string=digest, fields={'addedDate': 100})
        self.tr.get_torrents.side_effect = [[row], []]
        self.assertEqual(self.client.remove_history_task('tr', digest, delete_files=True, added_at=100), 'removed')
        self.tr.remove_torrent.assert_called_once_with(ids=digest[:40], delete_data=True)
        query = self.tr.get_torrents.call_args.kwargs
        self.assertEqual(query['ids'], [digest[:40]])
        self.assertIn('id', query['arguments'])

    def test_manual_removal_does_not_use_an_unbound_or_recycled_transmission_id(self):
        digest = 'a' * 40
        row = SimpleNamespace(id=0, hash_string=digest, fields={'addedDate': 1})
        self.tr.get_torrents.return_value = [row]
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('tr', digest, delete_files=False, added_at=1)
        self.tr.remove_torrent.assert_not_called()
        replaced = SimpleNamespace(id=23, hash_string=digest, fields={'addedDate': 1})
        row.id = 22
        self.tr.get_torrents.side_effect = [[row], [replaced], []]
        with self.assertRaises(self.module.ManualRemovalConflict):
            self.client.remove_history_task('tr', digest, delete_files=False, added_at=1)
        self.tr.remove_torrent.assert_called_once_with(ids=digest, delete_data=False)

    def test_manual_removal_checks_that_disappearance_was_on_the_original_client(self):
        digest = 'a' * 40
        initial = self.client.services.get_service('qb')
        changed = Mock()
        changed.torrents_info.return_value = []
        self.qb.torrents_info.return_value = [dict(hash=digest, added_on=100)]
        self.qb._request.return_value = SimpleNamespace(status_code=200, text='')
        self.client.services.get_service = Mock(side_effect=[
            initial, SimpleNamespace(name='qb', type='qbittorrent', config=initial.config,
                                     instance=SimpleNamespace(qbc=changed))])
        with self.assertRaises(RuntimeError):
            self.client.remove_history_task('qb', digest, added_at=100, delete_files=True)
        self.qb._request.assert_called_once()
        changed._request.assert_not_called()

    def test_manual_removal_verifies_qb_reply_even_if_task_disappears(self):
        digest = 'a' * 40
        self.qb.torrents_info.side_effect = [[dict(hash=digest, added_on=100)], []]
        self.qb._request.return_value = SimpleNamespace(status_code=200, text='private URL')
        with self.assertRaises(RuntimeError) as caught:
            self.client.remove_history_task('qb', digest, delete_files=False, added_at=100)
        self.assertNotIn('private', str(caught.exception))
        self.qb._request.assert_called_once()
        self.assertEqual(self.qb._request.call_args.kwargs['data'], {'hashes': digest, 'deleteFiles': 'false'})

    def test_notification_stats_use_swarm_totals_and_exact_task(self):
        digest = 'b' * 40
        self.qb.torrents_info.return_value = [
            dict(hash='a' * 40, total_size=99, num_complete=99, num_incomplete=99),
            dict(hash=digest, total_size=2048, num_complete=12, num_incomplete=0, num_seeds=1, num_leechs=4)]
        self.qb.torrents_trackers.return_value = [dict(url='https://tracker.invalid/announce', status=2,
                                                      num_seeds=12, num_leeches=0)]
        self.assertEqual(self.client.statistics('qb', digest), {'size': 2048, 'seeders': 12, 'leechers': 0})
        self.assertEqual(self.client.statistics('qb', digest + 'a' * 24), {})
        self.qb.torrents_trackers.return_value = []
        self.qb.torrents_info.return_value = [dict(hash=digest, total_size=-1, size=1024, num_complete=-1)]
        self.assertEqual(self.client.statistics('qb', digest), {'size': 1024})

        self.tr.get_torrents.return_value = [SimpleNamespace(hash_string=digest, fields={'totalSize': 4096,
            'trackerStats': [{'seederCount': -1, 'leecherCount': -1}, {'seederCount': 8, 'leecherCount': 0},
                             {'seederCount': 5, 'leecherCount': 2}]})]
        self.assertEqual(self.client.statistics('tr', digest), {'size': 4096, 'seeders': 8, 'leechers': 2})
        self.assertIn('trackerStats', self.tr.get_torrents.call_args.kwargs['arguments'])
        self.tr.get_torrents.return_value = [SimpleNamespace(hash_string=digest, fields={'totalSize': 3072})]
        self.assertEqual(self.client.statistics('tr', digest), {'size': 3072})


    def test_qb_zero_needs_a_report_from_a_real_tracker(self):
        digest = 'a' * 40
        self.qb.torrents_info.return_value = [dict(hash=digest, total_size=42, num_complete=0, num_incomplete=0)]
        self.qb.torrents_trackers.return_value = [
            dict(url='** [DHT] **', status=2, num_seeds=0, num_leeches=0),
            dict(url='https://tracker.invalid/announce', status=1, num_seeds=-1, num_leeches=-1)]
        self.assertEqual(self.client.statistics('qb', digest), {'size': 42})
        self.qb.torrents_trackers.return_value[1].update(status=2, num_seeds=7, num_leeches=0)
        self.assertEqual(self.client.statistics('qb', digest), {'size': 42, 'seeders': 7, 'leechers': 0})
        self.qb.torrents_info.return_value[0]['num_complete'] = 7
        self.qb.torrents_trackers.side_effect = TimeoutError()
        self.assertEqual(self.client.statistics('qb', digest), {'size': 42, 'seeders': 7})

    def test_batch_qb_inspection_distinguishes_transfer_states_without_mutation(self):
        cases = [('missingFiles', 0, 'error'), ('error', 1, 'error'), ('pausedDL', .2, 'paused'),
                 ('stoppedDL', .2, 'paused'), ('checkingDL', 0, 'checking'), ('checkingUP', 1, 'checking'),
                 ('stalledDL', .2, 'active'), ('queuedDL', .2, 'active'), ('uploading', 1, 'done')]
        hashes = [f'{i:040x}' for i in range(len(cases))]
        self.qb.torrents_info.return_value = [dict(hash=h, state=state, progress=progress)
                                              for h, (state, progress, _) in zip(hashes, cases)]
        missing = 'f' * 40
        states = self.client.inspect('qb', [*hashes, missing])
        self.assertEqual([states[h][0] for h in hashes], [expected for _, _, expected in cases])
        self.assertEqual(states[missing][0], 'missing')
        self.assertNotEqual(states[hashes[0]][1], states[hashes[1]][1])
        self.assertEqual(len(self.qb.mock_calls), 1)
        query = self.qb.torrents_info.call_args.kwargs['torrent_hashes']
        self.assertCountEqual(query, [*hashes, missing])

    def test_transmission_only_local_errors_allow_verification(self):
        cases = [('stopped', 3, 0, 'error'), ('stopped', 0, .3, 'paused'),
                 ('downloading', 1, .2, 'active'), ('download pending', 2, 0, 'active'),
                 ('checking', 3, .2, 'checking'), ('check pending', 0, 0, 'checking'),
                 ('seeding', 0, 1, 'done'), ('downloading', 3, .1, 'error')]
        hashes = [f'{i:040x}' for i in range(len(cases))]
        self.tr.get_torrents.return_value = [
            SimpleNamespace(hash_string=h, status=status, error=error, percent_done=progress,
                            error_string='https://private.invalid/?key=secret')
            for h, (status, error, progress, _) in zip(hashes, cases)]
        states = self.client.inspect('tr', hashes)
        self.assertEqual([states[h][0] for h in hashes], [state for _, _, _, state in cases])
        self.assertNotIn('secret', str(states))
        self.assertEqual(len(self.tr.mock_calls), 1)
        self.assertCountEqual(self.tr.get_torrents.call_args.kwargs['ids'], hashes)
        self.client.recover('tr', hashes[0])
        self.tr.verify_torrent.assert_called_once_with(ids=hashes[0])
        self.client.recover('tr', hashes[-1])
        self.assertEqual(self.tr.verify_torrent.call_args.kwargs, {'ids': hashes[-1]})
        with self.assertRaises(RuntimeError):
            self.client.recover('tr', hashes[1])
        self.assertEqual(self.tr.verify_torrent.call_count, 2)
        self.tr.start_torrent.assert_not_called()

    def test_recover_confirms_full_hash_and_current_error_before_single_recheck(self):
        full = 'a' * 40 + 'b' * 24
        other = full[:40] + 'c' * 24
        row = dict(hash=full[:40], infohash_v2=full, state='error', progress=.2)
        self.qb.torrents_info.return_value = [row]
        self.qb._request.return_value = SimpleNamespace(status_code=200, text='')
        states = self.client.inspect('qb', [full.upper(), other])
        self.assertEqual(states[full.upper()][0], 'error')
        self.assertEqual(states[other][0], 'missing')
        with self.assertRaises(RuntimeError):
            self.client.recover('qb', other)
        self.client.recover('qb', full)
        self.qb._request.assert_called_once_with('post', 'torrents', 'recheck', data={'hashes': full[:40]},
                                                  requests_args={'allow_redirects': False})
        row['state'] = 'stoppedDL'
        with self.assertRaises(RuntimeError):
            self.client.recover('qb', full)
        self.qb._request.assert_called_once()

    def test_unavailable_downloader_raises_safe_error_instead_of_reporting_missing(self):
        self.qb.torrents_info.side_effect = OSError('private endpoint and token')
        self.tr.get_torrents.side_effect = TimeoutError('private endpoint and token')
        for service in ('qb', 'tr'):
            with self.subTest(service=service), self.assertRaises(RuntimeError) as caught:
                self.client.inspect(service, ['a' * 40])
            self.assertNotIn('private', str(caught.exception))

    def test_ambiguous_recheck_causes_a_single_mutation_and_sanitized_error(self):
        hash_value = 'b' * 40
        self.qb.torrents_info.return_value = [dict(hash=hash_value, state='missingFiles', progress=0)]
        self.qb._request.side_effect = TimeoutError('private endpoint')
        with self.assertRaises(RuntimeError) as caught:
            self.client.recover('qb', hash_value)
        self.qb._request.assert_called_once()
        self.assertNotIn('private', str(caught.exception))

    def test_invalid_identity_never_requests_all_tasks(self):
        with self.assertRaises(RuntimeError):
            self.client.recover('qb', 'all')
        self.assertFalse(self.qb.mock_calls)

    def test_unknown_states_and_unverifiable_v2_ids_produce_no_observation(self):
        unknown, present, full_v2 = 'a' * 40, 'b' * 40, 'c' * 64
        self.qb.torrents_info.return_value = [
            dict(hash=unknown, state='unknown', progress=1), dict(hash=present, state='stalledDL', progress=.2),
            dict(hash=full_v2[:40], state='error', progress=.4)]
        states = self.client.inspect('qb', [unknown, present, full_v2])
        self.assertEqual(set(states), {present})
        self.tr.get_torrents.return_value = [
            SimpleNamespace(hash_string=unknown, status='stopped', error=99, percent_done=1),
            SimpleNamespace(hash_string=full_v2[:40], status='stopped', error=3, percent_done=.4)]
        self.assertEqual(self.client.inspect('tr', [unknown, full_v2]), {})
        with self.assertRaises(RuntimeError):
            self.client.recover('tr', full_v2)
        self.tr.verify_torrent.assert_not_called()

    def test_reload_during_last_read_skips_recovery_on_both_clients(self):
        digest = 'a' * 40
        generation = 1
        def qrows(**kwargs):
            nonlocal generation
            generation += 1
            return [dict(hash=digest, state='error', progress=.2)]
        def trows(**kwargs):
            nonlocal generation
            generation += 1
            return [SimpleNamespace(hash_string=digest, status='stopped', error=3, percent_done=.2)]
        self.qb.torrents_info.side_effect = qrows
        self.tr.get_torrents.side_effect = trows
        for kind in ('qb', 'tr'):
            initial = generation
            self.client.recover(kind, digest, current=lambda: generation == initial)
        self.qb._request.assert_not_called()
        self.tr.start_torrent.assert_not_called()
        self.tr.verify_torrent.assert_not_called()
