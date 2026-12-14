"""Fetch verified torrent copies after the bookmark transaction commits."""
import logging
import sqlite3
from threading import Event, Thread

from .downloader import DownloaderAdapter
from .engine import HistoryBusy, _digest


class FavoriteCache:
    RESCAN_SECONDS = 60

    def __init__(self, store, feeds=()):
        self._site_ua_feeds = {(f['id'], _digest(f['url'])) for f in feeds if f.get('use_site_ua')}
        self._store = store
        self._wake = Event()
        self._closed = Event()
        if store.next_favorite_to_cache():
            self._wake.set()
        Thread(target=self._run, name='rss-favorite-cache', daemon=True).start()

    def wake(self):
        self._wake.set()

    def close(self):
        self._closed.set()
        self._wake.set()

    def _run(self):
        # An old plugin instance can commit just after its successor checked the queue.
        while not self._closed.is_set():
            self._wake.wait(self.RESCAN_SECONDS)
            self._wake.clear()
            if self._closed.is_set():
                return
            try:
                with self._store.favorite_cache_guard():
                    self._drain()
            except HistoryBusy:
                delay = 1
            except (OSError, sqlite3.Error):
                logging.getLogger(__name__).warning('收藏种子缓存暂时无法访问数据库，稍后继续。')
                delay = 30
            else:
                continue
            if self._closed.wait(delay):
                return
            self._wake.set()

    def _drain(self):
        adapter = DownloaderAdapter(None)
        while not self._closed.is_set():
            item = self._store.next_favorite_to_cache()
            if item is None:
                return
            try:
                item['use_site_ua'] = (item['feed_id'], item['feed_url_hash']) in self._site_ua_feeds
                content = adapter.favorite_metainfo(item)
            except Exception:
                content = None
            if content:
                self._store.save_metainfo(item['id'], item['torrent_hash'], content)
            else:
                self._store.finish_favorite_cache(item['id'])
