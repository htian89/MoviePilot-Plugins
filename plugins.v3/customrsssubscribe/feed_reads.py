"""Persist RSS read failures without creating history for healthy polls."""
from datetime import datetime, timedelta
from uuid import uuid4

from .engine import SKIPPED_READ, _digest, _now, _retry_time


class FeedReads:
    def __init__(self, store, *, on_event=None):
        self.store = store
        self.on_event = on_event

    def configure(self, feeds):
        """Reconcile schedules and invalidate requests for removed or replaced feeds."""
        active = {(f['id'], _digest(f['url'])): f for f in feeds if f.get('enabled', True)}
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute('SELECT * FROM rss_reads').fetchall():
                key = (row['feed_id'], row['source'])
                feed = active.pop(key, None)
                if feed is None:
                    if row['enabled']:
                        db.execute("""UPDATE rss_reads SET enabled=0,token=NULL,lease_until=NULL
                            WHERE feed_id=? AND source=?""", key)
                        db.execute('UPDATE downloads SET retry_enabled=0,next_retry_at=NULL WHERE id=?',
                                   (row['history_id'],))
                    continue
                count, interval = feed['retry_count'], feed['retry_interval_minutes']
                if row['enabled'] and (count, interval) == (row['retry_count'], row['interval_minutes']):
                    continue
                db.execute("""UPDATE rss_reads SET enabled=1,retry_count=?,interval_minutes=?
                    WHERE feed_id=? AND source=?""", (count, interval, *key))
                history = db.execute("SELECT updated_at,attempts FROM downloads WHERE id=? AND status='failed'",
                                     (row['history_id'],)).fetchone()
                if history:
                    due = _retry_time(history['updated_at'], history['attempts'], count, interval, True)
                    db.execute("""UPDATE downloads SET next_retry_at=?,retry_count=?,retry_interval_minutes=?,
                        retry_enabled=1 WHERE id=?""", (due, count, interval, row['history_id']))
            db.executemany("""INSERT INTO rss_reads(feed_id,source,retry_count,interval_minutes)
                VALUES(?,?,?,?)""", [(*key, feed['retry_count'], feed['retry_interval_minutes'])
                                      for key, feed in active.items()])

    def _claim(self, key, retry_only):
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT r.history_id,r.lease_until,d.next_retry_at FROM rss_reads r
                LEFT JOIN downloads d ON d.id=r.history_id WHERE r.feed_id=? AND r.source=? AND r.enabled=1""",
                             key).fetchone()
            now = _now()
            if not row or (row['lease_until'] and row['lease_until'] > now):
                return None
            due = row['next_retry_at']
            if (due is None and retry_only) or (due and due > now):
                return None
            # RSS reads have no downloader side effect. A new worker may repeat
            # a lost read after the lease expires; only the current token wins.
            token = uuid4().hex
            until = (datetime.fromisoformat(now) + timedelta(minutes=15)).isoformat()
            history_id = row['history_id'] if due else None
            db.execute('UPDATE rss_reads SET token=?,lease_until=?,history_id=? WHERE feed_id=? AND source=?',
                       (token, until, history_id, *key))
            return token, history_id

    def read(self, feed, fetch, *, retry_only=False):
        """Return items, SKIPPED_READ for skipped work, or False for a recorded read failure."""
        key = (feed['id'], _digest(feed['url']))
        claim = self._claim(key, retry_only)
        if not claim:
            return SKIPPED_READ
        token, history_id = claim
        message = ''
        try:
            items = fetch(feed)
        except Exception as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            items = False
            if type(status) is int and 100 <= status <= 599:
                message = f'RSS 读取失败，服务器返回 HTTP {status}'
        if items is None:
            message = 'RSS 链接可能已过期，请检查订阅源'
        elif not isinstance(items, (list, tuple)) and not message:
            message = 'RSS 读取失败，请检查订阅源及网络连接'

        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            state = db.execute("""SELECT retry_count,interval_minutes,failure_streak FROM rss_reads
                WHERE feed_id=? AND source=? AND token=?""", (*key, token)).fetchone()
            if not state:
                return SKIPPED_READ
            now = _now()
            streak = state['failure_streak'] + 1 if message else 0
            if message:
                history_id = self._save_failure(db, feed, key[1], history_id, message, now, state)
            else:
                if history_id is not None:
                    db.execute("""UPDATE downloads SET status='success',attempts=attempts+1,updated_at=?,
                        next_retry_at=NULL,message='RSS 读取已恢复' WHERE id=?""", (now, history_id))
                history_id = None
            db.execute("""UPDATE rss_reads SET history_id=?,failure_streak=?,token=NULL,lease_until=NULL
                WHERE feed_id=? AND source=?""", (history_id, streak, *key))
        if streak and streak % 3 == 0 and self.on_event is not None:
            self.on_event(feed, 'RSS 读取失败', '', f'连续失败 {streak} 次。{message}', '')
        return False if message else items

    @staticmethod
    def _save_failure(db, feed, source, history_id, message, now, state):
        count, interval = state['retry_count'], state['interval_minutes']
        if history_id is None:
            attempt = 1
            due = _retry_time(now, attempt, count, interval, True)
            # RSS source URLs may contain passkeys. Only a fingerprint is stored.
            cursor = db.execute("""INSERT INTO downloads
                (kind,url_hash,url,feed_id,feed_name,title,downloader,save_path,tags,category,status,
                 created_at,updated_at,message,attempts,feed_url_hash,retry_count,retry_interval_minutes,next_retry_at)
                VALUES('feed',?,'',?,?,'RSS 读取','','','','','failed',?,?,?,?,?,?,?,?)""",
                                ('feed:' + uuid4().hex, feed['id'], feed['name'], now, now, message,
                                 attempt, source, count, interval, due))
            history_id = cursor.lastrowid
        else:
            row = db.execute('SELECT attempts FROM downloads WHERE id=?', (history_id,)).fetchone()
            attempt = row['attempts'] + 1
            due = _retry_time(now, attempt, count, interval, True)
            db.execute("""UPDATE downloads SET feed_name=?,updated_at=?,message=?,attempts=?,
                retry_count=?,retry_interval_minutes=?,next_retry_at=? WHERE id=?""",
                       (feed['name'], now, message, attempt, count, interval, due, history_id))
        db.execute('INSERT INTO download_failures(download_id,attempt,at,message) VALUES(?,?,?,?)',
                   (history_id, attempt, now, message))
        return history_id
