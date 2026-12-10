"""Multi-feed RSS filtering and durable submission history, without host imports.

Only confirmed downloader acceptance is a success. A committed reservation is
created before contacting a downloader. Interrupted or ambiguous submissions are
kept and skipped, since retrying an unknown result could start a second task.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit


SKIPPED_READ = object()
DEFAULT_RETRY_COUNT = 1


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
    """New task with a downloader-reported creation timestamp for expiry checks."""

    downloader: str
    torrent_hash: str
    added_at: int
    client_type: str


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
        notify = raw.get('notify', True)
        if type(notify) is not bool:
            raise ValueError('订阅通知开关必须为布尔值')
        save_path = _string(raw.get('save_path', ''), '下载路径')
        if save_path and not PurePosixPath(save_path).is_absolute():
            raise ValueError('下载路径必须是绝对路径')
        result.append({
            'id': identifier,
            'name': _string(raw.get('name', 'RSS ' + str(position)), 'RSS 名称', True),
            'url': url,
            'enabled': enabled,
            'notify': notify,
            'interval_minutes': interval,
            'retry_count': retry_count,
            'auto_remove_hours': retention,
            'remove_missing_content': remove_missing,
            'max_new_per_refresh': batch_limit,
            'retry_interval_minutes': retry_interval,
            'whitelist': _words(raw.get('whitelist', []), '白名单'),
            'blacklist': _words(raw.get('blacklist', []), '黑名单'),
            'downloader': _string(raw.get('downloader', ''), '下载器', True),
            'save_path': save_path,
            'tags': ','.join(_words(raw['tags'], '标签', ',')) if raw.get('tags') is not None else None,
            'category': _string(raw.get('category', ''), '分类'),
            'proxy': proxy,
        })
    return result


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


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


_FAVORITE_PUBLIC = """id, history_id, feed_name, feed_id, title, downloader, save_path,
    tags, category, torrent_hash, status, size, seeders, leechers, created_at, updated_at,
    replay_status, replay_message, (metainfo IS NOT NULL) AS has_metainfo,
    CASE WHEN metainfo IS NOT NULL THEN 'cached' WHEN lower(substr(url,1,7))='magnet:' THEN 'magnet'
         ELSE 'link' END AS source_mode"""


class HistoryStore:
    """SQLite history shared by refresh jobs, reloads, and future host processes."""
    STATUSES = ('submitting', 'success', 'failed', 'uncertain')

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        new = not self.path.exists()
        # Concurrent openers can encounter SQLITE_BUSY both while switching
        # journal mode and when starting the schema transaction.
        deadline = time.monotonic() + 10
        while True:
            try:
                self._initialize_schema()
                break
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        if new:
            os.chmod(str(self.path), 0o600)

    def _initialize_schema(self):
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
            connection.execute("""CREATE TABLE IF NOT EXISTS download_failures (
                download_id INTEGER NOT NULL, attempt INTEGER NOT NULL, at TEXT NOT NULL,
                message TEXT NOT NULL, PRIMARY KEY(download_id, attempt)
            )""")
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
            if 'retry_interval_minutes' not in columns:
                # Old versions kept only the last outcome. Keep its real attempt
                # number and timestamp, and leave old failures off the new queue.
                connection.execute("""INSERT INTO download_failures(download_id,attempt,at,message)
                    SELECT id,attempts,updated_at,message FROM downloads
                    WHERE status IN ('failed','uncertain') AND message != ''""")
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

            connection.execute("""CREATE TABLE IF NOT EXISTS rss_reads (
                feed_id TEXT NOT NULL, source TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                retry_count INTEGER NOT NULL, interval_minutes INTEGER NOT NULL,
                history_id INTEGER, token TEXT, lease_until TEXT, PRIMARY KEY(feed_id,source)
            )""")
            if 'failure_streak' not in {row['name'] for row in connection.execute('PRAGMA table_info(rss_reads)')}:
                connection.execute('ALTER TABLE rss_reads ADD COLUMN failure_streak INTEGER NOT NULL DEFAULT 0')
            connection.execute('''CREATE TABLE IF NOT EXISTS rss_batch_holds (
                feed_id TEXT PRIMARY KEY, source TEXT NOT NULL, batch_limit INTEGER NOT NULL
            )''')
            connection.execute('CREATE TABLE IF NOT EXISTS completed_transfers (download_id INTEGER PRIMARY KEY)')

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA busy_timeout=10000')
            connection.execute('PRAGMA synchronous=FULL')
            yield connection
        finally:
            connection.close()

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
            return [dict(row) for row in connection.execute("""SELECT id AS history_id,title,description,url AS enclosure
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

    def batch_plan(self, feed, batch, received):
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
                    if self._reserve(db, feed, item, url, rediscovered=True, may_submit=True) is not None:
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

    def prepare(self, feed, item, url, *, rediscovered=True, may_submit=True):
        """Claim a new or due URL atomically before contacting the downloader."""
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            if feed.get('max_new_per_refresh') and db.execute(
                    'SELECT 1 FROM rss_batch_holds WHERE feed_id=? AND source=?',
                    (feed['id'], _digest(feed['url']))).fetchone():
                return None
            return self._reserve(db, feed, item, url, rediscovered=rediscovered, may_submit=may_submit)

    def _reserve(self, connection, feed, item, url, *, rediscovered, may_submit):
        url = url.strip()
        key = _digest(url)
        detail_key = _detail_key(feed['url'], item, url) if rediscovered else None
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
        if detail_key:
            known = owner or row
            detail_owner = self._detail_owner(connection, detail_key, known)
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
            if rediscovered and (row['retry_policy'] != policy or row['feed_url_hash'] != source
                                 or row['title'] != values[1] or row['description'] != values[2] or alias):
                due = self._configure_row(connection, row, feed, item, source, policy)
            if not may_submit or due is None or due > now:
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
        if not may_submit or not rediscovered or not feed.get('enabled', True):
            return None
        cursor = connection.execute("""INSERT INTO downloads
            (feed_name,title,description,downloader,save_path,tags,category,size,seeders,leechers,status,
             url,feed_id,url_hash,created_at,updated_at,retry_count,retry_interval_minutes,feed_url_hash,retry_policy,torrent_hash,
             favorite_settings) VALUES (?,?,?,?,?,?,?,?,?,?,'submitting',?,?,?,?,?,?,?,?,?,?,?)""",
            values + stats + (url, feed['id'], key, now, now, feed.get('retry_count', DEFAULT_RETRY_COUNT),
                      feed.get('retry_interval_minutes', 10), source, policy, magnet_hash or '', json.dumps(_favorite_settings(feed))))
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
                owner = self._hash_owner(connection, torrent_hash, exclude_id=row['id'])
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
                        retry_interval_minutes=?,retry_enabled=?,retry_policy=?,feed_url_hash=?,next_retry_at=?
                        WHERE id=?""", (row['title'], row['description'], row['size'], row['seeders'],
                                        row['leechers'], row['retry_count'],
                                        row['retry_interval_minutes'], row['retry_enabled'], row['retry_policy'],
                                        row['feed_url_hash'], due, owner['id']))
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

    def finish(self, identifier, downloader, torrent_hash, *, added_at=None, client_type=None):
        if not isinstance(downloader, str) or not downloader.strip() or not isinstance(torrent_hash, str) or not torrent_hash.strip():
            raise ValueError('下载器名称及任务哈希不能为空')
        with self._connection() as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            cursor = connection.execute("""UPDATE downloads SET status='success',downloader=?,
                torrent_hash=coalesce(nullif(torrent_hash,''),?),updated_at=?,message=''
                WHERE id=? AND kind='download' AND status='submitting'""",
                                        (downloader, torrent_hash, _now(), identifier))
            if cursor.rowcount != 1:
                raise ValueError('历史记录不存在或已经完成')
            self.track_created(connection, identifier, added_at, client_type)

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
            connection.execute('INSERT INTO download_failures(download_id,attempt,at,message) VALUES (?,?,?,?)',
                               (identifier, row['attempts'], now, message))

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
    def processing(self, identifier, *, for_expiry=False, for_missing=False):
        """Protect a live request; a deleted or superseded reservation must skip I/O."""
        path = self._activity_path(identifier)
        guard = None
        try:
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                condition = "status='success' AND expiry_added_at IS NOT NULL" if for_expiry else "status='submitting'"
                if for_missing:
                    condition = "status='success' AND EXISTS (SELECT 1 FROM missing_downloads WHERE download_id=downloads.id)"
                row = db.execute(f"SELECT 1 FROM downloads WHERE id=? AND {condition}",
                                 (identifier,)).fetchone()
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

    def delete_history(self, record_id: int) -> int:
        """Forget a feed read or all plugin history and identities for one torrent."""
        if type(record_id) is not int or not 1 <= record_id <= 2**63 - 1:
            raise ValueError('历史记录 ID 必须是正整数')
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            record = db.execute('SELECT id,kind,url_hash,torrent_hash FROM downloads WHERE id=?',
                                (record_id,)).fetchone()
            if not record:
                return 0
            related = [record]
            if record['kind'] == 'feed':
                db.execute('UPDATE rss_reads SET history_id=NULL,token=NULL,lease_until=NULL WHERE history_id=?',
                           (record_id,))
            else:
                digest = record['torrent_hash'].strip().lower()
                if not digest:
                    alias = db.execute('SELECT torrent_hash FROM duplicate_urls WHERE url_hash=?',
                                       (record['url_hash'],)).fetchone()
                    if alias:
                        digest = alias['torrent_hash'].strip().lower()
                if digest:
                    related = db.execute("""SELECT id,url_hash FROM downloads WHERE kind IN ('download','transfer')
                        AND (id=? OR lower(trim(torrent_hash))=? OR url_hash IN
                            (SELECT url_hash FROM duplicate_urls WHERE lower(trim(torrent_hash))=?))""",
                                         (record_id, digest, digest)).fetchall()
                    db.execute('DELETE FROM duplicate_urls WHERE lower(trim(torrent_hash))=?', (digest,))
                for row in related:
                    path = self._activity_path(row['id'])
                    if path.exists():
                        # A live guard raises HistoryBusy and rolls back this entire deletion.
                        with closing(self._lock_activity(path)):
                            pass
                        path.unlink()
                db.executemany('DELETE FROM duplicate_urls WHERE url_hash=?', [(r['url_hash'],) for r in related])
            ids = [(r['id'],) for r in related]
            db.executemany('DELETE FROM rss_detail_ids WHERE download_id=?', ids)
            db.executemany('DELETE FROM completed_transfers WHERE download_id=?', ids)
            db.executemany('DELETE FROM download_failures WHERE download_id=?', ids)
            return db.executemany('DELETE FROM downloads WHERE id=?', ids).rowcount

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
                return dict(existing)
            if row['favorite_settings']:
                settings = json.loads(row['favorite_settings'])
            else:
                # A feed ID survives source edits. Never use it alone to select credentials.
                match = next((f for f in feeds if f['id'] == row['feed_id']
                              and _digest(f['url']) == row['feed_url_hash']), None)
                settings = _favorite_settings(match) if match else {'feed_url': '', 'proxy': False}
                settings['tags'] = row['tags']
            now = _now()
            fields = ('url', 'torrent_hash', 'feed_id', 'feed_name', 'feed_url_hash', 'title',
                      'downloader', 'save_path', 'category', 'status', 'size', 'seeders', 'leechers')
            cursor = db.execute(f"""INSERT INTO rss_favorites
                ({','.join(fields)},history_id,current_history_id,created_at,updated_at,feed_url,proxy,tags)
                VALUES ({','.join('?' for _ in fields)},?,?,?,?,?,?,?)""",
                tuple(row[field] for field in fields) + (record_id, record_id, now, now, settings['feed_url'],
                                                         settings['proxy'], settings['tags']))
            return dict(db.execute(f'SELECT {_FAVORITE_PUBLIC} FROM rss_favorites WHERE id=?',
                                   (cursor.lastrowid,)).fetchone())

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
            return bool(db.execute("""UPDATE rss_favorites SET metainfo=? WHERE id=?
                AND lower(trim(torrent_hash))=? AND metainfo IS NULL""",
                (content, favorite_id, expected_hash.strip().lower())).rowcount)

    def delete_favorite(self, favorite_id):
        with self._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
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
                        next_retry_at=NULL WHERE id=?""", (identifier,))
                else:
                    if any(r['url_hash'] == key for r in rows):
                        key = 'favorite:' + str(favorite_id)
                    settings = json.dumps({k: favorite[k] for k in ('feed_url', 'proxy', 'tags')})
                    identifier = db.execute("""INSERT INTO downloads
                        (url_hash, url, feed_id, feed_name, title, downloader, save_path, tags, category,
                         torrent_hash, feed_url_hash, size, seeders, leechers, favorite_settings, created_at,
                         updated_at, status, replay_guard, retry_enabled)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'submitting','submitting',0)""",
                        (key, favorite['url'], favorite['feed_id'], favorite['feed_name'], favorite['title'],
                         favorite['downloader'], favorite['save_path'], favorite['tags'] or '', favorite['category'],
                         digest, favorite['feed_url_hash'], favorite['size'], favorite['seeders'], favorite['leechers'],
                         settings, now, now)).lastrowid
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
                    birth = task.added_at if isinstance(task, CreatedTask) else None
                    client = task.client_type if isinstance(task, CreatedTask) else None
                    self.track_created(db, identifier, birth, client)
                    db.execute('DELETE FROM completed_transfers WHERE download_id=?', (identifier,))
                if status != 'success':
                    db.execute("""INSERT INTO download_failures(download_id,attempt,at,message)
                        SELECT id,attempts,?,? FROM downloads WHERE id=?""", (now, message, identifier))
                db.execute("""UPDATE rss_favorites SET replay_status=?,replay_message=?,updated_at=? WHERE id=?""",
                           (status, message, now, favorite_id))
            return {'success': status == 'success', 'status': status, 'reused': reused, 'message': message,
                    'record_id': identifier}

    def _page_filter(self, search, status, feed_id, page, page_size, *, history=False, kind=''):
        if type(page) is not int or not 1 <= page <= 1000000 or type(page_size) is not int or not 1 <= page_size <= 200:
            raise ValueError('页码必须为 1 至 1000000，每页数量为 1 至 200')
        if not all(isinstance(value, str) for value in (search, status, feed_id, kind)):
            raise ValueError('筛选参数必须为文本')
        if status and status not in self.STATUSES and not (history and status == 'removed'):
            raise ValueError('历史状态无效')
        if kind not in ('', 'feed', 'download', 'transfer'):
            raise ValueError('历史类型无效')
        clauses, parameters = [], []
        if search:
            fields = ('title', 'url', 'feed_name', 'feed_id', 'torrent_hash', 'downloader', 'category')
            clauses.append('(' + ' OR '.join(f"instr(lower({col}), lower(?)) > 0" for col in fields) + ')')
            parameters.extend([search] * len(fields))
        if history and status == 'removed':
            clauses.append('task_removed_at IS NOT NULL')
        elif status:
            clauses.append('status=?')
            parameters.append(status)
            if history and status == 'success':
                clauses.append('task_removed_at IS NULL')
        for field, value in (('feed_id', feed_id), ('kind', kind)):
            if value:
                clauses.append(field + '=?')
                parameters.append(value)
        return (' WHERE ' + ' AND '.join(clauses) if clauses else ''), parameters

    def query_favorites(self, search='', status='', feed_id='', page=1, page_size=50):
        where, parameters = self._page_filter(search, status, feed_id, page, page_size)
        with self._connection() as db:
            db.execute('BEGIN')
            total = db.execute('SELECT count(*) FROM rss_favorites' + where, parameters).fetchone()[0]
            rows = db.execute(f'SELECT {_FAVORITE_PUBLIC} FROM rss_favorites' + where +
                              ' ORDER BY id DESC LIMIT ? OFFSET ?', parameters + [page_size, (page - 1) * page_size])
            return {'items': [dict(row) for row in rows], 'total': total, 'page': page, 'page_size': page_size}

    def query(self, search='', status='', feed_id='', page=1, page_size=50, kind=''):
        where, parameters = self._page_filter(search, status, feed_id, page, page_size, history=True, kind=kind)
        with self._connection() as connection:
            connection.execute('BEGIN')
            total = connection.execute('SELECT count(*) FROM downloads' + where, parameters).fetchone()[0]
            rows = connection.execute("""SELECT *, (SELECT f.id FROM rss_favorites f
                WHERE f.current_history_id=downloads.id) AS favorite_id FROM downloads""" + where +
                                      ' ORDER BY id DESC LIMIT ? OFFSET ?',
                                      parameters + [page_size, (page - 1) * page_size]).fetchall()
            items = {row['id']: dict(row, attempt_log=[]) for row in rows}
            if items:
                placeholders = ','.join('?' for _ in items)
                events = connection.execute(f"""SELECT download_id,attempt,at,message FROM download_failures
                    WHERE download_id IN ({placeholders}) ORDER BY download_id,attempt""", tuple(items))
                for event in events:
                    items[event['download_id']]['attempt_log'].append(
                        {key: event[key] for key in ('attempt', 'at', 'message')})
            for item in items.values():
                for field in ('task_generation', 'description', 'feed_url_hash', 'favorite_settings', 'replay_guard', 'retry_policy', 'retry_enabled', 'hash_claimed', 'expiry_added_at', 'expiry_client_type'):
                    item.pop(field)
        return {'items': list(items.values()), 'total': total, 'page': page, 'page_size': page_size}

    def historical_feeds(self):
        with self._connection() as connection:
            rows = connection.execute("""SELECT feed_id, feed_name FROM downloads
                WHERE id IN (SELECT max(id) FROM downloads GROUP BY feed_id)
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
    def __init__(self, store, fetch, submit, *, current=lambda: True, on_event=None):
        self.store, self.fetch, self.submit = store, fetch, submit
        self.current = current
        self.on_event = on_event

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

    def refresh(self, feed, *, fetch=None):
        counters = self._counters()
        if not self.current() or not feed.get('enabled', True):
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
            permitted, held, notice = self.store.batch_plan(feed, batch, len(items))
            if held:
                counters['held'] = held
                if notice and self.on_event and self.current():
                    self.on_event(feed, '整批暂缓', '', notice, '')
                return counters
        for idx, (item, url) in enumerate(batch):
            if not self.current():
                break
            self._process(feed, item, url, counters, rediscovered=True, may_submit=permitted is None or idx in permitted)
        return counters

    def _process(self, feed, item, url, counters, *, rediscovered, may_submit=True):
        try:
            identifier = self.store.prepare(feed, item, url, rediscovered=rediscovered, may_submit=may_submit)
        except Exception:
            # Without a durable claim, never send a request to a downloader.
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
        if event and self.on_event:
            action, detail, downloader = event
            self.on_event(feed, action, item['title'], detail, downloader, record_id=identifier)

    def _submit_reserved(self, feed, item, url, identifier, counters):
        try:
            result = self.submit(feed, item, url)
            added_at = client_type = None
            if isinstance(result, CreatedTask):
                if (feed.get('auto_remove_hours') or feed.get('remove_missing_content')) and type(result.added_at) is int and result.added_at > 0:
                    added_at, client_type = result.added_at, result.client_type
                result = result[:2]
            if (not isinstance(result, (tuple, list)) or len(result) != 2
                    or not all(isinstance(value, str) and value.strip() for value in result)):
                raise RuntimeError('下载器没有返回可确认的任务标识')
        except DuplicateTorrent:
            counters['duplicate'] += 1
        except SubmissionRejected as error:
            counters['failed'] += 1
            return self._record_failure(identifier, feed, uncertain=False, message=error.public_message)
        except Exception:
            counters['uncertain'] += 1
            return self._record_failure(identifier, feed, uncertain=True)
        else:
            try:
                self.store.finish(identifier, result[0], result[1], added_at=added_at, client_type=client_type)
            except Exception:
                # The committed submitting row still prevents duplicates if
                # persisting the accepted result fails or the process exits.
                counters['uncertain'] += 1
                return self._record_failure(identifier, feed, uncertain=True)
            else:
                counters['downloaded'] += 1
                if not isinstance(result, ExistingTask):
                    return '新增下载', '', result[0]

    def _record_failure(self, identifier, feed, uncertain, message=None):
        message = message or ('下载提交结果待确认；为避免重复下载，不会自动重发'
                              if uncertain else '下载器明确拒绝或提交前检查失败')
        try:
            self.store.fail(identifier, message, uncertain=uncertain)
        except Exception:
            # Leave the committed reservation intact if the database is unavailable.
            return None
        return ('提交结果待确认' if uncertain else '下载提交失败', message, feed['downloader'])
