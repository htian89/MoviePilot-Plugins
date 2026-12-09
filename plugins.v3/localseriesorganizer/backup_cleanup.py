"""Expire identified undo directories without touching current mappings or media files."""
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import ExitStack, closing

from . import workspaces, writer


def _expire(con, scope, work):
    """Commit loss of undo eligibility before the first unlink. State 2 resumes after a restart."""
    with con:
        runs = [r[0] for r in con.execute(
            "SELECT DISTINCT run FROM series_changes WHERE scope=? AND work=? AND state='done'", (scope, work))]
        for run in runs:
            record = con.execute("SELECT data FROM control.history WHERE id=?", (run,)).fetchone()
            if record:
                job = json.loads(record[0])
                job["result"]["rollback_available"] = False
                job["result"]["backup_expired"] = True
                con.execute("UPDATE control.history SET data=? WHERE id=?", (writer._dump(job), run))
        con.execute("UPDATE series_changes SET state='expired' WHERE scope=? AND work=? AND state='done'", (scope, work))
        con.execute("UPDATE series_work SET transient=2 WHERE scope=? AND name=?", (scope, work))


def cleanup(db, control, task):
    days = task["backup_days"]
    if not db.is_file():
        return {"removed": 0}
    target = writer._absolute(task["target"])
    if not target.is_dir():
        return {"removed": 0}
    scope = writer._scope(task, target)
    checked_at = time.time()
    removed = migrated = 0
    with writer._locks(db, task, target), writer._directory(target) as root, closing(sqlite3.connect(
            db.absolute().as_uri() + "?mode=rw", uri=True, timeout=3)) as con:
        con.execute("ATTACH DATABASE ? AS control", (str(control),))
        if con.execute("SELECT 1 FROM series_changes WHERE scope=? AND state='pending' LIMIT 1", (scope,)).fetchone():
            return {"removed": 0}
        works = con.execute("SELECT name,dev,ino,transient FROM series_work WHERE scope=? AND transient IN (0,2)",
                             (scope,)).fetchall()
        for work, dev, ino, state in works:
            if not re.fullmatch(r"\.localseries-[0-9a-f]{32}", work):
                continue
            if workspaces.migrate(root, work, (dev, ino), writer._move_workspace):
                migrated += 1
            if not days:
                continue
            with ExitStack() as stack:
                try:
                    parent, name = stack.enter_context(workspaces.location(root, work, (dev, ino)))
                    fd = os.open(name, writer._DIRECTORY, dir_fd=parent)
                except FileNotFoundError:
                    if state == 2:  # rmdir succeeded before the final database commit
                        with con:
                            con.execute("DELETE FROM series_work WHERE scope=? AND name=?", (scope, work))
                    continue
                except (NotADirectoryError, ValueError):
                    continue
                try:
                    st = os.fstat(fd)
                    if (st.st_dev, st.st_ino) != (dev, ino) or (state == 0 and checked_at - st.st_mtime < days * 86400):
                        continue
                    files = os.listdir(fd)
                    if any(not re.fullmatch(r"old-[0-9a-f]{32}", entry) or not stat.S_ISREG(
                            os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode) for entry in files):
                        continue
                    if state == 0:
                        _expire(con, scope, work)
                    for entry in files:
                        os.unlink(entry, dir_fd=fd)
                    if not os.path.samestat(st, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                        continue
                    os.rmdir(name, dir_fd=parent)
                    os.fsync(parent)
                finally:
                    os.close(fd)
            with con:
                con.execute("DELETE FROM series_work WHERE scope=? AND name=?", (scope, work))
            removed += 1
    return {"removed": removed, "migrated": migrated}
