import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep

import pytest

from app.plugins.localseriesorganizer import runtime


def setup_job(tmp_path):
    source = tmp_path / "input"
    (source / "Show").mkdir(parents=True)
    (source / "Show" / "EP03 Video.mp4").write_bytes(b"test video")
    task = {
        "id": "one",
        "name": "Test",
        "source": str(source),
        "target": str(tmp_path / "library"),
    }
    return runtime.Engine(tmp_path / "private", {"tasks": [task]}), task


def finish(engine, name, **data):
    accepted = engine.start(name, {"task_id": "one", **data})
    assert accepted["ok"], accepted
    deadline = monotonic() + 20
    while monotonic() < deadline:
        job = engine.status()["job"]
        if job["status"] != "running":
            return job
        sleep(0.02)
    pytest.fail("job timed out")


def test_preview_identity_and_configuration_guard(tmp_path):
    engine, task = setup_job(tmp_path)
    assert finish(engine, "preview")["status"] == "done"
    preview = engine.status()["preview"]
    assert not Path(task["target"]).exists()
    (Path(task["source"]) / "Show" / "EP03 Video.mp4").write_bytes(b"another file")
    assert finish(engine, "execute", token=preview["token"])["status"] == "error"
    assert not Path(task["target"]).exists()
    assert not engine.start("execute", {"task_id": "one", "token": preview["token"]})[
        "ok"
    ]


def test_source_directory_listing_and_validation(tmp_path):
    engine, task = setup_job(tmp_path)
    root = Path(task["source"])
    for name in ("第10课", "第2课", "@eaDir", "EADIR", "BDMV"):
        (root / name).mkdir()
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    (root / "notes.pdf").touch()
    listing = engine.source_directories({"task_id": "one"})
    assert listing["ok"] and engine.job is None
    names = {d["name"]: d["kind"] for d in listing["directories"]}
    assert names == {"Show": "directory", "第2课": "directory", "第10课": "directory",
                     "BDMV": "disc"}
    assert list(names).index("第2课") < list(names).index("第10课")
    finish(engine, "preview")
    token = engine.preview["token"]
    for invalid in ("", ".", "..", "../Show", "Show/", "/etc", "Show/season", "link", "absent", "@eaDir", "BDMV", 1):
        assert not engine.start("preview", {"task_id": "one", "source_dir": invalid})["ok"]
        assert engine.preview["token"] == token


def test_directory_status_survives_restart_and_updates_only_the_scanned_folder(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    root = Path(task["source"])
    (root / "Empty").mkdir()
    (root / "Docs").mkdir()
    (root / "Docs/notes.pdf").touch()
    def summaries(e):
        return {d["name"]: d.get("summary") for d in e.source_directories({"task_id":"one"})["directories"]}
    assert summaries(engine) == {"Docs":None, "Empty":None, "Show":None}
    finish(engine, "preview")
    initial = summaries(engine)
    assert initial["Empty"]["counts"] == {}
    assert initial["Docs"]["counts"] == initial["Show"]["counts"] == {"pending":1}
    (root / "Docs/extra.pdf").touch()
    finish(engine, "preview", source_dir="Docs")
    updated = summaries(engine)
    assert updated["Docs"]["counts"] == {"pending":2}
    assert updated["Show"] == initial["Show"]
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    assert summaries(engine)["Docs"]["counts"] == {"done":2}
    run_id = engine.job["id"]
    finish(engine, "retry_preview", source_dir="Docs")
    assert engine.preview["standalone_files"] == []
    assert summaries(engine)["Docs"]["counts"] == {"done":2}
    finish(engine, "rollback", run_id=run_id)
    assert summaries(engine)["Docs"]["stale"]
    cached = engine.directory_records(dict(task_id="one", source_dir="Docs"))
    assert cached["stale"] and [r["state"] for r in cached["rows"]] == ["done", "done"]
    assert summaries(engine)["Show"] == initial["Show"]
    reopened = runtime.Engine(tmp_path / "private")
    monkeypatch.setattr(runtime.planner, "discover", lambda *a: pytest.fail("目录列表触发了扫描"))
    assert summaries(reopened) == summaries(engine)
    assert reopened.preview is None


def test_scoped_preview_rescan_and_execute_keep_the_original_root_and_skip_siblings(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    root = Path(task["source"])
    other = root / "Show extra"
    other.mkdir()
    (other / "EP01.mp4").write_bytes(b"other")
    (other / "docs").mkdir()
    (other / "docs" / "notes.pdf").write_bytes(b"notes")
    monkeypatch.setattr(runtime.art, "local_art", lambda *a: {})
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"], show="Show extra")["status"] == "done"
    (other / "EP01.mp4").unlink()
    (other / "docs" / "notes.pdf").unlink()
    (root / "Show" / "test.pdf").touch()
    (root / "Show" / "docs").mkdir()
    (root / "Show" / "docs" / "notes.pdf").touch()
    (root / "at-root.mp4").touch()
    walks = []
    walk = runtime.planner.os.fwalk
    def record_walk(path, *args, **kwargs):
        walks.append(Path(path))
        yield from walk(path, *args, **kwargs)
    monkeypatch.setattr(runtime.planner.os, "fwalk", record_walk)
    for route in ("retry_preview", "preview"):
        job = finish(engine, route, source_dir="Show")
        assert job["status"] == "done", job
        preview = engine.preview
        assert preview["source_dir"] == "Show"
        assert [r["rel"] for r in preview["rows"]] == ["Show/EP03 Video.mp4"]
        assert preview["rows"][0]["show"] == "Show"
        assert preview["rows"][0]["attachments"][0]["rel"] == "Show/test.pdf"
        assert [r["rel"] for r in preview["standalone_files"]] == ["Show/docs/notes.pdf"]
        assert not preview["unassigned_attachments"]
    assert not engine.start("execute", {"task_id":"one", "token":preview["token"], "source_dir":"Show extra"})["ok"]
    assert finish(engine, "execute", token=preview["token"])["status"] == "done"
    assert walks == [root / "Show"] * 3
    assert len(runtime.writer.previous(engine.db, task)) == 2
    finish(engine, "preview")
    assert any(r["rel"] == "Show extra/EP01.mp4" and r["status"] == "missing" for r in engine.preview["rows"])


def test_material_reports_survive_restart_and_respect_selected_show(tmp_path, monkeypatch):
    """
    扫描记录统计独立资料，执行记录只写入所选剧目录中的资料。
    """
    engine, task = setup_job(tmp_path)
    source = Path(task["source"])
    for show in ("Show", "Other"):
        notes = source / show / "讲义"
        notes.mkdir(parents=True)
        (notes / "独立讲义.pdf").write_bytes(b"orphan")
    (source / "Other" / "EP01.mp4").write_bytes(b"other video")
    (source / "Show" / "abc.pdf").write_bytes(b"lesson")
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    preview = finish(engine, "preview")
    assert preview["result"]["attachments_planned"] == 1
    assert preview["result"]["standalone_planned"] == 2
    assert preview["result"]["unassigned_attachments"] == []
    run = finish(engine, "execute", token=engine.preview["token"], show="Show")
    assert run["status"] == "done", run
    result = run["result"]
    assert result["attachments_written"] == 1 and result["written"] == 1
    assert result["standalone_written"] == result["standalone_planned"] == 1
    assert result["unassigned_attachments"] == []
    assert (source / "Show/讲义/独立讲义.pdf").samefile(Path(task["target"]) / "Show/讲义/独立讲义.pdf")
    assert not (Path(task["target"]) / "Other").exists()
    reopened = runtime.Engine(tmp_path / "private")
    assert reopened.history()[0]["result"] == result


def test_material_failure_is_visible_in_job_history(tmp_path, monkeypatch):
    """
    资料写入失败时保存部分失败状态及错误详情，视频成功数仍可单独查询。
    """
    engine, _ = setup_job(tmp_path)
    summary = {"failed": 0, "written": 1, "attachments_failed": 1, "errors": ["abc.pdf · 目标已改变"]}
    monkeypatch.setattr(runtime.writer, "publish", lambda *args, **kwargs: summary.copy())
    finish(engine, "preview")
    job = finish(engine, "execute", token=engine.preview["token"])
    assert job["status"] == "error"
    assert job["result"]["written"] == 1 and job["result"]["failed"] == 0
    assert job["result"]["errors"] == ["abc.pdf · 目标已改变"]


def test_document_only_show_publishes_original_directory(tmp_path):
    """
    整个课程只有资料时，按剧执行保留原目录结构、文件名和映射。
    """
    engine, task = setup_job(tmp_path)
    source = Path(task["source"])
    document = source / "讲义集" / "二年级" / "讲义.pdf"
    document.parent.mkdir(parents=True)
    document.write_bytes(b"handout")
    finish(engine, "preview")
    run = finish(engine, "execute", token=engine.preview["token"], show="讲义集")
    assert run["status"] == "done", run
    result = run["result"]
    assert result["written"] == result["attachments_planned"] == 0
    assert result["standalone_written"] == result["standalone_planned"] == 1
    assert not result["unassigned_attachments"]
    assert document.samefile(Path(task["target"]) / "讲义集/二年级/讲义.pdf")
    mapped = engine.mappings({"task_id": "one", "show": "讲义集", "kind": "standalone"})
    assert mapped["ok"] and mapped["total"] == 1
    assert mapped["rows"][0]["season"] is None and mapped["rows"][0]["source_kind"] == "exact"


def test_standalone_respects_season_scope_episode_scope_and_preview_identity(tmp_path, monkeypatch):
    """
    季级独立资料仅随对应季或剧执行；单集执行不会发布；预览后的变更要求重扫。
    """
    engine, task = setup_job(tmp_path)
    source = Path(task["source"])
    (source / "Show/EP03 Video.mp4").unlink()
    for n in (1, 2):
        folder = source / f"Show/S0{n}"
        folder.mkdir()
        (folder / "EP01.mp4").write_bytes(b"video")
        (folder / "讲义").mkdir()
        (folder / "讲义/练习.pdf").write_bytes(b"notes")
    common = source / "Show/公共资料/说明.txt"
    common.parent.mkdir()
    common.write_text("notes")
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    assert finish(engine, "preview")["status"] == "done"
    result = finish(engine, "execute", token=engine.preview["token"], show="Show", season=1, episode=1)
    assert result["status"] == "done" and result["result"]["standalone_planned"] == 0
    assert not (Path(task["target"]) / "Show/Season 01/讲义").exists()
    assert finish(engine, "preview")["status"] == "done"
    (source / "Show/S01/讲义/练习.pdf").write_bytes(b"changed after preview")
    assert finish(engine, "execute", token=engine.preview["token"], show="Show", season=1)["status"] == "error"
    assert finish(engine, "preview")["status"] == "done"
    result = finish(engine, "execute", token=engine.preview["token"], show="Show", season=1)
    assert result["status"] == "done" and result["result"]["standalone_written"] == 1, result
    dest = Path(task["target"]) / "Show/Season 01/讲义/练习.pdf"
    assert dest.samefile(source / "Show/S01/讲义/练习.pdf")
    assert not (Path(task["target"]) / "Show/Season 02/讲义").exists()
    assert not (Path(task["target"]) / "Show/公共资料").exists()
    mapped = engine.mappings({"task_id": "one", "show": "Show", "season": 1, "kind": "standalone"})
    assert mapped["ok"] and mapped["total"] == 1 and mapped["rows"][0]["source_root"] == task["source"]
    assert finish(engine, "rollback", run_id=result["id"])["status"] == "done"
    assert not dest.exists() and (source / "Show/S01/讲义/练习.pdf").exists()


def test_retry_preview_executes_only_unfinished_files_and_preserves_existing_mappings(tmp_path, monkeypatch):
    """
    重试按当前源和清单找出未发布、失败及待补资料，正常分集不重新处理，人工跳过保留。
    """
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0]["art_locked"] = True
    folder = Path(task["source"]) / "Show"
    healthy = "Show/EP03 Video.mp4"
    failed = "Show/EP04 Failed.mp4"
    ignored = "Show/EP05 Manual.mp4"
    (folder / "EP04 Failed.mp4").write_bytes(b"fail")
    (folder / "EP05 Manual.mp4").write_bytes(b"skip")
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    real = runtime.writer._link_or_copy

    def fail_one(src, parent, name, *args):
        if name == "EP04 Failed.mp4":
            raise OSError("transient")
        return real(src, parent, name, *args)

    monkeypatch.setattr(runtime.writer, "_link_or_copy", fail_one)
    finish(engine, "preview", overrides={ignored: {"skip": True}})
    run = finish(engine, "execute", token=engine.preview["token"])
    assert run["status"] == "error" and run["result"]["failed"] == 1, run
    original = engine.mappings({"task_id": "one", "kind": "media"})["rows"]
    assert [row["source_rel"] for row in original] == [healthy]
    monkeypatch.setattr(runtime.writer, "_link_or_copy", real)
    doc = folder / "独立资料" / "练习.pdf"
    doc.parent.mkdir()
    doc.write_bytes(b"notes")
    assert finish(engine, "retry_preview")["status"] == "done"
    preview = engine.preview
    assert preview["retry_only"] is True and preview["reorder"] is False
    assert {r["rel"] for r in preview["rows"]} == {failed, ignored}
    assert {r["rel"] for r in preview["rows"] if r["status"] == "ready"} == {failed}
    assert [item["rel"] for item in preview["standalone_files"]] == ["Show/独立资料/练习.pdf"]
    assert preview["retry_summary"]["healthy_omitted"] >= 1
    result = finish(engine, "execute", token=preview["token"])
    assert result["status"] == "done" and result["result"]["retry_only"] is True
    assert result["result"]["written"] == 1 and result["result"]["existing"] == 0
    assert result["result"]["standalone_written"] == 1
    final = engine.mappings({"task_id": "one", "kind": "media"})["rows"]
    assert next(row for row in final if row["source_rel"] == healthy) == original[0]
    assert not any(row["source_rel"] == ignored for row in final)
    assert finish(engine, "retry_preview")["status"] == "done"
    assert not engine.preview["standalone_files"]
    assert [r["rel"] for r in engine.preview["rows"]] == [ignored]
    assert finish(engine, "retry_preview", overrides={ignored: {"skip": False, "accept": True}})["status"] == "done"
    assert engine.preview["rows"][0]["status"] == "ready"
    assert finish(engine, "execute", token=engine.preview["token"])["result"]["written"] == 1
    assert finish(engine, "retry_preview")["status"] == "done"
    assert not engine.preview["rows"] and not engine.preview["standalone_files"]


def test_retry_preview_cannot_reorder_and_changed_candidate_requires_new_preview(tmp_path, monkeypatch):
    """
    重试禁止重排，未成功文件在预览后变化时不得执行旧令牌。
    """
    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    assert finish(engine, "retry_preview", reorder=True)["status"] == "error"
    assert finish(engine, "retry_preview")["status"] == "done"
    token = engine.preview["token"]
    (Path(task["source"]) / "Show/EP03 Video.mp4").write_bytes(b"changed")
    assert finish(engine, "execute", token=token)["status"] == "error"
    assert not Path(task["target"]).exists()


def test_retry_never_releases_successful_numbering_for_other_items(tmp_path, monkeypatch):
    """重试不可通过人工改旧集号让新文件占用已有编号，且失败预览不能保存修改。"""
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0]["art_locked"] = True
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    original = engine.mappings({"task_id": "one", "kind": "media"})["rows"]
    path = Path(task["source"]) / "Show/EP04 New.mp4"
    path.write_bytes(b"new")
    edited = {"Show/EP03 Video.mp4": {"episode": 8, "accept": True},
              "Show/EP04 New.mp4": {"episode": 3, "accept": True}}
    run = finish(engine, "retry_preview", overrides=edited)
    assert run["status"] == "error" and "重试" in run["message"]
    assert engine.mappings({"task_id": "one", "kind": "media"})["rows"] == original
    assert finish(engine, "retry_preview")["status"] == "done"
    assert [r["episode"] for r in engine.preview["rows"]] == [4]


def test_retry_repairs_missing_sidecars_without_republishing_video(tmp_path, monkeypatch):
    """同一已成功视频只补缺失或新增文件；预览冻结字幕源身份。"""
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0]["art_locked"] = True
    folder = Path(task["source"]) / "Show"
    subtitle = folder / "EP03 Video.zh.srt"
    subtitle.write_bytes(b"subtitle")
    (folder / "ABC.pdf").write_bytes(b"doc")
    (folder / "Keep.txt").write_bytes(b"keep")
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    original = engine.mappings({"task_id": "one", "kind": "media"})["rows"][0]
    target = Path(task["target"])
    video = target / original["dest"]
    missing_sub = video.with_name(video.stem + ".zh.srt")
    missing_nfo = video.with_suffix(".nfo")
    missing_doc = video.with_name(video.stem + "(ABC).pdf")
    for path in (missing_sub, missing_nfo, missing_doc):
        path.unlink()
    (folder / "New.pdf").write_bytes(b"new")
    assert finish(engine, "retry_preview")["status"] == "done"
    [row] = engine.preview["rows"]
    assert row["status"] == "existing" and not row["retry_assets"]["media"]
    assert {item["rel"] for item in row["attachments"]} == {"Show/ABC.pdf", "Show/New.pdf"}
    assert len(row["retry_assets"]["subtitles"]) == 1 and str(missing_nfo.relative_to(target)) in row["retry_assets"]["nfo"]
    subtitle.write_bytes(b"changed since preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "error"
    assert not missing_sub.exists() and not missing_doc.exists()
    assert finish(engine, "retry_preview")["status"] == "done"
    run = finish(engine, "execute", token=engine.preview["token"])
    assert run["status"] == "done" and run["result"]["existing"] == 1 and run["result"]["written"] == 0, run
    assert run["result"]["attachments_written"] == 2 and run["result"]["attachments_existing"] == 0
    assert missing_sub.read_bytes() == b"changed since preview" and missing_nfo.is_file() and missing_doc.is_file()
    assert engine.mappings({"task_id": "one", "kind": "media"})["rows"] == [original]
    assert finish(engine, "retry_preview")["status"] == "done"
    assert not engine.preview["rows"]


def test_cover_failure_leaves_preview_and_library_untouched(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0].update(art="ai", ai_theme="paper")
    def fail(config, prompt, kind, *, title, cancelled=None):
        raise ValueError("provider failed")
    monkeypatch.setattr(runtime.art, "generate", fail)
    finish(engine, "preview")
    token = engine.preview["token"]
    initial = finish(engine, "prepare_covers", send_titles=True, token=token)
    assert initial["status"] == "error" and initial["message"] == "provider failed"
    assert not engine.cover_preview(dict(task_id="one", job_id=initial["id"]))["ok"]
    assert engine.preview["token"] == token and not Path(task["target"]).exists()
    assert not engine.start("execute", dict(task_id="one", token=token))["ok"]


def test_mapping_cache_is_seeded_before_worker_and_remains_readable_under_write_lock(tmp_path, monkeypatch):
    """不需用户预先查询，在工作线程取得写锁前保存一致快照；忙锁下仍能分页筛选。"""
    from threading import Event

    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    locked, release = Event(), Event()
    original_worker = engine.worker

    def worker(kind, current_task, args, preview, handle):
        with closing(sqlite3.connect(engine.db)) as con:
            con.execute("BEGIN EXCLUSIVE")
            locked.set()
            assert release.wait(10)
            con.rollback()
        original_worker(kind, current_task, args, preview, handle)

    monkeypatch.setattr(engine, "worker", worker)
    accepted = engine.start("preview", {"task_id": "one"})
    assert accepted["ok"] and locked.wait(5)
    try:
        result = engine.mappings({"task_id": "one", "show": "Show", "season": 1, "kind": "media", "page_size": 1})
        assert result["ok"] and result["stale"] is True and result["total"] == 1
        assert result["snapshot_at"] and result["rows"][0]["source_rel"] == "Show/EP03 Video.mp4"
    finally:
        release.set()
    deadline = monotonic() + 10
    while engine.status()["job"]["status"] == "running" and monotonic() < deadline:
        sleep(.02)
    assert engine.status()["job"]["status"] == "done"
    fresh = engine.mappings({"task_id": "one", "kind": "media"})
    assert fresh["ok"] and fresh["stale"] is False and fresh["total"] == 1
    assert fresh["snapshot_at"] >= result["snapshot_at"]


def test_poster_preview_reads_committed_art_during_worker_lock_without_mutating(tmp_path, monkeypatch):
    """整理中查看已提交的海报不获取工作独占锁，忙时按缓存身份核对并拒绝已变图。"""
    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    target = Path(task["target"]) / "Show/season01-poster.jpg"
    assert target.is_file()
    assert engine.mapping_cache.seed(engine.db, engine.config["tasks"][0])
    with engine.lease(), closing(sqlite3.connect(engine.db)) as conn:
        engine.job["status"] = "running"
        conn.execute("BEGIN EXCLUSIVE")
        args = {"task_id": "one", "show": "Show", "season": 1}
        original = target.read_bytes()
        view = engine.poster(args)
        assert view["ok"] and view["stale"] and view["read_only"]
        assert view["image"].startswith("data:image/jpeg;base64,")
        assert not engine.poster(dict(args, image="bad"), replace=True)["ok"]
        assert target.read_bytes() == original
        target.write_bytes(b"external replacement")
        assert not engine.poster(args)["ok"]
        conn.rollback()
    engine.job["status"] = "done"


def test_poster_preview_refuses_unverified_image_if_worker_started_after_snapshot(tmp_path, monkeypatch):
    """读取完旧映射后同时开始重排，不把新路径中的其他图误作手工海报返回。"""
    from PIL import Image
    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    target = Path(task["target"]) / "Show/season01-poster.jpg"
    real_read = engine.mapping_cache.read
    handles = []
    def start_after_snapshot(*args):
        snapshot = real_read(*args)
        handles.append(engine.lease())
        Image.new("RGB", (20, 20), "red").save(target)
        return snapshot
    monkeypatch.setattr(engine.mapping_cache, "read", start_after_snapshot)
    try:
        result = engine.poster({"task_id": "one", "show": "Show", "season": 1})
        assert not result["ok"] and "刷新" in result["error"]
    finally:
        for handle in handles:
            handle.close()


def test_show_fanart_preview_is_separate_and_read_only_even_when_art_unlocked(tmp_path, monkeypatch):
    """横版剧背景独立读取，不把其请求当作竖版海报替换或季级图片操作。"""
    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    base = {"task_id": "one", "show": "Show"}
    ordinary = engine.poster(base)
    fanart = engine.poster(dict(base, image_kind="fanart"))
    assert ordinary["ok"] and fanart["ok"] and fanart["read_only"]
    assert fanart["image"] != ordinary["image"]
    assert not engine.poster(dict(base, image_kind="fanart", season=1))["ok"]
    assert not engine.poster(dict(base, image_kind="fanart", season=None))["ok"]
    assert not engine.poster(dict(base, image_kind="unknown"))["ok"]
    assert not engine.poster(dict(base, image_kind="fanart", image=ordinary["image"]), replace=True)["ok"]
    assert not engine.poster(dict(base, image_kind=None, image=ordinary["image"]), replace=True)["ok"]
    assert engine.poster(base)["image"] == ordinary["image"]
    with engine.lease():
        engine.job["status"] = "running"
        assert engine.poster(dict(base, image_kind="fanart"))["ok"]
    engine.job["status"] = "done"


def test_status_reports_progress_while_history_is_locked(tmp_path):
    """
    SQLite 短暂持有独占写锁时仍能读取上次历史和实时进度，解锁后继续读取数据库。
    """
    engine, _ = setup_job(tmp_path)
    completed = finish(engine, "preview")
    previous = engine.status()["history"]
    with closing(sqlite3.connect(engine.control)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("DELETE FROM history WHERE id=?", (completed["id"],))
        engine.progress(2, 6, "第 2 集")
        status = engine.status()
        assert status["history_delayed"] and status["history"] == previous
        assert status["job"]["done"] == 2 and status["job"]["total"] == 6
        writer.commit()
    refreshed = engine.status()
    assert not refreshed["history_delayed"] and refreshed["history"] == []


def test_credential_bound_to_provider_and_hidden(tmp_path):
    config = {
        "tasks": [],
        "ai_url": "https://a.example/v1",
        "ai_model": "demo",
        "ai_key": "some-key",
    }
    engine = runtime.Engine(tmp_path, config)
    saved = engine.form()
    assert saved["ai_key"] == runtime.art.MASK
    assert "some-key" not in str(engine.status())
    changed = runtime.Engine(tmp_path, {**saved, "ai_url": "https://b.example/v1"})
    assert changed.form()["form_error"] and changed.form()["ai_url"] == config["ai_url"]
    again = runtime.Engine(tmp_path, saved)
    assert not again.form()["form_error"]
    assert again.config["ai_key"] == "some-key"


def test_local_mode_can_omit_ai_service_and_reuse_saved_settings(tmp_path):
    """
    本地封面模式无需图像服务配置，隐藏字段时保留已保存的连接供切换使用。
    """
    engine, task = setup_job(tmp_path)
    local = {"tasks": [task]}
    previous = {"ai_url": "https://images.example/v1", "ai_model": "demo", "ai_key": "some-key"}
    assert not runtime.normalize(local, {})["ai_url"]
    normalized = runtime.normalize(local, previous)
    assert all(normalized[key] == value for key, value in previous.items())
    ai_task = dict(task, art="ai", ai_theme="数学课程")
    assert runtime.normalize({"tasks": [ai_task]}, normalized)["ai_model"] == "demo"
    assert not runtime.normalize({**local, "ai_url": "https://other.example/v1"}, normalized)["ai_key"]


def test_only_ai_mode_requires_theme_address_and_model(tmp_path):
    """
    AI 任务需要主题、接口和模型，本地无认证图像服务允许没有密钥。
    """
    _, task = setup_job(tmp_path)
    ai_task = dict(task, art="ai", ai_theme="数学课程")
    with pytest.raises(ValueError, match="服务地址"):
        runtime.normalize({"tasks": [ai_task]}, {})
    with pytest.raises(ValueError, match="模型"):
        runtime.normalize({"tasks": [ai_task], "ai_url": "https://images.example/v1"}, {})
    configured = {"ai_url": "https://images.example/v1", "ai_model": "demo"}
    with pytest.raises(ValueError, match="主题词"):
        runtime.normalize({"tasks": [dict(ai_task, ai_theme="")], **configured}, {})
    assert runtime.normalize({"tasks": [ai_task], **configured}, {})["ai_key"] == ""


def test_text_ordering_configuration_is_independent_and_keeps_credentials_bound(tmp_path):
    """
    旧任务采用规则排序；AI 排序独立要求文本地址及模型，仅返回掩码，并保护地址绑定。
    """
    _, task = setup_job(tmp_path)
    assert runtime.normalize({"tasks": [task]}, {})["tasks"][0]["ordering"] == "rules"
    ordered_task = dict(task, ordering="ai")
    with pytest.raises(ValueError, match="文本服务地址"):
        runtime.normalize({"tasks": [ordered_task]}, {})
    with pytest.raises(ValueError, match="文本模型"):
        runtime.normalize({"tasks": [ordered_task], "order_ai_url": "https://text.example/v1"}, {})
    config = {"tasks": [ordered_task], "order_ai_url": "https://text.example/v1", "order_ai_model": "text",
              "order_ai_key": "text-private-key", "ai_url": "https://image.example/v1", "ai_key": "image-private-key"}
    engine = runtime.Engine(tmp_path / "text-config", config)
    assert not engine.error
    form = engine.form()
    assert form["order_ai_key"] == runtime.art.MASK and form["ai_key"] == runtime.art.MASK
    assert "text-private-key" not in str(engine.status())
    local = runtime.normalize({"tasks": [task]}, engine.config)
    assert local["order_ai_key"] == "text-private-key"
    with pytest.raises(ValueError, match="服务地址已变更"):
        runtime.normalize({**form, "order_ai_url": "https://another.example/v1"}, engine.config)
    changed = runtime.normalize({"tasks": [ordered_task], "order_ai_url": "https://another.example/v1"}, engine.config)
    assert changed["order_ai_key"] == "" and changed["ai_key"] == "image-private-key"


def ai_ordering_engine(tmp_path):
    """
    构造两个中文年级目录，每季包含一集明确编号的视频。
    """
    source = tmp_path / "source"
    for title in ("三年级", "二年级"):
        folder = source / "Show" / title
        folder.mkdir(parents=True)
        (folder / "EP01.mp4").write_bytes(title.encode())
    task = dict(id="one", name="Test", source=str(source), target=str(tmp_path / "target"), ordering="ai")
    return runtime.Engine(tmp_path / "private", {"tasks": [task], "order_ai_url": "https://text.example/v1",
                                                "order_ai_model": "demo"}), task


def test_ai_ordering_preview_freezes_model_result_and_reuses_success_cache(tmp_path, monkeypatch):
    """
    实际扫描、缓存、执行入口依次验证 AI 建议，发布阶段只使用预览被冻结的排列。
    """
    engine, task = ai_ordering_engine(tmp_path)
    calls = []

    def request(url, model, key, kind, context, items, cancelled=None):
        assert kind == "season" and model == "demo"
        calls.append(kind)
        return [item["id"] for item in sorted(items, key=lambda item: 0 if "二年级" in item["label"] else 1)]

    monkeypatch.setattr(runtime.ordering, "request_order", request)
    first = finish(engine, "preview")
    assert first["status"] == "done" and first["result"]["ai_ordering"] == {"used": 1, "fallback": 0, "cached": 0}
    expected = {"二年级": 1, "三年级": 2}
    assert {row["season_name"]: row["season"] for row in engine.preview["rows"]} == expected
    assert calls == ["season"]

    def unexpected(*args, **kwargs):
        pytest.fail("执行或成功缓存命中时不得调用文本服务")

    monkeypatch.setattr(runtime.ordering, "request_order", unexpected)
    cached = finish(engine, "preview")
    assert cached["result"]["ai_ordering"] == {"used": 1, "fallback": 0, "cached": 1}
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    published = finish(engine, "execute", token=engine.preview["token"])
    assert published["status"] == "done" and published["result"]["written"] == 2, published
    assert published["result"]["ai_ordering"] == cached["result"]["ai_ordering"]
    assert (Path(task["target"]) / "Show" / "Season 01").is_dir()


def test_ai_ordering_failure_is_frozen_and_source_drift_rejects_execution(tmp_path, monkeypatch):
    """
    无法获得有效排列时保留规则排序及原因；预览后的候选变化必须重新扫描。
    """
    engine, task = ai_ordering_engine(tmp_path)
    monkeypatch.setattr(runtime.ordering, "request_order", lambda *args, **kwargs: ["unknown"])
    preview = finish(engine, "preview")
    assert preview["status"] == "done" and preview["result"]["ai_ordering"]["fallback"] == 1
    assert preview["result"]["ordering_warnings"] and engine.preview["warnings"]
    folder = Path(task["source"]) / "Show" / "四年级"
    folder.mkdir()
    (folder / "EP01.mp4").write_bytes(b"new")

    def unexpected(*args, **kwargs):
        pytest.fail("候选变化不应在执行阶段重新访问 AI")

    monkeypatch.setattr(runtime.ordering, "request_order", unexpected)
    result = finish(engine, "execute", token=engine.preview["token"])
    assert result["status"] == "error" and "重新扫描" in result["message"]
    assert not Path(task["target"]).exists()


def test_confirmed_ai_fallback_executes_without_another_model_request(tmp_path, monkeypatch):
    """
    模型返回错误排列后，管理员确认的规则回退仍可发布并记录原因。
    """
    engine, _ = ai_ordering_engine(tmp_path)
    monkeypatch.setattr(runtime.ordering, "request_order", lambda *args, **kwargs: ["unknown"])
    first = finish(engine, "preview")
    assert first["result"]["ai_ordering"]["fallback"] == 1
    monkeypatch.setattr(runtime.ordering, "request_order", lambda *args, **kwargs: pytest.fail("不应重新调用服务"))
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    result = finish(engine, "execute", token=engine.preview["token"])
    assert result["status"] == "done" and result["result"]["written"] == 2
    assert result["result"]["ordering_warnings"] == first["result"]["ordering_warnings"]
    assert result["result"]["ai_ordering"] == first["result"]["ai_ordering"]


def test_ai_snapshot_must_replay_all_requests_even_for_selected_season(tmp_path, monkeypatch):
    """
    删除另一候选季后即使所选季的目标行不变，也不得静默跳过原有 AI 排序快照。
    """
    engine, task = ai_ordering_engine(tmp_path)
    monkeypatch.setattr(runtime.ordering, "request_order", lambda url, model, key, kind, context, items, cancelled=None:
                        [item["id"] for item in items])
    assert finish(engine, "preview")["result"]["ai_ordering"]["used"] == 1
    last = next(row for row in engine.preview["rows"] if row["season"] == 2)
    path = Path(task["source"]) / last["rel"]
    path.unlink()
    path.parent.rmdir()
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    result = finish(engine, "execute", token=engine.preview["token"], season=1)
    assert result["status"] == "error" and "重新扫描" in result["message"]
    assert not Path(task["target"]).exists()


def test_scoped_ai_preview_only_sends_selected_show_and_limits_execution(tmp_path, monkeypatch):
    """
    指定剧的重排只把该剧候选发给模型，且该预览不能用于发布其他剧或整个任务。
    """
    engine, task = ai_ordering_engine(tmp_path)
    for title in ("Later", "Earlier"):
        directory = Path(task["source"]) / "Other" / title
        directory.mkdir(parents=True)
        (directory / "EP01.mp4").write_bytes(b"other")
    calls = []

    def request(url, model, key, kind, context, items, cancelled=None):
        calls.append(context[0])
        return [item["id"] for item in items]

    monkeypatch.setattr(runtime.ordering, "request_order", request)
    assert finish(engine, "preview", ai_show="Show", reorder=True, preserve_titles=True)["status"] == "done"
    assert calls == ["Show"]
    assert engine.preview["ai_show"] == "Show" and engine.preview["preserve_titles"] is True
    token = engine.preview["token"]
    result = finish(engine, "execute", token=token, show="Other")
    assert result["status"] == "error" and "范围" in result["message"]
    assert not Path(task["target"]).exists()


def test_mapping_api_reads_committed_files_without_starting_job(tmp_path, monkeypatch):
    """
    管理员映射接口只查询清单，支持过滤视频和配套资料，不创建运行批次或空数据库。
    """
    from app.plugins.localseriesorganizer import LocalSeriesOrganizer

    engine, task = setup_job(tmp_path)
    plugin = object.__new__(LocalSeriesOrganizer)
    plugin.engine = engine
    retry_api = next(item for item in plugin.get_api() if item["path"] == "/retry_preview")
    assert retry_api["auth"] == "bear" and retry_api["methods"] == ["POST"]
    api = next(item for item in plugin.get_api() if item["path"] == "/mappings")
    assert api["auth"] == "bear" and api["methods"] == ["POST"]
    read = api["endpoint"]
    empty = read({"task_id": "one"})
    assert empty["ok"] and empty["total"] == 0 and not engine.db.exists()
    assert not read({"task_id": "unknown"})["ok"]
    (Path(task["source"]) / "Show" / "资料.pdf").write_bytes(b"document")
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    finish(engine, "preview")
    published = finish(engine, "execute", token=engine.preview["token"])
    assert published["status"] == "done"
    before = engine.history()
    result = read({"task_id": "one", "show": "Show", "season": 1, "kind": "attachment"})
    assert result["ok"] and result["total"] == 1
    assert result["rows"][0]["source_rel"] == "Show/资料.pdf"
    assert result["rows"][0]["owner_rel"] == "Show/EP03 Video.mp4"
    assert result["rows"][0]["source_root"] == task["source"]
    assert result["rows"][0]["owner_root"] == task["source"]
    assert result["source_root"] == task["source"] and result["target_root"] == task["target"]
    art_options = read({"task_id": "one", "kind": "media", "facet_kind": "media", "show": "Show", "page_size": 1})
    assert art_options["ok"] and art_options["shows"] == [{"show": "Show", "count": 1}]
    assert art_options["seasons"][0]["season"] == 1 and art_options["seasons"][0]["count"] == 1
    assert not read({"task_id": "one", "facet_kind": "bad"})["ok"]
    assert not read({"task_id": "one", "page": 0})["ok"]
    assert engine.history() == before and engine.status()["job"]["id"] == published["id"]


def test_subtitle_source_mapping_is_recorded_and_survives_reorder(tmp_path, monkeypatch):
    """
    新登记字幕保存直接源路径；已经复制的字幕在随视频重排时沿用该记录。
    """
    engine, task = setup_job(tmp_path)
    source = Path(task["source"]) / "Show" / "EP03 Video.zh.srt"
    source.write_bytes(b"subtitle")
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    result = engine.mappings({"task_id": "one", "kind": "subtitle"})
    assert result["ok"] and result["rows"][0]["source_rel"] == "Show/EP03 Video.zh.srt"
    assert result["rows"][0]["source_kind"] == "exact"
    assert result["rows"][0]["source_root"] == task["source"]
    old_destination = result["rows"][0]["dest"]
    source.unlink()
    finish(engine, "preview", reorder=True, overrides={"Show/EP03 Video.mp4": {"episode": 4}})
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    result = engine.mappings({"task_id": "one", "kind": "subtitle"})
    assert result["total"] == 1 and result["rows"][0]["source_kind"] == "exact"
    assert result["rows"][0]["source_rel"] == "Show/EP03 Video.zh.srt"
    assert result["rows"][0]["dest"] != old_destination
    assert result["rows"][0]["source_root"] == task["source"]


@pytest.mark.parametrize("source_removed", [False, True])
def test_refresh_only_generated_local_covers_keeps_source_and_episode_art(tmp_path, monkeypatch, source_removed):
    """
    仅重做本地剧、季封面时保留已有源封面、背景图和视频缩略图，并可批次撤销。
    """
    from PIL import Image

    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    show_source = Path(task["source"]) / "Show" / "poster.jpg"
    Image.new("RGB", (60, 90), "blue").save(show_source)
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    folder = Path(task["target"]) / "Show"
    before = {p: p.read_bytes() for p in folder.rglob("*.jpg")}
    assert len(before) == 4
    if source_removed:
        show_source.unlink()
    monkeypatch.setattr(runtime.art, "local_image", lambda task, row, source, media, kind: Image.new("RGB", runtime.art.SIZES[kind], "red"))
    job = finish(engine, "artwork", show="Show", refresh=True, covers_only=True)
    assert job["status"] == "done" and job["result"]["written"] == 1, job
    for path, contents in before.items():
        assert (path.read_bytes() != contents) == (path.name == "season01-poster.jpg")
    assert finish(engine, "rollback", run_id=job["id"])["status"] == "done"
    assert all(path.read_bytes() == contents for path, contents in before.items())


def test_publish_repeat_replace_and_rollback(tmp_path, monkeypatch):
    from PIL import Image

    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    other = Path(task["source"]) / "Other"
    other.mkdir()
    (other / "EP01.mp4").write_bytes(b"other")
    finish(engine, "preview")
    first = finish(engine, "execute", token=engine.preview["token"], show="Show")
    assert first["result"]["written"] == 1
    assert not (Path(task["target"]) / "Other").exists()
    opts = {"task_id": "one", "show": "Show"}
    assert engine.poster(opts)["image"].startswith("data:image/jpeg;base64,")
    assert engine.poster(
        {**opts, "image": runtime.uri(Image.new("RGB", (10, 10), "green"))}, True
    )["ok"]
    finish(engine, "preview")
    repeat = finish(engine, "execute", token=engine.preview["token"], show="Show")
    assert not repeat["result"]["written"] and repeat["result"]["existing"] == 1
    assert not engine.start("rollback", {"task_id": "one", "run_id": "other-task"})[
        "ok"
    ]
    undo = finish(engine, "rollback", run_id=first["id"])
    assert undo["status"] == "done", undo
    assert (other / "EP01.mp4").exists()


def test_cover_budget_and_scheduled_tasks_wait_for_confirmation(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0].update(art="ai", ai_theme="paper", ai_limit=0, interval=2)
    monkeypatch.setattr(runtime.art, "generate", lambda *a: pytest.fail("unexpected provider request"))
    job = finish(engine, "scheduled")
    assert job["result"]["awaiting_covers"] and not Path(task["target"]).exists()
    token = engine.preview["token"]
    assert finish(engine, "scheduled")["result"]["awaiting_covers"] and engine.preview["token"] == token
    reply = engine.start("prepare_covers", dict(task_id="one", token=token, send_titles=True))
    assert not reply["ok"] and "上限" in reply["error"]


def test_manual_image_undo_restores_art_and_history(tmp_path, monkeypatch):
    from PIL import Image

    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *a: None)
    finish(engine, "preview")
    finish(engine, "execute", token=engine.preview["token"])
    where = {"task_id": "one", "show": "Show"}
    before = engine.poster(where)["image"]
    uploaded = engine.poster(
        dict(where, image=runtime.uri(Image.new("RGB", (10, 10), "green"))), True
    )
    assert uploaded["ok"]
    run = uploaded["result"]["run_id"]
    assert engine.status()["history"][0]["kind"] == "art_replace"
    assert engine.poster(where)["image"] != before
    assert finish(engine, "rollback", run_id=run)["status"] == "done"
    assert engine.poster(where)["image"] == before


def test_simultaneous_timers_queue_each_task_once(tmp_path):
    engine, task = setup_job(tmp_path)
    task = engine.config["tasks"][0]
    task.update(interval=10)
    engine.job = {"status": "running"}
    for _ in range(3):
        assert engine.start("scheduled", {"task_id": "one"}) == {
            "ok": True,
            "queued": True,
        }
    assert list(engine.pending) == ["one"]
    engine.stop()
    assert not engine.pending


def test_reviewed_covers_preserve_existing_unmanaged_poster(tmp_path, monkeypatch):
    from PIL import Image

    engine, task = setup_job(tmp_path)
    task = engine.config["tasks"][0]
    task.update(art="ai", ai_theme="纸艺", ai_limit=2)
    external = Path(task["target"]) / "Show" / "poster.jpg"
    external.parent.mkdir(parents=True)
    Image.new("RGB", (4, 4), "red").save(external)
    original = external.read_bytes()
    monkeypatch.setattr(runtime.art, "frame", lambda *a: None)
    calls = []

    def generate(config, theme, kind, *, title, cancelled=None):
        calls.append(kind)
        return Image.new("RGB", (4, 4), "green")

    monkeypatch.setattr(runtime.art, "generate", generate)
    finish(engine, "preview")
    job = finish(engine, "prepare_covers", send_titles=True, token=engine.preview["token"])
    receipt = engine.cover_preview(dict(task_id="one", job_id=job["id"]))
    run = finish(engine, "execute", token=engine.preview["token"], cover_id=receipt["cover_id"])
    assert run["status"] == "done" and run["result"]["artwork"]["kept"] == 1
    assert calls == ["poster", "fanart"] and external.read_bytes() == original
    assert (external.parent / "season01-poster.jpg").read_bytes() == original


def test_market_installer_supplies_empty_dict_for_new_plugin(tmp_path):
    engine = runtime.Engine(tmp_path, {})
    assert engine.form()["tasks"] == [] and engine.form()["form_error"] == ""


def test_nas_inherited_file_mode_is_restricted_before_storing_a_key(
    tmp_path, monkeypatch
):
    import os
    import stat

    original = runtime.tempfile.NamedTemporaryFile

    def inherited(*args, **kwargs):
        handle = original(*args, **kwargs)
        os.fchmod(handle.fileno(), 0o755)
        return handle

    monkeypatch.setattr(runtime.tempfile, "NamedTemporaryFile", inherited)
    runtime.Engine(
        tmp_path,
        {"tasks": [], "ai_url": "https://images.example", "ai_key": "dummy-for-test"},
    )
    settings = tmp_path / "settings.json"
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    settings.chmod(0o755)
    runtime.Engine(tmp_path)
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600


def test_unresolved_publish_recovery_is_an_error_with_committed_counts(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    preview = finish(engine, "preview")
    assert preview["status"] == "done"
    monkeypatch.setattr(runtime.writer, "publish", lambda *args, **kwargs: dict(
        written=12, existing=0, skipped=1, failed=0, recovery_failed=True, errors=["恢复未完成"]))
    result = finish(engine, "execute", token=engine.preview["token"])
    assert result["status"] == "error"
    assert result["result"]["written"] == 12 and result["result"]["failed"] == 0


def test_exact_copy_is_recorded_without_extra_media_and_not_retried(tmp_path, monkeypatch):
    """端到端覆盖重复身份、真实目标、增量重试和批次撤销。"""
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0]["art_locked"] = True
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    src = Path(task["source"]) / "Show"
    original = src / "EP03 Video.mp4"
    duplicate = src / "EP03 Video(1).mp4"
    duplicate.write_bytes(original.read_bytes())
    done = finish(engine, "preview")
    assert done["status"] == "done", done
    rows = engine.preview["rows"]
    distinct, = [row for row in rows if row["status"] == "ready"]
    ignored, = [row for row in rows if row["status"] == "duplicate"]
    assert distinct["rel"] == str(original.relative_to(Path(task["source"])))
    assert ignored["duplicate_of"] == distinct["rel"] and ignored["episode"] == distinct["episode"]
    run = finish(engine, "execute", token=engine.preview["token"])
    assert run["status"] == "done", run
    assert run["result"]["written"] == 1 and run["result"]["duplicates_recorded"] == 1
    mapped = engine.mappings({"task_id": "one", "kind": "duplicate"})
    row, = mapped["rows"]
    assert row["duplicate_valid"] and row["dest"] == distinct["dest"]
    assert row["owner_rel"] == distinct["rel"] and row["source_rel"] == ignored["rel"]
    assert (Path(task["target"]) / row["dest"]).samefile(original)
    assert duplicate.exists() and len(list(Path(task["target"]).rglob("*.mp4"))) == 1
    assert finish(engine, "retry_preview")["status"] == "done"
    assert not engine.preview["rows"]
    assert finish(engine, "rollback", run_id=run["id"])["status"] == "done"
    assert engine.mappings({"task_id": "one", "kind": "duplicate"})["total"] == 0
    assert original.exists() and duplicate.exists()


def test_ai_global_review_blocks_unresolved_scope_before_publication(tmp_path, monkeypatch):
    """AI 无法核实的分集阻断范围执行；不影响用户明确选择的其他健康剧。"""
    engine, task = ai_ordering_engine(tmp_path)
    folder = Path(task["source"]) / "Blocked" / "S01"
    folder.mkdir(parents=True)
    (folder / "EP01 Part 1.mp4").write_bytes(b"first")
    (folder / "EP01 Part 2.mp4").write_bytes(b"second")
    monkeypatch.setattr(runtime.ordering, "request_order", lambda url, model, key, kind, context, items, cancelled=None:
                        [item["id"] for item in items])
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    assert finish(engine, "preview")["status"] == "done"
    preview = engine.preview
    assert preview["ai_review_required"] is True
    assert preview["ai_review_summary"]["unresolved"] == 2
    assert all(r["ai_unresolved"] for r in preview["rows"] if r["show"] == "Blocked")
    rejected = engine.start("execute", {"task_id": "one", "token": preview["token"]})
    assert not rejected["ok"] and "核对" in rejected["error"]
    assert engine.preview["token"] == preview["token"] and not Path(task["target"]).exists()
    result = finish(engine, "execute", token=preview["token"], show="Show")
    assert result["status"] == "done" and result["result"]["written"] == 2
    assert not (Path(task["target"]) / "Blocked").exists()


def test_ai_preview_resolves_soft_ambiguities_and_replays_without_remote_call(tmp_path, monkeypatch):
    """AI 复核只能在预览时调用，确认后的实际发布只使用冻结结果。"""
    engine, task = ai_ordering_engine(tmp_path)
    folder = Path(task["source"]) / "Lesson" / "S01" / "主题课"
    folder.mkdir(parents=True)
    names = ["第2课 认识猫.mp4", "第2课 认识狗.mp4"]
    for name in names:
        (folder / name).write_bytes(name.encode())
    calls = []

    def request(url, model, key, kind, context, items, cancelled=None):
        calls.append(kind)
        return [item["id"] for item in items]

    monkeypatch.setattr(runtime.ordering, "request_order", request)
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    assert finish(engine, "preview")["status"] == "done"
    p = engine.preview
    assert "review" in calls and p["ai_review_summary"]["resolved"] == 2
    assert p["ai_review_summary"]["unresolved"] == 0

    def unexpected(*args, **kwargs):
        pytest.fail("执行阶段不得重新调用 AI 模型")

    monkeypatch.setattr(runtime.ordering, "request_order", unexpected)
    result = finish(engine, "execute", token=p["token"])
    assert result["status"] == "done" and result["result"]["written"] == 4


def test_ai_scheduled_task_refuses_real_conflicts_without_writing(tmp_path, monkeypatch):
    """定时任务也必须先完成全局复核，真实冲突时不启动实际发布。"""
    engine, task = ai_ordering_engine(tmp_path)
    engine.config["tasks"][0]["interval"] = 1
    folder = Path(task["source"]) / "Blocked" / "S01"
    folder.mkdir(parents=True)
    (folder / "EP01 Part 1.mp4").write_bytes(b"first")
    (folder / "EP01 Part 2.mp4").write_bytes(b"second")
    monkeypatch.setattr(runtime.ordering, "request_order", lambda url, model, key, kind, context, items, cancelled=None:
                        [item["id"] for item in items])
    job = finish(engine, "scheduled")
    assert job["status"] == "error" and "核对" in job["message"]
    assert not Path(task["target"]).exists()


def test_ai_excluded_files_block_their_season_until_explicitly_acknowledged(tmp_path, monkeypatch):
    """不能探测的源及光盘仍不可发布；明确人工跳过可解除门禁，保留原原因。"""
    engine, task = ai_ordering_engine(tmp_path)
    folder = Path(task["source"]) / "DiscShow" / "S01"
    folder.mkdir(parents=True)
    (folder / "EP01.mp4").write_bytes(b"video")
    disc = "DiscShow/S01/disc.iso"
    (Path(task["source"]) / disc).write_bytes(b"disc")
    monkeypatch.setattr(runtime.ordering, "request_order", lambda url, model, key, kind, context, items, cancelled=None:
                        [item["id"] for item in items])
    monkeypatch.setattr(runtime.art, "local_art", lambda *args: {})
    assert finish(engine, "preview")["status"] == "done"
    p = engine.preview
    row = next(r for r in p["rows"] if r["rel"] == disc)
    assert row["season"] == 1 and row["ai_unresolved"]
    assert not engine.start("execute", {"task_id": "one", "token": p["token"], "show": "DiscShow", "season": 1})["ok"]
    assert finish(engine, "preview", overrides={disc: {"skip": True}})["status"] == "done"
    p = engine.preview
    row = next(r for r in p["rows"] if r["rel"] == disc)
    assert row["ai_acknowledged"] and not row["ai_unresolved"] and row["status"] == "skipped"
    assert "光盘" in row["reason"]
    result = finish(engine, "execute", token=p["token"], show="DiscShow", season=1)
    assert result["status"] == "done" and result["result"]["written"] == 1
    assert (Path(task["source"]) / disc).exists() and not list(Path(task["target"]).rglob("*.iso"))


def test_ai_unknown_season_cannot_bypass_scope_gate():
    """未知归属的阻断项对所属剧的任何季适用。"""
    row = dict(rel="Show/未知/disc.iso", show="Show", season=0, episode=0, reason="光盘",
               ai_scope_unknown=True, ai_unresolved=True)
    assert runtime.ai_unresolved_rows([row], {"show": "Show", "season": 5})
    assert not runtime.ai_unresolved_rows([row], {"show": "Other", "season": 5})


def test_forget_deleted_show_is_scoped_and_rechecks_target(tmp_path):
    engine, task = setup_job(tmp_path)
    source = Path(task["source"])
    (source / "Show 2").mkdir()
    (source / "Show 2/01.mp4").write_bytes(b"other video")
    finish(engine, "preview")
    run = finish(engine, "execute", token=engine.preview["token"])
    assert run["status"] == "done", run
    args = {"task_id": "one", "show": "Show"}
    media = engine.mappings(dict(args, kind="media"))["rows"][0]
    video = Path(task["target"]) / media["dest"]
    assert not engine.forget_show(args)["ok"]
    renamed = video.rename(video.with_name("重新命名.mp4"))
    assert not engine.forget_show(args)["ok"]
    renamed.unlink()
    check = engine.forget_show(args)
    assert check["ok"] and check["files"] >= 2
    assert engine.mappings(args)["total"] == check["files"]
    video.write_bytes(b"restored")
    assert not engine.forget_show(dict(args, token=check["token"]))["ok"]
    video.unlink()
    finish(engine, "preview")
    before = engine.mappings(dict(args, show="Show 2"))["total"]
    files = {p: p.read_bytes() for p in Path(task["target"]).rglob("*") if p.is_file()}
    assert engine.forget_show(dict(args, token=check["token"]))["ok"]
    assert engine.mappings(args)["total"] == 0
    assert engine.mappings(dict(args, show="Show 2"))["total"] == before
    assert all(p.read_bytes() == content for p, content in files.items())
    assert (source / media["source_rel"]).is_file() and engine.preview is None
    dirs = {x["name"]: x["summary"] for x in engine.source_directories(args)["directories"]}
    assert dirs["Show"] is None and dirs["Show 2"]
    assert engine.directory_records(dict(args, source_dir="Show"))["rows"] == []
    assert engine.directory_records(dict(args, source_dir="Show 2"))["total"] == 1
    assert not engine.forget_show(dict(args, token=check["token"]))["ok"]
    assert finish(engine, "preview", source_dir="Show")["status"] == "done"
    assert "NFO" in engine.preview["rows"][0]["reason"]  # 用户保留的同名文件仍受覆盖保护。
    import shutil
    shutil.rmtree(Path(task["target"]) / "Show")
    finish(engine, "preview", source_dir="Show")
    assert engine.preview["rows"][0]["status"] == "ready"


def test_expire_only_owned_undo_backups_and_disable_old_undo(tmp_path):
    import os
    import time
    engine, task = setup_job(tmp_path)
    finish(engine, "preview")
    finish(engine, "execute", token=engine.preview["token"])
    (Path(task["source"]) / "Show/EP04 Next.mp4").write_bytes(b"more video")
    finish(engine, "preview")
    updated = finish(engine, "execute", token=engine.preview["token"])
    assert updated["status"] == "done"
    target = Path(task["target"])
    assert not list(target.glob(".localseries-*"))
    backups = list((target / ".localseries").iterdir())
    assert backups
    unknown = target / (".localseries-" + "f" * 32)
    unknown.mkdir()
    (unknown / "user.txt").write_text("preserve")
    assert engine.cleanup_backups("one")["removed"] == 0
    for d in backups:
        eight_days_ago = time.time() - 8 * 86400
        os.utime(d, (eight_days_ago, eight_days_ago))
    assert engine.cleanup_backups("one")["removed"] == 0
    for d in backups + [unknown]:
        stamp = time.time() - 31 * 86400
        os.utime(d, (stamp, stamp))
    with engine.lease():
        assert engine.cleanup_backups("one")["removed"] == 0
    engine.config["tasks"][0]["backup_days"] = 0
    assert engine.cleanup_backups("one")["removed"] == 0
    engine.config["tasks"][0]["backup_days"] = 30
    unexpected = backups[0] / "私人笔记"
    unexpected.touch()
    assert engine.cleanup_backups("one")["removed"] == len(backups) - 1
    assert unexpected.is_file()
    unexpected.unlink()
    os.utime(backups[0], (stamp, stamp))
    assert engine.cleanup_backups("one")["removed"] == 1
    assert (unknown / "user.txt").is_file()
    assert all(not d.exists() for d in backups)
    history = next(j for j in engine.history() if j["id"] == updated["id"])
    assert history["result"]["rollback_available"] is False
    assert not engine.start("rollback", dict(task_id="one", run_id=updated["id"]))["ok"]
    assert engine.mappings(dict(task_id="one", kind="media"))["total"] == 2
    assert engine.cleanup_backups("one")["removed"] == 0


def test_migrate_legacy_backup_without_losing_undo(tmp_path):
    engine, task = setup_job(tmp_path)
    finish(engine, "preview")
    finish(engine, "execute", token=engine.preview["token"])
    (Path(task["source"]) / "Show/EP04 Next.mp4").write_bytes(b"another episode")
    finish(engine, "preview")
    run = finish(engine, "execute", token=engine.preview["token"])
    target = Path(task["target"])
    with closing(sqlite3.connect(engine.db)) as con:
        names = [n for n, in con.execute("SELECT name FROM series_work WHERE transient=0")]
    assert names and engine.form()["tasks"][0]["backup_days"] == 30
    home = target / ".localseries"
    # 模拟从旧版本升级，撤销台账仍持有原标识。
    placed = {}
    for key in names:
        path = home / key.removeprefix(".localseries-")
        placed[key] = path.stat().st_ino
        path.rename(target / key)
    unknown = target / (".localseries-" + "0" * 32)
    unknown.mkdir()
    engine.config["tasks"][0]["backup_days"] = 0
    engine.cleanup_backups("one")
    for key in names:
        assert not (target / key).exists()
        assert (home / key.removeprefix(".localseries-")).stat().st_ino == placed[key]
    assert unknown.is_dir()
    engine.cleanup_backups("one")
    undone = finish(engine, "rollback", run_id=run["id"])
    assert undone["status"] == "done" and undone["result"]["restored"] >= 1
    assert engine.mappings({"task_id": "one", "kind": "media"})["total"] == 1


def test_browse_saved_directory_rows_without_scanning_or_replacing_preview(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    root = Path(task["source"])
    other = root / "Show extra"
    other.mkdir()
    (other / "paper.pdf").touch()

    def read(e, folder, page=1):
        result = e.directory_records({"task_id": "one", "source_dir": folder, "page": page})
        assert result["ok"], result
        return result

    assert read(engine, "Show")["rows"] == [] and engine.job is None
    finish(engine, "preview", source_dir="Show")
    finish(engine, "preview", source_dir="Show extra")
    job, token = engine.job["id"], engine.preview["token"]
    first = read(engine, "Show")
    assert [(r["rel"], r["state"]) for r in first["rows"]] == [("Show/EP03 Video.mp4", "pending")]
    assert "token" not in first and (job, token) == (engine.job["id"], engine.preview["token"])
    assert read(engine, "Show extra")["rows"][0]["kind"] == "standalone"
    finish(engine, "execute", token=token)
    assert read(engine, "Show extra")["rows"][0]["state"] == "done"
    root.rename(root.with_name("offline"))
    reopened = runtime.Engine(tmp_path / "private")
    monkeypatch.setattr(runtime.planner, "plan", lambda *_a, **_kw: pytest.fail("读取历史时扫描了源目录"))
    assert read(reopened, "Show") == first and reopened.job is None
    for name in ("", "../Show", "Show/EP03", "@eaDir"):
        assert not reopened.directory_records({"task_id": "one", "source_dir": name})["ok"]


def test_old_directory_records_from_committed_files_use_exact_source_folder(tmp_path):
    engine, task = setup_job(tmp_path)
    root = Path(task["source"])
    for folder in ("Show extra", "50%_讲义"):
        (root / folder).mkdir()
        (root / folder / "paper.pdf").touch()
    finish(engine, "preview")
    token = engine.preview["token"]
    assert finish(engine, "execute", token=token)["status"] == "done"
    with sqlite3.connect(engine.control) as con:
        con.execute("DELETE FROM directory_pages")
    engine.state(task, "directory_status", {})  # 模拟升级前只保留文件映射的任务。
    for folder in ("Show", "Show extra", "50%_讲义"):
        result = engine.directory_records({"task_id": "one", "source_dir": folder})
        assert result["ok"] and result["source"] == "ledger" and result["total"] == 1
        assert result["rows"][0]["rel"].startswith(folder + "/")


def test_directory_record_pagination_and_rescan_replaces_old_pages(tmp_path):
    engine, task = setup_job(tmp_path)
    docs = Path(task["source"]) / "Docs"
    docs.mkdir()
    for n in range(53):
        (docs / f"{n:02}.pdf").touch()
    args = dict(task_id="one", source_dir=docs.name)
    finish(engine, "preview", source_dir=docs.name)
    pages = [engine.directory_records(dict(args, page=i)) for i in (1, 2, 3)]
    assert all(p["total"] == 53 and p["page_size"] == 50 for p in pages)
    assert [len(p["rows"]) for p in pages] == [50, 3, 0]
    assert len({r["rel"] for p in pages for r in p["rows"]}) == 53
    for f in docs.glob("*.pdf"):
        f.unlink()
    finish(engine, "preview", source_dir=docs.name)
    for page in (1, 2):
        records = engine.directory_records(dict(args, page=page))
        assert records["total"] == 0 and records["rows"] == [] and records["source"] == "snapshot"


def test_qb_files_are_counted_anonymously_without_blocking_finished_files(tmp_path):
    import json

    engine, task = setup_job(tmp_path)
    src = Path(task["source"])
    show = src / "Show"
    season = show / "第二季"
    season.mkdir()
    (show / "讲义.pdf").touch()
    (season / "课后作业.pdf").touch()
    (season / ".unwanted").mkdir()
    skipped = ["root-secret.!QB", "Show/第二季/new-secret.mp4.!qB",
               "Show/第二季/.hidden-secret.!qb", "Show/第二季/.unwanted/unused-secret.!qB"]
    for rel in skipped:
        (src / rel).touch()
    (season / "folder.!qB").mkdir()
    (season / "alias.!qB").symlink_to(src / skipped[0])

    for kind in ("preview", "retry_preview"):
        assert finish(engine, kind, source_dir="Show")["status"] == "done"
        assert engine.preview["skipped"]["downloading"] == 3
        assert [r["rel"] for r in engine.preview["rows"]] == ["Show/EP03 Video.mp4"]
    assert finish(engine, "preview")["status"] == "done"
    assert engine.preview["skipped"]["downloading"] == 4
    (show / "late-secret.!qB").touch()
    run = finish(engine, "execute", token=engine.preview["token"])
    assert run["status"] == "done" and run["result"]["downloading"] == 5
    assert run["result"]["written"] == 1
    target = Path(task["target"])
    assert len(list(target.rglob("*.pdf"))) == 2
    assert not any(p.name.lower().endswith(".!qb") for p in target.rglob("*"))
    saved = engine.directory_records({"task_id":"one", "source_dir":"Show"})
    assert saved["total"] == 2
    details = json.dumps([engine.preview, engine.history(), saved], ensure_ascii=False)
    assert "-secret." not in details
    for db in (engine.db, engine.control):
        with closing(sqlite3.connect(db)) as con:
            assert "-secret." not in "".join(con.iterdump())


def test_qb_only_scheduled_run_finishes_and_renamed_file_is_eligible(tmp_path):
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0]["interval"] = 60
    src = Path(task["source"])
    video = src / "Show/EP03 Video.mp4"
    downloading = video.rename(video.with_suffix(".mp4.!qB"))
    finish(engine, "preview", source_dir="Show")
    empty_run = finish(engine, "execute", token=engine.preview["token"])
    assert empty_run["status"] == "done" and empty_run["result"]["written"] == 0
    run = finish(engine, "scheduled")
    assert run["status"] == "done" and run["result"]["downloading"] == 1
    assert run["result"]["written"] == 0 and not Path(task["target"]).exists()
    assert engine.directory_records({"task_id":"one", "source_dir":"Show"})["rows"] == []
    downloading.rename(video)
    run = finish(engine, "scheduled")
    assert run["status"] == "done" and run["result"]["written"] == 1
    assert not run["result"].get("downloading")


@pytest.mark.parametrize("nested", [False, True])
def test_tasks_can_publish_to_overlapping_targets_and_undo_separately(tmp_path, nested):
    engine, first = setup_job(tmp_path)
    second_source = tmp_path / "input_two"
    (second_source / "Other").mkdir(parents=True)
    (second_source / "Other/EP01.mp4").write_bytes(b"second video")
    second_target = Path(first["target"]) / "资料库" if nested else Path(first["target"])
    second = dict(first, id="two", source=str(second_source), target=str(second_target))
    engine = runtime.Engine(engine.directory, {"tasks": [first, second]})
    assert not engine.error and len(engine.form()["tasks"]) == 2
    first_run = None
    for tid in ("one", "two"):
        assert finish(engine, "preview", task_id=tid)["status"] == "done"
        job = finish(engine, "execute", task_id=tid, token=engine.preview["token"])
        assert job["status"] == "done" and job["result"]["written"] == 1
        if tid == "one":
            first_run = job["id"]
    if not nested:
        (second_source / "Show").mkdir()
        (second_source / "Show/EP03 Video.mp4").write_bytes(b"unrelated content")
        finish(engine, "preview", task_id="two")
        collision = next(r for r in engine.preview["rows"] if r["rel"].startswith("Show/"))
        assert collision["status"] == "conflict"
    assert finish(engine, "rollback", run_id=first_run)["status"] == "done"
    assert next((second_target / "Other").rglob("*.mp4")).read_bytes() == b"second video"
    assert engine.mappings(dict(task_id="two", kind="media"))["total"] == 1
    for bad in (dict(second, source=str(Path(first["target"])/"source")), dict(second, target=first["source"])):
        with pytest.raises(ValueError, match="源目录"):
            runtime.normalize({"tasks":[first,bad]}, {})


@pytest.mark.parametrize("deep", [False, True])
def test_parent_task_skips_nested_task_source_and_its_historical_files(tmp_path, deep):
    engine, parent = setup_job(tmp_path)
    src = Path(parent["source"])
    relative = "Show/交给子任务" if deep else "Show"
    child_root = src / relative
    lesson = child_root / "课程"
    lesson.mkdir(parents=True)
    (lesson / "EP01.mp4").write_bytes(b"child video")
    (child_root / "资料").mkdir()
    (child_root / "资料/课堂笔记.pdf").touch()
    (src / "Show extra").mkdir()
    (src / "Show extra/EP02.mp4").write_bytes(b"parent video")
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    # 原来由父任务整理过的子目录，不能在切换归属后被误记为源文件缺失。
    (lesson / "EP01.mp4").unlink()
    (child_root / "资料/课堂笔记.pdf").unlink()
    (lesson / "第2讲.mp4.!qB").touch()
    child = dict(parent, id="two", name="任务 B", source=str(child_root), target=str(tmp_path/"child_out"))
    engine = runtime.Engine(engine.directory, {"tasks":[dict(parent, interval=60), child]})
    cards = {c["name"]: c for c in engine.source_directories({"task_id":"one"})["directories"]}
    assert cards["Show"]["kind"] == ("directory" if deep else "delegated")
    if not deep:
        assert cards["Show"]["managed_by"] == ["任务 B"]
        for kind in ("preview", "retry_preview"):
            rejected = engine.start(kind, {"task_id":"one","source_dir":"Show"})
            assert not rejected["ok"] and "任务 B" in rejected["error"]
    else:
        assert cards["Show"]["delegated_subdirs"] == [{"path":"交给子任务","tasks":["任务 B"]}]
    assert cards["Show extra"]["kind"] == "directory"
    for kind in ("preview", "retry_preview"):
        assert finish(engine, kind)["status"] == "done"
        preview = engine.preview
        assert preview["skipped"]["delegated_dirs"] == 1 and not preview["skipped"].get("downloading")
        for key in ("rows", "standalone_files", "unassigned_attachments"):
            assert not any(r["rel"].startswith(relative + "/") for r in preview[key])
    (src / "Show extra/EP03.mp4").write_bytes(b"parent next")
    run = finish(engine, "scheduled")
    assert run["status"] == "done" and run["result"]["written"] == 1
    assert finish(engine, "preview", task_id="two")["status"] == "done"
    assert engine.preview["skipped"]["downloading"] == 1


def test_legacy_download_blocks_lose_paths_but_keep_history(tmp_path):
    engine, task = setup_job(tmp_path)
    job = finish(engine, "preview")
    path = "Show/旧文件.mp4.!qB"
    job["result"]["download_markers"] = {"Show":path}
    job["message"] = "目录下载中，已停止执行：" + path + "，请在下载完成后重新扫描"
    engine.remember(task, job)
    engine.state(task, "download_markers", {"Show":path})
    again = runtime.Engine(engine.directory)
    saved = again.history()[0]
    assert saved["id"] == job["id"] and saved["result"]["paused_directories"] == 1
    assert again.state(task, "download_markers") == {}
    with closing(sqlite3.connect(again.control)) as con:
        assert path not in "".join(con.iterdump())


def test_directory_title_rebuild_and_keep_unmanaged_files(tmp_path):
    engine, task = setup_job(tmp_path)
    src, dst = Path(task["source"]), Path(task["target"])
    (src / "Show/资料").mkdir()
    (src / "Show/资料/讲义.pdf").write_bytes(b"notes")
    (src / "Show/EP03 Video.zh.srt").write_text("subtitle")
    (src / "Show/本集.pdf").write_bytes(b"ep notes")
    finish(engine, "preview")
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    (dst / "Show/个人笔记.txt").write_text("keep")
    (src / "Show/EP04 新课.mp4").write_bytes(b"new")
    finish(engine, "preview", source_dir="Show")
    assert engine.preview["directory_names"]["Show"]["organized"]
    token = engine.preview["token"]
    body = dict(task_id="one", token=token, directory_titles={"Show":"数学课"})
    assert not engine.start("execute", body)["ok"]
    job = finish(engine, "execute", token=token, show="Show", season=1, episode=3,
                 directory_titles={"Show":"数学课"}, confirm_reorganize=True)
    assert job["status"] == "done", job
    assert len(list((dst / "数学课").rglob("*.mp4"))) == 2
    assert len(list((dst / "数学课").rglob("*.pdf"))) == 2
    assert len(list((dst / "数学课").rglob("*.srt"))) == 1
    assert (dst / "Show/个人笔记.txt").read_text() == "keep"
    assert [f.name for f in (dst / "Show").rglob("*") if f.is_file()] == ["个人笔记.txt"]
    assert "Show" in job["result"]["retained_directories"]
    assert engine.mappings(dict(task_id="one", show="Show"))["total"] == 0
    assert "数学课" in (dst / "数学课/tvshow.nfo").read_text()
    (src / "Show/EP05 续课.mp4").write_bytes(b"next")
    restarted = runtime.Engine(engine.directory)
    finish(restarted, "preview", source_dir="Show")
    assert restarted.preview["directory_names"]["Show"]["current"] == "数学课"
    assert all(row["show"] == "数学课" for row in restarted.preview["rows"])
    assert restarted.preview["standalone_files"][0]["show"] == "数学课"


def test_named_batch_and_title_warning(tmp_path):
    engine, task = setup_job(tmp_path)
    src, dst = Path(task["source"]), Path(task["target"])
    docs = src / "2026（讲义）"
    docs.mkdir()
    (docs / "第1课.pdf").touch()
    finish(engine, "preview")
    token = engine.preview["token"]
    names = {"Show":"英文", docs.name:"资料"}
    denied = engine.start("execute", dict(task_id="one",token=token,directory_titles=names))
    assert not denied["ok"] and "确认" in denied["error"]
    job = finish(engine,"execute",token=token,directory_titles=names,confirm_titles=True)
    assert job["status"] == "done", job
    assert list((dst/"英文").rglob("*.mp4")) and (dst/"资料/第1课.pdf").is_file()
    assert not (dst/"Show").exists() and not (dst/docs.name).exists()
    finish(engine, "preview", source_dir="Show")
    (dst/"已占用").mkdir()
    # 故意占用实际目标视频；旧库应在冲突后完整保留。
    media = next((dst/"英文").rglob("*.mp4"))
    collision = dst/"已占用"/media.parent.name/media.name.replace("英文","已占用",1)
    collision.parent.mkdir()
    collision.write_text("foreign")
    failed = finish(engine, "execute", token=engine.preview["token"],directory_titles={"Show":"已占用"},confirm_reorganize=True)
    assert failed["status"] == "error" and collision.read_text() == "foreign"
    assert media.is_file() and engine.mappings(dict(task_id="one",show="英文",kind="media"))["total"] == 1


def test_title_undo_and_forget_after_complete_rename(tmp_path):
    import shutil

    engine, task = setup_job(tmp_path)
    target = Path(task["target"])
    finish(engine, "preview")
    finish(engine, "execute", token=engine.preview["token"])
    for attempt in range(2):
        finish(engine, "preview", source_dir="Show")
        run = finish(engine, "execute", token=engine.preview["token"], directory_titles={"Show":"新剧"},
                     confirm_reorganize=True)
        assert run["status"] == "done", run
        assert not (target/"Show").exists()
        if attempt == 0:
            undo = finish(engine, "rollback", run_id=run["id"])
            assert undo["status"] == "done", undo
            assert list((target/"Show").rglob("*.mp4")) and not list((target/"新剧").rglob("*.mp4"))
            engine = runtime.Engine(engine.directory)
            finish(engine, "preview")
            assert engine.preview["directory_names"]["Show"]["current"] == "Show"
    shutil.rmtree(target/"新剧")
    args = dict(task_id="one", show="新剧")
    check = engine.forget_show(args)
    assert check["ok"], check
    assert engine.forget_show(dict(args, token=check["token"]))["ok"]
    finish(engine, "preview")
    assert engine.preview["directory_names"]["Show"]["current"] == "Show"


def test_first_title_respects_selected_episode_and_batch_failure_is_reported(tmp_path):
    engine, task = setup_job(tmp_path)
    source, target = Path(task["source"]), Path(task["target"])
    (source/"Show/EP04 Lesson.mp4").write_bytes(b"next")
    finish(engine, "preview")
    result = finish(engine, "execute", token=engine.preview["token"], show="Show", season=1, episode=3,
                    directory_titles={"Show":"课程"})
    assert result["status"] == "done", result
    assert len(list((target/"课程").rglob("*.mp4"))) == 1
    (source/"讲义").mkdir()
    (source/"讲义/笔记.pdf").write_bytes(b"notes")
    (target/"资料").mkdir()
    (target/"资料/笔记.pdf").write_text("unmanaged")
    finish(engine, "preview")
    run = finish(engine, "execute", token=engine.preview["token"],directory_titles={"Show":"新课","讲义":"资料"},
                 confirm_reorganize=True)
    assert run["status"] == "error", run
    assert run["result"]["renamed_directories"] == 1 and run["result"]["failed"] == 1
    assert "笔记.pdf" in run["result"]["errors"][0]
    assert not (target/"课程").exists() and len(list((target/"新课").rglob("*.mp4"))) == 2
    assert (target/"资料/笔记.pdf").read_text() == "unmanaged"


def test_rename_interrupted_during_install_recovers_old_media_and_mappings(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    target = Path(task["target"])
    finish(engine,"preview")
    finish(engine,"execute",token=engine.preview["token"])
    finish(engine,"preview")
    move = runtime.writer._move
    def interrupted(src, name, dst, dest):
        if name.endswith(".mp4") and dest.startswith("old-"):
            assert list((target/"新剧").rglob("*.mp4"))
            raise OSError("模拟发布失败")
        return move(src, name, dst, dest)
    monkeypatch.setattr(runtime.writer, "_move", interrupted)
    run = finish(engine, "execute", token=engine.preview["token"], directory_titles={"Show":"新剧"}, confirm_reorganize=True)
    assert run["status"] == "error", run
    assert list((target/"Show").rglob("*.mp4")) and not list((target/"新剧").rglob("*.mp4"))
    assert engine.mappings(dict(task_id="one",show="Show",kind="media"))["total"] == 1
    assert engine.mappings(dict(task_id="one",show="新剧",kind="media"))["total"] == 0


def test_title_cleanup_protects_another_tasks_library_inside_old_folder(tmp_path):
    engine, task = setup_job(tmp_path)
    dst = Path(task["target"])
    src = tmp_path/"otherinput"
    (src/"外语").mkdir(parents=True)
    (src/"外语/EP01.mp4").write_bytes(b"foreign video")
    other = dict(task, id="two", name="other", source=str(src), target=str(dst/"Show"))
    engine = runtime.Engine(engine.directory, {"tasks":[task,other]})
    for tid in ("one","two"):
        finish(engine, "preview", task_id=tid)
        assert finish(engine, "execute", task_id=tid, token=engine.preview["token"])["status"] == "done"
    foreign = {p:p.read_bytes() for p in (dst/"Show/外语").rglob("*") if p.is_file()}
    finish(engine, "preview", source_dir="Show")
    run = finish(engine, "execute", token=engine.preview["token"],directory_titles={"Show":"新剧"},confirm_reorganize=True)
    assert run["status"] == "done" and run["result"]["retained_directories"] == ["Show"], run
    assert all(p.read_bytes() == content for p,content in foreign.items())
    assert engine.mappings(dict(task_id="two",show="外语",kind="media"))["total"] == 1
    assert engine.mappings(dict(task_id="one",show="Show"))["total"] == 0


def test_title_retry_keeps_reviewed_whole_directory_revision(tmp_path):
    engine, task = setup_job(tmp_path)
    src = Path(task["source"])/"Show"
    dst = Path(task["target"])
    finish(engine,"preview")
    finish(engine,"execute",token=engine.preview["token"])
    (src/"EP04 lesson.mp4").write_bytes(b"next")
    run = finish(engine,"retry_preview",source_dir="Show")
    assert run["status"] == "done" and engine.preview["directory_names"]["Show"]["full_revision"]
    # Only the new episode is a retry candidate. A change to a healthy episode must still
    # invalidate the reviewed whole-folder rebuild.
    (src/"EP03 Video.mp4").unlink()
    run = finish(engine,"execute",token=engine.preview["token"],show="Show",season=1,episode=4,
                 directory_titles={"Show":"学习"},confirm_reorganize=True)
    assert run["status"] == "error" and not (dst/"学习").exists()
    assert list((dst/"Show").rglob("*.mp4"))


def test_reviewed_ai_pair_is_required_and_reused_for_seasons(tmp_path, monkeypatch):
    from PIL import Image
    engine, task = setup_job(tmp_path)
    engine.config["tasks"][0].update(art="ai", ai_theme="default", interval=5)
    for season in ("Spring", "Winter"):
        path = Path(task["source"]) / "Show" / season
        path.mkdir()
        (path / "01.mp4").write_bytes(season.encode())
    calls = []
    def generate(config, prompt, kind, *, title, cancelled=None):
        calls.append((prompt, kind))
        return Image.new("RGB", (80, 80), "red" if prompt == "new" else "blue")
    monkeypatch.setattr(runtime.art, "generate", generate)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    finish(engine, "preview")
    base = dict(task_id="one", token=engine.preview["token"])
    assert not engine.start("execute", base)["ok"]
    assert not engine.start("prepare_covers", base)["ok"] and not calls
    prepared = finish(engine, "prepare_covers", send_titles=True, **base)
    assert prepared["status"] == "done", prepared
    view = engine.cover_preview(dict(base, job_id=prepared["id"]))
    assert view["shows"] == ["Show"] and set(view["images"]) == {"poster", "fanart"}
    redo = finish(engine, "prepare_covers", send_titles=True, **base, cover_id=view["cover_id"],
                  cover_show="Show", prompt="new")
    second = engine.cover_preview(dict(base, job_id=redo["id"]))
    assert second["images"]["fanart"] != view["images"]["fanart"]
    assert second["images"]["poster"] != view["images"]["poster"]
    assert not Path(task["target"]).exists()
    assert not engine.start("execute", dict(base, cover_id=view["cover_id"]))["ok"]
    assert not engine.start("execute", dict(base, show="Show", cover_id=second["cover_id"]))["ok"]
    job = finish(engine, "execute", **base, cover_id=second["cover_id"])
    assert job["status"] == "done", job
    assert calls == [("default", "poster"), ("default", "fanart"), ("new", "poster"), ("new", "fanart")]
    root = Path(task["target"]) / "Show"
    for kind, size in (("poster", (600, 900)), ("fanart", (960, 540))):
        with Image.open(root / (kind + ".jpg")) as series:
            assert series.size == size
            seasons = sorted(root.glob("season*-" + kind + ".jpg"))
            if kind == "poster":
                assert len(seasons) >= 2
                assert all(path.read_bytes() == (root / "poster.jpg").read_bytes() for path in seasons)
            else:
                assert not seasons
    finish(engine, "preview")
    assert not engine.start("execute", dict(base, token=engine.preview["token"], cover_id=second["cover_id"]))["ok"]


def test_ai_review_uses_renamed_show_and_updates_other_seasons_on_scoped_execution(tmp_path, monkeypatch):
    from PIL import Image
    engine, task = setup_job(tmp_path)
    current = engine.config["tasks"][0]
    current.update(art="ai", ai_theme="sky", ai_limit=3)
    source = Path(task["source"]) / "Show"
    video = source / "EP03 Video.mp4"
    (source / "Spring").mkdir()
    video.rename(source / "Spring" / video.name)
    (source / "Winter").mkdir()
    (source / "Winter" / "01.mp4").write_bytes(b"winter")
    calls = []
    def generate(config, prompt, kind, *, title, cancelled=None):
        calls.append(kind)
        return Image.new("RGB", (16, 16), "red" if len(calls) == 1 else "blue")
    monkeypatch.setattr(runtime.art, "generate", generate)
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    finish(engine, "preview")
    def run(**args):
        base = dict(token=engine.preview["token"], **args)
        job = finish(engine, "prepare_covers", send_titles=True, **base)
        receipt = engine.cover_preview(dict(task_id="one", job_id=job["id"]))
        assert receipt["shows"] == ["Nature"]
        return finish(engine, "execute", **base, cover_id=receipt["cover_id"])
    assert run(directory_titles={"Show": "Nature"})["status"] == "done"
    root = Path(task["target"]) / "Nature"
    other = root / "season02-poster.jpg"
    previous = other.read_bytes()
    finish(engine, "preview")
    result = run(show="Nature", season=1)
    assert result["status"] == "done" and result["result"]["existing"] == 1
    assert other.read_bytes() != previous
    assert finish(engine, "rollback", run_id=result["id"])["status"] == "done"
    assert other.read_bytes() == previous
    assert calls == ["poster", "fanart"] * 2

    # 图片管理选中季时只预览和重做季竖图，复用上次确认的整剧底图。
    scope = dict(show="Nature", season=2, refresh=True)
    poster = root / "season02-poster.jpg"
    poster.unlink()
    old = {p.name:p.read_bytes() for p in root.glob("*.jpg")}
    prepared = finish(engine, "prepare_covers", send_titles=True, cover_mode="artwork", **scope)
    view = engine.cover_preview(dict(task_id="one", job_id=prepared["id"]))
    assert set(view["images"]) == {"poster"} and view["title"] == "Winter"
    restored = finish(engine, "artwork", cover_id=view["cover_id"], **scope)
    assert restored["status"] == "done" and restored["result"]["written"] == 1
    assert calls == ["poster", "fanart"] * 2 and poster.read_bytes() == (root / "poster.jpg").read_bytes()
    assert all((root / name).read_bytes() == original for name, original in old.items())


def test_poster_pair_uses_one_snapshot_and_handles_absent_fanart(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *a: None)
    finish(engine, "preview")
    finish(engine, "execute", token=engine.preview["token"])
    original = engine.mapping_cache.read
    reads = []
    def read(*args, **kwargs):
        reads.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(engine.mapping_cache, "read", read)
    args = dict(task_id="one", show="Show", pair=True)
    both = engine.poster(args)
    assert both["poster"]["ok"] and both["fanart"]["ok"] and len(reads) == 1
    assert both["poster"]["image"] != both["fanart"]["image"]
    for kind in ("poster", "fanart"):
        with runtime.art.Image.open(Path(task["target"]) / "Show" / (kind + ".jpg")) as saved:
            assert both[kind]["size"] == list(saved.size)
    (Path(task["target"]) / "Show/fanart.jpg").unlink()
    partial = engine.poster(args)
    assert partial["poster"]["ok"] and not partial["fanart"]["ok"]
    assert not engine.poster(dict(args, season=1))["ok"]
    assert engine.poster(dict(task_id="one", show="Show", season=1))["image"]


def test_managed_cover_pair_is_published_in_one_transaction(tmp_path, monkeypatch):
    engine, task = setup_job(tmp_path)
    monkeypatch.setattr(runtime.art, "frame", lambda *a: None)
    finish(engine, "preview")
    finish(engine, "execute", token=engine.preview["token"])
    row, = runtime.writer.previous(engine.db, task)
    folder = Path(task["target"]) / "Show"
    before = {p.name:p.read_bytes() for p in folder.glob("*.jpg")}
    # 第二张图无法读取时，也要保留第一张图的原始版本。
    replacement = tmp_path / "new.jpg"
    replacement.write_bytes(b"new artwork")
    out = runtime.writer.install_art(engine.db, task, row, "pair-failed",
                                     {"Show/poster.jpg":replacement, "Show/fanart.jpg":tmp_path/"missing"},
                                     replace=True, together=True)
    assert out["failed"] and out["written"] == 0
    assert {p.name:p.read_bytes() for p in folder.glob("*.jpg")} == before


@pytest.mark.parametrize("failure", [None, "stage", "install", "backup"])
def test_confirm_season_covers_uses_one_ledger_and_one_undo_unit(tmp_path, monkeypatch, failure):
    from PIL import Image
    engine, task = setup_job(tmp_path)
    root = Path(task["source"]) / "Show"
    (root / "EP03 Video.mp4").unlink()
    for name in ("Spring", "Summer", "Autumn"):
        season = root / name
        season.mkdir()
        for number in (1, 2):
            (season / f"EP{number:02d}.mp4").write_bytes(f"{name}{number}".encode())
    monkeypatch.setattr(runtime.art, "frame", lambda *args: None)
    assert finish(engine, "preview")["status"] == "done"
    assert finish(engine, "execute", token=engine.preview["token"])["status"] == "done"
    engine.config["tasks"][0].update(art="ai", ai_theme="tree", ai_limit=2)
    monkeypatch.setattr(runtime.art, "generate", lambda *args, **kw: Image.new("RGB", (18, 26), "green"))
    folder = Path(task["target"]) / "Show"
    before = {p.name: p.read_bytes() for p in folder.glob("*.jpg")}
    scope = dict(show="Show", refresh=True)
    prepared = finish(engine, "prepare_covers", cover_mode="artwork", send_titles=True, **scope)
    cover = engine.cover_preview(dict(task_id="one", job_id=prepared["id"]))["cover_id"]
    sessions = []
    initialize = runtime.writer._Store.__init__
    def record(self, *args, **kwargs):
        sessions.append(1)
        initialize(self, *args, **kwargs)
    monkeypatch.setattr(runtime.writer._Store, "__init__", record)
    if failure == "stage":
        stage = runtime.writer._stage_image
        def reject_last(tx, target, name, *args):
            if name.endswith("season03-poster.jpg"):
                raise OSError("模拟季海报写入失败")
            return stage(tx, target, name, *args)
        monkeypatch.setattr(runtime.writer, "_stage_image", reject_last)
    elif failure:
        move = runtime.writer._move
        interrupted = False
        def interrupt_move(src, name, dst, dest):
            nonlocal interrupted
            selected = dest if failure == "install" else name
            if not interrupted and selected == "season03-poster.jpg":
                interrupted = True
                raise OSError("模拟目录发布中断")
            return move(src, name, dst, dest)
        monkeypatch.setattr(runtime.writer, "_move", interrupt_move)
    job = finish(engine, "artwork", cover_id=cover, **scope)
    assert len(sessions) == 1
    if failure:
        assert job["status"] == "error" and job["result"]["written"] == 0
        assert {p.name: p.read_bytes() for p in folder.glob("*.jpg")} == before
        return
    assert job["status"] == "done" and job["result"]["written"] == 5
    with closing(sqlite3.connect(engine.db)) as conn:
        assert conn.execute("SELECT count(*) FROM series_changes WHERE run=?", (job["id"],)).fetchone() == (1,)
    assert all(p.read_bytes() == (folder / "poster.jpg").read_bytes() for p in folder.glob("season*-poster.jpg"))
    assert finish(engine, "rollback", run_id=job["id"])["status"] == "done"
    assert {p.name: p.read_bytes() for p in folder.glob("*.jpg")} == before
