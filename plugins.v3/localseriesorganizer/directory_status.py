"""从已有预览和发布回执汇总一级源目录，不读取媒体文件。"""
from collections import Counter
import json
import sqlite3
from contextlib import closing

from . import writer


PAGE_SIZE = 50


def folder(row):
    name, slash, _ = row["rel"].partition("/")
    return name if slash else None


def state(row):
    status = row.get("status")
    if row.get("ai_unresolved"):
        return "review"
    if status == "duplicate":
        if row.get("duplicate_blocked") or row.get("duplicate_registered") is None:
            return "duplicate_review"
        return "duplicate_done" if row["duplicate_registered"] else "duplicate_pending"
    if status in ("existing", "unchanged"):
        return "pending" if row.get("retry_reason") else "done"
    if status in ("ready", "new", "renamed", "changed", "repair"):
        return "pending"
    if status in ("skip", "skipped"):
        return "skipped"
    return status if status in ("missing", "conflict", "error") else "review"


def compact(row, kind, status):
    return dict(rel=row["rel"], kind=kind, state=status,
                **{key: row[key] for key in ("show", "season", "episode", "title", "reason")
                   if row.get(key) is not None})


def records(plan, retry=None):
    """在完整目录记录中更新重试条目的状态，保留未进入重试的项目。"""
    folders = {name: [] for name in plan.get("scanned_directories", ())}
    for key, kind in (("rows", "episode"), ("standalone_files", "standalone"), ("unassigned_attachments", "unassigned")):
        overrides = {r["rel"]: r for r in (retry or {}).get(key, ())}
        for row in plan.get(key, ()):
            name = folder(row)
            if name is not None:
                row = overrides.get(row["rel"], row)
                folders.setdefault(name, []).append(compact(row, kind, "unassigned" if kind == "unassigned" else state(row)))
    return folders


def save(control, scope, directory, records, stamp, stale, markers=()):
    if "" in markers or directory in markers:
        return
    with closing(sqlite3.connect(control)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        saved = {}
        if directory is None and not markers:
            con.execute("DELETE FROM directory_pages WHERE scope=?", (scope,))
            names = records
        else:
            old = con.execute("SELECT data FROM state WHERE scope=? AND name='directory_status'", (scope,)).fetchone()
            saved = json.loads(old[0]) if old else {}
            replace = [directory] if directory is not None else (set(saved) | set(records)).difference(markers)
            for name in replace:
                saved.pop(name, None)
                con.execute("DELETE FROM directory_pages WHERE scope=? AND directory=?", (scope, name))
            names = [directory] if directory is not None else records.keys() - markers.keys()
        for name in names:
            rows = records.get(name, [])
            saved[name] = dict(counts=Counter(row["state"] for row in rows), record_count=len(rows),
                               updated_at=stamp, stale=name in stale)
            con.executemany("INSERT INTO directory_pages VALUES(?,?,?,?)", (
                (scope, name, offset // PAGE_SIZE + 1, writer._dump(rows[offset:offset + PAGE_SIZE]))
                for offset in range(0, len(rows), PAGE_SIZE)))
        con.execute("INSERT OR REPLACE INTO state VALUES(?, 'directory_status', ?)", (scope, writer._dump(saved)))


def read(control, scope, directory, page):
    with closing(sqlite3.connect(control, timeout=1)) as con:
        con.execute("BEGIN")
        saved = con.execute("SELECT data FROM state WHERE scope=? AND name='directory_status'", (scope,)).fetchone()
        summary = json.loads(saved[0]).get(directory, {}) if saved else {}
        if "record_count" not in summary:
            return None
        data = con.execute("SELECT data FROM directory_pages WHERE scope=? AND directory=? AND page=?",
                           (scope, directory, page)).fetchone()
        return dict(rows=json.loads(data[0]) if data else [], total=summary["record_count"],
                    updated_at=summary["updated_at"], stale=summary["stale"], source="snapshot")


def read_ledger(db, task, directory, page):
    """旧版只保存计数，从已提交清单分页读取本目录的分集和资料。"""
    result = dict(rows=[], total=0, source="ledger")
    if not db.is_file():
        return result
    with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
        con.execute("BEGIN")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_objects'").fetchone():
            return result
        query = """FROM series_objects WHERE scope=:scope AND
            (kind IN ('pin','duplicate') OR (kind='file' AND json_extract(data,'$.kind')='standalone'))
            AND COALESCE(NULLIF(json_extract(data,'$.source_root'),''), :root)=:root
            AND substr(json_extract(data,'$.rel'), 1, length(:prefix))=:prefix"""
        params = dict(scope=writer._scope(task, writer._absolute(task["target"])), root=task["source"],
                      prefix=directory + "/", limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
        result["total"] = con.execute("SELECT count(*) " + query, params).fetchone()[0]
        rows = con.execute("SELECT kind,data " + query +
                           " ORDER BY json_extract(data,'$.rel'),kind,name LIMIT :limit OFFSET :offset", params)
        for kind, data in rows:
            result["rows"].append(compact(json.loads(data), "standalone" if kind == "file" else "episode",
                                          "duplicate_done" if kind == "duplicate" else "done"))
    return result


def confirm_published(records, rows, result):
    """回执覆盖全部可执行条目后，仅更新本次实际执行的源文件。"""
    if any(result.get(k) for k in ("failed", "standalone_failed", "attachments_failed", "duplicates_failed",
                                   "recovery_failed", "errors", "art_errors")):
        return False
    handled = [row for row in rows if row["status"] in ("ready", "existing") or
               (row["status"] == "duplicate" and row.get("duplicate_blocked") is not True
                and row.get("duplicate_registered") is not None)]
    confirmed = sum(result.get(k, 0) for k in ("written", "existing", "standalone_written",
                                                "standalone_existing", "duplicates_recorded", "duplicates_existing"))
    if confirmed != len(handled):
        return False
    published = {row["rel"] for row in handled}
    for name in {folder(row) for row in handled}:
        for row in records.get(name, ()):
            if row["rel"] in published and row["state"] in ("pending", "duplicate_pending"):
                row["state"] = "done" if row["state"] == "pending" else "duplicate_done"
    return True
