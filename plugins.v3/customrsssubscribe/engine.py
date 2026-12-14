"""Multi-feed RSS filtering and durable submission history, without host imports.

Only confirmed downloader acceptance is a success. A committed reservation is
created before contacting a downloader. Interrupted or ambiguous submissions are
kept and skipped, since retrying an unknown result could start a second task.
"""
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import html
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time
from typing import NamedTuple
from urllib.parse import parse_qs, urljoin, urlsplit


SKIPPED_READ = object()
DEFAULT_RETRY_COUNT = 1
DAILY_RETENTION_MINUTES = 35 * 24 * 60


class SubmissionRejected(Exception):
    """A downloader explicitly rejected the request without accepting a task."""

    public_message = None

    @classmethod
    def known(cls, message):
        """Use only with plugin-owned messages safe to show in download history."""
        error = cls(message)
        error.public_message = message
        return error


class DuplicateTorrent(Exception):
    """Another submission already owns this torrent's info hash."""


class ExistingTask(NamedTuple):
    """A confirmed downloader/hash pair for a reused task, including add conflicts."""

    downloader: str
    torrent_hash: str


class CreatedTask(NamedTuple):
    """Identity returned by a successful add, including evidence suitable for automatic cleanup."""

    downloader: str
    torrent_hash: str
    added_at: int | None
    client_type: str
    service_key: str | None = None
    cleanup_verified: bool = True
    pause_reason: str = ''
    size_check_pending: bool = False
    payload_size: int | None = None
    task_name: str = ''


def safe_task_name(value):
    """Downloader names can contain signed links, including raw magnet URLs."""
    if not isinstance(value, str) or re.search(r'\w+://|magnet:\?|[?&][^\s&=]+=|[\x00-\x1f\x7f\ud800-\udfff]', value, re.I):
        return ''
    return value.strip()


def downloader_service_key(service):
    """Fingerprint only the configured daemon endpoint, excluding credentials and user paths to downloaded data."""
    config = getattr(getattr(service, 'config', None), 'config', None)
    host = config.get('host') if isinstance(config, dict) else None
    if not isinstance(host, str) or not host.strip():
        return None
    try:
        protocol = config.get('protocol') or 'http'
        url = urlsplit(host if '://' in host else f'{protocol}://{host}')
        if url.scheme not in ('http', 'https') or not url.hostname:
            return None
        endpoint = [service.type, url.scheme, url.hostname, str(config.get('port') or url.port or ''),
                    str(config.get('path') or url.path).rstrip('/')]
    except (ValueError, TypeError):
        return None
    return _digest(json.dumps(endpoint))


class HistoryBusy(Exception):
    """The downloader request for this history record is still running."""


def _string(value, field, required=False):
    if not isinstance(value, str) or '\x00' in value:
        raise ValueError(field + ' 必须为文本')
    value = value.strip()
    if required and not value:
        raise ValueError(field + ' 不能为空')
    return value


def _words(value, field, separator='\n'):
    if isinstance(value, str):
        value = value.split(separator)
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(field + ' 必须为文本或文本数组')
    result = []
    for word in value:
        word = _string(word, field)
        if word and word not in result:
            result.append(word)
    return result


def _http_url(value):
    try:
        parsed = urlsplit(value)
        return parsed.scheme.lower() in ('http', 'https') and bool(parsed.hostname)
    except ValueError:
        return False


def _refresh_period(value):
    if type(value) is int and 1 <= value <= 525600:
        return value
    fields = value.split() if isinstance(value, str) else []
    if len(fields) == 5:
        from apscheduler.triggers.cron import CronTrigger

        # APScheduler 3 matches named ranges by prefix. Reject trailing text
        # instead of silently turning an invalid expression into a different job.
        token = r'(?:(?:\*|[0-9]+(?:-[0-9]+)?)(?:/[0-9]+)?|[a-z]{3}(?:-[a-z]{3})?|last)'
        if all(re.fullmatch(token, part, re.ASCII | re.I) for field in fields for part in field.split(',')):
            expression = ' '.join(fields)
            CronTrigger.from_crontab(expression, timezone=timezone.utc)
            return expression
    raise ValueError('刷新周期必须为 1 至 525600 的整数分钟或五段 Cron 表达式')


def parse_feeds(value):
    """Validate an entire JSON feed array, returning independent normalized dicts."""
    if isinstance(value, str):
        try:
            value = json.loads(value or '[]')
        except (TypeError, ValueError):
            raise ValueError('RSS 配置必须是有效的 JSON 数组')
    if not isinstance(value, list):
        raise ValueError('RSS 配置必须是数组')
    result, identifiers = [], set()
    for position, raw in enumerate(value, 1):
        if not isinstance(raw, dict):
            raise ValueError('每条 RSS 配置必须是对象')
        url = _string(raw.get('url', ''), 'RSS URL', required=True)
        if not _http_url(url):
            raise ValueError('RSS URL 必须是有效的 HTTP/HTTPS 地址')
        identifier = _string(raw.get('id', hashlib.sha256(url.encode()).hexdigest()[:16]), 'RSS ID', True)
        if identifier in identifiers:
            raise ValueError('RSS ID 不能重复')
        identifiers.add(identifier)
        interval = _refresh_period(raw.get('interval_minutes', 5))
        batch_limit = raw.get('max_new_per_refresh', 0)
        if type(batch_limit) is not int or not 0 <= batch_limit <= 10000:
            raise ValueError('单次新增上限必须为 0 至 10000 的整数')
        threshold = raw.get('pause_over_gib', 100)
        if type(threshold) not in (int, float) or not 0 <= threshold <= 8388607:
            raise ValueError('超大任务暂停阈值必须为 0 至 8388607 之间的数字（GiB）')
        remove_missing = raw.get('remove_missing_content', False)
        if type(remove_missing) is not bool:
            raise ValueError('下载内容删除后的清理开关必须为布尔值')
        retention = raw.get('auto_remove_hours', 0)
        if type(retention) is not int or not 0 <= retention <= 87600:
            raise ValueError('自动删种时间必须为 0 至 87600 的整数小时')
        retry_count = raw.get('retry_count', DEFAULT_RETRY_COUNT)
        if type(retry_count) is not int or not 0 <= retry_count <= 100:
            raise ValueError('重试次数必须为 0 至 100 的整数')
        retry_interval = raw.get('retry_interval_minutes', 10)
        if type(retry_interval) is not int or not 1 <= retry_interval <= 525600:
            raise ValueError('重试间隔必须为 1 至 525600 的整数分钟')
        enabled, proxy = raw.get('enabled', True), raw.get('proxy', False)
        if type(enabled) is not bool or type(proxy) is not bool:
            raise ValueError('enabled 和 proxy 必须为布尔值')
        use_site_ua = raw.get('use_site_ua', False)
        if type(use_site_ua) is not bool:
            raise ValueError('使用站点 UA 开关必须为布尔值')
        notify = raw.get('notify', True)
        if type(notify) is not bool:
            raise ValueError('订阅通知开关必须为布尔值')
        notify_failure = raw.get('notify_failure', False)
        if type(notify_failure) is not bool:
            raise ValueError('失败通知开关必须为布尔值')
        save_path = _string(raw.get('save_path', ''), '下载路径')
        if save_path and not PurePosixPath(save_path).is_absolute():
            raise ValueError('下载路径必须是绝对路径')
        result.append({
            'id': identifier,
            'name': _string(raw.get('name', 'RSS ' + str(position)), 'RSS 名称', True),
            'url': url,
            'enabled': enabled,
            'notify': notify,
            'notify_failure': notify_failure,
            'interval_minutes': interval,
            'retry_count': retry_count,
            'auto_remove_hours': retention,
            'remove_missing_content': remove_missing,
            'max_new_per_refresh': batch_limit,
            'pause_over_gib': threshold,
            'retry_interval_minutes': retry_interval,
            'whitelist': _words(raw.get('whitelist', []), '白名单'),
            'blacklist': _words(raw.get('blacklist', []), '黑名单'),
            'downloader': _string(raw.get('downloader', ''), '下载器', True),
            'save_path': save_path,
            'tags': ','.join(_words(raw['tags'], '标签', ',')) if raw.get('tags') is not None else None,
            'category': _string(raw.get('category', ''), '分类'),
            'proxy': proxy,
            'use_site_ua': use_site_ua,
        })
    return result


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def record_daily_counts(db, now, feed_id, feed_name, *, refresh_ok=0, refresh_failed=0, downloaded=0, removed=0):
    """Record confirmed outcomes in the caller's transaction, independent of download history."""
    minute = int(datetime.fromisoformat(now).timestamp() // 60)
    db.execute("""INSERT INTO rss_daily_counts(minute,feed_id,feed_name,refresh_ok,refresh_failed,downloaded,removed)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(minute,feed_id) DO UPDATE SET feed_name=excluded.feed_name,
        refresh_ok=refresh_ok+excluded.refresh_ok,refresh_failed=refresh_failed+excluded.refresh_failed,
        downloaded=downloaded+excluded.downloaded,removed=removed+excluded.removed""",
               (minute, feed_id, feed_name, refresh_ok, refresh_failed, downloaded, removed))
    db.execute('DELETE FROM rss_daily_counts WHERE minute < ?', (minute - DAILY_RETENTION_MINUTES,))


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _magnet_hash(url):
    if not url.lower().startswith('magnet:'):
        return None
    v2_hash = None
    for identity in parse_qs(urlsplit(url).query).get('xt', []):
        value = identity.lower()
        if re.fullmatch(r'urn:btih:[0-9a-f]{40}', value):
            return value[9:]
        if re.fullmatch(r'urn:btih:[a-z2-7]{32}', value):
            return base64.b32decode(value[9:].upper()).hex()
        if re.fullmatch(r'urn:btmh:1220[0-9a-f]{64}', value):
            v2_hash = value[13:]
    return v2_hash


def _detail_key(feed_url, item, enclosure):
    """Recognize a same-site NexusPHP torrent ID without storing a signed URL."""
    link = item.get('link')
    if not isinstance(link, str) or link == enclosure:
        return None
    try:
        source, detail, download = (urlsplit(value) for value in (feed_url, link, enclosure))
        origin = (source.scheme, source.netloc.lower())
        if any((u.scheme, u.netloc.lower()) != origin for u in (detail, download)):
            return None
        match = re.fullmatch(r'id=([1-9][0-9]*)', detail.query)
        if detail.path.endswith('/details.php') and match:
            return _digest(json.dumps([*origin, detail.path, match[1], _rss_number(item.get('size'), minimum=1)]))
    except ValueError:
        pass
    return None


def _web_origin(url):
    if not isinstance(url, str) or re.search(r'[\\\x00-\x20\x7f]', url):
        return ''
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        if parts.scheme not in ('http', 'https') or parts.username is not None:
            return ''
        if ':' in host and '%' not in host:
            host = '[' + host + ']'
        elif not re.fullmatch(r'[a-z0-9.-]+', host):
            return ''
        port = parts.port
        suffix = f':{port}' if port is not None and port != {'http': 80, 'https': 443}[parts.scheme] else ''
        return f'{parts.scheme}://{host}{suffix}'
    except ValueError:
        return ''


def _detail_page(source, candidate, *, enclosure=False):
    """Build a public page from a recognized route and numeric identity only."""
    origin = _web_origin(source)
    if not origin or not isinstance(candidate, str) or not candidate or re.search(r'[\\\x00-\x20\x7f]', candidate):
        return ''
    try:
        address = urljoin(source, candidate)
        if _web_origin(address) != origin:
            return ''
        page = urlsplit(address)
        query = parse_qs(page.query, keep_blank_values=True, max_num_fields=128)
    except ValueError:
        return ''
    numeric = r'[1-9][0-9]{0,18}'
    if re.fullmatch(rf'/(?:torrents?|details?)/{numeric}/?', page.path):
        return origin + page.path
    if page.path not in ('/details.php', '/torrents.php', '/download.php') or 'action' in query:
        return ''
    if page.path == '/download.php' and not enclosure:
        return ''
    keys = ('id', 'torrentid') if page.path == '/torrents.php' else ('id',)
    identity = []
    for key in keys:
        if key in query:
            values = query[key]
            if len(values) != 1 or not re.fullmatch(numeric, values[0]):
                return ''
            identity.append(key + '=' + values[0])
    if not identity:
        return ''
    path = '/details.php' if page.path == '/download.php' else page.path
    return origin + path + '?' + '&'.join(identity)


def _legacy_detail_url(source, url):
    return _detail_page(source, url, enclosure=True)


def _saved_origin(settings):
    try:
        parsed = json.loads(settings) if settings else None
    except (ValueError, TypeError):
        return ''
    return _web_origin(parsed.get('feed_url')) if isinstance(parsed, dict) else ''


def _bookmark_row_limit(url):
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    rows = query.get('rows', [])
    if query.get('inclbookmarked') == ['1'] and len(rows) == 1:
        return _rss_number(rows[0], minimum=1)
    return None


def _policy_key(feed):
    values = [feed.get('url'), feed.get('enabled', True), feed.get('whitelist', []),
              feed.get('blacklist', []), feed.get('retry_count', DEFAULT_RETRY_COUNT), feed.get('retry_interval_minutes', 10)]
    if feed.get('max_new_per_refresh'):
        values.append(feed['max_new_per_refresh'])
    return _digest(json.dumps(values, ensure_ascii=False))


def _rss_number(value, minimum):
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and minimum <= value < 2**63 else None


def _retry_time(failed_at, attempts, count, interval, enabled):
    if enabled and interval is not None and attempts <= count:
        return (datetime.fromisoformat(failed_at) + timedelta(minutes=interval)).isoformat()
    return None


def _favorite_settings(feed):
    """Only the original HTTPS origin is needed to look up site credentials."""
    origin = ''
    try:
        parts = urlsplit(feed['url'])
        if parts.scheme == 'https' and parts.hostname and parts.username is None:
            host = parts.hostname
            if ':' in host:
                host = '[' + host + ']'
            origin = 'https://' + host + (f':{parts.port}' if parts.port else '')
    except ValueError:
        pass
    return {'feed_url': origin, 'proxy': bool(feed.get('proxy')), 'tags': feed.get('tags')}


_FAVORITE_PUBLIC = """id, history_id, feed_name, feed_id, title, downloader, save_path, detail_url,
    tags, category, torrent_hash, status, size, seeders, leechers, created_at, updated_at,
    replay_status, replay_message, (metainfo IS NOT NULL) AS has_metainfo,
    CASE WHEN metainfo IS NOT NULL THEN 'cached' WHEN lower(substr(url,1,7))='magnet:' THEN 'magnet'
         ELSE 'link' END AS source_mode"""


def _tag_values(tags):
    return [tag.strip() for tag in (tags or '').split(',') if tag.strip()]


class HistoryStore:
    """SQLite history shared by refresh jobs, reloads, and future host processes."""
    STATUSES = ('submitting', 'success', 'failed', 'uncertain')

    def __init__(self, path, *, log=None):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        new = not self.path.exists()
        # Concurrent openers can encounter SQLITE_BUSY both while switching
        # journal mode and when starting the schema transaction.
        deadline = time.monotonic() + 10
        while True:
            try:
                self._initialize_schema(log)
                break
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        if new:
            os.chmod(str(self.path), 0o600)

    def _initialize_schema(self, log):
        with self._connection() as connection, connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('''CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url_hash TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                feed_id TEXT NOT NULL,
                feed_name TEXT NOT NULL,
                title TEXT NOT NULL,
                downloader TEXT NOT NULL,
                save_path TEXT NOT NULL,
                tags TEXT NOT NULL,
                category TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('submitting','success','failed','uncertain')),
                torrent_hash TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                message TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 1
            )''')
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(downloads)')}
            for name, definition in (
                ('kind', "TEXT NOT NULL DEFAULT 'download'"), ('hash_claimed', 'INTEGER NOT NULL DEFAULT 0'),
                ('retry_count', 'INTEGER NOT NULL DEFAULT 0'),
                ('retry_interval_minutes', 'INTEGER'), ('retry_enabled', 'INTEGER NOT NULL DEFAULT 1'),
                ('next_retry_at', 'TEXT'), ('description', "TEXT NOT NULL DEFAULT ''"),
                ('expiry_added_at', 'INTEGER'), ('expiry_client_type', 'TEXT'), ('task_generation', 'INTEGER NOT NULL DEFAULT 0'), ('task_removed_at', 'TEXT'),
                ('size', 'INTEGER'), ('seeders', 'INTEGER'), ('leechers', 'INTEGER'),
                ('favorite_settings', 'TEXT'), ('replay_guard', "TEXT NOT NULL DEFAULT ''"),
                ('feed_url_hash', "TEXT NOT NULL DEFAULT ''"), ('retry_policy', "TEXT NOT NULL DEFAULT ''"),
                ('detail_url', "TEXT NOT NULL DEFAULT ''"),
                ('task_name', "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in columns:
                    connection.execute(f'ALTER TABLE downloads ADD COLUMN {name} {definition}')
            if 'task_removed_at' not in columns:
                connection.execute("""UPDATE downloads SET task_removed_at=updated_at WHERE kind='download'
                    AND status='success' AND message='已按订阅设置自动删种，下载文件已保留'""")
            if 'hash_claimed' not in columns:
                connection.execute("UPDATE downloads SET hash_claimed=1 WHERE status='submitting' AND torrent_hash!=''")
            connection.execute("""CREATE TABLE IF NOT EXISTS download_policies (
                feed_id TEXT PRIMARY KEY, policy TEXT NOT NULL
            )""")
            connection.execute("""CREATE INDEX IF NOT EXISTS ix_downloads_due ON downloads(feed_id,next_retry_at)
                WHERE kind='download' AND status='failed' AND next_retry_at IS NOT NULL""")
            connection.execute("""CREATE TABLE IF NOT EXISTS missing_policies (
                feed_id TEXT PRIMARY KEY, url_hash TEXT NOT NULL
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS missing_downloads (
                download_id INTEGER PRIMARY KEY, added_at INTEGER NOT NULL, client_type TEXT NOT NULL,
                baseline TEXT, missing_since INTEGER, removal_requested_at TEXT, revision INTEGER NOT NULL DEFAULT 0
            )""")
            connection.execute("""CREATE TRIGGER IF NOT EXISTS forget_missing_download AFTER DELETE ON downloads
                BEGIN DELETE FROM missing_downloads WHERE download_id=OLD.id; END""")
            connection.execute("""CREATE TABLE IF NOT EXISTS size_policies (
                feed_id TEXT PRIMARY KEY, url_hash TEXT NOT NULL, threshold REAL NOT NULL
            )""")
            if 'manual_only' not in {r['name'] for r in connection.execute('PRAGMA table_info(size_policies)')}:
                connection.execute('ALTER TABLE size_policies ADD COLUMN manual_only INTEGER NOT NULL DEFAULT 0')
            connection.execute("""CREATE TABLE IF NOT EXISTS expiry_policies (
                feed_id TEXT PRIMARY KEY, url_hash TEXT NOT NULL, hours INTEGER NOT NULL
            )""")
            connection.execute("""CREATE INDEX IF NOT EXISTS ix_downloads_expiry ON downloads(feed_id,expiry_added_at)
                WHERE expiry_added_at IS NOT NULL""")
            connection.execute('CREATE INDEX IF NOT EXISTS ix_downloads_feed_status ON downloads(feed_id,status)')
            # Failed hashes also own a retry budget. The index is non-unique
            # because old databases may contain several rows for the same hash.
            connection.execute("""CREATE INDEX IF NOT EXISTS ix_downloads_hash
                ON downloads(lower(trim(torrent_hash))) WHERE kind='download'""")
            connection.execute("""CREATE TABLE IF NOT EXISTS rss_favorites (
                id INTEGER PRIMARY KEY AUTOINCREMENT, history_id INTEGER NOT NULL,
                current_history_id INTEGER UNIQUE, url TEXT NOT NULL, torrent_hash TEXT NOT NULL,
                feed_id TEXT NOT NULL, feed_name TEXT NOT NULL, feed_url_hash TEXT NOT NULL,
                feed_url TEXT NOT NULL, proxy INTEGER NOT NULL, title TEXT NOT NULL,
                downloader TEXT NOT NULL, save_path TEXT NOT NULL, tags TEXT, category TEXT NOT NULL,
                size INTEGER, seeders INTEGER, leechers INTEGER, status TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, metainfo BLOB,
                replay_status TEXT NOT NULL DEFAULT '', replay_message TEXT NOT NULL DEFAULT ''
            )""")
            favorites_columns = {r['name'] for r in connection.execute('PRAGMA table_info(rss_favorites)')}
            if 'cache_pending' not in favorites_columns:
                connection.execute('ALTER TABLE rss_favorites ADD COLUMN cache_pending INTEGER NOT NULL DEFAULT 0')
            connection.execute('CREATE INDEX IF NOT EXISTS ix_favorites_cache_pending ON rss_favorites(id) WHERE cache_pending=1')
            if 'detail_url' not in favorites_columns:
                connection.execute("ALTER TABLE rss_favorites ADD COLUMN detail_url TEXT NOT NULL DEFAULT ''")
            if 'detail_url' not in columns or 'detail_url' not in favorites_columns:
                connection.create_function('rss_legacy_page', 2, _legacy_detail_url)
                connection.create_function('rss_saved_origin', 1, _saved_origin)
                connection.execute("""UPDATE downloads SET detail_url=rss_legacy_page(rss_saved_origin(favorite_settings),url)
                    WHERE kind='download' AND detail_url='' AND favorite_settings IS NOT NULL""")
                connection.execute("""UPDATE rss_favorites SET detail_url=rss_legacy_page(feed_url,url)
                    WHERE detail_url='' AND feed_url!=''""")
            connection.execute('''CREATE TRIGGER IF NOT EXISTS detach_rss_favorite AFTER DELETE ON downloads
                BEGIN UPDATE rss_favorites SET current_history_id=NULL WHERE current_history_id=OLD.id; END''')
            connection.execute('DROP INDEX IF EXISTS ix_downloads_active_hash')
            connection.execute('''CREATE TABLE IF NOT EXISTS duplicate_urls (
                url_hash TEXT PRIMARY KEY, torrent_hash TEXT NOT NULL
            )''')
            if 'retired' not in {row['name'] for row in connection.execute('PRAGMA table_info(duplicate_urls)')}:
                connection.execute('ALTER TABLE duplicate_urls ADD COLUMN retired INTEGER NOT NULL DEFAULT 0')
            connection.execute('''CREATE TABLE IF NOT EXISTS rss_detail_ids (
                detail_key TEXT PRIMARY KEY, download_id INTEGER NOT NULL
            )''')
            connection.execute('CREATE INDEX IF NOT EXISTS ix_rss_detail_owner ON rss_detail_ids(download_id)')

            connection.execute("""CREATE TABLE IF NOT EXISTS rss_daily_counts (
                minute INTEGER NOT NULL, feed_id TEXT NOT NULL, feed_name TEXT NOT NULL,
                refresh_ok INTEGER NOT NULL DEFAULT 0, refresh_failed INTEGER NOT NULL DEFAULT 0,
                downloaded INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(minute,feed_id)
            )""")

            connection.execute("""CREATE TABLE IF NOT EXISTS rss_reads (
                feed_id TEXT NOT NULL, source TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                retry_count INTEGER NOT NULL, interval_minutes INTEGER NOT NULL,
                history_id INTEGER, token TEXT, lease_until TEXT, PRIMARY KEY(feed_id,source)
            )""")
            read_columns = {r['name'] for r in connection.execute('PRAGMA table_info(rss_reads)')}
            for name, definition in (('failure_streak', 'INTEGER NOT NULL DEFAULT 0'),
                                     ('attempts', 'INTEGER NOT NULL DEFAULT 0'),
                                     ('failed_at', 'TEXT'), ('next_retry_at', 'TEXT')):
                if name not in read_columns:
                    connection.execute(f'ALTER TABLE rss_reads ADD COLUMN {name} {definition}')
            connection.execute('''CREATE TABLE IF NOT EXISTS rss_batch_holds (
                feed_id TEXT PRIMARY KEY, source TEXT NOT NULL, batch_limit INTEGER NOT NULL
            )''')
            connection.execute('CREATE TABLE IF NOT EXISTS completed_transfers (download_id INTEGER PRIMARY KEY)')

            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rss_submissions'").fetchone():
                self._migrate_submissions(connection, log)
            receipt_columns = {r['name'] for r in connection.execute('PRAGMA table_info(rss_submissions)')}
            for name, definition in (('added_at', 'INTEGER'), ('client_type', 'TEXT'),
                                     ('service_key', 'TEXT'), ('started_at', 'TEXT'),
                                     ('pause_reason', "TEXT NOT NULL DEFAULT ''"),
                                     ('size_check_pending', 'INTEGER NOT NULL DEFAULT 0'),
                                     ('from_disabled_feed', 'INTEGER NOT NULL DEFAULT 0')):
                if name not in receipt_columns:
                    connection.execute(f'ALTER TABLE rss_submissions ADD COLUMN {name} {definition}')
            connection.execute('''CREATE INDEX IF NOT EXISTS ix_rss_size_pending ON rss_submissions(download_id)
                WHERE size_check_pending=1''')
            connection.execute("""CREATE VIEW IF NOT EXISTS submitted_downloads AS
                SELECT d.*, s.submitted_at FROM downloads d JOIN rss_submissions s ON s.download_id=d.id
                WHERE d.kind='download' AND d.status='success'""")

    @staticmethod
    def _migrate_submissions(db, log):
        # The marker and all migrated state commit together, including when two workers start at once.
        db.execute('CREATE TABLE rss_submissions(download_id INTEGER PRIMARY KEY, submitted_at TEXT NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS ix_rss_submitted_at ON rss_submissions(submitted_at,download_id)')
        db.execute("""CREATE TRIGGER IF NOT EXISTS forget_rss_submission AFTER DELETE ON downloads
            BEGIN DELETE FROM rss_submissions WHERE download_id=OLD.id; END""")
        db.execute("""INSERT INTO rss_submissions SELECT id,
            CASE WHEN message='' OR message='已重新添加下载任务' THEN updated_at ELSE created_at END
            FROM downloads d WHERE kind='download' AND status='success'
            AND NOT (message='已复用下载器中的现有任务' AND task_generation=0 AND EXISTS (
                SELECT 1 FROM rss_favorites f WHERE f.current_history_id=d.id AND f.history_id!=d.id
                AND f.created_at<=d.created_at))""")

        # Old rows may contain exception strings or signed URLs. Only relay known plugin text.
        known_messages = {
            'RSS 读取已恢复', 'RSS 链接可能已过期，请检查订阅源', 'RSS 读取失败，请检查订阅源及网络连接',
            '下载已完成', '原任务已恢复', '原任务已移除，已停止自动恢复', '原任务已暂停，已停止自动恢复',
            '已复用下载器中的现有任务', '已重新添加下载任务', '下载内容已恢复，原任务仍在下载器中',
            '下载内容已删除，正在等待下载器确认移除任务', '下载内容已删除，已移除下载任务并保留历史',
            '原任务已消失或被替换，自动移除结果待确认，历史已保留', '已按订阅设置自动删种，下载文件已保留',
            '原下载任务已移除或身份已变更，已结束自动删种跟踪', '获取种子失败，未提交下载请求',
            '下载器明确拒绝或提交前检查失败', '正在恢复原下载任务，等待下载器确认',
        }

        def emit(identifier, event, stamp, error, detail):
            if isinstance(detail, str) and (detail in known_messages or re.fullmatch(
                r'RSS 读取失败，服务器返回 HTTP [1-5][0-9]{2}|种子链接返回 HTTP [1-5][0-9]{2}，未提交下载请求', detail
            )):
                event += '。' + detail
            try:
                event += '（' + datetime.fromisoformat(stamp).isoformat(timespec='seconds') + '）'
            except (TypeError, ValueError):
                pass
            if log is not None:
                log(None, event, record_id=identifier, error=error)
            else:
                logging.getLogger(__name__).log(logging.WARNING if error else logging.INFO,
                                                '记录 #%d %s', identifier, event)

        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='download_failures'").fetchone():
            for row in db.execute('SELECT download_id,attempt,at,message FROM download_failures ORDER BY download_id,attempt'):
                attempt = row['attempt']
                if type(attempt) is int and type(row['download_id']) is int:
                    emit(row['download_id'], f'旧记录：第 {attempt} 次尝试失败', row['at'], True, row['message'])
            db.execute('DROP TABLE download_failures')
        labels = {'feed': 'RSS 读取', 'transfer': '下载器任务', 'download': '下载提交'}
        outcomes = {'success': '已恢复', 'failed': '失败', 'uncertain': '结果待确认', 'submitting': '处理中'}
        for row in db.execute("""SELECT id,kind,status,updated_at,message FROM downloads
            WHERE kind!='download' OR status!='success' OR message!=''"""):
            event = labels.get(row['kind'], '操作') + outcomes.get(row['status'], '已记录')
            if row['kind'] == 'download' and row['status'] == 'success':
                event = '下载任务状态更新'
            emit(row['id'], '旧记录：' + event, row['updated_at'], row['status'] in ('failed', 'uncertain'), row['message'])
        db.execute("""UPDATE rss_reads SET (attempts,failed_at,next_retry_at)=(
            SELECT attempts,updated_at,next_retry_at FROM downloads WHERE id=rss_reads.history_id)
            WHERE history_id IN (SELECT id FROM downloads WHERE kind='feed' AND status='failed')""")
        db.execute('UPDATE rss_reads SET history_id=NULL WHERE history_id IS NOT NULL')
        db.execute("""DELETE FROM downloads WHERE kind='feed'
            OR (kind='transfer' AND url_hash NOT LIKE 'transfer:%')""")

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.create_function('has_tag', 2, lambda tags, tag: tag in _tag_values(tags), deterministic=True)
            connection.execute('PRAGMA busy_timeout=10000')
            connection.execute('PRAGMA synchronous=FULL')
            yield connection
        finally:
            connection.close()

    def backfill_detail_urls(self, feeds):
        """Old records without a saved site may use an exactly matching configured feed."""
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.create_function('rss_legacy_page', 2, _legacy_detail_url)
            db.create_function('rss_saved_origin', 1, _saved_origin)
            for feed in feeds:
                args = (feed['url'], feed['id'], _digest(feed['url']))
                db.execute("""UPDATE downloads SET detail_url=rss_legacy_page(?,url)
                    WHERE kind='download' AND detail_url='' AND feed_id=? AND feed_url_hash=?
                    AND rss_saved_origin(favorite_settings)=''""", args)
                db.execute("""UPDATE rss_favorites SET detail_url=rss_legacy_page(?,url)
                    WHERE detail_url='' AND feed_id=? AND feed_url_hash=? AND feed_url=''""", args)

    @staticmethod
    def _configure_row(connection, row, feed, item, source, policy):
        count = feed.get('retry_count', DEFAULT_RETRY_COUNT)
        interval = feed.get('retry_interval_minutes', 10)
        enabled = feed.get('enabled', True) and source == _digest(feed['url']) and _matches(feed, item)
        due = None
        if row['status'] == 'failed':
            due = _retry_time(row['updated_at'], row['attempts'], count, interval, enabled)
        connection.execute("""UPDATE downloads SET retry_count=?,retry_interval_minutes=?,
            retry_enabled=?,next_retry_at=?,feed_url_hash=?,retry_policy=?,title=?,description=?
            WHERE id=?""", (count, interval, enabled, due, source, policy, item['title'],
                            str(item.get('description') or ''), row['id']))
        return due

    def configure_retries(self, feed, *, from_worker=False):
        """Apply changes to pending and in-flight downloads, relative to the latest failure."""
        policy = _policy_key(feed)
        with self._connection() as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            if from_worker:
                # Host configuration is authoritative across process reloads.
                managed = connection.execute('SELECT policy FROM download_policies WHERE feed_id=?',
                                             (feed['id'],)).fetchone()
                if managed:
                    return managed['policy'] == policy
            else:
                if not feed.get('max_new_per_refresh'):
                    connection.execute('DELETE FROM rss_batch_holds WHERE feed_id=?', (feed['id'],))
                connection.execute('INSERT OR REPLACE INTO download_policies VALUES(?,?)', (feed['id'], policy))
            rows = connection.execute("""SELECT * FROM downloads WHERE feed_id=? AND kind='download'
                AND status IN ('failed','submitting') AND retry_interval_minutes IS NOT NULL
                AND retry_policy != ?""", (feed['id'], policy)).fetchall()
            for row in rows:
                self._configure_row(connection, row, feed, dict(row), row['feed_url_hash'], policy)
        return True

    def cancel_inactive(self, active_ids):
        """Clear retries, including future failures of work already in progress."""
        active_ids = tuple(active_ids)
        where = ''
        if active_ids:
            where = 'AND feed_id NOT IN (' + ','.join('?' for _ in active_ids) + ')'
        with self._connection() as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute("UPDATE download_policies SET policy='' WHERE policy!='' " + where, active_ids)
            connection.execute("""UPDATE downloads SET retry_enabled=0,next_retry_at=NULL,retry_policy=''
                WHERE kind='download' AND status IN ('failed','submitting') AND retry_enabled=1 """ + where,
                               active_ids)

    def due_items(self, feed):
        with self._connection() as connection:
            return [dict(row) for row in connection.execute("""SELECT id AS history_id,title,description,size,url AS enclosure
                FROM downloads WHERE feed_id=? AND kind='download' AND status='failed'
                AND feed_url_hash=? AND retry_policy=? AND next_retry_at<=?
                ORDER BY next_retry_at,id""", (feed['id'], _digest(feed['url']), _policy_key(feed), _now()))]

    def notification_stats(self, record_id):
        with self._connection() as db:
            row = db.execute('SELECT status,torrent_hash,size,seeders,leechers FROM downloads WHERE id=?',
                             (record_id,)).fetchone()
        if not row:
            return '', {}
        stats = {key: row[key] for key in ('size', 'seeders', 'leechers') if row[key] is not None}
        return row['torrent_hash'] if row['status'] == 'success' else '', stats

    @staticmethod
    def _detail_owner(db, detail_key, known):
        """Learn a detail ID from a known enclosure or a hash-verified alias."""
        prior = db.execute('''SELECT d.* FROM rss_detail_ids i JOIN downloads d
            ON d.id=i.download_id WHERE i.detail_key=?''', (detail_key,)).fetchone()
        if not prior:
            if known:
                db.execute('INSERT INTO rss_detail_ids VALUES (?,?)', (detail_key, known['id']))
            return known
        if known and prior['id'] != known['id']:
            # After an upgrade the old successful URL and a newer metadata
            # failure can be rediscovered in either order.
            success, pending = (known, prior) if known['status'] == 'success' else (prior, known)
            if success['status'] == 'success' and pending['status'] == 'failed' and not pending['torrent_hash']:
                db.execute('INSERT OR REPLACE INTO duplicate_urls(url_hash,torrent_hash) VALUES (?,?)',
                           (pending['url_hash'], success['torrent_hash']))
                db.execute("""UPDATE downloads SET next_retry_at=NULL,message='相同种子已下载，已跳过'
                    WHERE id=?""", (pending['id'],))
                db.execute('UPDATE rss_detail_ids SET download_id=? WHERE download_id=?',
                           (success['id'], pending['id']))
                return success
        return prior

    def batch_plan(self, feed, batch, received, *, manual=False):
        """Test reservations on a single snapshot, rolling back every speculative write."""
        limit = feed['max_new_per_refresh']
        key = (feed['id'], _digest(feed['url']), limit)
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            managed = db.execute('SELECT policy FROM download_policies WHERE feed_id=?', (key[0],)).fetchone()
            if managed and managed['policy'] != _policy_key(feed):
                return set(), 0, ''
            permitted = None
            held = 0
            notice = ''
            requested = _bookmark_row_limit(feed['url'])
            if requested and received > requested:
                held = received
                notice = f'收藏 RSS 请求最多 {requested} 条，实际返回 {received} 条。已暂缓整批，等待下一次读取。'
            elif len(batch) > limit:
                db.execute('SAVEPOINT batch_check')
                permitted = set()
                for idx, (item, url) in enumerate(batch):
                    if self._reserve(db, feed, item, url, rediscovered=True, may_submit=True, manual=manual) is not None:
                        permitted.add(idx)
                db.execute('ROLLBACK TO batch_check')
                db.execute('RELEASE batch_check')
                if len(permitted) > limit:
                    held = len(permitted)
                    notice = f'本次有 {held} 条待提交，超过单次上限 {limit} 条。下次读取时重新判断。'
            if held:
                changed = db.execute("""INSERT INTO rss_batch_holds(feed_id,source,batch_limit) VALUES(?,?,?)
                    ON CONFLICT(feed_id) DO UPDATE SET source=excluded.source,batch_limit=excluded.batch_limit
                    WHERE source!=excluded.source OR batch_limit!=excluded.batch_limit""", key).rowcount
                return permitted, held, notice if changed else ''
            db.execute('DELETE FROM rss_batch_holds WHERE feed_id=?', (key[0],))
            return permitted, 0, ''

    def prepare(self, feed, item, url, *, rediscovered=True, may_submit=True, manual=False):
        """Claim a new or due URL atomically before contacting the downloader."""
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            if feed.get('max_new_per_refresh') and db.execute(
                    'SELECT 1 FROM rss_batch_holds WHERE feed_id=? AND source=?',
                    (feed['id'], _digest(feed['url']))).fetchone():
                return None
            return self._reserve(db, feed, item, url, rediscovered=rediscovered, may_submit=may_submit, manual=manual)

    @staticmethod
    def _remember_detail(db, row, feed_id, source, url, detail_url):
        """A global enclosure or hash match can belong to a different tracker."""
        origin = _web_origin(detail_url)
        record_id = None
        if row and row['kind'] == 'download' and row['feed_id'] == feed_id:
            if ((source and row['feed_url_hash'] == source) or _saved_origin(row['favorite_settings']) == origin
                    or (not row['feed_url_hash'] and row['url'] == url and _web_origin(url) == origin)):
                record_id = row['id']
                if not row['detail_url']:
                    db.execute('UPDATE downloads SET detail_url=? WHERE id=?', (detail_url, record_id))
        db.execute("""UPDATE rss_favorites SET detail_url=? WHERE detail_url='' AND feed_id=?
            AND ((feed_url_hash=? AND feed_url_hash!='') OR feed_url=?) AND (url=? OR current_history_id=?)""",
                   (detail_url, feed_id, source, origin, url, record_id))

    def _reserve(self, connection, feed, item, url, *, rediscovered, may_submit, manual):
        enabled = feed.get('enabled', True)
        if not enabled and not (manual and rediscovered):
            return None
        url = url.strip()
        key = _digest(url)
        detail_key = _detail_key(feed['url'], item, url) if rediscovered else None
        detail_url = ''
        if rediscovered:
            detail_url = (_detail_page(feed['url'], item.get('link')) or _detail_page(feed['url'], item.get('guid'))
                          or _legacy_detail_url(feed['url'], url))
        source = _digest(feed['url'])
        policy = _policy_key(feed)
        values = (str(feed['name']), str(item.get('title') or ''), str(item.get('description') or ''),
                  str(feed['downloader']), str(feed['save_path']), str(feed.get('tags') or ''),
                  str(feed.get('category') or ''))
        stats = tuple(_rss_number(item.get(key), minimum=1 if key == 'size' else 0)
                      for key in ('size', 'seeders', 'leechers'))
        now = _now()
        managed = connection.execute('SELECT policy FROM download_policies WHERE feed_id=?',
                                     (feed['id'],)).fetchone()
        if managed and managed['policy'] != policy:
            return None
        row = connection.execute('SELECT * FROM downloads WHERE url_hash=?', (key,)).fetchone()
        if not rediscovered and (not row or row['id'] != item.get('history_id')):
            return None
        magnet_hash = _magnet_hash(url)
        if not row and magnet_hash and self._hash_owner(connection, magnet_hash):
            connection.execute('INSERT OR IGNORE INTO duplicate_urls(url_hash,torrent_hash) VALUES (?,?)',
                               (key, magnet_hash))
        alias = connection.execute('SELECT torrent_hash,retired FROM duplicate_urls WHERE url_hash=?',
                                   (key,)).fetchone()
        owner = self._hash_owner(connection, alias['torrent_hash']) if alias else None
        known = owner or row
        detail_owner = self._detail_owner(connection, detail_key, known) if detail_key else None
        if detail_url:
            self._remember_detail(connection, detail_owner or known, feed['id'], source, url, detail_url)
        if detail_owner and (not known or detail_owner['id'] != known['id']):
            if detail_owner['status'] != 'failed' or detail_owner['feed_id'] != feed['id']:
                return None
            if not known:
                self._replace_url(connection, detail_owner, key, url)
                row = detail_owner
        if row and (row['kind'] != 'download' or row['status'] != 'failed' or row['feed_id'] != feed['id']):
            return None
        if alias:
            if owner:
                if (row or alias['retired'] or owner['status'] != 'failed' or owner['feed_id'] != feed['id']
                        or not rediscovered):
                    if row and row['next_retry_at'] is not None:
                        connection.execute('UPDATE downloads SET next_retry_at=NULL WHERE id=?', (row['id'],))
                    return None
                self._replace_url(connection, owner, key, url)
                row = owner
            connection.execute('DELETE FROM duplicate_urls WHERE url_hash=?', (key,))
        if row:
            if not rediscovered and (row['feed_url_hash'] != source or row['retry_policy'] != policy):
                return None
            due = row['next_retry_at']
            # A legacy failure (or an item from an edited source) can
            # join the queue only after it appears again in a matching feed.
            if rediscovered and row['feed_url_hash'] != source:
                # A feed ID can be reassigned to another site while a failed download is waiting.
                # Update the page before scheduling: a timed retry has no RSS item of its own.
                page = detail_url or (row['detail_url'] if _web_origin(row['detail_url']) == _web_origin(feed['url']) else '')
                connection.execute('UPDATE downloads SET detail_url=?,favorite_settings=? WHERE id=?',
                                   (page, json.dumps(_favorite_settings(feed)), row['id']))
            if rediscovered and (row['retry_policy'] != policy or row['feed_url_hash'] != source
                                 or row['title'] != values[1] or row['description'] != values[2] or alias):
                due = self._configure_row(connection, row, feed, item, source, policy)
            if not may_submit or (enabled and (due is None or due > now)):
                return None
            if row['torrent_hash']:
                # Old versions sometimes recorded several failed owners for
                # one hash. Keep the earliest one's retry budget authoritative.
                owner = self._hash_owner(connection, row['torrent_hash'].strip().lower())
                if owner['id'] != row['id']:
                    connection.execute('UPDATE downloads SET next_retry_at=NULL WHERE id=?', (row['id'],))
                    return None
            connection.execute("""UPDATE downloads SET feed_name=?,title=?,description=?,downloader=?,
                save_path=?,tags=?,category=?,size=coalesce(?,size),seeders=coalesce(?,seeders),
                leechers=coalesce(?,leechers),status='submitting',hash_claimed=0,updated_at=?,
                message='',attempts=attempts+1,next_retry_at=NULL,favorite_settings=? WHERE id=?""",
                values + stats + (now, json.dumps(_favorite_settings(feed)), row['id']))
            return row['id']
        if not may_submit or not rediscovered:
            return None
        cursor = connection.execute("""INSERT INTO downloads
            (feed_name,title,description,downloader,save_path,tags,category,size,seeders,leechers,status,
             url,feed_id,url_hash,created_at,updated_at,retry_count,retry_interval_minutes,feed_url_hash,retry_policy,torrent_hash,
             favorite_settings,detail_url,retry_enabled) VALUES (?,?,?,?,?,?,?,?,?,?,'submitting',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            values + stats + (url, feed['id'], key, now, now, feed.get('retry_count', DEFAULT_RETRY_COUNT),
                      feed.get('retry_interval_minutes', 10), source, policy, magnet_hash or '',
                      json.dumps(_favorite_settings(feed)), detail_url, enabled))
        if detail_key:
            connection.execute('INSERT INTO rss_detail_ids VALUES (?,?)', (detail_key, cursor.lastrowid))
        return cursor.lastrowid


    @staticmethod
    def _hash_owner(connection, torrent_hash, exclude_id=0):
        # Earlier versions could leave several failed rows for the same hash.
        # A live/accepted owner always takes precedence over those failures.
        return connection.execute("""SELECT * FROM downloads WHERE lower(trim(torrent_hash))=?
            AND kind='download' AND id!=? ORDER BY (status='failed'),id LIMIT 1""",
                                  (torrent_hash, exclude_id)).fetchone()

    @staticmethod
    def _replace_url(connection, owner, new_key, new_url):
        if owner['torrent_hash']:
            connection.execute("""INSERT OR REPLACE INTO duplicate_urls(url_hash,torrent_hash,retired)
                VALUES(?,?,1)""", (owner['url_hash'], owner['torrent_hash'].strip().lower()))
        connection.execute('UPDATE downloads SET url_hash=?,url=? WHERE id=?', (new_key, new_url, owner['id']))

    def claim_hash(self, url, torrent_hash):
        """Commit a global torrent reservation before any downloader request."""
        if not isinstance(torrent_hash, str) or not torrent_hash.strip():
            raise SubmissionRejected.known('未能识别种子哈希')
        torrent_hash = torrent_hash.strip().lower()
        key = _digest(url.strip())
        try:
            with self._connection() as connection, connection:
                connection.execute('BEGIN IMMEDIATE')
                row = connection.execute('''SELECT * FROM downloads
                    WHERE url_hash=? AND kind='download' ''', (key,)).fetchone()
                if not row or row['status'] != 'submitting':
                    raise SubmissionRejected.known('缺少待提交的下载记录')
                if row['hash_claimed']:
                    raise DuplicateTorrent()
                if row['torrent_hash'] and row['torrent_hash'].strip().lower() != torrent_hash:
                    raise SubmissionRejected.known('重试时种子哈希已变更，未提交下载请求')
                # A bookmark made during the metadata fetch can learn its own
                # verified hash even if dedup immediately folds this row into another.
                connection.execute('''UPDATE rss_favorites SET torrent_hash=? WHERE current_history_id=?
                    AND torrent_hash='' AND url=? AND feed_url_hash=?''',
                    (torrent_hash, row['id'], row['url'], row['feed_url_hash']))
                if row['detail_url']:
                    connection.execute('''UPDATE rss_favorites SET detail_url=?
                        WHERE detail_url='' AND feed_id=? AND torrent_hash=?
                        AND (feed_url_hash=? OR feed_url=?)''', (row['detail_url'], row['feed_id'], torrent_hash,
                                row['feed_url_hash'], _web_origin(row['detail_url'])))
                owner = self._hash_owner(connection, torrent_hash, exclude_id=row['id'])
                if owner and row['detail_url']:
                    self._remember_detail(connection, owner, row['feed_id'], row['feed_url_hash'], url, row['detail_url'])
                if owner is None or (row['torrent_hash'] and owner['status'] == 'failed'):
                    connection.execute('UPDATE downloads SET torrent_hash=?,hash_claimed=1,updated_at=? WHERE id=?',
                                       (torrent_hash, _now(), row['id']))
                    return

                connection.execute('UPDATE rss_detail_ids SET download_id=? WHERE download_id=?',
                                   (owner['id'], row['id']))
                if row['attempts'] == 1:
                    connection.execute('DELETE FROM downloads WHERE id=?', (row['id'],))
                else:
                    connection.execute("""UPDATE downloads SET status='failed',torrent_hash='',updated_at=?,
                        message='本次重试发现相同种子，已跳过' WHERE id=?""", (_now(), row['id']))
                if owner['status'] == 'failed' and owner['feed_id'] == row['feed_id'] and row['attempts'] == 1:
                    # A freshly validated signed URL replaces the failed owner's
                    # address without resetting the failure clock, log or budget.
                    self._replace_url(connection, owner, key, row['url'])
                    due = _retry_time(owner['updated_at'], owner['attempts'], row['retry_count'],
                                      row['retry_interval_minutes'], row['retry_enabled'])
                    connection.execute("""UPDATE downloads SET title=?,description=?,size=coalesce(?,size),
                        seeders=coalesce(?,seeders),leechers=coalesce(?,leechers),retry_count=?,
                        retry_interval_minutes=?,retry_enabled=?,retry_policy=?,
                        detail_url=CASE WHEN feed_url_hash!=? THEN ? ELSE detail_url END,
                        feed_url_hash=?,favorite_settings=?,next_retry_at=? WHERE id=?""", (row['title'], row['description'], row['size'], row['seeders'],
                                        row['leechers'], row['retry_count'],
                                        row['retry_interval_minutes'], row['retry_enabled'], row['retry_policy'],
                                        row['feed_url_hash'], row['detail_url'], row['feed_url_hash'],
                                        row['favorite_settings'], due, owner['id']))
                else:
                    connection.execute('INSERT OR REPLACE INTO duplicate_urls(url_hash,torrent_hash) VALUES (?,?)',
                                       (key, torrent_hash))
        except sqlite3.Error as error:
            raise SubmissionRejected.known('无法保存种子哈希，未提交下载请求') from error
        raise DuplicateTorrent()

    @staticmethod
    def track_created(db, identifier, added_at, client_type):
        """Apply the current cleanup policies only to a proved new downloader task."""
        db.execute('DELETE FROM missing_downloads WHERE download_id=?', (identifier,))
        if type(added_at) is not int or added_at <= 0 or client_type not in ('qbittorrent', 'transmission'):
            added_at = client_type = None
        db.execute("""UPDATE downloads SET task_removed_at=NULL,task_generation=task_generation+1,(expiry_added_at,expiry_client_type)=(
            SELECT ?,? FROM expiry_policies p WHERE p.feed_id=downloads.feed_id AND p.url_hash=downloads.feed_url_hash)
            WHERE id=?""", (added_at, client_type, identifier))
        if added_at is not None:
            db.execute("""INSERT INTO missing_downloads(download_id,added_at,client_type)
                SELECT d.id,?,? FROM downloads d JOIN missing_policies p
                ON p.feed_id=d.feed_id AND p.url_hash=d.feed_url_hash WHERE d.id=?""",
                       (added_at, client_type, identifier))

    @staticmethod
    def _record_submission(db, identifier, now, started_at, receipt, added_at, client_type, from_disabled_feed=False):
        pending = False
        if receipt and receipt.size_check_pending:
            pending = db.execute("""SELECT 1 FROM downloads d JOIN size_policies p
                ON p.feed_id=d.feed_id AND p.url_hash=d.feed_url_hash WHERE d.id=? AND (p.manual_only=0 OR ?)""",
                                 (identifier, from_disabled_feed)).fetchone() is not None
        reason = (receipt.pause_reason if receipt else '') or ('已开始下载，等待下载器上报大小' if pending else '')
        db.execute('UPDATE downloads SET task_name=? WHERE id=?',
                   (safe_task_name(receipt.task_name) if receipt else '', identifier))
        if receipt is not None:
            added_at, client_type = receipt.added_at, receipt.client_type
            if _rss_number(receipt.payload_size, 0) is not None:
                db.execute('UPDATE downloads SET size=? WHERE id=?', (receipt.payload_size, identifier))
        db.execute("""INSERT INTO rss_submissions(download_id,submitted_at,started_at,added_at,client_type,service_key,
            pause_reason,size_check_pending,from_disabled_feed)
            VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(download_id) DO UPDATE SET submitted_at=excluded.submitted_at,
            started_at=excluded.started_at,added_at=excluded.added_at,client_type=excluded.client_type,
            service_key=excluded.service_key,pause_reason=excluded.pause_reason,size_check_pending=excluded.size_check_pending,
            from_disabled_feed=excluded.from_disabled_feed""",
                   (identifier, now, started_at, added_at, client_type, receipt.service_key if receipt else None,
                    reason, pending, from_disabled_feed))
        feed_id, feed_name = db.execute('SELECT feed_id,feed_name FROM downloads WHERE id=?', (identifier,)).fetchone()
        record_daily_counts(db, now, feed_id, feed_name, downloaded=1)
        return reason

    def finish(self, identifier, downloader, torrent_hash, *, added_at=None, client_type=None, submitted=True,
               receipt=None, started_at=None, from_disabled_feed=False):
        if not isinstance(downloader, str) or not downloader.strip() or not isinstance(torrent_hash, str) or not torrent_hash.strip():
            raise ValueError('下载器名称及任务哈希不能为空')
        with self._connection() as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            now = _now()
            cursor = connection.execute("""UPDATE downloads SET status='success',downloader=?,
                torrent_hash=coalesce(nullif(torrent_hash,''),?),updated_at=?,message=''
                WHERE id=? AND kind='download' AND status='submitting'""",
                                        (downloader, torrent_hash, now, identifier))
            if cursor.rowcount != 1:
                raise ValueError('历史记录不存在或已经完成')
            if submitted:
                reason = self._record_submission(connection, identifier, now, started_at, receipt, added_at, client_type,
                                                 from_disabled_feed)
                self.track_created(connection, identifier, added_at, client_type)
                return reason

    def fail(self, identifier, message, uncertain=False):
        status = 'uncertain' if uncertain else 'failed'
        with self._connection() as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute("""SELECT attempts,retry_count,retry_interval_minutes,retry_enabled
                FROM downloads WHERE id=? AND kind='download' AND status='submitting'""", (identifier,)).fetchone()
            if not row:
                raise ValueError('历史记录不存在或已经完成')
            now = _now()
            due = _retry_time(now, row['attempts'], row['retry_count'], row['retry_interval_minutes'],
                              row['retry_enabled'] and not uncertain)
            connection.execute("UPDATE downloads SET status=?,updated_at=?,message=?,next_retry_at=? WHERE id=?",
                               (status, now, message, due, identifier))
            return row['attempts'], due

    def _activity_path(self, identifier):
        return self.path.with_name(f'.{self.path.name}.{identifier}.lock')

    @staticmethod
    def _lock_activity(path):
        # An exclusive transaction on a separate, empty SQLite file works across
        # processes and releases on process exit without blocking other records.
        guard = sqlite3.connect(path, timeout=0)
        try:
            guard.execute('BEGIN EXCLUSIVE')
        except sqlite3.Error as error:
            guard.close()
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise HistoryBusy() from None
            raise
        return guard

    @contextmanager
    def processing(self, identifier, *, for_expiry=False, for_missing=False, transfer_id=None, size_generation=None):
        """Protect a live request; a deleted or superseded reservation must skip I/O."""
        path = self._activity_path(identifier)
        guard = None
        try:
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                condition = "status='success' AND expiry_added_at IS NOT NULL" if for_expiry else "status='submitting'"
                if for_missing:
                    condition = "status='success' AND EXISTS (SELECT 1 FROM missing_downloads WHERE download_id=downloads.id)"
                params = (identifier,)
                if size_generation is not None:
                    condition = """kind='download' AND status='success' AND task_generation=? AND task_removed_at IS NULL
                        AND EXISTS (SELECT 1 FROM rss_submissions WHERE download_id=downloads.id AND size_check_pending=1)"""
                    params = (identifier, size_generation)
                if transfer_id is not None:
                    # The temporary issue can resolve during the RPC. Its parent
                    # stays guarded until the daemon returns, even if that row disappears.
                    condition = """kind='download' AND status='success' AND EXISTS (
                        SELECT 1 FROM downloads r WHERE r.id=? AND r.kind='transfer' AND r.status='submitting'
                        AND r.torrent_hash=lower(trim(downloads.torrent_hash)) AND r.downloader=downloads.downloader)"""
                    params = (identifier, transfer_id)
                row = db.execute(f"SELECT 1 FROM downloads WHERE id=? AND {condition}", params).fetchone()
                if row:
                    guard = self._lock_activity(path)
            yield guard is not None
        finally:
            if guard is not None:
                self._release_activity(path, guard)

    def _release_activity(self, path, guard):
        # Serialize opening/unlinking the guard with deletion and the next
        # request. A crashed worker may leave an unlocked file behind.
        try:
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                guard.close()
                path.unlink(missing_ok=True)
        except (sqlite3.Error, OSError):
            guard.close()

    @staticmethod
    def _related_history(db, record):
        digest = record['torrent_hash'].strip().lower()
        if record['kind'] == 'feed':
            return '', [record]
        if not digest:
            alias = db.execute('SELECT torrent_hash FROM duplicate_urls WHERE url_hash=?',
                               (record['url_hash'],)).fetchone()
            if alias:
                digest = alias['torrent_hash'].strip().lower()
        if not digest:
            return '', [record]
        rows = db.execute("""SELECT d.id,d.kind,d.url_hash,s.download_id IS NOT NULL AS submitted
            FROM downloads d LEFT JOIN rss_submissions s ON s.download_id=d.id AND d.kind='download' AND d.status='success'
            WHERE d.kind IN ('download','transfer') AND (d.id=? OR lower(trim(d.torrent_hash))=? OR d.url_hash IN
                (SELECT url_hash FROM duplicate_urls WHERE lower(trim(torrent_hash))=?)) ORDER BY id""",
                          (record['id'], digest, digest)).fetchall()
        return digest, rows

    def _ensure_idle(self, record_id):
        # Call under the history write transaction so the path cannot be replaced between checks.
        path = self._activity_path(record_id)
        if path.exists():
            with closing(self._lock_activity(path)):
                pass
            path.unlink()

    def _forget(self, db, digest, related, held=(), *, selected=None):
        survivor = None
        if selected is not None and digest:
            survivor = next((row for row in related if row['id'] != selected['id'] and row['submitted']), None)
        if survivor is not None:
            related = [selected]
        for row in related:
            if row['id'] not in held:
                self._ensure_idle(row['id'])
            if row['kind'] == 'feed':
                db.execute('UPDATE rss_reads SET history_id=NULL,token=NULL,lease_until=NULL WHERE history_id=?',
                           (row['id'],))
        if survivor is not None:
            # Signed enclosures and detail pages still identify a submitted torrent.
            db.execute('INSERT OR IGNORE INTO duplicate_urls(url_hash,torrent_hash) VALUES (?,?)',
                       (selected['url_hash'], digest))
            db.execute('UPDATE rss_detail_ids SET download_id=? WHERE download_id=?', (survivor['id'], selected['id']))
        else:
            if digest:
                db.execute('DELETE FROM duplicate_urls WHERE lower(trim(torrent_hash))=?', (digest,))
            db.executemany('DELETE FROM duplicate_urls WHERE url_hash=?', [(r['url_hash'],) for r in related])
        ids = [(r['id'],) for r in related]
        db.executemany('DELETE FROM rss_detail_ids WHERE download_id=?', ids)
        db.executemany('DELETE FROM completed_transfers WHERE download_id=?', ids)
        deleted = db.executemany('DELETE FROM downloads WHERE id=?', ids).rowcount
        # The selection endpoint reports only the user-visible submission.
        return min(1, deleted) if selected is not None else deleted

    def delete_history(self, record_id: int, *, selected_only=False, generation=None) -> int:
        """Forget plugin history and deduplication identities without contacting the downloader."""
        if type(record_id) is not int or not 1 <= record_id <= 2**63 - 1:
            raise ValueError('历史记录 ID 必须是正整数')
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            if selected_only:
                record = self._removal_record(db, record_id, generation, require_task=False)
            else:
                record = db.execute('SELECT id,kind,url_hash,torrent_hash FROM downloads WHERE id=?',
                                    (record_id,)).fetchone()
            if not record:
                return 0
            digest, related = self._related_history(db, record)
            return self._forget(db, digest, related, selected=record if selected_only else None)

    @staticmethod
    def _removal_record(db, record_id, generation, *, require_task=True):
        record = db.execute("""SELECT d.id,d.kind,d.url_hash,d.torrent_hash,d.downloader,d.task_name,
            d.task_generation,d.task_removed_at,d.replay_guard,d.feed_id,d.feed_name,s.submitted_at,
            (s.client_type IS NOT NULL AND s.added_at IS NULL) AS unconfirmed,
            coalesce(s.added_at,d.expiry_added_at,m.added_at) AS added_at,
            coalesce(s.client_type,d.expiry_client_type,m.client_type) AS client_type,s.service_key,
            coalesce(s.started_at,CASE WHEN d.attempts=1 THEN d.created_at END) AS started_at
            FROM downloads d LEFT JOIN rss_submissions s ON s.download_id=d.id AND d.kind='download' AND d.status='success'
            LEFT JOIN missing_downloads m ON m.download_id=d.id WHERE d.id=?""", (record_id,)).fetchone()
        if record is None:
            return None
        if record['submitted_at'] is None:
            raise HistoryBusy('该记录不在已提交下载历史中，请刷新后核对。')
        if type(generation) is not int or generation != record['task_generation']:
            raise HistoryBusy('任务已发生变化，请刷新运行历史后重新确认。')
        if not require_task:
            return record
        if record['task_removed_at'] or record['replay_guard']:
            raise HistoryBusy('该记录没有可移除的已提交任务，或正在重新下载。请刷新后核对。')
        digest = record['torrent_hash'].strip().lower()
        if not re.fullmatch(r'[a-f0-9]{40}(?:[a-f0-9]{24})?', digest) or not record['downloader']:
            raise HistoryBusy('缺少原下载器或完整种子哈希，无法核对要移除的任务。')
        if record['unconfirmed']:
            raise HistoryBusy('下载器未能确认原任务的创建时间，请在下载器中核对。')
        return record

    @staticmethod
    def _removal_target(record):
        target = {k: record[k] for k in ('downloader', 'added_at', 'client_type', 'submitted_at', 'started_at', 'service_key')}
        target['torrent_hash'] = record['torrent_hash'].strip().lower()
        return target

    def history_name_target(self, record_id, generation):
        with self._connection() as db:
            record = self._removal_record(db, record_id, generation, require_task=False)
            if record is None:
                return None
            return {key: record[key] for key in
                    ('id', 'task_generation', 'task_name', 'downloader', 'torrent_hash', 'added_at', 'client_type',
                     'service_key', 'submitted_at', 'task_removed_at')}

    def history_name_targets(self):
        with self._connection() as db:
            rows = db.execute("""SELECT d.id,d.task_generation,d.task_name,d.downloader,d.torrent_hash,s.submitted_at,
                coalesce(s.added_at,d.expiry_added_at,m.added_at) AS added_at,
                coalesce(s.client_type,d.expiry_client_type,m.client_type) AS client_type,s.service_key
                FROM downloads d JOIN rss_submissions s ON s.download_id=d.id
                LEFT JOIN missing_downloads m ON m.download_id=d.id
                WHERE d.kind='download' AND d.status='success' AND d.task_removed_at IS NULL
                ORDER BY d.downloader,d.id""")
            return [dict(row) for row in rows]

    def save_history_names(self, observations):
        updates = []
        for row, value in observations:
            name = safe_task_name(value)
            if name and name != row['task_name']:
                updates.append((name, row['id'], row['task_generation'], row['torrent_hash'], row['downloader'], row['task_name']))
        if updates:
            # The record can be renamed, replayed or deleted while the RPC is in flight.
            with self._connection() as db, db:
                db.executemany("""UPDATE downloads SET task_name=? WHERE id=? AND task_generation=?
                    AND torrent_hash=? AND downloader=? AND task_name=? AND task_removed_at IS NULL""", updates)

    def removal_target(self, record_id, generation):
        with self._connection() as db:
            record = self._removal_record(db, record_id, generation)
            return self._removal_target(record) if record else None

    def delete_with_task(self, record_id, generation, remove, *, selected_only=False):
        """Keep the dedup claim and serialize related jobs while the named downloader processes removal."""
        with ExitStack() as locks:
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                record = self._removal_record(db, record_id, generation)
                if record is None:
                    return 0, 'record_missing'
                digest, related = self._related_history(db, record)
                held = {row['id'] for row in related}
                for row in related:
                    path = self._activity_path(row['id'])
                    guard = self._lock_activity(path)
                    locks.callback(self._release_activity, path, guard)

            status = remove(self._removal_target(record))
            if status not in ('removed', 'missing'):
                raise RuntimeError('下载器未确认任务移除。')

            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                if selected_only and self._removal_record(db, record_id, generation) is None:
                    return 0, 'record_missing'
                _, related = self._related_history(db, record)
                if any(row['kind'] == 'download' and row['id'] not in held for row in related):
                    raise HistoryBusy('关联记录已发生变化，请刷新后核对下载器和历史。')
                if status == 'removed':
                    record_daily_counts(db, _now(), record['feed_id'], record['feed_name'], removed=1)
                return self._forget(db, digest, related, held, selected=record if selected_only else None), status

    def add_favorite(self, record_id, feeds=()):
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM downloads WHERE id=?', (record_id,)).fetchone()
            if not row:
                raise KeyError('历史记录不存在')
            if row['kind'] != 'download':
                raise ValueError('只有下载记录可以收藏')
            existing = db.execute(f'SELECT {_FAVORITE_PUBLIC} FROM rss_favorites WHERE current_history_id=?',
                                  (record_id,)).fetchone()
            if existing:
                return self._queue_favorite_cache(db, existing)
            if row['favorite_settings']:
                settings = json.loads(row['favorite_settings'])
            else:
                # A feed ID survives source edits. Never use it alone to select credentials.
                match = next((f for f in feeds if f['id'] == row['feed_id']
                              and _digest(f['url']) == row['feed_url_hash']), None)
                settings = _favorite_settings(match) if match else {'feed_url': '', 'proxy': False}
                settings['tags'] = row['tags']
            now = _now()
            fields = ('url', 'detail_url', 'torrent_hash', 'feed_id', 'feed_name', 'feed_url_hash', 'title',
                      'downloader', 'save_path', 'category', 'status', 'size', 'seeders', 'leechers')
            cursor = db.execute(f"""INSERT INTO rss_favorites
                ({','.join(fields)},history_id,current_history_id,created_at,updated_at,feed_url,proxy,tags)
                VALUES ({','.join('?' for _ in fields)},?,?,?,?,?,?,?)""",
                tuple(row[field] for field in fields) + (record_id, record_id, now, now, settings['feed_url'],
                                                         settings['proxy'], settings['tags']))
            saved = db.execute(f'SELECT {_FAVORITE_PUBLIC} FROM rss_favorites WHERE id=?',
                               (cursor.lastrowid,)).fetchone()
            return self._queue_favorite_cache(db, saved)

    @staticmethod
    def _queue_favorite_cache(db, saved):
        if saved['source_mode'] == 'link' and saved['torrent_hash']:
            db.execute('UPDATE rss_favorites SET cache_pending=1 WHERE id=? AND cache_pending=0', (saved['id'],))
        return dict(saved)

    def favorite_cache_guard(self):
        # Keep HTTP reads serialized across overlapping plugin instances without locking the history database.
        return closing(self._lock_activity(self._activity_path('favorite-cache')))

    def next_favorite_to_cache(self):
        with self._connection() as db:
            row = db.execute('''SELECT id,url,feed_id,feed_url_hash,feed_url,proxy,torrent_hash FROM rss_favorites
                WHERE cache_pending=1 AND metainfo IS NULL ORDER BY id LIMIT 1''').fetchone()
            return dict(row) if row else None

    def finish_favorite_cache(self, favorite_id):
        with self._connection() as db:
            db.execute('UPDATE rss_favorites SET cache_pending=0 WHERE id=?', (favorite_id,))

    def get_favorite(self, favorite_id):
        """Private replay snapshot. It may contain a signed enclosure and torrent bytes."""
        with self._connection() as db:
            row = db.execute('SELECT * FROM rss_favorites WHERE id=?', (favorite_id,)).fetchone()
            return dict(row) if row else None

    def save_metainfo(self, favorite_id, expected_hash, content):
        """Cache bytes verified by the downloader adapter against the saved full hash."""
        if not isinstance(content, bytes) or not 0 < len(content) <= 20 * 1024 * 1024:
            raise ValueError('种子内容为空或超过 20 MiB')
        with self._connection() as db:
            return bool(db.execute("""UPDATE rss_favorites SET metainfo=?,cache_pending=0 WHERE id=?
                AND lower(trim(torrent_hash))=? AND metainfo IS NULL""",
                (content, favorite_id, expected_hash.strip().lower())).rowcount)

    def delete_favorite(self, favorite_id):
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            return self._delete_favorite(db, favorite_id)

    def delete_history_favorite(self, record_id, generation):
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            if self._removal_record(db, record_id, generation, require_task=False) is None:
                return 0
            favorite = db.execute('SELECT id FROM rss_favorites WHERE current_history_id=?', (record_id,)).fetchone()
            return self._delete_favorite(db, favorite['id']) if favorite else 0

    def _delete_favorite(self, db, favorite_id):
        # After a process exit the durable reservation still protects RSS.
        # Only a live replay needs its bookmark until the result is recorded.
        active = db.execute("""SELECT d.id FROM downloads d JOIN rss_favorites f
            ON lower(trim(d.torrent_hash))=lower(trim(f.torrent_hash))
            WHERE f.id=? AND f.replay_status='submitting' AND d.replay_guard='submitting'""", (favorite_id,)).fetchall()
        for row in active:
            path = self._activity_path(row['id'])
            if path.exists():
                with closing(self._lock_activity(path)):
                    pass
        return db.execute('DELETE FROM rss_favorites WHERE id=?', (favorite_id,)).rowcount

    @contextmanager
    def _replaying(self, favorite_id):
        guard = None
        try:
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                favorite = db.execute('SELECT * FROM rss_favorites WHERE id=?', (favorite_id,)).fetchone()
                if not favorite:
                    raise KeyError('收藏不存在')
                favorite = dict(favorite)
                digest = favorite['torrent_hash'].strip().lower()
                if not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', digest):
                    raise ValueError('收藏缺少已确认的种子哈希，无法校验重新下载的资源')
                favorite['torrent_hash'] = digest
                key = _digest(favorite['url'].strip())
                rows = db.execute("""SELECT * FROM downloads WHERE kind='download'
                    AND (lower(trim(torrent_hash))=? OR url_hash=? OR id=?) ORDER BY id""",
                    (digest, key, favorite['current_history_id'])).fetchall()
                for existing in rows:
                    self._ensure_idle(existing['id'])
                if any(r['replay_guard'] or r['status'] in ('submitting', 'uncertain') for r in rows):
                    raise HistoryBusy('已有提交正在处理或结果待确认，请先核对下载器中的任务')
                favorite['other_downloaders'] = sorted({
                    r['downloader'] for r in rows if r['downloader'] != favorite['downloader']
                    and r['torrent_hash'].strip().lower() == digest and r['status'] == 'success'
                })
                # A second feed may now own the same hash or the old URL. Keep its
                # historical settings, retry budget, and cleanup ownership intact.
                candidates = [r for r in rows if r['torrent_hash'].strip().lower() == digest
                              and all(r[k] == favorite[k] for k in ('downloader', 'feed_id', 'feed_url_hash'))]
                row = next((r for r in candidates if r['id'] == favorite['current_history_id']),
                           candidates[0] if candidates else None)
                now = _now()
                accepted = row is not None and row['status'] == 'success'
                if row:
                    identifier = row['id']
                    db.execute("""UPDATE downloads SET replay_guard='submitting', attempts=attempts+1,
                        status=CASE WHEN status='success' THEN status ELSE 'submitting' END,
                        detail_url=coalesce(nullif(detail_url,''),?),next_retry_at=NULL WHERE id=?""",
                               (favorite['detail_url'], identifier))
                else:
                    if any(r['url_hash'] == key for r in rows):
                        key = 'favorite:' + str(favorite_id)
                    settings = json.dumps({k: favorite[k] for k in ('feed_url', 'proxy', 'tags')})
                    identifier = db.execute("""INSERT INTO downloads
                        (url_hash, url, feed_id, feed_name, title, downloader, save_path, tags, category,
                         torrent_hash, feed_url_hash, size, seeders, leechers, favorite_settings, created_at,
                         updated_at, detail_url, status, replay_guard, retry_enabled)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'submitting','submitting',0)""",
                        (key, favorite['url'], favorite['feed_id'], favorite['feed_name'], favorite['title'],
                         favorite['downloader'], favorite['save_path'], favorite['tags'] or '', favorite['category'],
                         digest, favorite['feed_url_hash'], favorite['size'], favorite['seeders'], favorite['leechers'],
                         settings, now, now, favorite['detail_url'])).lastrowid
                path = self._activity_path(identifier)
                guard = self._lock_activity(path)
                db.execute("""UPDATE rss_favorites SET replay_status='submitting', replay_message='', updated_at=?
                    WHERE id=?""", (now, favorite_id))
                db.execute("""UPDATE rss_favorites SET current_history_id=? WHERE id=? AND NOT EXISTS
                    (SELECT 1 FROM rss_favorites WHERE current_history_id=? AND id!=?)""",
                    (identifier, favorite_id, identifier, favorite_id))
            yield favorite, identifier, accepted
        finally:
            if guard is not None:
                self._release_activity(path, guard)

    def redownload_favorite(self, favorite_id, submit):
        """Replay explicitly while preserving the RSS hash claim across I/O and process exits.

        submit(snapshot, verify_hash) must verify the full source hash before it can add a task.
        Only a definite pre-submit failure or explicit rejection permits another manual attempt.
        """
        with self._replaying(favorite_id) as (favorite, identifier, accepted):
            digest = favorite['torrent_hash']
            verified = False

            def verify_hash(actual, *, absent_downloaders=()):
                nonlocal verified
                if not isinstance(actual, str) or actual.strip().lower() != digest:
                    raise SubmissionRejected.known('种子哈希与收藏记录不符，未提交下载请求')
                if not set(favorite['other_downloaders']).issubset(absent_downloaders):
                    raise SubmissionRejected.known('其他下载器中的同种任务尚未核对，未提交下载请求')
                verified = True

            reused = False
            task = None
            started_at = _now()
            try:
                task = submit(favorite, verify_hash)
                if (not verified or not isinstance(task, (tuple, list)) or len(task) < 2
                        or not isinstance(task[0], str) or not task[0].strip()
                        or not isinstance(task[1], str) or task[1].lower() not in (digest, digest[:40])):
                    raise RuntimeError('下载器未返回可验证的任务')
                reused = isinstance(task, ExistingTask)
                status = 'success'
                message = '已复用下载器中的现有任务' if reused else '已重新添加下载任务'
            except SubmissionRejected as error:
                status = 'failed'
                message = error.public_message or '下载器明确拒绝或提交前检查失败'
            except Exception:
                status = 'uncertain'
                message = '重新下载结果待确认，请先核对下载器中的任务'

            now = _now()
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("""UPDATE downloads SET replay_guard=?, status=?, updated_at=?, message=? WHERE id=?""",
                           ('uncertain' if status == 'uncertain' else '', 'success' if accepted else status,
                            now, message, identifier))
                if reused:
                    db.execute('UPDATE downloads SET task_removed_at=NULL WHERE id=?', (identifier,))
                if status == 'success' and not reused:
                    receipt = task if isinstance(task, CreatedTask) else None
                    birth = receipt.added_at if receipt and receipt.cleanup_verified else None
                    client = receipt.client_type if birth else None
                    self.track_created(db, identifier, birth, client)
                    db.execute('DELETE FROM completed_transfers WHERE download_id=?', (identifier,))
                    self._record_submission(db, identifier, now, started_at, receipt, birth, client)
                db.execute("""UPDATE rss_favorites SET replay_status=?,replay_message=?,updated_at=? WHERE id=?""",
                           (status, message, now, favorite_id))
            return {'success': status == 'success', 'status': status, 'reused': reused, 'message': message,
                    'record_id': identifier}

    def _page_filter(self, search, status, feed_id, page, page_size, *, history=False, kind='', tag='', category=''):
        if type(page) is not int or not 1 <= page <= 1000000 or type(page_size) is not int or not 1 <= page_size <= 200:
            raise ValueError('页码必须为 1 至 1000000，每页数量为 1 至 200')
        if not all(isinstance(value, str) for value in (search, status, feed_id, kind, tag, category)):
            raise ValueError('筛选参数必须为文本')
        if status and status not in self.STATUSES and not (history and status == 'removed'):
            raise ValueError('历史状态无效')
        if kind not in ('', 'feed', 'download', 'transfer'):
            raise ValueError('历史类型无效')
        clauses, parameters = [], []
        if search:
            fields = ('title', 'url', 'feed_name', 'feed_id', 'torrent_hash', 'downloader', 'category')
            if history:
                fields += ('task_name',)
            clauses.append('(' + ' OR '.join(f"instr(lower({col}), lower(?)) > 0" for col in fields) + ')')
            parameters.extend([search] * len(fields))
        if history and status == 'removed':
            clauses.append('task_removed_at IS NOT NULL')
        elif status:
            clauses.append('status=?')
            parameters.append(status)
            if history and status == 'success':
                clauses.append('task_removed_at IS NULL')
        if tag:
            clauses.append('has_tag(tags, ?)')
            parameters.append(tag)
        for field, value in (('feed_id', feed_id), ('kind', kind), ('category', category)):
            if value:
                clauses.append(field + '=?')
                parameters.append(value)
        return (' WHERE ' + ' AND '.join(clauses) if clauses else ''), parameters

    def query_favorites(self, search='', status='', feed_id='', page=1, page_size=50, tag='', category=''):
        where, parameters = self._page_filter(search, status, feed_id, page, page_size, tag=tag, category=category)
        with self._connection() as db:
            db.execute('BEGIN')
            total = db.execute('SELECT count(*) FROM rss_favorites' + where, parameters).fetchone()[0]
            rows = db.execute(f'SELECT {_FAVORITE_PUBLIC} FROM rss_favorites' + where +
                              ' ORDER BY id DESC LIMIT ? OFFSET ?', parameters + [page_size, (page - 1) * page_size])
            return {'items': [dict(row) for row in rows], 'total': total, 'page': page, 'page_size': page_size}

    def query(self, search='', status='', feed_id='', page=1, page_size=50, kind='', tag='', category=''):
        where, parameters = self._page_filter(search, status, feed_id, page, page_size,
                                              history=True, kind=kind, tag=tag, category=category)
        with self._connection() as db:
            db.execute('BEGIN')
            total = db.execute('SELECT count(*) FROM submitted_downloads' + where, parameters).fetchone()[0]
            rows = db.execute("""SELECT id,title,task_name,feed_id,feed_name,downloader,save_path,tags,category,
                torrent_hash,kind,status,created_at,updated_at,d.submitted_at,task_generation,task_removed_at,size,seeders,leechers,
                (r.added_at IS NULL OR coalesce(r.service_key,'')='') AS needs_task_preview,
                (r.client_type IS NOT NULL AND r.added_at IS NULL) AS task_identity_unconfirmed,
                r.pause_reason,
                detail_url,(SELECT f.id FROM rss_favorites f WHERE f.current_history_id=d.id) AS favorite_id
                FROM submitted_downloads d JOIN rss_submissions r ON r.download_id=d.id""" + where + ' ORDER BY d.submitted_at DESC,id DESC LIMIT ? OFFSET ?',
                              parameters + [page_size, (page - 1) * page_size])
            return {'items': [dict(row) for row in rows], 'total': total, 'page': page, 'page_size': page_size}

    def filter_options(self):
        with self._connection() as db:
            rows = db.execute("""SELECT DISTINCT tags,category FROM submitted_downloads
                UNION SELECT tags,category FROM rss_favorites""")
            tags, categories = set(), set()
            for row in rows:
                tags.update(_tag_values(row['tags']))
                if row['category']:
                    categories.add(row['category'])
        def ordered(values):
            return sorted(values, key=lambda v: (v.casefold(), v))
        return {'tags': ordered(tags), 'categories': ordered(categories)}

    def historical_feeds(self):
        with self._connection() as connection:
            rows = connection.execute("""SELECT feed_id, feed_name FROM submitted_downloads
                WHERE id IN (SELECT max(id) FROM submitted_downloads GROUP BY feed_id)
                ORDER BY id DESC""")
            names = {row['feed_id']: row['feed_name'] for row in rows}
            for row in connection.execute('''SELECT feed_id,feed_name FROM rss_favorites
                WHERE id IN (SELECT max(id) FROM rss_favorites GROUP BY feed_id) ORDER BY id DESC'''):
                names.setdefault(row['feed_id'], row['feed_name'])
            return list(names.items())

    def counts(self):
        with self._connection() as connection:
            result = {status: 0 for status in self.STATUSES}
            result.update({row['status']: row['amount'] for row in connection.execute(
                'SELECT status,count(*) AS amount FROM downloads GROUP BY status')})
        result['total'] = sum(result.values())
        return result


def _matches(feed, item):
    text = str(item.get('title') or '') + ' ' + str(item.get('description') or '')
    text = html.unescape(re.sub(r'<[^>]*>', ' ', text)).casefold()
    if any(word.casefold() in text for word in feed.get('blacklist', [])):
        return False
    included = feed.get('whitelist', [])
    return not included or any(word.casefold() in text for word in included)


def _download_url(item):
    value = item.get('enclosure') or item.get('link')
    if not isinstance(value, str):
        return None
    value = value.strip()
    if _http_url(value):
        return value
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() == 'magnet' and parsed.query:
            return value
    except ValueError:
        pass
    return None


class RssEngine:
    def __init__(self, store, fetch, submit, *, current=lambda: True, on_event=None, log=lambda *args, **kwargs: None):
        self.store, self.fetch, self.submit = store, fetch, submit
        self.current = current
        self.on_event = on_event
        self.log = log

    @staticmethod
    def _counters():
        return {name: 0 for name in ('seen', 'filtered', 'duplicate', 'downloaded',
                                     'failed', 'uncertain', 'invalid', 'fetch_failed')}

    def retry_due(self, feed):
        counters = self._counters()
        # Protected feeds can retry only from a live RSS batch that passed its limits.
        # A stored URL can outlive a bookmark, including across disable/re-enable.
        if feed.get('max_new_per_refresh'):
            return counters
        if not self.current() or not self.store.configure_retries(feed, from_worker=True):
            return counters
        if feed.get('enabled', True):
            for item in self.store.due_items(feed):
                if not self.current():
                    break
                counters['seen'] += 1
                self._process(feed, item, item['enclosure'], counters, rediscovered=False)
        return counters

    def refresh(self, feed, *, fetch=None, manual=False):
        counters = self._counters()
        if not self.current() or (not manual and not feed.get('enabled', True)):
            return counters
        try:
            items = (fetch or self.fetch)(feed)
        except Exception:
            counters['fetch_failed'] = 1
            return counters
        if items is SKIPPED_READ:
            return counters
        if not isinstance(items, (list, tuple)):
            counters['fetch_failed'] = 1
            return counters
        batch = []
        for item in items:
            if not self.current():
                return counters
            counters['seen'] += 1
            url = _download_url(item) if isinstance(item, dict) else None
            if not url or not isinstance(item.get('title'), str) or not item['title'].strip():
                counters['invalid'] += 1
                continue
            if not _matches(feed, item):
                counters['filtered'] += 1
                continue
            batch.append((item, url))

        permitted = None
        if feed.get('max_new_per_refresh') and self.current():
            permitted, held, notice = self.store.batch_plan(feed, batch, len(items), manual=manual)
            if held:
                counters['held'] = held
                self.log(feed, '整批暂缓。' + (notice or f'本次暂缓 {held} 条'))
                if notice and self.on_event and self.current():
                    self.on_event(feed, '整批暂缓', '', notice, '')
                return counters
        for idx, (item, url) in enumerate(batch):
            if not self.current():
                break
            self._process(feed, item, url, counters, rediscovered=True,
                          may_submit=permitted is None or idx in permitted, manual=manual)
        return counters

    def _process(self, feed, item, url, counters, *, rediscovered, may_submit=True, manual=False):
        try:
            identifier = self.store.prepare(feed, item, url, rediscovered=rediscovered, may_submit=may_submit, manual=manual)
        except Exception:
            # Without a durable claim, never send a request to a downloader.
            self.log(feed, '下载提交失败，无法保存提交前的去重记录', error=True)
            counters['failed'] += 1
            return
        if identifier is None:
            counters['duplicate'] += 1
            return
        event = None
        try:
            with self.store.processing(identifier) as active:
                if active:
                    event = self._submit_reserved(feed, item, url, identifier, counters)
                else:
                    counters['duplicate'] += 1
        except (sqlite3.Error, OSError, HistoryBusy):
            counters['failed'] += 1
            self.log(feed, '未能处理下载任务，请检查数据库或等待当前请求完成', record_id=identifier, error=True)
        if event and self.on_event:
            action, detail, downloader = event
            self.on_event(feed, action, item['title'], detail, downloader, record_id=identifier)

    def _submit_reserved(self, feed, item, url, identifier, counters):
        started_at = _now()
        try:
            result = self.submit(feed, item, url)
            submitted = not isinstance(result, ExistingTask)
            added_at = client_type = None
            receipt = result if isinstance(result, CreatedTask) else None
            if receipt:
                if receipt.cleanup_verified and (feed.get('auto_remove_hours') or feed.get('remove_missing_content')):
                    added_at, client_type = result.added_at, result.client_type
                result = result[:2]
            if (not isinstance(result, (tuple, list)) or len(result) != 2
                    or not all(isinstance(value, str) and value.strip() for value in result)):
                raise RuntimeError('下载器没有返回可确认的任务标识')
        except DuplicateTorrent:
            self.log(feed, '已跳过哈希相同的种子', record_id=identifier)
            counters['duplicate'] += 1
        except SubmissionRejected as error:
            counters['failed'] += 1
            return self._record_failure(identifier, feed, uncertain=False, message=error.public_message)
        except Exception:
            counters['uncertain'] += 1
            return self._record_failure(identifier, feed, uncertain=True)
        else:
            try:
                detail = self.store.finish(identifier, result[0], result[1], added_at=added_at, client_type=client_type,
                                           submitted=submitted, receipt=receipt, started_at=started_at,
                                           from_disabled_feed=not feed.get('enabled', True))
            except Exception:
                # The committed submitting row still prevents duplicates if
                # persisting the accepted result fails or the process exits.
                counters['uncertain'] += 1
                return self._record_failure(identifier, feed, uncertain=True)
            else:
                if submitted:
                    counters['downloaded'] += 1
                    return '新增下载', detail, result[0]
                counters['duplicate'] += 1
                self.log(feed, '复用下载器已有任务，已跳过新增下载', record_id=identifier)

    def _record_failure(self, identifier, feed, uncertain, message=None):
        message = message or ('下载提交结果待确认；为避免重复下载，不会自动重发'
                              if uncertain else '下载器明确拒绝或提交前检查失败')
        try:
            attempt, due = self.store.fail(identifier, message, uncertain=uncertain)
        except Exception:
            # Leave the committed reservation intact if the database is unavailable.
            self.log(feed, f'{message}。未能写入重试状态，请检查数据库', record_id=identifier, error=True)
            return None
        action = '提交结果待确认' if uncertain else '下载提交失败'
        schedule = f'下次重试 {due}' if due else '本轮未安排重试'
        self.log(feed, f'{action}，第 {attempt} 次。{message}。{schedule}', record_id=identifier, error=True)
        return action, message, feed['downloader']
