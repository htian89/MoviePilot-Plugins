"""根据 Emby 用户的已看状态，为刚看完的电影或单集追加该用户的专属标签。"""

import re
from dataclasses import dataclass, field
from threading import Event as StopEvent
from threading import RLock

from app.plugins import _PluginBase
from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.network import RequestUtils, UrlUtils
from app.sdk.services import MediaServerHelper


def _identifier(value) -> str:
    """只接受可作为 Emby 单个路径段的 ID。"""
    value = str(value) if type(value) in (str, int) else ""
    return value if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", value) else ""


def _tag(user: str) -> str:
    """使用 Emby 用户 ID 生成改名后仍可使用的标签。"""
    return f"MP-WatchOnce-{user}"


@dataclass(frozen=True)
class _Target:
    """一次配置生效期间处理的服务器与用户，停用后取消该配置的待处理事件。"""

    server: str
    user: str
    stopped: StopEvent = field(default_factory=StopEvent)


class _EmbyError(Exception):
    """记录请求状态以区分临时故障和权限错误；日志不包含凭据。"""

    def __init__(self, status: int = 0):
        self.status = status
        super().__init__(f"HTTP {status}" if status else "连接失败")


class _Emby:
    """使用 MoviePilot 中已启用的 Emby 连接读取进度和追加标签。"""

    def __init__(self, config: dict):
        self.base = UrlUtils.standardize_base_url(config["host"]) + "emby/"
        self.http = RequestUtils(headers={"X-Emby-Token": config["apikey"]}, timeout=5, verify=True)

    def request(self, path: str, payload: dict | None = None):
        """读取 JSON 或追加标签，仅向配置好的服务器发送密钥。"""
        url = self.base + path
        if payload is None:
            response = self.http.get_res(url, allow_redirects=False)
        else:
            response = self.http.post_res(url, json=payload, allow_redirects=False)
        if response is None:
            raise _EmbyError()
        try:
            if not 200 <= response.status_code < 300:
                raise _EmbyError(response.status_code)
            if payload is None:
                return response.json()
        finally:
            response.close()

    @classmethod
    def from_config(cls, config):
        """忽略已禁用、非 Emby 和凭据不完整的连接。"""
        values = config.config if config and config.type == "emby" else None
        if values and values.get("host") and values.get("apikey"):
            return cls(values)
        return None


class EmbyWatchOnce(_PluginBase):
    """监听播放停止事件，确认用户看完后由 Emby 家长控制限制重播。"""

    plugin_name = "Emby 影视防重播"
    plugin_desc = "限制指定用户重播已看完的电影和电视剧单集，中途退出可续播。"
    plugin_icon = "https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/emby.png"
    plugin_version = "1.1.1"
    plugin_author = "htian89"
    author_url = "https://github.com/htian89"
    plugin_config_prefix = "embywatchonce_"
    plugin_order = 16
    auth_level = 1

    RETRY_DELAYS = (0, 1, 3)

    def __init__(self):
        super().__init__()
        self._target: _Target | None = None
        self._lock = RLock()

    def init_plugin(self, config: dict | None = None):
        """保存单个目标；未选用户或未启用时不处理事件。"""
        config = config or {}
        server, _, user = str(config.get("target") or "").rpartition("|")
        with self._lock:
            self.stop_service()
            if config.get("enabled") is True and server and _identifier(user):
                self._target = _Target(server, user)

    def get_state(self) -> bool:
        """返回当前配置是否在监听事件。"""
        return self._target is not None

    def stop_service(self):
        """唤醒正在等待进度落库的处理器，阻止其按旧配置写入。"""
        with self._lock:
            if self._target:
                self._target.stopped.set()
                self._target = None

    @eventmanager.register(EventType.WebhookMessage)
    def on_playback_stop(self, event: Event):
        """仅处理目标用户在指定服务器停止播放电影或单集的事件。"""
        target = self._target
        info = getattr(event, "event_data", None)
        if not target or not info or info.channel != "emby" or info.server_name != target.server:
            return
        if info.event != "playback.stop" or not isinstance(info.json_object, dict):
            return
        raw = info.json_object
        user, item = raw.get("User"), raw.get("Item")
        if not isinstance(user, dict) or _identifier(user.get("Id")) != target.user:
            return
        if not isinstance(item, dict) or item.get("Type") not in ("Movie", "Episode"):
            return
        item_id = _identifier(item.get("Id"))
        if not item_id:
            return
        client = _Emby.from_config(MediaServerHelper().get_config(target.server))
        if not client:
            logger.warning(f"影视防重播找不到可用的 Emby 连接：{target.server}")
            return

        for attempt, delay in enumerate(self.RETRY_DELAYS):
            if target.stopped.wait(delay):
                return
            try:
                # 串行化同一时刻到达的停止通知，并与停用/重新配置互斥。
                with self._lock:
                    if target.stopped.is_set():
                        return
                    if self._check_item(client, target, item_id, item["Type"], item.get("ServerId")):
                        return
            except _EmbyError as err:
                transient = err.status in (0, 408, 429) or err.status >= 500
                if not transient or attempt == len(self.RETRY_DELAYS) - 1:
                    logger.warning(f"影视防重播处理失败（{target.server}，条目 {item_id}）：{err}")
                    return
            except ValueError:
                logger.warning(f"影视防重播收到无效的 Emby 响应（{target.server}，条目 {item_id}）")
                return

    @staticmethod
    def _check_item(
        client: _Emby, target: _Target, item_id: str, item_type: str, server_id: str | None
    ) -> bool:
        """核对条目身份和用户已看状态。返回 False 时应稍后重查播放进度。"""
        try:
            detail = client.request(f"Users/{target.user}/Items/{item_id}")
        except _EmbyError as err:
            if err.status == 404:
                return True  # 已屏蔽或已从媒体库移除。
            raise
        if (
            not isinstance(detail, dict)
            or detail.get("Type") != item_type
            or _identifier(detail.get("Id")) != item_id
        ):
            return True
        if server_id and detail.get("ServerId") != server_id:
            return True
        watched = detail.get("UserData")
        if not isinstance(watched, dict) or watched.get("Played") is not True:
            return False
        tag = _tag(target.user)
        if tag in (detail.get("Tags") or []) or any(
            isinstance(t, dict) and t.get("Name") == tag for t in (detail.get("TagItems") or [])
        ):
            return True
        if not target.stopped.is_set():
            client.request(f"Items/{item_id}/Tags/Add", {"Tags": [{"Name": tag}]})
            logger.info(f"影视防重播已添加 {tag}（{target.server}，{item_type} {item_id}）")
        return True

    def get_form(self) -> tuple[list[dict], dict]:
        """按服务器列出已启用的用户，并展示需要在 Emby 屏蔽的准确标签。"""
        options = []
        unavailable = []
        for name, cfg in MediaServerHelper().get_configs().items():
            client = _Emby.from_config(cfg)
            if not client:
                continue
            try:
                users = client.request("Users")
            except (_EmbyError, ValueError):
                users = None
            if not isinstance(users, list):
                unavailable.append(name)
                continue
            for user in users:
                if not isinstance(user, dict):
                    continue
                uid = _identifier(user.get("Id"))
                policy = user.get("Policy") or {}
                if not uid or policy.get("IsDisabled"):
                    continue
                role = "（管理员）" if policy.get("IsAdministrator") else ""
                options.append(
                    {
                        "title": f"{name} / {user.get('Name') or uid}{role} · {_tag(uid)}",
                        "value": f"{name}|{uid}",
                    }
                )
        fields = [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用影视防重播"}},
            {
                "component": "VSelect",
                "props": {"model": "target", "label": "要限制的 Emby 用户", "items": options},
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "在所选用户的 Emby 家长控制中屏蔽选项末尾的 MP-WatchOnce 标签。"
                    "在 Emby 通知中启用播放停止 Webhook，选中要限制的电影库和剧集库，使用含 data 字段的表单，"
                    "地址为 MoviePilot 后端 /api/v1/webhook/?token=API_TOKEN&source=媒体服务器名。",
                },
            },
        ]
        if unavailable:
            fields.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "text": "无法读取这些服务器的用户列表：" + "、".join(unavailable),
                    },
                }
            )
        return [{"component": "VForm", "content": fields}], {"enabled": False, "target": ""}

    def get_api(self) -> list:
        """复用 MoviePilot 的 Webhook 路由。"""
        return []

    def get_page(self) -> list:
        """使用插件配置页显示操作说明。"""
        return []
