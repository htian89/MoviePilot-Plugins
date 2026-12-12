"""生成 qBittorrent 分类预览并应用用户确认的变更。"""

import hashlib
import json
import re
from collections import defaultdict
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal

from pydantic import BaseModel, Field

MediaKind = Literal['movie', 'tv', 'music']
MEDIA_TYPES = {'movie': '电影', 'tv': '电视剧', 'music': '音乐'}
DEFAULTS = {
    'movie': ('动画电影', '华语电影', '外语电影', '未分类'),
    'tv': ('国漫', '日番', '其他动画', '纪录片', '儿童', '综艺', '国产剧', '欧美剧', '亚洲剧', '未分类'),
    'music': ('Album', 'Album/Compilation', 'EP', 'Single', '未分类'),
}
_INVALID_SEGMENT = re.compile(r'[\\<>:"|?*\x00-\x1f\x7f]')
_LEGACY_SHARE_LIMITS_API = re.compile(r'^v?5\.2(?:\.|$)')


class CategorySetting(BaseModel):
    kind: MediaKind
    path: str = Field(max_length=512)
    alias: str = Field(default='', max_length=512)
    enabled: bool = True
    custom: bool = False


class Profile(BaseModel):
    roots: dict[MediaKind, str] = Field(default_factory=dict)
    categories: list[CategorySetting] = Field(default_factory=list, max_length=300)


class ChangeRequest(BaseModel):
    downloader: str = Field(min_length=1, max_length=256)
    profile: Profile


class ApplyRequest(ChangeRequest):
    revision: str = Field(min_length=64, max_length=64)
    updates: list[str] = Field(default_factory=list, max_length=300)


def relative_path(value: str) -> str:
    parts = [part.strip() for part in value.strip().split('/')]
    if any(not part or part in {'.', '..'} or _INVALID_SEGMENT.search(part) for part in parts):
        raise ValueError('分类路径须由有效目录名组成，使用 / 分隔多级目录。')
    return '/'.join(parts)


def _root_path(value: str):
    # The qB instance can be on another host and use a different path syntax.
    path = PurePosixPath(value) if value.startswith('/') and not value.startswith('//') else PureWindowsPath(value)
    if not path.is_absolute() or '..' in path.parts or any(ord(char) < 32 for char in value):
        raise ValueError('下载根目录须填写 qBittorrent 可见的绝对路径，且不能包含上级目录。')
    return path


def validate_profile(profile: Profile) -> Profile:
    roots = {}
    for kind, root in profile.roots.items():
        if root.strip():
            roots[kind] = _root_path(root.strip()).as_posix()
    categories = []
    seen = set()
    for category in profile.categories:
        path = relative_path(category.path)
        key = (category.kind, path)
        if key in seen:
            raise ValueError(f'{MEDIA_TYPES[category.kind]}分类「{path}」重复。')
        seen.add(key)
        alias = relative_path(category.alias) if category.alias.strip() else ''
        categories.append(category.model_copy(update={'path': path, 'alias': alias}))
    return Profile(roots=roots, categories=categories)


def category_catalog(policy=None) -> list[dict]:
    catalog = {
        (kind, path): {
            'kind': kind, 'path': path, 'name': 'Album / Compilation' if path == 'Album/Compilation' else path,
            'source': '内置', 'enabled': True,
        }
        for kind, paths in DEFAULTS.items() for path in paths
    }
    kinds = {label: kind for kind, label in MEDIA_TYPES.items()}
    for category in policy.categories if policy is not None else ():
        kind = kinds.get(category.media_type)
        if not kind or not category.path:
            continue
        try:
            path = relative_path('/'.join(category.path))
        except ValueError:
            continue
        key = (kind, path)
        catalog[key] = {
            'kind': kind, 'path': path, 'name': category.name, 'source': '内置' if key in catalog else 'MoviePilot',
            'enabled': key in catalog or category.enabled,
        }
    return list(catalog.values())


def _same_path(current: str, target: str) -> bool:
    if not current:
        return False
    path = _root_path(target)
    return type(path)(current) == path


def _has_share_limits(category: dict) -> bool:
    # qBittorrent 5.2 uses -2 for inherited limits and replaces these options on edit.
    limit_keys = ('ratio_limit', 'seeding_time_limit', 'inactive_seeding_time_limit')
    return any(category.get(key, -2) != -2 for key in limit_keys) or (
        category.get('share_limit_action', 'Default') != 'Default'
    )


def preview(profile: Profile, catalog: list[dict], current: dict, *, downloader: str,
            relocation: bool | None, version: str = '') -> dict:
    selected = {(row['kind'], row['path']): row for row in catalog}
    for category in profile.categories:
        key = (category.kind, category.path)
        if key not in selected and not category.custom:
            continue
        entry = selected.get(key, {'name': category.path, 'source': '自定义'})
        selected[key] = {**entry, **category.model_dump()}

    rows = []
    targets = defaultdict(list)
    legacy_share_limits = bool(_LEGACY_SHARE_LIMITS_API.match(version))
    for (kind, path), category in selected.items():
        alias = category.get('alias') or path
        root = profile.roots.get(kind)
        target = _root_path(root).joinpath(*path.split('/')).as_posix() if root else ''
        exists = alias in current
        before = (current.get(alias) or {}).get('savePath') or ''
        row = {'kind': kind, 'path': path, 'name': alias, 'current': before, 'target': target}
        if not category['enabled']:
            row['status'] = 'disabled'
        elif not target:
            row['status'] = 'missing_root'
        else:
            row['status'] = 'unchanged' if _same_path(before, target) else 'update' if exists else 'create'
            targets[alias].append(row)
        rows.append(row)

    for alias, entries in targets.items():
        if any(not _same_path(entry['target'], entries[0]['target']) for entry in entries[1:]):
            for entry in entries:
                entry.update(status='conflict', message='同名分类对应多个保存路径，请设置不同的 qB 分类名。')
        elif legacy_share_limits and entries[0]['status'] == 'update' and _has_share_limits(current[alias]):
            for entry in entries:
                entry.update(status='unsupported_update', message='此 qB 版本的接口更新会重置自定义做种限制，请在 qB 客户端中修改。')

    snapshot = {'downloader': downloader, 'rows': rows, 'relocation': relocation, 'version': version}
    revision = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {**snapshot, 'revision': revision}


def apply_changes(client, rows: list[dict], updates: set[str], version: str) -> list[dict]:
    results = []
    handled = set()
    # qB can implicitly create parent categories when creating a child category.
    for row in sorted(rows, key=lambda item: item['name'].count('/')):
        name, status = row['name'], row['status']
        if name in handled or (status != 'create' and not (status == 'update' and name in updates)):
            continue
        handled.add(name)
        target = row['target']
        try:
            if status == 'create':
                client.torrents_create_category(name=name, save_path=target)
            else:
                existing = client.torrents_categories().get(name)
                if (existing is None or (existing.get('savePath') or '') != row['current']
                        or (_LEGACY_SHARE_LIMITS_API.match(version) and _has_share_limits(existing))):
                    results.append({**row, 'status': 'unverified', 'message': '分类在应用前发生变化，请重新预览。'})
                    continue
                incomplete_path = existing.get('download_path')
                options = {}
                if isinstance(incomplete_path, str):
                    options = {'enable_download_path': True, 'download_path': incomplete_path}
                elif incomplete_path is False:
                    options = {'enable_download_path': False}
                client.torrents_edit_category(name=name, save_path=target, **options)
        except Exception:
            # A timed-out request may already have succeeded. Read qB before reporting the result.
            pass
        try:
            current = client.torrents_categories()
            observed = (current.get(name) or {}).get('savePath') or ''
            matched = _same_path(observed, target)
        except Exception:
            results.append({**row, 'status': 'unverified', 'message': '读取 qB 分类失败，刷新预览可重新核对。'})
            continue
        results.append({**row, 'status': 'applied' if matched else 'failed', 'current': observed})
    return results
