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

from .cover_draft import CoverDraft
from . import artwork as art
from . import backup_cleanup, directory_status, forget, mappings, ordering, planner, poster_preview, retry, titles, writer


def overlaps(a, b):
    return a == b or a in b.parents or b in a.parents


def integer(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label}需要非负整数")
    return value


def provider_config(data, last, prefix, label, endpoint, required):
    """
    校验一个独立 AI 服务的配置并保留与原地址绑定的密钥。

    :param data: 本次提交的配置。
    :param last: 已保存的配置。
    :param prefix: 服务字段前缀。
    :param label: 服务类型描述。
    :param endpoint: 地址校验函数。
    :param required: 是否启用了该服务。
    :return: 地址、模型和密钥组成的字典。
    """
    url_key, model_key, secret_key = (prefix + suffix for suffix in ("_url", "_model", "_key"))
    url = str(data.get(url_key, last.get(url_key)) or "").strip()
    model = str(data.get(model_key, last.get(model_key)) or "").strip()
    if required and not url:
        raise ValueError(f"请填写{label}服务地址")
    if required and not model:
        raise ValueError(f"请填写{label}模型")
    if url:
        endpoint(url)
    saved_key = last.get(secret_key, "") if url == last.get(url_key) else ""
    key = data.get(secret_key, saved_key) or ""
    if key == art.MASK:
        if not saved_key:
            raise ValueError(f"{label}服务地址已变更，请重新填写或清除密钥")
        key = saved_key
    if not isinstance(key, str) or any(ord(c) < 32 for c in key):
        raise ValueError(f"{label}密钥格式错误")
    return {url_key: url, model_key: model, secret_key: key}


def normalize(data, last):
    """
    校验整理任务和图像服务配置。仅 AI 任务要求主题、地址和模型；
    本地模式可省略共享图像服务字段，沿用已经保存的配置。

    :param data: 本次提交的任务及配置。
    :param last: 上一次保存的配置，用于复用地址和与地址绑定的凭据。
    :return: 校验后的配置。
    """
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
        if overlaps(src, dst) or any(overlaps(dst, Path(old["source"])) or overlaps(src, Path(old["target"]))
                                     for old in tasks):
            raise ValueError("目标目录不能与本任务或其他任务的源目录重叠")
        for k, values in [
            ("transfer", ("link", "link_copy", "copy")),
            ("compat", ("original", "remux", "transcode")),
            ("art", ("local", "ai")),
            ("ordering", ("rules", "ai")),
        ]:
            task[k] = item.get(k, values[0])
            if task[k] not in values:
                raise ValueError("请选择有效的传输、封装、图片和排序方式")
        for k in ("ai_episodes", "art_locked"):
            task[k] = item.get(k, False)
            if type(task[k]) is not bool:
                raise ValueError("图片开关无效")
        task["backup_days"] = integer(item.get("backup_days", 30), "撤销备份保留天数")
        task["interval"] = integer(item.get("interval", 0), "扫描间隔")
        task["ai_limit"] = integer(item.get("ai_limit", 3), "出图上限")
        exts = item.get("extensions", [])
        if not isinstance(exts, list) or not all(
            isinstance(e, str) and re.fullmatch(r"\.?[A-Za-z0-9]+", e) for e in exts
        ):
            raise ValueError("自定义扩展名格式错误")
        task["extensions"] = sorted({"." + e.lower().lstrip(".") for e in exts})
        tasks.append(task)
    image_config = provider_config(data, last, "ai", "图像", art.image_endpoint,
                                   any(task["art"] == "ai" for task in tasks))
    if any(task["art"] == "ai" and not task["ai_theme"] for task in tasks):
        raise ValueError("请选择 AI 生图的任务填写允许发送的主题词")
    text_config = provider_config(data, last, "order_ai", "文本", ordering.text_endpoint,
                                  any(task["ordering"] == "ai" for task in tasks))
    return dict(
        tasks=tasks,
        **image_config,
        **text_config,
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



def ai_review_report(data, show=None):
    """标出全量预览的不可执行视频；人工明确跳过不作为阻断项。"""
    for row in data["rows"]:
        status = row["status"]
        row["ai_unresolved"] = not row.get("ai_acknowledged", False) and bool(
            status in ("conflict", "missing")
            or (status == "skipped" and row.get("reason") != "人工跳过")
            or (status == "duplicate" and row.get("duplicate_blocked"))
        )
    scoped = select_rows(data["rows"], {"show": show})
    return dict(ai_review_required=True, ai_review_summary=dict(
        resolved=sum(bool(row.get("ai_reviewed")) and row["status"] in ("ready", "existing") for row in scoped),
        unresolved=len(ai_unresolved_rows(data["rows"], {"show": show})),
    ))


def ai_unresolved_rows(rows, args):
    """返回所选执行范围的完整未通过复核清单，未知季或集归属的疑点不得绕过门禁。"""
    show, season, episode = args.get("show"), args.get("season"), args.get("episode")
    return [dict(rel=row["rel"], show=row["show"], season=row["season"], episode=row["episode"],
                 reason=row.get("reason") or "需要核对")
            for row in rows if row.get("ai_unresolved")
            and (not show or not row["show"] or show == row["show"])
            and (season is None or row.get("ai_scope_unknown") or row["season"] == int(season))
            and (episode is None or not row["episode"] or row["episode"] == int(episode))]

def retry_artwork(task, row, source, media, temp):
    """只生成重试预览已确认的缺失图片，不重新处理别的已有分集或季。"""
    wanted = set(row.get("retry_assets", {}).get("art", []))
    if not wanted or task.get("art_locked"):
        return {}
    return art.local_art(task, row, source, media, temp, only_paths=wanted)


def select_standalone(data, args):
    """独立资料属于剧或季，不纳入单集执行范围。"""
    return [] if args.get("episode") is not None else select_rows(data.get("standalone_files", []), args)


def material_report(data, rows, args):
    """
    按执行范围记录计划挂接数量，并列出相应源目录下没有归属的资料。

    :param data: 含未挂接资料的本次扫描结果。
    :param rows: 执行范围内的分集。
    :param args: 调用方选定的剧、季和集。
    :return: 计划挂接总数和本范围保留的源资料。
    """
    unassigned = data.get("unassigned_attachments", [])
    if args.get("show") or args.get("season") is not None or args.get("episode") is not None:
        depth = 1
        if args.get("episode") is not None:
            depth = None
        elif args.get("season") is not None:
            depth = 2
        folders = {Path(row["rel"]).parent.parts[:depth] for row in rows}
        if depth == 1 and not rows and args.get("show"):
            folders.add((args["show"],))
        unassigned = [item for item in unassigned if Path(item["rel"]).parent.parts[:depth] in folders]
    return {
        "attachments_planned": sum(len(row.get("attachments", ())) for row in rows),
        "standalone_planned": len(select_standalone(data, args)),
        "duplicates_planned": sum(r["status"] == "duplicate" and not r.get("duplicate_registered")
                                  and not r.get("duplicate_blocked") for r in rows),
        "unassigned_attachments": unassigned,
    }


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
        self.job = self.preview = self.cover_draft = None
        self._recent_history = []
        self.mapping_cache = mappings.SnapshotCache()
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
                "CREATE TABLE IF NOT EXISTS directory_pages (scope TEXT, directory TEXT, page INTEGER, data TEXT,"
                " PRIMARY KEY(scope,directory,page));"
                "CREATE TABLE IF NOT EXISTS state (scope TEXT, name TEXT, data TEXT, PRIMARY KEY(scope,name));"
            )
        # A process can die without closing its last job. Only the current lock owner may declare it interrupted.
        try:
            with self.lease():
                with closing(sqlite3.connect(self.control)) as con:
                    con.execute("DELETE FROM state WHERE name='download_markers'")
                    for jid, job_data in con.execute("SELECT id,data FROM history"):
                        job = json.loads(job_data)
                        result = job.get("result")
                        legacy_markers = result.pop("download_markers", None) if isinstance(result, dict) else None
                        legacy_message = (job.get("message") or "").startswith("目录下载中，已停止执行：")
                        if legacy_message:
                            job["message"] = "旧版本检测到未下载完成的文件，已停止本次整理"
                        if legacy_markers:
                            job["result"]["paused_directories"] = len(legacy_markers)
                        interrupted = job["status"] == "running"
                        if interrupted:
                            job.update(
                                status="error",
                                finished_at=now(),
                                message="服务重启中断了运行，可重新预览或撤销已发布产物",
                            )
                        if interrupted or legacy_markers is not None or legacy_message:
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
            "order_ai_key": art.MASK if self.config.get("order_ai_key") else "",
            "form_error": self.error,
        }

    def delegated_sources(self, task):
        source = Path(task["source"])
        descendants = {}
        for other in self.config["tasks"]:
            root = Path(other["source"])
            if source in root.parents:
                descendants.setdefault(root.relative_to(source), []).append(other["name"])
        # 遇到最近的子任务就停止遍历，更深层归属由该子任务自己的目录列表展示。
        return {path.as_posix(): owners for path, owners in descendants.items()
                if not any(parent in descendants for parent in path.parents)}

    def task(self, args):
        for task in self.config["tasks"]:
            if task["id"] == args.get("task_id"):
                return dict(task, _delegated_sources=self.delegated_sources(task))
        raise ValueError("任务不存在，请先保存设置")

    def source_directories(self, args):
        try:
            task = self.task(args)
            source = Path(task["source"])
            saved = self.state(task, "directory_status")
            with writer._directory(source) as fd, os.scandir(fd) as entries:
                names = planner.ordered(e.name for e in entries if e.name.casefold() not in ("@eadir", "eadir")
                                        and e.is_dir(follow_symlinks=False))
            delegated = task["_delegated_sources"]
            directories = []
            for name in names:
                if name in delegated:
                    directories.append(dict(name=name, kind="delegated", managed_by=delegated[name]))
                    continue
                entry = dict(name=name, kind=planner.source_directory_kind(name), summary=saved.get(name))
                children = [{"path": rel[len(name) + 1:], "tasks": owners} for rel, owners in delegated.items()
                            if rel.startswith(name + "/")]
                if children:
                    entry["delegated_subdirs"] = children
                directories.append(entry)
            return {"ok": True, "directories": directories}
        except (ValueError, OSError, sqlite3.Error) as exc:
            return {"ok": False, "error": f"无法读取源目录：{exc}"}

    def directory_records(self, args):
        try:
            task = self.task(args)
            name = args.get("source_dir")
            planner.validate_directory_name(name)
            planner.check_directory_owner(task, name)
            page = args.get("page", 1)
            if type(page) is not int or not 1 <= page <= 2**31:
                raise ValueError("页码无效")
            result = directory_status.read(self.control, scope(task), name, page)
            if result is None:
                result = directory_status.read_ledger(self.db, task, name, page)
            return dict(ok=True, page=page, page_size=directory_status.PAGE_SIZE, **result)
        except (ValueError, OSError, sqlite3.Error) as exc:
            return {"ok": False, "error": f"无法读取目录记录：{exc}"}

    def save_directory_records(self, task, records, stale=()):
        directory_status.save(self.control, scope(task), task.get("_source_dir"), records, now(), stale)

    def cleanup_backups(self, task_id):
        with self.lock:
            if self.stopped:
                return {"removed": 0}
            task = self.task({"task_id": task_id})
            try:
                handle = self.lease()
            except BlockingIOError:
                return {"removed": 0}
        with handle:
            return backup_cleanup.cleanup(self.db, self.control, task)

    def forget_show(self, args):
        try:
            with self.lock, self.lease():
                if self.stopped:
                    raise ValueError("设置已更改，请刷新页面")
                task = self.task(args)
                token = args.get("token")
                result = forget.check_or_forget(self.db, self.control, task, scope(task), args.get("show"), token)
                if token is not None:
                    if self.preview and self.preview["task_id"] == task["id"]:
                        self.preview = None
                    self.mapping_cache = mappings.SnapshotCache()
                return {"ok": True, **result}
        except BlockingIOError:
            return {"ok": False, "error": "整理任务正在运行，请稍后再试"}
        except (KeyError, ValueError, TypeError, RuntimeError, OSError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}

    def mappings(self, args):
        """
        只读查询当前任务的文件清单。查询不获取整理工作的独占锁，也不触发恢复或扫描。

        :param args: 任务 ID、剧季、文件类型、关键词和分页条件。
        :return: 当前已提交映射及筛选项，或查询失败原因。
        """
        try:
            task = self.task(args)
            return {"ok": True, **mappings.query_mappings(
                self.db, task, show=args.get("show"), season=args.get("season"),
                kind=args.get("kind"), query=args.get("query", ""),
                page=args.get("page", 1), page_size=args.get("page_size", 50),
                facet_kind=args.get("facet_kind"), cache=self.mapping_cache,
            )}
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc)}
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            message = "清单正在写入，请稍后重试" if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else "无法读取文件映射清单"
            return {"ok": False, "error": message}
        except (sqlite3.Error, OSError):
            return {"ok": False, "error": "无法读取文件映射清单"}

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

    def history(self, timeout=5.0):
        """
        读取最近五十条已持久化的批次记录。

        :param timeout: 等待 SQLite 写锁的秒数。
        :return: 按最新批次在前排列的记录列表。
        """
        with closing(sqlite3.connect(self.control, timeout=timeout)) as con:
            return [
                json.loads(r[0])
                for r in con.execute(
                    "SELECT data FROM history ORDER BY rowid DESC LIMIT 50"
                )
            ]

    def status(self):
        """
        返回实时进度。历史库暂时被写入锁定时沿用上次成功读取的记录。

        :return: 任务、进度、最近历史和历史延迟标记。
        """
        with self.lock:
            delayed = False
            try:
                self._recent_history = self.history(timeout=0.1)
            except sqlite3.OperationalError as exc:
                primary_code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if primary_code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                delayed = True
            history = self._recent_history
            return {
                "tasks": self.form()["tasks"],
                "preview": self.preview,
                "job": dict(self.job) if self.job else next(iter(history), None),
                "history": history,
                "history_delayed": delayed,
                "error": self.error,
            }

    def stop(self):
        with self.lock:
            self.stopped = True
            self.pending.clear()
            if self.retry_timer:
                self.retry_timer.cancel()
            self.stop_flag.set()
            self.preview = self.cover_draft = None

    def cancel(self, args=None):
        with self.lock:
            if args and args.get("job_id") and (not self.job or self.job["id"] != args["job_id"] or self.job["task_id"] != args.get("task_id")):
                return {"ok": False, "error": "本次操作已结束"}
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

    def cover_context(self, task, args, mode, preview):
        if mode == "artwork":
            rows = writer.previous(self.db, task, shows={args["show"]} if args.get("show") else None)
            changes = {}
        else:
            rows = preview["rows"]
            changes = args["_title_changes"]
        selected = select_rows(rows, args)
        shows = sorted({changes.get(titles.folder(r["rel"]), r["show"]) for r in selected
                        if r["status"] in ("ready", "existing")})
        if mode == "execute":
            # 重建整目录时，所选行可能仅含独立资料。
            extra = {key: name for key, name in changes.items()
                     if preview["directory_names"][key]["organized"] and name not in shows}
            if extra:
                published = {titles.folder(r["rel"]) for r in writer.previous(self.db, task)}
                shows = sorted(set(shows) | {name for key, name in extra.items() if key in published})
        binding = (scope(task), mode, preview["token"] if mode == "execute" else None,
                   args.get("show"), args.get("season"), args.get("episode"), sorted(changes.items()), shows)
        return binding, shows, selected

    def cover_preview(self, args):
        """仅在生成结束后按剧返回两张缩小的预览，轮询不携带图片或扫描清单。"""
        with self.lock:
            job = self.job or {}
            current = (job.get("id") == args.get("job_id") and job.get("kind") == "prepare_covers"
                       and job.get("task_id") == args.get("task_id"))
            if current and job["status"] == "running":
                return dict(ok=True, status="running", message=job["message"])
            if current and job["status"] != "done":
                return dict(ok=False, error=job["message"])
            draft = self.cover_draft
            if (not draft or self.stopped or draft.job_id != args.get("job_id")
                    or draft.task_id != args.get("task_id")):
                return {"ok": False, "error": "封面预览已更新，请重新打开"}
            show = args.get("cover_show") or next(iter(draft.shows), "")
            if show and show not in draft.shows:
                return dict(ok=False, error="该剧不在本次封面预览中")
            kinds = ("poster",) if draft.season is not None else ("poster", "fanart")
            title = draft.titles.get(show, show)
            return dict(ok=True, status="done", cover_id=draft.id, shows=draft.shows, show=show, title=title,
                        images={k: uri(draft.render(show, k, title)) for k in kinds} if show else {},
                        prompt=draft.prompts.get(show, ""))

    def season_cover(self, task, rows, draft):
        if not rows or len(draft.shows) != 1:
            raise ValueError("请选择已入库的剧和季")
        row = rows[0]
        marks = self.state(task, "artwork")
        for kind in ("poster", "fanart", "season"):
            dest = art.locations(row)[kind]
            if dest in row.get("protected_art", ()):
                continue
            key = marks.get(art_signature(Path(task["target"]) / dest), "")
            if re.fullmatch(r"master:[0-9a-f]{64}", key):
                path = self.directory / "covers" / "masters" / (key[7:] + ".jpg")
                if path.is_file():
                    draft.files[row["show"]] = path
                    draft.titles[row["show"]] = art.title_of("season", row)
                    return
        raise ValueError("此剧还没有可复用的 AI 底图。请先选择整剧，生成并确认一次横竖封面。")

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
                preparing = kind == "prepare_covers"
                mode = args.get("cover_mode", "execute") if preparing else kind
                if preparing and (mode not in ("execute", "artwork") or task["art"] != "ai" or task["art_locked"]):
                    raise ValueError("请选择已解锁的 AI 生图任务")
                if mode == "execute" and (
                    not preview
                    or preview["task_id"] != task["id"]
                    or preview["token"] != args.get("token")
                ):
                    raise ValueError("预览已失效，请重新扫描")
                if mode == "execute":
                    args = dict(args, _title_changes=titles.requested(preview, args))
                directory = args.get("source_dir")
                if mode == "execute":
                    if "source_dir" in args and directory != preview.get("source_dir"):
                        raise ValueError("执行范围与预览不一致，请重新扫描")
                    directory = preview.get("source_dir")
                if directory is not None:
                    if mode not in ("preview", "retry_preview", "execute"):
                        raise ValueError("此操作不支持选择子目录")
                    planner.validate_directory_name(directory)
                    planner.check_directory_owner(task, directory)
                    planner.scan_directory(Path(task["source"]), directory)
                    task = dict(task, _source_dir=directory)
                if mode == "execute" and preview.get("ai_review_required"):
                    unresolved = ai_unresolved_rows(preview["rows"], args)
                    if unresolved:
                        raise ValueError(f"AI 全局复核未通过：所选范围仍有 {len(unresolved)} 个视频待核对，请先处理预览中的疑点")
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
                    previous_job = json.loads(record[0])
                    if previous_job.get("result", {}).get("backup_expired"):
                        raise ValueError("本批次的撤销备份已到期清理")
                    changed = previous_job.get("result", {}).get("affected_directories")
                    if changed is None and previous_job.get("source_dir"):
                        changed = [previous_job["source_dir"]]
                    args = dict(args, _invalidate_dirs=changed if previous_job["kind"] in ("execute", "scheduled") else [])
                if kind in ("art_replace", "artwork") and task["art_locked"]:
                    raise ValueError("图片已锁定，请先在配置页解锁")
                handle = self.lease()
                try:
                    if mode in ("execute", "artwork") and task["art"] == "ai" and not task["art_locked"]:
                        binding, shows, selected = self.cover_context(task, args, mode, preview)
                        draft = self.cover_draft
                        matches = draft and draft.binding == binding and draft.id and draft.id == args.get("cover_id")
                        if preparing:
                            prompt = args.get("prompt", task["ai_theme"])
                            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
                                raise ValueError("提示词须为 1 至 4000 个字符")
                            season = args.get("season") if mode == "artwork" else None
                            if "cover_id" in args:
                                show = args.get("cover_show")
                                if not matches or show not in shows or season is not None:
                                    raise ValueError("待重做的封面已失效，请重新预览")
                                draft = draft.copy_for_edit()
                                requests = [show]
                            else:
                                draft = CoverDraft(binding, shows, task["id"], season)
                                requests = shows
                                if season is not None:
                                    self.season_cover(task, selected, draft)
                                    requests = []
                            if len(requests) > task["ai_limit"]:
                                raise ValueError(f"这次需要生成 {len(requests)} 张底图，超过任务上限 {task['ai_limit']}。请缩小范围或调高上限。")
                            args = dict(args, _draft=draft, _requests=requests, _prompt=prompt.strip())
                        elif shows and not matches:
                            raise ValueError("请先生成并确认本次执行范围的横图和竖图")
                        elif matches:
                            task = dict(task, _cover_draft=draft, ai_episodes=mode == "execute" and task["ai_episodes"],
                                        _episode_budget={"left": max(0, task["ai_limit"] - len(shows))})
                    scheduled_review = kind == "scheduled" and task["art"] == "ai" and not task["art_locked"]
                    # 在工作线程开始写入前保留最近一致清单；仅供页面查询忙锁时读旧快照。
                    if kind in ("preview", "retry_preview", "execute", "scheduled", "rollback", "artwork"):
                        self.mapping_cache.seed(self.db, task)
                    if kind in ("preview", "retry_preview", "execute", "scheduled", "rollback") and not scheduled_review:
                        self.preview = self.cover_draft = None
                    if kind == "artwork" and task.get("_cover_draft"):
                        self.cover_draft = None
                    self.stop_flag.clear()
                    job = new_job(task, kind)
                    if directory is not None:
                        job["source_dir"] = directory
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
                saved = self.state(task, "directory_status")
                changed = args["_invalidate_dirs"]
                for name in saved if changed is None else changed:
                    if name in saved:
                        saved[name]["stale"] = True
                self.state(task, "directory_status", saved)
                result = writer.rollback(self.db, task, args["run_id"])
            elif kind == "prepare_covers":
                draft = args["_draft"]
                draft.generate(self.config, args["_prompt"], args["_requests"], self.progress, self.stop_flag.is_set)
                with self.lock:
                    if not self.stop_flag.is_set():
                        draft.job_id = self.job["id"]
                        self.cover_draft = draft
                result = dict(generated=len(args["_requests"]))
            elif kind == "scheduled" and task["art"] == "ai" and not task["art_locked"]:
                if preview is None:
                    result = self.organize("preview", task, args, None)
                result.update(awaiting_covers=True, rollback_available=False)
            elif kind == "test_image":
                image = art.generate(self.config, task["ai_theme"], "poster")
                result = {"image": uri(image)}
            elif kind == "artwork":
                result = self.images(
                    task,
                    [] if task.get("_cover_draft") else select_rows(writer.previous(self.db, task), args),
                    bool(args.get("refresh")),
                    covers_only=args.get("covers_only") is True,
                )
            else:
                result = self.organize(kind, task, args, preview)
            status = (
                "cancelled"
                if self.stop_flag.is_set()
                else "error"
                if (result.get("failed") or result.get("attachments_failed") or result.get("standalone_failed")
                    or result.get("duplicates_failed") or result.get("ai_blocked") or result.get("recovery_failed") or result.get("art_errors") or (result.get("retry_only") and (
                        result.get("errors") or result.get("art_errors") or result.get("artwork", {}).get("failed"))))
                else "done"
            )
            message = {
                "cancelled": "已取消，已发布的文件可在运行记录中核对",
                "error": "部分条目失败，请查看运行结果",
                "done": "已完成",
            }[status]
            if result.get("awaiting_covers"):
                message = "请在扫描预览中确认 AI 封面后执行整理"
            if status == "error" and result.get("ai_blocked"):
                message = f"AI 全局复核未通过：仍有 {result['ai_blocked']} 个视频待核对，未开始整理"
        except Exception as exc:
            status = "cancelled" if self.stop_flag.is_set() else "error"
            message = str(exc) or type(exc).__name__
            for key_name in ("ai_key", "order_ai_key"):
                secret = self.config.get(key_name)
                if secret:
                    message = message.replace(secret, "[密钥]")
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

    def scan(self, task, choices, reorder, ranker=None, preserve_titles=False, retry_only=False):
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
        previous_standalone = writer.previous_standalone(self.db, task)
        saved_names = titles.aliases(self.db, task)
        scan_task = dict(task, _cancelled=self.stop_flag.is_set, _directory_titles=saved_names)
        data = planner.plan(
            scan_task, previous, effective, reorder,
            ranker=ranker, preserve_titles=preserve_titles,
            previous_standalone=previous_standalone,
            previous_duplicates=writer.previous_duplicates(self.db, task),
        )
        data["directory_names"] = titles.describe(task, data, owned, previous_standalone, saved_names, retry_only)
        # 先使用完整清单编号和检查冲突，再缩小至待重试文件，不能按子集重新定季集。
        if retry_only and not self.stop_flag.is_set():
            by_rel = {r["rel"]: r for r in owned}
            for row in data["rows"]:
                prior = by_rel.get(row.get("previous_rel") or row["rel"])
                if prior and row.get("previous_dest") and any(
                    row.get(key) != prior.get(key) for key in ("show", "season", "episode", "dest")
                ):
                    # 仅在筛选阶段拒绝旧集移动仍可能让其他新集占用释放的旧编号。
                    raise ValueError(f"重试不能改变已发布映射：{row['rel']}，请恢复原编号或使用普通扫描")
            if task.get("art") == "ai" and not task.get("art_locked"):
                scan_task["_retry_art_marks"] = self.state(task, "artwork")
            subset = retry.select_retry(self.db, scan_task, data, owned, previous_standalone)
            subset["_directory_records"] = directory_status.records(data, subset)
            if task.get("_title_rebuild"):
                subset["_full_plan"] = data
            return subset
        return data

    def organize(self, kind, task, args, preview):
        retry_only = kind == "retry_preview" or (kind == "execute" and bool(preview.get("retry_only")))
        self.progress(0, 0, "正在核对未整理和失败文件" if retry_only else "正在读取目录和编号")
        saved = self.state(task, "choices")
        identities = self.state(task, "identities")
        directory = task.get("_source_dir")
        for rel in list(saved):
            if not planner.in_scan_scope(rel, task):
                continue
            try:
                stat = (Path(task["source"]) / rel).stat()
                current = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
            except OSError:
                current = None
            if identities.get(rel) != current:
                saved.pop(rel)
        if kind == "execute":
            choices, reorder = preview["overrides"], preview["reorder"]
            ai_show = preview.get("ai_show")
            preserve_titles = preview.get("preserve_titles", False)
            if ai_show and args.get("show") != ai_show:
                raise ValueError("当前 AI 排序预览仅能执行所选剧的范围，请重新扫描")
        else:
            supplied = args.get("overrides") or {}
            if not isinstance(supplied, dict) or not all(
                isinstance(v, dict) for v in supplied.values()
            ):
                raise ValueError("确认选项格式错误")
            choices = {rel: value for rel, value in {**saved, **supplied}.items()
                       if planner.in_scan_scope(rel, task)}
            reorder = bool(args.get("reorder"))
            ai_show = args.get("ai_show") if kind == "preview" else None
            if retry_only and reorder:
                raise ValueError("重试不允许重排已发布映射，请使用普通扫描预览")
            preserve_titles = args.get("preserve_titles") is True and reorder
            if ai_show is not None and (not isinstance(ai_show, str) or not ai_show.strip()):
                raise ValueError("AI 排序范围须指定有效剧名")
        session = None
        ordering_report = {}
        if task.get("ordering", "rules") == "ai":
            if kind == "execute" and "ordering_snapshot" not in preview:
                raise ValueError("AI 排序预览已失效，请重新扫描")
            session = ordering.OrderingSession(
                self.config, cache=self.state(task, "ordering_cache"),
                frozen=preview["ordering_snapshot"] if kind == "execute" else None,
                cancelled=self.stop_flag.is_set,
            )
        def ranker(kind, context, candidates):
            """只向模型发送选定剧的候选；其他剧仍由规则计算以检查路径冲突。"""
            if ai_show and context[0] != ai_show:
                return None
            return session.rank(kind, context, candidates)

        changes = args.get("_title_changes", {}) if kind == "execute" else {}
        if changes:
            task = dict(task, _title_rebuild=True, _other_targets=[t["target"] for t in self.config["tasks"]
                                                                  if t["id"] != task["id"]])
        data = self.scan(task, choices, reorder, ranker if session else None, preserve_titles, retry_only)
        if self.stop_flag.is_set():
            return {}
        if session is not None:
            if kind == "execute":
                if session.snapshot != preview["ordering_snapshot"]:
                    raise ValueError("AI 排序候选自预览后已变化，请重新扫描确认")
                stats = preview["ai_ordering"]
                warnings = preview.get("ordering_warnings", [])
            else:
                stats = dict(used=session.used, fallback=session.fallback, cached=session.cached)
                warnings = session.warnings
                self.state(task, "ordering_cache", session.cache)
            ordering_report = dict(ai_ordering=stats, ordering_warnings=warnings,
                                   **ai_review_report(data, ai_show))
            data.update(ordering_report)
            data["warnings"].extend(warnings)
        downloading = data["skipped"].get("downloading", 0)
        download_report = {"downloading": downloading} if downloading else {}
        records = data.pop("_directory_records", None)
        if records is None:
            records = directory_status.records(data)
        if kind in ("preview", "retry_preview"):
            with self.lock:
                if not self.stopped and not self.stop_flag.is_set():
                    self.save_directory_records(task, records)
                    self.preview = dict(
                        data,
                        token=uuid.uuid4().hex,
                        task_id=task["id"],
                        source_dir=directory,
                        reorder=reorder,
                        overrides=choices,
                        ai_show=ai_show,
                        preserve_titles=preserve_titles,
                    )
                    if session is not None:
                        self.preview["ordering_snapshot"] = session.snapshot
            return {"rows": len(data["rows"]), "skipped": data["skipped"],
                    **material_report(data, data["rows"], {}), **ordering_report, **download_report,
                    **({"retry_only": True, "retry_summary": data["retry_summary"]} if retry_only else {})}
        rows = select_rows(data["rows"], args)
        standalone = select_standalone(data, args)
        if kind == "execute" and (rows != select_rows(preview["rows"], args)
                                  or standalone != select_standalone(preview, args)):
            raise ValueError("源文件、目标库或编号自预览后已变化，请重新扫描确认")
        if session is not None:
            unresolved = ai_unresolved_rows(data["rows"], args)
            if unresolved:
                return dict(written=0, existing=0, skipped=0, failed=0, ai_blocked=len(unresolved),
                            ai_unresolved_rows=unresolved,
                            errors=[f"{row['rel']} · {row['reason']}" for row in unresolved],
                            **material_report(data, rows, args), **ordering_report, **download_report,
                            **({"retry_only": True} if retry_only else {}))
        title_results = []
        if changes:
            full = data.pop("_full_plan", data)
            if session is not None:
                ai_review_report(full, None)
            # 先校验整批的来源，再逐目录提交。改名会扩大到源目录里的所有季和独立资料。
            plans = {}
            for key, name in changes.items():
                if data["directory_names"].get(key) != preview["directory_names"].get(key):
                    raise ValueError("目录剧名或整理映射已变化，请重新预览")
                if not retry_only:
                    for field in ("rows", "standalone_files", "unassigned_attachments"):
                        current = [r for r in full.get(field, ()) if titles.folder(r["rel"]) == key]
                        reviewed = [r for r in preview.get(field, ()) if titles.folder(r["rel"]) == key]
                        if current != reviewed:
                            raise ValueError("整目录的文件自预览后已变化，请重新扫描")
                if full["directory_names"][key]["organized"]:
                    plans[key] = full
                else:
                    plans[key] = dict(full, rows=rows, standalone_files=standalone,
                                      unassigned_attachments=material_report(data, rows, args)["unassigned_attachments"])
            marks = self.state(task, "artwork")
            for key, plan in plans.items():
                name = changes[key]
                def stage_images(db, staging):
                    return self.images(staging, writer.previous(db, staging), False, db=db, staged_marks=marks)
                def manual_art(path):
                    return marks.get(art_signature(path)) == "manual"
                try:
                    videos, documents = titles.renamed_plan(plan, key, name)
                    result = titles.rebuild(self.db, task, key, name, videos, documents, self.job["id"],
                                            self.progress, self.stop_flag.is_set, stage_images, manual_art)
                except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                    title_results.append(dict(failed=1, errors=[f"{key or name} · {exc}"]))
                    if self.stop_flag.is_set():
                        break
                    continue
                title_results.append(result)
                self.state(task, "artwork", marks)
                for rel, choice in saved.items():
                    if titles.folder(rel) == key:
                        choice.pop("show", None)
                self.state(task, "choices", saved)
                completed = directory_status.records(dict(rows=videos, standalone_files=documents))
                for record in completed.get(key, ()):
                    if record["state"] in ("pending", "duplicate_pending"):
                        record["state"] = "done" if record["state"] == "pending" else "duplicate_done"
                updated = {r["rel"]: r for r in completed.get(key, ())}
                records[key] = [updated.get(r["rel"], dict(r, show=name)) for r in records.get(key, [])]
                if key:
                    self.save_directory_records(dict(task, _source_dir=key), records)
            rows = [r for r in rows if titles.folder(r["rel"]) not in changes]
            standalone = [r for r in standalone if titles.folder(r["rel"]) not in changes]
            if not rows and not standalone:
                return titles.merge(dict(run_id=self.job["id"], affected_directories=list(changes), **download_report),
                                    title_results)
        if not rows and not standalone:
            report = material_report(data, rows, args)
            if report["unassigned_attachments"] or retry_only or downloading or data["skipped"].get("delegated_dirs"):
                return dict(written=0, existing=0, skipped=0, failed=0, **report, **ordering_report, **download_report,
                            **({"retry_only": True} if retry_only else {}))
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
        selected_items = rows + standalone
        affected = sorted({name for row in selected_items if (name := directory_status.folder(row))})
        self.save_directory_records(task, records, stale=affected)
        result = writer.publish(
            self.db,
            task,
            rows,
            self.job["id"],
            self.progress,
            self.stop_flag.is_set,
            (None if task["art_locked"] else retry_artwork) if retry_only else art.local_art,
            standalone_files=standalone,
            retry_only=retry_only,
        )
        result["run_id"] = self.job["id"]
        result["affected_directories"] = affected
        if retry_only:
            result["retry_only"] = True
        result.update(material_report(data, rows, args))
        result.update(ordering_report)
        result.update(download_report)
        if (
            task["art"] == "ai"
            and not result.get("recovery_failed")
            and not task["art_locked"]
            and not self.stop_flag.is_set()
        ):
            try:
                image_rows = select_rows(writer.previous(self.db, task), args)
                image_rows = [r for r in image_rows if planner.in_scan_scope(r["rel"], task) and titles.folder(r["rel"]) not in changes]
                if retry_only:
                    selected_files = {r["rel"] for r in rows if r["status"] in ("ready", "existing")
                                      and any(r.get("retry_assets", {}).get(kind) for kind in ("art", "ai_art"))}
                    wanted = {path for r in rows if r["rel"] in selected_files
                              for kind in ("art", "ai_art") for path in r["retry_assets"].get(kind, [])}
                    image_rows = [r for r in image_rows if r["rel"] in selected_files]
                    result["artwork"] = self.images(task, image_rows, False, only_paths=wanted, exclude_shows=set(changes.values()))
                else:
                    result["artwork"] = self.images(task, image_rows, False, exclude_shows=set(changes.values()))
                if result["artwork"]["errors"]:
                    result.setdefault("art_errors", []).extend(
                        result["artwork"]["errors"]
                    )
            except (ValueError, OSError) as exc:
                result["art_errors"] = [str(exc)]
        if not self.stop_flag.is_set() and directory_status.confirm_published(records, selected_items, result):
            self.save_directory_records(task, records)
        result["affected_directories"] = sorted(set(affected) | changes.keys())
        return titles.merge(result, title_results)

    def install_covers(self, db, task, marks, exclude_shows):
        draft = task["_cover_draft"]
        seen = set()
        masters = {}
        kept, written, errors = 0, 0, []
        with tempfile.TemporaryDirectory(dir=self.directory) as scratch:
            # 只选一集也会改变整剧的底图，因此同步同剧所有已经发布的季。
            series = set(draft.shows).difference(exclude_shows)
            library_task = {key: value for key, value in task.items() if key != "_source_dir"}
            assets = writer.previous(db, library_task, shows=series)
            for row in assets:
                if self.stop_flag.is_set():
                    break
                show = row["show"]
                if not row.get("target_identity"):
                    continue
                locations = art.locations(row)
                season_title = art.title_of("season", row)
                season_fanart = art.season_fanart(row)
                slots = [("poster", locations["season"], season_title)]
                if draft.season is None:
                    slots += [("poster", locations["poster"], show), ("fanart", locations["fanart"], show),
                              ("fanart", season_fanart, season_title)]
                elif int(draft.season) != row["season"]:
                    continue
                files = {}
                for kind, rel, title in slots:
                    if rel in seen:
                        continue
                    seen.add(rel)
                    if self.stop_flag.is_set():
                        break
                    signature = art_signature(Path(task["target"]) / rel)
                    if rel in row.get("protected_art", ()) or marks.get(signature) == "manual" or rel in task.get("_manual_art", ()):
                        kept += 1
                        continue
                    files[rel] = art.save_jpeg(draft.render(show, kind, title), Path(scratch))
                if files and not self.stop_flag.is_set():
                    if show not in masters:
                        masters[show] = draft.store_master(show, self.directory / "covers" / "masters")
                    out = writer.install_art(db, task, row, self.job["id"], files, replace=True, together=True)
                    written += out["written"]
                    kept += out["skipped"]
                    errors.extend(out["errors"])
                    for rel in files:
                        signature = art_signature(Path(task["target"]) / rel)
                        if signature and not out["errors"] and not out["skipped"]:
                            marks[signature] = "master:" + masters[show]
                for path in files.values():
                    path.unlink(missing_ok=True)
        return written, kept, errors

    def images(self, task, rows, refresh, covers_only=False, only_paths=None, *, db=None, staged_marks=None, exclude_shows=()):
        """
        生成或重做任务范围内的受管图片。

        :param task: 整理任务配置。
        :param rows: 已发布且目标身份可核实的分集。
        :param refresh: 是否更新已有受管图片。
        :param covers_only: 仅重做本地自动生成的剧、季封面，跳过源素材。
        :param only_paths: 重试预览中冻结的缺失图片路径；其他调用不限制。
        :return: 图片生成、写入和失败统计。
        """
        if task["art_locked"]:
            raise ValueError("图片已锁定")
        if covers_only and task["art"] != "local":
            raise ValueError("仅本地生图模式可重做自动生成的剧、季封面")
        db = self.db if db is None else db
        marks = self.state(task, "artwork") if staged_marks is None else staged_marks
        cache = self.directory / "covers"
        cache.mkdir(exist_ok=True)
        seen, calls, written, errors = set(), 0, 0, []
        kept = 0
        if task.get("_cover_draft"):
            written, kept, errors = self.install_covers(db, task, marks, exclude_shows)
            if staged_marks is None:
                self.state(task, "artwork", marks)
        pending_marks = False
        for row in rows:
            if self.stop_flag.is_set():
                break
            if not row.get("target_identity"):
                continue
            for kind, rel in art.locations(row).items():
                if task["art"] == "ai" and (kind != "episode" or not task["ai_episodes"]):
                    continue
                if only_paths is not None and rel not in only_paths:
                    continue
                if covers_only and kind not in ("poster", "season"):
                    continue
                if rel in seen or rel in row.get("protected_art", ()):
                    continue
                seen.add(rel)
                dest = Path(task["target"]) / rel
                signature = art_signature(dest)
                current = marks.get(signature)
                if current == "manual":
                    continue
                if task["art"] == "local":
                    source = Path(task["source"]) / row["rel"]
                    if covers_only:
                        if art.source_art(task, row, source, kind) is not None:
                            continue
                        if not art.is_generated_cover(task, row, kind, dest):
                            continue
                    im = art.local_image(
                        task, row, source, Path(task["target"]) / row["dest"], kind
                    )
                    with tempfile.TemporaryDirectory(dir=self.directory) as temp:
                        file = art.save_jpeg(im, Path(temp))
                        out = writer.install_art(
                            db,
                            task,
                            row,
                            self.job["id"],
                            {rel: file},
                            replace=refresh,
                        )
                    written += out["written"]
                    errors.extend(out["errors"])
                    continue
                key = art.art_cache_key(self.config, task, row, kind)
                if not refresh and current == key:
                    continue
                if (
                    art.source_art(task, row, Path(task["source"]) / row["rel"], kind)
                    is not None
                ):
                    continue
                # 只登记预览确认的待补图片或已能完整复现的本地模板。旧版未记录来源
                # 的原图即使当前源素材消失，也不能仅凭无标记将它判定为待重试占位图。
                if signature and current is None and (
                    (only_paths is not None and rel in only_paths)
                    or (kind in ("poster", "season") and art.is_generated_cover(task, row, kind, dest))
                ):
                    marks[signature] = "pending"
                    pending_marks = True
                image_file = cache / (key + ".jpg")
                if refresh or not image_file.exists():
                    budget = task.get("_episode_budget")
                    if calls >= task["ai_limit"] or (budget is not None and budget["left"] <= 0):
                        continue
                    self.progress(calls, task["ai_limit"], "正在生成图片")
                    calls += 1
                    if budget is not None:
                        budget["left"] -= 1
                    try:
                        backdrop = art.generate(self.config, task["ai_theme"], kind)
                        cover = art.cover(
                            kind, art.title_of(kind, row), row["show"], backdrop
                        )
                        art.save_jpeg(cover, cache).replace(image_file)
                    except (ValueError, OSError) as exc:
                        errors.append(str(exc))
                        if pending_marks and staged_marks is None:
                            self.state(task, "artwork", marks)
                        return dict(
                            generated=calls, written=written, failed=1, errors=errors
                        )
                if self.stop_flag.is_set():
                    break
                outcome = writer.install_art(
                    db, task, row, self.job["id"], {rel: image_file}, replace=True
                )
                errors.extend(outcome["errors"])
                if outcome["written"]:
                    marks[art_signature(dest)] = key
                    if staged_marks is None:
                        self.state(task, "artwork", marks)
                    pending_marks = False
                    written += 1
        if pending_marks and staged_marks is None:
            self.state(task, "artwork", marks)
        return dict(generated=calls, written=written, kept=kept, failed=len(errors), errors=errors)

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

    def view_poster(self, args):
        """从一致清单快照只读查看海报；不持有整理工作锁，不触发清单恢复。"""
        try:
            with self.lock:
                if self.stopped:
                    raise ValueError("设置已更改，请刷新页面")
                task = self.task(args)
                busy = bool(self.job and self.job["status"] == "running")
            if args.get("pair") is True:
                if any(k in args for k in ("season", "episode", "image_kind")):
                    raise ValueError("只有整剧支持成对查看横竖海报")
                shared = self.mapping_cache.read(self.db, writer._scope(task, writer._absolute(task["target"])))
                indexed = poster_preview.index_records(shared[0])
                pictures = {}
                for kind in ("poster", "fanart"):
                    query = dict(args, image_kind="fanart") if kind == "fanart" else args
                    try:
                        content, info = poster_preview.read_poster(self.db, task, query, self.mapping_cache, busy=busy,
                                                                  snapshot=shared, indexed=indexed)
                        pictures[kind] = dict(ok=True, image=uri(art._load(content)), **info)
                    except (ValueError, OSError) as exc:
                        pictures[kind] = dict(ok=False, error=str(exc))
                return dict(ok=True, **pictures)
            content, snapshot = poster_preview.read_poster(self.db, task, args, self.mapping_cache, busy=busy)
            return {"ok": True, "image": uri(art._load(content)), **snapshot}
        except (KeyError, ValueError, TypeError, OSError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}

    def poster(self, args, replace=False):
        if not replace:
            return self.view_poster(args)
        if "image_kind" in args:
            return {"ok": False, "error": "指定类型的图片仅支持只读查看"}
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
                        self.mapping_cache.seed(self.db, task)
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
        except BlockingIOError:
            return {"ok": False, "error": "整理任务正在运行，请稍后更换图片"}
        except (ValueError, TypeError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
