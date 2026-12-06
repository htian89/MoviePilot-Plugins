"""Multi-feed RSS filtering and durable submission history, without host imports.

Only confirmed downloader acceptance is a success. A committed reservation is
created before contacting a downloader. Interrupted or ambiguous submissions are
kept and skipped, since retrying an unknown result could start a second task.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time
from urllib.parse import urlsplit


class SubmissionRejected(Exception):
    """A downloader explicitly rejected the request without accepting a task."""


class DuplicateTorrent(Exception):
    """Another submission already owns this torrent's info hash."""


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
        interval = raw.get('interval_minutes', 30)
        if type(interval) is not int or interval < 1 or interval > 525600:
            raise ValueError('刷新周期必须为 1 至 525600 的整数分钟')
        enabled, proxy = raw.get('enabled', True), raw.get('proxy', False)
        if type(enabled) is not bool or type(proxy) is not bool:
            raise ValueError('enabled 和 proxy 必须为布尔值')
        save_path = _string(raw.get('save_path', ''), '下载路径', required=True)
        if not PurePosixPath(save_path).is_absolute():
            raise ValueError('下载路径必须是绝对路径')
        result.append({
            'id': identifier,
            'name': _string(raw.get('name', 'RSS ' + str(position)), 'RSS 名称', True),
            'url': url,
            'enabled': enabled,
            'interval_minutes': interval,
            'whitelist': _words(raw.get('whitelist', []), '白名单'),
            'blacklist': _words(raw.get('blacklist', []), '黑名单'),
            'downloader': _string(raw.get('downloader', ''), '下载器', True),
            'save_path': save_path,
            'tags': ','.join(_words(raw.get('tags', ''), '标签', ',')),
            'category': _string(raw.get('category', ''), '分类'),
            'proxy': proxy,
        })
    return result


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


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
            connection.execute('CREATE INDEX IF NOT EXISTS ix_downloads_feed_status ON downloads(feed_id,status)')
            # A non-unique index also covers 1.0.1 successes, including torrents
            # that version previously submitted under multiple URLs.
            connection.execute('''CREATE INDEX IF NOT EXISTS ix_downloads_active_hash
                ON downloads(lower(trim(torrent_hash))) WHERE status != 'failed' ''')
            connection.execute('''CREATE TABLE IF NOT EXISTS duplicate_urls (
                url_hash TEXT PRIMARY KEY, torrent_hash TEXT NOT NULL
            )''')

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

    def prepare(self, feed, item, url):
        """Claim this exact URL once, committing before the external side effect."""
        url = url.strip()
        key = hashlib.sha256(url.encode('utf-8')).hexdigest()
        now = _now()
        values = (url, str(feed['id']), str(feed['name']), str(item.get('title') or ''),
                  str(feed['downloader']), str(feed['save_path']), str(feed.get('tags') or ''),
                  str(feed.get('category') or ''))
        with self._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                existing = connection.execute('SELECT id,status FROM downloads WHERE url_hash=?', (key,)).fetchone()
                if existing and existing['status'] != 'failed':
                    connection.commit()
                    return None
                alias = connection.execute('SELECT torrent_hash FROM duplicate_urls WHERE url_hash=?',
                                           (key,)).fetchone()
                if alias:
                    if self._has_active_hash(connection, alias['torrent_hash']):
                        connection.commit()
                        return None
                    connection.execute('DELETE FROM duplicate_urls WHERE url_hash=?', (key,))
                if existing:
                    connection.execute('''UPDATE downloads SET url=?,feed_id=?,feed_name=?,title=?,
                        downloader=?,save_path=?,tags=?,category=?,status='submitting',torrent_hash='',
                        updated_at=?,message='',attempts=attempts+1 WHERE id=?''',
                                       values + (now, existing['id']))
                    identifier = existing['id']
                else:
                    cursor = connection.execute('''INSERT INTO downloads
                        (url,feed_id,feed_name,title,downloader,save_path,tags,category,
                         status,url_hash,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,'submitting',?,?,?)''', values + (key, now, now))
                    identifier = cursor.lastrowid
                connection.commit()
                return identifier
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _has_active_hash(connection, torrent_hash):
        return connection.execute('''SELECT 1 FROM downloads
            WHERE lower(trim(torrent_hash))=? AND status != 'failed' LIMIT 1''', (torrent_hash,)).fetchone() is not None

    def claim_hash(self, url, torrent_hash):
        """Commit a global torrent reservation before any downloader request."""
        if not isinstance(torrent_hash, str) or not torrent_hash.strip():
            raise SubmissionRejected('未能识别种子哈希')
        torrent_hash = torrent_hash.strip().lower()
        key = hashlib.sha256(url.strip().encode('utf-8')).hexdigest()
        try:
            with self._connection() as connection, connection:
                connection.execute('BEGIN IMMEDIATE')
                row = connection.execute('''SELECT id,status,torrent_hash,attempts FROM downloads
                    WHERE url_hash=?''', (key,)).fetchone()
                if not row or row['status'] != 'submitting':
                    raise SubmissionRejected('缺少待提交的下载记录')
                if row['torrent_hash']:
                    raise DuplicateTorrent()
                if not self._has_active_hash(connection, torrent_hash):
                    connection.execute('UPDATE downloads SET torrent_hash=?,updated_at=? WHERE id=?',
                                       (torrent_hash, _now(), row['id']))
                    return

                # Cache the alias against the hash. Once its owner definitively
                # fails, prepare can retry either URL, including this alias.
                connection.execute('INSERT OR REPLACE INTO duplicate_urls(url_hash,torrent_hash) VALUES (?,?)',
                                   (key, torrent_hash))
                if row['attempts'] == 1:
                    connection.execute('DELETE FROM downloads WHERE id=?', (row['id'],))
                else:
                    # Preserve a previous failed download in the history.
                    connection.execute("""UPDATE downloads SET status='failed',torrent_hash=?,updated_at=?,
                        message='本次重试发现相同种子，已跳过' WHERE id=?""", (torrent_hash, _now(), row['id']))
        except sqlite3.Error as error:
            raise SubmissionRejected('无法保存种子哈希，未提交下载请求') from error
        raise DuplicateTorrent()

    def finish(self, identifier, downloader, torrent_hash):
        if not isinstance(downloader, str) or not downloader.strip() or not isinstance(torrent_hash, str) or not torrent_hash.strip():
            raise ValueError('下载器名称及任务哈希不能为空')
        with self._connection() as connection:
            cursor = connection.execute('''UPDATE downloads SET status='success',downloader=?,
                torrent_hash=coalesce(nullif(torrent_hash,''),?),
                updated_at=?,message='' WHERE id=? AND status='submitting' ''',
                                        (downloader, torrent_hash, _now(), identifier))
            if cursor.rowcount != 1:
                raise ValueError('历史记录不存在或已经完成')

    def fail(self, identifier, message, uncertain=False):
        status = 'uncertain' if uncertain else 'failed'
        with self._connection() as connection:
            cursor = connection.execute('''UPDATE downloads SET status=?,updated_at=?,message=?
                WHERE id=? AND status='submitting' ''', (status, _now(), str(message), identifier))
            if cursor.rowcount != 1:
                raise ValueError('历史记录不存在或已经完成')

    def query(self, search='', status='', feed_id='', page=1, page_size=50):
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 200:
            raise ValueError('页码必须为正整数，每页数量为 1 至 200')
        if status and status not in self.STATUSES:
            raise ValueError('历史状态无效')
        if not all(isinstance(value, str) for value in (search, status, feed_id)):
            raise ValueError('历史筛选参数必须为文本')
        clauses, parameters = [], []
        if search:
            literal = search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            clauses.append("(title LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\' OR feed_name LIKE ? ESCAPE '\\')")
            parameters += ['%' + literal + '%'] * 3
        if status:
            clauses.append('status=?')
            parameters.append(status)
        if feed_id:
            clauses.append('feed_id=?')
            parameters.append(feed_id)
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with self._connection() as connection:
            total = connection.execute('SELECT count(*) FROM downloads' + where, parameters).fetchone()[0]
            rows = connection.execute('SELECT * FROM downloads' + where + ' ORDER BY id DESC LIMIT ? OFFSET ?',
                                      parameters + [page_size, (page - 1) * page_size]).fetchall()
        return {'items': [dict(row) for row in rows], 'total': total, 'page': page, 'page_size': page_size}

    def historical_feeds(self):
        with self._connection() as connection:
            rows = connection.execute("""SELECT feed_id, feed_name FROM downloads
                WHERE id IN (SELECT max(id) FROM downloads GROUP BY feed_id)
                ORDER BY id DESC""")
            return [(row['feed_id'], row['feed_name']) for row in rows]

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
    def __init__(self, store, fetch, submit):
        self.store, self.fetch, self.submit = store, fetch, submit

    def refresh(self, feed):
        counters = {name: 0 for name in ('seen', 'filtered', 'duplicate', 'downloaded',
                                        'failed', 'uncertain', 'invalid', 'fetch_failed')}
        if not feed.get('enabled', True):
            return counters
        try:
            items = self.fetch(feed)
        except Exception:
            counters['fetch_failed'] = 1
            return counters
        if not isinstance(items, (list, tuple)):
            counters['fetch_failed'] = 1
            return counters
        for item in items:
            counters['seen'] += 1
            url = _download_url(item) if isinstance(item, dict) else None
            if not url or not isinstance(item.get('title'), str) or not item['title'].strip():
                counters['invalid'] += 1
                continue
            if not _matches(feed, item):
                counters['filtered'] += 1
                continue
            try:
                identifier = self.store.prepare(feed, item, url)
            except Exception:
                # Without a durable claim, never send a request to a downloader.
                counters['failed'] += 1
                continue
            if identifier is None:
                counters['duplicate'] += 1
                continue
            try:
                result = self.submit(feed, item, url)
                if (not isinstance(result, (tuple, list)) or len(result) != 2
                        or not all(isinstance(value, str) and value.strip() for value in result)):
                    raise RuntimeError('下载器没有返回可确认的任务标识')
            except DuplicateTorrent:
                counters['duplicate'] += 1
            except SubmissionRejected:
                self._record_failure(identifier, uncertain=False)
                counters['failed'] += 1
            except Exception:
                self._record_failure(identifier, uncertain=True)
                counters['uncertain'] += 1
            else:
                try:
                    self.store.finish(identifier, result[0], result[1])
                except Exception:
                    # The committed submitting row still prevents duplicates if
                    # persisting the accepted result fails or the process exits.
                    self._record_failure(identifier, uncertain=True)
                    counters['uncertain'] += 1
                else:
                    counters['downloaded'] += 1
        return counters

    def _record_failure(self, identifier, uncertain):
        message = ('下载提交结果待确认；为避免重复下载，不会自动重发'
                   if uncertain else '下载器明确拒绝或提交前检查失败；下次刷新可重试')
        try:
            self.store.fail(identifier, message, uncertain=uncertain)
        except Exception:
            # Leave the committed reservation intact if the database is unavailable.
            pass
