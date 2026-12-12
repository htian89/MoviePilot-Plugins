"""从已提交清单安全只读查看剧、季或分集图片，不参与发布及恢复。"""
import fcntl
import json
import os
from pathlib import Path

from . import artwork, mappings, writer


def index_records(records):
    pins, files = {}, {}
    for category, name, raw in records:
        item = json.loads(raw)
        if not isinstance(item, dict):
            raise ValueError("整理清单存在无效记录")
        if category == "pin":
            pins[name] = item
        elif category == "file":
            files[name] = item
    return pins, files


def _target(records, args, indexed=None):
    """仅使用有实际媒体文件登记的分集，计算唯一的图片目标及其所有者。"""
    show = args.get("show")
    if not isinstance(show, str) or not show.strip():
        raise ValueError("请选择已整理的剧、季或集")
    season = args.get("season")
    episode = args.get("episode")
    image_kind = args.get("image_kind")
    if image_kind not in (None, "fanart"):
        raise ValueError("不支持的图片查看类型")
    if image_kind == "fanart" and ("season" in args or "episode" in args):
        raise ValueError("横版背景属于整剧，请勿同时指定季或集")
    if season is not None:
        season = mappings._integer(season, "季号", 0)
    if episode is not None:
        if season is None:
            raise ValueError("查看分集图片须指定季号")
        episode = mappings._integer(episode, "集号", 1)
    pins, files = indexed if indexed is not None else index_records(records)
    kind = image_kind or ("episode" if episode is not None else "season" if season is not None else "poster")
    candidates = set()
    for uid, pin in pins.items():
        if (pin.get("show") != show or (season is not None and pin.get("season") != season)
                or (episode is not None and pin.get("episode") != episode)):
            continue
        dest = pin.get("dest")
        media = files.get(dest, {})
        if media.get("kind") != "media" or media.get("owner") != uid:
            continue
        if len(writer._relative(dest).parts) != 3:
            raise ValueError("节目映射路径无效")
        path = writer._relative(artwork.locations(pin)[kind])
        candidates.add((path, uid if kind == "episode" else ""))
    if not candidates:
        raise ValueError("此范围尚未发布视频，整理后可以预览图片")
    if len(candidates) != 1:
        raise ValueError("此范围存在多个图片目标，请核对文件映射")
    path, owner = next(iter(candidates))
    meta = files.get(str(path))
    if meta and (meta.get("kind") != "art" or meta.get("owner") != owner):
        raise ValueError("图片的清单归属不一致，请核对后刷新")
    return path, meta


def _read_image(target, rel, meta, restricted):
    """限制读取大小，核对文件和目录身份，不跟随符号链接。"""
    try:
        with writer._directory(target) as root, writer._directory(rel.parent, start=root) as directory:
            with writer._open_file(directory, rel.name) as stream:
                sig = writer._signature(os.fstat(stream.fileno()))
                verified = bool(meta and sig == meta.get("sig"))
                if restricted and not verified:
                    raise ValueError("图片正在更新或不属于已提交快照，请稍后刷新")
                if not 0 < sig["size"] <= artwork.LIMIT:
                    raise ValueError("没有可预览的本地图片")
                contents = stream.read(artwork.LIMIT + 1)
                opened_root, current_root = os.fstat(root), target.stat(follow_symlinks=False)
                if (len(contents) != sig["size"] or writer._signature(os.fstat(stream.fileno())) != sig
                        or writer._signature_at(root, rel) != sig
                        or (opened_root.st_dev, opened_root.st_ino) != (current_root.st_dev, current_root.st_ino)):
                    raise ValueError("图片在读取中发生变化，请稍后刷新")
                return contents, verified
    except FileNotFoundError as exc:
        raise ValueError("图片尚未发布或正在迁移，请稍后刷新" if restricted else "没有可预览的本地图片") from exc


def _read_manual(db, scope, target, args, rel, meta):
    """未登记或手工修改的图片只在无整理写者时查看，前后严格确认清单不变。"""
    try:
        with (Path(db).parent / "worker.lock").open("rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            before, pending = mappings._read_snapshot(Path(db), scope, timeout=0.05)
            if pending or _target(before, args) != (rel, meta):
                raise ValueError("图片映射正在更新，请稍后刷新")
            contents, verified = _read_image(target, rel, meta, False)
            after, pending = mappings._read_snapshot(Path(db), scope, timeout=0.05)
            if pending or _target(after, args) != (rel, meta):
                raise ValueError("图片映射在读取中变化，请稍后刷新")
            return contents, verified
    except (BlockingIOError, FileNotFoundError, mappings.SnapshotBusy) as exc:
        raise ValueError("整理清单正在更新，暂时无法核对手工图片，请稍后刷新") from exc


def read_poster(db: Path, task: dict, args: dict, cache: mappings.SnapshotCache, *, busy: bool, snapshot=None, indexed=None) -> tuple:
    """
    基于已提交快照定位图片，以不会穿越链接的目录描述符只读打开文件。

    运行中、待提交或旧快照只接受与清单身份完全一致的图片，避免看到正在迁移的其他季产物。
    空闲且最新时仍可只读查看手工图片，但不授权修改未托管或已变更的图片。
    """
    target = writer._absolute(task["target"])
    scope = writer._scope(task, target)
    records, pending, at, stale = snapshot if snapshot is not None else cache.read(db, scope)
    rel, meta = _target(records, args, indexed)
    restricted = busy or pending or stale
    contents, verified = _read_image(target, rel, meta, restricted)
    if not verified:
        # 新整理可能在读到快照和打开图片之间开始。无签名凭证时，不能把刚迁移过来的
        # 其他季图片当作手工图返回。仅对这个少见分支短暂使用共享锁和前后清单核对。
        contents, verified = _read_manual(db, scope, target, args, rel, meta)
        at = mappings._snapshot_time()
    return contents, dict(stale=stale, pending=pending, snapshot_at=at, read_only=restricted or not verified or args.get("image_kind") == "fanart")
