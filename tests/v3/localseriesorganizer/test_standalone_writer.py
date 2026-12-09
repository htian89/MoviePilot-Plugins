from contextlib import closing
from pathlib import Path
import json
import os
import sqlite3

import pytest

from app.plugins.localseriesorganizer import writer


@pytest.fixture
def library(tmp_path):
    """为每次发布建立独立的源目录、媒体库和台账。"""
    src, target = tmp_path / "source", tmp_path / "target"
    src.mkdir()
    target.mkdir()
    return tmp_path / "ledger.sqlite3", dict(id="course", source=str(src), target=str(target), transfer="link")


def item(task, name="课程/S01/基础/资料/手册.pdf", dest="课程/资料/手册.pdf", season=None):
    """冻结普通资料的源文件身份。"""
    src = Path(task["source"]) / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"reviewed handout")
    return dict(rel=name, dest=dest, show="课程", season=season, status="ready", reason="",
                estimate_bytes=src.stat().st_size, **writer._signature(src.stat()))


def publish(library, docs, run="files", rows=(), cancelled=None):
    db, task = library
    return writer.publish(db, task, list(rows), run, None, cancelled, standalone_files=docs)


def episode(task, season=1):
    rel = "课程/S01/基础/01.mp4"
    src = Path(task["source"]) / rel
    src.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        src.write_bytes(b"episode")
    return dict(rel=rel, dest=f"课程/Season {season:02d}/S{season:02d}E01.mp4", show="课程", season=season,
                episode=1, title="01", status="ready", action="link", **writer._signature(src.stat()))


@pytest.mark.parametrize("mode,linked", [("link", True), ("copy", False), ("link_copy", True)])
def test_publish_nested_standalone_records_identity_is_idempotent_and_undoes(library, mode, linked):
    db, task = library
    task["transfer"] = mode
    doc = item(task)
    other = item(task, "课程/通用资料/附录.doc", "课程/通用资料/附录.doc", None)
    assert writer.previous_standalone(db, task) == [] and not db.exists()
    res = publish(library, [doc, other])
    assert res["standalone_written"] == 2 and not res["errors"] and res["attachments_written"] == 0
    src, target = Path(task["source"]), Path(task["target"])
    assert (src / doc["rel"]).samefile(target / doc["dest"]) is linked
    ledger = {entry["rel"]: entry for entry in writer.previous_standalone(db, task)}
    assert ledger[doc["rel"]] == dict(rel=doc["rel"], dest=doc["dest"], show="课程", season=None,
        source_root=str(src), target_identity=writer._signature((target/doc["dest"]).stat()), **writer._signature((src/doc["rel"]).stat()))
    assert ledger[other["rel"]]["season"] is None
    assert not writer.previous_standalone(db, dict(task, id="other")) and not writer.previous(db, task)
    assert not list(target.rglob("*.nfo"))
    retry = publish(library, [dict(doc, status="existing"), other], "retry")
    assert retry["standalone_existing"] == 2 and not retry["errors"]
    with closing(sqlite3.connect(db)) as conn:
        objects = [json.loads(raw) for raw, in conn.execute("SELECT data FROM series_objects")]
        assert all(m["owner"] and m["kind"] == "standalone" and m["run"] == "files" for m in objects)
        assert not conn.execute("SELECT 1 FROM series_changes WHERE run='retry'").fetchone()
    assert writer.rollback(db, task, "files")["removed"] == 2
    assert (src / doc["rel"]).exists() and not (target / doc["dest"]).exists()
    assert not writer.previous_standalone(db, task)


@pytest.mark.parametrize("hazard", ["alias-parent", "alias-file", "foreign", "symlink-parent", "symlink-source", "stale", "late-alias"])
def test_protects_manual_targets_and_unsafe_inputs(library, tmp_path, monkeypatch, hazard):
    db, task = library
    doc = item(task, "课程/A/Folder/Sheet.pdf", "课程/Folder/Sheet.pdf", None)
    src, target = Path(task["source"]) / doc["rel"], Path(task["target"]) / doc["dest"]
    external = tmp_path / "external"
    external.mkdir()
    if hazard == "symlink-source":
        (external / "link").write_bytes(src.read_bytes())
        src.unlink()
        src.symlink_to(external / "link")
    elif hazard == "stale":
        src.write_bytes(b"updated")
    elif hazard == "symlink-parent":
        target.parent.parent.mkdir()
        target.parent.symlink_to(external, target_is_directory=True)
    elif hazard == "alias-parent":
        target.parent.with_name("Ｆolder").mkdir(parents=True)
    elif hazard in ("foreign", "alias-file"):
        target.parent.mkdir(parents=True)
        (target if hazard == "foreign" else target.with_name("sheet.PDF")).write_bytes(b"manual")
    else:
        original = writer._move
        def install_and_introduce_alias(*args):
            original(*args)
            if args[-1] == target.name:
                target.with_name("sheet.PDF").write_bytes(b"late alias")
        monkeypatch.setattr(writer, "_move", install_and_introduce_alias)
    res = publish(library, [doc])
    assert res["standalone_failed"] == 1 and doc["rel"] in res["errors"][0]
    assert not writer.previous_standalone(db, task)
    if hazard == "foreign":
        assert target.read_bytes() == b"manual"
    else:
        assert not target.exists()
    if hazard == "late-alias":
        assert target.with_name("sheet.PDF").read_bytes() == b"late alias"


def test_retarget_source_root_change_and_manual_replacement_preserve_original(library):
    db, task = library
    doc = item(task)
    assert publish(library, [doc])["standalone_written"] == 1
    changed = dict(doc, dest="课程/手册.pdf")
    res = publish(library, [changed], "reassign")
    assert res["standalone_failed"] == 1 and doc["dest"] in res["errors"][0] and changed["dest"] in res["errors"][0]
    root = Path(task["source"]).with_name("renamed")
    Path(task["source"]).rename(root)
    assert publish((db, dict(task, source=str(root))), [doc], "root-change")["standalone_failed"] == 1
    target = Path(task["target"]) / doc["dest"]
    target.unlink()
    target.write_bytes(b"manual")
    assert publish((db, dict(task, source=str(root))), [doc], "manual")["standalone_failed"] == 1
    res = writer.rollback(db, task, "files")
    assert not res["errors"] and res["skipped"] == 1 and target.read_bytes() == b"manual"
    assert not writer.previous_standalone(db, task)


@pytest.mark.parametrize("first", ["attachment", "standalone"])
def test_no_duplicate_between_episode_and_standalone(library, first):
    db, task = library
    row = episode(task)
    doc = item(task, "课程/S01/基础/原文.pdf", "课程/原文.pdf")
    attached = dict(doc, dest="课程/Season 01/S01E01(原文).pdf")
    if first == "attachment":
        assert publish(library, [], "attach", [dict(row, attachments=[attached])])["attachments_written"] == 1
        result = publish(library, [doc])
        assert result["standalone_failed"] == 1 and not writer.previous_standalone(db, task)
    else:
        assert publish(library, [doc])["standalone_written"] == 1
        result = publish(library, [], "attach", [dict(row, attachments=[attached])])
        assert result["attachments_failed"] == 1 and not writer.previous(db, task)[0]["attachments"]
    assert doc["rel"] in result["errors"][0]


def test_registered_season_material_blocks_season_remapping_and_later_undo(library):
    db, task = library
    row = episode(task)
    assert not publish(library, [], "episodes", [row])["errors"]
    doc = item(task, dest="课程/Season 01/资料/手册.pdf", season=1)
    assert publish(library, [doc])["standalone_written"] == 1
    moved = dict(episode(task, 2), previous_dest=row["dest"])
    assert publish(library, [], "blocked", [moved])["failed"] == 1
    assert writer.previous(db, task)[0]["season"] == 1
    assert not writer.rollback(db, task, "files")["errors"]
    assert not publish(library, [], "move", [moved])["errors"]
    assert publish(library, [dict(doc, dest=doc["dest"].replace("Season 01", "Season 02"), season=2)], "after")["standalone_written"] == 1
    assert writer.rollback(db, task, "move")["failed"] == 1
    assert writer.previous(db, task)[0]["season"] == 2
    assert not writer.rollback(db, task, "after")["errors"]
    assert not writer.rollback(db, task, "move")["errors"]


def test_forged_video_reserved_dest_and_unassigned_media_season_are_refused(library):
    _, task = library
    row = episode(task)
    doc = item(task)
    invalid = [dict(doc, dest="另一剧/资料/手册.pdf"), dict(doc, dest="课程/Season 01/资料/冒充.pdf"),
               dict(doc, dest="../outside.pdf"), dict(doc, status="skipped"),
               item(task, "课程/Season 01/资料/other.pdf", "课程/Season 01/资料/other.pdf", None),
               item(task, "课程/资料/video.mp4", "课程/资料/video.mp4", None)]
    res = publish(library, invalid, rows=[row])
    assert res["written"] == 1 and res["standalone_written"] == 0 and res["standalone_failed"] == len(invalid)


@pytest.mark.parametrize("former_kind", ["attachment", "standalone"])
@pytest.mark.parametrize("renamed", [False, True])
def test_only_a_still_present_source_can_share_its_identity_with_another_rel(library, former_kind, renamed):
    _, task = library
    row = episode(task)
    old = item(task, "课程/S01/基础/notes.pdf", "课程/notes.pdf")
    if former_kind == "attachment":
        sidecar = dict(old, dest="课程/Season 01/S01E01(notes).pdf")
        assert not publish(library, [], "old", [dict(row, attachments=[sidecar])])["errors"]
    else:
        assert not publish(library, [old], "old")["errors"]
    root = Path(task["source"])
    new = dict(old, rel="课程/通用资料/notes.pdf", dest="课程/通用资料/notes.pdf", season=None)
    src = root / new["rel"]
    src.parent.mkdir()
    os.link(root / old["rel"], src)
    if renamed:
        (root / old["rel"]).unlink()
    result = publish(library, [new], "new")
    assert result["standalone_written"] == int(not renamed) and result["standalone_failed"] == int(renamed)
    if renamed:
        assert old["rel"] in result["errors"][0]
    assert (Path(task["target"]) / new["dest"]).exists() is (not renamed)


def test_recover_interrupted_install_and_retry_without_touching_previous_docs(library):
    import multiprocessing

    db, task = library
    one = item(task)
    two = item(task, "课程/文档/more.txt", "课程/文档/more.txt", None)
    assert not publish(library, [one], "complete")["errors"]
    original = writer._move

    def stop_after_install():
        def crash(*args):
            original(*args)
            if args[-1] == Path(two["dest"]).name:
                os._exit(41)
        writer._move = crash
        publish(library, [two], "interrupted")

    proc = multiprocessing.get_context("fork").Process(target=stop_after_install)
    proc.start()
    proc.join(timeout=10)
    assert proc.exitcode == 41
    assert (Path(task["target"]) / two["dest"]).exists()
    assert not writer.previous(db, task)
    assert not (Path(task["target"]) / two["dest"]).exists()
    assert [r["rel"] for r in writer.previous_standalone(db, task)] == [one["rel"]]
    assert not publish(library, [one, two], "retry")["errors"]
    assert writer.rollback(db, task, "retry")["removed"] == 1


def test_cancel_after_staging_and_cross_device_copy_fallback(library, monkeypatch):
    import errno

    db, task = library
    task["transfer"] = "link_copy"
    one = item(task)
    original = writer.os.link
    copied = False

    def no_source_link(name, *args, **kwargs):
        nonlocal copied
        if name == Path(one["rel"]).name:
            copied = True
            raise OSError(errno.EXDEV, "source link unsupported")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(writer.os, "link", no_source_link)
    assert not publish(library, [one], "cancelled", cancelled=lambda: copied)["standalone_written"]
    assert copied and not writer.previous_standalone(db, task)
    assert not (Path(task["target"]) / one["dest"]).exists()
    assert publish(library, [one], "retry")["standalone_written"] == 1
    assert not (Path(task["source"]) / one["rel"]).samefile(Path(task["target"]) / one["dest"])


def test_progress_counts_reviewed_docs_alongside_video(library):
    db, task = library
    row = episode(task)
    doc = item(task)
    events = []
    result = writer.publish(db, task, [row], "progress", lambda *args: events.append(args), None,
                            standalone_files=[doc, dict(doc, dest="other/invalid.pdf")])
    assert result["written"] == result["standalone_written"] == result["standalone_failed"] == 1
    assert events == [(1, 3, row["rel"]), (2, 3, "独立资料 · " + doc["rel"]), (3, 3, "独立资料 · " + doc["rel"])]


def test_postcommit_cleanup_error_reports_durable_record_and_stops(library, monkeypatch):
    db, task = library
    doc = item(task)
    second = item(task, "课程/资料/other.pdf", "课程/资料/other.pdf", None)
    original = writer._discard_work

    def fail_cleanup(store, work):
        raise OSError("injected cleanup error")

    monkeypatch.setattr(writer, "_discard_work", fail_cleanup)
    res = publish(library, [doc, second])
    assert res.get("recovery_failed") and res["standalone_written"] == 1
    assert res["standalone_failed"] == 0 and any("恢复" in reason for reason in res["errors"])
    assert (Path(task["target"]) / doc["dest"]).exists() and not (Path(task["target"]) / second["dest"]).exists()
    monkeypatch.setattr(writer, "_discard_work", original)
    assert not writer.previous(db, task)
    assert publish(library, [doc, second], "retry")["standalone_existing"] == 1


def test_missing_season_video_and_future_overlapping_media_directory_are_blocked(library):
    db, task = library
    doc = item(task, dest="课程/Season 01/资料/手册.pdf", season=1)
    row = episode(task)
    src = Path(task["source"]) / row["rel"]
    src.write_bytes(b"stale video")
    result = publish(library, [doc], "no-season", [row])
    assert result["failed"] == result["standalone_failed"] == 1 and not writer.previous_standalone(db, task)
    parallel = item(task, "课程/Season 01/paper.pdf", "课程/Season 01/paper.pdf", None)
    assert publish(library, [parallel], "parallel")["standalone_written"] == 1
    row = episode(task)
    result = publish(library, [], "future", [row])
    assert result["failed"] == 1 and not writer.previous(db, task)
    assert any("独立资料" in reason for reason in result["errors"])


@pytest.mark.parametrize("old_kind", ["same_batch", "prior_doc", "prior_video"])
def test_distinct_show_names_cannot_share_one_cleaned_library_name(library, old_kind):
    db, task = library
    first = dict(item(task, "Math:1/one/a.pdf", "Math 1/one/a.pdf"), show="Math:1")
    second = dict(item(task, "Math?1/two/b.pdf", "Math 1/two/b.pdf"), show="Math?1")
    if old_kind == "same_batch":
        result = publish(library, [first, second])
        assert result["standalone_failed"] == 2 and not writer.previous_standalone(db, task)
    else:
        if old_kind == "prior_doc":
            assert publish(library, [first], "first")["standalone_written"] == 1
        else:
            row = dict(episode(task), show="Math:1", dest="Math 1/Season 01/E1.mp4")
            assert publish(library, [], "first", [row])["written"] == 1
        result = publish(library, [second])
        assert result["standalone_failed"] == 1 and not (Path(task["target"]) / second["dest"]).exists()


@pytest.mark.parametrize("renamed", [False, True])
def test_episode_sidecar_with_independent_material_identity_requires_both_source_names(library, renamed):
    _, task = library
    doc = item(task)
    assert publish(library, [doc], "independent")["standalone_written"] == 1
    row = episode(task)
    source = Path(task["source"])
    side = dict(doc, rel="课程/S01/基础/notes.pdf", dest="课程/Season 01/S01E01(notes).pdf")
    os.link(source / doc["rel"], source / side["rel"])
    if renamed:
        (source / doc["rel"]).unlink()
    result = publish(library, [], "episode", [dict(row, attachments=[side])])
    assert result["written"] == 1 and result["attachments_written"] == int(not renamed)
    assert result["attachments_failed"] == int(renamed)
    if renamed:
        assert doc["rel"] in result["errors"][0]


@pytest.mark.parametrize("healthy_member", [False, True])
def test_season_requires_at_least_one_live_registered_media_identity(library, healthy_member):
    _, task = library
    row = episode(task)
    second = dict(row, episode=2, rel="课程/S01/基础/02.mp4", dest="课程/Season 01/S01E02.mp4")
    src = Path(task["source"]) / second["rel"]
    src.write_bytes(b"second")
    second.update(writer._signature(src.stat()))
    assert not publish(library, [], "videos", [row, second] if healthy_member else [row])["errors"]
    target = Path(task["target"]) / row["dest"]
    target.unlink()
    target.write_bytes(b"manual")
    doc = item(task, dest="课程/Season 01/资料/手册.pdf", season=1)
    res = publish(library, [doc], "later")
    assert res["standalone_written"] == int(healthy_member) and res["standalone_failed"] == int(not healthy_member)
    assert target.read_bytes() == b"manual"


def test_cleaned_show_folder_cannot_publish_into_existing_nas_system_directory(library):
    db, task = library
    dest = "@eaDir/讲义/笔记.pdf"
    doc = dict(item(task, "@eaDir /讲义/笔记.pdf", dest), show="@eaDir ")
    system = Path(task["target"]) / "@eaDir"
    system.mkdir()
    res = publish(library, [doc])
    assert res["standalone_failed"] == 1 and res["standalone_written"] == 0
    assert doc["rel"] in res["errors"][0] and not list(system.iterdir())
    assert not writer.previous_standalone(db, task)
