"""Keep the current RSS read lease, failure streak and retry deadline for each source."""
from datetime import datetime, timedelta
from uuid import uuid4

from .engine import SKIPPED_READ, _digest, _now, _retry_time, record_daily_counts


class FeedReads:
    def __init__(self, store, *, on_event=None, log=lambda *args, **kwargs: None):
        self.store = store
        self.on_event = on_event
        self.log = log

    def configure(self, feeds, *, configured=None):
        """Reconcile schedules and invalidate requests for removed or replaced feeds."""
        active = {(f['id'], _digest(f['url'])): f for f in feeds if f.get('enabled', True)}
        known = {(f['id'], _digest(f['url'])): f for f in configured} if configured is not None else active
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            rows = {(row['feed_id'], row['source']): row for row in db.execute('SELECT * FROM rss_reads')}
            for key, row in rows.items():
                if key not in known:
                    if configured is not None:
                        db.execute('DELETE FROM rss_reads WHERE feed_id=? AND source=?', key)
                    elif row['enabled'] or row['token']:
                        db.execute("""UPDATE rss_reads SET enabled=0,token=NULL,lease_until=NULL,next_retry_at=NULL
                            WHERE feed_id=? AND source=?""", key)
            for key, feed in known.items():
                enabled = key in active
                count, interval = feed['retry_count'], feed['retry_interval_minutes']
                row = rows.get(key)
                if row is None:
                    db.execute("""INSERT INTO rss_reads(feed_id,source,enabled,retry_count,interval_minutes)
                        VALUES(?,?,?,?,?)""", (*key, enabled, count, interval))
                    continue
                if (enabled, count, interval) == (row['enabled'], row['retry_count'], row['interval_minutes']):
                    continue
                due = (_retry_time(row['failed_at'], row['attempts'], count, interval, enabled)
                       if row['failed_at'] else None)
                # Switching between scheduled and manual-only invalidates the old read lease.
                db.execute("""UPDATE rss_reads SET token=CASE WHEN enabled=? THEN token END,
                    lease_until=CASE WHEN enabled=? THEN lease_until END,enabled=?,retry_count=?,
                    interval_minutes=?,next_retry_at=? WHERE feed_id=? AND source=?""",
                           (enabled, enabled, enabled, count, interval, due, *key))

    def _claim(self, key, retry_only, manual, enabled):
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT attempts,lease_until,next_retry_at FROM rss_reads
                WHERE feed_id=? AND source=? AND enabled=? AND (enabled=1 OR ?)""",
                             (*key, enabled, manual and not retry_only)).fetchone()
            now = _now()
            if not row or (row['lease_until'] and row['lease_until'] > now):
                return None
            due = row['next_retry_at']
            if (due is None and retry_only) or (due and due > now and not manual):
                return None
            # RSS reads have no downloader side effect. A new worker may repeat
            # a lost read after the lease expires; only the current token wins.
            token = uuid4().hex
            until = (datetime.fromisoformat(now) + timedelta(minutes=15)).isoformat()
            db.execute('UPDATE rss_reads SET token=?,lease_until=? WHERE feed_id=? AND source=?',
                       (token, until, *key))
            return token, row['attempts'] + 1 if due else 1

    def read(self, feed, fetch, *, retry_only=False, manual=False):
        """Return items, SKIPPED_READ for skipped work, or False for a recorded read failure."""
        key = (feed['id'], _digest(feed['url']))
        claim = self._claim(key, retry_only, manual, feed.get('enabled', True))
        if not claim:
            return SKIPPED_READ
        token, attempt = claim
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
            state = db.execute("""SELECT retry_count,interval_minutes,failure_streak,enabled FROM rss_reads
                WHERE feed_id=? AND source=? AND token=?""", (*key, token)).fetchone()
            if not state:
                return SKIPPED_READ
            now = _now()
            streak = state['failure_streak'] + 1 if message else 0
            due = (_retry_time(now, attempt, state['retry_count'], state['interval_minutes'], state['enabled'])
                   if message else None)
            db.execute("""UPDATE rss_reads SET attempts=?,failed_at=?,next_retry_at=?,failure_streak=?,
                token=NULL,lease_until=NULL WHERE feed_id=? AND source=?""",
                       (attempt if message else 0, now if message else None, due, streak, *key))
            record_daily_counts(db, now, feed['id'], feed['name'], refresh_ok=int(not message),
                                refresh_failed=int(bool(message)))
        if message:
            schedule = f'下次重试 {due}' if due else ('等待订阅的下次定时刷新' if state['enabled'] else '订阅已停用，可手动再次执行')
            self.log(feed, f'RSS 读取连续失败 {streak} 次。{message}。{schedule}', error=True)
            if streak % 3 == 0 and self.on_event is not None:
                self.on_event(feed, 'RSS 读取失败', '', f'连续失败 {streak} 次。{message}', '')
        elif state['failure_streak']:
            self.log(feed, f"RSS 读取已恢复，此前连续失败 {state['failure_streak']} 次")
        return False if message else items
