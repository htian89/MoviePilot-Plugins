"""Independent RSS download schedules with persistent, queryable deduplication."""
import json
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
    plugin_desc = '本插件仅供个人使用，不建议安装。多RSS独立刷新、关键词过滤和自动下载，数据库持久化去重与历史查询。'
    plugin_icon = 'https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/rss.png'
    plugin_version = '1.0.1'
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
            self._error = 'RSS配置格式无效，请核对JSON数组及各条配置字段；未启用下载任务。'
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
        return RssHelper().parse(feed['url'], proxy=feed.get('proxy', False)) or []

    def _submit(self, feed, item, url, generation=None):
        current = next((item for item in self._feeds if item['id']==feed['id'] and item['enabled']), None)
        if (not self.get_state() or current != feed
                or (generation is not None and generation != self._generation)):
            raise SubmissionRejected('任务已停止或RSS配置已变更，未提交下载请求')
        return DownloaderAdapter(DownloaderHelper()).submit(feed, item, url)

    def refresh_feed(self, feed_id):
        if not self.get_state() or self._engine is None:
            return {'skipped': True}
        feed = next((item for item in self._feeds if item['id'] == feed_id and item['enabled']), None)
        if not feed:
            return {'skipped': True}
        try:
            result = self._engine.refresh(feed)
            logger.info('多RSS自定义订阅：刷新完成，成功=%s，重复=%s，失败=%s，待确认=%s' %
                        (result.get('downloaded', 0), result.get('duplicate', 0),
                         result.get('failed', 0), result.get('uncertain', 0)))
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
            {'path': '/history', 'endpoint': self.history, 'methods': ['GET'],
             'summary': '按关键词、状态和RSS查询自动下载历史', 'auth': 'bear'},
            {'path': '/run', 'endpoint': self.run, 'methods': ['POST'],
             'summary': '手动刷新已启用RSS订阅', 'auth': 'bear'},
        ]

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

    def get_form(self):
        try:
            names = list(DownloaderHelper().get_configs())
        except Exception:
            names = []
        example = [{'id': 'tv', 'name': '电视剧', 'url': 'https://example.com/rss',
                    'enabled': True, 'interval_minutes': 15, 'whitelist': ['1080p', '2160p'],
                    'blacklist': ['CAM', 'TS'], 'downloader': names[0] if names else '下载器配置名称',
                    'save_path': '/downloads/tv', 'tags': 'rss,tv', 'category': 'tv', 'proxy': False}]
        content = [
            {'component': 'VSwitch', 'props': {'model': 'enabled', 'label': '启用自动下载'}},
            {'component': 'VAlert', 'props': {'type': 'info', 'variant': 'tonal'},
             'text': '每个RSS独立配置周期（分钟）、下载器和保存目录。白名单匹配任一关键词；黑名单优先，均忽略大小写。'},
            {'component': 'VAlert', 'props': {'type': 'info', 'variant': 'tonal'},
             'text': '可用下载器名称：' + ('、'.join(names) if names else '请先在系统设置中添加并启用下载器') +
                     '。qBittorrent支持tags标签和category分类（请先在qB中创建分类），单任务关闭自动种子管理以保留指定目录；Transmission忽略category。'},
            {'component': 'VTextarea', 'props': {'model': 'feeds', 'label': 'RSS配置（JSON数组，每个对象是一条RSS）',
              'rows': 16, 'auto-grow': True, 'placeholder': json.dumps(example, ensure_ascii=False, indent=2)}},
            {'component': 'VExpansionPanels', 'content': [
                {'component': 'VExpansionPanel', 'content': [
                    {'component': 'VExpansionPanelTitle', 'text': '配置示例（仅示例，不会自动启用）'},
                    {'component': 'VExpansionPanelText', 'content': [
                        {'component': 'pre', 'text': json.dumps(example, ensure_ascii=False, indent=2)}]}]}]},
            {'component': 'VAlert', 'props': {'type': 'info', 'variant': 'tonal'},
             'text': '历史永久保存在插件数据目录的history.sqlite3；成功、处理中和结果待确认的链接不会再次自动提交。首次启用会处理RSS当前所有匹配条目。'},
            {'component': 'h3', 'text': '历史查询（保存后在详情页查看，或调用历史查询API）'},
            {'component': 'VTextField', 'props': {'model': 'history_search', 'label': '历史关键词（标题、链接或RSS名称）'}},
            {'component': 'VSelect', 'props': {'model': 'history_status', 'label': '历史状态', 'items': [
                {'title':'全部','value':''}, {'title':'已下载','value':'success'},
                {'title':'失败，可重试','value':'failed'}, {'title':'处理中','value':'submitting'},
                {'title':'结果待确认，不自动重试','value':'uncertain'}]}},
            {'component': 'VTextField', 'props': {'model': 'history_feed_id', 'label': 'RSS id（空为全部）'}},
            {'component': 'VTextField', 'props': {'model': 'history_page', 'type': 'number', 'min': 1, 'label': '历史页码'}},
            {'component': 'VSelect', 'props': {'model': 'history_page_size', 'label': '每页条数', 'items': [25,50,100,200]}},
        ]
        if getattr(self, '_error', ''):
            content.insert(0, {'component': 'VAlert', 'props': {'type': 'error'}, 'text': self._error})
        return [{'component': 'VForm', 'content': content}], {
            'enabled': False, 'feeds': '[]', 'history_search': '', 'history_status': '',
            'history_feed_id': '', 'history_page': 1, 'history_page_size': 50}

    def get_page(self):
        if self._store is None:
            return [{'component': 'VAlert', 'props': {'type': 'error'}, 'text': '历史数据库不可用'}]
        try:
            page = self._store.query(**self._history_query)
        except ValueError:
            return [{'component': 'VAlert', 'props': {'type': 'error'}, 'text': '历史查询条件无效，请调整状态、页码及每页数量'}]
        titles = {'success': '已下载', 'failed': '失败，可重试',
                  'submitting': '处理中或上次中断，禁止重复提交', 'uncertain': '结果待确认，禁止自动重试'}
        items = [dict(item, status_text=titles.get(item['status'], item['status'])) for item in page['items']]
        headers = [{'title': title, 'key': key} for key,title in (
            ('title','标题'), ('feed_name','RSS'), ('status_text','状态'), ('url','下载链接'),
            ('downloader','下载器'), ('save_path','配置目录'), ('tags','标签'), ('category','分类'),
            ('torrent_hash','种子哈希'), ('updated_at','更新时间'), ('message','说明'))]
        return [
            {'component': 'VAlert', 'props': {'type': 'info', 'variant': 'tonal'},
             'text': '共%s条；当前第%s页，每页%s条。可在插件配置中调整历史查询条件、页码和每页条数。' %
                     (page['total'], page['page'], page['page_size'])},
            {'component': 'VDataTable', 'props': {'headers': headers, 'items': items, 'item-value': 'id',
                                                 'items-per-page': 10, 'density': 'compact'}},
        ]
