from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


spec = spec_from_file_location(
    'downloader_category_backend',
    Path(__file__).resolve().parents[1] / 'plugins.v3/downloadercategorymanager/backend.py',
)
backend = module_from_spec(spec)
spec.loader.exec_module(backend)


def make_preview(profile, current=None, version='v5.2.4'):
    return backend.preview(backend.validate_profile(profile), backend.category_catalog(), current or {},
                           downloader='qb', relocation=True, version=version)


def get_row(plan, kind, path):
    return next(row for row in plan['rows'] if row['kind'] == kind and row['path'] == path)


def test_catalog_keeps_defaults_and_merges_live_classification():
    policy = SimpleNamespace(categories=[
        SimpleNamespace(media_type='电影', path=['华语电影'], name='华语电影', enabled=True),
        SimpleNamespace(media_type='音乐', path=['现场', '古典'], name='现场古典', enabled=True),
    ])
    rows = backend.category_catalog(policy)
    assert len(rows) == 20
    assert sum(row['path'] == '华语电影' for row in rows) == 1
    assert rows[-1] == dict(kind='music', path='现场/古典', name='现场古典', source='MoviePilot', enabled=True)


def test_preview_resolves_alias_without_changing_directory_and_supports_windows():
    profile = backend.Profile(
        roots={'movie': '/a/b/', 'music': r'D:\Music'},
        categories=[backend.CategorySetting(kind='movie', path='国产电影', custom=True)],
    )
    plan = make_preview(profile)
    assert get_row(plan, 'movie', '未分类')['status'] == 'conflict'
    assert get_row(plan, 'music', '未分类')['status'] == 'conflict'
    assert get_row(plan, 'tv', '未分类')['status'] == 'missing_root'
    profile.categories.append(backend.CategorySetting(kind='music', path='未分类', alias='未分类音乐'))
    plan = make_preview(profile, {'Album/Compilation': {'savePath': 'D:\\Music\\Album\\Compilation\\'}})
    assert get_row(plan, 'movie', '国产电影')['target'] == '/a/b/国产电影'
    row = get_row(plan, 'music', '未分类')
    assert (row['name'], row['target'], row['status']) == ('未分类音乐', 'D:/Music/未分类', 'create')
    assert get_row(plan, 'music', 'Album/Compilation')['status'] == 'unchanged'


def test_previews_change_when_live_paths_change_and_protect_v52_share_limits():
    profile = backend.Profile(roots={'movie': '/movies'})
    old = make_preview(profile, {'动画电影': {'savePath': '/old', 'ratio_limit': 2}})
    new = make_preview(profile, {'动画电影': {'savePath': '/elsewhere', 'ratio_limit': -2}})
    assert get_row(old, 'movie', '动画电影')['status'] == 'unsupported_update'
    assert get_row(new, 'movie', '动画电影')['status'] == 'update'
    assert old['revision'] != new['revision']


def test_apply_verifies_write_and_preserves_incomplete_download_path():
    current = {'动画电影': {'savePath': '/old', 'download_path': '/incomplete'}}
    client = Mock()
    client.torrents_categories.side_effect = lambda: current

    def update(*, name, save_path, **options):
        assert options == {'enable_download_path': True, 'download_path': '/incomplete'}
        current[name]['savePath'] = save_path
        raise TimeoutError

    client.torrents_edit_category.side_effect = update
    profile = backend.Profile(roots={'movie': '/movies'})
    row = get_row(make_preview(profile, current), 'movie', '动画电影')
    assert backend.apply_changes(client, [row], set(), 'v5.2.4') == []
    assert backend.apply_changes(client, [row], {'动画电影'}, 'v5.2.4')[0]['status'] == 'applied'
    assert backend.apply_changes(client, [row], {'动画电影'}, 'v5.2.4')[0]['status'] == 'unverified'
    assert client.torrents_edit_category.call_count == 1


@pytest.mark.parametrize('path', ['../别处', '/绝对目录', '目录//子目录', '目录\\子目录'])
def test_rejects_invalid_relative_paths(path):
    with pytest.raises(ValueError):
        backend.relative_path(path)
