import copy
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import planner, writer, retry


def put(root, rel, data=None):
    """创建隔离测试媒体或字幕。"""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is None:
        # 普通测试分集代表不同媒体；仅显式传入相同内容的夹具表示重复视频。
        data = rel.encode("utf-8") if path.suffix == ".mp4" else b"sample"
    path.write_bytes(data)
    return path


def art(task, row, source, media, temp):
    """用普通文件代替实际渲染，在真实 writer 中登记四种图片。"""
    generated = put(temp, "sample.jpg", b"image")
    return {str(path): generated for path in writer._art_names(Path(row["dest"]), row["season"])
            if not (Path(task["target"]) / path).exists()}


@pytest.fixture
def library(tmp_path):
    source, target = tmp_path / "source", tmp_path / "library"
    source.mkdir()
    target.mkdir()
    return tmp_path / "ledger.db", dict(id="unit", source=str(source), target=str(target), transfer="copy")


def scan(library, *, choices=None):
    db, task = library
    old = writer.previous(db, task)
    docs = writer.previous_standalone(db, task)
    full = planner.plan(task, old, choices, previous_standalone=docs)
    frozen = copy.deepcopy(full)
    picked = retry.select_retry(db, task, full, old, docs)
    assert full == frozen
    return full, picked


def publish(library):
    db, task = library
    full = planner.plan(task, writer.previous(db, task), previous_standalone=writer.previous_standalone(db, task))
    res = writer.publish(db, task, full["rows"], "seed", None, None, art, standalone_files=full["standalone_files"])
    assert not res["errors"], res
    return full["rows"]


def test_healthy_ledger_is_omitted_and_pending_regular_inputs_keep_plan_numbers(library):
    db, task = library
    src = Path(task["source"])
    put(src, "课程/S01/EP01-甲.mp4")
    put(src, "课程/S01/材料.pdf")
    put(src, "课程/共用/手册.pdf")
    existing, = publish(library)
    assert scan(library)[1]["retry_summary"] == dict(eligible=0, review=0, unassigned=0, healthy_omitted=2)
    assert not scan(library)[1]["rows"]
    put(src, "课程/S01/EP02-乙.mp4")
    put(src, "课程/共用/新增.doc")
    full, picked = scan(library)
    assert picked["retry_only"] is True
    assert [(r["rel"], r["episode"]) for r in picked["rows"]] == [(full["rows"][1]["rel"], 2)]
    assert len(picked["standalone_files"]) == 1 and picked["standalone_files"][0]["rel"].endswith("新增.doc")
    assert picked["estimated_bytes"] == sum(r["estimate_bytes"] for r in [*picked["rows"], *picked["standalone_files"]])
    assert picked["rows"][0]["retry_reason"] and existing["dest"] == full["rows"][0]["dest"]


def test_only_pending_attachments_and_missing_media_are_selected_and_costed(library):
    db, task = library
    src, target = Path(task["source"]), Path(task["target"])
    first = put(src, "课程/S01/EP01-甲.mp4", b"video")
    put(src, "课程/S01/已有.pdf")
    row, = publish(library)
    put(src, "课程/S01/新.pdf", b"pending")
    full, picked = scan(library)
    one, = picked["rows"]
    assert one["status"] == "existing" and [a["rel"] for a in one["attachments"]] == ["课程/S01/新.pdf"]
    assert "附件" in one["retry_reason"] and picked["estimated_bytes"] == 7
    (target / row["dest"]).unlink()
    missing, = scan(library)[1]["rows"]
    assert "视频" in missing["retry_reason"] and missing["estimate_bytes"] == 7 + first.stat().st_size
    assert missing["dest"] == row["dest"]


def test_episode_and_shared_assets_choose_a_single_representative_or_pending_episode(library):
    _, task = library
    src, target = Path(task["source"]), Path(task["target"])
    for n in (1, 2, 3):
        put(src, f"课/S01/EP0{n}.mp4")
    rows = publish(library)
    shared = Path(rows[0]["dest"]).parents[1] / "poster.jpg"
    (target / shared).unlink()
    (target / Path(rows[0]["dest"]).parent / "season.nfo").unlink()
    one, = scan(library)[1]["rows"]
    assert "图片" in one["retry_reason"] and "NFO" in one["retry_reason"]
    put(src, "课/S01/EP04.mp4")
    new, = scan(library)[1]["rows"]
    assert new["episode"] == 4 and new["status"] == "ready"
    (target / Path(rows[1]["dest"]).with_suffix(".nfo")).unlink()
    assert {r["episode"] for r in scan(library)[1]["rows"]} == {2, 4}


def test_manual_images_and_locked_art_are_respected(library):
    _, task = library
    src, target = Path(task["source"]), Path(task["target"])
    put(src, "课/S01/EP01.mp4")
    row, = publish(library)
    thumb = target / Path(row["dest"]).with_name(Path(row["dest"]).stem + "-thumb.jpg")
    thumb.write_bytes(b"manual")
    assert not scan(library)[1]["rows"]
    thumb.unlink()
    assert len(scan(library)[1]["rows"]) == 1
    task["art_locked"] = True
    assert not scan(library)[1]["rows"]


def test_missing_new_and_protected_subtitle_paths_bind_review(library):
    _, task = library
    src, target = Path(task["source"]), Path(task["target"])
    put(src, "课/S01/EP01.mp4")
    sub = put(src, "课/S01/EP01.zh.srt", b"old")
    row, = publish(library)
    media = Path(row["dest"])
    dest = target / media.with_name(media.stem + ".zh.srt")
    dest.unlink()
    put(src, "课/S01/EP01.en.srt", b"recent")
    selected, = scan(library)[1]["rows"]
    assert selected["status"] == "existing" and "字幕" in selected["retry_reason"]
    put(src, "课/S01/EP01.en.srt", b"changed after preview")
    assert scan(library)[1]["rows"][0] != selected
    dest.write_bytes(b"user")
    review, = scan(library)[1]["rows"]
    assert review["status"] == "conflict" and "字幕" in review["retry_reason"]
    dest.unlink()
    sub.unlink()
    refused, = scan(library)[1]["rows"]
    assert refused["status"] == "conflict" and "字幕" in refused["reason"]


def test_existing_manual_nfo_is_review_and_unsafe_source_destination_is_never_followed(library, tmp_path):
    _, task = library
    src, target = Path(task["source"]), Path(task["target"])
    put(src, "课/S01/EP01.mp4")
    row, = publish(library)
    nfo = (target / row["dest"]).with_suffix(".nfo")
    nfo.unlink()
    foreign = put(tmp_path, "private", b"manual")
    nfo.symlink_to(foreign)
    selected, = scan(library)[1]["rows"]
    assert selected["status"] == "conflict" and "NFO" in selected["retry_reason"]
    assert foreign.read_bytes() == b"manual"


def test_historical_mapping_is_never_moved_and_quarantined_rows_remain(library):
    db, task = library
    src = Path(task["source"])
    put(src, "课/S01/EP01.mp4")
    original, = publish(library)
    full, _ = scan(library)
    rel = original["rel"]
    previous = writer.previous(db, task)
    row = dict(full["rows"][0], dest="课/Season 02/other.mp4", season=2, episode=3, status="ready")
    result = retry.select_retry(db, task, dict(full, rows=[row]), previous, [])
    assert result["rows"][0]["status"] == "conflict" and "映射" in result["rows"][0]["reason"]
    put(src, "课/S01/EP02.mp4")
    (src / rel).unlink()
    full, picked = scan(library, choices={"课/S01/EP02.mp4": {"skip": True}})
    assert {r["status"] for r in picked["rows"]} == {"missing", "skipped"}
    assert picked["skipped"] == full["skipped"] and picked["warnings"] == full["warnings"]
    assert picked["unassigned_attachments"] == full["unassigned_attachments"]
    assert picked["retry_summary"]["review"] == 2 and picked["retry_summary"]["eligible"] == 0


def test_read_only_and_task_scope(library, monkeypatch):
    db, task = library
    put(Path(task["source"]), "课/S01/EP01.mp4")
    full = planner.plan(task, [])
    result = retry.select_retry(db, task, full, [], [])
    assert not db.exists() and result["retry_summary"]["eligible"] == 1
    publish(library)
    previous = writer.previous(db, task)
    full = planner.plan(task, previous)
    monkeypatch.setattr(writer, "_recover", lambda *_: pytest.fail("只读筛选不得执行恢复"))
    before = db.read_bytes(), db.stat().st_mtime_ns
    assert not retry.select_retry(db, task, full, previous, [])["rows"]
    forbidden, = retry.select_retry(db, dict(task, id="other"), full, [], [])["rows"]
    assert forbidden["status"] == "conflict"
    assert before == (db.read_bytes(), db.stat().st_mtime_ns)


def test_retry_publish_respects_season_scope_and_frozen_episode_sidecars(library):
    db, task = library
    src, target = Path(task["source"]), Path(task["target"])
    for n in (1, 2):
        put(src, f"课/S0{n}/EP01.mp4")
    rows = publish(library)
    season_paths = [(target / row["dest"]).parent / "season.nfo" for row in rows]
    for path in season_paths:
        path.unlink()
    row = scan(library)[1]["rows"][0]
    put(src, "课/S01/EP01.en.srt")
    own = (target / row["dest"]).with_suffix(".nfo")
    own.unlink()
    out = writer.publish(db, task, [row], "scoped", None, None, retry_only=True)
    assert not out["errors"], out
    assert not own.exists() and not list((target / row["dest"]).parent.glob("*.srt"))
    assert season_paths[0].is_file() and not season_paths[1].exists()


def test_retry_new_episode_updates_shared_count_but_never_writes_another_season(library):
    import xml.etree.ElementTree as ET
    db, task = library
    src, target = Path(task["source"]), Path(task["target"])
    for n in (1, 2):
        put(src, f"课/S0{n}/EP01.mp4")
    rows = publish(library)
    other = (target / rows[1]["dest"]).parent / "season.nfo"
    other.unlink()
    put(src, "课/S01/EP02.mp4")
    row, = [r for r in scan(library)[1]["rows"] if r["status"] == "ready"]
    out = writer.publish(db, task, [row], "new", None, None, retry_only=True)
    assert out["written"] == 1 and not out["errors"]
    assert not other.exists()
    assert ET.parse(target / "课/tvshow.nfo").findtext("episode") == "3"


def test_retry_does_not_publish_a_changed_reviewed_subtitle_or_missing_unreviewed_video(library):
    db, task = library
    src, target = Path(task["source"]), Path(task["target"])
    put(src, "课/S01/EP01.mp4")
    row, = publish(library)
    sub = put(src, "课/S01/EP01.en.srt")
    selected, = scan(library)[1]["rows"]
    sub.write_bytes(b"replacement")
    out = writer.publish(db, task, [selected], "changed-after-preview", None, None, retry_only=True)
    assert out["failed"] == 1 and not list((target / row["dest"]).parent.glob("*.srt"))
    selected, = scan(library)[1]["rows"]
    (target / row["dest"]).unlink()
    out = writer.publish(db, task, [selected], "media-changed", None, None, retry_only=True)
    assert out["failed"] == 1 and not (target / row["dest"]).exists()


def test_unfinished_ai_slots_ignore_successful_marks_manual_source_art_and_fanart(library, monkeypatch):
    from app.plugins.localseriesorganizer import artwork
    _, task = library
    src, target = Path(task["source"]), Path(task["target"])
    put(src, "课/S01/EP01.mp4")
    put(src, "课/S01/EP02.mp4")
    rows = publish(library)
    task.update(art="ai", ai_episodes=False, _retry_art_marks={})
    expected = artwork.locations(rows[0])
    for kind in ("poster", "season"):
        sig = writer._signature((target / expected[kind]).stat())
        task["_retry_art_marks"]["/".join(str(sig[k]) for k in writer._SIG)] = "pending"
    selection, = scan(library)[1]["rows"]
    assert set(selection["retry_assets"]["ai_art"]) == {expected["poster"], expected["season"]}
    assert "AI" in selection["retry_reason"] and not selection["retry_assets"]["art"]
    sig = writer._signature((target / expected["poster"]).stat())
    task["_retry_art_marks"]["/".join(str(sig[key]) for key in writer._SIG)] = "previous-model-success"
    monkeypatch.setattr(artwork, "source_art", lambda task, row, path, kind: object() if kind == "season" else None)
    assert scan(library)[1]["rows"] == []
    task["ai_episodes"] = True
    thumb = target / expected["episode"]
    thumb.unlink()
    thumb.write_bytes(b"manual")
    assert not scan(library)[1]["rows"]  # 未知来源的旧缩略图保留。
    second = target / artwork.locations(rows[1])["episode"]
    sig = writer._signature(second.stat())
    task["_retry_art_marks"]["/".join(str(sig[k]) for k in writer._SIG)] = "pending"
    selection, = scan(library)[1]["rows"]
    assert selection["episode"] == 2 and selection["retry_assets"]["ai_art"] == [artwork.locations(rows[1])["episode"]]
    task["art_locked"] = True
    assert scan(library)[1]["rows"] == []


def test_standalone_ready_batch_and_unassigned_counts(library):
    db, task = library
    full = dict(rows=[], standalone_files=[dict(rel=str(i), status="ready", estimate_bytes=1) for i in range(368)],
                warnings=[], skipped={"ignored": 909}, unassigned_attachments=[{"rel": "failed.pdf", "reason": "需复核"}])
    picked = retry.select_retry(db, task, full, [], [])
    assert len(picked["standalone_files"]) == picked["retry_summary"]["eligible"] == 368
    assert picked["estimated_bytes"] == 368 and picked["retry_summary"]["unassigned"] == 1
    assert picked["skipped"] == {"ignored": 909}


def test_only_reproducible_old_shared_covers_can_enter_ai_retry(library, tmp_path):
    from PIL import Image
    from app.plugins.localseriesorganizer import artwork
    db, task = library
    src, target = Path(task["source"]), Path(task["target"])
    video = put(src, "课/S01/EP01.mp4")
    source_cover = src / "课/poster.jpg"
    Image.new("RGB", (128, 128), "blue").save(source_cover)
    row, = publish(library)
    slots = artwork.locations(row)
    sample = artwork.save_jpeg(artwork.source_art(task, row, video, "poster"), tmp_path)
    old = artwork.cover("season", artwork.title_of("season", row), row["show"])
    generated = artwork.save_jpeg(old, tmp_path)
    result = writer.install_art(db, task, row, "old", {slots["poster"]: sample, slots["season"]: generated}, replace=True)
    assert result["written"] == 2, result
    source_cover.unlink()
    task.update(art="ai", ai_episodes=True, _retry_art_marks={})
    selected, = scan(library)[1]["rows"]
    assert selected["retry_assets"]["ai_art"] == [slots["season"]]
    assert (target / slots["poster"]).read_bytes() == sample.read_bytes()


def test_retry_omits_registered_duplicates_and_selects_pending_records(library):
    """已登记副本不进入重试；未登记副本只安排零写入的台账工作。"""
    db, task = library
    src = Path(task["source"])
    put(src, "课程/S01/EP01.mp4", b"canonical")
    data = planner.plan(task, [])
    canonical, = data["rows"]
    data["rows"].extend([
        dict(canonical, rel="课程/S01/registered.mp4", status="duplicate", duplicate_registered=True,
             duplicate_of=canonical["rel"], estimate_bytes=0),
        dict(canonical, rel="课程/S01/pending.mp4", status="duplicate", duplicate_registered=False,
             duplicate_of=canonical["rel"], estimate_bytes=0),
        dict(canonical, rel="课程/S01/blocked.mp4", status="duplicate", duplicate_registered=False,
             duplicate_blocked=True, duplicate_of=canonical["rel"], estimate_bytes=0),
    ])
    result = retry.select_retry(db, task, data, [], [])
    assert [row["rel"] for row in result["rows"]] == [canonical["rel"], "课程/S01/pending.mp4", "课程/S01/blocked.mp4"]
    assert result["retry_summary"]["eligible"] == 1
    assert result["retry_summary"]["review"] == 1
    assert result["retry_summary"]["duplicates_pending"] == 1
    assert result["retry_summary"]["healthy_omitted"] == 1


def test_retry_conflict_in_canonical_assets_blocks_duplicate_registration(library, monkeypatch):
    """重试的目标核对额外发现主片冲突时，不启用副本登记。"""
    db, task = library
    src = Path(task["source"])
    put(src, "课程/S01/EP01.mp4", b"canonical")
    data = planner.plan(task, [])
    canonical, = data["rows"]
    data["rows"].append(dict(canonical, rel="课程/S01/pending.mp4", status="duplicate",
                             duplicate_registered=False, duplicate_of=canonical["rel"], estimate_bytes=0))

    def conflict(*args):
        raise ValueError("既有目标冲突")

    monkeypatch.setattr(retry, "_assets", conflict)
    result = retry.select_retry(db, task, data, [], [])
    alias = next(r for r in result["rows"] if r["status"] == "duplicate")
    assert alias["duplicate_blocked"] and alias["duplicate_canonical_status"] == "conflict"
    assert "既有目标冲突" in alias["retry_reason"]
    assert result["retry_summary"]["review"] == 2
    assert not result["retry_summary"].get("duplicates_pending")
