"""Independent RSS download schedules with persistent, queryable deduplication."""
from typing import Any

from fastapi import Depends, HTTPException
from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase
from app.sdk.logging import logger
from app.sdk.network import RssHelper
from app.sdk.services import DownloaderHelper

from .downloader import DownloaderAdapter
from .engine import HistoryStore, RssEngine, SubmissionRejected, parse_feeds


class CustomRssSubscribe(_PluginBase):
    plugin_name = '多RSS自定义订阅'
    plugin_desc = '本插件仅供个人使用，不建议安装。逐条配置 RSS 过滤条件、下载器、标签和分类，按种子哈希跨订阅去重。'
    plugin_icon = 'https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/rss.png'
    plugin_version = '1.1.2'
    plugin_author = 'htian89'
    author_url = 'https://github.com/htian89'
    plugin_config_prefix = 'customrsssubscribe_'
    plugin_order = 20
    auth_level = 2

    def init_plugin(self, config=None):
        self.stop_service()
        config = config if isinstance(config, dict) else {}
        self._stopped = False
        self._enabled = config.get('enabled') is True
        self._feeds = []
        self._store = None
        self._engine = None
        self._error = ''
        self._history_query = {
            'search': str(config.get('history_search') or ''),
            'status': str(config.get('history_status') or ''),
            'feed_id': str(config.get('history_feed_id') or ''),
            'page': self._integer(config.get('history_page'), 1, 1, 1000000),
            'page_size': self._integer(config.get('history_page_size'), 50, 1, 200),
        }
        try:
            self._store = HistoryStore(self.get_data_path() / 'history.sqlite3')
        except Exception:
            self._error = '无法打开历史数据库，请检查插件数据目录和数据库；未启用下载任务。'
            self._enabled = False
            logger.error('多RSS自定义订阅：无法打开历史数据库，未启用下载任务')
            return
        try:
            self._feeds = parse_feeds(config.get('feeds') or '[]')
        except (ValueError, TypeError):
            self._error = '订阅配置无效，请检查订阅设置。自动下载已暂停。'
            self._enabled = False
            return
        generation = self._generation
        self._engine = RssEngine(self._store, lambda feed: self._fetch(feed),
                                 lambda feed, item, url: self._submit(feed, item, url, generation))

    @staticmethod
    def _integer(value, default, low, high):
        try:
            if isinstance(value, bool):
                return default
            return max(low, min(high, int(value))) if value is not None else default
        except (ValueError, TypeError):
            return default

    def get_state(self):
        return bool(getattr(self, '_enabled', False) and not getattr(self, '_stopped', True)
                    and any(feed['enabled'] for feed in self._feeds))

    def get_service(self):
        if not self.get_state():
            return []
        return [{'id': 'CustomRssSubscribe_' + feed['id'],
                 'name': '多RSS订阅：' + feed['name'],
                 'trigger': 'interval', 'func': self.refresh_feed, 'func_kwargs': {'feed_id': feed['id']},
                 'kwargs': {'minutes': feed['interval_minutes'], 'max_instances': 1, 'coalesce': True}}
                for feed in self._feeds if feed['enabled']]

    @staticmethod
    def _fetch(feed):
        items = RssHelper().parse(feed['url'], proxy=feed.get('proxy', False))
        return [] if items is None else items

    def _submit(self, feed, item, url, generation=None):
        def ensure_current():
            if (not self.get_state() or feed not in self._feeds
                    or (generation is not None and generation != self._generation)):
                raise SubmissionRejected('任务已停止或RSS配置已变更，未提交下载请求')

        ensure_current()
        store = self._store

        def claim(torrent_hash):
            # 获取种子内容可能耗时；占位前再次核对订阅是否仍然有效。
            ensure_current()
            store.claim_hash(url, torrent_hash)

        return DownloaderAdapter(DownloaderHelper()).submit(feed, item, url, claim_hash=claim)

    def refresh_feed(self, feed_id):
        if not self.get_state() or self._engine is None:
            return {'skipped': True}
        feed = next((item for item in self._feeds if item['id'] == feed_id and item['enabled']), None)
        if not feed:
            return {'skipped': True}
        try:
            result = self._engine.refresh(feed)
            logger.info('多RSS自定义订阅：刷新完成，成功=%s，重复=%s，失败=%s，待确认=%s，RSS读取失败=%s' %
                        (result.get('downloaded', 0), result.get('duplicate', 0),
                         result.get('failed', 0), result.get('uncertain', 0), result.get('fetch_failed', 0)))
            return result
        except Exception:
            logger.error('多RSS自定义订阅：刷新未完成，请检查历史数据库与下载器状态')
            return {'failed': 1}

    def stop_service(self):
        # The host scheduler owns interval jobs and removes them during reload.
        # Old callbacks refuse new work after this flag is set. SQLite connections
        # are short lived; no shared connection is closed beneath an active job.
        self._stopped = True
        self._generation = getattr(self, '_generation', 0) + 1

    def get_api(self):
        return [
            {'path': '/categories', 'endpoint': self.categories, 'methods': ['GET'],
             'summary': '查询所选 qBittorrent 实例的分类名称', 'auth': 'bear'},
            {'path': '/history', 'endpoint': self.history, 'methods': ['GET'],
             'summary': '按关键词、状态和RSS查询自动下载历史', 'auth': 'bear'},
            {'path': '/history-options', 'endpoint': self.history_options, 'methods': ['GET'],
             'summary': '查询可筛选的订阅及历史页初始条件', 'auth': 'bear'},
            {'path': '/run', 'endpoint': self.run, 'methods': ['POST'],
             'summary': '手动刷新已启用RSS订阅', 'auth': 'bear'},
        ]

    def categories(self, downloader: str, _user: Any = Depends(get_current_active_superuser)):
        try:
            service = DownloaderHelper().get_service(name=downloader, type_filter='qbittorrent')
            if not service or not service.config or not service.config.enabled:
                raise HTTPException(status_code=404, detail='所选 qBittorrent 实例不存在或未启用')
            names = service.instance.qbc.torrents_categories()
            return {'categories': sorted(names.keys(), key=str.casefold)}
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=502, detail='无法读取 qBittorrent 分类') from None

    def history(self, search: str = '', status: str = '', feed_id: str = '',
                page: int = 1, page_size: int = 50,
                _user: Any = Depends(get_current_active_superuser)):
        if self._store is None:
            return {'items': [], 'total': 0, 'page': 1, 'page_size': 50,
                    'error': '历史数据库不可用'}
        try:
            return self._store.query(search=search, status=status, feed_id=feed_id,
                                     page=page, page_size=page_size)
        except ValueError:
            raise HTTPException(status_code=400, detail='历史查询参数无效，请检查状态、页码及每页数量')

    def run(self, feed_id: str = '', _user: Any = Depends(get_current_active_superuser)):
        if not self.get_state():
            return {'success': False, 'message': '插件未启用或没有有效的启用RSS'}
        selected = [feed for feed in self._feeds
                    if feed['enabled'] and (not feed_id or feed['id'] == feed_id)]
        if not selected:
            return {'success': False, 'message': '未找到已启用的RSS配置'}
        return {'success': True, 'results': {feed['id']: self.refresh_feed(feed['id']) for feed in selected}}

    @staticmethod
    def get_render_mode():
        return 'vue', 'dist/assets'

    def get_form(self):
        try:
            configs = DownloaderHelper().get_configs()
            options = [{'name': name, 'type': config.type} for name, config in configs.items()
                       if config.type in ('qbittorrent', 'transmission')]
        except Exception:
            options = []
        # MoviePilot 将已保存的配置合并到 model。下载器只提供名称和类型。
        return [], {
            'enabled': False, 'feeds': [], 'downloader_options': options,
            'legacy_feed_ids': [feed['id'] for feed in self._feeds],
            'form_error': self._error,
        }

    def get_page(self):
        # Vue 详情页通过分页接口读取历史。
        return []

    def history_options(self, _user: Any = Depends(get_current_active_superuser)):
        names = {feed['id']: feed['name'] for feed in self._feeds}
        if self._store is not None:
            for feed_id, name in self._store.historical_feeds():
                names.setdefault(feed_id, name)
        return {'feeds': [{'id': key, 'name': name} for key, name in names.items()],
                'query': self._history_query}
