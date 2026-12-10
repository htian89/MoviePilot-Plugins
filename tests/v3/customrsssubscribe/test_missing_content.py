from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe'
HASH = '1' * 40


class ContentTests(unittest.TestCase):
    def setUp(self):
        pkg = types.ModuleType('_rss_content_test')
        pkg.__path__ = [str(ROOT)]
        sys.modules[pkg.__name__] = pkg
        from _rss_content_test.transfer import TransferClient
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.save = Path(temp.name) / 'downloads'
        self.save.mkdir()
        self.qb, self.tr = Mock(), Mock()
        self.qb._request.return_value = types.SimpleNamespace(status_code=200, text='Ok.')
        self.module = types.SimpleNamespace(normalize_return_path=lambda p, n: str(p))
        self.config = types.SimpleNamespace(enabled=True, path_mapping=[])
        self.services = {
            name: types.SimpleNamespace(type=kind, name=name, config=self.config, module=self.module,
                                        instance=types.SimpleNamespace(qbc=self.qb, trc=self.tr))
            for name, kind in [('QB', 'qbittorrent'), ('TR', 'transmission')]}
        self.client = TransferClient(types.SimpleNamespace(get_service=lambda name: self.services[name]))

    def prepare_task(self, name, *, root=None, files=None):
        save = str(root or self.save)
        files = files or {name: 5}
        self.qrow = dict(hash=HASH, added_on=100, state='uploading', progress=1, save_path=save,
                         content_path=str(Path(save) / name))
        self.qb.torrents_info.return_value = [self.qrow]
        self.qb.torrents_files.return_value = [dict(name=p, size=s, priority=1) for p, s in files.items()]
        self.trow = types.SimpleNamespace(id=32, hash_string=HASH, error=0, percent_done=1, status='seeding',
                                          fields=dict(addedDate=100, name=name, downloadDir=save))
        self.tr.get_torrents.return_value = [self.trow]
        self.tr.get_torrent.return_value = types.SimpleNamespace(
            fields=dict(files=[dict(name=p, length=s) for p, s in files.items()], wanted=[1] * len(files)))

    def observe(self, name, baseline=None):
        kind = self.services[name].type
        return self.client.content_states(name, {HASH: (100, kind, baseline)})[HASH]

    def remove(self, name, baseline, current=lambda: True):
        return self.client.remove_missing(name, HASH, 100, baseline, current, client_type=self.services[name].type)

    def test_single_file_must_disappear_after_positive_evidence_and_fresh_check(self):
        self.prepare_task('episode.mkv')
        file = self.save / 'episode.mkv'
        for name in self.services:
            with self.subTest(name=name):
                self.assertEqual(self.observe(name), ('unknown', None))
                file.write_bytes(b'video')
                state, baseline = self.observe(name)
                self.assertEqual(state, 'present')
                self.assertIsInstance(baseline, str)
                self.assertFalse(self.remove(name, baseline))
                file.unlink()
                self.assertEqual(self.observe(name, baseline), ('missing', baseline))
                self.assertFalse(self.remove(name, baseline, lambda: False))
                file.touch()
                self.assertFalse(self.remove(name, baseline))
                file.unlink()
                self.assertTrue(self.remove(name, baseline))
        self.qb._request.assert_called_once_with('post', 'torrents', 'delete',
                                                 data={'hashes': HASH, 'deleteFiles': 'false'},
                                                 requests_args={'allow_redirects': False})
        self.tr.remove_torrent.assert_called_once_with(ids=HASH, delete_data=False)

    def test_empty_or_partial_multifile_directory_survives_until_directory_disappears(self):
        self.prepare_task('S01', files={'S01/01.mkv': 1, 'S01/Extras/bonus': 2})
        for name in self.services:
            directory = self.save / 'S01'
            (directory / 'Extras').mkdir(parents=True)
            self.assertEqual(self.observe(name), ('unknown', None))
            (directory / '01.mkv').write_bytes(b'x')
            (directory / 'Extras/bonus').write_bytes(b'xx')
            state, baseline = self.observe(name)
            self.assertEqual(state, 'present')
            shutil.rmtree(directory / 'Extras')
            self.assertFalse(self.remove(name, baseline))
            (directory / '01.mkv').unlink()
            self.assertFalse(self.remove(name, baseline))
            directory.rmdir()
            self.assertEqual(self.observe(name, baseline), ('missing', baseline))

    def test_removal_refuses_readded_moving_checking_or_incomplete_tasks(self):
        self.prepare_task('completed')
        file = self.save / 'completed'
        file.write_bytes(b'video')
        qb, tr = self.observe('QB')[1], self.observe('TR')[1]
        file.unlink()
        for state, progress in [('moving', 1), ('checkingUP', 1), ('pausedDL', .3)]:
            self.qrow.update(state=state, progress=progress)
            self.assertFalse(self.remove('QB', qb))
        self.qrow.update(state='missingFiles', progress=0)
        self.assertEqual(self.observe('QB', qb), ('missing', qb))
        for state, progress in [('checking', 1), ('check pending', 1), ('downloading', .3)]:
            self.trow.status, self.trow.percent_done = state, progress
            self.assertFalse(self.remove('TR', tr))
        self.trow.status, self.trow.error, self.trow.percent_done = 'stopped', 3, 0
        self.assertEqual(self.observe('TR', tr), ('missing', tr))
        self.qrow['added_on'] = self.trow.fields['addedDate'] = 101
        for n, baseline in [('QB', qb), ('TR', tr)]:
            self.assertEqual(self.observe(n, baseline), ('detached', None))
            self.assertFalse(self.remove(n, baseline))

    def test_mapped_shared_storage_lost_mount_changed_path_and_untrusted_names(self):
        self.prepare_task('clip', root='/bt/data')
        self.config.path_mapping = [(str(self.save), '/bt/data')]
        self.module.normalize_return_path = lambda p, n: str(self.save / p.relative_to('/bt/data'))
        (self.save / 'clip').write_bytes(b'video')
        qb, tr = self.observe('QB')[1], self.observe('TR')[1]
        self.assertTrue(qb and tr)
        old = self.save.with_name('offline')
        self.save.rename(old)
        for n, baseline in [('QB', qb), ('TR', tr)]:
            self.assertFalse(self.remove(n, baseline))
        self.save.mkdir()
        for n, baseline in [('QB', qb), ('TR', tr)]:
            self.assertFalse(self.remove(n, baseline))
        self.save.rmdir()
        old.rename(self.save)
        (self.save / 'clip').unlink()
        self.module.normalize_return_path = lambda p, n: 's3:/bucket/data/clip'
        for n, baseline in [('QB', qb), ('TR', tr)]:
            self.assertFalse(self.remove(n, baseline))
        self.config.path_mapping = []
        self.module.normalize_return_path = lambda p, n: str(self.save / p.name)
        self.qrow['content_path'] = '/bt/data/new'
        self.trow.fields['name'] = 'new'
        for n, baseline in [('QB', qb), ('TR', tr)]:
            self.assertFalse(self.remove(n, baseline))

    def test_flat_layout_traversal_unmapped_and_unreadable_paths_are_ambiguous(self):
        self.prepare_task('Flat', files={'A.mkv': 5, 'B.mkv': 5})
        (self.save / 'A.mkv').write_bytes(b'video')
        (self.save / 'B.mkv').write_bytes(b'video')
        (self.save / 'Flat').mkdir()
        self.qrow['content_path'] = str(self.save)
        for n in self.services:
            self.assertEqual(self.observe(n), ('unknown', None))
        self.prepare_task('A.mkv', files={'../A.mkv': 5})
        for n in self.services:
            self.assertEqual(self.observe(n), ('unknown', None))
        self.prepare_task('A.mkv')
        self.config.path_mapping = [('/some/other/storage', '/some/other/downloader')]
        for n in self.services:
            self.assertEqual(self.observe(n), ('unknown', None))
        self.config.path_mapping = []
        for n in self.services:
            state, baseline = self.observe(n)
            self.assertEqual(state, 'present')
            with patch('os.stat', side_effect=PermissionError()):
                self.assertFalse(self.remove(n, baseline))

    def test_parent_directory_must_be_readable_to_confirm_file_is_gone(self):
        self.prepare_task('file')
        file = self.save / 'file'
        file.write_bytes(b'video')
        qb, tr = self.observe('QB')[1], self.observe('TR')[1]
        file.unlink()
        with patch('os.scandir', side_effect=PermissionError()):
            for n, baseline in [('QB', qb), ('TR', tr)]:
                self.assertFalse(self.remove(n, baseline))

    def test_one_torrents_file_list_failure_does_not_invalidate_another_in_batch(self):
        self.prepare_task('first')
        first = self.save / 'first'
        first.write_bytes(b'video')
        _, baseline = self.observe('QB')
        first.unlink()
        other = '2' * 40
        (self.save / 'other').write_bytes(b'video')
        self.qb.torrents_info.return_value.append(dict(self.qrow, hash=other, content_path=str(self.save / 'other')))
        self.qb.torrents_files.side_effect = Exception('transport failure')
        result = self.client.content_states('QB', {other: (100, 'qbittorrent', None),
                                                    HASH: (100, 'qbittorrent', baseline)})
        self.assertEqual(result, {other: ('unknown', None), HASH: ('missing', baseline)})
