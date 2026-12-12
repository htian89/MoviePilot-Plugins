"""在 MoviePilot 中管理已配置的 qBittorrent 实例分类。"""

from threading import RLock
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase
from app.sdk.services import DownloaderHelper

from .backend import ApplyRequest, ChangeRequest, apply_changes, category_catalog, preview, validate_profile

Admin = Annotated[Any, Depends(get_current_active_superuser)]


class DownloaderCategoryManager(_PluginBase):
    plugin_name = '下载器分类管理'
    plugin_desc = '按 qBittorrent 实例配置电影、电视剧和音乐分类及保存路径。'
    plugin_icon = 'https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/downloadercategorymanager.png'
    plugin_version = '1.0.4'
    plugin_author = 'htian89'
    author_url = 'https://github.com/htian89'
    plugin_config_prefix = 'downloadercategorymanager_'
    plugin_order = 19
    auth_level = 1

    def __init__(self):
        super().__init__()
        self._lock = RLock()

    def init_plugin(self, config=None):
        pass

    def stop_service(self):
        pass

    def get_state(self):
        return True

    @staticmethod
    def get_render_mode():
        return 'vue', 'dist/assets'

    def get_form(self):
        return [], {}

    def get_page(self):
        return []

    @staticmethod
    def _catalog(request: Request):
        runtime = getattr(request.app.state, 'host_runtime', None)
        classification = getattr(runtime, 'classification', None)
        policy = classification.active_policy() if classification else None
        return category_catalog(policy)

    @staticmethod
    def _service(name):
        service = DownloaderHelper().get_service(name=name, type_filter='qbittorrent')
        if not service or not service.config or not service.config.enabled:
            raise HTTPException(404, '所选 qBittorrent 实例不存在或未启用。')
        return service

    @classmethod
    def _connection(cls, name):
        service = cls._service(name)
        try:
            client = service.instance.qbc
            if client is not None:
                return client
        except Exception:
            pass
        raise HTTPException(502, '无法连接所选 qBittorrent，请检查 MoviePilot 下载器设置。')

    @staticmethod
    def _profile(body):
        try:
            return validate_profile(body.profile)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    def _profiles(self):
        stored = self.get_data('profiles')
        if stored is None:
            return {}
        if not isinstance(stored, dict):
            raise HTTPException(503, '已保存的下载器分类设置无法读取。')
        return stored

    def settings(self, request: Request, _admin: Admin):
        with self._lock:
            profiles = self._profiles()
        options = [name for name, config in DownloaderHelper().get_configs().items()
                   if config.type == 'qbittorrent' and config.enabled]
        return {'downloaders': options, 'profiles': profiles, 'catalog': self._catalog(request)}

    def save(self, body: ChangeRequest, _admin: Admin):
        profile = self._profile(body).model_dump()
        self._service(body.downloader)
        with self._lock:
            profiles = {**self._profiles(), body.downloader: profile}
            self.save_data('profiles', profiles)
            if self._profiles().get(body.downloader) != profile:
                raise HTTPException(503, '无法确认分类设置已保存。')
        return {'profile': profile}

    @staticmethod
    def _preview(request, client, downloader, profile):
        try:
            current = client.torrents_categories()
            version = str(client.app_version())
        except Exception:
            raise HTTPException(502, '无法读取 qBittorrent 分类或版本。') from None
        try:
            relocation = client.app_preferences().get('category_changed_tmm_enabled')
        except Exception:
            relocation = None
        return preview(profile, DownloaderCategoryManager._catalog(request), current,
                       downloader=downloader, relocation=relocation, version=version)

    def preview_changes(self, request: Request, body: ChangeRequest, _admin: Admin):
        profile = self._profile(body)
        client = self._connection(body.downloader)
        return self._preview(request, client, body.downloader, profile)

    def apply(self, request: Request, body: ApplyRequest, _admin: Admin):
        profile = self._profile(body)
        with self._lock:
            client = self._connection(body.downloader)
            plan = self._preview(request, client, body.downloader, profile)
            if body.revision != plan['revision']:
                raise HTTPException(409, '分类预览已变化，请重新预览后再应用。')
            if any(row['status'] == 'conflict' for row in plan['rows']):
                raise HTTPException(409, '请先解决同名分类的路径冲突。')
            updates = set(body.updates)
            available = {row['name'] for row in plan['rows'] if row['status'] == 'update'}
            if not updates <= available:
                raise HTTPException(422, '所选更新项已失效，请重新预览。')
            return {'results': apply_changes(client, plan['rows'], updates, plan['version'])}

    def get_api(self):
        return [
            {'path': '/settings', 'endpoint': self.settings, 'methods': ['GET'], 'auth': 'bear',
             'summary': '读取下载器与分类设置'},
            {'path': '/save', 'endpoint': self.save, 'methods': ['POST'], 'auth': 'bear',
             'summary': '保存指定下载器的分类设置'},
            {'path': '/preview', 'endpoint': self.preview_changes, 'methods': ['POST'], 'auth': 'bear',
             'summary': '预览指定下载器的分类变更'},
            {'path': '/apply', 'endpoint': self.apply, 'methods': ['POST'], 'auth': 'bear',
             'summary': '应用所选 qBittorrent 分类变更'},
        ]
