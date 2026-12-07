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
import uuid
import xml.etree.ElementTree as ET
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path


_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_SIG = ("dev", "ino", "size", "mtime_ns")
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
    def __init__(self, conn, scope, root, target):
        self.conn, self.scope, self.root, self.target = conn, scope, root, target
        self.objects = {(kind, name): json.loads(data) for kind, name, data in conn.execute(
            "SELECT kind,name,data FROM series_objects WHERE scope=?", (scope,))}
        self.pins = {data["rel"]: name for (kind, name), data in self.objects.items() if kind == "pin"}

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
        st = os.stat(work, dir_fd=store.root, follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != record:
            raise ValueError("暂存目录在运行后已改变")
        shutil.rmtree(work, dir_fd=store.root)
        os.fsync(store.root)
    except FileNotFoundError:
        pass
    with store.conn:
        store.conn.execute("DELETE FROM series_work WHERE scope=? AND name=?", (store.scope, work))


@contextmanager
def _owned_work(store, work):
    with _directory(Path(work), start=store.root) as fd:
        info = os.fstat(fd)
        owned = store.conn.execute("SELECT dev,ino FROM series_work WHERE scope=? AND name=?",
                                   (store.scope, work)).fetchone()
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
            store = _Store(conn, _scope(task, target), root, target)
            _recover(store)
            yield store


class _Transaction:
    """One durable change set. Before-images of replaced managed files support explicit rollback."""
    def __init__(self, store, run, keep_backups=True):
        self.store, self.run, self.keep_backups = store, run, keep_backups
        self.fd = None
        self.changes, self.ops = {}, {}
        self.retained = False

    def _ensure_workspace(self):
        if self.fd is not None:
            return
        store = self.store
        self.work = ".localseries-" + uuid.uuid4().hex
        os.mkdir(self.work, 0o700, dir_fd=store.root)
        self.fd = os.open(self.work, _DIRECTORY, dir_fd=store.root)
        info = os.fstat(self.fd)
        try:
            with store.conn:
                store.conn.execute("INSERT INTO series_work VALUES (?,?,?,?,1)",
                                   (store.scope, self.work, info.st_dev, info.st_ino))
        except BaseException:
            os.close(self.fd)
            self.fd = None
            os.rmdir(self.work, dir_fd=store.root)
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
        stage = staged.name if staged else ""
        op = dict(path=name, stage=stage, backup="old-" + uuid.uuid4().hex, old=old_sig,
                  new=_sig_at(self.fd, stage) if staged else None)
        if after and staged:
            after = dict(after, sig=op["new"])
        self.ops[name] = op
        self.change("file", name, after)

    def commit(self):
        if not self.ops and not self.changes:
            return
        self._ensure_workspace()
        store = self.store
        journal = dict(ops=list(self.ops.values()), changes=list(self.changes.values()))
        os.fsync(self.fd)
        os.fsync(store.root)
        with store.conn:
            cursor = store.conn.execute(
                "INSERT INTO series_changes(scope,run,state,work,journal) VALUES (?,?,'pending',?,?)",
                (store.scope, self.run, self.work, _dump(journal)))
        self.retained = True
        needs_backup = self.keep_backups and any(op["old"] for op in journal["ops"])
        try:
            for op in journal["ops"]:
                dest = _relative(op["path"])
                with _directory(dest.parent, create=True, start=store.root) as parent:
                    if _sig_at(parent, dest.name) != op["old"]:
                        raise FileExistsError(f"目标在发布前已改变：{dest}")
                    if op["old"]:
                        _move(parent, dest.name, self.fd, op["backup"])
                        if _sig_at(self.fd, op["backup"]) != op["old"]:
                            raise RuntimeError(f"目标在发布期间已改变：{dest}")
                        os.fsync(self.fd)
                    if op["new"]:
                        _move(self.fd, op["stage"], parent, dest.name)
                    os.fsync(parent)
                    os.fsync(self.fd)
            with store.conn:
                store.persist(journal["changes"])
                if needs_backup:
                    store.conn.execute("UPDATE series_work SET transient=0 WHERE scope=? AND name=?",
                                       (store.scope, self.work))
                store.conn.execute("UPDATE series_changes SET state='done' WHERE id=?", (cursor.lastrowid,))
        except BaseException:
            _recover(store)
            raise
        store.remember(journal["changes"])
        self.retained = needs_backup


def previous(db: Path, task: dict) -> list[dict]:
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
                rows.append(dict(row, status="existing", target_identity=sig, protected_art=protected,
                                 modified_hardlink=modified_hardlink))
        return rows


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
    return uid or uuid.uuid4().hex, old


def _stage_owned(tx, path, meta, stage, cancelled):
    with _directory(path.parent, start=tx.store.root) as parent, _open_file(parent, path.name) as stream:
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
        _managed_file(tx, new, uid, stage, file["kind"], live)


def _prepare_episode(tx, root, row, uid, old, released, cancelled):
    rel, dest = _relative(row["rel"]), _relative(row["dest"])
    if len(dest.parts) != 3 or dest.parts[0].startswith("."):
        raise ValueError("目标不是有效的剧／季／集路径")
    expected = {key: row[key] for key in _SIG}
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
        _write_metadata(tx, dest.with_suffix(".nfo"), uid, _xml_bytes(nfo), "nfo", released)
        matches = []
        for name in sorted(os.listdir(parent)):
            if not name.startswith(rel.stem + ".") or Path(name).suffix.lower() not in _SUBTITLES:
                continue
            # If another video has a longer matching basename, the subtitle belongs to that video.
            matches.append(name)
        siblings = {Path(n).stem for n in os.listdir(parent) if Path(n).suffix.lower() == rel.suffix.lower()}
        for name in matches:
            if any(len(stem) > len(rel.stem) and name.startswith(stem + ".") for stem in siblings):
                continue
            target = dest.parent / (dest.stem + name[len(rel.stem):])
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
                if _sig_at(parent, name) != identity:
                    raise ValueError("字幕在复制时发生变化")
                _managed_file(tx, target, uid, stage, "subtitle", target_sig)
        if old and old["dest"] != str(dest) and not replaced:
            _carry_sidecars(tx, uid, Path(old["dest"]), dest, released, cancelled)
        if _sig_at(parent, rel.name) != expected:
            raise ValueError("发布期间源文件已改变")
    if not old or any(pin.get(k) != old.get(k) for k in pin) or need_media:
        tx.change("pin", uid, dict(pin, run=tx.run))
    return need_media


def _shows(store, run, selected, result, keep_backups=True):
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
                    _write_metadata(tx, season_dir / "season.nfo", "", _xml_bytes(season), "shared")
                _write_metadata(tx, nfo_path, "", _xml_bytes(series), "shared")
                tx.commit()
        except (ValueError, OSError, RuntimeError) as exc:
            result["errors"].append(f"{folder} · 剧季元数据：{exc}")


def _art_names(dest, season):
    folder = Path(dest.parts[0])
    return {folder / "poster.jpg", folder / "fanart.jpg", folder / f"season{int(season):02}-poster.jpg",
            dest.with_name(dest.stem + "-thumb.jpg")}


def _images(store, row, run, files, replace):
    result = _summary()
    uid = store.pins.get(row["rel"])
    pin = store.objects.get(("pin", uid))
    if not pin or pin["dest"] != row["dest"]:
        raise ValueError("该集的发布映射已改变")
    media = store.objects.get(("file", pin["dest"]))
    if not media or _signature_at(store.root, pin["dest"]) != media["sig"]:
        raise ValueError("目标视频身份已改变")
    dest = _relative(pin["dest"])
    allowed = _art_names(dest, pin["season"])
    for rel, local in files.items():
        try:
            rel = _relative(rel)
            if rel not in allowed:
                raise ValueError("图片路径与已发布节目不匹配")
            with closing(_Transaction(store, run)) as tx:
                prior = tx.current(rel)
                live = _signature_at(store.root, rel)
                owner = uid if rel.parent == dest.parent else ""
                if live:
                    if not prior or prior["kind"] != "art" or prior["sig"] != live or prior["owner"] != owner:
                        result["skipped"] += 1
                        continue
                    if not replace:
                        result["existing"] += 1
                        continue
                local = _absolute(local)
                # Only regular files can enter the library; generated files are copied into our private area.
                with _directory(local.parent) as pfd, _open_file(pfd, local.name) as src:
                    if os.fstat(src.fileno()).st_size == 0:
                        raise ValueError("图片为空")
                    stage = tx.temp()
                    _copy(src.fileno(), stage, None)
                _managed_file(tx, rel, owner, stage, "art", live)
                tx.commit()
                result["written"] += 1
        except (OSError, RuntimeError, ValueError) as exc:
            result["failed"] += 1
            result["errors"].append(f"{rel} · {exc}")
    return result


def install_art(db: Path, task: dict, row: dict, run_id: str, files: dict, replace=False) -> dict:
    with _session(db, task) as store:
        return _images(store, row, run_id, files, replace)


def _art_callback(store, task, row, run_id, artwork):
    with tempfile.TemporaryDirectory() as work:
        base = Path(work)
        files = artwork(task, row, _absolute(task["source"]) / row["rel"], store.target / row["dest"], base) or {}
        for path in files.values():
            candidate = Path(path)
            if not candidate.is_absolute() or candidate.resolve().parent != candidate.parent or base not in candidate.parents:
                raise ValueError("图片生成器返回的文件不在本次临时目录")
        return _images(store, row, run_id, files, False)["errors"]


def _batch(store, root, rows, run_id, cancelled):
    prepared = []
    moved = set()
    for row in rows:
        uid, old = _pin_for(store, row)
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
    with closing(_Transaction(store, run_id)) as tx:
        if moved:
            for (kind, name), meta in store.objects.items():
                if kind != "file" or meta["owner"] not in moved:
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
            written += _prepare_episode(tx, root, row, uid, old, moved, cancelled)
        # Recheck all sources after the last file has been staged, particularly for a multi-episode reorder.
        for row in rows:
            if _signature_at(root, row["rel"]) != {k: row[k] for k in _SIG}:
                raise ValueError("来源在发布准备期间已改变")
        _check_cancel(cancelled)
        tx.commit()
        affected = {}
        for row, uid, old in prepared:
            if old:
                affected[Path(old["dest"]).parts[0]] = old["show"]
            affected[Path(row["dest"]).parts[0]] = row["show"]
        return written, affected


def publish(db: Path, task: dict, rows: list[dict], run_id: str, on_progress, cancelled, artwork=None) -> dict:
    result = _summary()
    total = len(rows)
    with _session(db, task) as store, _directory(_absolute(task["source"])) as source_root:
        moves, ordinary = [], []
        for row in rows:
            if row.get("status") not in ("ready", "existing"):
                result["skipped"] += 1
            elif row.get("previous_dest") and row["previous_dest"] != row["dest"]:
                moves.append(row)
            else:
                ordinary.append([row])
        groups = ([moves] if moves else []) + ordinary
        done = result["skipped"]
        selected = {}
        for group in groups:
            if cancelled and cancelled():
                result["skipped"] += total - done
                break
            try:
                count, affected = _batch(store, source_root, group, run_id, cancelled)
            except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
                result["failed"] += len(group)
                result["errors"].append(f"{group[0]['rel']} · {exc}")
            else:
                result["written"] += count
                result["existing"] += len(group) - count
                selected.update(affected)
                for row in group:
                    if artwork and not (cancelled and cancelled()):
                        try:
                            result["errors"].extend(_art_callback(store, task, row, run_id, artwork))
                        except Exception as exc:
                            result["errors"].append(f"{row['rel']} · 图片：{exc}")
            done += len(group)
            if on_progress:
                on_progress(done, total, group[-1]["rel"])
        _shows(store, run_id, selected, result)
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


def rollback(db: Path, task: dict, run_id: str) -> dict:
    result = dict(_summary(), removed=0, restored=0)
    if not Path(db).exists():
        return result
    undo = "undo-" + uuid.uuid4().hex
    with _session(db, task) as store:
        records = store.conn.execute(
            "SELECT id,work,journal FROM series_changes WHERE scope=? AND run=? AND state='done' ORDER BY id DESC",
            (store.scope, run_id)).fetchall()
        touched = {}
        for change_id, work, raw in records:
            journal = json.loads(raw)
            ops = {op["path"]: op for op in journal["ops"]}
            removed = restored = skipped = 0
            try:
                # A reorder/replacement must restore every member of the old mapping together.
                # Inspect the whole set before preparing any file changes.
                if any(kind == "pin" and before and after for kind, key, before, after in journal["changes"]):
                    for kind, key, before, after in journal["changes"]:
                        if store.objects.get((kind, key)) != after:
                            raise ValueError(f"映射在发布后已改变，保留整批：{key}")
                        if kind == "file" and key in ops and _signature_at(store.root, key) != ops[key]["new"]:
                            raise ValueError(f"文件在发布后已改变，保留整批：{key}")
                with closing(_Transaction(store, undo, keep_backups=False)) as tx:
                    for kind, key, before, after in journal["changes"]:
                        current = store.objects.get((kind, key))
                        if current != after:
                            skipped += 1
                            continue
                        if kind == "pin":
                            tx.change(kind, key, before)
                            for pin in (after, before):
                                if pin:
                                    touched[Path(pin["dest"]).parts[0]] = pin["show"]
                            continue
                        path = Path(key)
                        op = ops.get(key)
                        if not op:
                            tx.change(kind, key, before)
                            continue
                        live = _signature_at(store.root, key)
                        if live != op["new"]:
                            skipped += 1
                            continue
                        if not before and after and not after["owner"]:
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
