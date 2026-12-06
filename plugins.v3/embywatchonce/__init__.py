"""根据 Emby 用户的已看状态，为刚看完的电影或单集追加该用户的专属标签。"""

import json
import re
from dataclasses import asdict, dataclass, field
from math import isfinite
from threading import Event as StopEvent
from threading import RLock, Timer
from time import time

from app.plugins import _PluginBase
from app.schemas.types import EventType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.network import RequestUtils, UrlUtils
from app.sdk.services import MediaServerHelper

from .history import history_page, read_legacy_history


def _identifier(value) -> str:
    """只接受可作为 Emby 单个路径段的 ID。"""
    value = str(value) if type(value) in (str, int) else ""
    return value if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", value) else ""


def _tag(user: str) -> str:
    """使用 Emby 用户 ID 生成改名后仍可使用的标签。"""
    return f"MP-WatchOnce-{user}"


def _media_title(media: dict) -> str:
    name = str(media.get("Name") or "")
    series = str(media.get("SeriesName") or "")
    if media.get("Type") != "Episode" or not (series or name):
        return name
    episode = "".join(
        f"{prefix}{media[key]:02d}"
        for prefix, key in (("S", "ParentIndexNumber"), ("E", "IndexNumber"))
        if type(media.get(key)) is int
    )
    return " ".join(part for part in (series, episode, name) if part)


@dataclass(frozen=True)
class _Item:
    """按服务器、用户和条目去重，写标签前再核对类型和服务器 ID。"""

    server: str
    user: str
    item_id: str
    item_type: str = field(compare=False)
    server_id: str | None = field(compare=False)
    user_name: str = field(default="", compare=False)
    title: str = field(default="", compare=False)

    @property
    def target(self) -> str:
        return f"{self.server}|{self.user}"


class _EmbyError(Exception):
    """记录请求状态以区分临时故障和权限错误；日志不包含凭据。"""

    def __init__(self, status: int = 0):
        self.status = status
        super().__init__(f"HTTP {status}" if status else "连接失败")

    @property
    def transient(self) -> bool:
        return self.status in (0, 408, 429) or self.status >= 500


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

    def untagged_item(self, item: _Item) -> dict | None:
        """返回身份匹配且尚未添加用户专属标签的 Emby 条目。"""
        try:
            detail = self.request(f"Users/{item.user}/Items/{item.item_id}")
        except _EmbyError as err:
            if err.status == 404:
                return None
            raise
        if (
            not isinstance(detail, dict)
            or detail.get("Type") != item.item_type
            or _identifier(detail.get("Id")) != item.item_id
            or (item.server_id and detail.get("ServerId") != item.server_id)
        ):
            return None
        tag = _tag(item.user)
        if tag in (detail.get("Tags") or []) or any(
            isinstance(t, dict) and t.get("Name") == tag for t in (detail.get("TagItems") or [])
        ):
            return None
        return detail

    def add_tag(self, item: _Item):
        tag = _tag(item.user)
        self.request(f"Items/{item.item_id}/Tags/Add", {"Tags": [{"Name": tag}]})
        logger.info(f"影视防重播已添加 {tag}（{item.server}，{item.item_type} {item.item_id}）")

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
    plugin_desc = "可为多个 Emby 用户分别限制电影和单集重播，支持看完后延迟标记。"
    plugin_icon = "https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/emby.png"
    plugin_version = "1.3.0"
    plugin_author = "htian89"
    author_url = "https://github.com/htian89"
    plugin_config_prefix = "embywatchonce_"
    plugin_order = 16
    auth_level = 1

    HISTORY_LIMIT = 100
    RETRY_DELAYS = (0, 1, 3)

    def __init__(self):
        super().__init__()
        self._lock = RLock()
        self._targets: set[str] = set()
        self._stopped = StopEvent()
        self._delay: float | None = 0
        self._pending: dict[_Item, float] = {}
        self._timer: Timer | None = None
        self._next_due: float | None = None

    def init_plugin(self, config: dict | None = None):
        """迁移单选配置，恢复仍适用于当前用户的延迟标记。"""
        config = config or {}
        with self._lock:
            self.stop_service()
            targets = config.get("target", [])
            if isinstance(targets, str):
                targets = [targets] if targets else []
                self.update_config({**config, "target": targets})
            if config.get("enabled") is True and isinstance(targets, list):
                for value in targets:
                    if isinstance(value, str):
                        server, _, user = value.rpartition("|")
                        if server and _identifier(user):
                            self._targets.add(value)
            self._stopped = StopEvent()
            try:
                self._delay = float(config.get("delay_minutes") or 0) * 60
                if not isfinite(self._delay) or self._delay < 0:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                logger.warning("影视防重播的标记延迟应为非负分钟数，请修改配置后保存")
                self._delay = None

            if self.get_data("history") is None:
                self._import_log_history()

            records = self.get_data("pending") or []
            self._pending = {}
            for row in records:
                item = _Item(
                    row["server"], row["user"], row["item_id"], row["item_type"], row["server_id"],
                    row.get("user_name", ""), row.get("title", ""),
                )
                if item.target in self._targets:
                    self._pending[item] = row["due"]
            if len(self._pending) != len(records):
                self._save_pending()
            self._schedule_next()

    def get_state(self) -> bool:
        """返回当前配置是否在监听事件。"""
        return bool(self._targets)

    def stop_service(self):
        """停止本次配置的计时器和事件处理，保留持久化任务供重启恢复。"""
        with self._lock:
            self._stopped.set()
            self._targets.clear()
            if self._timer:
                self._timer.cancel()
            self._timer = None
            self._next_due = None

    def _save_pending(self):
        self.save_data("pending", [{**asdict(item), "due": due} for item, due in self._pending.items()])

    def _schedule_next(self):
        """只为最近的截止时间设置计时器，空队列无需轮询。调用方持锁。"""
        due = min(self._pending.values(), default=None)
        if due == self._next_due:
            return
        if self._timer:
            self._timer.cancel()
        self._next_due = due
        self._timer = None
        if due is not None:
            wait = min(max(due - time(), 0), 86400)
            self._timer = Timer(wait, self._run_due, args=(self._stopped, due))
            self._timer.daemon = True
            self._timer.start()

    def _mark_due(self, item: _Item, stopped: StopEvent) -> bool:
        """返回是否可以移除记录。连接故障保留记录，稍后再查。"""
        try:
            client = _Emby.from_config(MediaServerHelper().get_config(item.server))
            if not client:
                raise _EmbyError()
            self._check_item(client, item, stopped, delayed=True)
        except _EmbyError as err:
            logger.warning(f"影视防重播延迟标记失败（{item.server}，条目 {item.item_id}）：{err}")
            return not err.transient
        except ValueError:
            logger.warning(f"影视防重播收到无效的 Emby 响应（{item.server}，条目 {item.item_id}）")
        return True

    def _run_due(self, stopped: StopEvent, due: float):
        with self._lock:
            if stopped.is_set() or due != self._next_due:
                return
            self._next_due = None
            self._timer = None
            if due <= time():
                item = min(self._pending, key=self._pending.__getitem__)
                try:
                    done = self._mark_due(item, stopped)
                    if stopped.is_set():
                        return
                    if done:
                        del self._pending[item]
                    else:
                        self._pending[item] = time() + 60
                    self._save_pending()
                except Exception:  # noqa: BLE001 独立计时线程必须在 SDK 或存储异常后恢复调度
                    logger.exception(f"影视防重播处理延迟标记出错，将重试（{item.server}，条目 {item.item_id}）")
                    self._pending[item] = time() + 60
            self._schedule_next()

    def _queue_item(self, item: _Item, delay: float):
        self._pending[item] = time() + delay
        try:
            self._save_pending()
        except Exception:
            del self._pending[item]
            raise
        self._schedule_next()

    def _check_item(self, client: _Emby, item: _Item, stopped: StopEvent, *, delayed: bool) -> bool:
        """在锁内复核已看状态并执行标记。返回 False 表示进度仍为未看。"""
        detail = client.untagged_item(item)
        if stopped.is_set() or detail is None:
            return True
        watched = detail.get("UserData")
        if not isinstance(watched, dict) or watched.get("Played") is not True:
            return False
        if self._delay and not delayed:
            self._queue_item(item, self._delay)
        else:
            client.add_tag(item)
            self._record_tag(item, detail, delayed)
        return True

    def _import_log_history(self):
        logfile = settings.LOG_PATH / "plugins" / f"{type(self).__name__.lower()}.log"
        history = read_legacy_history(logfile, self.HISTORY_LIMIT)
        for server in {record["server"] for record in history}:
            client = _Emby.from_config(MediaServerHelper().get_config(server))
            if not client:
                continue
            # 旧日志只有 ID，按服务器批量补全显示信息。离线时保留原始记录。
            rows = [record for record in history if record["server"] == server]
            try:
                users = client.request("Users")
                names = {
                    str(u["Id"]): u["Name"]
                    for u in users or [] if isinstance(u, dict) and u.get("Id") and u.get("Name")
                }
                for row in rows:
                    row["account"] = names.get(row["account"], row["account"])
            except (_EmbyError, ValueError):
                logger.warning(f"影视防重播无法为旧记录补全账号名（{server}）")
            try:
                ids = ",".join(dict.fromkeys(row["item_id"] for row in rows))
                result = client.request(f"Items?Ids={ids}")
                items = (result.get("Items") or []) if isinstance(result, dict) else []
                titles = {
                    (_identifier(media.get("Id")), media.get("Type")): _media_title(media)
                    for media in items if isinstance(media, dict)
                }
                for row in rows:
                    kind = "Movie" if row["type"] == "电影" else "Episode"
                    row["title"] = titles.get((row["item_id"], kind)) or row["title"]
            except (_EmbyError, ValueError):
                logger.warning(f"影视防重播无法为旧记录补全影视名称（{server}）")
        self.save_data("history", history)

    def _record_tag(self, item: _Item, detail: dict, delayed: bool):
        """仅在 Emby 已确认写入后追加记录；立即和延迟任务共用同一把锁。"""
        title = _media_title(detail)
        if not detail.get("SeriesName"):
            title = item.title or title
        record = {
            "time": int(time()),
            "server": item.server,
            "account": item.user_name or item.user,
            "item_id": item.item_id,
            "title": title or f"条目 {item.item_id}",
            "type": "电影" if item.item_type == "Movie" else "单集",
            "mode": "延迟标记" if delayed else "立即标记",
            "tag": _tag(item.user),
        }
        try:
            history = self.get_data("history") or []
            self.save_data("history", [record, *history[: self.HISTORY_LIMIT - 1]])
        except Exception:  # noqa: BLE001 Emby 已完成写入，记录存储故障不应触发再次打标
            logger.exception(f"影视防重播已打标，但保存打标记录失败（{item.server}，条目 {item.item_id}）")

    @eventmanager.register(EventType.WebhookMessage)
    def on_playback_stop(self, event: Event):
        """仅处理所选用户在对应 Emby 服务器停止播放电影或单集的事件。"""
        stopped = self._stopped
        info = getattr(event, "event_data", None)
        if not info or info.channel != "emby" or info.event != "playback.stop" or not info.server_name:
            return
        raw = info.json_object
        if not isinstance(raw, dict):
            return
        user, media = raw.get("User"), raw.get("Item")
        if not isinstance(user, dict) or not isinstance(media, dict) or media.get("Type") not in ("Movie", "Episode"):
            return
        uid, item_id = _identifier(user.get("Id")), _identifier(media.get("Id"))
        if not uid or not item_id:
            return
        item = _Item(
            info.server_name, uid, item_id, media["Type"], media.get("ServerId"),
            user_name=str(user.get("Name") or info.user_name or ""), title=_media_title(media),
        )
        with self._lock:
            if stopped.is_set() or item.target not in self._targets or item in self._pending or self._delay is None:
                return
        client = _Emby.from_config(MediaServerHelper().get_config(item.server))
        if not client:
            logger.warning(f"影视防重播找不到可用的 Emby 连接：{item.server}")
            return

        for attempt, delay in enumerate(self.RETRY_DELAYS):
            if stopped.wait(delay):
                return
            try:
                with self._lock:
                    if stopped.is_set() or item in self._pending:
                        return
                    if self._check_item(client, item, stopped, delayed=False):
                        return
            except _EmbyError as err:
                if not err.transient or attempt == len(self.RETRY_DELAYS) - 1:
                    logger.warning(f"影视防重播处理失败（{item.server}，条目 {item_id}）：{err}")
                    return
            except ValueError:
                logger.warning(f"影视防重播收到无效的 Emby 响应（{item.server}，条目 {item_id}）")
                return

    def get_form(self) -> tuple[list[dict], dict]:
        """按服务器列出已启用的用户，并展示需要在 Emby 屏蔽的准确标签。"""
        accounts = {}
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
                accounts[f"{name}|{uid}"] = (f"{name} / {user.get('Name') or uid}{role}", _tag(uid))
        options = [
            {"title": f"{label} · {tag}", "value": value}
            for value, (label, tag) in accounts.items()
        ]

        # Emby 暂时不可用时，仍可从已保存的选择还原专属标签。
        saved = (self.get_config() or {}).get("target") or []
        if not isinstance(saved, list):
            saved = [saved]
        for value in saved:
            if isinstance(value, str) and value not in accounts:
                server, _, uid = value.rpartition("|")
                if server and _identifier(uid):
                    accounts[value] = (f"{server} / {uid}", _tag(uid))
        tag_fields = [
            {
                "component": "VTextField",
                "props": {
                    "label": f"屏蔽标签 · {label}",
                    "model-value": tag,
                    "readonly": True,
                    "hide-details": True,
                    "v-show": f"Array.isArray(target) && target.includes({json.dumps(value, ensure_ascii=False)})",
                },
            }
            for value, (label, tag) in accounts.items()
        ]
        fields = [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用影视防重播"}},
            {
                "component": "VSelect",
                "props": {
                    "model": "target",
                    "label": "要限制的 Emby 用户（可多选）",
                    "items": options,
                    "multiple": True,
                    "chips": True,
                    "closable-chips": True,
                    "clearable": True,
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "title": "为所选用户配置 Emby 家长控制",
                    "v-show": "Array.isArray(target) && target.length > 0",
                },
                "text": "用管理员账号打开下方对应的 Emby 服务器，进入「控制台 → 用户 → 对应账号 → 家长控制」。"
                "在「标签限制模式」选择「屏蔽带有这些标签的项目」，添加该账号下方的完整标签并保存。"
                "每个账号分别设置。如果标签列表里还没有这个标签，可先在该用户已看完的一部电影或一集的「编辑元数据 → 标签」中添加它。",
            },
            *tag_fields,
            {
                "component": "VTextField",
                "props": {
                    "model": "delay_minutes",
                    "label": "延迟标记（分钟）",
                    "type": "number",
                    "min": 0,
                    "step": "any",
                    "hint": "从确认看完开始计时。0 表示立即标记，延迟期间可以重播。",
                    "persistent-hint": True,
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "title": "Emby 播放停止通知",
                },
                "text": "在 Emby 通知中启用播放停止 Webhook，选中要限制的电影库和剧集库，使用含 data 字段的表单，"
                "地址为 MoviePilot 后端 /api/v1/webhook/?token=API_TOKEN&source=媒体服务器名。",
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
        return [{"component": "VForm", "content": fields}], {"enabled": False, "target": [], "delay_minutes": 0}

    def get_api(self) -> list:
        """复用 MoviePilot 的 Webhook 路由。"""
        return []

    def get_page(self) -> list:
        """展示最近成功写入 Emby 的标签，最新记录在前。"""
        return history_page(self.get_data("history") or [], settings.TZ)
