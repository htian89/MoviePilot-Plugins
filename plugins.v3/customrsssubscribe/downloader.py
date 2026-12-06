"""Downloader boundary; credentials remain owned by MoviePilot services."""
import base64
from pathlib import Path
import posixpath
import re
import time
from urllib.parse import parse_qs, urlsplit

from .engine import SubmissionRejected


def _torrent_hash(content):
    if isinstance(content, str) and urlsplit(content).scheme.lower() == 'magnet':
        for identity in parse_qs(urlsplit(content).query).get('xt', []):
            value = identity[9:] if identity.lower().startswith('urn:btih:') else ''
            if re.fullmatch('[a-fA-F0-9]{40}', value):
                return value.lower()
            if re.fullmatch('[a-zA-Z2-7]{32}', value):
                return base64.b32decode(value.upper()).hex()
        return None
    from app.application.torrent.download import TorrentHelper
    return TorrentHelper.get_torrent_hash(content)


def _fetch_content(url, proxy):
    from app.sdk.config import settings
    from app.sdk.network import RequestUtils
    response = RequestUtils(timeout=30, proxies=settings.PROXY if proxy else None).get_res(
        url=url, raise_exception=True)
    if response is None or response.status_code != 200 or not response.content:
        raise SubmissionRejected('未能取得有效种子内容，未提交下载器')
    if len(response.content) > 20 * 1024 * 1024:
        raise SubmissionRejected('种子内容超过20MiB，未提交下载器')
    return response.content


class DownloaderAdapter:
    def __init__(self, service_helper, fetch_content=None, hash_content=None):
        self.services = service_helper
        self.fetch_content = fetch_content or _fetch_content
        self.hash_content = hash_content or _torrent_hash

    @staticmethod
    def _tags(value):
        return {item.strip() for item in str(value or '').split(',') if item.strip()}

    def _matches_settings(self, row, feed, mapped):
        if posixpath.normpath(str(row.get('save_path') or '')) != posixpath.normpath(str(mapped)):
            return False
        if feed.get('category') and row.get('category') != feed['category']:
            return False
        if not self._tags(feed.get('tags')).issubset(self._tags(row.get('tags'))):
            return False
        return row.get('auto_tmm') is not True

    @staticmethod
    def _find(client, torrent_hash):
        rows = client.torrents_info(torrent_hashes=torrent_hash)
        if rows is None:
            raise RuntimeError('下载器任务查询未返回结果')
        for row in rows:
            identities = {str(row.get(key) or '').lower() for key in ('hash','infohash_v1','infohash_v2')}
            if torrent_hash.lower() in identities:
                return row
        return None

    def submit(self, feed, item, url):
        try:
            service = self.services.get_service(name=feed['downloader'])
        except Exception:
            raise SubmissionRejected('无法读取所选下载器，未提交下载请求')
        if not service or not service.config or not service.config.enabled:
            raise SubmissionRejected('所选下载器未配置或未启用，未提交下载请求')
        if service.type not in ('qbittorrent', 'transmission'):
            raise SubmissionRejected('目前支持qBittorrent与Transmission下载器')
        try:
            is_magnet = urlsplit(url).scheme.lower() == 'magnet'
            content = ('magnet:' + url.split(':',1)[1]) if is_magnet else self.fetch_content(url, feed.get('proxy',False))
            torrent_hash = self.hash_content(content)
        except Exception:
            raise SubmissionRejected('无法取得或解析种子身份，未提交下载请求')
        if not torrent_hash:
            raise SubmissionRejected('无法解析种子哈希，未提交下载请求')
        if service.type == 'qbittorrent':
            return self._qb_submit(service, feed, content, torrent_hash)
        try:
            result = service.module.download(content=content, download_dir=Path(feed['save_path']),
                cookie='', label=feed.get('tags') or None, downloader=service.name)
        except Exception:
            raise RuntimeError('下载器请求异常，提交结果待确认')
        if not result or not isinstance(result,(list,tuple)) or len(result)<2 or not result[1]:
            raise RuntimeError('下载器未返回可核验任务身份，提交结果待确认')
        return service.name, str(result[1])

    def _qb_submit(self, service, feed, content, torrent_hash):
        client = getattr(service.instance,'qbc',None)
        if client is None:
            raise SubmissionRejected('qBittorrent实例未连接，未提交下载请求')
        try:
            mapped = service.module.normalize_path(Path(feed['save_path']), service.name)
            existing = self._find(client,torrent_hash)
        except Exception:
            raise SubmissionRejected('无法核对下载器路径或已有任务，未提交下载请求')
        if existing:
            return service.name, str(existing.get('hash') or torrent_hash)
        try:
            response = client.torrents_add(
                urls=content if isinstance(content,str) else None,
                torrent_files=content if isinstance(content,bytes) else None,
                save_path=str(mapped), tags=feed.get('tags') or '',
                category=feed.get('category') or '', is_paused=False,
                use_auto_torrent_management=False)
        except Exception:
            raise RuntimeError('下载器添加请求异常，提交结果待确认')
        for attempt in range(3):
            try:
                row = self._find(client,torrent_hash)
            except Exception:
                raise RuntimeError('下载器添加后无法确认任务，提交结果待确认')
            if row:
                if not self._matches_settings(row,feed,mapped):
                    raise RuntimeError('任务已出现，但目录或标签分类未按配置生效，请人工确认')
                return service.name, str(row.get('hash') or torrent_hash)
            if attempt < 2:
                time.sleep(0.5)
        if response is False or (isinstance(response,str) and response.strip().lower() not in ('ok.','ok')):
            raise SubmissionRejected('下载器明确拒绝添加任务')
        if isinstance(response,dict) and response.get('success_count')==0 and response.get('pending_count',0)==0:
            raise SubmissionRejected('下载器明确拒绝添加任务')
        raise RuntimeError('下载器未确认任务是否已接受，请人工确认后处理')
