"""按源目录设置剧名。在私有工作区重建，核实新产物后在同一发布事务中替换活动清单。"""
import copy
import errno
import hashlib
import json
import os
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from . import artwork, planner, workspaces, writer
from .naming import attachment_destination, normal


def folder(rel):
    return rel.partition("/")[0] if "/" in rel else ""


def needs_review(name):
    return len(name) > 10 or any(c.isdecimal() or not (c.isalpha() or unicodedata.category(c)[0] in "MN")
                                 for c in name)


def aliases(db, task):
    if not db.is_file():
        return {}
    with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='series_objects'").fetchone():
            return {}
        rows = con.execute("SELECT data FROM series_objects WHERE scope=? AND kind='directory_title'",
                           (writer._scope(task, Path(task["target"])),))
        return {r["directory"]: r["show"] for (raw,) in rows if (r := json.loads(raw))["source_root"] == task["source"]}


def describe(task, plan, previous, docs, saved, retry_only):
    planned = defaultdict(set)
    fingerprints = defaultdict(hashlib.sha256)
    for row in plan["rows"] + plan["standalone_files"]:
        planned[folder(row["rel"])].add(row["show"])
    if retry_only:
        for field in ("rows", "standalone_files", "unassigned_attachments"):
            for row in plan.get(field, ()):
                fingerprints[folder(row["rel"])].update(writer._dump([field, row]).encode())
    names = set(planned)
    if task.get("_source_dir"):
        names.add(task["_source_dir"])
    published = defaultdict(set)
    for row in (*previous, *docs):
        if row.get("source_root") in (None, "", task["source"]):
            published[folder(row["rel"])].add(row["show"])
    result = {}
    for key in sorted(names):
        raw = key or Path(task["source"]).name
        old = sorted(published[key])
        current = saved.get(key) or (old[0] if len(old) == 1 else raw)
        result[key] = dict(folder=raw, current=current, organized=bool(old), previous=old, planned=sorted(planned[key]))
        if retry_only:
            result[key]["full_revision"] = fingerprints[key].hexdigest()
    return result


def requested(preview, args):
    if "directory_titles" not in args:
        return {}
    values = args["directory_titles"]
    if not isinstance(values, dict):
        raise ValueError("剧名格式无效")
    expected = preview.get("directory_names", {})
    rows = preview["rows"] + preview.get("standalone_files", [])
    visible = {folder(r["rel"]) for r in rows if (not args.get("show") or r["show"] == args["show"])
               and (args.get("season") is None or r.get("season") == int(args["season"]))
               and (args.get("episode") is None or r.get("episode") == int(args["episode"]))}
    if preview.get("source_dir") and not args.get("show"):
        visible.add(preview["source_dir"])
    if set(values) != visible.intersection(expected):
        raise ValueError("所选范围的剧名列表已变化，请重新确认")
    changes, destinations = {}, {}
    for key, value in values.items():
        info = expected[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 512 or any(
                c in "/\\" or unicodedata.category(c) in ("Cc", "Cs") for c in value):
            raise ValueError("剧名不能为空，也不能包含路径分隔符或控制字符")
        name = value.strip()
        physical = planner.safe_component(name, 100)
        if name in (".", "..") or name.startswith(".") or planner.source_directory_kind(physical) != "directory":
            raise ValueError("剧名不可使用隐藏、系统或保留目录名称")
        if (needs_review(info["folder"]) or needs_review(name)) and args.get("confirm_titles") is not True:
            raise ValueError("目录名或剧名含特殊字符、数字或超过十个字，请再次确认剧名")
        changed = name != info["current"] or bool(set(info["previous"] or info["planned"]) - {name})
        if changed:
            if info["organized"] and args.get("confirm_reorganize") is not True:
                raise ValueError("修改已整理的剧名将重新整理整个源目录，请确认")
            changes[key] = name
        destinations.setdefault(normal(physical), []).append(key)
    if any(len(keys) > 1 and any(k in changes for k in keys) for keys in destinations.values()):
        raise ValueError("多个目录的剧名对应同一目标目录，请分别命名")
    return changes


def renamed_plan(data, key, title):
    rows = [copy.deepcopy(r) for r in data["rows"] if folder(r["rel"]) == key]
    docs = [dict(r) for r in data["standalone_files"] if folder(r["rel"]) == key]
    unresolved = [r for r in data.get("unassigned_attachments", ()) if folder(r["rel"]) == key]
    for row in rows:
        if row.get("ai_unresolved") or row["status"] in ("conflict", "missing") or row.get("duplicate_blocked"):
            unresolved.append(row)
    if unresolved:
        raise ValueError("整目录改名前请先核对：" + unresolved[0]["rel"] + " · " + unresolved[0].get("reason", "需确认"))
    dests = {}
    for row in rows:
        if row["status"] == "duplicate":
            continue
        if row["status"] not in ("ready", "existing"):
            continue
        row["show"] = title
        row["dest"] = dests[row["rel"]] = planner.destination(row)
        row["status"] = "ready"
        row["decision"] = {**row.get("decision", {}), "show": title}
        for field in ("old_dest", "old_rel", "previous_dest", "previous_rel", "previous_identity"):
            row.pop(field, None)
        for item in row.get("attachments", ()):
            dest, error = attachment_destination(row["dest"], item["rel"])
            if error:
                raise ValueError(error)
            item["dest"] = dest
            for field in ("previous_rel", "previous_dest", "target_identity"):
                item.pop(field, None)
    for row in rows:
        if row["status"] == "duplicate":
            if row["duplicate_of"] not in dests:
                raise ValueError("副本的主片位于其他目录，请先核对：" + row["rel"])
            row.update(show=title, dest=dests[row["duplicate_of"]], duplicate_registered=False)
    for doc in docs:
        doc.update(show=title, status="ready", dest=str(Path(planner.safe_component(title, 100), *Path(doc["dest"]).parts[1:])))
        doc.pop("target_identity", None)
    return rows, docs


def _members(store, task, key):
    """按源路径和分集归属识别旧产物；共享的剧级产物仅在最后一个来源迁出时移除。"""
    def belongs(row):
        return (folder(row["rel"]) == key and planner.in_scan_scope(row["rel"], task)
                and row.get("source_root") in (None, "", task["source"]))

    pins, files, duplicates, old_roots, shared = {}, {}, {}, set(), set()
    for (kind, name), row in store.objects.items():
        if kind == "pin" or kind == "file" and row["kind"] == "standalone":
            path = Path(row["dest"] if kind == "pin" else name)
            if belongs(row):
                old_roots.add(path.parts[0])
                (pins if kind == "pin" else files)[name] = row
            else:
                shared.add(path.parts[0])
        elif kind == "duplicate" and belongs(row):
            duplicates[name] = row
    locally_shared = shared.copy()
    foreign_paths, foreign_shows = set(), set()
    for scope, name in store.conn.execute("SELECT scope,name FROM series_objects WHERE scope<>? AND kind='file'",
                                               (store.scope,)):
        library = Path(json.loads(scope)[1])
        path = library / name
        if path.is_relative_to(store.target):
            rel = path.relative_to(store.target)
            if rel.parts:
                foreign_paths.add(str(rel))
                shared.add(rel.parts[0])
                if library / Path(name).parts[0] == store.target / rel.parts[0]:
                    foreign_shows.add(rel.parts[0])
    for (kind, name), row in store.objects.items():
        if kind == "file" and (row["owner"] in pins or
                              not row["owner"] and Path(name).parts[0] in old_roots - locally_shared):
            files[name] = row
            if not row["owner"] and row["kind"] in ("art", "shared") and Path(name).parts[0] in foreign_shows:
                foreign_paths.add(name)
    return pins, files, duplicates, old_roots, shared, foreign_paths


def _remove_empty(root, paths):
    retained = set()
    for path in sorted(paths, key=lambda p: len(p.parts), reverse=True):
        try:
            with writer._directory(path.parent, start=root) as parent:
                os.rmdir(path.name, dir_fd=parent)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EPERM):
                raise
            retained.add(path.parts[0])
    return retained


def rebuild(db, task, key, title, rows, docs, run, progress, cancelled, image_pass, manual_art):
    """仅在新目录所有可执行项目完成后，切换文件和清单。失败或重启沿用发布日志恢复。"""
    with writer._session(db, task) as store, closing(writer._Transaction(store, run)) as work:
        pins, old_files, old_duplicates, old_roots, shared, foreign = _members(store, task, key)
        new_root = planner.safe_component(title, 100)
        if normal(new_root) in {normal(root) for root in shared}:
            raise ValueError("新剧名与其他来源正在使用的整理目录冲突：" + new_root)
        desired = {r["rel"] for r in rows if r["status"] in ("ready", "existing", "duplicate")}
        desired.update(r["rel"] for r in docs)
        desired.update(a["rel"] for r in rows for a in r.get("attachments", ()))
        previous = {r["rel"] for r in (*pins.values(), *old_duplicates.values())}
        previous.update(r["rel"] for r in old_files.values() if r["kind"] in ("standalone", "attachment"))
        missing = previous - desired
        if missing:
            raise ValueError("整目录改名未覆盖原先已整理的文件：" + min(missing))
        work._ensure_workspace()
        private = store.target / workspaces.HOME / workspaces.short_name(work.work)
        temporary_db = private / "stage.sqlite3"
        stage = private / "library"
        stage_task = dict(task, target=str(stage), _title_uids={r["rel"]: uid for uid, r in pins.items()})
        outcome = writer.publish(temporary_db, stage_task, rows, run, progress, cancelled,
                                 None if task["art_locked"] else artwork.local_art, standalone_files=docs)
        if (outcome["errors"] or outcome["failed"] or outcome["attachments_failed"] or outcome["standalone_failed"]
                or outcome["duplicates_failed"] or cancelled()):
            raise ValueError("新剧整理未完成，旧库已保留：" + str(next(iter(outcome["errors"]), "操作中止或文件发布失败")))
        if not desired:
            raise ValueError("此目录没有可按新剧名整理的项目")
        # 手工更换或锁定的图片沿用原图；已有独立字幕在来源消失时仍可沿用。
        carried_subtitles = set()
        stage_task["_manual_art"] = set()
        with writer._session(temporary_db, stage_task) as built, closing(writer._Transaction(built, run)) as carry:
            for name, meta in old_files.items():
                if meta["kind"] not in ("art", "subtitle"):
                    continue
                old = Path(name)
                uid = meta["owner"]
                if uid in pins and ("pin", uid) in built.objects:
                    was = Path(pins[uid]["dest"])
                    now = Path(built.objects["pin", uid]["dest"])
                    if not old.name.startswith(was.stem):
                        continue
                    new = now.with_name(now.stem + old.name[len(was.stem):])
                else:
                    new = Path(new_root, *old.parts[1:])
                present = built.objects.get(("file", str(new)))
                if present and not (task["art_locked"] or manual_art(store.target / old)):
                    continue
                try:
                    identity = writer._signature_at(store.root, old)
                except (OSError, ValueError):
                    continue
                if identity != meta["sig"]:
                    continue
                if meta["kind"] == "art" and manual_art(store.target / old):
                    stage_task["_manual_art"].add(str(new))
                local = carry.temp()
                writer._stage_owned_from(store.root, carry, old, meta, local, cancelled)
                if meta["kind"] == "subtitle":
                    carried_subtitles.add(str(new))
                carry.file(new, local, dict(meta, run=run), present["sig"] if present else None)
            carry.commit()
        if task["art"] == "ai" and not task["art_locked"]:
            art_result = image_pass(temporary_db, stage_task)
            if art_result.get("errors"):
                raise ValueError("新剧图片生成失败，旧库已保留：" + str(art_result["errors"][0]))
            outcome["artwork"] = art_result
        if cancelled():
            raise InterruptedError("已取消整目录改名")
        with writer._session(temporary_db, stage_task) as built, closing(writer._Transaction(store, run)) as tx:
            new_files = {n: m for (k, n), m in built.objects.items() if k == "file"}
            source_sigs = {r["rel"]: {field: r[field] for field in writer._SIG}
                           for r in rows if r["status"] in ("ready", "existing", "duplicate")}
            for name, meta in new_files.items():
                if meta.get("source_sig") and name not in carried_subtitles:
                    source_sigs[meta["rel"]] = meta["source_sig"]
            produced = {r["rel"] for (kind, _), r in built.objects.items()
                        if kind in ("pin", "duplicate") or kind == "file" and r["kind"] in ("attachment", "standalone")}
            if desired != produced or any(built.pins.get(pin["rel"]) != uid for uid, pin in pins.items()):
                raise ValueError("新剧有未完成整理的文件，旧库已保留")
            listing = {}
            for name, meta in new_files.items():
                dst = Path(name)
                parent = store.target
                for part in dst.parts:
                    if planner.directory_aliases(parent, listing).get(normal(part), set()) - {part}:
                        raise ValueError("新剧目标存在大小写或规范化冲突：" + name)
                    parent /= part
                old = old_files.get(name)
                live = writer._signature_at(store.root, dst)
                if name in foreign or (live or ("file", name) in store.objects) and (not old or old["sig"] != live):
                    raise ValueError("新剧目标已被占用：" + name)
                staged = tx.temp()
                writer._stage_owned_from(built.root, tx, dst, meta, staged, cancelled)
                tx.file(name, staged, meta, live)
            for (kind, name), meta in built.objects.items():
                if kind in ("pin", "duplicate"):
                    if kind == "duplicate":
                        meta = dict(meta, canonical_target_sig=tx.ops[meta["canonical_dest"]]["new"])
                    tx.change(kind, name, meta)
            # 旧清单仅在文件归属、身份都匹配时授权物理删除。
            parents = set()
            for name, meta in old_files.items():
                if name in new_files:
                    continue
                old = Path(name)
                try:
                    live = writer._signature_at(store.root, old)
                except (OSError, ValueError):
                    live = None
                if live == meta["sig"] and name not in foreign:
                    tx.file(old, None, None, live)
                else:
                    tx.change("file", name, None)
                parents.update(p for p in old.parents if p.parts and p.parts[0] != new_root)
            for name in old_duplicates:
                if ("duplicate", name) not in built.objects:
                    tx.change("duplicate", name, None)
            for (kind, name), meta in store.objects.items():
                if kind == "duplicate" and name not in old_duplicates and meta["canonical_uid"] in pins:
                    pin = built.objects["pin", meta["canonical_uid"]]
                    tx.change(kind, name, dict(meta, canonical_dest=pin["dest"], show=title,
                              canonical_target_sig=tx.ops[pin["dest"]]["new"]))
            alias = dict(source_root=task["source"], directory=key, show=title, dest=new_root + "/tvshow.nfo")
            tx.change("directory_title", writer._dump([task["source"], key]), alias)
            writer._check_cancel(cancelled)
            def verify_install():
                writer._check_cancel(cancelled)
                with writer._directory(Path(task["source"])) as source:
                    for rel, sig in source_sigs.items():
                        if writer._signature_at(source, rel) != sig:
                            raise ValueError("源文件在整理期间变化：" + rel)
                for name, op in tx.ops.items():
                    if writer._signature_at(store.root, name) != op["new"]:
                        raise ValueError("发布期间目标文件已变化：" + name)
            tx.commit(verify_install)
        protected = {Path(t).relative_to(store.target) for t in task.get("_other_targets", ())
                     if Path(t).is_relative_to(store.target) and Path(t) != store.target}
        parents.difference_update(protected)
        retained = _remove_empty(store.root, parents)
        retained.update(root for root in old_roots - {new_root} if (store.target / root).exists())
        outcome.update(renamed_directories=1, retained_directories=sorted(retained))
        return outcome


def merge(result, outcomes):
    for outcome in outcomes:
        for key, value in outcome.items():
            if isinstance(value, list):
                result.setdefault(key, []).extend(value)
            elif type(value) is int:
                result[key] = result.get(key, 0) + value
            elif key == "artwork":
                merge(result.setdefault(key, {}), [value])
    return result
