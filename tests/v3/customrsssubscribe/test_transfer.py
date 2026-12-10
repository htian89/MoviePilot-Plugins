import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


MODULE = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe/transfer.py'


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(MODULE.exists(), 'transfer inspection is not implemented')
        spec = importlib.util.spec_from_file_location('rss_transfer_test', MODULE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.qb, self.tr = Mock(), Mock()
        services = {
            'qb': SimpleNamespace(name='qb', type='qbittorrent', instance=SimpleNamespace(qbc=self.qb)),
            'tr': SimpleNamespace(name='tr', type='transmission', instance=SimpleNamespace(trc=self.tr)),
        }
        for service in services.values():
            service.config = SimpleNamespace(enabled=True)
        self.client = module.TransferClient(SimpleNamespace(get_service=lambda name: services[name]))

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
