"""MoviePilot job lifecycle, configuration, preview validation and artwork orchestration."""

import base64
import copy
import fcntl
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from PIL import ImageOps

from . import artwork as art
from . import planner, writer


def overlaps(a, b):
    return a == b or a in b.parents or b in a.parents


def integer(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label}需要非负整数")
    return value


def normalize(data, last):
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise ValueError("请提供有效的整理任务列表")
    tasks, ids = [], set()
    for item in data["tasks"]:
        if not isinstance(item, dict):
            raise ValueError("任务格式错误")
        task = {
            k: str(item.get(k) or "").strip()
            for k in ("id", "name", "source", "target", "root_show", "ai_theme")
        }
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task["id"])
            or task["id"] in ids
            or not task["name"]
        ):
            raise ValueError("任务名称为空，或任务标识无效、重复")
        ids.add(task["id"])
        for field in ("source", "target"):
            path = Path(task[field])
            if not path.is_absolute() or path.resolve() == Path("/"):
                raise ValueError("源目录和目标目录须填写具体的绝对路径")
            task[field] = str(path.resolve())
        src, dst = Path(task["source"]), Path(task["target"])
        if (
            overlaps(src, dst)
            or any(
                overlaps(dst, Path(old[key]))
                for old in tasks
                for key in ("source", "target")
            )
            or any(overlaps(src, Path(old["target"])) for old in tasks)
        ):
            raise ValueError("源目录与目标目录、不同任务的目标目录不能重叠")
        for k, values in [
            ("transfer", ("link", "link_copy", "copy")),
            ("compat", ("original", "remux", "transcode")),
            ("art", ("local", "ai")),
        ]:
            task[k] = item.get(k, values[0])
            if task[k] not in values:
                raise ValueError("请选择有效的传输、封装和图片方式")
        for k in ("ai_episodes", "art_locked"):
            task[k] = item.get(k, False)
            if type(task[k]) is not bool:
                raise ValueError("图片开关无效")
        task["interval"] = integer(item.get("interval", 0), "扫描间隔")
        task["ai_limit"] = integer(item.get("ai_limit", 3), "出图上限")
        exts = item.get("extensions", [])
        if not isinstance(exts, list) or not all(
            isinstance(e, str) and re.fullmatch(r"\.?[A-Za-z0-9]+", e) for e in exts
        ):
            raise ValueError("自定义扩展名格式错误")
        task["extensions"] = sorted({"." + e.lower().lstrip(".") for e in exts})
        tasks.append(task)
    url = str(data.get("ai_url") or "").strip()
    if url:
        art.image_endpoint(url)
    key = data.get("ai_key") or ""
    if key == art.MASK:
        if not last.get("ai_key") or url != last.get("ai_url"):
            raise ValueError("服务地址已变更，请重新填写或清除密钥")
        key = last["ai_key"]
    if not isinstance(key, str) or any(ord(c) < 32 for c in key):
        raise ValueError("密钥格式错误")
    return dict(
        tasks=tasks,
        ai_url=url,
        ai_model=str(data.get("ai_model") or "").strip(),
        ai_key=key,
    )


def atomic_json(path, obj):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf8", delete=False
    ) as fp:
        temp = Path(fp.name)
        try:
            # NAS default ACLs may override the requested mode at creation.
            os.fchmod(fp.fileno(), 0o600)
            json.dump(obj, fp, ensure_ascii=False)
            fp.flush()
            os.fsync(fp.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def scope(task):
    return hashlib.sha256(
        json.dumps([task[k] for k in ("id", "source", "target")]).encode()
    ).hexdigest()


def select_rows(rows, args):
    return [
        r
        for r in rows
        if (not args.get("show") or r["show"] == args["show"])
        and (args.get("season") is None or r["season"] == int(args["season"]))
        and (args.get("episode") is None or r["episode"] == int(args["episode"]))
    ]


def uri(image):
    im = image.copy()
    im.thumbnail((450, 450))
    with io.BytesIO() as out:
        im.convert("RGB").save(out, format="JPEG", quality=80)
        return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def art_signature(path):
    try:
        st = path.stat(follow_symlinks=False)
        return f"{st.st_dev}/{st.st_ino}/{st.st_size}/{st.st_mtime_ns}"
    except FileNotFoundError:
        return None


def new_job(task, kind):
    key = uuid.uuid4().hex
    result = (
        {"run_id": key}
        if kind in ("execute", "scheduled", "artwork", "art_replace")
        else {}
    )
    return dict(
        id=key,
        task_id=task["id"],
        kind=kind,
        status="running",
        done=0,
        total=0,
        message="处理中",
        result=result,
        started_at=now(),
        finished_at=None,
    )


class Engine:
    def __init__(self, directory, submitted=None):
        self.directory = Path(directory)
        self.directory.mkdir(exist_ok=True, parents=True)
        self.db = self.directory / "library.sqlite3"
        self.control = self.directory / "jobs.sqlite3"
        self.lock = threading.RLock()
        self.stop_flag = threading.Event()
        self.stopped = False
        self.job = self.preview = None
        self.pending = {}
        self.retry_timer = None
        private = self.directory / "settings.json"
        try:
            fd = os.open(private, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            last = normalize({"tasks": []}, {})
        else:
            with os.fdopen(fd, encoding="utf8") as fp:
                if os.fstat(fp.fileno()).st_mode & 0o077:
                    os.fchmod(fp.fileno(), 0o600)
                last = json.load(fp)
        self.error = ""
        try:
            # A newly installed MoviePilot instance may send an empty object before its first save.
            incoming = last if submitted is None or submitted == {} else submitted
            self.config = normalize(incoming, last)
            if submitted is not None and self.config != last:
                atomic_json(private, self.config)
        except (ValueError, TypeError, OSError) as exc:
            self.config, self.error = last, str(exc)
        with closing(sqlite3.connect(self.control)) as con:
            con.executescript(
                "CREATE TABLE IF NOT EXISTS history (id TEXT PRIMARY KEY, scope TEXT, data TEXT);"
                "CREATE TABLE IF NOT EXISTS state (scope TEXT, name TEXT, data TEXT, PRIMARY KEY(scope,name));"
            )
        # A process can die without closing its last job. Only the current lock owner may declare it interrupted.
        try:
            with self.lease():
                with closing(sqlite3.connect(self.control)) as con:
                    for jid, job_data in con.execute("SELECT id,data FROM history"):
                        job = json.loads(job_data)
                        if job["status"] == "running":
                            job.update(
                                status="error",
                                finished_at=now(),
                                message="服务重启中断了运行，可重新预览或撤销已发布产物",
                            )
                            con.execute(
                                "UPDATE history SET data=? WHERE id=?",
                                (json.dumps(job), jid),
                            )
                    con.commit()
        except BlockingIOError:
            pass

    def lease(self):
        handle = (self.directory / "worker.lock").open("a+b")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise
        return handle

    def form(self):
        return {
            **copy.deepcopy(self.config),
            "ai_key": art.MASK if self.config["ai_key"] else "",
            "form_error": self.error,
        }

    def task(self, args):
        for task in self.config["tasks"]:
            if task["id"] == args.get("task_id"):
                return task
        raise ValueError("任务不存在，请先保存设置")

    def state(self, task, name, data=None):
        with closing(sqlite3.connect(self.control)) as con:
            if data is None:
                row = con.execute(
                    "SELECT data FROM state WHERE scope=? AND name=?",
                    (scope(task), name),
                ).fetchone()
                return json.loads(row[0]) if row else {}
            con.execute(
                "INSERT OR REPLACE INTO state VALUES(?,?,?)",
                (scope(task), name, json.dumps(data, ensure_ascii=False)),
            )
            con.commit()

    def remember(self, task, job):
        with closing(sqlite3.connect(self.control)) as con:
            con.execute(
                "INSERT INTO history VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (job["id"], scope(task), json.dumps(job, ensure_ascii=False)),
            )
            con.commit()

    def history(self):
        with closing(sqlite3.connect(self.control)) as con:
            return [
                json.loads(r[0])
                for r in con.execute(
                    "SELECT data FROM history ORDER BY rowid DESC LIMIT 50"
                )
            ]

    def status(self):
        with self.lock:
            history = self.history()
            return {
                "tasks": self.form()["tasks"],
                "preview": self.preview,
                "job": dict(self.job) if self.job else next(iter(history), None),
                "history": history,
                "error": self.error,
            }

    def stop(self):
        with self.lock:
            self.stopped = True
            self.pending.clear()
            if self.retry_timer:
                self.retry_timer.cancel()
            self.stop_flag.set()
            self.preview = None

    def cancel(self):
        with self.lock:
            if self.job and self.job["status"] == "running":
                self.stop_flag.set()
                return {"ok": True}
            return {"ok": False, "error": "没有正在运行的任务"}

    def progress(self, done, total, message):
        with self.lock:
            self.job.update(done=done, total=total, message=str(message))

    def defer(self, task):
        self.pending[task["id"]] = None
        if self.retry_timer is None:
            self.retry_timer = threading.Timer(2, self.next_scheduled)
            self.retry_timer.daemon = True
            self.retry_timer.start()
        return {"ok": True, "queued": True}

    def next_scheduled(self):
        with self.lock:
            self.retry_timer = None
            if self.stopped or not self.pending:
                return
            task_id = next(iter(self.pending))
            if self.job and self.job["status"] == "running":
                self.defer(self.task({"task_id": task_id}))
                return
            self.pending.pop(task_id)
            self.start("scheduled", {"task_id": task_id})
            if self.pending:
                self.defer(self.task({"task_id": next(iter(self.pending))}))

    def start(self, kind, args):
        try:
            with self.lock:
                task = self.task(args)
                if self.stopped:
                    raise ValueError("设置已更改，请刷新后再试")
                if kind == "scheduled" and not task["interval"]:
                    raise ValueError("定时扫描已关闭")
                if self.job and self.job["status"] == "running":
                    if kind == "scheduled":
                        return self.defer(task)
                    raise ValueError("有任务正在执行，请稍后再试")
                preview = self.preview
                if kind == "execute" and (
                    not preview
                    or preview["task_id"] != task["id"]
                    or preview["token"] != args.get("token")
                ):
                    raise ValueError("预览已失效，请重新扫描")
                if kind == "rollback":
                    with closing(sqlite3.connect(self.control)) as con:
                        record = con.execute(
                            "SELECT data FROM history WHERE id=? AND scope=?",
                            (args.get("run_id"), scope(task)),
                        ).fetchone()
                    if not record or json.loads(record[0])["kind"] not in (
                        "execute",
                        "scheduled",
                        "artwork",
                        "art_replace",
                    ):
                        raise ValueError("找不到此任务的发布记录")
                if kind in ("art_replace", "artwork") and task["art_locked"]:
                    raise ValueError("图片已锁定，请先在配置页解锁")
                handle = self.lease()
                try:
                    if kind in ("preview", "execute", "scheduled", "rollback"):
                        self.preview = None
                    self.stop_flag.clear()
                    job = new_job(task, kind)
                    self.remember(task, job)
                    self.job = job
                    threading.Thread(
                        target=self.worker,
                        args=(kind, task, dict(args), preview, handle),
                        daemon=True,
                    ).start()
                    return {"ok": True, "job_id": job["id"]}
                except BaseException:
                    handle.close()
                    raise
        except BlockingIOError:
            with self.lock:
                if kind == "scheduled" and not self.stopped:
                    return self.defer(task)
            return {"ok": False, "error": "另一个整理操作正在进行"}
        except (ValueError, TypeError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def worker(self, kind, task, args, preview, handle):
        result = {}
        try:
            if kind == "rollback":
                result = writer.rollback(self.db, task, args["run_id"])
            elif kind == "test_image":
                image = art.generate(self.config, task["ai_theme"], "poster")
                result = {"image": uri(image)}
            elif kind == "artwork":
                result = self.images(
                    task,
                    select_rows(writer.previous(self.db, task), args),
                    bool(args.get("refresh")),
                )
            else:
                result = self.organize(kind, task, args, preview)
            status = (
                "cancelled"
                if self.stop_flag.is_set()
                else "error"
                if result.get("failed")
                else "done"
            )
            message = {
                "cancelled": "已取消，已发布的文件可在运行记录中核对",
                "error": "部分条目失败，请查看运行结果",
                "done": "已完成",
            }[status]
        except Exception as exc:
            status = "cancelled" if self.stop_flag.is_set() else "error"
            message = str(exc) or type(exc).__name__
            if self.config["ai_key"]:
                message = message.replace(self.config["ai_key"], "[密钥]")
        with self.lock:
            try:
                self.job.update(
                    status=status,
                    message=message,
                    finished_at=now(),
                    result={**self.job["result"], **result},
                )
                self.remember(task, self.job)
            finally:
                handle.close()

    def scan(self, task, choices, reorder):
        owned = writer.previous(self.db, task)
        known = {r["rel"] for r in owned}
        reserved = self.state(task, "reserved")
        previous = owned + [r for k, r in reserved.items() if k not in known]
        resets = {rel for rel, choice in choices.items() if choice.get("reset")}
        for row in previous:
            if row["rel"] in resets:
                row.pop("decision", None)
        effective = {
            rel: choice for rel, choice in choices.items() if rel not in resets
        }
        return planner.plan(
            dict(task, _cancelled=self.stop_flag.is_set), previous, effective, reorder
        )

    def organize(self, kind, task, args, preview):
        self.progress(0, 0, "正在读取目录和编号")
        saved = self.state(task, "choices")
        identities = self.state(task, "identities")
        for rel in list(saved):
            try:
                stat = (Path(task["source"]) / rel).stat()
                current = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
            except OSError:
                current = None
            if identities.get(rel) != current:
                saved.pop(rel)
        if kind == "execute":
            choices, reorder = preview["overrides"], preview["reorder"]
        else:
            supplied = args.get("overrides") or {}
            if not isinstance(supplied, dict) or not all(
                isinstance(v, dict) for v in supplied.values()
            ):
                raise ValueError("确认选项格式错误")
            choices, reorder = {**saved, **supplied}, bool(args.get("reorder"))
        data = self.scan(task, choices, reorder)
        if self.stop_flag.is_set():
            return {}
        if kind == "preview":
            with self.lock:
                if not self.stopped:
                    self.preview = dict(
                        data,
                        token=uuid.uuid4().hex,
                        task_id=task["id"],
                        reorder=reorder,
                        overrides=choices,
                    )
            return {"rows": len(data["rows"]), "skipped": data["skipped"]}
        rows = select_rows(data["rows"], args)
        if kind == "execute" and rows != select_rows(preview["rows"], args):
            raise ValueError("源文件、目标库或编号自预览后已变化，请重新扫描确认")
        if not rows:
            raise ValueError("此范围没有可整理的条目")
        # Confirmations for a replaced file bind to this identity. Future replacements need fresh review.
        selected = {r["rel"]: r for r in rows}
        for rel, choice in choices.items():
            if rel in selected:
                saved[rel] = choice
                identities[rel] = [
                    selected[rel].get(k) for k in ("dev", "ino", "size", "mtime_ns")
                ]
        self.state(task, "choices", saved)
        self.state(task, "identities", identities)
        reserved = self.state(task, "reserved")
        for r in rows:
            if (
                r["status"] in ("conflict", "skipped")
                and r.get("episode")
                and r.get("dest")
            ):
                reserved[r["rel"]] = r
            else:
                reserved.pop(r["rel"], None)
        self.state(task, "reserved", reserved)
        result = writer.publish(
            self.db,
            task,
            rows,
            self.job["id"],
            self.progress,
            self.stop_flag.is_set,
            art.local_art,
        )
        result["run_id"] = self.job["id"]
        if (
            task["art"] == "ai"
            and not task["art_locked"]
            and not self.stop_flag.is_set()
        ):
            try:
                result["artwork"] = self.images(
                    task, select_rows(writer.previous(self.db, task), args), False
                )
                if result["artwork"]["errors"]:
                    result.setdefault("art_errors", []).extend(
                        result["artwork"]["errors"]
                    )
            except (ValueError, OSError) as exc:
                result["art_errors"] = [str(exc)]
        return result

    def images(self, task, rows, refresh):
        if task["art_locked"]:
            raise ValueError("图片已锁定")
        marks = self.state(task, "artwork")
        cache = self.directory / "covers"
        cache.mkdir(exist_ok=True)
        seen, calls, written, errors = set(), 0, 0, []
        for row in rows:
            if self.stop_flag.is_set():
                break
            if not row.get("target_identity"):
                continue
            for kind, rel in art.locations(row).items():
                if rel in seen or rel in row.get("protected_art", ()):
                    continue
                seen.add(rel)
                dest = Path(task["target"]) / rel
                current = marks.get(art_signature(dest))
                if current == "manual":
                    continue
                if task["art"] == "local":
                    source = Path(task["source"]) / row["rel"]
                    im = art.local_image(
                        task, row, source, Path(task["target"]) / row["dest"], kind
                    )
                    with tempfile.TemporaryDirectory(dir=self.directory) as temp:
                        file = art.save_jpeg(im, Path(temp))
                        out = writer.install_art(
                            self.db,
                            task,
                            row,
                            self.job["id"],
                            {rel: file},
                            replace=refresh,
                        )
                    written += out["written"]
                    errors.extend(out["errors"])
                    continue
                if kind == "fanart" or kind == "episode" and not task["ai_episodes"]:
                    continue
                key = art.art_cache_key(self.config, task, row, kind)
                if not refresh and current == key:
                    continue
                if (
                    art.source_art(task, row, Path(task["source"]) / row["rel"], kind)
                    is not None
                ):
                    continue
                image_file = cache / (key + ".jpg")
                if refresh or not image_file.exists():
                    if calls >= task["ai_limit"]:
                        continue
                    self.progress(calls, task["ai_limit"], "正在生成图片")
                    calls += 1
                    try:
                        backdrop = art.generate(self.config, task["ai_theme"], kind)
                        cover = art.cover(
                            kind, art.title_of(kind, row), row["show"], backdrop
                        )
                        art.save_jpeg(cover, cache).replace(image_file)
                    except (ValueError, OSError) as exc:
                        errors.append(str(exc))
                        return dict(
                            generated=calls, written=written, failed=1, errors=errors
                        )
                if self.stop_flag.is_set():
                    break
                outcome = writer.install_art(
                    self.db, task, row, self.job["id"], {rel: image_file}, replace=True
                )
                errors.extend(outcome["errors"])
                if outcome["written"]:
                    marks[art_signature(dest)] = key
                    self.state(task, "artwork", marks)
                    written += 1
        return dict(generated=calls, written=written, failed=len(errors), errors=errors)

    def poster_row(self, args):
        task = self.task(args)
        if (
            not args.get("show")
            or args.get("episode") is not None
            and args.get("season") is None
        ):
            raise ValueError("请选择已整理的剧、季或集")
        rows = select_rows(writer.previous(self.db, task), args)
        if not rows:
            raise ValueError("此范围尚未发布视频，整理后可以预览图片")
        row = rows[0]
        kind = (
            "episode"
            if args.get("episode") is not None
            else "season"
            if args.get("season") is not None
            else "poster"
        )
        return task, row, kind, art.locations(row)[kind]

    def poster(self, args, replace=False):
        try:
            with self.lock:
                if self.stopped:
                    raise ValueError("设置已更改，请刷新页面")
                with self.lease():
                    task, row, kind, rel = self.poster_row(args)
                    if replace:
                        if task["art_locked"]:
                            raise ValueError("图片已锁定")
                        data = args.get("image", "")
                        if (
                            not isinstance(data, str)
                            or len(data) > (8 * 1024 * 1024 + 2) // 3 * 4 + 64
                        ):
                            raise ValueError("图片超过 8 MiB")
                        im = ImageOps.fit(art.decode_image(data), art.SIZES[kind])
                        job = new_job(task, "art_replace")
                        self.remember(task, job)
                        try:
                            with tempfile.TemporaryDirectory(
                                dir=self.directory
                            ) as temp:
                                photo = art.save_jpeg(im, Path(temp))
                                result = writer.install_art(
                                    self.db,
                                    task,
                                    row,
                                    job["id"],
                                    {rel: photo},
                                    replace=True,
                                )
                            if not result["written"]:
                                raise ValueError(
                                    "图片由其他程序维护或身份已变更，已保留原图"
                                )
                            marks = self.state(task, "artwork")
                            marks[art_signature(Path(task["target"]) / rel)] = "manual"
                            self.state(task, "artwork", marks)
                            job["result"].update(result)
                            job.update(
                                status="done", done=1, total=1, message="已更换图片"
                            )
                        except Exception as exc:
                            job.update(status="error", message=str(exc))
                            raise
                        finally:
                            job["finished_at"] = now()
                            self.remember(task, job)
                            self.job = job
                        return {"ok": True, "result": job["result"]}
                    root = Path(task["target"])
                    path = root / rel
                    if (
                        path.resolve() != path
                        or not path.is_relative_to(root)
                        or not path.is_file()
                        or path.stat().st_size > art.LIMIT
                    ):
                        raise ValueError("没有可预览的本地图片")
                    return {"ok": True, "image": uri(art._load(path.read_bytes()))}
        except BlockingIOError:
            return {"ok": False, "error": "整理任务正在运行，请稍后查看图片"}
        except (ValueError, TypeError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
