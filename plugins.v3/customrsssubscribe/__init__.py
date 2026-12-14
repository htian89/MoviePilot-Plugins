"""Independent RSS download schedules with persistent, queryable deduplication."""
import re
import sqlite3
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException
from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase
from app.schemas.types import MessageType
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.network import RssHelper
from app.sdk.services import DownloaderHelper

from .daily_report import DailyReport, parse_report_time
from .downloader import DownloaderAdapter
from .engine import HistoryBusy, HistoryStore, RssEngine, SKIPPED_READ, SubmissionRejected, _digest, _web_origin, parse_feeds
from .favorite_cache import FavoriteCache
from .feed_reads import FeedReads
from .preview import preview_entries, preview_source
from .swarm_notifications import SwarmNotifications
from .transfer import ManualRemovalConflict, TransferClient
from .transfer_monitor import TransferMonitor


class CustomRssSubscribe(_PluginBase):
    plugin_name = 'RSS 收割机'
    plugin_desc = '多源订阅自动巡逻，喜欢的资源一网打尽。'
    plugin_icon = 'https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/customrsssubscribe.png'
    plugin_version = '1.17.1'
    plugin_author = 'htian89'
    author_url = 'https://github.com/htian89'
    plugin_config_prefix = 'customrsssubscribe_'
    plugin_order = 20
    auth_level = 2

    def init_plugin(self, config=None):
        self.stop_service()
        config = config if isinstance(config, dict) else {}
        self._enabled = config.get('enabled') is True
        self._notify_enabled = config.get('notify') is True
        self._daily_time = None
        self._daily_report = None
        self._feeds = []
        self._store = None
        self._engine = None
        self._reads = None
        self._monitor = None
        self._error = ''
        self._history_query = {
            'search': str(config.get('history_search') or ''),
            'status': config.get('history_status') if config.get('history_status') in ('success', 'removed') else '',
            'feed_id': str(config.get('history_feed_id') or ''),
            'page': self._integer(config.get('history_page'), 1, 1, 1000000),
            'page_size': self._integer(config.get('history_page_size'), 50, 1, 200),
        }
        try:
            self._store = HistoryStore(self.get_data_path() / 'history.sqlite3', log=self._log_event)
            self._favorite_cache = FavoriteCache(self._store)
        except Exception:
            self._error = '无法打开历史数据库，请检查插件数据目录和数据库；未启用下载任务。'
            self._enabled = False
            logger.error(f'{self.plugin_name}：无法打开历史数据库，未启用下载任务')
            return
        try:
            self._feeds = parse_feeds(config.get('feeds') or '[]')
        except (ValueError, TypeError):
            self._error = '订阅配置无效，请检查订阅设置。自动下载已暂停。'
            self._enabled = False
        if config.get('daily_notify') is True and not self._error:
            try:
                self._daily_time = parse_report_time(config.get('daily_time', '10:00'))
                self._daily_report = DailyReport(self._store)
            except ValueError:
                logger.error(f'{self.plugin_name}：日报时间无效，请按 HH:mm 设置并保存')
            except (OSError, sqlite3.Error):
                logger.error(f'{self.plugin_name}：无法初始化日报，请检查插件数据目录')
        generation = self._generation

        notifications = SwarmNotifications() if self._notify_enabled else None
        self._swarm_notifications = notifications

        def on_event(feed, action, title, detail, downloader, *, record_id=None):
            if not (notifications and self._current(generation) and feed['notify']):
                return
            if action in ('RSS 读取失败', '下载提交失败', '提交结果待确认', '下载任务出错') and not feed['notify_failure']:
                return

            def send(stats):
                if self._current(generation):
                    self._send_notification(feed, action, title, detail, downloader, stats)

            if record_id is None:
                send(None)
                return
            try:
                digest, stats = self._store.notification_stats(record_id)
            except Exception:
                digest, stats = '', {}
            if digest:
                def read(on_partial):
                    return transfer_client.statistics(downloader, digest, on_partial=on_partial)

                notifications.notify(stats, read, send)
            else:
                send(stats)

        try:
            self._store.backfill_detail_urls(self._feeds)
            helper = DownloaderHelper()
            try:
                configs = helper.get_configs() or {}
            except Exception:
                configs = {}
            for feed in self._feeds:
                instance = configs.get(feed['downloader'])
                if feed['tags'] is None and getattr(instance, 'type', None) == 'qbittorrent':
                    feed['tags'] = 'MoviePilot,RSS'
            available = self._feeds if self._enabled else []
            active = [feed for feed in available if feed['enabled']]
            self._store.cancel_inactive(feed['id'] for feed in available)
            for feed in available:
                self._store.configure_retries(feed)
            self._reads = FeedReads(self._store, on_event=on_event, log=self._log_event)
            self._reads.configure(active, configured=self._feeds if not self._error else None)
            transfer_client = TransferClient(helper)
            self._monitor = TransferMonitor(self._store, transfer_client, on_event=on_event, log=self._log_event)
            self._monitor.configure(active, configured=self._feeds if not self._error else None, size_feeds=available)
        except Exception:
            self._error = '无法初始化重试计划，请检查插件历史数据库和下载器配置。'
            self._enabled = False
            logger.error(f'{self.plugin_name}：重试计划初始化失败，未启用下载任务')
            return

        self._engine = RssEngine(self._store, lambda feed: self._read(feed, generation),
                                 lambda feed, item, url: self._submit(feed, item, url, generation),
                                 current=lambda: self._current(generation), on_event=on_event, log=self._log_event)
        self._stopped = False

    def _log_event(self, feed, message, *, record_id=None, error=False):
        # Names, IDs, titles and URLs are supplied by users or RSS publishers.
        # A position in the configured list identifies the source without copying those values.
        position = next((n for n, item in enumerate(self._feeds, 1) if feed and item['id'] == feed['id']), None)
        source = f'订阅 #{position}，' if position else ''
        record = f'记录 #{record_id}，' if type(record_id) is int else ''
        write = logger.error if error else logger.info
        write(f'{self.plugin_name}：{source}{record}{message}')

    def _log_summary(self, feed, label, result):
        self._log_event(feed, f"{label}，读取条目={result.get('seen', 0)}，新增下载={result.get('downloaded', 0)}，"
                        f"重复={result.get('duplicate', 0)}，过滤={result.get('filtered', 0)}，"
                        f"无效={result.get('invalid', 0)}，失败={result.get('failed', 0)}，"
                        f"待确认={result.get('uncertain', 0)}，读取失败={result.get('fetch_failed', 0)}，"
                        f"超限暂缓={result.get('held', 0)}")

    def _send_notification(self, feed, action, title, detail, downloader, stats):
        try:
            fields = [('订阅', feed['name']), ('条目', title), ('下载器', downloader), ('原因', detail)]
            if stats is not None:
                fields.extend([('文件大小', self._file_size(stats.get('size'))),
                               ('做种人数', str(stats.get('seeders', '暂未上报'))),
                               ('下载人数', str(stats.get('leechers', '暂未上报')))])
            lines = []
            for label, value in fields:
                if value:
                    # RSS titles and user-supplied names may themselves contain signed links.
                    value = re.sub(r'(?:https?://|magnet:\?)\S+', '[链接]', value, flags=re.IGNORECASE)
                    lines.append(f"{label}：{' '.join(value.split())[:300]}")
            self.post_message(mtype=MessageType.Plugin, title=f'{self.plugin_name} · {action}', text='\n'.join(lines))
        except Exception:
            logger.error(f'{self.plugin_name}：发送通知失败，请检查 MoviePilot 插件消息渠道')

    @staticmethod
    def _file_size(size):
        if size is None:
            return '未知'
        for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB'):
            if size < 1024 or unit == 'EiB':
                return f"{size:.2f}".rstrip('0').rstrip('.') + ' ' + unit
            size /= 1024

    @staticmethod
    def _integer(value, default, low, high):
        try:
            if isinstance(value, bool):
                return default
            return max(low, min(high, int(value))) if value is not None else default
        except (ValueError, TypeError):
            return default

    def _downloads_enabled(self):
        return bool(getattr(self, '_enabled', False) and not getattr(self, '_stopped', True) and self._feeds)

    def get_state(self):
        return self._downloads_enabled() or (not getattr(self, '_stopped', True)
                                             and getattr(self, '_daily_report', None) is not None)

    def get_service(self):
        if not self.get_state():
            return []
        generation = self._generation
        jobs = []
        if self._daily_report is not None:
            jobs.append({'id': 'CustomRssSubscribeDailyReport', 'name': f'{self.plugin_name}：订阅日报',
                         'trigger': 'cron', 'func': self.send_daily_report, 'func_kwargs': {'generation': generation},
                         'kwargs': {'hour': self._daily_time.hour, 'minute': self._daily_time.minute,
                                    'max_instances': 1, 'coalesce': True,
                                    'misfire_grace_time': 3600}})
        if not self._downloads_enabled():
            return jobs
        for feed in self._feeds:
            if not feed['enabled']:
                continue
            period = feed['interval_minutes']
            if isinstance(period, str):
                # Passing fields to the host scheduler inherits its configured timezone.
                trigger = 'cron'
                timing = dict(zip(('minute', 'hour', 'day', 'month', 'day_of_week'), period.split(), strict=True))
            else:
                trigger = 'interval'
                timing = {'minutes': period}
            jobs.append({'id': 'CustomRssSubscribe_' + feed['id'],
                         'name': f"{self.plugin_name}：{feed['name']}",
                         'trigger': trigger, 'func': self.refresh_feed,
                         'func_kwargs': {'feed_id': feed['id'], 'generation': generation},
                         'kwargs': {**timing, 'max_instances': 1, 'coalesce': True}})
        scheduled_reads = any(f['enabled'] for f in self._feeds)
        if not scheduled_reads and not any(f['pause_over_gib'] for f in self._feeds):
            return jobs
        maintenance = '重试与下载任务检查' if scheduled_reads else '手动下载任务大小检查'
        jobs.append({'id': 'CustomRssSubscribeRetryPending', 'name': f'{self.plugin_name}：{maintenance}',
                     'trigger': 'interval', 'func': self.retry_pending, 'func_kwargs': {'generation': generation},
                     'kwargs': {'minutes': 1, 'max_instances': 1, 'coalesce': True}})
        return jobs

    def send_daily_report(self, generation=None):
        generation = self._generation if generation is None else generation
        report = self._daily_report

        def current():
            return not self._stopped and generation == self._generation and report is self._daily_report

        if report is None or not current():
            return

        def post(title, text):
            if not current():
                raise RuntimeError('日报设置已变更')
            self.post_message(mtype=MessageType.Plugin, title=title, text=text)

        try:
            report.send(self._feeds, datetime.now(ZoneInfo(settings.TZ)), self._daily_time.strftime('%H:%M'), post)
        except Exception:
            if current():
                logger.error(f'{self.plugin_name}：日报发送未完成，请检查插件数据目录和 MoviePilot 插件消息渠道')

    def _current(self, generation):
        return generation == self._generation and self._downloads_enabled()

    @staticmethod
    def _site_user_agent(url):
        origin = _web_origin(url)
        if not origin:
            return None
        try:
            from app.db.oper.site import SiteOper
            from app.domain.site import is_valid_http_header_value

            # The stored domain may be the parent domain of the configured site URL.
            for site in SiteOper().list():
                if _web_origin(site.url) == origin and site.ua and is_valid_http_header_value(site.ua):
                    return site.ua
        except Exception:
            logger.warning('读取站点 UA 失败，本次使用默认浏览器标识')
        return None

    @classmethod
    def _fetch(cls, feed):
        options = {'proxy': feed.get('proxy', False)}
        if feed.get('use_site_ua'):
            options['timeout'] = 60
            ua = cls._site_user_agent(feed['url'])
            if ua:
                options['ua'] = ua
        return RssHelper().parse(feed['url'], **options)

    def _read(self, feed, generation, **read_options):
        reads = self._reads
        if not self._current(generation):
            return []
        items = reads.read(feed, self._fetch, **read_options)
        # A reload during RSS I/O invalidates the result before the engine claims any items.
        return items if self._current(generation) else []

    def retry_pending(self, generation=None):
        generation = self._generation if generation is None else generation
        engine, monitor, feeds = self._engine, self._monitor, self._feeds
        if not self._current(generation):
            return {'skipped': True}

        def current():
            return self._current(generation)

        def retry_read(feed):
            return engine.refresh(feed, fetch=lambda active: self._read(active, generation, retry_only=True))

        scan = ('下载任务检查', lambda feed: monitor.scan(feed, current=current))
        retry_and_scan = (('种子提交重试', engine.retry_due), ('RSS 读取重试', retry_read), scan)
        for feed in feeds:
            phases = ()
            if feed['enabled']:
                phases = retry_and_scan if feed['retry_count'] else (scan,)
            if feed.get('pause_over_gib', 0):
                phases += (('任务大小检查', lambda f: monitor.check_sizes(f, current=current)),)
            if feed['enabled'] and feed.get('remove_missing_content'):
                phases += (('下载内容检查', lambda f: monitor.clean_missing(f, current=current)),)
            if feed['enabled'] and feed.get('auto_remove_hours'):
                phases += (('自动删种检查', lambda f: monitor.expire(f, current=current)),)
            for label, action in phases:
                if not current():
                    return {'skipped': True}
                try:
                    result = action(feed)
                    if result and any(result.values()):
                        self._log_summary(feed, label, result)
                except Exception:
                    self._log_event(feed, f'{label}失败，请检查历史数据库和下载器状态', error=True)
        if current() and any(f['enabled'] for f in feeds):
            try:
                monitor.refresh_history_names(current)
            except (sqlite3.Error, OSError):
                self._log_event(None, '无法更新历史下载任务名称，请检查历史数据库', error=True)

    def _submit(self, feed, item, url, generation=None):
        def ensure_current():
            if (not self._downloads_enabled() or feed not in self._feeds
                    or (generation is not None and generation != self._generation)):
                raise SubmissionRejected.known('任务已停止或RSS配置已变更，未提交下载请求')

        ensure_current()
        store = self._store

        def claim(torrent_hash):
            # 获取种子内容可能耗时；占位前再次核对订阅是否仍然有效。
            ensure_current()
            store.claim_hash(url, torrent_hash)

        return DownloaderAdapter(DownloaderHelper()).submit(feed, item, url, claim_hash=claim, capture_receipt=True)

    def refresh_feed(self, feed_id, generation=None, *, manual=False):
        generation = self._generation if generation is None else generation
        engine, feeds = self._engine, self._feeds
        if not self._current(generation):
            return {'skipped': True}
        feed = next((item for item in feeds if item['id'] == feed_id and (manual or item['enabled'])), None)
        if not feed:
            return {'skipped': True}
        try:
            if manual:
                items = self._read(feed, generation, manual=True)
                if items is SKIPPED_READ or not self._current(generation):
                    return {'skipped': True}
                result = engine.refresh(feed, fetch=lambda _: items, manual=True)
            else:
                result = engine.refresh(feed)
            if not self._current(generation):
                return {'skipped': True}
            self._log_summary(feed, '刷新完成', result)
            return result
        except Exception:
            self._log_event(feed, '刷新未完成，请检查历史数据库与下载器状态', error=True)
            return {'failed': 1}

    def stop_service(self):
        # The host scheduler owns interval jobs and removes them during reload.
        # Old callbacks refuse new work after this flag is set. SQLite connections
        # are short lived; no shared connection is closed beneath an active job.
        self._stopped = True
        self._generation = getattr(self, '_generation', 0) + 1
        cache = getattr(self, '_favorite_cache', None)
        if cache is not None:
            cache.close()
        notifications = getattr(self, '_swarm_notifications', None)
        if notifications:
            notifications.close()
            self._swarm_notifications = None

    def get_api(self):
        return [
            {'path': '/preview', 'endpoint': self.preview, 'methods': ['POST'],
             'summary': '只读预览 RSS 地址和当前过滤结果', 'auth': 'bear'},
            {'path': '/categories', 'endpoint': self.categories, 'methods': ['GET'],
             'summary': '查询所选 qBittorrent 实例的分类名称', 'auth': 'bear'},
            {'path': '/history', 'endpoint': self.history, 'methods': ['GET'],
             'summary': '按关键词、状态和RSS查询自动下载历史', 'auth': 'bear'},
            {'path': '/history/{record_id}', 'endpoint': self.delete_history, 'methods': ['DELETE'],
             'summary': '删除历史，可同时移除下载任务及文件', 'auth': 'bear'},
            {'path': '/history/{record_id}/selected', 'endpoint': self.delete_selected_history, 'methods': ['DELETE'],
             'summary': '删除勾选的已提交记录，可同时移除其下载任务及文件', 'auth': 'bear'},
            {'path': '/history/{record_id}/task-name', 'endpoint': self.history_task_name, 'methods': ['GET'],
             'summary': '读取历史记录原下载器中的当前任务名称', 'auth': 'bear'},
            {'path': '/history/{record_id}/task', 'endpoint': self.history_task, 'methods': ['GET'],
             'summary': '核对下载器中将要移除的任务和保存位置', 'auth': 'bear'},
            {'path': '/history/{record_id}/favorite', 'endpoint': self.add_favorite, 'methods': ['PUT'],
             'summary': '收藏下载记录', 'auth': 'bear'},
            {'path': '/history/{record_id}/favorite', 'endpoint': self.delete_history_favorite, 'methods': ['DELETE'],
             'summary': '取消所选下载记录当前的收藏', 'auth': 'bear'},
            {'path': '/favorites', 'endpoint': self.favorites, 'methods': ['GET'],
             'summary': '搜索和筛选收藏', 'auth': 'bear'},
            {'path': '/favorites/{favorite_id}', 'endpoint': self.delete_favorite, 'methods': ['DELETE'],
             'summary': '取消收藏', 'auth': 'bear'},
            {'path': '/favorites/{favorite_id}/redownload', 'endpoint': self.redownload_favorite, 'methods': ['POST'],
             'summary': '从收藏手动重新下载', 'auth': 'bear'},
            {'path': '/history-options', 'endpoint': self.history_options, 'methods': ['GET'],
             'summary': '查询可筛选的订阅及历史页初始条件', 'auth': 'bear'},
            {'path': '/run', 'endpoint': self.run, 'methods': ['POST'],
             'summary': '手动刷新指定 RSS，省略订阅编号时刷新全部启用的订阅', 'auth': 'bear'},
        ]

    def preview(self, payload: dict, _user: Any = Depends(get_current_active_superuser)):
        try:
            source = preview_source(payload)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        try:
            entries = self._fetch(source)
        except Exception:
            entries = False
        if entries is None:
            raise HTTPException(status_code=502, detail='RSS 地址可能已过期，请检查订阅地址')
        if not isinstance(entries, (list, tuple)):
            raise HTTPException(status_code=502, detail='无法读取 RSS，请检查地址、网络和代理设置')
        return preview_entries(source, entries)

    def history_task_name(self, record_id: int, generation: int, _user: Any = Depends(get_current_active_superuser)):
        store = self._require_store(record_id)

        def current_target():
            try:
                target = store.history_name_target(record_id, generation)
            except HistoryBusy as error:
                raise HTTPException(status_code=409, detail=str(error)) from None
            except (sqlite3.Error, OSError):
                raise HTTPException(status_code=503, detail='无法读取下载历史') from None
            if target is None:
                raise HTTPException(status_code=404, detail='该历史记录已不存在。')
            return target

        target = current_target()
        if target['task_removed_at']:
            return {'status': 'removed'}
        try:
            result = TransferClient(DownloaderHelper()).history_task_name(
                target['downloader'], target['torrent_hash'], added_at=target['added_at'],
                client_type=target['client_type'], service_key=target['service_key'], submitted_at=target['submitted_at'])
        except Exception:
            raise HTTPException(status_code=502, detail='无法连接原下载器，请稍后重试。') from None
        # The row may have been replayed or removed while the downloader was responding.
        latest = current_target()
        if latest['task_removed_at']:
            return {'status': 'removed'}
        if any(latest[key] != value for key, value in target.items() if key != 'task_name'):
            raise HTTPException(status_code=409, detail='任务已变化，请刷新运行历史。')
        if result.get('status') == 'present':
            try:
                store.save_history_names([(target, result['name'])])
            except (sqlite3.Error, OSError):
                self._log_event(None, '无法保存历史下载任务名称', record_id=record_id, error=True)
        return result

    def history_task(self, record_id: int, generation: int, _user: Any = Depends(get_current_active_superuser)):
        store = self._require_store(record_id)
        try:
            target = store.removal_target(record_id, generation)
        except HistoryBusy as error:
            raise HTTPException(status_code=409, detail=str(error) or '关联任务正在处理') from None
        except (sqlite3.Error, OSError):
            raise HTTPException(status_code=503, detail='无法读取下载历史') from None
        if not target:
            raise HTTPException(status_code=404, detail='该历史记录已不存在。')
        try:
            return TransferClient(DownloaderHelper()).preview_history_task(
                target['downloader'], target['torrent_hash'], added_at=target['added_at'],
                client_type=target['client_type'], service_key=target['service_key'],
                submitted_at=target['submitted_at'], started_at=target['started_at'])
        except ManualRemovalConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except Exception:
            raise HTTPException(status_code=502, detail='无法核对原下载器中的任务，请检查下载器连接。') from None

    def delete_history(self, record_id: int, _user: Any = Depends(get_current_active_superuser), *,
                       mode: str = 'record', generation: int | None = None, confirmation: str = ''):
        return self._delete_history(record_id, mode, generation, confirmation, selected_only=False)

    def delete_selected_history(self, record_id: int, generation: int,
                                _user: Any = Depends(get_current_active_superuser), *,
                                mode: str = 'record', confirmation: str = ''):
        return self._delete_history(record_id, mode, generation, confirmation, selected_only=True)

    def _delete_history(self, record_id, mode, generation, confirmation, *, selected_only):
        store = self._require_store(record_id)
        if mode not in ('record', 'task', 'task_files'):
            raise HTTPException(status_code=400, detail='未知的删除方式')
        if (selected_only or mode != 'record') and (type(generation) is not int or generation < 0):
            raise HTTPException(status_code=400, detail='请刷新运行历史，重新选择需要移除的任务')

        def remove(target):
            if (not target['added_at'] or not target['service_key']) and not confirmation:
                raise HTTPException(status_code=409, detail='请先核对原下载器中的实际任务和保存位置，再确认删除。')
            try:
                client = TransferClient(DownloaderHelper())
                status = client.remove_history_task(
                    target['downloader'], target['torrent_hash'], delete_files=mode == 'task_files',
                    added_at=target['added_at'], client_type=target['client_type'], submitted_at=target['submitted_at'],
                    started_at=target['started_at'], service_key=target['service_key'], confirmation=confirmation or None)
            except ManualRemovalConflict as error:
                self._log_event(None, '手动删除：下载器任务身份或预览已变化', record_id=record_id, error=True)
                raise HTTPException(status_code=409, detail=str(error)) from None
            except Exception:
                self._log_event(None, '手动删除：无法确认下载器的移除结果，已保留历史', record_id=record_id, error=True)
                raise HTTPException(status_code=502, detail='未能确认下载器的删除结果，历史已保留。请先核对下载器。') from None
            if status not in ('removed', 'missing'):
                raise HTTPException(status_code=502, detail='下载器未确认任务移除，历史已保留。')
            if status == 'missing' and mode == 'task_files':
                raise HTTPException(status_code=409, detail='原下载器中没有该任务，无法通过下载器删除文件。请核对文件后选择仅删除记录。')
            return status

        try:
            if mode == 'record':
                deleted = store.delete_history(record_id, selected_only=selected_only, generation=generation)
                return {'success': True, 'deleted': deleted}
            deleted, status = store.delete_with_task(record_id, generation, remove, selected_only=selected_only)
        except HistoryBusy as error:
            raise HTTPException(status_code=409, detail=str(error) or '关联任务正在处理，请稍后再试') from None
        except (sqlite3.Error, OSError):
            raise HTTPException(status_code=503, detail='无法更新历史，请核对下载器状态后刷新记录') from None
        if deleted:
            message = ('原下载器中没有该任务，已清除历史' if status == 'missing' else
                       '已移除任务并请求删除下载文件' if mode == 'task_files' else '已移除任务并保留下载文件')
            self._log_event(None, '手动删除：' + message, record_id=record_id)
        return {'success': True, 'deleted': deleted, 'task_status': status}

    def _require_store(self, identifier=None):
        if identifier is not None and (type(identifier) is not int or not 1 <= identifier <= 2**63 - 1):
            raise HTTPException(status_code=400, detail='记录编号无效')
        if self._store is None:
            raise HTTPException(status_code=503, detail='历史数据库不可用')
        return self._store

    def add_favorite(self, record_id: int, _user: Any = Depends(get_current_active_superuser)):
        store = self._require_store(record_id)
        try:
            saved = store.add_favorite(record_id, self._feeds)
            if saved['source_mode'] == 'link' and saved['torrent_hash']:
                self._favorite_cache.wake()
            return {'success': True, 'favorite_id': saved['id']}
        except KeyError:
            raise HTTPException(status_code=404, detail='下载记录不存在') from None
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except (sqlite3.Error, OSError):
            raise HTTPException(status_code=503, detail='收藏暂时不可用，请稍后重试') from None

    def delete_history_favorite(self, record_id: int, generation: int, _user: Any = Depends(get_current_active_superuser)):
        store = self._require_store(record_id)
        if type(generation) is not int or generation < 0:
            raise HTTPException(status_code=400, detail='请刷新运行历史，重新选择需要取消收藏的记录')
        try:
            return {'success': True, 'deleted': store.delete_history_favorite(record_id, generation)}
        except HistoryBusy as error:
            raise HTTPException(status_code=409, detail=str(error) or '正在重新下载，请稍后取消收藏') from None
        except (sqlite3.Error, OSError):
            raise HTTPException(status_code=503, detail='收藏暂时不可用，请稍后重试') from None

    def delete_favorite(self, favorite_id: int, _user: Any = Depends(get_current_active_superuser)):
        store = self._require_store(favorite_id)
        try:
            store.delete_favorite(favorite_id)
        except HistoryBusy:
            raise HTTPException(status_code=409, detail='正在重新下载，请稍后取消收藏') from None
        return {'success': True}

    def favorites(self, search: str = '', status: str = '', feed_id: str = '',
                  page: int = 1, page_size: int = 50, tag: str = '', category: str = '',
                  _user: Any = Depends(get_current_active_superuser)):
        store = self._require_store()
        try:
            return store.query_favorites(search=search, status=status, feed_id=feed_id, tag=tag, category=category,
                                         page=page, page_size=page_size)
        except ValueError:
            raise HTTPException(status_code=400, detail='收藏查询条件无效') from None

    def redownload_favorite(self, favorite_id: int, _user: Any = Depends(get_current_active_superuser)):
        store = self._require_store(favorite_id)
        generation = self._generation
        if not self._enabled or self._stopped or self._error:
            raise HTTPException(status_code=409, detail='请先启用插件并检查订阅配置')

        def submit(item, verify_hash):
            adapter = DownloaderAdapter(DownloaderHelper())
            def verify(digest):
                if self._stopped or generation != self._generation:
                    raise SubmissionRejected.known('配置已变更，请重新操作')
                others = item.get('other_downloaders', ())
                for downloader in others:
                    adapter.check_absent(downloader, digest)
                if self._stopped or generation != self._generation:
                    raise SubmissionRejected.known('配置已变更，请重新操作')
                verify_hash(digest, absent_downloaders=others)

            snapshot = {key: item[key] for key in ('downloader', 'tags', 'category', 'save_path', 'proxy')}
            snapshot['url'] = item['feed_url']
            feed = next((f for f in self._feeds if f['id'] == item['feed_id'] and f['enabled']
                         and _digest(f['url']) == item['feed_url_hash']), None)
            if feed:
                snapshot.update(auto_remove_hours=feed['auto_remove_hours'], remove_missing_content=feed['remove_missing_content'])
            return adapter.submit(snapshot, {'title': item['title']}, item['url'],
                    claim_hash=verify, expected_hash=item['torrent_hash'], metainfo=item.get('metainfo'), capture_receipt=True)

        try:
            result = store.redownload_favorite(favorite_id, submit)
        except HistoryBusy as error:
            raise HTTPException(status_code=409, detail=str(error) or '相关下载正在处理中，请稍后再试') from None
        except KeyError:
            raise HTTPException(status_code=404, detail='收藏不存在') from None
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except (sqlite3.Error, OSError):
            raise HTTPException(status_code=503, detail='无法确认下载结果，请先核对下载器') from None
        if result['reused'] or not result['success']:
            self._log_event(None, '收藏重新下载：' + result['message'], record_id=result['record_id'],
                            error=not result['success'])
        if not result['success']:
            raise HTTPException(status_code=409 if result['status'] == 'uncertain' else 502, detail=result['message'])
        return result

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
                page: int = 1, page_size: int = 50, kind: str = '', tag: str = '', category: str = '',
                _user: Any = Depends(get_current_active_superuser)):
        store, monitor, generation = self._store, self._monitor, self._generation
        if store is None:
            return {'items': [], 'total': 0, 'page': 1, 'page_size': 50,
                    'error': '历史数据库不可用'}
        try:
            if search and monitor and monitor.store is store:
                try:
                    monitor.refresh_history_names(lambda: self._generation == generation)
                except (sqlite3.Error, OSError):
                    self._log_event(None, '无法更新下载任务名称，继续搜索已保存的历史', error=True)
            return store.query(search=search, status=status, feed_id=feed_id, kind=kind, tag=tag, category=category,
                               page=page, page_size=page_size)
        except ValueError:
            raise HTTPException(status_code=400, detail='历史查询参数无效，请检查状态、页码及每页数量')

    def run(self, feed_id: str = '', _user: Any = Depends(get_current_active_superuser)):
        generation = self._generation
        if not self._current(generation):
            return {'success': False, 'message': '请先启用自动下载并保存有效的 RSS 订阅'}
        if feed_id:
            selected = [feed for feed in self._feeds if feed['id'] == feed_id]
        else:
            selected = [feed for feed in self._feeds if feed['enabled']]
        if not selected:
            return {'success': False, 'message': '未找到已保存的订阅' if feed_id else '没有已启用的订阅'}
        return {'success': True, 'results': {feed['id']: self.refresh_feed(feed['id'], generation, manual=bool(feed_id))
                                             for feed in selected}}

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
            'enabled': False, 'notify': False, 'daily_notify': False, 'daily_time': '10:00',
            'feeds': [], 'downloader_options': options,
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
        filters = self._store.filter_options() if self._store else {'tags': [], 'categories': []}
        return {**filters, 'feeds': [{'id': key, 'name': name} for key, name in names.items()],
                'query': self._history_query}
