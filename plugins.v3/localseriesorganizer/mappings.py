"""按剧、季及来源查询整理台账中的已提交文件映射。"""
import json
import re
import sqlite3
import stat
import sys
import unicodedata
from collections import Counter, OrderedDict
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from time import monotonic

from . import writer


_KINDS = {"media", "attachment", "standalone", "subtitle", "nfo", "shared", "art", "duplicate"}
_SUBTITLES = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".smi"}


def _integer(value, label, minimum):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        try:
            value = int(value)
        except ValueError:
            raise ValueError(f"{label}超出范围") from None
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label}必须是大于等于 {minimum} 的整数")
    return value


def _fold(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _text(value):
    return value if isinstance(value, str) else ""


class SnapshotBusy(ValueError):
    """SQLite 无法在限定时间内取得读取整理清单所需的锁。"""


def _database_identity(path):
    """区分尚未建库与已有普通数据库文件，避免在原路径换库后展示旧记录。"""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("无法读取整理清单，请核对数据库权限与状态") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("整理清单路径不是数据库文件")
    return st.st_dev, st.st_ino


def _read_snapshot(path, scope, timeout=0.35):
    """只读事务同时读取对象和运行标记，解析与分页在释放读锁后进行。

    连接不会建库或恢复台账。若数据库另行启用 WAL，其旁文件由 SQLite 管理。
    """
    if _database_identity(path) is None:
        return [], False
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=timeout)) as conn:
            conn.execute("BEGIN")
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('series_objects','series_changes','series_work')")}
            rows = (conn.execute("SELECT kind,name,data FROM series_objects WHERE scope=? AND kind IN ('pin','file','duplicate')",
                                 (scope,)).fetchall() if "series_objects" in tables else [])
            pending = ("series_changes" in tables and conn.execute(
                "SELECT 1 FROM series_changes WHERE scope=? AND state='pending' LIMIT 1", (scope,)).fetchone())
            transient = ("series_work" in tables and conn.execute(
                "SELECT 1 FROM series_work WHERE scope=? AND transient=1 LIMIT 1", (scope,)).fetchone())
            return rows, bool(pending or transient)
    except sqlite3.Error as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise SnapshotBusy("整理清单正忙，请稍后重试") from exc
        raise ValueError("无法读取整理清单，请核对数据库权限与状态") from exc


def _snapshot_time():
    """记录最近一次成功读取完成的 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _display_snapshot(path, scope, cached):
    """读取前后核对库身份。换库时再读一次，总等待时间仍受冷读时限约束。"""
    deadline = monotonic() + 1.5
    for _ in range(2):
        identity = _database_identity(path)
        if cached is not None and cached[2] not in (None, identity):
            cached = None
        timeout = min(0.05 if cached is not None else 1.5, max(0, deadline - monotonic()))
        try:
            rows, pending = _read_snapshot(path, scope, timeout=timeout)
        except SnapshotBusy:
            if _database_identity(path) != identity:
                cached = None
                continue
            if cached is None:
                raise
            # 建库前确认过的空快照可用于首次建库期间，其余快照只属于原 inode。
            return cached[0], cached[2], True
        if _database_identity(path) == identity and (identity is not None or not (rows or pending)):
            return (tuple(rows), pending, _snapshot_time()), identity, False
        cached = None
    raise ValueError("读取期间整理清单已替换，请重新查询")


class SnapshotCache:
    """仅映射界面使用的已提交台账快照；并发同库同任务的请求共享一次实时读取。"""

    def __init__(self, max_entries=4, max_bytes=128 * 1024 * 1024):
        """
        :param max_entries: 可同时保留的任务快照数量。
        :param max_bytes: 可保留的原始行、字段及容器的内存估算上限。
        """
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._lock = Lock()
        self._entries = OrderedDict()
        self._bytes = 0
        self._reading = {}

    def _forget(self, key):
        """持锁时释放指定快照及其内存计数。"""
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= entry[1]

    def _refresh(self, key, cached):
        """仅 SQLite 忙锁回退，其他读取错误会清除该任务以前的缓存并原样上报。"""
        path, scope = key
        try:
            snapshot, identity, stale = _display_snapshot(path, scope, cached)
        except (OSError, ValueError):
            with self._lock:
                self._forget(key)
            raise
        if stale:
            return (*snapshot, True)
        rows, _, at = snapshot
        size = (sys.getsizeof(snapshot) + sys.getsizeof(at) + sys.getsizeof(rows)
                + sum(sys.getsizeof(row) + sum(sys.getsizeof(field) for field in row) for row in rows))
        with self._lock:
            self._forget(key)
            if self._max_entries > 0 and size <= self._max_bytes:
                self._entries[key] = snapshot, size, identity
                self._bytes += size
                while len(self._entries) > self._max_entries or self._bytes > self._max_bytes:
                    self._forget(next(iter(self._entries)))
        return (*snapshot, False)

    def read(self, db, scope):
        """返回记录、事务标记、读取时间和过期标记；数据库 I/O 不占用缓存互斥锁。"""
        key = Path(db).absolute(), scope
        with self._lock:
            active = self._reading.get(key)
            if active is None:
                self._reading[key] = future = Future()
                cached = self._entries.get(key)
                if cached is not None:
                    self._entries.move_to_end(key)
        if active is not None:
            return active.result()
        try:
            result = self._refresh(key, cached)
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._reading.pop(key)

    def seed(self, db, task):
        """运行前尝试记录当前已提交快照；读取失败时返回 False，整理作业可继续。"""
        try:
            _, _, _, stale = self.read(db, writer._scope(task, writer._absolute(task["target"])))
            return not stale
        except Exception:
            # 预热是可选的读取优化，映射查询本身仍向调用方报告原错误。
            return False


def _source(kind, data, pin, dest, owner_rel):
    """仅把台账明确保存的来源标为直接来源；历史字幕的文件名推算单独标识。"""
    registered = _text(data.get("rel"))
    if registered and kind in ("attachment", "standalone", "subtitle"):
        return registered, "exact"
    if kind == "media" and owner_rel and pin.get("dest") == str(dest):
        return owner_rel, "exact"
    if kind == "subtitle" and owner_rel and pin.get("dest"):
        media = Path(pin["dest"])
        if (dest.parent == media.parent and dest.name.startswith(media.stem + ".")
                and dest.suffix.lower() in _SUBTITLES):
            source = Path(owner_rel)
            return str(source.with_name(source.stem + dest.name[len(media.stem):])), "inferred"
    return "", "related" if owner_rel else "none"


def _target_season(dest, directories):
    """从已登记的集目录、季海报或标准季目录辨认资源归属。"""
    if len(dest.parts) == 2:
        match = re.fullmatch(r"season([0-9]+)-(?:poster|fanart)\.jpg", dest.name, flags=re.I)
        return int(match[1]) if match else None
    if dest.parent in directories:
        return directories[dest.parent]
    if len(dest.parts) >= 3:
        match = re.fullmatch(r"(?:season\s*|s)([0-9]+)", dest.parts[1], flags=re.I)
        if match:
            return int(match[1])
    return None


def _duplicate_mapping(data, pins, media):
    """投影重复关系；保留文件移动后用新路径，清单不再一致时只保留历史信息。"""
    uid = data.get("canonical_uid")
    pin = pins.get(uid, {})
    identity = data.get("canonical_sig")
    dest = _text(pin.get("dest"))
    file = media.get(dest, {})
    fields = ("dev", "ino", "size", "mtime_ns")
    valid = bool(uid and dest and isinstance(identity, dict)
                 and all(k in identity and identity[k] == pin.get(k) for k in fields)
                 and file.get("owner") == uid)
    return dict(
        kind="duplicate", show=_text((pin if valid else data).get("show")),
        season=(pin if valid else data).get("season"), episode=(pin if valid else data).get("episode"),
        title=_text(pin.get("title")) if valid else Path(_text(data.get("rel"))).name,
        source_rel=_text(data.get("rel")), dest=dest if valid else "",
        owner_rel=_text(pin.get("rel")) if valid else _text(data.get("canonical_rel")),
        source_kind="exact", source_root=_text(data.get("source_root")),
        owner_root=_text(pin.get("source_root")) if valid else _text(data.get("source_root")),
        action="重复忽略", run=_text(data.get("run")), duplicate_valid=valid,
        duplicate_reason="" if valid else "保留文件的当前已提交映射缺失或身份已变化，等待重新核对",
        duplicate_sha256=_text(data.get("sha256")), canonical_dest=_text(data.get("canonical_dest")))


def query_mappings(db: Path, task: dict, *, show=None, season=None, kind=None,
                   query="", page=1, page_size=50, facet_kind=None, cache=None) -> dict:
    """查询当前任务台账，筛选和分页以文件记录为单位。

    :param cache: 本引擎的映射页快照缓存，供 SQLite 锁冲突时查询。
    :param facet_kind: 可选剧季统计文件类型；图片选择使用 media，仅统计有对应分集的已登记视频。
    """
    source_root = str(writer._absolute(task["source"]))
    target = writer._absolute(task["target"])
    page = _integer(page, "页码", 1)
    page_size = _integer(page_size, "每页数量", 1)
    if page_size > 100:
        raise ValueError("每页最多查询 100 条映射")
    season = None if season in (None, "") else _integer(season, "季号", 0)
    if show is not None and not isinstance(show, str):
        raise ValueError("剧名必须是文本")
    if kind is not None and (not isinstance(kind, str) or kind and kind not in _KINDS):
        raise ValueError("未知的文件类型")
    if facet_kind is not None and (not isinstance(facet_kind, str) or facet_kind not in _KINDS):
        raise ValueError("未知的剧季统计文件类型")
    if not isinstance(query, str):
        raise ValueError("搜索关键词必须是文本")
    needle = _fold(query.strip())
    scope = writer._scope(task, target)
    if cache is None:
        records, pending = _read_snapshot(Path(db), scope, timeout=1.5)
        snapshot_at, stale = _snapshot_time(), False
    else:
        records, pending, snapshot_at, stale = cache.read(db, scope)
    pins, files, duplicates = {}, [], []
    folders, directories, names = {}, {}, {}
    for obj, name, raw in records:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("整理清单包含无法解析的对象记录") from exc
        if not isinstance(data, dict):
            raise ValueError("整理清单包含无效的对象记录")
        if obj == "file":
            files.append((name, data))
            continue
        if obj == "duplicate":
            duplicates.append(data)
            continue
        pins[name] = data
        path = Path(data.get("dest") or "")
        if len(path.parts) >= 2:
            folder = path.parts[0]
            series = _text(data.get("show")) or folder
            folders[folder] = series
            number = data.get("season")
            if type(number) is int:
                directories[path.parent] = number
                if data.get("season_name"):
                    names[series, number] = data["season_name"]

    shows, seasons, season_names = Counter(), Counter(), {}
    rows = []
    for name, data in files:
        dest = Path(name)
        folder = dest.parts[0] if len(dest.parts) >= 2 else ""
        pin = pins.get(data.get("owner"), {})
        owner_rel = _text(pin.get("rel"))
        category = _text(data.get("kind")) or "unknown"
        series = folders.get(folder, folder)
        belongs = bool(pin.get("dest")) and Path(pin["dest"]).parent == dest.parent
        number = pin.get("season") if belongs else _target_season(dest, directories)
        episode = pin.get("episode") if belongs else None
        title = _text(pin.get("title")) if belongs else ""
        if category == "standalone":
            series = _text(data.get("show")) or series
            number = data.get("season")
            episode = None
            title = dest.name
        elif belongs:
            series = _text(pin.get("show")) or series
        season_name = names.get((series, number), "")
        if not title:
            title = season_name or series
        # 文件映射默认统计全部资产；图片管理只列有分集清单的视频，避免纯资料剧季和孤立记录。
        in_facets = not facet_kind or (category == facet_kind and (
            facet_kind != "media" or pin.get("dest") == name
        ))
        if in_facets:
            shows[series] += 1
        if show and series != show:
            continue
        if in_facets and number is not None:
            seasons[number] += 1
            season_names.setdefault(number, set()).add(season_name)
        if (season is not None and season != number) or (kind and category != kind):
            continue
        source_rel, source_kind = _source(category, data, pin, dest, owner_rel)
        owner_root = _text(pin.get("source_root")) if owner_rel else ""
        recorded_root = ""
        if source_rel:
            if category == "media" or source_kind == "inferred":
                recorded_root = owner_root
            else:
                recorded_root = _text(data.get("source_root"))
        if needle:
            fields = [str(target / dest), title]
            if source_rel:
                fields.append(str(Path(recorded_root or source_root) / source_rel))
            if owner_rel:
                fields.append(str(Path(owner_root or source_root) / owner_rel))
            if not any(needle in _fold(field) for field in fields):
                continue
        action = _text(data.get("action")) or (_text(pin.get("action")) if category == "media" and belongs else "")
        rows.append(dict(kind=category, show=series, season=number, episode=episode, title=title,
                         source_rel=source_rel, dest=name, owner_rel=owner_rel, source_kind=source_kind,
                         source_root=recorded_root, owner_root=owner_root, action=action, run=_text(data.get("run"))))
    # 重复副本没有自己的目标文件。按当前已提交保留文件映射投影，保留登记时路径供追溯。
    media = {name: data for name, data in files if data.get("kind") == "media"}
    for data in duplicates:
        row = _duplicate_mapping(data, pins, media)
        series, number = row["show"], row["season"]
        in_facets = facet_kind in (None, "duplicate")
        if in_facets:
            shows[series] += 1
        if show and series != show:
            continue
        if in_facets and number is not None:
            seasons[number] += 1
            season_names.setdefault(number, set()).add(names.get((series, number), ""))
        if (season is not None and season != number) or (kind and kind != "duplicate"):
            continue
        fields = [row["title"], row["duplicate_sha256"]]
        for root, rel in ((row["source_root"] or source_root, row["source_rel"]),
                          (row["owner_root"] or source_root, row["owner_rel"]),
                          (target, row["dest"]), (target, row["canonical_dest"])):
            if rel:
                fields.append(str(Path(root) / rel))
        if not needle or any(needle in _fold(field) for field in fields):
            rows.append(row)
    rows.sort(key=lambda r: (_fold(r["show"]), r["show"], -1 if r["season"] is None else r["season"],
                             -1 if r["episode"] is None else r["episode"], _fold(r["dest"]), r["dest"]))
    start = (page - 1) * page_size
    return dict(rows=rows[start:start + page_size], total=len(rows), page=page, page_size=page_size,
                shows=[dict(show=name, count=shows[name]) for name in sorted(shows, key=lambda n: (_fold(n), n))],
                seasons=[dict(season=n, season_name=next(iter(season_names[n])) if len(season_names[n]) == 1 else "",
                              count=seasons[n]) for n in sorted(seasons)],
                pending=pending, snapshot_at=snapshot_at, stale=stale, source_root=source_root, target_root=str(target))
