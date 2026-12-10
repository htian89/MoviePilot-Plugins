"""只从当前任务的清单中移除目标库已删除的整剧。"""
import hashlib
import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from . import planner, writer


def _folder(path):
    parts = writer._relative(path).parts
    if len(parts) < 2:
        raise ValueError("台账目标缺少剧目录，无法确定归属")
    return parts[0]


def _group(objects, show):
    titles = defaultdict(set)
    for (kind, key), data in objects.items():
        if kind == "pin" or (kind == "file" and data.get("kind") == "standalone"):
            folder = _folder(data["dest"] if kind == "pin" else key)
            titles[folder].add(data.get("show") or folder)
    folders = {folder for folder, names in titles.items() if show in names}
    if any(len(titles[folder]) > 1 for folder in folders):
        raise ValueError("同一目标目录对应多部剧，无法单独清理")
    if show not in titles:
        folders.add(show)  # 旧清单可能只剩剧级文件，其映射显示名就是目标一级目录。
    members = {}
    for (kind, key), row in objects.items():
        if kind == "directory_title":
            belongs = _folder(row["dest"]) in folders
        elif kind == "duplicate":
            pin = objects.get(("pin", row.get("canonical_uid")))
            folder = _folder(pin["dest"] if pin else row["canonical_dest"])
            belongs = folder in folders or (not pin and row.get("show") == show)
        else:
            belongs = _folder(row["dest"] if kind == "pin" else key) in folders
        if belongs:
            members[kind, key] = row
    if not members:
        raise ValueError("这部剧已没有整理记录，请刷新文件映射")
    return folders, members


def _check_remaining_videos(root, folders, task):
    extensions = set(planner.DEFAULT_EXTENSIONS) | planner.OTHER_VIDEO | planner.video_extensions(task)
    def onerror(exc):
        raise exc
    for folder in folders:
        try:
            fd = os.open(folder, writer._DIRECTORY, dir_fd=root)
        except FileNotFoundError:
            continue
        try:
            for directory, subdirs, files, _ in os.fwalk(".", dir_fd=fd, onerror=onerror):
                subdirs[:] = [d for d in subdirs if d.casefold() not in ("@eadir", "eadir")]
                for name in files:
                    if Path(name).suffix.lower() in extensions:
                        raise ValueError(f"目标剧目录仍有视频：{Path(folder) / directory / name}")
        finally:
            os.close(fd)


def _journals(con, scope, folders, members, objects):
    """历史更名和撤销日志同样可能恢复旧映射。保留整笔跨剧事务的原子性。"""
    current = set(folders)
    folders = set(folders)
    aliases = {key for kind, key in members if kind == "directory_title"}
    origins = {(row["source_root"], row["directory"]) for (kind, _), row in members.items()
               if kind == "directory_title"}
    if aliases:
        occupied = {_folder(key if kind == "file" else row["dest"]) for (kind, key), row in objects.items()
                    if (kind, key) not in members and (kind == "pin" or kind == "file" and row.get("kind") == "standalone")}
        for (raw,) in con.execute("SELECT journal FROM series_changes WHERE scope=? AND journal LIKE '%directory_title%'", (scope,)):
            changes = json.loads(raw)["changes"]
            if any(kind == "directory_title" and key in aliases for kind, key, _, _ in changes):
                for kind, key, before, after in changes:
                    if kind == "file" and _folder(key) not in occupied:
                        folders.add(_folder(key))
    ids = []
    for jid, raw in con.execute("SELECT id,journal FROM series_changes WHERE scope=?", (scope,)):
        journal = json.loads(raw)
        sides = {_folder(op["path"]) in folders for op in journal["ops"]}
        for kind, key, before, after in journal["changes"]:
            if folders != current and kind in ("pin", "file"):
                for data in (before, after):
                    if not data or not data.get("rel"):
                        continue
                    path = key if kind == "file" else data["dest"]
                    first, sep, _ = data["rel"].partition("/")
                    if _folder(path) in folders - current and not any(
                            (first if sep else "") == directory and data.get("source_root") in (None, "", root)
                            for root, directory in origins):
                        raise ValueError("旧剧名曾由其他源目录使用，无法单独清理其撤销记录")
            if kind == "file":
                sides.add(_folder(key) in folders)
            else:
                for data in (before, after):
                    if data:
                        path = data["canonical_dest" if kind == "duplicate" else "dest"]
                        sides.add(_folder(path) in folders)
                if (kind, key) in members:
                    sides.add(True)
        if True in sides:
            if False in sides:
                raise ValueError("这部剧和其他剧共用一笔跨剧变更，无法单独清理其撤销记录")
            ids.append(jid)
    return sorted(ids)


def _clear_state(con, scope, show, rels):
    records = dict(con.execute("SELECT name,data FROM control.state WHERE scope=? AND name IN "
                                 "('directory_status','choices','identities','reserved')", (scope,)))
    reserved = json.loads(records.get("reserved", "{}"))
    rels.update(rel for rel, row in reserved.items() if row.get("show") == show)
    for name, raw in records.items():
        state = json.loads(raw)
        if name == "directory_status":
            keys = {rel.split("/", 1)[0] for rel in rels if "/" in rel}
            con.executemany("DELETE FROM control.directory_pages WHERE scope=? AND directory=?",
                            ((scope, key) for key in keys))
        else:
            keys = rels
        if keys.intersection(state):
            for key in keys:
                state.pop(key, None)
            con.execute("UPDATE control.state SET data=? WHERE scope=? AND name=?",
                        (writer._dump(state), scope, name))


def check_or_forget(db, control, task, control_scope, show, token):
    if not isinstance(show, str) or not show.strip():
        raise ValueError("请先选中一部剧")
    if not db.is_file():
        raise ValueError("当前任务没有整理记录")
    target = writer._absolute(task["target"])
    scope = writer._scope(task, target)
    # 仅打开现存目标根。整库不可访问时不能把所有剧判作已删除。
    with writer._locks(db, task, target), writer._directory(target) as root, closing(sqlite3.connect(
            db.absolute().as_uri() + "?mode=rw", uri=True, timeout=3)) as con, con:
        if token is not None:
            con.execute("ATTACH DATABASE ? AS control", (str(control),))
        con.execute("BEGIN IMMEDIATE" if token is not None else "BEGIN")
        pending = con.execute("SELECT 1 FROM series_changes WHERE scope=? AND state='pending' UNION ALL "
                              "SELECT 1 FROM series_work WHERE scope=? AND transient=1 LIMIT 1", (scope, scope))
        if pending.fetchone():
            raise ValueError("有未完成的发布事务，请先完成恢复")
        objects = {(kind, key): json.loads(raw) for kind, key, raw in con.execute(
            "SELECT kind,name,data FROM series_objects WHERE scope=? AND kind IN ('file','pin','duplicate','directory_title')", (scope,))}
        folders, members = _group(objects, show)
        media = {row["dest"] for (kind, _), row in members.items() if kind == "pin"}
        media.update(key for (kind, key), row in members.items() if kind == "file"
                     and row.get("kind") in ("media", "standalone"))
        for path in sorted(media):
            if writer._signature_at(root, path) is not None:
                raise ValueError(f"目标库仍有视频或独立资料：{path}")
        physical = {_folder(key if kind == "file" else row["canonical_dest"] if kind == "duplicate" else row["dest"])
                    for (kind, key), row in members.items()}
        _check_remaining_videos(root, physical, task)
        ids = _journals(con, scope, folders, members, objects)
        digest = hashlib.sha256(writer._dump([control_scope, show, ids,
            [[*key, value] for key, value in sorted(members.items())]]).encode()).hexdigest()
        files = sum(kind in ("file", "duplicate") for kind, _ in members)
        if token is None:
            return {"token": digest, "files": files}
        if token != digest:
            raise ValueError("整理记录已变化，请重新核对")
        con.executemany("DELETE FROM series_changes WHERE scope=? AND id=?", ((scope, jid) for jid in ids))
        con.executemany("DELETE FROM series_objects WHERE scope=? AND kind=? AND name=?",
                        ((scope, *key) for key in members))
        rels = {row["rel"] for row in members.values() if row.get("rel")}
        _clear_state(con, control_scope, show, rels)
        return {"files": files}
