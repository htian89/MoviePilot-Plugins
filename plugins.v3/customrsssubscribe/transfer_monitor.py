"""Observe accepted RSS tasks and retry local errors on their original downloader."""
from collections import defaultdict
from datetime import datetime, timedelta
import re

from .engine import _digest, _now, _retry_time


class TransferMonitor:
    def __init__(self, store, client, *, on_event=None):
        self.store = store
        self.client = client
        self.on_event = on_event

    def configure(self, feeds):
        by_id = {feed['id']: feed for feed in feeds}
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute("SELECT * FROM downloads WHERE kind='transfer' AND url_hash LIKE 'transfer:%'"):
                feed = by_id.get(row['feed_id'])
                if not feed or _digest(feed['url']) != row['feed_url_hash']:
                    db.execute("""UPDATE downloads SET next_retry_at=NULL,retry_enabled=0 WHERE id=?""", (row['id'],))
                    continue
                count, interval = feed['retry_count'], feed['retry_interval_minutes']
                due = (_retry_time(row['updated_at'], row['attempts'], count, interval, True)
                       if row['status'] == 'failed' else None)
                db.execute("""UPDATE downloads SET retry_count=?,retry_interval_minutes=?,
                              retry_enabled=1,next_retry_at=? WHERE id=?""", (count, interval, due, row['id']))

    def scan(self, feed, current=lambda: True):
        if not current():
            return
        with self.store._connection() as db:
            open_hashes = {r['url_hash'] for r in db.execute(
                "SELECT url_hash FROM downloads WHERE kind='transfer' AND feed_id=? AND url_hash LIKE 'transfer:%'",
                (feed['id'],))}
            rows = db.execute("""SELECT d.id,d.title,d.url,d.torrent_hash,d.downloader,d.save_path,d.tags,d.category
                FROM downloads d
                LEFT JOIN completed_transfers c ON c.download_id=d.id
                WHERE d.kind='download' AND d.status='success' AND d.feed_id=?
                AND d.feed_url_hash IN ('', ?) AND c.download_id IS NULL
                ORDER BY d.id""", (feed['id'], _digest(feed['url']))).fetchall()
        clients = defaultdict(dict)
        for row in rows:
            digest = row['torrent_hash'].strip().lower()
            if re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', digest):
                clients[row['downloader']].setdefault(digest, row)
        for name, tasks in clients.items():
            hashes = list(tasks)
            for start in range(0, len(hashes), 100):
                if not current():
                    return
                batch = hashes[start:start + 100]
                try:
                    states = self.client.inspect(name, batch)
                except Exception:
                    # A disconnected downloader says nothing about task presence or health.
                    continue
                for digest in batch:
                    if not current():
                        return
                    if digest not in states:
                        continue
                    state, detail = states[digest]
                    key = 'transfer:' + _digest(name + '\0' + digest)
                    if state == 'checking' or (state in ('active', 'paused') and key not in open_hashes):
                        continue
                    reserved = self._observe(feed, tasks[digest], digest, key, state, detail)
                    if reserved and current():
                        try:
                            with self.store.processing(reserved) as active:
                                if active and current():
                                    self.client.recover(name, digest, current=current)
                        except Exception:
                            # The request may already have reached the daemon. The
                            # reservation consumes one retry; confirm by observing again.
                            pass

    def _observe(self, feed, task, digest, key, state, detail):
        """Return the history ID only to the worker that reserved this recovery attempt."""
        now = _now()
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            # The RPC may return after deletion and even after a new submission of
            # the same hash. Only the original accepted row can own this observation.
            live = db.execute("""SELECT 1 FROM downloads d LEFT JOIN completed_transfers c ON c.download_id=d.id
                WHERE d.id=? AND d.kind='download' AND d.status='success' AND c.download_id IS NULL""",
                              (task['id'],)).fetchone()
            if not live:
                return False
            row = db.execute('SELECT * FROM downloads WHERE url_hash=?', (key,)).fetchone()
            if state in ('done', 'missing'):
                db.execute('INSERT OR IGNORE INTO completed_transfers(download_id) VALUES (?)', (task['id'],))
            if row and (row['feed_id'] != feed['id'] or not row['retry_enabled']):
                return False
            if state in ('active', 'done', 'missing', 'paused'):
                if row:
                    resolved = state in ('active', 'done')
                    message = {'done': '下载已完成', 'active': '原任务已恢复',
                               'missing': '原任务已移除，已停止自动恢复',
                               'paused': '原任务已暂停，已停止自动恢复'}[state]
                    db.execute("""UPDATE downloads SET status=?,message=?,updated_at=?,next_retry_at=NULL,
                        url_hash='closed-transfer:' || id WHERE id=?""",
                               ('success' if resolved else 'failed', message, now, row['id']))
                return False
            if state != 'error':
                return False
            count, interval = feed['retry_count'], feed['retry_interval_minutes']
            if not row:
                due = _retry_time(now, 1, count, interval, True)
                entry = db.execute("""INSERT INTO downloads(kind,url_hash,url,feed_id,feed_name,title,
                    downloader,save_path,tags,category,torrent_hash,feed_url_hash,status,message,attempts,
                    retry_count,retry_interval_minutes,created_at,updated_at,next_retry_at)
                    VALUES ('transfer',?,?,?,?,?,?,?,?,?,?,?,'failed',?,1,?,?,?,?,?)""",
                    (key, task['url'], feed['id'], feed['name'], task['title'], task['downloader'],
                     task['save_path'], task['tags'], task['category'], digest, _digest(feed['url']),
                     detail, count, interval, now, now, due))
                identifier, attempt = entry.lastrowid, 1
            elif row['status'] == 'submitting':
                # Give the asynchronous verify command time to enter the checking
                # state. Concurrent scans may hold an observation from before it ran.
                if datetime.fromisoformat(now) - datetime.fromisoformat(row['updated_at']) < timedelta(minutes=1):
                    return False
                due = _retry_time(now, row['attempts'], count, interval, True)
                db.execute("""UPDATE downloads SET status='failed',message=?,updated_at=?,next_retry_at=?
                           WHERE id=?""", (detail, now, due, row['id']))
                identifier, attempt = row['id'], row['attempts']
            else:
                if not row['next_retry_at'] or row['next_retry_at'] > now or row['attempts'] > count:
                    return False
                db.execute("""UPDATE downloads SET status='submitting',attempts=attempts+1,message=?,
                           next_retry_at=NULL,updated_at=? WHERE id=?""",
                           ('正在恢复原下载任务，等待下载器确认', now, row['id']))
                return row['id']
            self._log_failure(db, identifier, attempt, now, detail)
        if self.on_event is not None:
            self.on_event(feed, '下载任务出错', task['title'], detail, task['downloader'], record_id=task['id'])
        return False

    @staticmethod
    def _log_failure(db, identifier, attempt, timestamp, detail):
        db.execute('INSERT INTO download_failures(download_id,attempt,at,message) VALUES (?,?,?,?)',
                   (identifier, attempt, timestamp, detail))
