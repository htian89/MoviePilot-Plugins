import errno
import os
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import naming, writer


def signature(path):
    st = path.stat()
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


@pytest.fixture
def library(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "library"
    source.mkdir()
    target.mkdir()
    return writer, tmp_path / "state.db", dict(id="test", source=str(source), target=str(target), transfer="link")


def episode(task, name, number):
    path = Path(task["source"]) / f"Course/{name}.mp4"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(name.encode())
    return dict(rel=f"Course/{name}.mp4", dest=f"Course/Season 01/S01E{number:02} - {name}.mp4",
                show="Course", season=1, episode=number, title=name, status="ready", action="link",
                **signature(path))


def material(task, row, name="练习.v2.PDF"):
    path = Path(task["source"]) / "Course" / name
    if not path.exists():
        path.write_bytes(b"material")
    dest = Path(row["dest"])
    return dict(rel=f"Course/{name}", dest=str(dest.with_name(f"{dest.stem}({path.stem}){path.suffix}")),
                **signature(path))


def publish(library, rows, run):
    writer, db, task = library
    return writer.publish(db, task, rows, run, None, None)


@pytest.mark.parametrize("mode,linked", [("link", True), ("copy", False), ("link_copy", True)])
def test_attach_to_existing_episode_with_task_transfer_and_undo(library, mode, linked):
    writer, db, task = library
    row = episode(task, "first", 1)
    publish(library, [row], "video-only")
    task["transfer"] = mode
    doc = material(task, row)
    row.update(status="existing", attachments=[doc])
    result = publish(library, [row], "materials")
    assert result["existing"] == result["attachments_written"] == 1, result
    src, dest = Path(task["source"]) / doc["rel"], Path(task["target"]) / doc["dest"]
    assert dest.read_bytes() == src.read_bytes()
    assert src.samefile(dest) is linked
    saved, = writer.previous(db, task)[0]["attachments"]
    assert saved["rel"] == doc["rel"] and saved["dest"] == doc["dest"]
    assert saved["target_identity"] == signature(dest)
    assert all(saved[key] == value for key, value in signature(src).items())
    result = publish(library, [row], "retry")
    assert result["attachments_existing"] == 1 and result["attachments_written"] == 0
    assert writer.rollback(db, task, "materials")["removed"] == 1
    assert not dest.exists() and src.exists()
    assert (Path(task["target"]) / row["dest"]).is_file()


def test_attachment_link_failure_is_reported_and_link_copy_falls_back(library, monkeypatch):
    writer, _, task = library
    row = episode(task, "first", 1)
    doc = material(task, row)
    row["attachments"] = [doc]
    real_link = os.link

    def link(name, *args, **kwargs):
        if name == Path(doc["rel"]).name:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_link(name, *args, **kwargs)

    monkeypatch.setattr(writer.os, "link", link)
    result = publish(library, [row], "link")
    assert (result["written"], result["failed"], result["attachments_failed"]) == (1, 0, 1), result
    assert doc["rel"] in result["errors"][0]
    task["transfer"] = "link_copy"
    assert publish(library, [row], "retry")["attachments_written"] == 1
    assert not (Path(task["target"]) / doc["dest"]).samefile(Path(task["source"]) / doc["rel"])


def test_manual_target_and_stale_source_do_not_block_other_files(library):
    _, _, task = library
    row, other = episode(task, "first", 1), episode(task, "second", 2)
    occupied, stale, good = [material(task, row, name) for name in ("手册.txt", "试题.pdf", "图表.png")]
    row["attachments"] = [occupied, stale, good]
    manual = Path(task["target"]) / occupied["dest"]
    manual.parent.mkdir(parents=True)
    manual.write_bytes(b"manual")
    (Path(task["source"]) / stale["rel"]).write_bytes(b"stale contents")
    result = publish(library, [row, other], "add")
    assert (result["written"], result["failed"], result["attachments_failed"], result["attachments_written"]) == (2, 0, 2, 1)
    assert all(any(doc["rel"] in err for err in result["errors"]) for doc in (occupied, stale))
    assert manual.read_bytes() == b"manual"
    assert not (Path(task["target"]) / stale["dest"]).exists()


def test_reorder_rebinds_to_new_first_episode_and_undo_restores_ownership(library):
    writer, db, task = library
    a, b = episode(task, "first", 1), episode(task, "second", 2)
    old = material(task, a)
    a["attachments"] = [old]
    publish(library, [a, b], "initial")
    new_a = dict(a, episode=2, previous_dest=a["dest"], dest="Course/Season 01/S01E02 - first.mp4", attachments=[])
    new_b = dict(b, episode=1, previous_dest=b["dest"], dest="Course/Season 01/S01E01 - second.mp4")
    new = material(task, new_b)
    new_b["attachments"] = [new]
    result = publish(library, [new_a, new_b], "swap")
    assert result["written"] == 2 and result["attachments_written"] == 1 and not result["errors"], result
    target = Path(task["target"])
    assert not (target / old["dest"]).exists()
    assert (target / new["dest"]).read_bytes() == b"material"
    ownership = [(row["rel"], doc["dest"]) for row in writer.previous(db, task) for doc in row.get("attachments", [])]
    assert ownership == [(b["rel"], new["dest"])]
    assert not writer.rollback(db, task, "swap")["errors"]
    assert (target / old["dest"]).read_bytes() == b"material"
    assert not (target / new["dest"]).exists()
    owners = [row["rel"] for row in writer.previous(db, task) if row.get("attachments")]
    assert owners == [a["rel"]]


def test_reorder_preserves_manually_replaced_attachment_and_moves_video(library):
    _, _, task = library
    row = episode(task, "first", 1)
    old = material(task, row)
    row["attachments"] = [old]
    publish(library, [row], "initial")
    dest = Path(task["target"]) / old["dest"]
    dest.unlink()
    dest.write_bytes(b"manual")
    moved = dict(row, episode=2, dest="Course/Season 01/reordered.mp4", previous_dest=row["dest"])
    moved["attachments"] = [material(task, moved)]
    result = publish(library, [moved], "move")
    assert result["failed"] == 0 and result["written"] == result["attachments_failed"] == 1, result
    assert dest.read_bytes() == b"manual"
    assert not (Path(task["target"]) / moved["attachments"][0]["dest"]).exists()


def test_attachment_refresh_cannot_replace_target_changed_during_checks(library, monkeypatch):
    writer, _, task = library
    task["transfer"] = "copy"
    row = episode(task, "first", 1)
    doc = material(task, row)
    row["attachments"] = [doc]
    assert publish(library, [row], "initial")["attachments_written"] == 1
    (Path(task["source"]) / doc["rel"]).write_bytes(b"reviewed new version")
    row["attachments"] = [material(task, row)]
    dest = Path(task["target"]) / doc["dest"]
    real_signature = writer._signature_at
    raced = False

    def change_after_check(root, name):
        nonlocal raced
        sig = real_signature(root, name)
        if str(name) == doc["dest"] and not raced:
            dest.unlink()
            dest.write_bytes(b"manual edit")
            raced = True
        return sig

    monkeypatch.setattr(writer, "_signature_at", change_after_check)
    result = publish(library, [row], "refresh")
    assert raced
    assert result["attachments_failed"] == 1, result
    assert dest.read_bytes() == b"manual edit"


def test_copy_refresh_remains_reversible_and_preserves_source(library):
    writer, db, task = library
    task["transfer"] = "copy"
    row = episode(task, "first", 1)
    doc = material(task, row)
    row["attachments"] = [doc]
    publish(library, [row], "initial")
    src = Path(task["source"]) / doc["rel"]
    dest = Path(task["target"]) / doc["dest"]
    src.write_bytes(b"updated")
    row["attachments"] = [material(task, row)]
    assert publish(library, [row], "refresh")["attachments_written"] == 1
    assert dest.read_bytes() == b"updated"
    assert writer.rollback(db, task, "refresh")["restored"] == 1
    assert dest.read_bytes() == b"material" and src.read_bytes() == b"updated"


def test_undo_rebind_preserves_post_run_manual_file_without_restoring_a_duplicate(library):
    writer, db, task = library
    row = episode(task, "first", 1)
    old = material(task, row)
    row["attachments"] = [old]
    publish(library, [row], "initial")
    renamed = dict(row, dest="Course/Season 01/renamed.mp4", previous_dest=row["dest"])
    new = material(task, renamed)
    renamed["attachments"] = [new]
    assert publish(library, [renamed], "rename")["attachments_written"] == 1
    target = Path(task["target"])
    current = target / new["dest"]
    current.unlink()
    current.write_bytes(b"external")
    result = writer.rollback(db, task, "rename")
    assert result["failed"] and any(new["dest"] in error for error in result["errors"])
    assert current.read_bytes() == b"external"
    assert not (target / old["dest"]).exists()


def test_attachment_rejects_escaped_or_unrelated_paths_and_a_late_alias(library):
    _, _, task = library
    row = episode(task, "first", 1)
    valid = material(task, row, "notes.pdf")
    alias = Path(task["target"]) / valid["dest"].upper().replace("COURSE/SEASON", "Course/Season")
    alias.parent.mkdir(parents=True)
    alias.write_bytes(b"user")
    misplaced = dict(valid, dest="Other/Season 01/output.pdf")
    nonsibling = dict(valid, rel="Elsewhere/notes.pdf")
    symlink = material(task, row, "notes-link.pdf")
    src = Path(task["source"]) / symlink["rel"]
    src.unlink()
    src.symlink_to(Path(task["source"]) / valid["rel"])
    row["attachments"] = [valid, misplaced, nonsibling, symlink]
    result = publish(library, [row], "invalid")
    assert result["written"] == 1 and result["attachments_failed"] == 4, result
    assert alias.read_bytes() == b"user"
    assert not (Path(task["target"]) / valid["dest"]).exists()


def test_undo_earlier_video_run_defers_until_later_materials_are_undone(library):
    writer, db, task = library
    row = episode(task, "first", 1)
    publish(library, [row], "video")
    doc = material(task, row)
    row["attachments"] = [doc]
    publish(library, [row], "materials")
    target = Path(task["target"])
    before = {p: p.stat().st_ino for p in target.rglob("*") if p.is_file()}
    blocked = writer.rollback(db, task, "video")
    assert blocked["failed"] == 1 and any(doc["rel"] in error and "materials" in error for error in blocked["errors"])
    assert {p: p.stat().st_ino for p in target.rglob("*") if p.is_file()} == before
    assert writer.previous(db, task)[0]["attachments"][0]["rel"] == doc["rel"]
    assert not writer.rollback(db, task, "materials")["errors"]
    assert not writer.rollback(db, task, "video")["errors"]
    assert not (target / row["dest"]).exists()


def test_undo_failed_rebind_keeps_matching_episode_mapping(library):
    writer, db, task = library
    row = episode(task, "first", 1)
    old = material(task, row)
    row["attachments"] = [old]
    publish(library, [row], "initial")
    renamed = dict(row, dest="Course/Season 01/renamed.mp4", previous_dest=row["dest"])
    new = material(task, renamed)
    renamed["attachments"] = [new]
    assert publish(library, [renamed], "rename")["attachments_written"] == 1
    # A user has reclaimed the former material target. The document and its current episode stay together.
    (Path(task["target"]) / old["dest"]).write_bytes(b"new user file")
    assert writer.rollback(db, task, "rename")["failed"] > 0
    pin, = writer.previous(db, task)
    assert pin["dest"] == renamed["dest"] and pin["attachments"][0]["dest"] == new["dest"]


def test_shortened_material_keeps_full_episode_stem_source_path_and_signature(library):
    writer, db, task = library
    row = episode(task, "first", 1)
    row["dest"] = "Course/Season 01/S01E01 - " + "基础" * 27 + ".mp4"
    doc = material(task, row, "附录" * 28 + ".pdf")
    doc["dest"], reason = naming.attachment_destination(row["dest"], doc["rel"])
    assert not reason
    assert Path(doc["dest"]).name.startswith(Path(row["dest"]).stem + "(")
    assert len(os.fsencode(Path(doc["dest"]).name)) <= 255 and "~" in Path(doc["dest"]).name
    row["attachments"] = [doc]
    result = publish(library, [row], "long")
    assert result["attachments_written"] == 1 and not result["errors"], result
    saved, = writer.previous(db, task)[0]["attachments"]
    assert saved == dict(doc, target_identity=signature(Path(task["target"]) / doc["dest"]))
    assert publish(library, [row], "retry")["attachments_existing"] == 1


def test_undo_initial_run_releases_changed_material_without_touching_user_file(library):
    writer, db, task = library
    row = episode(task, "first", 1)
    doc = material(task, row)
    row["attachments"] = [doc]
    publish(library, [row], "initial")
    target = Path(task["target"])
    dest = target / doc["dest"]
    dest.unlink()
    dest.write_bytes(b"manual replacement")
    result = writer.rollback(db, task, "initial")
    assert not result["errors"] and result["skipped"] >= 1, result
    assert dest.read_bytes() == b"manual replacement" and not (target / row["dest"]).exists()
    assert writer.previous(db, task) == []


def test_failed_cross_show_attachment_undo_recounts_actual_episode(library):
    import xml.etree.ElementTree as ET

    writer, db, task = library
    row = episode(task, "first", 1)
    old = material(task, row)
    row["attachments"] = [old]
    publish(library, [row], "initial")
    new = dict(row, show="Other", dest=row["dest"].replace("Course/", "Other/"), previous_dest=row["dest"])
    new["attachments"] = [material(task, new)]
    publish(library, [new], "move")
    target = Path(task["target"])
    (target / old["dest"]).write_bytes(b"manual")
    result = writer.rollback(db, task, "move")
    assert result["failed"] > 0
    assert ET.parse(target / "Other/tvshow.nfo").findtext("episode") == "1"
    assert ET.parse(target / "Course/tvshow.nfo").findtext("episode") == "0"


def test_undo_shadowed_material_creation_can_be_retried_after_restoring_newer_revision(library):
    writer, db, task = library
    task["transfer"] = "copy"
    row = episode(task, "first", 1)
    publish(library, [row], "episode")
    original = material(task, row)
    row["attachments"] = [original]
    publish(library, [row], "attach")
    src = Path(task["source"]) / original["rel"]
    src.write_bytes(b"revised")
    row["attachments"] = [material(task, row)]
    publish(library, [row], "refresh")
    result = writer.rollback(db, task, "attach")
    assert result["failed"] and any("refresh" in msg for msg in result["errors"])
    dest = Path(task["target"]) / original["dest"]
    assert dest.read_bytes() == b"revised"
    assert not writer.rollback(db, task, "refresh")["errors"]
    assert dest.read_bytes() == b"material"
    assert not writer.rollback(db, task, "attach")["errors"]
    assert not dest.exists() and writer.previous(db, task)[0]["attachments"] == []


@pytest.mark.parametrize("separate", [False, True])
def test_original_anchor_retained_until_rebind_is_undone(library, separate):
    writer, db, task = library
    old = episode(task, "second", 2)
    if separate:
        publish(library, [old], "first-run")
    doc = material(task, old)
    old["attachments"] = [doc]
    publish(library, [old], "docs" if separate else "first-run")
    new = episode(task, "first", 1)
    new["attachments"] = [material(task, new)]
    publish(library, [new], "new-anchor")
    blocked = writer.rollback(db, task, "first-run")
    assert blocked["failed"] and any("new-anchor" in msg for msg in blocked["errors"])
    target = Path(task["target"])
    assert (target / old["dest"]).exists() and (target / new["attachments"][0]["dest"]).exists()
    assert not writer.rollback(db, task, "new-anchor")["errors"]
    pin, = writer.previous(db, task)
    assert pin["rel"] == old["rel"] and pin["attachments"][0]["dest"] == doc["dest"]
    if separate:
        assert not writer.rollback(db, task, "docs")["errors"]
    assert not writer.rollback(db, task, "first-run")["errors"]
    assert writer.previous(db, task) == [] and not (target / doc["dest"]).exists()


def test_renamed_course_reconciles_material_source_and_undo(library):
    from app.plugins.localseriesorganizer import planner

    writer, db, task = library
    episode(task, "EP01-first", 1)
    src = Path(task["source"])
    (src / "Course/notes.pdf").write_bytes(b"notes")
    initial = planner.plan(task, [])
    row, = initial["rows"]
    item, = row["attachments"]
    assert publish(library, [row], "first-run")["attachments_written"] == 1
    target = Path(task["target"]) / item["dest"]
    original_sig = signature(target)
    (src / "Course").rename(src / "Renamed")
    plan = planner.plan(task, writer.previous(db, task))
    assert not plan["unassigned_attachments"], plan
    moved, = plan["rows"]
    renamed, = moved["attachments"]
    assert renamed["previous_rel"] == item["rel"]
    result = publish(library, [moved], "rename")
    assert not result["errors"], result
    pin, = writer.previous(db, task)
    saved, = pin["attachments"]
    assert saved["rel"] == "Renamed/notes.pdf" and pin["rel"] == moved["rel"]
    assert target.exists() and signature(target) == original_sig
    retry = planner.plan(task, [pin])
    assert publish(library, retry["rows"], "retry")["attachments_existing"] == 1
    assert not writer.rollback(db, task, "rename")["errors"]
    restored, = writer.previous(db, task)
    assert restored["rel"] == row["rel"] and restored["attachments"][0]["rel"] == item["rel"]
    assert signature(target) == original_sig


@pytest.mark.parametrize("missing_sources", [False, True])
def test_writer_blocks_swapping_managed_material_prefixes_and_runs_independent_moves(library, missing_sources):
    writer, db, task = library
    source, target = Path(task["source"]), Path(task["target"])
    a, b, c = [episode(task, name, index) for index, name in enumerate(("A", "B", "C"), 1)]
    for row in (a, b):
        directory = source / row["title"]
        directory.mkdir()
        path = source / row["rel"]
        new_path = path.rename(directory / path.name)
        row["rel"] = new_path.relative_to(source).as_posix()
        notes = directory / "notes.pdf"
        notes.write_bytes(row["title"].encode())
        dest, _ = naming.attachment_destination(row["dest"], notes.name)
        row["attachments"] = [dict(rel=notes.relative_to(source).as_posix(), dest=dest, **signature(notes))]
    assert publish(library, [a, b, c], "initial")["attachments_written"] == 2
    if missing_sources:
        for row in (a, b):
            (source / row["attachments"][0]["rel"]).unlink()
    moved = [dict(a, previous_dest=a["dest"], episode=2, dest=b["dest"], attachments=[]),
             dict(b, previous_dest=b["dest"], episode=1, dest=a["dest"], attachments=[]),
             dict(c, previous_dest=c["dest"], episode=4, dest="Course/Season 01/S01E04 - C.mp4")]
    result = publish(library, moved, "swapped")
    assert result["failed"] == 2 and result["written"] == 1, result
    assert any("notes.pdf" in err for err in result["errors"])
    for row in (a, b):
        assert (target / row["dest"]).read_bytes() == row["title"].encode()
        assert (target / row["attachments"][0]["dest"]).read_bytes() == row["title"].encode()
    assert (target / moved[2]["dest"]).exists()
    assert {r["rel"]: r["episode"] for r in writer.previous(db, task)} == {a["rel"]: 1, b["rel"]: 2, c["rel"]: 4}


def test_undo_attachment_refresh_on_target_without_hardlinks_retains_older_undo(library, monkeypatch):
    writer, db, task = library
    task["transfer"] = "copy"
    row = episode(task, "first", 1)
    publish(library, [row], "episode")
    doc = material(task, row)
    row["attachments"] = [doc]
    publish(library, [row], "initial-doc")
    (Path(task["source"]) / doc["rel"]).write_bytes(b"revision")
    row["attachments"] = [material(task, row)]
    publish(library, [row], "revision")

    def unsupported_link(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "hardlinks unavailable")

    monkeypatch.setattr(writer.os, "link", unsupported_link)
    assert writer.rollback(db, task, "initial-doc")["failed"]
    assert not writer.rollback(db, task, "revision")["errors"]
    dest = Path(task["target"]) / doc["dest"]
    assert dest.read_bytes() == b"material"
    result = writer.rollback(db, task, "initial-doc")
    assert not result["errors"] and result["removed"] == 1, result
    assert not dest.exists()


@pytest.mark.parametrize("duplicate", ["notes.pdf", "EP01-first.mp4"])
def test_course_rename_rechecks_source_identity_uniqueness_after_preview(library, duplicate):
    from app.plugins.localseriesorganizer import planner

    writer, db, task = library
    episode(task, "EP01-first", 1)
    source = Path(task["source"])
    (source / "Course/notes.pdf").write_bytes(b"notes")
    row, = planner.plan(task, [])["rows"]
    assert publish(library, [row], "original")["attachments_written"] == 1
    (source / "Course").rename(source / "Renamed")
    preview = planner.plan(task, writer.previous(db, task))
    assert preview["rows"][0]["attachments"][0]["previous_rel"] == "Course/notes.pdf"
    other = source / "Other"
    other.mkdir()
    os.link(source / "Renamed" / duplicate, other / duplicate)
    result = publish(library, preview["rows"], "rename")
    assert result["attachments_failed"] == 1 and result["attachments_written"] == 0, result
    assert any("唯一" in reason for reason in result["errors"])
    pin, = writer.previous(db, task)
    assert pin["attachments"][0]["rel"] == "Course/notes.pdf"
