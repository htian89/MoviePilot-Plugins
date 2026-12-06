"""Wait for tracker counts without holding up RSS downloads or a notification deadline."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock, Thread
from time import monotonic


class SwarmNotifications:
    TIMEOUT = 10.0
    POLL_INTERVAL = 1.0

    def __init__(self):
        self._closed = Event()
        self._queries = ThreadPoolExecutor(max_workers=8, thread_name_prefix='rss-stats')

    def close(self):
        self._closed.set()
        self._queries.shutdown(wait=False, cancel_futures=True)

    def notify(self, stats, read, send):
        if self._closed.is_set():
            return
        if 'seeders' in stats and 'leechers' in stats:
            send(stats)
            return
        # The deadline starts when the task is confirmed, including time queued for RPC.
        deadline = monotonic() + self.TIMEOUT
        Thread(target=self._wait, args=(deadline, dict(stats), read, send),
               name='rss-notification', daemon=True).start()

    def _wait(self, deadline, stats, read, send):
        lock = Lock()

        def merge(sample):
            # A tracker-detail RPC can block after the summary already provided useful fields.
            with lock:
                if self._closed.is_set() or monotonic() >= deadline:
                    return True
                stats.update(sample)
                return 'seeders' in stats and 'leechers' in stats

        while not self._closed.is_set() and monotonic() < deadline:
            try:
                query = self._queries.submit(read, merge)
            except RuntimeError:
                return  # The plugin was stopped between the check and submit.
            try:
                sample = query.result(timeout=max(0, deadline - monotonic()))
            except TimeoutError:
                if not query.done():
                    query.cancel()
                    break
            except Exception:
                # A disconnected downloader can recover before the next sample.
                pass
            else:
                if merge(sample):
                    break
            self._closed.wait(max(0, min(self.POLL_INTERVAL, deadline - monotonic())))
        if not self._closed.is_set():
            with lock:
                snapshot = stats.copy()
            send(snapshot)
