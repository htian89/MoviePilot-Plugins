"""Observe accepted RSS tasks and retry local errors on their original downloader."""
from collections import defaultdict
from datetime import datetime, timedelta
from threading import Lock
import re
import time

from .engine import HistoryBusy, _digest, _now, _retry_time, _rss_number, record_daily_counts


class TransferMonitor:
    def __init__(self, store, client, *, on_event=None, log=lambda *args, **kwargs: None):
        self.store = store
        self.client = client
        self.on_event = on_event
        self.log = log
        self._name_lock = Lock()
        self._next_name_refresh = 0

    def refresh_history_names(self, current=lambda: True):
        # Search and the minute job share the same batch, including its offline results.
        if time.monotonic() < self._next_name_refresh:
            return
        with self._name_lock:
            if not current() or time.monotonic() < self._next_name_refresh:
                return
            clients = defaultdict(list)
            for row in self.store.history_name_targets():
                clients[row['downloader']].append(row)
            for downloader, targets in clients.items():
                for start in range(0, len(targets), 100):
                    if not current():
                        return
                    batch = targets[start:start + 100]
                    try:
                        names = self.client.history_task_names(downloader, batch)
                    except Exception:
                        break  # Keep the last names and continue with the other downloaders.
                    if not current():
                        return
                    self.store.save_history_names((row, names[row['id']]) for row in batch if row['id'] in names)
            self._next_name_refresh = time.monotonic() + 60

    def configure(self, feeds, *, configured=None, size_feeds=None):
        by_id = {feed['id']: feed for feed in feeds}
        known = None if configured is None else {(f['id'], _digest(f['url'])) for f in configured}
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM size_policies')
            db.executemany('INSERT INTO size_policies(feed_id,url_hash,threshold,manual_only) VALUES(?,?,?,?)',
                           [(f['id'], _digest(f['url']), f['pause_over_gib'], not f['enabled'])
                            for f in (feeds if size_feeds is None else size_feeds) if f.get('pause_over_gib', 0) > 0])
            db.executemany("""UPDATE rss_submissions SET size_check_pending=0,pause_reason=''
                WHERE size_check_pending=1 AND download_id IN
                (SELECT id FROM downloads WHERE feed_id=? AND feed_url_hash=?)""",
                           [(f['id'], _digest(f['url'])) for f in (feeds if configured is None else configured)
                            if f.get('pause_over_gib') == 0])
            db.execute('DELETE FROM missing_policies')
            db.executemany('INSERT INTO missing_policies(feed_id,url_hash) VALUES(?,?)',
                           [(f['id'], _digest(f['url'])) for f in feeds
                            if f['enabled'] and f.get('remove_missing_content')])
            db.execute("""UPDATE missing_downloads SET missing_since=NULL,revision=revision+1
                WHERE missing_since IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM downloads d JOIN missing_policies p ON p.feed_id=d.feed_id
                    AND p.url_hash=d.feed_url_hash WHERE d.id=missing_downloads.download_id)""")
            db.execute('DELETE FROM expiry_policies')
            db.executemany('INSERT INTO expiry_policies(feed_id,url_hash,hours) VALUES(?,?,?)',
                           [(f['id'], _digest(f['url']), f['auto_remove_hours']) for f in feeds
                            if f['enabled'] and f.get('auto_remove_hours')])
            for row in db.execute("SELECT * FROM downloads WHERE kind='transfer' AND url_hash LIKE 'transfer:%'"):
                feed = by_id.get(row['feed_id'])
                if not feed or _digest(feed['url']) != row['feed_url_hash']:
                    if known is not None and (row['feed_id'], row['feed_url_hash']) not in known:
                        db.execute('DELETE FROM downloads WHERE id=?', (row['id'],))
                    else:
                        db.execute('UPDATE downloads SET next_retry_at=NULL,retry_enabled=0 WHERE id=?', (row['id'],))
                    continue
                count, interval = feed['retry_count'], feed['retry_interval_minutes']
                due = (_retry_time(row['updated_at'], row['attempts'], count, interval, True)
                       if row['status'] == 'failed' else None)
                db.execute("""UPDATE downloads SET retry_count=?,retry_interval_minutes=?,
                              retry_enabled=1,next_retry_at=? WHERE id=?""", (count, interval, due, row['id']))

    def check_sizes(self, feed, current=lambda: True):
        if not feed.get('pause_over_gib') or not current():
            return
        policy = (feed['id'], _digest(feed['url']), feed['pause_over_gib'])
        with self.store._connection() as db:
            rows = db.execute("""SELECT d.id,d.task_generation,d.downloader,d.torrent_hash,
                s.added_at,s.client_type,s.service_key,s.from_disabled_feed
                FROM rss_submissions s JOIN downloads d ON d.id=s.download_id
                JOIN size_policies p ON p.feed_id=d.feed_id AND p.url_hash=d.feed_url_hash
                WHERE s.size_check_pending=1 AND (p.manual_only=0 OR s.from_disabled_feed=1)
                AND p.feed_id=? AND p.url_hash=? AND p.threshold=?
                AND d.status='success' AND d.task_removed_at IS NULL""", policy).fetchall()
        for row in rows:
            if not current():
                return
            try:
                with self.store.processing(row['id'], size_generation=row['task_generation']) as active:
                    if active and current():
                        self._check_size(feed, row, policy, current)
            except HistoryBusy:
                continue
            except Exception:
                self.log(feed, '未确认大小检查结果，将在下次检查时核对待处理任务', record_id=row['id'], error=True)

    def _check_size(self, feed, row, policy, current):
        threshold = feed['pause_over_gib']
        limit = int(threshold * (1 << 30))
        identity = {key: row[key] for key in ('added_at', 'client_type', 'service_key')}
        target = (row['downloader'], row['torrent_hash'])
        uncertain = '超限任务的暂停结果待确认，请在下载器中核对'
        size = None

        def save(reason, *, pending=True):
            if pending and not current():
                return False
            with self.store._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                if pending and not db.execute('''SELECT 1 FROM size_policies WHERE feed_id=? AND url_hash=?
                        AND threshold=? AND (manual_only=0 OR ?)''', (*policy, row['from_disabled_feed'])).fetchone():
                    return False
                changed = db.execute("""UPDATE rss_submissions SET size_check_pending=0,pause_reason=?
                    WHERE download_id=? AND size_check_pending=?""", (reason, row['id'], pending)).rowcount
                if changed and _rss_number(size, 1) is not None:
                    db.execute('UPDATE downloads SET size=? WHERE id=?', (size, row['id']))
            return bool(changed)

        state, size = self.client.size_observation(*target, **identity)
        if not current() or state == 'waiting':
            return
        consumed = False
        if state == 'active' and size is not None and size > limit:
            def authorize():
                # Commit before sending: an ambiguous RPC or process crash must
                # never cause the plugin to stop a manually resumed task again.
                nonlocal consumed
                consumed = save(uncertain)
                return consumed

            try:
                state = self.client.pause_large(*target, **identity, limit_bytes=limit, authorize=authorize)
            except Exception:
                if not consumed:
                    raise
                self.log(feed, uncertain, record_id=row['id'], error=True)
                return
            if state == 'not_needed':
                # The second read disagreed. Keep the check open so the next
                # observation can record the downloader's corrected size.
                return
            if state in ('changed', 'missing'):
                size = None
        elif state == 'active' and size is not None:
            state = 'not_needed'
        messages = {
            'paused': (f'文件大小超过 {threshold} GiB，已暂停，可在下载器中手动开始' if consumed else
                       '下载器中的任务已暂停，已结束大小检查'),
            'already_paused': '下载器中的任务已暂停，已结束大小检查',
            'changed': '原下载任务身份已变更或无法核对，已结束大小检查',
            'missing': '原下载任务已移除，已结束大小检查',
            'not_needed': '',
        }
        if state in messages and save(messages[state], pending=not consumed) and messages[state]:
            self.log(feed, messages[state], record_id=row['id'])

    def clean_missing(self, feed, current=lambda: True, *, now=None):
        if not (feed['enabled'] and feed.get('remove_missing_content') and current()):
            return
        feed_key = (feed['id'], _digest(feed['url']))
        observed_at = int(time.time()) if now is None else now
        with self.store._connection() as db:
            rows = db.execute("""SELECT m.*, d.torrent_hash, d.downloader FROM missing_downloads m
                JOIN downloads d ON d.id=m.download_id JOIN missing_policies p
                ON p.feed_id=d.feed_id AND p.url_hash=d.feed_url_hash WHERE p.feed_id=? AND p.url_hash=?
                AND d.kind='download' AND d.status='success' ORDER BY d.id""", feed_key).fetchall()
        clients = defaultdict(list)
        for row in rows:
            clients[row['downloader']].append(row)
        failed = False
        for client, records in clients.items():
            for start in range(0, len(records), 100):
                if not current():
                    return
                batch = records[start:start + 100]
                tasks = {r['torrent_hash']: (r['added_at'], r['client_type'], r['baseline']) for r in batch}
                try:
                    states = self.client.content_states(client, tasks)
                except Exception:
                    states = {}
                    failed = True
                for row in batch:
                    if not current():
                        return
                    state, baseline = states.get(row['torrent_hash'], ('unknown', None))
                    try:
                        self._apply_content_observation(row, state, baseline, observed_at, feed, current)
                    except HistoryBusy:
                        continue
                    except Exception:
                        self.log(feed, '下载内容检查或自动移除结果待确认，下次将重新核对',
                                 record_id=row['download_id'], error=True)
                        failed = True
        if failed:
            raise RuntimeError('下载内容检查未完成，下次将重新核对')

    def _apply_content_observation(self, row, state, baseline, now, feed, current):
        feed_key = (feed['id'], _digest(feed['url']))
        identifier = row['download_id']
        token = (identifier, row['revision'], row['added_at'], row['client_type'], *feed_key)
        condition = """download_id=? AND revision=? AND added_at=? AND client_type=?
            AND EXISTS (SELECT 1 FROM missing_policies WHERE feed_id=? AND url_hash=?)"""
        previous, since = row['baseline'], row['missing_since']
        if state == 'missing' and previous and baseline == previous and since is not None and now - since >= 60:
            def still_current():
                with self.store._connection() as db:
                    return current() and db.execute('SELECT 1 FROM missing_downloads WHERE '+condition,
                                                    token).fetchone() is not None
            with self.store.processing(identifier, for_missing=True) as active:
                if not active or not still_current():
                    return
                def authorize_remove():
                    if not current():
                        return False
                    with self.store._connection() as db, db:
                        db.execute('BEGIN IMMEDIATE')
                        authorized = db.execute('UPDATE missing_downloads SET removal_requested_at=? WHERE '+condition,
                                                (_now(), *token)).rowcount
                    if authorized:
                        self.log(feed, '下载内容已删除，正在请求移除下载任务', record_id=identifier)
                    return bool(authorized)

                removed = self.client.remove_missing(row['downloader'], row['torrent_hash'], row['added_at'],
                                                     baseline, authorize_remove, client_type=row['client_type'])
                if removed:
                    with self.store._connection() as db, db:
                        db.execute('BEGIN IMMEDIATE')
                        removed_at = _now()
                        db.execute('DELETE FROM missing_downloads WHERE download_id=?', (identifier,))
                        db.execute("""UPDATE downloads SET expiry_added_at=NULL,expiry_client_type=NULL,
                            updated_at=:now,task_removed_at=:now WHERE id=:id""", {'now': removed_at, 'id': identifier})
                        record_daily_counts(db, removed_at, feed['id'], feed['name'], removed=1)
                        db.execute('INSERT OR IGNORE INTO completed_transfers(download_id) VALUES(?)', (identifier,))
                        self._clear_issue(db, row)
                    self.log(feed, '下载内容已删除，已移除下载任务', record_id=identifier)
            return
        if state == 'detached':
            with self.store._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                deleted = db.execute('DELETE FROM missing_downloads WHERE '+condition, token).rowcount
            if deleted:
                message = ('原任务已消失或被替换，自动移除结果待确认' if row['removal_requested_at']
                           else '原任务已消失或被替换，已结束下载内容检查')
                self.log(feed, message, record_id=identifier, error=bool(row['removal_requested_at']))
            return
        updated = False
        with self.store._connection() as db, db:
            missing = state == 'missing' and previous is not None and baseline == previous
            next_since = (since if since is not None else now) if missing else None
            next_baseline = baseline if state == 'present' and baseline else previous
            restored = state == 'present' and row['removal_requested_at'] is not None
            if (next_baseline, next_since) != (previous, since) or restored:
                db.execute('BEGIN IMMEDIATE')
                updated = db.execute("""UPDATE missing_downloads SET baseline=?,missing_since=?,revision=revision+1,
                    removal_requested_at=CASE WHEN ? THEN NULL ELSE removal_requested_at END WHERE """+condition,
                           (next_baseline, next_since, restored, *token)).rowcount
        if updated and missing and since is None:
            self.log(feed, '检测到下载内容缺失，等待下次核对', record_id=identifier)
        elif updated and state == 'present' and (restored or since is not None):
            self.log(feed, '下载内容已恢复，原任务仍在下载器中', record_id=identifier)

    def expire(self, feed, current=lambda: True):
        hours = feed.get('auto_remove_hours', 0)
        if not hours or not feed['enabled'] or not current():
            return
        cutoff = int(time.time()) - hours * 3600
        # Completion cannot precede addition. Skip even the status RPC until
        # the earliest possible deadline for this task.
        policy = (feed['id'], _digest(feed['url']), hours)

        def policy_current():
            if not current():
                return False
            with self.store._connection() as db:
                return db.execute('SELECT 1 FROM expiry_policies WHERE feed_id=? AND url_hash=? AND hours=?',
                                  policy).fetchone() is not None

        if not policy_current():
            return
        with self.store._connection() as db:
            rows = db.execute("""SELECT id,torrent_hash,downloader,expiry_added_at,expiry_client_type,task_generation FROM downloads
                WHERE feed_id=? AND feed_url_hash=? AND kind='download' AND status='success'
                AND expiry_added_at<=? ORDER BY id""", (*policy[:2], cutoff)).fetchall()
        clients = defaultdict(list)
        for row in rows:
            clients[row['downloader']].append(row)
        had_error = False
        for downloader, records in clients.items():
            for start in range(0, len(records), 100):
                if not policy_current():
                    return
                batch = records[start:start + 100]
                tasks = {r['torrent_hash']: (r['expiry_added_at'], r['expiry_client_type']) for r in batch}
                try:
                    states = self.client.expiry_states(downloader, tasks, cutoff)
                except Exception:
                    had_error = True
                    continue
                for row in batch:
                    state = states.get(row['torrent_hash'])
                    if state in ('due', 'detached'):
                        try:
                            self._expire_one(feed, row, state, cutoff, policy_current)
                        except HistoryBusy:
                            continue
                        except Exception:
                            self.log(feed, '自动删种结果待确认，下次将重新核对', record_id=row['id'], error=True)
                            had_error = True
        if had_error:
            raise RuntimeError('自动删种检查未完成，将在下次检查时重试')

    def _expire_one(self, feed, row, state, cutoff, current):
        with self.store.processing(row['id'], for_expiry=True) as active:
            if not active or not current():
                return
            with self.store._connection() as db:
                original = db.execute("""SELECT 1 FROM downloads WHERE id=? AND task_generation=?
                    AND expiry_added_at=? AND expiry_client_type=?""",
                    (row['id'], row['task_generation'], row['expiry_added_at'], row['expiry_client_type'])).fetchone()
            if not original:
                return
            if state == 'due':
                removed = self.client.remove_expired(row['downloader'], row['torrent_hash'], row['expiry_added_at'],
                                                     cutoff, current, client_type=row['expiry_client_type'])
                if not removed:
                    return
                message = '已按订阅设置自动删种，下载文件已保留'
            else:
                message = '原下载任务已移除或身份已变更，已结束自动删种跟踪'
            with self.store._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                now = _now()
                db.execute('DELETE FROM missing_downloads WHERE download_id=?', (row['id'],))
                db.execute("""UPDATE downloads SET expiry_added_at=NULL,expiry_client_type=NULL,
                    updated_at=:now,task_removed_at=CASE WHEN :removed THEN :now ELSE task_removed_at END
                    WHERE id=:id""", {'now': now, 'removed': state == 'due', 'id': row['id']})
                if state == 'due':
                    record_daily_counts(db, now, feed['id'], feed['name'], removed=1)
                self._clear_issue(db, row)
                db.execute('INSERT OR IGNORE INTO completed_transfers(download_id) VALUES(?)', (row['id'],))
            self.log(feed, message, record_id=row['id'])

    @staticmethod
    def _clear_issue(db, task):
        key = 'transfer:' + _digest(task['downloader'] + '\0' + task['torrent_hash'].strip().lower())
        db.execute("DELETE FROM downloads WHERE kind='transfer' AND url_hash=?", (key,))

    def scan(self, feed, current=lambda: True):
        if not current():
            return
        with self.store._connection() as db:
            open_hashes = {r['url_hash'] for r in db.execute(
                "SELECT url_hash FROM downloads WHERE kind='transfer' AND feed_id=? AND url_hash LIKE 'transfer:%'",
                (feed['id'],))}
            rows = db.execute("""SELECT d.id,d.task_generation,d.title,d.torrent_hash,d.downloader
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
                    self.log(feed, f'下载任务检查失败，无法核对本批 {len(batch)} 项的状态', error=True)
                    continue
                for digest in batch:
                    if not current():
                        return
                    if digest not in states:
                        continue
                    state, detail = states[digest]
                    key = 'transfer:' + _digest(name + '\0' + digest)
                    if state in ('checking', 'active', 'paused') and key not in open_hashes:
                        continue
                    task_id = tasks[digest]['id']
                    outcome = self._observe(feed, tasks[digest], digest, key, state, detail)
                    if isinstance(outcome, str):
                        self.log(feed, outcome, record_id=task_id)
                    elif outcome and current():
                        try:
                            with self.store.processing(task_id, transfer_id=outcome) as active:
                                if active and current():
                                    self.log(feed, '正在请求下载器重新校验原任务', record_id=task_id)
                                    self.client.recover(name, digest, current=current)
                        except Exception:
                            # The request may already have reached the daemon. The
                            # reservation consumes one retry; confirm by observing again.
                            self.log(feed, '下载器校验请求结果待确认，将继续检查原任务', record_id=task_id, error=True)

    def _observe(self, feed, task, digest, key, state, detail):
        """Return a status message, or the reservation ID for the worker responsible for the recheck."""
        now = _now()
        with self.store._connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            # The RPC may return after deletion and even after a new submission of
            # the same hash. Only the original accepted row can own this observation.
            live = db.execute("""SELECT 1 FROM downloads d LEFT JOIN completed_transfers c ON c.download_id=d.id
                WHERE d.id=? AND d.task_generation=? AND d.kind='download' AND d.status='success' AND c.download_id IS NULL""",
                              (task['id'], task['task_generation'])).fetchone()
            if not live:
                return False
            row = db.execute('SELECT * FROM downloads WHERE url_hash=?', (key,)).fetchone()
            if state in ('done', 'missing'):
                db.execute('INSERT OR IGNORE INTO completed_transfers(download_id) VALUES (?)', (task['id'],))
            if row and (row['feed_id'] != feed['id'] or not row['retry_enabled']):
                return False
            if state in ('active', 'done', 'missing', 'paused'):
                if row:
                    db.execute('DELETE FROM downloads WHERE id=?', (row['id'],))
                if row or state in ('done', 'missing'):
                    return {'done': '下载已完成', 'active': '原任务已恢复',
                            'missing': '原任务已移除，已停止自动恢复',
                            'paused': '原任务已暂停，已停止自动恢复'}[state]
                return False
            if state == 'checking' and row and row['message'] != '正在校验':
                db.execute("UPDATE downloads SET message='正在校验' WHERE id=?", (row['id'],))
                return '下载器正在校验原任务'
            if state != 'error':
                return False
            count, interval = feed['retry_count'], feed['retry_interval_minutes']
            if not row:
                due = _retry_time(now, 1, count, interval, True)
                db.execute("""INSERT INTO downloads(kind,url_hash,url,feed_id,feed_name,title,
                    downloader,save_path,tags,category,torrent_hash,feed_url_hash,status,attempts,
                    retry_count,retry_interval_minutes,created_at,updated_at,next_retry_at)
                    VALUES ('transfer',?,'',?,'','',?,'','','',?,?,'failed',1,?,?,?,?,?)""",
                           (key, feed['id'], task['downloader'], digest, _digest(feed['url']),
                            count, interval, now, now, due))
                attempt = 1
            elif row['status'] == 'submitting':
                # Give the asynchronous verify command time to enter the checking
                # state. Concurrent scans may hold an observation from before it ran.
                if datetime.fromisoformat(now) - datetime.fromisoformat(row['updated_at']) < timedelta(minutes=1):
                    return False
                due = _retry_time(now, row['attempts'], count, interval, True)
                db.execute("""UPDATE downloads SET status='failed',message='',updated_at=?,next_retry_at=?
                           WHERE id=?""", (now, due, row['id']))
                attempt = row['attempts']
            else:
                if not row['next_retry_at'] or row['next_retry_at'] > now or row['attempts'] > count:
                    return False
                db.execute("""UPDATE downloads SET status='submitting',attempts=attempts+1,message=?,
                           next_retry_at=NULL,updated_at=? WHERE id=?""",
                           ('正在恢复原下载任务，等待下载器确认', now, row['id']))
                return row['id']
        schedule = f'下次重试 {due}' if due else '本轮未安排重试'
        self.log(feed, f'下载任务出错，第 {attempt} 次。{detail}。{schedule}', record_id=task['id'], error=True)
        if self.on_event is not None:
            self.on_event(feed, '下载任务出错', task['title'], detail, task['downloader'], record_id=task['id'])
        return False
