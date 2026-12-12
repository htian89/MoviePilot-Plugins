"""Publish verified local episodes with no-clobber installs and a SQLite undo journal (Linux)."""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from . import duplicates, planner, workspaces
from .naming import attachment_destination, attachment_prefix_conflicts


_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_SIG = ("dev", "ino", "size", "mtime_ns")
_NEW_LINK_BATCH = 12
_SUBTITLES = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".smi"}
_ROW_KEYS = ("rel", "dest", "show", "season", "episode", "title", "season_name", "group", "original",
             "action", "size", "mtime_ns", "dev", "ino", "decision", "duration", "streams")
_RENAME = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS series_objects(
    scope TEXT, kind TEXT, name TEXT, data TEXT NOT NULL, PRIMARY KEY(scope,kind,name)
);
CREATE TABLE IF NOT EXISTS series_changes(
    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, run TEXT NOT NULL, state TEXT NOT NULL,
    work TEXT NOT NULL, journal TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS series_work(
    scope TEXT, name TEXT, dev INTEGER, ino INTEGER, transient INTEGER, PRIMARY KEY(scope,name)
);
CREATE INDEX IF NOT EXISTS series_changes_scope ON series_changes(scope,state,run);
"""


def _summary():
    return dict(written=0, existing=0, skipped=0, failed=0, errors=[])


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _absolute(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("配置路径必须是无上级跳转的绝对路径")
    return path


def _relative(value):
    path = Path(value)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise ValueError("不安全的相对路径")
    return path


@contextmanager
def _directory(path, create=False, start=None):
    """Pin every component, including the configured root, against symlink traversal."""
    parts = path.parts if start is not None else path.parts[1:]
    fd = os.dup(start) if start is not None else os.open("/", _DIRECTORY)
    try:
        for part in parts:
            try:
                nxt = os.open(part, _DIRECTORY, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
                nxt = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


def _signature(st):
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("路径不是普通文件")
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


def _sig_at(fd, name):
    try:
        return _signature(os.stat(name, dir_fd=fd, follow_symlinks=False))
    except FileNotFoundError:
        return None


def _signature_at(root, name):
    path = _relative(name)
    try:
        with _directory(path.parent, start=root) as parent:
            return _sig_at(parent, path.name)
    except FileNotFoundError:
        return None


def _move(src, name, dst, dest):
    # Linux renameat2 provides atomic publication even on filesystems without hardlinks.
    if _RENAME is not None:
        if _RENAME(src, os.fsencode(name), dst, os.fsencode(dest), 1) == 0:
            return
        error = ctypes.get_errno()
        if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(error, os.strerror(error), dest)
    os.link(name, dest, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
    os.unlink(name, dir_fd=src)


def _move_workspace(src, name, dst, dest):
    # renameat2 refuses a colliding directory. Older NAS kernels can reserve the empty name with mkdir.
    if _RENAME is not None:
        if _RENAME(src, os.fsencode(name), dst, os.fsencode(dest), 1) == 0:
            return
        error = ctypes.get_errno()
        if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(error, os.strerror(error), dest)
    os.mkdir(dest, 0o700, dir_fd=dst)
    try:
        os.rename(name, dest, src_dir_fd=src, dst_dir_fd=dst)
    except OSError:
        os.rmdir(dest, dir_fd=dst)
        raise


@contextmanager
def _locks(db, task, target):
    base = Path(db).parent / ".series-locks"
    base.mkdir(parents=True, exist_ok=True)
    entries = [("task/" + str(task["id"]), fcntl.LOCK_EX)]
    entries.extend(("target/" + str(p), fcntl.LOCK_SH) for p in reversed(target.parents))
    entries.append(("target/" + str(target), fcntl.LOCK_EX))
    with ExitStack() as stack:
        for key, mode in entries:
            lock = stack.enter_context((base / hashlib.sha256(key.encode()).hexdigest()).open("ab"))
            try:
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("此任务或重叠的目标目录正在使用") from exc
        yield


def _scope(task, target):
    return _dump([str(task["id"]), str(target)])


class _Store:
    def __init__(self, conn, scope, root, target, source=None, duplicate_scope="season", title_uids=None):
        self.conn, self.scope, self.root, self.target = conn, scope, root, target
        self.source = str(source) if source is not None else ""
        self.title_uids = title_uids or {}
        self.duplicate_scope = duplicate_scope
        self.objects = {(kind, name): json.loads(data) for kind, name, data in conn.execute(
            "SELECT kind,name,data FROM series_objects WHERE scope=?", (scope,))}
        self.pins = {data["rel"]: name for (kind, name), data in self.objects.items() if kind == "pin"}

        self.attachments = defaultdict(set)
        for (kind, name), data in self.objects.items():
            if kind == "file" and data["kind"] == "attachment":
                self.attachments[data["owner"]].add(name)

    def persist(self, changes):
        for kind, name, before, after in changes:
            if after is None:
                self.conn.execute("DELETE FROM series_objects WHERE scope=? AND kind=? AND name=?",
                                  (self.scope, kind, name))
            else:
                self.conn.execute("INSERT OR REPLACE INTO series_objects VALUES (?,?,?,?)",
                                  (self.scope, kind, name, _dump(after)))

    def remember(self, changes):
        for kind, name, before, after in changes:
            if kind == "file":
                if before and before["kind"] == "attachment":
                    self.attachments[before["owner"]].discard(name)
                if after and after["kind"] == "attachment":
                    self.attachments[after["owner"]].add(name)
            if kind == "pin" and before:
                self.pins.pop(before["rel"], None)
            if after is None:
                self.objects.pop((kind, name), None)
            else:
                self.objects[kind, name] = after
                if kind == "pin":
                    self.pins[after["rel"]] = name


def _recover(store):
    records = store.conn.execute(
        "SELECT id,work,journal FROM series_changes WHERE scope=? AND state='pending' ORDER BY id DESC",
        (store.scope,)).fetchall()
    for change_id, work, journal in records:
        _reverse_partial(store, json.loads(journal), work)
        with store.conn:
            store.conn.execute("DELETE FROM series_changes WHERE id=?", (change_id,))
    for (work,) in store.conn.execute(
            "SELECT name FROM series_work WHERE scope=? AND transient=1", (store.scope,)).fetchall():
        _discard_work(store, work)


def _discard_work(store, work):
    # Work directories are private, randomly named and created directly under the pinned library root.
    record = store.conn.execute("SELECT dev,ino FROM series_work WHERE scope=? AND name=?",
                                (store.scope, work)).fetchone()
    if not record:
        return
    try:
        with workspaces.location(store.root, work, record) as (parent, name):
            shutil.rmtree(name, dir_fd=parent)
            os.fsync(parent)
    except FileNotFoundError:
        pass
    with store.conn:
        store.conn.execute("DELETE FROM series_work WHERE scope=? AND name=?", (store.scope, work))


@contextmanager
def _owned_work(store, work):
    owned = store.conn.execute("SELECT dev,ino FROM series_work WHERE scope=? AND name=?",
                               (store.scope, work)).fetchone()
    with workspaces.location(store.root, work, owned) as (parent, name), _directory(Path(name), start=parent) as fd:
        info = os.fstat(fd)
        if owned != (info.st_dev, info.st_ino):
            raise ValueError("暂存目录在运行后已改变")
        yield fd


def _reverse_partial(store, journal, work):
    with _owned_work(store, work) as wfd:
        for op in reversed(journal["ops"]):
            backup = _sig_at(wfd, op["backup"])
            stage_present = bool(op["stage"] and _sig_at(wfd, op["stage"]))
            if not backup and (stage_present or not op["new"]):
                # A failed no-replace install can meet a user's independently created hardlink to the same inode.
                continue
            dest = _relative(op["path"])
            with _directory(dest.parent, create=True, start=store.root) as dfd:
                current = _sig_at(dfd, dest.name)
                if not stage_present and op["new"] and current == op["new"] and (backup or current != op["old"]):
                    # Keep the file available if recovery itself is interrupted.
                    _move(dfd, dest.name, wfd, op["stage"])
                    current = None
                if backup and current is None:
                    _move(wfd, op["backup"], dfd, dest.name)
                elif backup and current != backup:
                    raise RuntimeError(f"恢复时目标已被其他文件占用：{dest}")
                os.fsync(dfd)
                os.fsync(wfd)


@contextmanager
def _session(db, task):
    target = _absolute(task["target"])
    source = _absolute(task["source"])
    if source == target or source in target.parents or target in source.parents:
        raise ValueError("源目录和目标目录重叠")
    with _locks(db, task, target), _directory(target, create=True) as root:
        with closing(sqlite3.connect(db, timeout=10)) as conn:
            conn.executescript(_SCHEMA)
            store = _Store(conn, _scope(task, target), root, target, source, task.get("duplicate_scope", "season"),
                           task.get("_title_uids"))
            _recover(store)
            yield store


class _Transaction:
    """One durable change set. Before-images of replaced managed files support explicit rollback."""
    def __init__(self, store, run, keep_backups=True, independent=False):
        self.store, self.run, self.keep_backups = store, run, keep_backups
        self.fd = None
        self.changes, self.ops = {}, {}
        self.retained = False
        self.independent = independent
        self.boundaries = []
        self.destinations = set()
        self.subtitle_sources = {}
        self.retry_only = False
        self.written_media = set()
        self.season_moves = []
        self.season_assets = {}

    def _ensure_workspace(self):
        if self.fd is not None:
            return
        store = self.store
        name = uuid.uuid4().hex
        self.work = workspaces.PREFIX + name
        with workspaces.home(store.root, create=True) as folder:
            os.mkdir(name, 0o700, dir_fd=folder)
            self.fd = os.open(name, _DIRECTORY, dir_fd=folder)
            info = os.fstat(self.fd)
            try:
                os.fsync(folder)
                with store.conn:
                    store.conn.execute("INSERT INTO series_work VALUES (?,?,?,?,1)",
                                       (store.scope, self.work, info.st_dev, info.st_ino))
            except BaseException:
                os.close(self.fd)
                self.fd = None
                os.rmdir(name, dir_fd=folder)
                raise
        self.path = Path("/proc/self/fd") / str(self.fd)

    def close(self):
        if self.fd is None:
            return
        os.close(self.fd)
        if not self.retained:
            _discard_work(self.store, self.work)

    def temp(self, suffix=""):
        self._ensure_workspace()
        return self.path / (uuid.uuid4().hex + suffix)

    def change(self, kind, name, after):
        before = self.store.objects.get((kind, name))
        if before != after:
            self.changes[kind, name] = [kind, name, before, after]
        else:
            self.changes.pop((kind, name), None)

    def current(self, path):
        return self.store.objects.get(("file", str(path)))

    def file(self, path, staged, after, old_sig):
        """old_sig is the live, previously checked identity, including None for a missing asset."""
        name = str(_relative(path))
        if self.independent:
            normalized = planner.normal(name)
            if old_sig or self.current(name) or normalized in self.destinations:
                raise FileExistsError(f"小批量中出现已有或重复的文件目标：{name}")
            self.destinations.add(normalized)
        stage = staged.name if staged else ""
        op = dict(path=name, stage=stage, backup="old-" + uuid.uuid4().hex, old=old_sig,
                  new=_sig_at(self.fd, stage) if staged else None)
        if after and staged:
            after = dict(after, sig=op["new"])
        self.ops[name] = op
        self.change("file", name, after)

    def _backup_destination(self, parent, dest, op):
        if _sig_at(parent, dest.name) != op["old"]:
            raise FileExistsError(f"目标在发布前已改变：{dest}")
        if op["old"]:
            _move(parent, dest.name, self.fd, op["backup"])
            if _sig_at(self.fd, op["backup"]) != op["old"]:
                raise RuntimeError(f"目标在发布期间已改变：{dest}")

    def _install_siblings(self, folder):
        """同一剧目录先持久化全部旧图，再发布新图。两阶段沿用同一恢复日志。"""
        entries = [(_relative(op["path"]), op) for op in self.ops.values()]
        if any(dest.parent != folder for dest, _ in entries):
            raise ValueError("批量封面必须位于同一剧目录")
        with _directory(folder, start=self.store.root) as parent:
            for dest, op in entries:
                self._backup_destination(parent, dest, op)
            os.fsync(self.fd)
            os.fsync(parent)
            for dest, op in entries:
                _move(self.fd, op["stage"], parent, dest.name)
            os.fsync(parent)
            os.fsync(self.fd)

    def commit(self, verify_install=None, *, shared_parent=None):
        if not self.ops and not self.changes:
            return
        self._ensure_workspace()
        store = self.store
        journal = dict(ops=list(self.ops.values()), changes=list(self.changes.values()))
        if self.season_moves:
            journal["season_moves"] = self.season_moves
            journal["season_assets"] = {name: self.ops[name]["new"] if name in self.ops else sig
                                        for name, sig in self.season_assets.items()}
        os.fsync(self.fd)
        os.fsync(store.root)
        self.retained = True
        with store.conn:
            cursor = store.conn.execute(
                "INSERT INTO series_changes(scope,run,state,work,journal) VALUES (?,?,'pending',?,?)",
                (store.scope, self.run, self.work, _dump(journal)))
        needs_backup = self.keep_backups and any(op["old"] for op in journal["ops"])
        try:
            if shared_parent is not None:
                self._install_siblings(shared_parent)
            else:
                for op in journal["ops"]:
                    dest = _relative(op["path"])
                    with _directory(dest.parent, create=True, start=store.root) as parent:
                        self._backup_destination(parent, dest, op)
                        if op["old"]:
                            os.fsync(self.fd)
                        if op["new"]:
                            _move(self.fd, op["stage"], parent, dest.name)
                        os.fsync(parent)
                        os.fsync(self.fd)
            if verify_install:
                verify_install()
            with store.conn:
                store.persist(journal["changes"])
                if needs_backup:
                    store.conn.execute("UPDATE series_work SET transient=0 WHERE scope=? AND name=?",
                                       (store.scope, self.work))
                if self.independent:
                    # 用整批日志恢复中断的安装，完成后为每一集保存独立的撤销记录。
                    store.conn.execute("DELETE FROM series_changes WHERE id=?", (cursor.lastrowid,))
                    op_start = change_start = 0
                    for op_end, change_end in self.boundaries:
                        episode = dict(ops=journal["ops"][op_start:op_end], changes=journal["changes"][change_start:change_end])
                        store.conn.execute("INSERT INTO series_changes(scope,run,state,work,journal) VALUES (?,?,'done',?,?)",
                                           (store.scope, self.run, self.work, _dump(episode)))
                        op_start, change_start = op_end, change_end
                else:
                    store.conn.execute("UPDATE series_changes SET state='done' WHERE id=?", (cursor.lastrowid,))
        except BaseException:
            _recover(store)
            raise
        store.remember(journal["changes"])
        self.retained = needs_backup


def cover_scope(db, task, args):
    """封面预览绑定只需每部剧的一条分集记录，无需读取附件或探测目标文件。"""
    if not Path(db).is_file():
        return []
    with closing(sqlite3.connect(Path(db).absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='series_objects'").fetchone():
            return []
        filters = ["scope=?", "kind='pin'"]
        values = [_scope(task, _absolute(task["target"]))]
        for key in ("show", "season", "episode"):
            if args.get(key) is not None and not (key == "show" and args[key] == ""):
                filters.append(f"json_extract(data,'$.{key}')=?")
                values.append(args[key] if key == "show" else int(args[key]))
        sql = ("SELECT data FROM series_objects WHERE " + " AND ".join(filters)
               + " GROUP BY json_extract(data,'$.show')")
        return [dict(json.loads(data), status="existing") for data, in conn.execute(sql, values)]


def previous(db: Path, task: dict, *, shows=None) -> list[dict]:
    target = _absolute(task["target"])
    if not Path(db).is_file():
        return []
    with closing(sqlite3.connect(db, timeout=10)) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_changes'").fetchone()
        if not exists:
            return []
        scope = _scope(task, target)
        pending = conn.execute("SELECT 1 FROM series_changes WHERE scope=? AND state='pending'", (scope,)).fetchone()
        transient = conn.execute("SELECT 1 FROM series_work WHERE scope=? AND transient=1", (scope,)).fetchone()
        if pending or transient:
            with _session(db, task):
                pass
        store = _Store(conn, scope, None, target)
        rows, image_states = [], {}
        with ExitStack() as stack:
            try:
                root = stack.enter_context(_directory(target))
            except FileNotFoundError:
                root = None
            for uid in store.pins.values():
                row = store.objects["pin", uid]
                if shows is not None and row["show"] not in shows:
                    continue
                attachments = []
                for name in sorted(store.attachments.get(uid, ())):
                    meta = store.objects["file", name]
                    attachments.append(dict(rel=meta["rel"], dest=name, target_identity=meta["sig"], **meta["source_sig"]))
                if not planner.in_scan_scope(row["rel"], task):
                    # 编号和目标归属仍需预留，单目录预览无需逐一核对其他目录的目标产物。
                    rows.append(dict(row, status="existing", canonical_uid=uid, attachments=attachments))
                    continue
                dest = Path(row["dest"])
                file = store.objects.get(("file", row["dest"]))
                try:
                    live = _signature_at(root, dest) if root is not None else None
                except (OSError, ValueError):
                    live = None
                sig = live if file and file["owner"] == uid and file["sig"] == live else None
                modified_hardlink = bool(file and file["owner"] == uid and live and live != file["sig"]
                                         and all(live[k] == file["sig"][k] == row[k] for k in ("dev", "ino")))
                protected = []
                for path in sorted(_art_names(dest, row["season"])):
                    if path not in image_states:
                        managed = store.objects.get(("file", str(path)))
                        owner = uid if path.parent == dest.parent else ""
                        try:
                            image_sig = _signature_at(root, path) if root is not None else None
                            image_states[path] = bool(image_sig and not (
                                managed and managed["kind"] == "art" and managed["owner"] == owner
                                and managed["sig"] == image_sig))
                        except (OSError, ValueError):
                            image_states[path] = True
                    if image_states[path]:
                        protected.append(str(path))
                rows.append(dict(row, status="existing", canonical_uid=uid, target_identity=sig, protected_art=protected,
                                 modified_hardlink=modified_hardlink,
                                 attachments=attachments))
        return rows


def previous_standalone(db: Path, task: dict) -> list[dict]:
    """读取本任务已提交的独立资料清单；恢复未完成事务由 previous 负责。"""
    if not Path(db).is_file():
        return []
    with closing(sqlite3.connect(Path(db).absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_objects'").fetchone():
            return []
        records = conn.execute("SELECT name,data FROM series_objects WHERE scope=? AND kind='file' "
                               "AND json_extract(data,'$.kind')='standalone' ORDER BY name",
                               (_scope(task, _absolute(task["target"])),))
        rows = []
        for name, raw in records:
            meta = json.loads(raw)
            rows.append(dict(rel=meta["rel"], dest=name, show=meta["show"], season=meta["season"],
                             source_root=meta.get("source_root", ""), target_identity=meta["sig"], **meta["source_sig"]))
        return rows


def previous_duplicates(db: Path, task: dict) -> list[dict]:
    """只读返回本任务已提交的副本登记；当前主片由 canonical_uid 与分集映射关联。"""
    if not Path(db).is_file():
        return []
    scope = _scope(task, _absolute(task["target"]))
    with closing(sqlite3.connect(Path(db).absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_objects'").fetchone():
            return []
        return [json.loads(raw) for raw, in conn.execute(
            "SELECT data FROM series_objects WHERE scope=? AND kind='duplicate' ORDER BY name", (scope,))]


def _xml(tag, values):
    root = ET.Element(tag)
    for key, val in values:
        ET.SubElement(root, key).text = str(val)
    return root


def _xml_bytes(root):
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    ET.fromstring(data)
    return data


def _check_cancel(cancelled):
    if cancelled and cancelled():
        raise InterruptedError("任务已取消")


def _copy(src, dest, cancelled):
    # Use an already-open regular file; a changed source path cannot redirect this copy.
    with os.fdopen(os.dup(src), "rb") as infile, dest.open("xb") as out:
        if os.fstat(src).st_size > shutil.disk_usage(dest.parent).free:
            raise OSError(errno.ENOSPC, "目标可用空间不足")
        while True:
            _check_cancel(cancelled)
            block = infile.read(1024 * 1024)
            if not block:
                break
            out.write(block)
        out.flush()
        os.fsync(out.fileno())


def _process(args, pass_fds, cancelled, timeout):
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                              pass_fds=pass_fds) as proc:
            until = time.monotonic() + timeout
            try:
                while proc.poll() is None:
                    _check_cancel(cancelled)
                    if time.monotonic() >= until:
                        raise TimeoutError("媒体处理超时")
                    try:
                        proc.wait(0.25)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            if proc.returncode:
                stderr.seek(max(0, stderr.tell() - 1200))
                raise ValueError(stderr.read().decode(errors="replace").strip() or "媒体处理失败")
            stdout.seek(0)
            return stdout.read(8 * 1024 * 1024)


def _probe(path, fds, cancelled):
    data = _process(["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_streams",
                     "-show_format", "-of", "json", str(path)], fds, cancelled, 30)
    return json.loads(data)


def _convert(src, tx, output, action, cancelled):
    path = Path("/proc/self/fd") / str(src)
    fds = (src, tx.fd)
    before = _probe(path, fds, cancelled)
    streams = before["streams"]
    if not any(s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic") for s in streams):
        raise ValueError("源文件没有可播放的视频轨")
    # MPEG program streams may carry only decoding timestamps on some packets. Matroska needs presentation
    # timestamps as well; FFmpeg can derive missing ones from the input without changing encoded frames.
    input_flags = ["-fflags", "+genpts"] if action == "remux" else []
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
               *input_flags, "-i", str(path), "-map", "0", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy"]
    if action == "transcode":
        command += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20", "-c:a", "aac", "-b:a", "192k"]
        for i, stream in enumerate(s for s in streams if s["codec_type"] == "video"):
            if stream.get("disposition", {}).get("attached_pic"):
                command += [f"-c:v:{i}", "copy"]
    _process(command + ["-n", str(output)], fds, cancelled, 24 * 3600)
    with output.open("rb") as completed:
        os.fsync(completed.fileno())
    after = _probe(output, fds, cancelled)
    def tracks(info):
        return sorted((s["codec_type"], bool(s.get("disposition", {}).get("attached_pic"))) for s in info["streams"])
    if tracks(before) != tracks(after):
        raise ValueError("转换前后轨道不一致")
    def duration(info):
        try:
            return float(info["format"]["duration"])
        except (ValueError, KeyError, TypeError):
            return None
    d1, d2 = duration(before), duration(after)
    if d1 and (not d2 or abs(d1 - d2) > max(2, d1 * 0.01)):
        raise ValueError("转换前后时长不一致")
    return dict(duration=d2, tracks=[s["codec_name"] for s in after["streams"]])


def _managed_file(tx, name, owner, staged, kind, old_sig):
    tx.file(name, staged, dict(owner=owner, kind=kind, run=tx.run), old_sig)


def _write_metadata(tx, name, owner, data, kind, available=()):
    name = str(name)
    prior = tx.current(name)
    live = _signature_at(tx.store.root, name)
    if live:
        if not prior or prior["sig"] != live or prior["owner"] not in (owner, *available):
            raise FileExistsError(f"已有非托管或已改动的文件：{name}")
        path = Path(name)
        with _directory(path.parent, start=tx.store.root) as parent:
            with os.fdopen(os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent), "rb") as old:
                if old.read(len(data) + 1) == data and prior["owner"] == owner:
                    return
    stage = tx.temp()
    with stage.open("xb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    _managed_file(tx, name, owner, stage, kind, live)


def _link_or_copy(src, parent, name, tx, dest, action, cancelled):
    if action in ("link", "link_copy"):
        try:
            os.link(name, dest.name, src_dir_fd=parent, dst_dir_fd=tx.fd, follow_symlinks=False)
            if _sig_at(tx.fd, dest.name) != _signature(os.fstat(src)):
                raise ValueError("链接期间来源已改变")
            return
        except OSError as exc:
            if action == "link" or exc.errno not in (errno.EXDEV, errno.EACCES, errno.EPERM, errno.EMLINK,
                                                      errno.ENOSYS, errno.EOPNOTSUPP):
                raise
    _copy(src, dest, cancelled)


def _open_file(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        _signature(os.fstat(fd))
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def _pin_for(store, row):
    rel = str(_relative(row["rel"]))
    old_rel = row.get("previous_rel") or rel
    uid = store.pins.get(old_rel)
    old = store.objects.get(("pin", uid))
    if old and old_rel != rel and rel in store.pins:
        raise ValueError("更名的来源与现有条目冲突")
    if row.get("previous_dest") and (not old or row["previous_dest"] != old["dest"]):
        raise ValueError("预览引用的目标映射已改变")
    if old and row.get("previous_identity") is not None and row["previous_identity"] != {k: old[k] for k in _SIG}:
        raise ValueError("预览引用的来源身份已改变")
    if not old and old_rel != rel:
        raise ValueError("更名前的来源映射已改变")
    return uid or store.title_uids.get(rel) or uuid.uuid4().hex, old


def _stage_owned(tx, path, meta, stage, cancelled):
    _stage_owned_from(tx.store.root, tx, path, meta, stage, cancelled)


def _stage_owned_from(root, tx, path, meta, stage, cancelled):
    with _directory(path.parent, start=root) as parent, _open_file(parent, path.name) as stream:
        if _signature(os.fstat(stream.fileno())) != meta["sig"]:
            raise ValueError(f"已发布文件在重排前改变：{path}")
        _link_or_copy(stream.fileno(), parent, path.name, tx, stage, "link_copy", cancelled)
        if _sig_at(parent, path.name) != meta["sig"]:
            raise ValueError(f"已发布文件在重排期间改变：{path}")


def _carry_sidecars(tx, uid, old_dest, dest, released, cancelled):
    for (kind, key), file in tx.store.objects.items():
        old = Path(key)
        if kind != "file" or file["owner"] != uid or file["kind"] not in ("subtitle", "art"):
            continue
        if old.parent != old_dest.parent or not old.name.startswith(old_dest.stem):
            continue
        new = dest.with_name(dest.stem + old.name[len(old_dest.stem):])
        if new == old or tx.ops.get(str(new), {}).get("stage") or not _signature_at(tx.store.root, old):
            continue
        live = _signature_at(tx.store.root, new)
        current = tx.current(new)
        if live and (not current or current["owner"] not in released or current["sig"] != live):
            raise FileExistsError(f"重排目标已被占用：{new}")
        stage = tx.temp()
        _stage_owned(tx, old, file, stage, cancelled)
        tx.file(new, stage, dict(file, run=tx.run), live)


def _prepare_episode(tx, root, row, uid, old, released, cancelled):
    rel, dest = _relative(row["rel"]), _relative(row["dest"])
    if len(dest.parts) != 3 or dest.parts[0].startswith("."):
        raise ValueError("目标不是有效的剧／季／集路径")
    expected = {key: row[key] for key in _SIG}
    prior_duplicate = tx.store.objects.get(("duplicate", str(rel)))
    if prior_duplicate and _active_duplicate(tx.store, root, row, expected, prior_duplicate, cancelled):
        raise ValueError("该来源仍是已登记的重复副本，请重新扫描核对关联的分集")
    approved = row.get("retry_assets") if tx.retry_only else None
    if tx.retry_only and (not isinstance(approved, dict) or
                          (old and any(row.get(k) != old.get(k) for k in ("dest", "show", "season", "episode")))):
        raise ValueError("重试预览资产或原映射已改变，请重新扫描")
    action = row["action"]
    if action not in {"link", "copy", "link_copy", "remux", "transcode"}:
        raise ValueError("未知的写入策略")
    replaced = old and any(old.get(key) != row[key] for key in _SIG)
    if replaced and not (row.get("replace_confirmed") and row.get("previous_rel") == old["rel"]
                         and row.get("previous_dest") == old["dest"]
                         and row.get("previous_identity") == {k: old[k] for k in _SIG}):
        raise ValueError("源文件已被替换，需重新确认")
    if old and old["dest"] != str(dest) and row.get("previous_dest") != old["dest"]:
        raise ValueError("原有集号已冻结，需确认重新排列")
    with _directory(rel.parent, start=root) as parent, _open_file(parent, rel.name) as inp:
        if _signature(os.fstat(inp.fileno())) != expected or _sig_at(parent, rel.name) != expected:
            raise ValueError("源文件在预览后已改变")
        live = _signature_at(tx.store.root, dest)
        current = tx.current(dest)
        if live and (not current or current["sig"] != live or current["owner"] not in {uid, *released}):
            raise FileExistsError(f"目标视频不属于本任务或已改变：{dest}")
        need_media = not live or current["owner"] != uid or replaced
        pin = {k: row[k] for k in _ROW_KEYS if k in row}
        if old and "conversion" in old:
            pin["conversion"] = old["conversion"]
        if need_media:
            if approved is not None and not (approved.get("media") or (replaced and row.get("replace_confirmed"))):
                raise ValueError("视频目标在重试预览后已改变，请重新扫描")
            stage = tx.temp(dest.suffix)
            old_media = tx.current(old["dest"]) if old and not replaced and old["dest"] != str(dest) else None
            if old_media and _signature_at(tx.store.root, old["dest"]) == old_media["sig"]:
                _stage_owned(tx, Path(old["dest"]), old_media, stage, cancelled)
            elif action in ("remux", "transcode"):
                pin["conversion"] = _convert(inp.fileno(), tx, stage, action, cancelled)
            else:
                _link_or_copy(inp.fileno(), parent, rel.name, tx, stage, action, cancelled)
                if _sig_at(tx.fd, stage.name)["size"] != expected["size"]:
                    raise ValueError("输出大小不匹配")
            _managed_file(tx, dest, uid, stage, "media", live)
        nfo = _xml("episodedetails", [("title", row["title"]), ("showtitle", row["show"]),
                                      ("season", row["season"]), ("episode", row["episode"])])
        runtime = pin.get("conversion", {}).get("duration") or pin.get("duration")
        if runtime:
            ET.SubElement(nfo, "runtime").text = str(max(1, round(runtime / 60)))
        ET.SubElement(nfo, "uniqueid", type="localseriesorganizer").text = uid
        if approved is None or str(dest.with_suffix(".nfo")) in approved.get("nfo", ()):
            _write_metadata(tx, dest.with_suffix(".nfo"), uid, _xml_bytes(nfo), "nfo", released)
        reviewed_subs = ({sub["dest"]: sub for sub in approved.get("subtitles", ())}
                         if approved is not None else None)
        matches = []
        names = os.listdir(parent) if reviewed_subs is None or reviewed_subs else ()
        for name in sorted(names):
            if not name.startswith(rel.stem + ".") or Path(name).suffix.lower() not in _SUBTITLES:
                continue
            # If another video has a longer matching basename, the subtitle belongs to that video.
            matches.append(name)
        siblings = {Path(n).stem for n in names if Path(n).suffix.lower() == rel.suffix.lower()}
        for name in matches:
            if any(len(stem) > len(rel.stem) and name.startswith(stem + ".") for stem in siblings):
                continue
            target = dest.parent / (dest.stem + name[len(rel.stem):])
            reviewed = None
            if reviewed_subs is not None:
                reviewed = reviewed_subs.pop(str(target), None)
                if reviewed is None:
                    continue
                if (reviewed["rel"] != str(rel.parent / name)
                        or _sig_at(parent, name) != {key: reviewed[key] for key in _SIG}):
                    raise ValueError(f"字幕来源在重试预览后已改变：{name}")
            subtitle = tx.current(target)
            target_sig = _signature_at(tx.store.root, target)
            if target_sig:
                if not subtitle or subtitle["sig"] != target_sig or subtitle["owner"] not in {uid, *released}:
                    raise FileExistsError(f"已有非托管字幕：{target}")
                if subtitle["owner"] == uid and not replaced:
                    continue
            with _open_file(parent, name) as sub:
                stage = tx.temp()
                identity = _signature(os.fstat(sub.fileno()))
                _copy(sub.fileno(), stage, cancelled)
                if _sig_at(parent, name) != identity or (reviewed and identity != {key: reviewed[key] for key in _SIG}):
                    raise ValueError("字幕在复制时发生变化")
                if tx.independent or reviewed:
                    tx.subtitle_sources[rel.parent / name] = identity
                tx.file(target, stage, dict(owner=uid, kind="subtitle", run=tx.run,
                                           rel=str(rel.parent / name), source_sig=identity,
                                           source_root=tx.store.source), target_sig)
        if reviewed_subs:
            raise ValueError("已确认字幕的来源缺失或归属发生变化，请重新扫描")
        if old and old["dest"] != str(dest) and not replaced:
            _carry_sidecars(tx, uid, Path(old["dest"]), dest, released, cancelled)
        if _sig_at(parent, rel.name) != expected:
            raise ValueError("发布期间源文件已改变")
    if prior_duplicate:
        tx.change("duplicate", str(rel), None)
    if (not old or any(pin.get(k) != old.get(k) for k in pin) or need_media
            or (old.get("source_root") and old["source_root"] != tx.store.source)):
        # 记录本次核实的源目录。未变化的旧映射不为了补字段而重复写入。
        tx.change("pin", uid, dict(pin, run=tx.run, source_root=tx.store.source))
    return need_media


def _shows(store, run, selected, result, keep_backups=True, *, allowed=None):
    if allowed is not None:
        selected = {name: title for name, title in selected.items() if name in {p.parts[0] for p in allowed}}
        if not selected:
            return
    shows = {folder: [] for folder in selected}
    for (kind, uid), row in store.objects.items():
        if kind != "pin":
            continue
        dest = Path(row["dest"])
        if dest.parts[0] not in selected:
            continue
        media = store.objects.get(("file", row["dest"]))
        try:
            live = _signature_at(store.root, dest)
        except (OSError, ValueError) as exc:
            result["errors"].append(f"{dest} · 已排除无法核实的旧目标：{exc}")
            continue
        if not media or live != media["sig"]:
            continue
        shows[dest.parts[0]].append(row)
    for folder, rows in shows.items():
        try:
            with closing(_Transaction(store, run, keep_backups)) as tx:
                nfo_path = Path(folder) / "tvshow.nfo"
                if not rows and (not tx.current(nfo_path) or not _signature_at(store.root, nfo_path)):
                    continue
                ids = {(int(r["season"]), int(r["episode"])) for r in rows}
                series = _xml("tvshow", [("title", selected[folder]), ("episode", len(ids))])
                seasons = {}
                for row in rows:
                    seasons[int(row["season"])] = (row.get("season_name") or f"Season {row['season']}",
                                                   Path(row["dest"]).parent)
                for number, (name, season_dir) in sorted(seasons.items()):
                    ET.SubElement(series, "namedseason", number=str(number)).text = name
                    season = _xml("season", [("title", name), ("seasonnumber", number)])
                    if allowed is None or season_dir / "season.nfo" in allowed:
                        _write_metadata(tx, season_dir / "season.nfo", "", _xml_bytes(season), "shared")
                if allowed is None or nfo_path in allowed:
                    _write_metadata(tx, nfo_path, "", _xml_bytes(series), "shared")
                tx.commit()
        except (ValueError, OSError, RuntimeError) as exc:
            result["errors"].append(f"{folder} · 剧季元数据：{exc}")


def _art_names(dest, season):
    folder = Path(dest.parts[0])
    return {folder / "poster.jpg", folder / "fanart.jpg", folder / f"season{int(season):02}-poster.jpg",
            folder / f"season{int(season):02}-fanart.jpg", dest.with_name(dest.stem + "-thumb.jpg")}


def _image_target(store, row):
    uid = store.pins.get(row["rel"])
    pin = store.objects.get(("pin", uid))
    if not pin or pin["dest"] != row["dest"]:
        raise ValueError("该集的发布映射已改变")
    media = store.objects.get(("file", pin["dest"]))
    if not media or media["owner"] != uid or _signature_at(store.root, pin["dest"]) != media["sig"]:
        raise ValueError("目标视频身份已改变")
    dest = _relative(pin["dest"])
    return uid, dest, _art_names(dest, pin["season"])


def protected_image(store, name, live, owner=""):
    prior = store.objects.get(("file", str(name)))
    return live is not None and not (prior and prior["kind"] == "art" and prior["sig"] == live and prior["owner"] == owner)


def _stage_image(tx, target, name, local, replace):
    uid, dest, allowed = target
    rel = _relative(name)
    if rel not in allowed:
        raise ValueError("图片路径与已发布节目不匹配")
    owner = uid if rel.parent == dest.parent else ""
    live = _signature_at(tx.store.root, rel)
    if protected_image(tx.store, rel, live, owner):
        return "skipped"
    if live and not replace:
        return "existing"
    local = _absolute(local)
    with _directory(local.parent) as parent, _open_file(parent, local.name) as src:
        if not os.fstat(src.fileno()).st_size:
            raise ValueError("图片为空")
        stage = tx.temp()
        _copy(src.fileno(), stage, None)
    _managed_file(tx, rel, owner, stage, "art", live)
    return "written"


def _images(store, row, run, files, replace, together=False):
    result = _summary()
    target = _image_target(store, row)
    groups = [files] if together else ((name,) for name in files)
    for group in groups:
        name = row["dest"]
        try:
            with closing(_Transaction(store, run)) as tx:
                for name in group:
                    state = _stage_image(tx, target, name, files[name], replace)
                    if state != "written":
                        result[state] += 1
                tx.commit()
                result["written"] += len(tx.ops)
        except (OSError, RuntimeError, ValueError) as exc:
            result["failed"] += 1
            result["errors"].append(f"{name} · {exc}")
    return result


def cover_seasons(store, shows, season):
    """每季找到一个仍属本任务的视频即停止探测该季，缺失视频可以由同季其他集佐证。"""
    series = defaultdict(dict)
    for uid in store.pins.values():
        row = store.objects["pin", uid]
        show, number = row["show"], row["season"]
        if show not in shows or (season is not None and number != int(season)) or number in series[show]:
            continue
        try:
            target = _image_target(store, row)
        except (OSError, ValueError):
            continue
        series[show][number] = row, target
    return series


def install_cover_batch(store, run, files, cancelled, verify):
    """整剧的横竖图及季海报共用一次可撤销的提交。"""
    with closing(_Transaction(store, run)) as tx:
        for name, (target, local) in files.items():
            _check_cancel(cancelled)
            if _stage_image(tx, target, name, local, True) != "written":
                raise ValueError(f"封面归属在确认后发生变化：{name}")
        _check_cancel(cancelled)
        parent = _relative(next(iter(tx.ops))).parent if len(tx.ops) > 1 else None
        tx.commit(verify_install=verify, shared_parent=parent)
        return {name: op["new"] for name, op in tx.ops.items()}


def install_art(db: Path, task: dict, row: dict, run_id: str, files: dict, replace=False, *, together=False) -> dict:
    with _session(db, task) as store:
        return _images(store, row, run_id, files, replace, together)


def _art_callback(store, task, row, run_id, artwork):
    with tempfile.TemporaryDirectory() as work:
        base = Path(work)
        files = artwork(task, row, _absolute(task["source"]) / row["rel"], store.target / row["dest"], base) or {}
        for path in files.values():
            candidate = Path(path)
            if not candidate.is_absolute() or candidate.resolve().parent != candidate.parent or base not in candidate.parents:
                raise ValueError("图片生成器返回的文件不在本次临时目录")
        return _images(store, row, run_id, files, False)["errors"]


def _season_key(row):
    return Path(row["dest"]).parts[0], int(row["season"])


def _complete_season_moves(store, prepared):
    """在完整台账上找出同剧中没有拆分、合并或遗留分集的一对一季迁移。"""
    replacements = {uid: row for row, uid, old in prepared if old}
    if not any(old and _season_key(old) != _season_key(row) for row, _, old in prepared):
        return []
    outgoing, incoming = defaultdict(set), defaultdict(set)
    old_dirs, new_dirs = defaultdict(set), defaultdict(set)
    titles, changed_show = {}, set()
    for uid in store.pins.values():
        old = store.objects["pin", uid]
        new = replacements.get(uid, old)
        src, dst = _season_key(old), _season_key(new)
        outgoing[src].add(dst)
        incoming[dst].add(src)
        old_dirs[src].add(Path(old["dest"]).parent)
        new_dirs[dst].add(Path(new["dest"]).parent)
        titles[dst] = new.get("season_name") or f"Season {dst[1]}"
        if old["show"] != new["show"] or src[0] != dst[0]:
            changed_show.update((src, dst))
    moves, visited = [], set()
    for src, targets in list(outgoing.items()):
        if src in visited or targets == {src}:
            continue
        component, pending = set(), [src]
        while pending:
            key = pending.pop()
            if key not in component:
                component.add(key)
                pending.extend(outgoing.get(key, ()))
                pending.extend(incoming.get(key, ()))
        visited.update(component)
        if (component & changed_show or any(len(outgoing[k]) > 1 or len(incoming[k]) > 1
                                             or len(old_dirs[k]) > 1 or len(new_dirs[k]) > 1 for k in component)):
            continue
        for key in sorted(component):
            if outgoing[key]:
                dst, = outgoing[key]
                moves.append((key, dst, next(iter(old_dirs[key])), next(iter(new_dirs[dst])), titles[dst]))
    return moves


def _season_picture(key, kind):
    folder, number = key
    return Path(folder) / f"season{number:02}-{kind}.jpg"


def _season_signature(root, path):
    """同时核对实际季资源与媒体库视为等价的文件名。"""
    try:
        with _directory(path.parent, start=root) as fd:
            aliases = [name for name in os.listdir(fd) if name != path.name and planner.normal(name) == planner.normal(path.name)]
            if aliases:
                raise FileExistsError(f"季资源存在等价名称：{path.parent / aliases[0]}")
            return _sig_at(fd, path.name)
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as exc:
        raise ValueError(f"无法核对季资源 {path}：{exc}") from exc


def _verify_season_assets(root, expected):
    for name, signature in expected.items():
        if _season_signature(root, Path(name)) != signature:
            raise ValueError(f"季资源在操作后已改变，请核对：{name}")


def _season_asset(tx, path, kind, source):
    """确认季资源为本任务托管；尚无旧季的目标位置必须为空。"""
    record = tx.current(path)
    live = _season_signature(tx.store.root, path)
    if record is None and live is None:
        return None
    if not source or not record or record["kind"] != kind or record["owner"] or live != record["sig"]:
        raise FileExistsError(f"季资源未登记、已被修改或目标被占用：{path}")
    return live


def _guard_standalone_seasons(store, affected, ignore_run=None):
    """保留依赖当前季编号的独立资料，并告知可撤销的登记批次。"""
    if affected:
        for (kind, name), meta in store.objects.items():
            if (kind == "file" and meta["kind"] == "standalone" and meta["run"] != ignore_run
                    and (Path(name).parts[0], meta["season"]) in affected):
                raise ValueError(f"季映射仍有独立资料 {name}，请先核对或撤销资料批次 {meta['run']}")


def _stage_season_moves(tx, moves, cancelled):
    """先保留各原季封面，再与媒体在同一事务交换或迁至空季，按新季号生成 NFO。"""
    if not moves:
        return
    sources = {p for src, _, directory, _, _ in moves for p in (_season_picture(src, "poster"), _season_picture(src, "fanart"), directory / "season.nfo")}
    targets = {p for _, dst, _, directory, _ in moves for p in (_season_picture(dst, "poster"), _season_picture(dst, "fanart"), directory / "season.nfo")}
    if len(sources) != 3 * len(moves) or len(targets) != 3 * len(moves):
        raise ValueError("多个季共用同一元数据目录，请核对季映射")
    live = {p: _season_asset(tx, p, "art" if p.suffix == ".jpg" else "shared", p in sources)
            for p in sorted(sources | targets)}
    tx.season_assets = {str(path): sig for path, sig in live.items()}
    for path in sorted(sources - targets):
        if live[path]:
            tx.file(path, None, None, live[path])
    for src, dst, _, directory, title in moves:
        _check_cancel(cancelled)
        for kind in ("poster", "fanart"):
            old, new = _season_picture(src, kind), _season_picture(dst, kind)
            if live[old]:
                stage = tx.temp()
                _stage_owned(tx, old, tx.current(old), stage, cancelled)
                _managed_file(tx, new, "", stage, "art", live[new])
            elif live[new]:
                tx.file(new, None, None, live[new])
        nfo = _xml("season", [("title", title), ("seasonnumber", dst[1])])
        _write_metadata(tx, directory / "season.nfo", "", _xml_bytes(nfo), "shared")
        tx.season_moves.append([src[0], src[1], dst[1]])


def _batch(store, root, rows, run_id, cancelled, transaction=None):
    prepared = []
    moved = set()
    for row in rows:
        uid, old = _pin_for(store, row)
        if transaction and transaction.independent and (old or any(entry[0]["rel"] == row["rel"] for entry in prepared)):
            raise ValueError("批次中的来源已有映射或重复")
        prepared.append((row, uid, old))
        if old and old["dest"] != row["dest"]:
            moved.add(uid)
        if old and old["rel"] != row["rel"] and _signature_at(root, old["rel"]) is not None:
            raise ValueError("更名前的来源仍存在")
    destinations = {row["dest"].casefold() for row in rows}
    if len(destinations) != len(rows):
        raise ValueError("多个来源尝试发布到同一目标")
    # Freeze even missing media pins, so another episode cannot take an absent episode's name or number.
    owners = {uid for _, uid, _ in prepared}
    numbers = {(str(row["show"]).casefold(), int(row["season"]), int(row["episode"])) for row in rows}
    if len(numbers) != len(rows):
        raise ValueError("剧、季、集编号有重复")
    for (kind, key), pin in store.objects.items():
        if kind != "pin" or key in owners:
            continue
        if (pin["dest"].casefold() in destinations or
                (pin["show"].casefold(), int(pin["season"]), int(pin["episode"])) in numbers):
            raise ValueError("目标或季集编号已被其他条目占用")
    with closing(transaction or _Transaction(store, run_id)) as tx:
        if moved:
            seasons = _complete_season_moves(store, prepared)
            _guard_standalone_seasons(store, {key for src, dst, *_ in seasons for key in (src, dst)})
            _stage_season_moves(tx, seasons, cancelled)
            for (kind, name), meta in store.objects.items():
                if kind != "file" or meta["owner"] not in moved or meta["kind"] == "attachment":
                    continue
                live = _signature_at(store.root, name)
                if live and meta["sig"] != live:
                    raise FileExistsError(f"重排涉及已手工更改的文件：{name}")
                if live:
                    tx.file(name, None, None, live)
                else:
                    tx.change("file", name, None)
        written = 0
        for row, uid, old in prepared:
            _check_cancel(cancelled)
            if _prepare_episode(tx, root, row, uid, old, moved, cancelled):
                written += 1
                if tx.retry_only:
                    tx.written_media.add(row["rel"])
            if tx.independent:
                tx.boundaries.append((len(tx.ops), len(tx.changes)))
        # Recheck all sources after the last file has been staged, particularly for a multi-episode reorder.
        for row in rows:
            if _signature_at(root, row["rel"]) != {k: row[k] for k in _SIG}:
                raise ValueError("来源在发布准备期间已改变")
        for path, signature in tx.subtitle_sources.items():
            if _signature_at(root, path) != signature:
                raise ValueError(f"字幕在批次准备期间已改变：{path}")
        _check_cancel(cancelled)
        _verify_season_assets(tx.store.root, tx.season_assets)
        _check_cancel(cancelled)
        tx.prepared_count = written
        tx.commit()
        affected = {}
        for row, uid, old in prepared:
            if old:
                affected[Path(old["dest"]).parts[0]] = old["show"]
            affected[Path(row["dest"]).parts[0]] = row["show"]
        return written, affected


def _attachment_owner(store, root, row):
    """Verify the published video and its source against the reviewed episode."""
    uid = store.pins.get(row["rel"])
    pin = store.objects.get(("pin", uid))
    media = store.objects.get(("file", row["dest"]))
    expected = {key: row[key] for key in _SIG}
    if (not pin or pin["dest"] != row["dest"] or any(pin[key] != expected[key] for key in _SIG)
            or not media or media["kind"] != "media" or media["owner"] != uid
            or _signature_at(store.root, row["dest"]) != media["sig"]
            or _signature_at(root, row["rel"]) != expected):
        raise ValueError("附件所属集的来源或发布目标已改变")
    return uid


def _publish_attachment(tx, root, row, item, old_name, transfer, cancelled):
    """Install or rebind one source document and journal its old and new names together."""
    episode, media = _relative(row["rel"]), _relative(row["dest"])
    source, dest = _relative(item["rel"]), _relative(item["dest"])
    name, reason = attachment_destination(media, source)
    if reason:
        raise ValueError(reason)
    if source.parent != episode.parent or source == episode or str(dest) != name:
        raise ValueError("附件来源或目标与所属集不匹配")
    if transfer not in ("link", "link_copy", "copy"):
        raise ValueError("未知的附件传输方式")
    expected = {key: item[key] for key in _SIG}
    uid = _attachment_owner(tx.store, root, row)
    with _directory(source.parent, start=root) as parent, _open_file(parent, source.name) as stream:
        if _signature(os.fstat(stream.fileno())) != expected or _sig_at(parent, source.name) != expected:
            raise ValueError("附件来源在预览后已改变")
        old = tx.current(old_name) if old_name else None
        old_sig = _signature_at(tx.store.root, old_name) if old else None
        if old_sig and old_sig != old["sig"]:
            raise FileExistsError(f"已发布附件已被修改：{old_name}")
        live = old_sig if str(dest) == old_name else _signature_at(tx.store.root, dest)
        if str(dest) != old_name and (live or tx.current(dest)):
            raise FileExistsError(f"附件目标已被占用：{dest}")
        with _directory(dest.parent, start=tx.store.root) as folder:
            normalized = unicodedata.normalize("NFKC", dest.name).casefold()
            if any(name != dest.name and unicodedata.normalize("NFKC", name).casefold() == normalized
                   for name in os.listdir(folder)):
                raise FileExistsError(f"存在等价名称的附件目标：{dest}")
        if item.get("previous_rel"):
            previous = _relative(item["previous_rel"])
            old_episode = _relative(row.get("previous_rel") or row["rel"])
            if (not live or old["owner"] != uid or old["rel"] != str(previous) or old["source_sig"] != expected
                    or previous.name != source.name or previous.parent != old_episode.parent
                    or old_episode.parent == episode.parent or row.get("previous_dest") != row["dest"]
                    or row.get("previous_identity") != {key: row[key] for key in _SIG}
                    or _signature_at(root, previous) is not None or _signature_at(root, old_episode) is not None):
                raise ValueError("附件更名前的来源、身份或所属集无法唯一核实")
            _check_cancel(cancelled)
            _attachment_owner(tx.store, root, row)
            if _sig_at(parent, source.name) != expected or _signature_at(tx.store.root, dest) != old["sig"]:
                raise ValueError("更名期间附件来源或目标已改变")
            tx.change("file", str(dest), dict(old, run=tx.run, rel=str(source), source_root=tx.store.source))
            tx.commit()
            return True
        if live and old["owner"] == uid and old["source_sig"] == expected:
            return False
        stage = tx.temp()
        _link_or_copy(stream.fileno(), parent, source.name, tx, stage, transfer, cancelled)
        if _sig_at(parent, source.name) != expected or _sig_at(tx.fd, stage.name)["size"] != expected["size"]:
            raise ValueError("附件来源在发布期间已改变")
        if old and old_name != str(dest):
            if old_sig:
                tx.file(old_name, None, None, old_sig)
            else:
                tx.change("file", old_name, None)
        tx.file(dest, stage, dict(owner=uid, kind="attachment", run=tx.run, rel=str(source),
                                  source_sig=expected, source_root=tx.store.source), live)
        _check_cancel(cancelled)
        _attachment_owner(tx.store, root, row)
        tx.commit()
        return True


def _unique_move_identities(store, root, rows, task, cancelled):
    """Recount reviewed move candidates once, inside the pinned source root, without probing media."""
    wanted = set()
    for row in rows:
        for item in row["attachments"]:
            if item.get("previous_rel"):
                wanted.update((("video", planner.identity(row)), ("material", planner.identity(item))))
    if not wanted:
        return set()
    registered = Counter()
    for (kind, _), item in store.objects.items():
        if kind == "pin":
            registered["video", planner.identity(item)] += 1
        elif kind == "file" and item["kind"] == "attachment":
            registered["material", planner.identity(item["source_sig"])] += 1
    signatures = {sig for _, sig in wanted}
    present = Counter()
    extensions = planner.video_extensions(task)

    def scan_error(exc):
        raise exc

    for _, dirs, files, fd in os.fwalk(".", dir_fd=root, onerror=scan_error, follow_symlinks=False):
        _check_cancel(cancelled)
        dirs[:] = [name for name in dirs if planner.source_directory_kind(name) == "directory"]
        for name in files:
            _check_cancel(cancelled)
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            sig = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
            if sig in signatures and stat.S_ISREG(st.st_mode):
                present[planner.source_file_kind(Path(name), extensions), sig] += 1
    return {key for key in wanted if present[key] == registered[key] == 1}


def _attachments(store, root, rows, task, run, cancelled, result):
    if not rows:
        return
    paths = {meta["rel"]: name for (kind, name), meta in store.objects.items()
             if kind == "file" and meta["kind"] == "attachment"}
    standalone, standalone_identities = _registered_materials(store, ("standalone",))
    try:
        unique = _unique_move_identities(store, root, rows, task, cancelled)
        scan_error = ""
    except (OSError, ValueError) as exc:
        unique, scan_error = set(), str(exc)
    for row in rows:
        for item in row.get("attachments", []):
            if cancelled and cancelled():
                return
            try:
                with closing(_Transaction(store, run)) as tx:
                    old_rel = item.get("previous_rel") or item["rel"]
                    registered = standalone.get(item["rel"]) or standalone.get(old_rel)
                    if registered:
                        raise ValueError(f"原资料已独立登记于 {'、'.join(sorted(registered))}，请先核对或撤销")
                    _verify_material_aliases(store, root, item, standalone_identities[planner.identity(item)])
                    if old_rel != item["rel"]:
                        if item["rel"] in paths:
                            raise ValueError("附件新来源已被其他清单条目使用")
                        if scan_error:
                            raise ValueError(f"无法核对更名前后的唯一来源：{scan_error}")
                        if ("video", planner.identity(row)) not in unique or ("material", planner.identity(item)) not in unique:
                            raise ValueError("更名前后的附件或所属集身份不唯一")
                    written = _publish_attachment(tx, root, row, item, paths.get(old_rel),
                                                  task.get("transfer", "link"), cancelled)
            except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as exc:
                result["attachments_failed"] += 1
                result["errors"].append(f"{item.get('rel', row['rel'])} · 附件：{exc}")
            else:
                paths.pop(old_rel, None)
                paths[item["rel"]] = item["dest"]
                result["attachments_written" if written else "attachments_existing"] += 1


def _material_signature(root, path):
    """逐层核对目录和文件的等价名称，以目录描述符拒绝符号链接。"""
    with ExitStack() as stack:
        parent = root
        for index, part in enumerate(path.parts):
            folded = planner.normal(part)
            if any(name != part and planner.normal(name) == folded for name in os.listdir(parent)):
                raise FileExistsError(f"资料路径含等价名称：{path}")
            if index == len(path.parts) - 1:
                return _sig_at(parent, part)
            try:
                parent = stack.enter_context(_directory(Path(part), start=parent))
            except FileNotFoundError:
                return None


def _standalone_paths(item, media_dirs, extensions):
    """核对资料类型、剧季前缀及从源路径原样保留的非空后缀。"""
    source, dest = _relative(item["rel"]), _relative(item["dest"])
    show, season = item["show"], item["season"]
    if not isinstance(show, str) or not show.strip() or (season is not None and (type(season) is not int or season < 0)):
        raise ValueError("独立资料所属剧名或季号无效")
    if (planner.source_file_kind(source, extensions) != "material"
            or any(planner.source_directory_kind(part) != "directory" for part in source.parts[:-1])):
        raise ValueError("该来源不属于可整理的普通资料")
    prefix = Path(planner.safe_component(show, 100))
    if planner.source_directory_kind(prefix.name) != "directory":
        raise ValueError(f"独立资料目标剧目录为系统或保留目录：{prefix}")
    if season is not None:
        prefix /= f"Season {season:02d}"
        if planner.normal(str(prefix)) not in media_dirs:
            raise ValueError(f"目标季尚无已登记分集，无法确认独立资料归属：{prefix}")
    elif any(planner.normal(str(parent)) in media_dirs for parent in dest.parents):
        raise ValueError(f"未归季的独立资料与媒体季目录重叠：{dest}")
    if prefix not in dest.parents:
        raise ValueError(f"独立资料目标不属于所选剧季：{dest}")
    suffix = dest.relative_to(prefix).parts
    if source.parts[-len(suffix):] != suffix:
        raise ValueError(f"独立资料目标未保留原始路径和文件名：{dest}")
    return source, dest


def _verify_standalone_season(store, item, media_dirs):
    """仅核查被请求季的媒体，复用该季的首个有效成员并跳过已失效的记录。"""
    season = item["season"]
    if season is None:
        return
    folder = Path(planner.safe_component(item["show"], 100)) / f"Season {season:02d}"
    candidates = media_dirs[planner.normal(str(folder))]
    while candidates:
        uid = candidates[0]
        pin = store.objects["pin", uid]
        media = store.objects.get(("file", pin["dest"]))
        if (pin["show"] == item["show"] and pin["season"] == season and media
                and media["kind"] == "media" and media["owner"] == uid):
            try:
                if _signature_at(store.root, pin["dest"]) == media["sig"]:
                    return
            except (OSError, ValueError):
                pass
        candidates.popleft()
    raise ValueError(f"目标季无身份相符的已发布视频，无法确认独立资料归属：{folder}")


def _publish_standalone(tx, root, item, source, dest, registered, transfer, cancelled, media_dirs):
    """独立资料仅首次发布；再次执行时复核同源、同目标和两端文件身份。"""
    expected = {key: item[key] for key in _SIG}
    _verify_standalone_season(tx.store, item, media_dirs)
    if _material_signature(root, source) != expected:
        raise ValueError("资料来源在预览后已改变")
    prior = tx.current(dest)
    live = _material_signature(tx.store.root, dest)
    if registered:
        if registered != {str(dest)}:
            raise ValueError(f"原资料已登记于 {'、'.join(sorted(registered))}，请核对新目标 {dest}")
        if (not prior or prior["kind"] != "standalone" or prior["source_root"] != tx.store.source
                or prior["source_sig"] != expected or prior["rel"] != str(source)
                or prior["season"] != item["season"] or prior["show"] != item["show"]
                or not live or prior["sig"] != live):
            raise ValueError(f"原资料登记、所属剧季或文件身份已改变，请核对 {dest}")
        return False
    if live or prior or item.get("status") == "existing":
        raise FileExistsError(f"资料目标已被占用或原登记已改变：{dest}")
    if transfer not in ("link", "copy", "link_copy"):
        raise ValueError("未知的资料传输方式")
    with _directory(source.parent, start=root) as parent, _open_file(parent, source.name) as stream:
        if _signature(os.fstat(stream.fileno())) != expected:
            raise ValueError("资料来源在打开时已改变")
        stage = tx.temp()
        _link_or_copy(stream.fileno(), parent, source.name, tx, stage, transfer, cancelled)
        staged = _sig_at(tx.fd, stage.name)
        if staged["size"] != expected["size"] or _material_signature(root, source) != expected:
            raise ValueError("资料来源在发布期间已改变")
        if _material_signature(tx.store.root, dest) is not None:
            raise FileExistsError(f"资料目标在发布期间已改变：{dest}")
        meta = dict(kind="standalone", owner="standalone-" + uuid.uuid4().hex, rel=str(source),
                    source_sig=expected, source_root=tx.store.source, show=item["show"], season=item["season"],
                    run=tx.run, action=transfer)
        tx.file(dest, stage, meta, None)
        _check_cancel(cancelled)

        def verify_install():
            _verify_standalone_season(tx.store, item, media_dirs)
            if _material_signature(root, source) != expected or _material_signature(tx.store.root, dest) != staged:
                raise ValueError(f"独立资料在安装时已改变：{dest}")

        tx.commit(verify_install=verify_install)
    return True


def _registered_materials(store, kinds):
    """按源路径和源文件身份索引已托管的资料，用于检测重复登记及疑似更名。"""
    registered, identities = defaultdict(set), defaultdict(set)
    for (kind, name), meta in store.objects.items():
        if kind == "file" and meta["kind"] in kinds:
            registered[meta["rel"]].add(name)
            identities[planner.identity(meta["source_sig"])].add((meta.get("source_root") or store.source, meta["rel"]))
    return registered, identities


def _verify_material_aliases(store, root, item, candidates):
    """具有同一身份的旧来源须仍是可区分的实际路径，以防更名后重复登记。"""
    for source_root, old_rel in candidates:
        if old_rel == item["rel"] and source_root == store.source:
            continue
        expected = {key: item[key] for key in _SIG}
        try:
            if source_root == store.source:
                live = _material_signature(root, _relative(old_rel))
            else:
                with _directory(_absolute(source_root)) as fd:
                    live = _material_signature(fd, _relative(old_rel))
        except FileNotFoundError:
            live = None
        if live != expected:
            raise ValueError(f"同一文件身份的已登记来源 {old_rel} 已改变或消失，请核对资料归属")


def _asset_interrupted(store, tx, result, item, success, failure, label):
    """依提交日志区分已提交与未提交的条目；需要恢复时停止后续发布。"""
    work = getattr(tx, "work", None)
    if not work:
        return False
    scope = store.scope
    durable = store.conn.execute("SELECT 1 FROM series_changes WHERE scope=? AND work=? AND state='done'",
                                 (scope, work)).fetchone()
    pending = store.conn.execute("SELECT 1 FROM series_changes WHERE scope=? AND state='pending' LIMIT 1",
                                 (scope,)).fetchone()
    transient = store.conn.execute("SELECT 1 FROM series_work WHERE scope=? AND transient=1 LIMIT 1",
                                   (scope,)).fetchone()
    if durable or pending or transient:
        result[success if durable else failure] += 1
        result["recovery_failed"] = True
        result["errors"].append(f"{item['rel']} · {label}事务{'已提交' if durable else '未提交'}，恢复未完成，停止发布")
        return True
    return False


def _standalone_files(store, root, items, task, run, cancelled, result, blocked, on_progress, offset):
    """逐份提交独立资料，普通冲突仅影响相应资料。"""
    if not items:
        return
    registered, identities = _registered_materials(store, ("attachment", "standalone"))
    shows = defaultdict(set)
    for (kind, name), meta in store.objects.items():
        if kind == "pin" or (kind == "file" and meta["kind"] == "standalone"):
            path = Path(meta["dest"] if kind == "pin" else name)
            shows[planner.normal(path.parts[0])].add(meta["show"])
    for item in items:
        if isinstance(item.get("show"), str) and item.get("status") in ("ready", "existing"):
            folder = planner.safe_component(item["show"], 100)
            shows[planner.normal(folder)].add(item["show"])
    media_dirs = defaultdict(deque)
    for uid in store.pins.values():
        parent = Path(store.objects["pin", uid]["dest"]).parent
        media_dirs[planner.normal(str(parent))].append(uid)
    extensions = planner.video_extensions(task)
    for index, item in enumerate(items, 1):
        if cancelled and cancelled():
            return
        tx = None
        try:
            if item.get("status") not in ("ready", "existing"):
                raise ValueError(item.get("reason") or "资料未通过预览")
            source, dest = _standalone_paths(item, media_dirs, extensions)
            if len(shows[planner.normal(dest.parts[0])]) != 1:
                raise ValueError(f"多个剧名共用同一目标目录，请核对独立资料归属：{dest.parts[0]}")
            if dest.parts[0] in blocked:
                raise ValueError("所属剧的季重排受阻，请重新核对资料映射")
            identity = planner.identity(item)
            _verify_material_aliases(store, root, item, identities[identity])
            with closing(_Transaction(store, run)) as tx:
                written = _publish_standalone(tx, root, item, source, dest, registered[str(source)],
                                             task.get("transfer", "link"), cancelled, media_dirs)
            registered[str(source)].add(str(dest))
            identities[identity].add((store.source, str(source)))
            result["standalone_written" if written else "standalone_existing"] += 1
        except InterruptedError:
            return
        except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as exc:
            result["errors"].append(f"{item.get('rel', '')} · 独立资料：{exc}")
            if _asset_interrupted(store, tx, result, item, "standalone_written", "standalone_failed", "资料"):
                return
            result["standalone_failed"] += 1
        if on_progress:
            on_progress(offset + index, offset + len(items), "独立资料 · " + item.get("rel", ""))


def _duplicate_media(store, uid, expected):
    """核实本任务持有的主片来源、当前媒体映射和实际目标身份。"""
    pin = store.objects.get(("pin", uid))
    if (not pin or pin.get("source_root") not in (None, "", store.source)
            or {key: pin[key] for key in _SIG} != expected):
        return None
    media = store.objects.get(("file", pin["dest"]))
    if (not media or media["kind"] != "media" or media["owner"] != uid
            or not media.get("sig") or _signature_at(store.root, pin["dest"]) != media["sig"]):
        return None
    return media["sig"]


def _active_duplicate(store, root, row, expected, prior, cancelled):
    """普通发布须保留仍相同的副本，主片更换季号不解除关联。"""
    if prior["source_root"] != store.source or prior["source_sig"] != expected:
        return False
    uid = prior["canonical_uid"]
    pin = store.objects.get(("pin", uid))
    if not pin:
        return False
    decision = row.get("decision") or {}
    if (store.duplicate_scope != "task" and any(decision.get(key) is not None
            and row[key] != prior[key] and row[key] != pin[key] for key in ("show", "season"))):
        return False
    canonical_sig = prior["canonical_sig"]
    if _duplicate_media(store, uid, canonical_sig) != prior.get("canonical_target_sig") or not prior.get("canonical_target_sig"):
        return False
    if _signature_at(root, pin["rel"]) not in (None, canonical_sig):
        return False
    source_time = duplicates.source_ctime_ns(root, row["rel"], expected)
    try:
        canonical_time = duplicates.source_ctime_ns(root, pin["rel"], canonical_sig)
    except FileNotFoundError:
        canonical_time = None
    if (source_time == prior.get("source_ctime_ns") and prior.get("canonical_ctime_ns") is not None
            and canonical_time in (None, prior["canonical_ctime_ns"])):
        return True
    digest = duplicates.sha256_source(root, row["rel"], dict(expected, ctime_ns=source_time), cancelled)
    if canonical_time is None:
        return digest == prior["sha256"]
    return digest == duplicates.sha256_source(root, pin["rel"], dict(canonical_sig, ctime_ns=canonical_time), cancelled)


def _register_duplicate(tx, root, row, cancelled):
    """重复来源只登记和主片之间的字节关系，不发布文件或预留集号。"""
    store = tx.store
    rel = str(_relative(row["rel"]))
    canonical = str(_relative(row["duplicate_of"]))
    if rel == canonical or rel in store.pins:
        raise ValueError("副本来源不能与主片相同，也不能注销已发布的视频")
    uid = store.pins.get(canonical)
    expected = {key: row[key] for key in _SIG}
    main_sig = {key: row["duplicate_identity"][key] for key in _SIG}
    media_sig = _duplicate_media(store, uid, main_sig)
    if media_sig is None:
        raise ValueError(f"主片尚未发布或来源、目标身份已改变：{canonical}")
    pin = store.objects["pin", uid]
    if any(row.get(key) != pin[key] for key in ("show", "season", "episode", "dest")):
        raise ValueError(f"副本引用的主片剧季集号或目标在预览后已改变：{canonical}")
    digest = row["sha256"]
    if (not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)
            or expected["size"] != main_sig["size"]):
        raise ValueError("副本大小或 SHA-256 登记不匹配")

    binding = dict(kind="duplicate", rel=rel, source_root=store.source, source_sig=expected, sha256=digest,
                   canonical_uid=uid, canonical_sig=main_sig, canonical_target_sig=media_sig)
    prior = store.objects.get(("duplicate", rel))
    source_time = duplicates.source_ctime_ns(root, rel, expected)
    try:
        canonical_time = duplicates.source_ctime_ns(root, canonical, main_sig)
    except FileNotFoundError:
        canonical_time = None
    binding.update(source_ctime_ns=source_time,
                   canonical_ctime_ns=canonical_time if canonical_time is not None else (prior or {}).get("canonical_ctime_ns"))
    unchanged = (prior is not None and binding["canonical_ctime_ns"] is not None
                 and all(prior.get(key) == value for key, value in binding.items()))
    if canonical_time is None and not unchanged:
        raise ValueError(f"主片来源缺失，无法重新核对 SHA-256：{canonical}")

    def verify():
        _check_cancel(cancelled)
        try:
            live_main = duplicates.source_ctime_ns(root, canonical, main_sig)
        except FileNotFoundError:
            live_main = None
        if (live_main != canonical_time or duplicates.source_ctime_ns(root, rel, expected) != source_time
                or _duplicate_media(store, uid, main_sig) != media_sig):
            raise ValueError("副本来源、主片来源或目标身份在核对期间改变")

    verify()
    if unchanged:
        return False
    for name, signature, changed_at in ((canonical, main_sig, canonical_time), (rel, expected, source_time)):
        if duplicates.sha256_source(root, name, dict(signature, ctime_ns=changed_at), cancelled) != digest:
            raise ValueError(f"来源内容与预览的 SHA-256 不符：{name}")
    tx.change("duplicate", rel, dict(binding, canonical_rel=canonical, canonical_dest=pin["dest"],
                                    show=pin["show"], season=pin["season"], episode=pin["episode"], run=tx.run))
    tx.commit(verify_install=verify)
    return True


def _duplicates(store, root, rows, run, cancelled, result, on_progress, offset, total):
    """在主片发布后逐条核实副本，独立统计登记结果。"""
    for index, row in enumerate(rows, 1):
        if cancelled and cancelled():
            return
        tx = _Transaction(store, run)
        try:
            with closing(tx):
                written = _register_duplicate(tx, root, row, cancelled)
            result["duplicates_recorded" if written else "duplicates_existing"] += 1
        except InterruptedError:
            return
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            result["errors"].append(f"{row['rel']} · 重复副本：{exc}")
            if _asset_interrupted(store, tx, result, row, "duplicates_recorded", "duplicates_failed", "副本登记"):
                return
            result["duplicates_failed"] += 1
        if on_progress:
            on_progress(offset + index, total, "重复副本 · " + row["rel"])


def _failed_episodes(result, group, reason):
    result["failed"] += len(group)
    result["errors"].append(f"{group[0]['rel']} · {reason}")
    for row in group:
        for item in row.get("attachments", []):
            result["attachments_failed"] += 1
            result["errors"].append(f"{item['rel']} · 附件所属集未能发布：{row['rel']}")


def _standalone_season_conflicts(store, rows):
    """使用锁定后的台账再核对季映射和剧级资料目录，避免新媒体接管原资料目录。"""
    docs = [dict(dest=name, show=meta["show"], season=meta["season"]) for (kind, name), meta in store.objects.items()
            if kind == "file" and meta["kind"] == "standalone"]
    if not docs:
        return {}, set()
    candidates = [dict(row) for row in rows if row.get("status") in ("ready", "existing")]
    previous_rows = [store.objects["pin", uid] for uid in store.pins.values()]
    blocked = planner.protect_standalone_seasons(candidates, previous_rows, docs)
    return ({row["rel"]: row["reason"] for row in candidates if row["status"] == "conflict"},
            {planner.safe_component(show, 100) for show in blocked})


def _material_conflicts(store, rows):
    """Rebuild attachment ownership from the locked ledger before changing any media prefixes."""
    if not store.attachments:
        return {}
    previous = []
    for uid in store.pins.values():
        pin = store.objects["pin", uid]
        attachments = [dict(rel=store.objects["file", name]["rel"], dest=name)
                       for name in store.attachments.get(uid, ())]
        previous.append(dict(rel=pin["rel"], dest=pin["dest"], attachments=attachments))
    return attachment_prefix_conflicts([r for r in rows if r.get("status") in ("ready", "existing")], previous)


def _new_link_groups(store, task, rows):
    """同季连续且首次以原格式硬链接发布的分集可共用一次物理提交。"""
    group = []
    season = None
    for row in rows:
        eligible = (task.get("transfer", "link") == "link" and row.get("status") == "ready" and row.get("action") == "link"
                    and not any(row.get(key) for key in ("previous_rel", "previous_dest", "previous_identity", "replace_confirmed"))
                    and row["rel"] not in store.pins
                    and Path(row["dest"]).suffix.casefold() == Path(row["rel"]).suffix.casefold())
        current = (row["show"], row["season"], Path(row["dest"]).parent) if eligible else None
        if group and (season != current or len(group) == _NEW_LINK_BATCH):
            yield group, True
            group = []
        if eligible:
            group.append(row)
            season = current
        else:
            yield [row], False
    if group:
        yield group, True


def _planned_season_change(row):
    """识别预览要求同剧跨季搬迁的条目，受阻时隔离依赖旧季腾空的新分集。"""
    old, new = row.get("previous_dest"), row.get("dest")
    if old and new:
        old, new = Path(old), Path(new)
        if len(old.parts) == len(new.parts) == 3 and old.parts[0] == new.parts[0] and old.parent != new.parent:
            return new.parts[0]
    return None


def _verify_committed_group(store, work):
    """提交后遇到异常，先核对落盘台账及目标身份，再继续依赖该映射的发布。"""
    for (raw,) in store.conn.execute("SELECT journal FROM series_changes WHERE scope=? AND work=? AND state='done'",
                                     (store.scope, work)):
        journal = json.loads(raw)
        _verify_season_assets(store.root, journal.get("season_assets", {}))
        for kind, key, _, after in journal["changes"]:
            if store.objects.get((kind, key)) != after:
                raise ValueError(f"已提交的映射无法复核：{key}")
        for op in journal["ops"]:
            if _signature_at(store.root, op["path"]) != op["new"]:
                raise ValueError(f"已提交的目标身份无法复核：{op['path']}")


def publish(db: Path, task: dict, rows: list[dict], run_id: str, on_progress, cancelled, artwork=None,
            *, standalone_files=(), retry_only=False) -> dict:
    result = _summary()
    result.update(attachments_written=0, attachments_existing=0, attachments_failed=0,
                  standalone_written=0, standalone_existing=0, standalone_failed=0,
                  duplicates_recorded=0, duplicates_existing=0, duplicates_failed=0)
    duplicate_rows = [row for row in rows if row.get("status") == "duplicate" and not row.get("duplicate_blocked")
                      and row.get("duplicate_canonical_status", "existing") in ("ready", "existing")]
    rows = [row for row in rows if row.get("status") != "duplicate"]
    total = len(rows)
    standalone_files = tuple(standalone_files)
    progress_total = total + len(duplicate_rows) + len(standalone_files)
    with _session(db, task) as store, _directory(_absolute(task["source"])) as source_root:
        moves, ordinary = [], []
        conflicts = _material_conflicts(store, rows)
        changes = {row["rel"]: show for row in rows if (show := _planned_season_change(row))}
        blocked = {show for row in rows if (show := changes.get(row["rel"]))
                   and (row["rel"] in conflicts or row.get("status") not in ("ready", "existing"))}
        standalone_conflicts, protected_shows = _standalone_season_conflicts(store, rows)
        conflicts.update(standalone_conflicts)
        blocked.update(protected_shows)
        for show in sorted(blocked):
            result["errors"].append(f"{show} · 季重排受阻，已跳过依赖新季映射的条目")
        for row in rows:
            if row["rel"] in conflicts:
                _failed_episodes(result, [row], conflicts[row["rel"]])
            elif row["rel"] in changes and row.get("status") == "conflict":
                _failed_episodes(result, [row], row.get("reason") or "季重排存在冲突")
            elif (row.get("status") not in ("ready", "existing")
                  or (row.get("dest") and Path(row["dest"]).parts[0] in blocked)):
                result["skipped"] += 1
            elif row.get("previous_dest") and row["previous_dest"] != row["dest"]:
                moves.append(row)
            else:
                ordinary.append(row)
        groups = deque([(moves, False)] if moves else [])
        groups.extend(_new_link_groups(store, task, ordinary))
        done = result["skipped"] + result["failed"]
        selected = {}
        attachment_rows = []
        shared_nfo = set() if retry_only else None
        while groups:
            group, fresh = groups.popleft()
            if cancelled and cancelled():
                result["skipped"] += total - done
                break
            if fresh and len(group) == 1 and group[0]["rel"] in store.pins:
                fresh = False
            season_reorder = group is moves and any(row["rel"] in changes for row in group)
            tx = None
            if fresh or season_reorder or retry_only:
                tx = _Transaction(store, run_id, independent=fresh and len(group) > 1)
                tx.retry_only = retry_only
            complete = False
            try:
                count, affected = _batch(store, source_root, group, run_id, cancelled, tx)
                complete = True
            except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
                if tx is not None:
                    # 关闭暂存目录或更新内存映射也可能抛错，以已落盘的清单判定本次提交结果。
                    durable, = store.conn.execute(
                        "SELECT COUNT(*) FROM series_changes WHERE scope=? AND run=? AND work=? AND state='done'",
                        (store.scope, run_id, getattr(tx, "work", ""))).fetchone()
                    if durable not in (0, len(group) if tx.independent else 1):
                        raise RuntimeError("批次提交记录不完整，已停止发布，请检查清单") from exc
                    installed = tx.prepared_count if durable else 0
                    try:
                        _recover(store)
                        store = _Store(store.conn, store.scope, store.root, store.target, store.source,
                                       store.duplicate_scope, store.title_uids)
                        if durable and season_reorder:
                            _verify_committed_group(store, tx.work)
                    except (OSError, ValueError, RuntimeError, sqlite3.Error) as recovery:
                        result["recovery_failed"] = True
                        result["written"] += installed
                        result["existing"] += len(group) - installed if durable else 0
                        result["skipped"] += total - done - (len(group) if durable else 0)
                        result["errors"].append(f"{group[0]['rel']} · 本批已写入 {installed} 集，恢复未完成，停止发布：{recovery}")
                        return result
                    if durable:
                        complete = True
                        count = installed
                        affected = {Path(row["dest"]).parts[0]: row["show"] for row in group}
                        result["errors"].append(f"{group[0]['rel']} · 本批已提交，已重新载入清单：{exc}")
                    elif fresh and len(group) > 1 and not isinstance(exc, InterruptedError) and not (cancelled and cancelled()):
                        groups.extendleft(([row], True) for row in reversed(group))
                        continue
                if not complete:
                    if isinstance(exc, InterruptedError) or (cancelled and cancelled()):
                        result["skipped"] += total - done
                        break
                    _failed_episodes(result, group, exc)
                    if season_reorder:
                        result["skipped"] += total - done - len(group)
                        result["errors"].append("季重排未提交，已停止后续发布以保留原季映射")
                        return result
            if complete:
                result["written"] += count
                result["existing"] += len(group) - count
                selected.update(affected)
                attachment_rows.extend(row for row in group if row.get("attachments"))
                for row in group:
                    if retry_only:
                        directory = Path(row["dest"]).parent
                        allowed = {directory / "season.nfo", directory.parent / "tvshow.nfo"}
                        if row["rel"] in tx.written_media:
                            shared_nfo.update(allowed)
                        else:
                            shared_nfo.update(p for p in allowed if str(p) in row["retry_assets"].get("nfo", ()))
                    if artwork and not (cancelled and cancelled()):
                        try:
                            result["errors"].extend(_art_callback(store, task, row, run_id, artwork))
                        except Exception as exc:
                            result["errors"].append(f"{row['rel']} · 图片：{exc}")
            done += len(group)
            if on_progress:
                on_progress(done, progress_total, group[-1]["rel"])
        _attachments(store, source_root, attachment_rows, task, run_id, cancelled, result)
        _duplicates(store, source_root, duplicate_rows, run_id, cancelled, result, on_progress, total, progress_total)
        if result.get("recovery_failed"):
            return result
        _standalone_files(store, source_root, standalone_files, task, run_id, cancelled, result, blocked, on_progress,
                          total + len(duplicate_rows))
        if result.get("recovery_failed"):
            return result
        _shows(store, run_id, selected, result, allowed=shared_nfo)
    return result


def _stage_backup(tx, oldwork, backup):
    stage = tx.temp()
    with _owned_work(tx.store, oldwork) as src:
        try:
            os.link(backup, stage.name, src_dir_fd=src, dst_dir_fd=tx.fd, follow_symlinks=False)
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.EACCES, errno.EPERM, errno.EMLINK, errno.EOPNOTSUPP):
                raise
            with _open_file(src, backup) as inp:
                _copy(inp.fileno(), stage, None)
    return stage


def _guard_attachment_owners(store, changes, ignore_run=None):
    """Keep registered documents anchored when undoing an episode creation, move or rename."""
    for kind, uid, before, after in changes:
        if kind != "pin" or not after:
            continue
        for name in store.attachments.get(uid, ()):
            meta = store.objects["file", name]
            if meta["run"] == ignore_run:
                continue
            if before and Path(before["rel"]).parent == Path(meta["rel"]).parent:
                restored_name, _ = attachment_destination(before["dest"], meta["rel"])
                if restored_name == name:
                    continue
            raise ValueError(f"原映射仍有关联附件：{meta['rel']}；请先核对或回滚附件批次 {meta['run']}")


def _guard_later_attachment_changes(store, run, records):
    """Later undo journals may restore an earlier attachment or restore its former episode owner."""
    if not records:
        return
    owners = set()
    for _, _, raw in records:
        for kind, uid, before, after in json.loads(raw)["changes"]:
            if kind == "pin" and after and not before:
                owners.add(uid)
    # Undo transactions use the reserved undo- prefix and have no user-visible undo of their own.
    later = store.conn.execute(
        "SELECT run,journal FROM series_changes WHERE scope=? AND state='done' AND id>? AND run!=? "
        "AND run NOT LIKE 'undo-%' AND instr(journal,?)>0 ORDER BY id DESC",
        (store.scope, records[-1][0], run, '"kind":"attachment"'))
    for later_run, raw in later:
        for kind, _, before, _ in json.loads(raw)["changes"]:
            if kind == "file" and before and before["kind"] == "attachment":
                if before["run"] == run or before["owner"] in owners:
                    raise ValueError(f"后续批次仍依赖附件原记录：{before['rel']}；请先回滚附件批次 {later_run}")


def _match_restored_attachments(store, changes, ops):
    """A backup restored by copy has a new target inode but retains its recorded source and batch."""
    for change in changes:
        kind, key, _, after = change
        if kind != "file" or not after or after["kind"] != "attachment":
            continue
        current = store.objects.get((kind, key))
        if current and current != after and dict(current, sig=after["sig"]) == after:
            change[3] = current
            if key in ops:
                ops[key]["new"] = current["sig"]


def _guard_season_members(store, journal, later_same_run=None):
    """撤销季迁移前确认当季成员仍与发布清单一致，保留后续批次依赖的资源。"""
    affected = {(folder, n) for folder, src, dst in journal.get("season_moves", ()) for n in (src, dst)}
    if not affected:
        return set()
    _guard_standalone_seasons(store, affected, ignore_run=later_same_run)
    expected = {uid for kind, uid, _, after in journal["changes"]
                if kind == "pin" and after and _season_key(after) in affected}
    remaining = {uid for uid in store.pins.values() if _season_key(store.objects["pin", uid]) in affected
                 and (uid in expected or store.objects["pin", uid].get("run") != later_same_run)}
    if remaining != expected:
        raise ValueError("季迁移后的成员已改变，请先核对并撤销后续分集批次")
    return {str(_season_picture(key, kind)) for key in affected for kind in ("poster", "fanart")}


def rollback(db: Path, task: dict, run_id: str) -> dict:
    result = dict(_summary(), removed=0, restored=0)
    if not Path(db).exists():
        return result
    undo = "undo-" + uuid.uuid4().hex
    with _session(db, task) as store:
        if store.conn.execute("SELECT 1 FROM series_changes WHERE scope=? AND run=? AND state='expired' LIMIT 1",
                              (store.scope, run_id)).fetchone():
            raise ValueError("本批次的撤销备份已到期清理")
        records = store.conn.execute(
            "SELECT id,work,journal FROM series_changes WHERE scope=? AND run=? AND state='done' ORDER BY id DESC",
            (store.scope, run_id)).fetchall()
        season_posters = set()
        try:
            for _, _, raw in records:
                if '"season_moves":' in raw:
                    season_posters.update(_guard_season_members(store, json.loads(raw), later_same_run=run_id))
            _guard_later_attachment_changes(store, run_id, records)
            if store.attachments:
                for _, _, raw in records:
                    _guard_attachment_owners(store, json.loads(raw)["changes"], ignore_run=run_id)
        except ValueError as exc:
            result["failed"] += 1
            result["errors"].append(str(exc))
            return result
        touched = {}
        for change_id, work, raw in records:
            journal = json.loads(raw)
            ops = {op["path"]: op for op in journal["ops"]}
            removed = restored = skipped = 0
            try:
                # A reorder/replacement must restore every member of the old mapping together.
                # Inspect the whole set before preparing any file changes.
                changes = journal["changes"]
                for kind, _, before, after in changes:
                    if kind == "pin":
                        for pin in (after, before):
                            if pin:
                                touched[Path(pin["dest"]).parts[0]] = pin["show"]
                _guard_season_members(store, journal)
                _verify_season_assets(store.root, journal.get("season_assets", {}))
                _match_restored_attachments(store, changes, ops)
                _guard_attachment_owners(store, changes)
                moved_attachment = any(kind == "file" and before and before.get("kind") == "attachment"
                                       and after is None for kind, key, before, after in changes)
                promoted_source = any(kind == "duplicate" and before and after is None for kind, _, before, after in changes)
                moved_pin = any(kind == "pin" and before and after for kind, _, before, after in changes)
                directory_change = next((after for kind, _, _, after in changes if kind == "directory_title"), None)
                if directory_change:
                    recorded = {(kind, key) for kind, key, _, _ in changes}
                    for (kind, key), row in store.objects.items():
                        if kind in ("pin", "duplicate") or kind == "file" and row["kind"] == "standalone":
                            first, sep, _ = row["rel"].partition("/")
                            if ((first if sep else "") == directory_change["directory"]
                                    and row.get("source_root") in (None, "", directory_change["source_root"])
                                    and (kind, key) not in recorded):
                                raise ValueError("改名后有新增的整理记录，请先撤销后续批次")
                if moved_attachment or promoted_source or moved_pin or directory_change:
                    for kind, key, before, after in journal["changes"]:
                        if store.objects.get((kind, key)) != after:
                            raise ValueError(f"映射在发布后已改变，保留整批：{key}")
                        if kind == "file" and key in ops and _signature_at(store.root, key) != ops[key]["new"]:
                            raise ValueError(f"文件在发布后已改变，保留整批：{key}")
                with closing(_Transaction(store, undo, keep_backups=False)) as tx:
                    for kind, key, before, after in journal["changes"]:
                        current = store.objects.get((kind, key))
                        if current != after:
                            if kind == "duplicate":
                                raise ValueError(f"副本登记受后续批次影响，请先核对或回滚后续变更：{key}")
                            skipped += 1
                            continue
                        if kind in ("pin", "duplicate", "directory_title"):
                            tx.change(kind, key, before)
                            continue
                        path = Path(key)
                        op = ops.get(key)
                        if not op:
                            if after and after["kind"] == "attachment":
                                if _signature_at(store.root, key) != after["sig"]:
                                    raise ValueError(f"更名后的附件目标身份已改变：{key}")
                                if before:
                                    before = dict(before, sig=after["sig"])
                            tx.change(kind, key, before)
                            continue
                        live = _signature_at(store.root, key)
                        if live != op["new"]:
                            if before is None and after and after["kind"] in ("attachment", "standalone"):
                                # The original creation is already gone. Release its record and keep the user's file.
                                tx.change(kind, key, None)
                            skipped += 1
                            continue
                        if (not before and after and not after["owner"] and not journal.get("season_moves")
                                and key not in season_posters):
                            # Common posters and show metadata may now be used by another run's episodes.
                            if any(rec["run"] != run_id and path.parent in Path(rec["dest"]).parents
                                   for (k, _), rec in store.objects.items() if k == "pin"):
                                skipped += 1
                                continue
                        if op["old"]:
                            with _owned_work(store, work) as backups:
                                if _sig_at(backups, op["backup"]) != op["old"]:
                                    raise ValueError(f"回滚所需的原文件已改变：{key}")
                            stage = _stage_backup(tx, work, op["backup"])
                            tx.file(key, stage, before, live)
                            restored += 1
                        elif live:
                            tx.file(key, None, before, live)
                            removed += 1
                        else:
                            tx.change(kind, key, before)
                    tx.commit()
                with store.conn:
                    if not skipped or not any(op["old"] for op in ops.values()):
                        store.conn.execute("UPDATE series_changes SET state='undone' WHERE id=?", (change_id,))
                        store.conn.execute("UPDATE series_work SET transient=1 WHERE scope=? AND name=?",
                                           (store.scope, work))
                if not skipped or not any(op["old"] for op in ops.values()):
                    _discard_work(store, work)
                result["removed"] += removed
                result["restored"] += restored
                result["skipped"] += skipped
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                result["failed"] += 1
                result["errors"].append(str(exc))
        _shows(store, undo, touched, result, keep_backups=False)
    return result
