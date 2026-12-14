"""Submit RSS torrents through the named MoviePilot downloader service."""
import asyncio
import base64
import json
import logging
from pathlib import Path
import posixpath
import re
import time
import zlib
from uuid import uuid4
from urllib.parse import parse_qs, urljoin, urlsplit

from .engine import (
    CreatedTask, ExistingTask, SubmissionRejected, _magnet_hash, _rss_number, _web_origin, downloader_service_key, safe_task_name,
)


_MAX_METAINFO_BYTES = 20 * 1024 * 1024
_FAVORITE_CHUNK_SIZE = 64 * 1024
_FAVORITE_FETCH_TIMEOUT = 90
_REDIRECT_CODES = (301, 302, 303, 307, 308)


def _torrent_hash(content):
    if isinstance(content, str) and urlsplit(content).scheme.lower() == 'magnet':
        return _magnet_hash(content)

    try:
        from app.domain.torrent import download_hashes
    except ImportError:
        from app.application.torrent.download import TorrentHelper
        return TorrentHelper.get_torrent_hash(content)
    hashes = download_hashes(content)
    # MoviePilot includes the 40-character truncated v2 ID used by downloaders.
    # Prefer the v1 identity of hybrid torrents, matching their BTIH magnet.
    v2_hash = next((value for value in hashes if len(value) == 64), None)
    return next((value for value in hashes if len(value) == 40
                 and (not v2_hash or value != v2_hash[:40])), v2_hash)


def _https_origin(url):
    if not isinstance(url, str) or re.search(r'[\\\x00-\x20]', url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != 'https' or not parts.hostname or parts.username is not None or '%' in parts.netloc:
            return None
        return parts.hostname, 443 if parts.port is None else parts.port
    except ValueError:
        return None


def _enclosure_request_failure(status):
    if isinstance(status, int) and 100 <= status <= 599:
        return SubmissionRejected.known(f'种子链接返回 HTTP {int(status)}，未提交下载请求')
    return SubmissionRejected.known('获取种子失败，未提交下载请求')


def site_by_origin(url):
    """Match the configured URL even when the indexed domain is its parent."""
    origin = _web_origin(url)
    if not origin:
        return None, None
    try:
        from app.db.oper.site import SiteOper
        from app.domain.site import is_valid_http_header_value

        fallback = None
        for site in SiteOper().list():
            if _web_origin(site.url) != origin:
                continue
            if site.ua and is_valid_http_header_value(site.ua):
                return site, site.ua
            if fallback is None:
                fallback = site
        return fallback, None
    except Exception:
        logging.getLogger(__name__).warning('读取站点配置失败，本次使用默认浏览器标识')
        return None, None


def _enclosure_site_options(url, trusted, use_site_ua=False):
    if trusted and _https_origin(url) == trusted:
        if use_site_ua:
            site, ua = site_by_origin(url)
            if site and _https_origin(site.url) == trusted and (site.cookie or ua):
                return {'cookies': site.cookie, 'ua': ua, 'verify': True}
            return {}
        from app.db.oper.site import SiteOper
        site = SiteOper().get_by_domain(trusted[0])
        if site and _https_origin(site.url) == trusted and (site.cookie or site.ua):
            return {'cookies': site.cookie, 'ua': site.ua, 'verify': True}
    return {}


def _fetch_content(url, proxy, feed_url=None, *, use_site_ua=False):
    from app.sdk.config import settings
    from app.sdk.network import RequestUtils

    options = {'timeout': 60 if use_site_ua else 30, 'proxies': settings.PROXY if proxy else None}
    trusted = _https_origin(feed_url)
    site_options = _enclosure_site_options(url, trusted, use_site_ua)

    # Requests cookies constructed from a string have no domain restriction.
    # Inspect each authenticated redirect before sending another GET.
    for _ in range(31):
        request = RequestUtils(**options, **site_options)
        response = request.get_res(url=url, allow_redirects=not site_options, raise_exception=True)
        if (not site_options or response is None or response.status_code not in _REDIRECT_CODES
                or not response.headers.get('Location')):
            break
        url = urljoin(url, response.headers['Location'])
        if _https_origin(url) != trusted:
            site_options = {}
    else:
        raise SubmissionRejected.known('种子链接重定向次数过多，未提交下载请求')
    if response is None or response.status_code != 200:
        raise _enclosure_request_failure(getattr(response, 'status_code', None))
    if not response.content:
        raise SubmissionRejected.known('种子链接返回空内容，未提交下载请求')
    if len(response.content) > _MAX_METAINFO_BYTES:
        raise SubmissionRejected.known('种子内容超过 20 MiB，未提交下载请求')
    return response.content


def _fetch_favorite_content(url, proxy, feed_url, *, use_site_ua=False):
    """Fetch an enclosure on the synchronous favorite cache worker."""
    from app.sdk.config import settings

    trusted = _https_origin(feed_url)
    site_options = _enclosure_site_options(url, trusted, use_site_ua)
    stream = _stream_favorite_content(url, settings.PROXY if proxy else None, trusted, site_options,
                                      timeout=60 if use_site_ua else 30)
    return asyncio.run(asyncio.wait_for(stream, timeout=_FAVORITE_FETCH_TIMEOUT))


async def _stream_favorite_content(url, proxies, trusted, site_options, *, timeout=30):
    from app.sdk.network import AsyncRequestUtils

    for _ in range(31):
        scheme = urlsplit(url).scheme.lower()
        if scheme not in ('http', 'https'):
            return None
        proxy = proxies.get(scheme) if isinstance(proxies, dict) else proxies
        # A per-hop client closes its transport on this worker's loop and drops
        # every response cookie before we contact a redirect target.
        async with AsyncRequestUtils.create_sdk_client(proxy=proxy, timeout=timeout) as client:
            request = AsyncRequestUtils(client=client, **site_options)
            request.update_headers({'Accept-Encoding': 'identity'})
            async with request.get_stream(url, follow_redirects=False, raise_exception=True) as response:
                if response is None:
                    return None
                location = response.headers.get('Location')
                if response.status_code in _REDIRECT_CODES and location:
                    url = urljoin(url, location)
                    if _https_origin(url) != trusted:
                        site_options = {}
                    continue
                if response.status_code != 200:
                    return None
                return await _read_favorite_body(response)
    return None


def _favorite_decompressor(encoding, first_chunk):
    if encoding == 'gzip':
        return zlib.decompressobj(zlib.MAX_WBITS + 16)
    # HTTP deflate normally has an RFC 1950 header. Some trackers send raw
    # RFC 1951 data. aiter_raw supplies a full chunk unless this is the last.
    header = int.from_bytes(first_chunk[:2], 'big')
    wrapped = (len(first_chunk) >= 2 and first_chunk[0] & 15 == 8
               and first_chunk[0] <= 120 and header % 31 == 0)
    return zlib.decompressobj(zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS)


async def _read_favorite_body(response):
    length = response.headers.get('Content-Length')
    if length is not None and int(length) > _MAX_METAINFO_BYTES:
        return None
    encoding = response.headers.get('Content-Encoding', 'identity').strip().lower()
    if encoding not in ('identity', 'gzip', 'deflate'):
        return None

    wire_size = 0
    content = bytearray()
    decoder = None
    async for chunk in response.aiter_raw(chunk_size=_FAVORITE_CHUNK_SIZE):
        wire_size += len(chunk)
        if wire_size > _MAX_METAINFO_BYTES:
            return None
        if encoding == 'identity':
            content.extend(chunk)
            continue
        while True:
            if decoder is None or decoder.eof:
                if decoder is not None and encoding != 'gzip':
                    return None
                decoder = _favorite_decompressor(encoding, chunk)
            # Limit the decoder itself. Slicing an already expanded chunk can
            # allocate the entire expansion before the size check runs.
            room = _MAX_METAINFO_BYTES - len(content)
            chunk_limit = min(room + 1, _FAVORITE_CHUNK_SIZE)
            decoded = decoder.decompress(chunk, chunk_limit)
            if len(decoded) > room:
                return None
            content.extend(decoded)
            chunk = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
            if not chunk and (decoder.eof or len(decoded) < chunk_limit):
                break
    if not content or (decoder is not None and not decoder.eof):
        return None
    return bytes(content)


def _labels(value):
    return [tag.strip() for tag in (value or '').split(',') if tag.strip()]


def _same_path(actual, wanted):
    return bool(actual) and posixpath.normpath(str(actual)) == posixpath.normpath(str(wanted))


def _tracks_cleanup(feed):
    return feed.get('auto_remove_hours') or feed.get('remove_missing_content')


def _file_length(file):
    attributes = file.get('attr', '')
    if 'p' in attributes or 'l' in attributes:  # Padding and symlinks have no download payload.
        return 0
    length = file['length']
    if type(length) is not int or length < 0:
        raise ValueError
    return length


def _file_tree_length(tree):
    if not isinstance(tree, dict) or not tree:
        raise ValueError
    if '' in tree:
        if len(tree) != 1:
            raise ValueError
        return _file_length(tree[''])
    return sum(_file_tree_length(child) for child in tree.values())


def _metainfo_size(content):
    try:
        from torrentool.bencode import Bencode
        from torrentool.exceptions import BencodeDecodingError
    except ImportError:
        return None
    try:
        info = Bencode.decode(content)['info']
        if info.get('meta version') == 2:
            return _file_tree_length(info['file tree'])
        if 'files' in info:
            files = info['files']
            if not isinstance(files, list) or not files:
                return None
            return sum(_file_length(file) for file in files)
        return _file_length(info)
    except (BencodeDecodingError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _payload_size(content):
    if isinstance(content, str):
        lengths = parse_qs(urlsplit(content).query, keep_blank_values=True).get('xl', [])
        return _rss_number(lengths[0], minimum=1) if len(lengths) == 1 else None
    return _metainfo_size(content)


class DownloaderAdapter:
    def __init__(self, service_helper, fetch_content=None, hash_content=None):
        self.services = service_helper
        self.fetch_content = fetch_content
        self.hash_content = hash_content or _torrent_hash

    def submit(self, feed, item, url, *, claim_hash=None, expected_hash=None, metainfo=None, capture_receipt=False):
        try:
            service = self.services.get_service(name=feed['downloader'])
            if not service or not service.config or not service.config.enabled:
                raise SubmissionRejected.known('所选下载器未配置或未启用，未提交下载请求')
            name, kind = service.name, service.type
            if kind not in ('qbittorrent', 'transmission'):
                raise SubmissionRejected.known('所选下载器类型不受支持，请选择 qBittorrent 或 Transmission')
            attr = 'qbc' if kind == 'qbittorrent' else 'trc'
            client = getattr(service.instance, attr, None)
        except SubmissionRejected:
            raise
        except Exception:
            raise SubmissionRejected.known('无法读取所选下载器，未提交下载请求') from None
        if client is None:
            raise SubmissionRejected.known('所选下载器未连接，未提交下载请求')
        threshold = feed.get('pause_over_gib', 0) if expected_hash is None else 0
        service_key = downloader_service_key(service) if capture_receipt or threshold else None
        cleanup_enabled = bool(_tracks_cleanup(feed))
        if expected_hash is not None:
            if not isinstance(expected_hash, str) or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', expected_hash):
                raise SubmissionRejected.known('收藏缺少有效的种子哈希')
            try:
                if kind == 'qbittorrent':
                    row = self._find_qb(client, expected_hash)
                    aliases = {str(row.get(k, '')).lower() for k in ('hash', 'infohash_v1', 'infohash_v2')} if row else set()
                else:
                    row = self._find_tr(client, expected_hash)
                    aliases = {row.hash_string.lower()} if row else set()
            except Exception:
                raise SubmissionRejected.known('无法核对下载器已有任务，请稍后再试') from None
            if expected_hash in aliases:
                if claim_hash:
                    claim_hash(expected_hash)
                return ExistingTask(name, expected_hash)
        mapped = ''
        if feed.get('save_path'):
            try:
                mapped = service.module.normalize_path(Path(feed['save_path']), name)
            except Exception:
                mapped = None
            if not mapped:
                raise SubmissionRejected.known('下载目录映射失败，请检查下载器的路径映射配置')
        try:
            if metainfo is not None:
                if not isinstance(metainfo, bytes) or not 0 < len(metainfo) <= _MAX_METAINFO_BYTES:
                    raise SubmissionRejected.known('收藏的种子文件无效')
                content = metainfo
            elif urlsplit(url).scheme.lower() == 'magnet':
                content = 'magnet:' + url.split(':', 1)[1]
            elif self.fetch_content is None:
                content = _fetch_content(url, feed.get('proxy', False), feed.get('url'),
                                         use_site_ua=feed.get('use_site_ua', False))
            else:
                content = self.fetch_content(url, feed.get('proxy', False))
        except SubmissionRejected:
            raise
        except Exception as error:
            raise _enclosure_request_failure(getattr(getattr(error, 'response', None), 'status_code', None)) from None
        try:
            identity = self.hash_content(content)
        except Exception:
            identity = None
        if not isinstance(identity, str) or not re.fullmatch(r'[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?', identity):
            raise SubmissionRejected.known('无法解析种子哈希，请检查种子内容或磁力链接')
        torrent_hash = identity.lower()
        if expected_hash is not None and expected_hash != torrent_hash:
            raise SubmissionRejected.known('种子哈希与收藏不一致，未提交下载请求')
        if claim_hash is not None:
            claim_hash(torrent_hash)
        size, paused, pending_size = None, False, False
        if threshold:
            payload_size = _payload_size(content)
            size = _rss_number(item.get('size'), minimum=1) if payload_size is None else payload_size
            paused = size is not None and size > threshold * (1 << 30)
            # An RSS enclosure's length can describe the .torrent document itself.
            pending_size = payload_size is None and not paused
        verify_birth = capture_receipt or cleanup_enabled or pending_size
        submit = self._qb_submit if kind == 'qbittorrent' else self._tr_submit
        task_id, added, added_at, task_name = submit(
            client, feed, content, torrent_hash, str(mapped), verify_birth, paused)
        if not added:
            return ExistingTask(name, task_id)
        if type(added_at) is not int or added_at <= 0:
            added_at = None
        cleanup_verified = cleanup_enabled and added_at is not None
        if capture_receipt or cleanup_verified or paused or pending_size:
            reason = f'文件大小超过 {threshold} GiB，已暂停添加，请在下载器中手动开始' if paused else ''
            return CreatedTask(name, task_id, added_at if verify_birth else None, kind, service_key,
                               cleanup_verified=cleanup_verified, pause_reason=reason, size_check_pending=pending_size,
                               payload_size=_rss_number(size, minimum=0), task_name=task_name)
        return name, task_id

    def check_absent(self, downloader, digest):
        """An explicit replay must also honor known owners on other downloaders."""
        try:
            service = self.services.get_service(name=downloader)
            if not service or service.name != downloader or not service.config.enabled:
                raise ValueError
            if service.type == 'qbittorrent':
                existing = self._find_qb(service.instance.qbc, digest)
            elif service.type == 'transmission':
                existing = self._find_tr(service.instance.trc, digest)
            else:
                raise ValueError
        except Exception:
            raise SubmissionRejected.known('无法核对其他下载器中的相同种子，请检查连接后再试') from None
        if existing is not None:
            raise SubmissionRejected.known('另一个下载器仍有相同种子的任务，已跳过重新下载')

    def favorite_metainfo(self, favorite):
        """Keep a verified local .torrent when available, so a signed enclosure may expire."""
        digest = favorite['torrent_hash']
        url = favorite['url']
        if not digest:
            return None
        # Tracker credentials and web seeds live outside the hashed info dictionary.
        # Preserve the original enclosure or magnet even if another source shares its hash.
        if urlsplit(url).scheme.lower() not in ('https', 'http'):
            return None
        try:
            content = (self.fetch_content(url, favorite['proxy']) if self.fetch_content
                       else _fetch_favorite_content(url, favorite['proxy'], favorite['feed_url'],
                                                    use_site_ua=favorite.get('use_site_ua', False)))
            if isinstance(content, bytes) and 0 < len(content) <= _MAX_METAINFO_BYTES and self.hash_content(content) == digest:
                return content
        except Exception:
            pass
        return None

    @staticmethod
    def _find_qb(client, torrent_hash):
        rows = client.torrents_info(torrent_hashes=torrent_hash[:40])
        for row in rows:
            identities = {str(row.get(key) or '').lower() for key in ('hash', 'infohash_v1', 'infohash_v2')}
            if torrent_hash in identities or torrent_hash[:40] in identities:
                return row
        return None

    def _qb_submit(self, client, feed, content, torrent_hash, mapped, verify_birth, paused):
        try:
            existing = self._find_qb(client, torrent_hash)
        except Exception:
            raise SubmissionRejected.known('无法查询下载器已有任务，未提交下载请求') from None
        if existing:
            return str(existing.get('hash') or torrent_hash), False, None, ''

        marker = 'MP-RSS-' + uuid4().hex
        try:
            return self._qb_add(client, feed, content, torrent_hash, mapped, marker, verify_birth, paused)
        finally:
            try:
                client.torrents_delete_tags(tags=marker)
            except Exception:
                logging.getLogger(__name__).warning('qBittorrent 临时任务标识未能清除')

    def _qb_add(self, client, feed, content, torrent_hash, mapped, marker, verify_birth, paused):
        tags = feed.get('tags')
        data = {'tags': 'MoviePilot,RSS' if tags is None else tags, 'category': feed.get('category') or '',
                'paused': str(paused).lower(), 'stopped': str(paused).lower()}
        configured_tags = set(_labels(data['tags']))
        data['tags'] = ','.join([*_labels(data['tags']), marker])
        if mapped:
            data.update(savepath=mapped, autoTMM='false')
        elif data['category']:
            data['autoTMM'] = 'true'
        files = {'urls': (None, content)} if isinstance(content, str) else {'torrents': ('rss.torrent', content)}
        # The public torrents_add retries even after a timeout/5xx in the pinned
        # SDK. MoviePilot's authenticated client disables HTTPAdapter retries.
        try:
            response = client._request('post', 'torrents', 'add', data=data, files=files,
                                       requests_args={'allow_redirects': False}).text
        except Exception as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if status is None:
                status = getattr(error, 'http_status_code', None)
            if status in (400, 401, 403, 404, 405, 413, 415):
                raise SubmissionRejected.known(f'qBittorrent 拒绝添加任务（HTTP {int(status)}）') from None
            if status != 409:
                raise RuntimeError('下载器添加请求异常，提交结果待确认') from None
            # The daemon may report a duplicate if another client added it
            # after the read above. Confirm the identity without updating it.
            result = None
            conflict = True
        else:
            conflict = False
            try:
                result = json.loads(response)
            except ValueError:
                result = response.strip().lower()
        no_additions = (isinstance(result, dict) and result.get('success_count') == 0
                        and result.get('pending_count') == 0 and not result.get('added_torrent_ids'))
        rejected = result in ('fails.', 'fails') or (no_additions and result.get('failure_count') == 1)

        for attempt in range(3):
            try:
                row = self._find_qb(client, torrent_hash)
            except Exception:
                if rejected:
                    break
                raise RuntimeError('下载器添加后无法确认任务，提交结果待确认') from None
            if row:
                task_id = str(row.get('hash') or torrent_hash)
                if conflict or rejected or no_additions:
                    return task_id, False, None, ''
                tagged = marker in _labels(row.get('tags'))
                if isinstance(result, dict) and result.get('added_torrent_ids'):
                    added_ids = {str(value).lower() for value in result['added_torrent_ids']}
                    if added_ids.isdisjoint((task_id.lower(), torrent_hash, torrent_hash[:40])):
                        raise RuntimeError('下载器返回的任务身份与种子不符，请人工确认')
                elif not tagged:
                    # Older qB returns "Ok." even when another caller wins an add race.
                    return task_id, False, None, ''
                if 'autoTMM' in data and row.get('auto_tmm') is not (data['autoTMM'] == 'true'):
                    raise RuntimeError('任务已出现，但自动种子管理设置未生效，请人工确认')
                if ((mapped and not _same_path(row.get('save_path'), mapped))
                        or (data['category'] and row.get('category') != data['category'])
                        or not configured_tags.issubset(_labels(row.get('tags')))):
                    raise RuntimeError('任务已出现，但目录或标签分类未按配置生效，请人工确认')
                added_at = row.get('added_on') if tagged else None
                task_name = safe_task_name(row.get('name'))
                if verify_birth and type(added_at) is int and added_at > 0:
                    # qB timestamps have second precision. Keep the tag until a new
                    # incarnation can no longer acquire the original timestamp.
                    time.sleep(1.05)
                    try:
                        verified = self._find_qb(client, torrent_hash)
                    except Exception:
                        verified = None
                    if (not verified or verified.get('added_on') != added_at
                            or marker not in _labels(verified.get('tags'))):
                        added_at = None
                    else:
                        task_name = safe_task_name(verified.get('name')) or task_name
                return task_id, True, added_at, task_name
            if attempt < 2:
                time.sleep(0.5)
        if rejected:
            raise SubmissionRejected.known('qBittorrent 明确拒绝添加任务')
        raise RuntimeError('下载器未确认任务是否已接受，请人工确认后处理')

    @staticmethod
    def _find_tr(client, torrent_hash):
        rows = client.get_torrents(ids=torrent_hash[:40],
                                   arguments=['hashString', 'downloadDir', 'labels', 'addedDate', 'name'])
        return next((row for row in rows if row.hash_string.lower() in (torrent_hash, torrent_hash[:40])), None)

    def _tr_submit(self, client, feed, content, torrent_hash, mapped, verify_birth, paused):
        try:
            existing = self._find_tr(client, torrent_hash)
        except Exception:
            raise SubmissionRejected.known('无法查询下载器已有任务，未提交下载请求') from None
        if existing:
            return existing.hash_string.lower(), False, None, ''

        labels = _labels(feed.get('tags'))
        if not labels:
            try:
                from app.runtime.settings import get_runtime_setting
                labels = _labels(get_runtime_setting('TORRENT_TAG', None))
            except Exception:
                raise SubmissionRejected.known('无法读取默认种子标签，未提交下载请求') from None
        if feed.get('category'):
            labels.append(feed['category'])
        labels = list(dict.fromkeys(labels))
        args = {'paused': paused}
        if mapped:
            args['download-dir'] = mapped
        if labels:
            args['labels'] = labels
        if isinstance(content, bytes):
            args['metainfo'] = base64.b64encode(content).decode('ascii')
        else:
            args['filename'] = content
        # SDK add_torrent merges added/duplicate, and the host's status helper
        # retries on ambiguous transport errors. Keep the original RPC outcome.
        try:
            reply = json.loads(client._http_query({'method': 'torrent-add', 'arguments': args}))
        except Exception:
            raise RuntimeError('下载器添加请求异常，提交结果待确认') from None
        if not isinstance(reply, dict) or not isinstance(reply.get('result'), str) or not reply['result'].strip():
            raise RuntimeError('下载器响应无效，提交结果待确认')
        if reply['result'] != 'success':
            raise SubmissionRejected.known('Transmission 明确拒绝添加任务')
        result = reply.get('arguments')
        if not isinstance(result, dict) or len(result.keys() & {'torrent-added', 'torrent-duplicate'}) != 1:
            raise RuntimeError('下载器未确认任务是否已接受，请人工确认后处理')
        duplicate = 'torrent-duplicate' in result
        task = result['torrent-duplicate' if duplicate else 'torrent-added']
        if not isinstance(task, dict) or type(task.get('id')) is not int or task['id'] < 0:
            raise RuntimeError('下载器返回的任务编号无效，请人工确认')
        task_hash = str(task.get('hashString') or '').lower()
        if task_hash not in (torrent_hash, torrent_hash[:40]):
            raise RuntimeError('下载器返回的任务身份与种子不符，请人工确认')
        if duplicate:
            return task_hash, False, None, ''
        try:
            row = self._find_tr(client, torrent_hash)
            if not row or row.id != task['id'] or (mapped and not _same_path(row.download_dir, mapped)):
                raise ValueError
            if labels and not set(labels).issubset(row.labels):
                # RPC 16 supports torrent-set labels but ignores labels on add.
                client.change_torrent(ids=row.id, labels=list(dict.fromkeys([*row.labels, *labels])))
                row = self._find_tr(client, torrent_hash)
                if not row or row.id != task['id'] or not set(labels).issubset(row.labels):
                    raise ValueError
        except Exception:
            raise RuntimeError('任务已添加，但目录或标签未能确认，请人工确认') from None
        fields = getattr(row, 'fields', {})
        added_at = fields.get('addedDate')
        task_name = safe_task_name(fields.get('name')) or safe_task_name(task.get('name'))
        if verify_birth and type(added_at) is int and added_at > 0:
            # Transmission can renumber IDs when it restarts. Use its original
            # numeric ID to establish the incarnation across the timestamp tick.
            time.sleep(1.05)
            try:
                verified = self._find_tr(client, torrent_hash)
            except Exception:
                verified = None
            if not verified or verified.id != task['id'] or verified.fields.get('addedDate') != added_at:
                added_at = None
            else:
                task_name = safe_task_name(verified.fields.get('name')) or task_name
        return task_hash, True, added_at, task_name
