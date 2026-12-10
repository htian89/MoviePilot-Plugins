"""Inspect and manage accepted torrents on their original downloader."""
from collections.abc import Mapping, Sequence
from datetime import datetime
import hashlib
import json
import re
import time
from typing import NamedTuple


_HASH = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?')
_MISSING = ('missing', '下载器中未找到完整哈希匹配的任务')


class ManualRemovalConflict(ValueError):
    """The live task cannot be safely identified as the requested history entry."""


class _ManualTask(NamedTuple):
    selector: str
    added_at: int | None
    transmission_id: int | None
    name: str | None
    save_path: str | None


def _submission_second(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError
        return int(instant.timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        raise ManualRemovalConflict('无法核对历史记录中的提交时间') from None


def _qb_full_hashes(task_hash, v1, v2):
    # Pure v2 torrents can use a 40-character prefix as their action key.
    declared = {alias for alias in (v1, v2) if alias.strip('0')}
    if any(alias in declared and (len(alias) != length or not _HASH.fullmatch(alias))
           for alias, length in ((v1, 40), (v2, 64))):
        raise ManualRemovalConflict('下载器返回了无效的完整种子哈希')
    if declared and task_hash not in declared and task_hash != v2[:40]:
        raise ManualRemovalConflict('下载器任务标识与完整种子哈希不符')
    return declared or {task_hash}


def _qb_state(row):
    state = row['state']
    if state == 'missingFiles':
        return 'error', 'qBittorrent 找不到任务文件，请检查文件和下载目录'
    if state == 'error':
        return 'error', 'qBittorrent 报告任务错误，请检查文件、磁盘空间和权限'
    if state in ('checkingDL', 'checkingUP', 'checkingResumeData'):
        return 'checking', 'qBittorrent 正在校验或等待校验文件'
    if state not in ('pausedDL', 'pausedUP', 'stoppedDL', 'stoppedUP', 'uploading', 'downloading',
                     'queuedUP', 'queuedDL', 'stalledUP', 'stalledDL', 'forcedUP', 'forcedDL',
                     'allocating', 'metaDL', 'forcedMetaDL', 'moving'):
        return None
    if row['progress'] >= 1:
        return 'done', '下载已完成'
    if state in ('pausedDL', 'pausedUP', 'stoppedDL', 'stoppedUP'):
        return 'paused', '任务已暂停'
    return 'active', '任务未报告传输错误'


def _tr_state(row):
    if row.status in ('check pending', 'checking'):
        return 'checking', 'Transmission 正在校验或等待校验文件'
    if row.error == 3:
        return 'error', 'Transmission 报告本地错误，请检查文件、磁盘空间和权限'
    if row.error not in (0, 1, 2) or row.status not in ('stopped', 'download pending', 'downloading',
                                                        'seed pending', 'seeding'):
        return None
    if row.percent_done >= 1:
        return 'done', '下载已完成'
    if row.status == 'stopped':
        return 'paused', '任务已暂停'
    return 'active', '任务未报告本地传输错误'


def _statistics(kind, row):
    if kind == 'qbittorrent':
        size = row.get('total_size')
        if type(size) is not int or size <= 0:
            size = row.get('size')
        seeders, leechers = row.get('num_complete'), row.get('num_incomplete')
    else:
        size = row.fields.get('totalSize')
        # Multiple trackers can report the same peers.
        trackers = row.fields.get('trackerStats') or []

        def largest(field):
            counts = (tracker.get(field) for tracker in trackers if isinstance(tracker, dict))
            return max((n for n in counts if type(n) is int and n >= 0), default=None)

        seeders, leechers = largest('seederCount'), largest('leecherCount')
    return {key: value for key, value in (('size', size), ('seeders', seeders), ('leechers', leechers))
            if type(value) is int and value >= (1 if key == 'size' else 0)}


class TransferClient:
    def __init__(self, service_helper):
        self.services = service_helper

    def _service(self, downloader):
        try:
            service = self.services.get_service(name=downloader)
            if not service or service.name != downloader or not service.config.enabled:
                raise ValueError
            return service
        except Exception:
            raise RuntimeError('无法读取下载器任务状态，请检查下载器连接') from None

    def _lookup(self, downloader, requested, *, statistics=False, expiry=False, content=False, manual=False,
                service_key=None, client_type=None, size_policy=False):
        """Read exactly matched tasks, requesting tracker statistics only for a notification."""
        wanted = {value.lower() for value in requested if isinstance(value, str) and _HASH.fullmatch(value.lower())}
        if not wanted:
            return None, None, {}
        # Both APIs use a 40-character lookup key. A truncated v2 key selects
        # candidates only: require a complete returned identity before recovery.
        query = sorted({value[:40] for value in wanted})
        full_v2 = {value for value in wanted if len(value) == 64}
        single = manual or size_policy
        try:
            service = self._service(downloader)
            if service_key:
                from .engine import downloader_service_key
                if downloader_service_key(service) != service_key:
                    raise ManualRemovalConflict('历史记录中的下载器连接与当前配置不符')
            kind = service.type
            if client_type is not None and kind != client_type:
                raise ManualRemovalConflict('历史记录中的下载器类型与当前配置不符')
            if kind == 'qbittorrent':
                client = service.instance.qbc
                options = {'requests_args': {'timeout': 2}} if statistics or single else {}
                rows = client.torrents_info(torrent_hashes=query, **options)
            elif kind == 'transmission':
                client = service.instance.trc
                fields = (['hashString', 'totalSize', 'trackerStats'] if statistics
                          else ['hashString', 'status', 'error', 'percentDone'])
                if size_policy:
                    fields = ['hashString', 'addedDate', 'status', 'totalSize', 'metadataPercentComplete']
                if manual:
                    fields = ['hashString', 'addedDate', 'id', 'name', 'downloadDir']
                if expiry:
                    fields.extend(['addedDate', 'doneDate'])
                if content:
                    fields.extend(['addedDate', 'downloadDir', 'name'])
                options = {'timeout': 2} if statistics or single else {}
                rows = client.get_torrents(ids=query, arguments=fields, **options)
            else:
                raise ValueError
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
                raise ValueError
            if single and len(rows) > 1:
                raise ManualRemovalConflict('下载器返回了多个候选任务，无法确认要移除的任务')
            matched = {}
            for row in rows:
                if kind == 'qbittorrent':
                    task_hash = row['hash'].lower()
                    v1, v2 = (row.get('infohash_v1') or '').lower(), (row.get('infohash_v2') or '').lower()
                    aliases = {task_hash, v1, v2}
                    if single:
                        aliases = _qb_full_hashes(task_hash, v1, v2)
                else:
                    task_hash = row.hash_string.lower()
                    aliases = {task_hash}
                if manual:
                    if wanted.isdisjoint(aliases) or not _HASH.fullmatch(task_hash):
                        raise ManualRemovalConflict('下载器返回的任务与完整种子哈希不符')
                    if kind == 'qbittorrent':
                        target = _ManualTask(task_hash, row.get('added_on'), None, row.get('name'), row.get('save_path'))
                    else:
                        # Transmission can reuse numeric IDs after a restart. Only use the ID
                        # to detect replacement, and mutate by the verified hash selector.
                        if type(row.id) is not int or row.id <= 0:
                            raise ManualRemovalConflict('无法确认 Transmission 任务编号')
                        target = _ManualTask(task_hash[:40], row.fields.get('addedDate'), row.id,
                                             row.fields.get('name'), row.fields.get('downloadDir'))
                    digest, = wanted
                    matched[digest] = target
                    continue
                if not _HASH.fullmatch(task_hash):
                    raise ValueError
                if full_v2 and not any(len(alias) == 64 for alias in aliases):
                    for value in full_v2:
                        if value.startswith(task_hash):
                            matched.setdefault(value, (None, None))
                for identity in wanted.intersection(aliases):
                    if expiry or content or size_policy:
                        info = row
                    elif statistics:
                        info = _statistics(kind, row)
                    else:
                        info = _qb_state(row) if kind == 'qbittorrent' else _tr_state(row)
                    matched[identity] = task_hash, info
            if size_policy and rows and not matched:
                raise ManualRemovalConflict('下载器返回的任务与完整种子哈希不符')
            return service, client, matched
        except ManualRemovalConflict:
            raise
        except Exception:
            raise RuntimeError('无法读取下载器任务状态，请检查下载器连接') from None

    @staticmethod
    def _name_candidates(service, prefixes, single):
        """Index candidate rows by the selectors actually sent to this daemon."""
        query = sorted(prefixes)
        try:
            if service.type == 'qbittorrent':
                rows = service.instance.qbc.torrents_info(torrent_hashes=query, requests_args={'timeout': 2})
            elif service.type == 'transmission':
                rows = service.instance.trc.get_torrents(ids=query, arguments=['hashString', 'name', 'addedDate'], timeout=2)
            else:
                raise ValueError
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
                raise ValueError
        except Exception:
            raise RuntimeError('无法读取下载器任务状态，请检查下载器连接') from None
        if single and len(rows) > 1:
            return dict.fromkeys(prefixes)
        candidates = {}
        for row in rows:
            if service.type == 'qbittorrent':
                if not isinstance(row, Mapping):
                    continue
                raw = [row.get('hash'), row.get('infohash_v1'), row.get('infohash_v2')]
                fields, added_field = row, 'added_on'
            else:
                try:
                    raw = [row.hash_string]
                except (AttributeError, KeyError, TypeError):
                    continue
                fields, added_field = getattr(row, 'fields', None), 'addedDate'
            hashes = [value.lower() if isinstance(value, str) else '' for value in raw]
            keys = prefixes.intersection(h[:40] for h in hashes if _HASH.fullmatch(h))
            candidate = None
            if (keys and isinstance(fields, Mapping) and _HASH.fullmatch(hashes[0])
                    and all(value is None or isinstance(value, str) for value in raw)):
                try:
                    aliases = _qb_full_hashes(*hashes) if service.type == 'qbittorrent' else {hashes[0]}
                    candidate = aliases, fields.get('name'), fields.get(added_field)
                except ManualRemovalConflict:
                    pass
            for key in keys:
                candidates[key] = None if key in candidates else candidate
        return candidates

    @staticmethod
    def _verified_name(candidate, digest, added_at, submitted_at):
        from .engine import safe_task_name
        if candidate is None:
            return {'status': 'unavailable'}
        aliases, name, live_added = candidate
        if digest not in aliases:
            if len(digest) == 64 and digest[:40] in aliases:
                return {'status': 'unavailable'}
            return {'status': 'missing'}
        if added_at is not None:
            if type(added_at) is not int or type(live_added) is not int or live_added <= 0:
                return {'status': 'unavailable'}
            if live_added != added_at:
                return {'status': 'missing'}
        elif submitted_at and type(live_added) is int and live_added > 0:
            try:
                if live_added > _submission_second(submitted_at):
                    return {'status': 'missing'}
            except ManualRemovalConflict:
                pass  # Legacy records can lack a usable submission time.
        name = safe_task_name(name)
        if not name:
            return {'status': 'unavailable'}
        return {'status': 'present', 'name': name}

    def _history_name_results(self, downloader, targets, *, single=False):
        from .engine import downloader_service_key
        if not isinstance(downloader, str) or not downloader.strip():
            return {}
        eligible = []
        for record_id, target in targets.items():
            if target is None:
                continue
            value = target.get('torrent_hash')
            digest = value.strip().lower() if isinstance(value, str) else ''
            if _HASH.fullmatch(digest):
                eligible.append((record_id, target, digest))
        if not eligible:
            return {}
        service = self._service(downloader)
        endpoint = downloader_service_key(service)
        eligible = [(record_id, target, digest) for record_id, target, digest in eligible
                    if target.get('client_type') in (None, service.type)
                    and target.get('service_key') in (None, '', endpoint)]
        if not eligible:
            return {}
        candidates = self._name_candidates(service, {digest[:40] for _, _, digest in eligible}, single)
        results = {}
        for record_id, target, digest in eligible:
            key = digest[:40]
            if key in candidates:
                results[record_id] = self._verified_name(candidates[key], digest, target.get('added_at'),
                                                         target.get('submitted_at'))
            else:
                results[record_id] = {'status': 'missing'}
        return results

    def history_task_name(self, downloader, digest, *, added_at=None, client_type=None, service_key=None, submitted_at=None):
        """Read the live display name without requiring a deletion receipt or a save path."""
        target = dict(torrent_hash=digest, added_at=added_at, client_type=client_type, service_key=service_key,
                      submitted_at=submitted_at)
        return self._history_name_results(downloader, {None: target}, single=True).get(None, {'status': 'unavailable'})

    def history_task_names(self, downloader, targets):
        """Read names for up to 100 history records on one downloader in one request."""
        if len(targets) > 100:
            raise ValueError('每次最多核对 100 条历史记录')
        by_id = {}
        for target in targets:
            record_id = target.get('id') if isinstance(target, Mapping) else None
            if type(record_id) is int and record_id > 0:
                by_id[record_id] = None if record_id in by_id else target
        results = self._history_name_results(downloader, by_id)
        return {record_id: result['name'] for record_id, result in results.items() if result['status'] == 'present'}

    def _size_target(self, downloader, digest, added_at, client_type, service_key):
        if (not isinstance(digest, str) or not _HASH.fullmatch(digest.lower())
                or type(added_at) is not int or added_at <= 0 or not service_key
                or client_type not in ('qbittorrent', 'transmission')):
            return 'changed', None, None, None
        digest = digest.lower()
        try:
            _, client, matched = self._lookup(downloader, [digest], size_policy=True,
                                              client_type=client_type, service_key=service_key)
        except ManualRemovalConflict:
            return 'changed', None, None, None
        if digest not in matched:
            return 'missing', None, None, None
        selector, row = matched[digest]
        if row is None:
            return 'waiting', None, None, None

        if client_type == 'qbittorrent':
            birth = row.get('added_on')
            state = row.get('state')
            stopped = state in ('pausedDL', 'pausedUP', 'stoppedDL', 'stoppedUP')
            active = state in ('downloading', 'uploading', 'queuedDL', 'queuedUP', 'stalledDL', 'stalledUP',
                               'forcedDL', 'forcedUP', 'allocating', 'moving', 'checkingDL', 'checkingUP')
            size = row.get('total_size', row.get('size'))
        else:
            birth = row.fields.get('addedDate')
            state = row.status
            stopped = state == 'stopped'
            active = state in ('download pending', 'downloading', 'seed pending', 'seeding', 'check pending', 'checking')
            size = row.fields.get('totalSize') if row.fields.get('metadataPercentComplete') == 1 else None

        if type(birth) is not int or birth <= 0:
            return 'waiting', None, None, None
        if birth != added_at:
            return 'changed', None, None, None
        if type(size) is not int or size <= 0:
            size = None
        if stopped:
            return 'paused', size, client, selector
        if not active or size is None:
            return 'waiting', None, None, None
        return 'active', size, client, selector

    def size_observation(self, downloader, digest, *, added_at, client_type, service_key):
        """Read the size and run state of the same task originally created for this feed."""
        state, size, _, _ = self._size_target(downloader, digest, added_at, client_type, service_key)
        return state, size

    def pause_large(self, downloader, digest, *, added_at, client_type, service_key, limit_bytes, authorize):
        """Recheck the receipt and size before consuming the one-time permission to pause."""
        state, size, client, selector = self._size_target(downloader, digest, added_at, client_type, service_key)
        if state == 'paused':
            return 'already_paused'
        if state != 'active':
            return state
        if size <= limit_bytes:
            return 'not_needed'
        if client_type == 'qbittorrent':
            version = tuple(int(n) for n in client.app_web_api_version().split('.')[:2])
            verb = 'stop' if version >= (2, 11) else 'pause'
        if not authorize():
            return 'waiting'
        try:
            if client_type == 'qbittorrent':
                # The SDK's high-level pause retries ambiguous writes.
                reply = client._request('post', 'torrents', verb, data={'hashes': selector},
                                        requests_args={'allow_redirects': False})
                if reply.status_code != 200 or reply.text.strip().lower() not in ('', 'ok.', 'ok'):
                    raise ValueError
            else:
                client.stop_torrent(ids=selector[:40])
        except Exception:
            raise RuntimeError('下载器未确认暂停请求') from None
        return 'paused'

    @staticmethod
    def _expiry_state(kind, row, expected_added, cutoff, client_type):
        if kind != client_type:
            return 'detached'
        if kind == 'qbittorrent':
            added, completed = row.get('added_on'), row.get('completion_on')
            finished = (row.get('progress') == 1 and row.get('state') in
                        ('uploading', 'stalledUP', 'forcedUP', 'queuedUP', 'pausedUP', 'stoppedUP'))
        else:
            added, completed = row.fields.get('addedDate'), row.fields.get('doneDate')
            finished = (row.percent_done == 1 and row.error in (0, 1, 2)
                        and row.status in ('seeding', 'seed pending', 'stopped'))
        if type(added) is int and added > 0:
            if added != expected_added:
                return 'detached'
            if finished and type(completed) is int and added <= completed <= cutoff:
                return 'due'
        return 'pending'

    def expiry_states(self, downloader, tasks, cutoff):
        """Compare the recorded birth time with exact hashes returned by the original downloader."""
        service, _, matched = self._lookup(downloader, tasks, expiry=True)
        states = {}
        for digest, (added, client_type) in tasks.items():
            if digest not in matched:
                states[digest] = 'detached'
                continue
            _, row = matched[digest]
            if row is not None:
                states[digest] = self._expiry_state(service.type, row, added, cutoff, client_type)
        return states

    def remove_expired(self, downloader, digest, added, cutoff, current, *, client_type):
        service, client, matched = self._lookup(downloader, [digest], expiry=True)
        task_hash, row = matched.get(digest, (None, None))
        if row is None or self._expiry_state(service.type, row, added, cutoff, client_type) != 'due' or not current():
            return False
        self._remove(service.type, client, task_hash)
        return True

    @staticmethod
    def _remove(kind, client, selector, *, delete_files=False):
        if kind == 'qbittorrent':
            data = {'hashes': selector, 'deleteFiles': 'true' if delete_files else 'false'}
            reply = client._request('post', 'torrents', 'delete', data=data,
                                    requests_args={'allow_redirects': False})
            if reply.status_code != 200 or reply.text.strip().lower() not in ('', 'ok.', 'ok'):
                raise RuntimeError('qBittorrent 未确认移除任务')
        else:
            client.remove_torrent(ids=selector, delete_data=delete_files)

    def _history_task(self, downloader, digest, added_at, client_type, submitted_at, started_at, service_key,
                      *, preview):
        if not isinstance(digest, str) or not _HASH.fullmatch(digest.lower()):
            raise ManualRemovalConflict('种子哈希无效')
        digest = digest.lower()
        service, client, matched = self._lookup(downloader, [digest], manual=True, service_key=service_key)
        if client_type is not None and client_type != service.type:
            raise ManualRemovalConflict('历史记录中的下载器类型与当前配置不符')
        task = matched.get(digest)
        if task is None:
            return service, client, None
        live_added = task.added_at
        if type(live_added) is not int or live_added <= 0:
            raise ManualRemovalConflict('无法核对下载器任务的添加时间')
        if added_at is not None:
            if type(added_at) is not int or live_added != added_at:
                raise ManualRemovalConflict('下载器中的任务已被替换，已保留当前任务')
        else:
            submitted = _submission_second(submitted_at)
            if live_added > submitted:
                raise ManualRemovalConflict('下载器任务晚于本次提交，已保留当前任务')
            if not preview:
                started = submitted if started_at is None else _submission_second(started_at)
                if live_added < max(started, submitted - 120):
                    raise ManualRemovalConflict('下载器任务的添加时间与本次提交不符，已保留当前任务')
        return service, client, task

    @staticmethod
    def _removal_preview(service, digest, task):
        from .engine import downloader_service_key
        endpoint = downloader_service_key(service)
        if not endpoint:
            raise ManualRemovalConflict('无法核对下载器连接地址，请检查下载器配置')
        if task and not all(isinstance(value, str) and value.strip() for value in (task.name, task.save_path)):
            raise ManualRemovalConflict('下载器未返回可核对的任务名称和保存目录')
        status = 'present' if task else 'missing'
        identity = [endpoint, service.type, service.name, digest.lower(), status, task]
        token = hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
        preview = {'status': status, 'name': task.name if task else '', 'save_path': task.save_path if task else '',
                   'added_at': task.added_at if task else None, 'confirmation': token}
        return preview, endpoint

    def preview_history_task(self, downloader, digest, *, added_at=None, client_type=None, service_key=None,
                             submitted_at=None, started_at=None):
        """Read a live downloader target for the administrator to identify before removal."""
        service, _, task = self._history_task(downloader, digest, added_at, client_type, submitted_at,
                                              started_at, service_key, preview=True)
        preview, _ = self._removal_preview(service, digest, task)
        return preview

    def remove_history_task(self, downloader, digest, *, delete_files, added_at=None, client_type=None,
                            submitted_at=None, started_at=None, service_key=None, confirmation=None):
        """Remove one verified or explicitly identified task and confirm its disappearance."""
        if type(delete_files) is not bool:
            raise ManualRemovalConflict('文件删除选项无效')
        service, client, original = self._history_task(downloader, digest, added_at, client_type, submitted_at,
                                                      started_at, service_key, preview=confirmation is not None)
        if confirmation is not None:
            preview, service_key = self._removal_preview(service, digest, original)
            if confirmation != preview['confirmation']:
                raise ManualRemovalConflict('下载器中的任务已变化，请重新核对删除目标')
        if original is None:
            return 'missing'
        kind = service.type
        digest = digest.lower()
        try:
            self._remove(kind, client, original.selector, delete_files=delete_files)
        except Exception:
            raise RuntimeError('下载器未确认移除请求，请检查下载器中的任务') from None

        for attempt in range(3):
            if attempt:
                time.sleep(0.25)
            observed_service, observed_client, matched = self._lookup(downloader, [digest], manual=True, service_key=service_key)
            if observed_client is not client or observed_service.type != kind:
                raise RuntimeError('下载器连接已变更，无法确认原任务的移除结果')
            if not matched:
                return 'removed'
            if matched[digest] != original:
                raise ManualRemovalConflict('下载器中的任务已被替换，请核对移除结果')
        raise RuntimeError('移除请求已发送，下载器仍显示该任务，请稍后核对')

    def _content_observations(self, downloader, tasks):
        from .missing_content import observe_content
        service, client, matched = self._lookup(downloader, tasks, content=True)
        for digest, (added, kind, baseline) in tasks.items():
            task_hash, row = matched.get(digest, (None, None))
            if digest not in matched:
                observation = ('detached', None)
            elif row is None:
                observation = ('unknown', None)
            else:
                observation = observe_content(service, client, task_hash, row, digest, added, kind, baseline)
            yield digest, observation, client, task_hash, row

    def content_states(self, downloader, tasks):
        """Observe original tasks in one daemon lookup and return evidence for persistence."""
        return {digest: observation for digest, observation, *_ in self._content_observations(downloader, tasks)}

    def remove_missing(self, downloader, digest, added, baseline, current, *, client_type):
        tasks = {digest: (added, client_type, baseline)}
        _, observation, client, task_hash, _ = next(self._content_observations(downloader, tasks))
        if not baseline or observation != ('missing', baseline) or not current():
            return False
        self._remove(client_type, client, task_hash)
        return True

    def statistics(self, downloader, torrent_hash, *, on_partial=None):
        service, client, matched = self._lookup(downloader, [torrent_hash], statistics=True)
        task_hash, stats = matched.get(torrent_hash.lower(), (None, None))
        if not task_hash or stats is None:
            return {}
        if service.type != 'qbittorrent':
            return stats
        # The torrent summary may show 0/0 before the tracker has replied.
        missing = {key: field for key, field in (('seeders', 'num_seeds'), ('leechers', 'num_leeches'))
                   if not stats.get(key)}
        if not missing:
            return stats
        for key in missing:
            stats.pop(key, None)
        if on_partial and on_partial(stats):
            return stats
        try:
            trackers = client.torrents_trackers(torrent_hash=task_hash, requests_args={'timeout': 2})
        except Exception:
            return stats
        for tracker in trackers:
            if tracker.get('status') != 2 or not tracker.get('url', '').startswith(
                    ('http://', 'https://', 'udp://', 'ws://', 'wss://')):
                continue
            for key, field in missing.items():
                count = tracker.get(field)
                if type(count) is int and count >= 0:
                    stats[key] = max(stats.get(key, 0), count)
        return stats

    def inspect(self, downloader, hashes):
        requested = list(hashes)
        _, _, matched = self._lookup(downloader, requested)
        observations = {}
        for value in requested:
            _, state = matched.get(str(value).lower(), (None, _MISSING))
            if state is not None:
                observations[value] = state
        return observations

    def recover(self, downloader, torrent_hash, *, current=lambda: True):
        service, client, matched = self._lookup(downloader, [torrent_hash])
        task_hash, state = matched.get(str(torrent_hash).lower(), (None, _MISSING))
        if not state or state[0] != 'error':
            raise RuntimeError('未找到完整哈希匹配且仍然出错的任务')
        if not current():
            return
        try:
            if service.type == 'qbittorrent':
                # The public recheck method retries ambiguous POST failures.
                reply = client._request('post', 'torrents', 'recheck', data={'hashes': task_hash},
                                        requests_args={'allow_redirects': False})
                if reply.status_code != 200 or reply.text.strip().lower() not in ('', 'ok.', 'ok'):
                    raise ValueError
            else:
                # stopped + local error also occurs on manually paused torrents.
                # Verification preserves Transmission's saved run/stop intent.
                client.verify_torrent(ids=task_hash)
        except Exception:
            raise RuntimeError('下载器未确认文件校验请求') from None
