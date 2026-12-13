"""按用户的观看进度或已看状态累计完成次数，为电影或单集添加专属标签。"""

import json
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from threading import Event as StopEvent
from threading import RLock, Timer
from time import time
from typing import Annotated
from uuid import uuid4

from app.api.deps import get_current_active_superuser
from app.plugins import _PluginBase
from app.schemas.types import EventType, MessageType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.network import RequestUtils, UrlUtils
from app.sdk.services import MediaServerHelper
from fastapi import Body, Depends, HTTPException
from pydantic import Field

from .completion import playback_evidence
from .form import configuration_form, emby_web_app
from .history import history_rows, read_legacy_history
from .rules import CompletionRule
from .rules import emby_identifier as _identifier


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
    require_watched: bool = field(default=True, compare=False)
    play_keys: tuple[str, ...] = field(default=(), compare=False)
    rule: tuple = field(default=(), compare=False)

    @property
    def count_key(self) -> str:
        return f"{self.target}|{self.item_id}"

    @property
    def target(self) -> str:
        return f"{self.server}|{self.user}"

    def matches(self, detail) -> bool:
        return (
            isinstance(detail, dict) and detail.get("Type") == self.item_type
            and _identifier(detail.get("Id")) == self.item_id
            and (not self.server_id or detail.get("ServerId") == self.server_id)
        )

    def tag_pair(self, detail: dict) -> dict | None:
        name = _tag(self.user)
        for tag in detail.get("TagItems") or []:
            if isinstance(tag, dict) and tag.get("Name") == name:
                return {"Name": name, "Id": str(tag["Id"])} if tag.get("Id") else {"Name": name}
        return {"Name": name} if name in (detail.get("Tags") or []) else None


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
        """向配置好的服务器读取 JSON 或提交 Emby 写入请求。"""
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

    def untagged_item(self, item: _Item, libraries: tuple[str, ...]) -> dict | None:
        """返回身份匹配且尚未添加用户专属标签的 Emby 条目。"""
        try:
            detail = self.request(f"Users/{item.user}/Items/{item.item_id}")
        except _EmbyError as err:
            if err.status == 404:
                return None
            raise
        if not item.matches(detail) or item.tag_pair(detail):
            return None
        if libraries and not self._in_libraries(item, libraries):
            return None
        return detail

    def _in_libraries(self, item: _Item, libraries: tuple[str, ...]) -> bool:
        """按用户递归查询虚拟媒体库，使用实际单集 ID，而非整剧或季 ID。"""
        for library in libraries:
            try:
                result = self.request(
                    f"Users/{item.user}/Items?ParentId={library}&Recursive=true&Ids={item.item_id}"
                    "&EnableImages=false&EnableUserData=false"
                )
            except _EmbyError as err:
                if err.status == 404:
                    continue
                raise
            items = result.get("Items") if isinstance(result, dict) else None
            if items == []:
                continue
            if not isinstance(items, list) or len(items) != 1 or not item.matches(items[0]):
                raise ValueError("媒体库条目查询返回无效结果")
            return True
        return False

    def add_tag(self, item: _Item):
        tag = _tag(item.user)
        self.request(f"Items/{item.item_id}/Tags/Add", {"Tags": [{"Name": tag}]})
        logger.info(f"影视防重播已添加 {tag}（{item.server}，{item.item_type} {item.item_id}）")

    def allow_replay(self, item: _Item):
        """通过服务器视图定位被屏蔽的条目，再用目标用户的视图核实解锁。"""
        user = self.request(f"Users/{item.user}")
        result = self.request(f"Items?Ids={item.item_id}&Fields=Tags")
        items = result.get("Items") if isinstance(result, dict) else None
        detail = items[0] if isinstance(items, list) and len(items) == 1 else None
        if (
            not isinstance(user, dict) or _identifier(user.get("Id")) != item.user
            or not item.matches(detail)
            or (user.get("ServerId") and user["ServerId"] != detail.get("ServerId"))
        ):
            raise HTTPException(409, "Emby 账号或影视条目与记录不匹配，记录已保留。")

        pair = item.tag_pair(detail)
        removed = False
        try:
            if pair:
                self.request(f"Items/{item.item_id}/Tags/Delete", {"Tags": [pair]})
                removed = True
            if self._replay_played(item):
                self.request(f"Users/{item.user}/PlayedItems/{item.item_id}/Delete", {})
                if self._replay_played(item):
                    raise HTTPException(502, "Emby 仍将此条目标为已看，记录已保留。")
        except (_EmbyError, ValueError, HTTPException) as failure:
            # 连接中断时 Emby 可能已执行删除；只恢复操作开始时确实存在的标签。
            uncertain = isinstance(failure, _EmbyError) and failure.transient
            if pair and (removed or uncertain):
                try:
                    self.request(f"Items/{item.item_id}/Tags/Add", {"Tags": [{"Name": pair["Name"]}]})
                except _EmbyError as err:
                    raise HTTPException(502, "解锁未完成，恢复原标签也失败了。请检查 Emby 连接后重试。") from err
            raise

    def _replay_played(self, item: _Item) -> bool:
        detail = self.request(f"Users/{item.user}/Items/{item.item_id}?Fields=Tags")
        if not item.matches(detail) or item.tag_pair(detail):
            raise HTTPException(409, "Emby 尚未确认移除该账号的屏蔽标签，记录已保留。")
        user_data = detail.get("UserData")
        if not isinstance(user_data, dict) or type(user_data.get("Played")) is not bool:
            raise HTTPException(502, "无法核实该账号的已看状态，记录已保留。")
        return user_data["Played"]

    @classmethod
    def from_config(cls, config):
        """忽略已禁用、非 Emby 和凭据不完整的连接。"""
        values = config.config if config and config.type == "emby" else None
        if values and values.get("host") and values.get("apikey"):
            return cls(values)
        return None


class EmbyWatchOnce(_PluginBase):
    """监听播放停止事件，确认用户看完后由 Emby 家长控制限制重播。"""

    plugin_name = "Emby 禁止复读"
    plugin_desc = "看过的电影和剧集，别再翻来覆去看了。"
    plugin_icon = "https://raw.githubusercontent.com/htian89/MoviePilot-Plugins/main/icons/embywatchonce.png"
    plugin_version = "1.6.0"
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
        self._rules: dict[str, CompletionRule] = {}
        self._stopped = StopEvent()
        self._counts: dict[str, dict] = {}
        self._unlocked: dict[str, list[str]] = {}
        self._notify = False
        self._pending: dict[_Item, float] = {}
        self._timer: Timer | None = None
        self._next_due: float | None = None

    def init_plugin(self, config: dict | None = None):
        """迁移单选配置，恢复仍适用于当前用户的延迟标记。"""
        config = config or {}
        with self._lock:
            self.stop_service()
            persist_config = "watchonce_form" in config
            if persist_config:
                config = {key: value for key, value in config.items() if key != "watchonce_form"}
            targets = config.get("target", [])
            if isinstance(targets, str):
                targets = [targets] if targets else []
            valid_targets = {}
            for value in targets if isinstance(targets, list) else []:
                if isinstance(value, str):
                    server, _, user = value.rpartition("|")
                    if server and _identifier(user):
                        valid_targets[value] = server
            servers = config.get("servers", list(dict.fromkeys(valid_targets.values())))
            if "target" in config and ("servers" not in config or targets != config["target"]):
                config = {**config, "target": targets, "servers": servers}
                persist_config = True
            if persist_config:
                self.update_config(config)
            if config.get("enabled") is True and isinstance(servers, list):
                for target, server in valid_targets.items():
                    if server in servers:
                        try:
                            self._rules[target] = CompletionRule.from_config(config, target)
                        except (TypeError, ValueError, OverflowError):
                            logger.warning(f"影视防重播账号 {target} 的播放规则无效，请检查完成条件、次数、延迟和媒体库")
            self._notify = config.get("notify") is True

            self._unlocked = self.get_data("unlocked_plays") or {}
            counts = self.get_data("completions") or {}
            self._counts = {
                key: state for key, state in counts.items()
                if (rule := self._rules.get(key.rpartition("|")[0])) and state.get("rule") == rule.signature
            }
            if len(self._counts) != len(counts):
                self.save_data("completions", self._counts)
            self._stopped = StopEvent()
            history = self.get_data("history")
            if history is None:
                self._import_log_history()
            elif any(not row.get("record_id") for row in history):
                for row in history:
                    if not row.get("record_id"):
                        row["record_id"] = uuid4().hex
                self.save_data("history", history)

            self._restore_pending(config, counts)
            self._schedule_next()

    def get_state(self) -> bool:
        """返回当前配置是否在监听事件。"""
        return bool(self._rules)

    def stop_service(self):
        """停止本次配置的计时器和事件处理，保留持久化任务供重启恢复。"""
        with self._lock:
            self._stopped.set()
            self._rules.clear()
            if self._timer:
                self._timer.cancel()
            self._timer = None
            self._next_due = None

    def _save_pending(self):
        self.save_data("pending", [{**asdict(item), "due": due} for item, due in self._pending.items()])

    def _restore_pending(self, config: dict, counts: dict):
        records = self.get_data("pending") or []
        self._pending = {}
        for row in records:
            item = _Item(
                row["server"], row["user"], row["item_id"], row["item_type"], row["server_id"],
                row.get("user_name", ""), row.get("title", ""), row.get("require_watched", True),
                tuple(row.get("play_keys", ())), tuple(row.get("rule", ())),
            )
            rule = self._rules.get(item.target)
            if not rule:
                continue
            if not item.rule:
                # 旧版多场任务可从计数恢复签名。单场已看在到期时仍会核实，等价于 100%。
                signature = counts.get(item.count_key, {}).get("rule")
                if not signature and item.require_watched:
                    signature = [rule.mode, rule.percent]
                if not signature:
                    # 旧版进度任务仅保存了达标结果，原有的全局设置是其阈值来源。
                    try:
                        legacy = CompletionRule.from_config(config)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if legacy.mode != "progress":
                        continue
                    signature = legacy.signature
                item = replace(item, rule=tuple(signature))
            if item.rule[:2] != (rule.mode, rule.percent):
                continue
            if max(1, len(item.play_keys)) >= rule.required:
                self._pending[item] = row["due"]
            elif item.play_keys and list(item.rule) == rule.signature and item.count_key not in self._counts:
                # 次数调高时把已排队的单场证据还给计数器，重复通知仍只能算一次。
                self._set_count(item, {"rule": rule.signature, "keys": list(item.play_keys),
                                       "watched": True, "above": True})
        if len(self._pending) != len(records) or any(not row.get("rule") for row in records):
            self._save_pending()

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
            self._check_item(client, item, stopped)
        except _EmbyError as err:
            logger.warning(f"影视防重播延迟标记失败（{item.server}，条目 {item.item_id}）：{err}")
            return not err.transient
        except ValueError:
            logger.warning(f"影视防重播收到无效的 Emby 响应（{item.server}，条目 {item.item_id}）")
            return False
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

    def _set_count(self, item: _Item, state: dict | None):
        key = item.count_key
        if self._counts.get(key) == (state or None):
            return
        counts = self._counts.copy()
        if state:
            counts[key] = state
        else:
            counts.pop(key, None)
        self.save_data("completions", counts)
        self._counts = counts

    def _check_item(self, client: _Emby, item: _Item, stopped: StopEvent, *, raw: dict | None = None) -> bool:
        """在锁内按当前事件计数，或执行已满足条件并到期的任务。"""
        rule = self._rules[item.target]
        detail = client.untagged_item(item, rule.libraries)
        if stopped.is_set():
            return True
        if detail is None:
            if raw is None:
                self._set_count(item, None)
            return True
        evidence = playback_evidence(raw or {}, detail)
        if raw is None:
            if item.require_watched and not evidence.watched:
                self._set_count(item, None)
                return True
        else:
            key = evidence.play_key
            if not key:
                payload = json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
                key = "payload:" + sha256(payload).hexdigest()
            # 无场次信息的老客户端可能发出完全相同的短报文。解锁时已核实未看，
            # 因此当前账号重新成为已看也能证明新一轮观看。
            if key in self._unlocked.get(item.count_key, []) and (evidence.play_key or not evidence.watched):
                return True
            keys = [key]
            if rule.required > 1 or item.count_key in self._counts:
                state = rule.advance(self._counts.get(item.count_key, {}), evidence, key)
                self._set_count(item, state)
                keys = state.get("keys", [])
            if not rule.qualifies(evidence):
                return False
            if len(keys) < rule.required:
                return True
            item = replace(item, play_keys=tuple(keys))
            if rule.delay:
                # 若本场停播进度本身已达标，Emby 清空续播点后仍应执行这个任务。
                require_watched = rule.mode == "watched" or (
                    evidence.watched and (evidence.event_percent is None or evidence.event_percent < rule.percent
                                          or raw.get("Event") == "item.markplayed")
                )
                self._queue_item(replace(item, require_watched=require_watched, rule=tuple(rule.signature)), rule.delay)
                return True
        client.add_tag(item)
        self._record_tag(item, detail, delayed=raw is None)
        self._set_count(item, None)
        return True

    def _send_notification(self, action: str, record: dict):
        if self._notify:
            try:
                self.post_message(mtype=MessageType.Plugin, title=f"{self.plugin_name} · {action}",
                                  text=f"{record['server']} / {record['account']} · {record['title']}")
            except Exception:  # noqa: BLE001 Emby 操作已完成，通知通道失败不能重复执行
                logger.exception("影视防重播发送消息通知失败")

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
        for row in history:
            row["record_id"] = uuid4().hex
        self.save_data("history", history)

    def _record_tag(self, item: _Item, detail: dict, delayed: bool):
        """仅在 Emby 已确认写入后追加记录；立即和延迟任务共用同一把锁。"""
        title = _media_title(detail)
        if not detail.get("SeriesName"):
            title = item.title or title
        record = {
            "record_id": uuid4().hex,
            "server_id": detail.get("ServerId") or item.server_id,
            "time": int(time()),
            "server": item.server,
            "account": item.user_name or item.user,
            "item_id": item.item_id,
            "title": title or f"条目 {item.item_id}",
            "type": "电影" if item.item_type == "Movie" else "单集",
            "mode": "延迟标记" if delayed else "立即标记",
            "tag": _tag(item.user),
            "play_keys": list(item.play_keys),
        }
        try:
            history = self.get_data("history") or []
            self.save_data("history", [record, *history[: self.HISTORY_LIMIT - 1]])
        except Exception:  # noqa: BLE001 Emby 已完成写入，记录存储故障不应触发再次打标
            logger.exception(f"影视防重播已打标，但保存打标记录失败（{item.server}，条目 {item.item_id}）")

        self._send_notification("已屏蔽重播", record)

    @eventmanager.register(EventType.WebhookMessage)
    def on_playback_stop(self, event: Event):
        """处理所选用户的电影或单集停播和手动标记已看通知。"""
        stopped = self._stopped
        info = getattr(event, "event_data", None)
        if not info or info.channel != "emby" or info.event not in ("playback.stop", "item.markplayed") or not info.server_name:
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
            if stopped.is_set() or item.target not in self._rules or item in self._pending:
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
                    if self._check_item(client, item, stopped, raw=raw):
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
        server_pages = {}
        accounts = {}
        available_clients = {}
        unavailable = []
        for name, cfg in MediaServerHelper().get_configs().items():
            if cfg.type != "emby":
                continue
            server_pages[name] = emby_web_app(cfg.config or {})
            client = _Emby.from_config(cfg)
            try:
                users = client.request("Users") if client else None
            except (_EmbyError, ValueError):
                users = None
            if not isinstance(users, list):
                unavailable.append(name)
                continue
            available_clients[name] = client
            for user in users:
                if not isinstance(user, dict):
                    continue
                uid = _identifier(user.get("Id"))
                policy = user.get("Policy") or {}
                if uid and isinstance(policy, dict) and not policy.get("IsDisabled"):
                    value = f"{name}|{uid}"
                    accounts[value] = {
                        "title": f"{name} / {user.get('Name') or uid}", "value": value, "server": name,
                        "serverId": _identifier(user.get("ServerId")),
                    }

        libraries = dict.fromkeys(server_pages)
        for name, client in available_clients.items():
            try:
                result = client.request("Library/VirtualFolders/Query")
            except (_EmbyError, ValueError):
                continue
            folders = result.get("Items") if isinstance(result, dict) else None
            if isinstance(folders, list):
                libraries[name] = [
                    {"title": str(folder.get("Name") or library_id), "value": library_id}
                    for folder in folders if isinstance(folder, dict)
                    if (library_id := _identifier(folder.get("ItemId") or folder.get("Id")))
                ]

        config = self.get_config() or {}
        saved = config.get("target", [])
        if not isinstance(saved, list):
            saved = [saved] if isinstance(saved, str) else []
        legacy_servers = []
        for value in saved:
            if not isinstance(value, str):
                continue
            server, _, uid = value.rpartition("|")
            if not server or not _identifier(uid):
                continue
            if server not in legacy_servers:
                legacy_servers.append(server)
            if value not in accounts:
                # 已选但无法取得名称的账号仍可查看或移除，移除后不能再次选中。
                accounts[value] = {"title": f"{server} / {uid}", "value": value, "server": server, "savedOnly": True}

        conf, defaults = configuration_form(
            server_pages, accounts, unavailable, legacy_servers if "servers" not in config else [], _tag, libraries=libraries,
        )
        # Vue 配置弹框收到 initialConfig；只读表单定义随 model 传入，保存时由前端剔除。
        return conf, {**defaults, "watchonce_form": conf}

    def replay(self, record_id: str) -> dict:
        """只从服务器保存的记录获取账号和条目，重复请求不会解锁新的打标记录。"""
        with self._lock:
            history = self.get_data("history") or []
            record = next((row for row in history if row.get("record_id") == record_id), None)
            if record is None:
                return {"success": True, "message": "该记录已不存在。", "data": None}
            tag = record.get("tag") or ""
            user = _identifier(tag.removeprefix("MP-WatchOnce-"))
            item_id = _identifier(record.get("item_id"))
            kind = {"电影": "Movie", "单集": "Episode"}.get(record.get("type"))
            if not user or tag != _tag(user) or not item_id or not kind or not record.get("server"):
                raise HTTPException(409, "记录中的账号或条目信息不完整，无法解锁。")
            item = _Item(record["server"], user, item_id, kind, record.get("server_id"))
            client = _Emby.from_config(MediaServerHelper().get_config(item.server))
            if not client:
                raise HTTPException(409, "记录对应的 Emby 服务器未启用或连接配置不完整。")
            try:
                client.allow_replay(item)
            except _EmbyError as err:
                raise HTTPException(502, f"Emby 未能完成解锁（{err}），记录已保留，可重试。") from err
            except ValueError as err:
                raise HTTPException(502, "Emby 返回了无效的数据，记录已保留，可重试。") from err

            # 与打标共用锁，计时器无法在 Emby 解锁和队列持久化之间重新打标。
            if item in self._pending:
                due = self._pending.pop(item)
                try:
                    self._save_pending()
                except Exception:
                    self._pending[item] = due
                    raise
                self._schedule_next()
            # 即使在解锁后重投旧停播报文，也不能把上轮观看算作新的完成。
            keys = record.get("play_keys")
            if keys:
                past = self._unlocked.get(item.count_key, [])
                unlocked = {**self._unlocked, item.count_key: list(dict.fromkeys([*past, *keys]))}
                self.save_data("unlocked_plays", unlocked)
                self._unlocked = unlocked
            self._set_count(item, None)
            self.save_data("history", [row for row in history if row.get("record_id") != record_id])
            self._send_notification("已恢复播放", record)
            return {"success": True, "message": "记录已删除，该账号可以重新播放。", "data": None}

    def history_records(self) -> dict:
        with self._lock:
            records = self.get_data("history") or []
            return {"success": True, "data": history_rows(records, settings.TZ)}

    def replay_batch(self, record_ids: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]],
        Body(embed=True, min_length=1, max_length=HISTORY_LIMIT),
    ]) -> dict:
        """只接受已选记录 ID，逐条执行与单条解锁相同的校验和持久化。"""
        succeeded, failed = [], []
        for record_id in dict.fromkeys(record_ids):
            try:
                self.replay(record_id)
            except HTTPException as err:
                failed.append({"record_id": record_id, "message": str(err.detail)})
            except Exception:  # noqa: BLE001 单条存储异常不应中断其他记录或误报已解锁
                logger.exception(f"影视防重播批量恢复时无法确认记录 {record_id} 的结果")
                failed.append({"record_id": record_id, "message": "恢复结果暂未确认，请刷新记录后重试。"})
            else:
                succeeded.append(record_id)
        return {"success": True, "data": {"succeeded": succeeded, "failed": failed}}

    def get_api(self) -> list:
        auth = {"auth": "bear", "dependencies": [Depends(get_current_active_superuser)]}
        return [
            {**auth, "path": "/history/records", "methods": ["GET"], "endpoint": self.history_records,
             "summary": "读取最近的打标记录"},
            {**auth, "path": "/history/replay-batch", "methods": ["POST"], "endpoint": self.replay_batch,
             "summary": "删除选中的打标记录并逐条恢复播放"},
            {**auth, "path": "/history/{record_id}/replay", "methods": ["POST"], "endpoint": self.replay,
             "summary": "删除指定打标记录并允许该账号重播"},
        ]

    @staticmethod
    def get_render_mode():
        return "vue", "dist/assets"

    def get_page(self) -> list:
        return []
