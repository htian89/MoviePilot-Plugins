"""Send one aggregate RSS notification per local reporting date."""
from contextlib import closing
from datetime import datetime, time, timedelta
import re
import unicodedata
from zoneinfo import ZoneInfo

from .engine import DAILY_RETENTION_MINUTES, HistoryBusy


def parse_report_time(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value):
        raise ValueError('日报时间必须为 00:00 至 23:59 的 HH:mm')
    return time.fromisoformat(value)


def _minute(moment):
    return int(moment.timestamp() // 60)


def _feed_label(name, position):
    # A name (and even a custom feed ID) may be a signed URL or credentials.
    # Check equivalent fullwidth URL syntax, but keep the user's punctuation.
    normalized = unicodedata.normalize('NFKC', name[:256])
    if (not name.strip() or len(name) > 256 or any(unicodedata.category(c) == 'Cc' for c in name)
            or re.search(r'://|//\S|magnet:|https?:|www\.|[^\s@]+@[^\s@]+|%[0-9a-f]{2}'
                         r'|(?:[a-z0-9-]+\.)+[a-z]{2,}\b|(?:\d{1,3}\.){3}\d{1,3}'
                         r'|[a-z0-9_-]+=[^\s]|[a-z0-9_.-]+:[a-z0-9_.-]+'
                         r'|\b(?:pass(?:key|word|wd)|api[ _-]?key|token|authorization|cookie|bearer|secret)\b\s*\S'
                         r'|[a-f0-9]{16,}|[a-z0-9_-]{32,}|[\u202a-\u202e\u2066-\u2069]',
                         normalized, re.IGNORECASE)):
        return f'订阅 #{position}'
    return ' '.join(name.split())[:100]


def _status_icon(ok, failed):
    if not failed:
        return '🟢' if ok else '⚪'
    return '🟡' if ok else '🔴'


def _render(feeds, rows, start, end, zone, first, truncated):
    names = {feed['id']: (feed['name'], '' if feed.get('enabled', True) else '（已停用）')
             for feed in feeds}
    counts = {}
    for row in rows:
        names.setdefault(row['feed_id'], (row['feed_name'], '（已删除订阅）'))
        counts[row['feed_id']] = (row['ok'], row['failed'], row['downloaded'], row['removed'])

    begin = datetime.fromtimestamp(start * 60, zone)
    cutoff = datetime.fromtimestamp(end * 60, zone)
    stamp = '%m/%d %H:%M' if begin.utcoffset() == cutoff.utcoffset() else '%m/%d %H:%M %z'
    lines = [f'📅 {begin.strftime(stamp)} — {cutoff.strftime(stamp)}']
    if first:
        lines.append('首次日报仅包含安装此版本后记录的活动。')
    if truncated:
        lines.append(f'部分时段已超过 {DAILY_RETENTION_MINUTES // 1440} 天保留期，以上为实际统计时段。')
    ok, failed, downloaded, removed = map(sum, zip(*counts.values())) if counts else (0, 0, 0, 0)
    total = ok + failed
    rate = f'{ok / total:.1%}' if total else '—'
    lines.extend([
        '', '📈 今日汇总',
        f'订阅 {len(names)} 个 ｜ 成功率 {rate}',
        f'刷新 {total} 次 ｜ 失败 {failed} 次',
        f'新增下载 {downloaded} 个 ｜ 删除任务 {removed} 个',
        '', '📋 订阅明细', '刷新 / 成功 / 新增 / 删除',
    ])
    for position, (feed_id, (name, status)) in enumerate(names.items(), 1):
        ok, failed, downloaded, removed = counts.get(feed_id, (0, 0, 0, 0))
        label = _feed_label(name, position)
        lines.append(f'{_status_icon(ok, failed)} {label}{status}：{ok + failed} / {ok} / {downloaded} / {removed}')
    return '\n'.join(lines)


class DailyReport:
    def __init__(self, store):
        self._store = store
        with store._connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS rss_daily_report (
                id INTEGER PRIMARY KEY CHECK (id = 1), start_minute INTEGER NOT NULL,
                day TEXT NOT NULL, status TEXT NOT NULL, first_report INTEGER NOT NULL
            )""")

    def _reserve(self, day, initial_start, end):
        with self._store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM rss_daily_report WHERE id=1').fetchone()
            if row:
                if (day < row['day'] or end <= row['start_minute']
                        or (day == row['day'] and row['status'] != 'failed')):
                    return None
                db.execute("UPDATE rss_daily_report SET day=?,status='sending' WHERE id=1", (day,))
                return row['start_minute'], bool(row['first_report'])
            db.execute("""INSERT INTO rss_daily_report(id,start_minute,day,status,first_report)
                VALUES (1,?,?,'sending',1)""", (initial_start, day))
            return initial_start, True

    def send(self, feeds, now, time_string, post):
        """Return True after delivery, False when skipped. A post exception permits retry."""
        scheduled = parse_report_time(time_string)
        if now.utcoffset() is None:
            raise ValueError('日报需要带宿主时区的时间')
        # A pytz datetime carries its current offset; recover the IANA rules
        # before constructing yesterday's and today's wall-clock cutoffs.
        zone = ZoneInfo(now.tzinfo.zone) if getattr(now.tzinfo, 'zone', None) else now.tzinfo
        today = now.date()
        end = _minute(datetime.combine(today, scheduled, zone))
        current = _minute(now)
        if current < end:
            return False
        initial_start = _minute(datetime.combine(today - timedelta(days=1), scheduled, zone))

        # Same separate-file activity lock as the favorite cache. History writes
        # can proceed during post, even if a callback runs across two due dates.
        try:
            guard = self._store._lock_activity(self._store._activity_path('daily-report'))
        except HistoryBusy:
            return False
        with closing(guard):
            window = self._reserve(today.isoformat(), initial_start, end)
            if window is None:
                return False
            start, first = window
            retained_start = max(start, current - DAILY_RETENTION_MINUTES)
            try:
                with self._store._connection() as db:
                    # With one MAX, SQLite takes feed_name from its row. The
                    # (minute, feed_id) key makes the latest name unambiguous.
                    rows = db.execute("""SELECT feed_id, feed_name, MAX(minute),
                        SUM(refresh_ok) AS ok, SUM(refresh_failed) AS failed,
                        SUM(downloaded) AS downloaded, SUM(removed) AS removed
                        FROM rss_daily_counts WHERE minute>=? AND minute<?
                        GROUP BY feed_id ORDER BY feed_id""", (retained_start, end)).fetchall()
                text = _render(feeds, rows, retained_start, end, zone, first, start < retained_start)
                post('📊 RSS 收割机 · 订阅日报', text)
            except Exception:
                with self._store._connection() as db:
                    db.execute("UPDATE rss_daily_report SET status='failed' WHERE id=1")
                raise
            # A crash before this commit leaves today's delivery ambiguous. A
            # later date resumes from the last confirmed cutoff printed here.
            with self._store._connection() as db:
                db.execute("""UPDATE rss_daily_report SET start_minute=?,status='sent',first_report=0
                    WHERE id=1""", (end,))
            return True
