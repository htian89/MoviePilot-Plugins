"""MoviePilot V3 每周 Emby 账号播放时段。"""

from datetime import datetime, timezone
from functools import lru_cache
from threading import RLock
from typing import Annotated, Any

from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase
from app.sdk.logging import logger
from app.sdk.services import MediaServerHelper
from fastapi import Depends

from . import backend, emby

_LOADED = object()


class EmbyAccessSchedule(_PluginBase):
    plugin_name = "Emby 播放时段控制"
    plugin_desc = "为每个 Emby 用户按分钟设置每周播放时段，支持网格拖选，按北京时间自动启用或禁用账号。"
    plugin_icon = "https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/embyaccessschedule.png"
    plugin_version = "1.2.4"
    plugin_author = "htian89"
    author_url = "https://github.com/htian89"
    plugin_config_prefix = "embyaccessschedule_"
    plugin_order = 18
    auth_level = 1

    def __init__(self):
        super().__init__()
        self._lock = RLock()
        self._generation = 0
        self._stopped = True
        self._enabled = False
        self._rules = []
        self._rows = []
        self._pending = False
        self._config_to_load = _LOADED
        self._config_error = ""
        self._sync_error = ""

    @staticmethod
    def _validated(config):
        if not isinstance(config, dict) or type(config.get("enabled")) is not bool:
            raise ValueError("配置缺少有效的启用开关。")
        return {"enabled": config["enabled"], "rules": backend.parse_rules(config.get("rules"))}

    def init_plugin(self, config=None):
        with self._lock:
            self._generation += 1
            self._stopped = False
            self._config_to_load = config
            self._rows = []
            self._config_error = self._sync_error = ""
            self.reconcile(self._generation)

    def _load_config(self):
        previous = self.get_data("last_config")
        config = self._config_to_load
        if config is None:
            config = self.get_config() or previous
        if not config and previous is None:
            config = {"enabled": False, "rules": []}
        try:
            active = self._validated(config)
        except ValueError as error:
            self._config_error = f"时段设置无效：{error}"
            if previous is None:
                self._stopped = True
                return
            active = self._validated(previous)
            # The host stores the submitted form before calling this hook.
            if self.update_config(active) is False:
                raise OSError("无法恢复上一次有效设置")
            self._config_error += " 已保留上一次有效设置。"
        if active != previous:
            self.save_data("last_config", active)
        self._enabled, self._rules = active["enabled"], active["rules"]
        self._config_to_load = _LOADED

    @staticmethod
    def _client(server):
        return emby.EmbyClient(MediaServerHelper().get_config(server))

    def reconcile(self, generation):
        with self._lock:
            if self._generation != generation or not self.get_state():
                return
            try:
                if self._config_to_load is not _LOADED:
                    self._load_config()
                    if self._stopped:
                        return
                owned = self.get_data("owned")
                if owned is None:
                    owned = {}
                if not isinstance(owned, dict):
                    raise TypeError("禁用记录无效")
                rows = backend.sync(
                    self._rules if self._enabled else [], owned, lru_cache(maxsize=None)(self._client),
                    lambda records: self.save_data("owned", records), datetime.now(timezone.utc),
                )
                previous_states = {(r["server"], r["name"], r["state"]) for r in self._rows}
                for row in rows:
                    state = row["state"]
                    if ((state.startswith("待") or "核对" in state)
                            and (row["server"], row["name"], state) not in previous_states):
                        logger.warning(f"{self.plugin_name}：{row['server']} / {row['name']}，{state}")
                self._rows = rows
                self._pending = bool(owned)
                self._sync_error = ""
            except Exception:  # noqa: BLE001 -- retain the scheduled recovery after storage errors
                # Retry even after switch-off when the pending-account store is unavailable.
                self._pending = True
                self._sync_error = "同步未完成，请检查插件数据；将在下一分钟重试。"
                logger.error(f"{self.plugin_name}：{self._sync_error}")

    def stop_service(self):
        # The host also calls this for shutdown/reload. Only an explicitly saved
        # disabled configuration releases the accounts owned by the plugin.
        with self._lock:
            self._stopped = True
            self._generation += 1

    def get_state(self):
        return not self._stopped and bool(self._config_to_load is not _LOADED
                                          or (self._enabled and self._rules) or self._pending)

    def get_service(self):
        if not self.get_state():
            return []
        return [{"id": "EmbyAccessScheduleSync", "name": "核对 Emby 播放时段",
                 "trigger": "cron", "func": self.reconcile, "func_kwargs": {"generation": self._generation},
                 "kwargs": {"minute": "*", "second": 0, "coalesce": True, "max_instances": 1}}]

    @staticmethod
    def get_render_mode():
        return "vue", "dist/assets"

    def get_form(self):
        accounts, warnings = {}, []
        try:
            connections = MediaServerHelper().get_configs()
        except Exception:  # noqa: BLE001 -- keep existing rules editable during an SDK outage
            connections = {}
            warnings.append("读取 MoviePilot 媒体服务器配置失败。")
        for name, connection in connections.items():
            if connection.type != "emby":
                continue
            try:
                for account in emby.EmbyClient(connection).accounts(name):
                    accounts.setdefault((name, account["server_id"], account["user_id"]), account)
            except Exception:  # noqa: BLE001 -- isolate failures on each configured server
                warnings.append(f"无法完整读取「{name}」的账号，请检查连接和管理员权限。")
        return [], {"enabled": self._enabled, "rules": self._rules, "accounts": list(accounts.values()),
                    "form_error": " ".join(filter(None, [self._config_error, self._sync_error, *warnings]))}

    def get_page(self):
        return []

    def status(self, _user: Annotated[Any, Depends(get_current_active_superuser)] = None):
        with self._lock:
            return {"rows": list(self._rows), "error": self._config_error or self._sync_error}

    def get_api(self):
        return [{"path": "/status", "endpoint": self.status, "methods": ["GET"],
                 "auth": "bear", "summary": "读取 Emby 账号状态和下次切换时间"}]
