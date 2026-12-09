"""重复视频只登记来源关系，目标文件始终由实际发布的分集持有。"""
import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import writer


@pytest.fixture
def library(tmp_path):
    source, target = tmp_path / "input", tmp_path / "media"
    source.mkdir()
    target.mkdir()
    return tmp_path / "ledger.sqlite", dict(id="show", source=str(source), target=str(target), transfer="copy")


def video(task, name, number, content=b"video data"):
    """冻结一个可发布的视频条目。"""
    rel = "课/第一季/" + name + ".mp4"
    src = Path(task["source"]) / rel
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(content)
    return dict(rel=rel, dest=f"课/Season 01/S01E{number:02}.mp4", show="课", season=1, episode=number,
                title=name, status="ready", action="copy", **writer._signature(src.stat()))


def duplicate(task, row, *, name="副本", content=b"video data"):
    """副本预览引用主片原身份和最终季集位置。"""
    alias = video(task, name, 9, content)
    return dict(alias, status="duplicate", dest=row["dest"], episode=row["episode"], duplicate_of=row["rel"],
                duplicate_identity={k: row[k] for k in writer._SIG},
                sha256=hashlib.sha256(content).hexdigest(), duplicate_registered=False)


def publish(library, rows, run, progress=None, cancelled=None):
    return writer.publish(*library, rows, run, progress, cancelled)


def test_duplicate_is_only_journaled_after_canonical_and_progress_is_separate(library, monkeypatch):
    db, task = library
    main = video(task, "正片", 1)
    alias = duplicate(task, main)
    assert writer.previous_duplicates(db, task) == [] and not db.exists()
    events = []
    res = publish(library, [alias, main], "initial", lambda *event: events.append(event))
    assert res["written"] == res["duplicates_recorded"] == 1 and not res["errors"]
    assert res["existing"] == res["failed"] == res["skipped"] == 0
    assert [(n, total) for n, total, _ in events] == [(1, 2), (2, 2)]
    assert [p.name for p in Path(task["target"]).rglob("*.mp4")] == ["S01E01.mp4"]
    record, = writer.previous_duplicates(db, task)
    pin, = writer.previous(db, task)
    assert record["source_root"] == task["source"] and record["sha256"] == alias["sha256"]
    assert record["rel"] == alias["rel"] and record["canonical_rel"] == main["rel"]
    assert record["source_sig"] == {k: alias[k] for k in writer._SIG}
    assert record["canonical_sig"] == alias["duplicate_identity"]
    assert record["canonical_target_sig"] == pin["target_identity"] and record["canonical_uid"] == pin["canonical_uid"]
    assert record["canonical_dest"] == main["dest"] and record["run"] == "initial"
    assert not writer.previous_duplicates(db, dict(task, id="other"))
    from app.plugins.localseriesorganizer import duplicates
    monkeypatch.setattr(duplicates, "sha256_source", lambda *_: pytest.fail("未变化的已登记关系不必重读视频"))
    res = publish(library, [dict(alias, duplicate_registered=True)], "again")
    assert res["duplicates_existing"] == 1 and not res["errors"]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM series_changes WHERE run='again'").fetchone()[0] == 0
    assert not writer.rollback(db, task, "initial")["errors"]
    assert not writer.previous_duplicates(db, task) and not writer.previous(db, task)
    assert all((Path(task["source"]) / r["rel"]).is_file() for r in (main, alias))


@pytest.mark.parametrize("fault", ["unpublished", "hash", "different-bytes", "source", "canonical-source",
                                   "canonical-target", "symlink", "pin-is-alias", "wrong-episode"])
def test_unverified_duplicate_never_changes_the_ledger_or_an_existing_video(library, fault):
    db, task = library
    main = video(task, "保留", 1)
    alias = duplicate(task, main, content=b"DIFFERENCE" if fault == "different-bytes" else b"video data")
    if fault != "unpublished":
        assert not publish(library, [main], "canonical")["errors"]
    source, dest = Path(task["source"]), Path(task["target"]) / main["dest"]
    if fault == "hash":
        alias["sha256"] = "0" * 64
    if fault == "source":
        (source / alias["rel"]).write_bytes(b"changed")
    if fault == "canonical-source":
        (source / main["rel"]).write_bytes(b"changed")
    if fault == "canonical-target":
        dest.unlink()
        dest.write_bytes(b"manual")
    if fault == "symlink":
        (source / alias["rel"]).unlink()
        (source / alias["rel"]).symlink_to(source / main["rel"])
    if fault == "pin-is-alias":
        ordinary = dict(alias, dest="课/Season 01/S01E02.mp4", episode=2, status="ready")
        assert not publish(library, [ordinary], "second-video")["errors"]
    if fault == "wrong-episode":
        alias["episode"] += 1
    res = publish(library, [alias], "unverified")
    assert res["duplicates_failed"] == 1 and res["failed"] == res["duplicates_recorded"] == 0
    assert alias["rel"] in res["errors"][0] and not writer.previous_duplicates(db, task)
    if fault == "canonical-target":
        assert dest.read_bytes() == b"manual"
    if fault == "pin-is-alias":
        assert len(writer.previous(db, task)) == 2 and (Path(task["target"]) / ordinary["dest"]).is_file()


def test_changed_former_duplicate_publishes_and_undo_preserves_later_history(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert not publish(library, [main], "video")["errors"]
    assert not publish(library, [alias], "register")["errors"]
    original, = writer.previous_duplicates(db, task)
    fresh = video(task, "副本", 2, b"actually different")
    assert publish(library, [fresh], "normal")["written"] == 1
    assert not writer.previous_duplicates(db, task)
    assert writer.rollback(db, task, "register")["failed"] > 0
    assert not writer.rollback(db, task, "normal")["errors"]
    assert writer.previous_duplicates(db, task) == [original]
    assert not writer.rollback(db, task, "register")["errors"]
    assert not writer.previous_duplicates(db, task)
    assert (Path(task["source"]) / fresh["rel"]).read_bytes() == b"actually different"


def test_stable_uid_survives_media_move_and_removed_or_replaced_canonical_cannot_authorize(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert not publish(library, [main, alias], "initial")["errors"]
    moved = dict(main, dest="课/Season 01/S01E03.mp4", episode=3, previous_dest=main["dest"])
    assert not publish(library, [moved], "reorder")["errors"]
    row = dict(alias, dest=moved["dest"], episode=3, duplicate_registered=True)
    assert publish(library, [row], "checked")["duplicates_existing"] == 1
    (Path(task["target"]) / moved["dest"]).unlink()
    assert publish(library, [row], "missing")["duplicates_failed"] == 1
    assert not publish(library, [moved | {"previous_dest": moved["dest"]}], "restore")["errors"]
    assert publish(library, [row], "confirm")["duplicates_recorded"] == 1


def test_rollback_independent_alias_batch_does_not_delete_any_file(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert not publish(library, [main], "video")["errors"]
    assert publish(library, [alias], "metadata")["duplicates_recorded"] == 1
    dest = Path(task["target"]) / main["dest"]
    assert writer.rollback(db, task, "metadata")["removed"] == 0
    assert dest.read_bytes() == b"video data" and not writer.previous_duplicates(db, task)
    assert not writer.rollback(db, task, "video")["errors"] and not dest.exists()


def test_old_registration_can_survive_missing_canonical_source_but_no_new_registration(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    other = duplicate(task, main, name="另一副本")
    assert publish(library, [main, alias], "seed")["duplicates_recorded"] == 1
    (Path(task["source"]) / main["rel"]).unlink()
    res = publish(library, [dict(alias, duplicate_registered=True), other], "checking")
    assert res["duplicates_existing"] == 1 and res["duplicates_failed"] == 1
    assert [r["rel"] for r in writer.previous_duplicates(db, task)] == [alias["rel"]]


def test_rolled_back_canonical_does_not_authorize_alias_and_neither_source_is_removed(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert not publish(library, [main], "video")["errors"]
    assert publish(library, [alias], "metadata")["duplicates_recorded"] == 1
    assert not writer.rollback(db, task, "video")["errors"]
    assert not writer.previous(db, task)
    assert publish(library, [dict(alias, duplicate_registered=True)], "stale")["duplicates_failed"] == 1
    assert not writer.rollback(db, task, "metadata")["errors"] and not writer.previous_duplicates(db, task)
    assert all((Path(task["source"]) / r["rel"]).exists() for r in (main, alias))


@pytest.mark.parametrize("fault", ["cancel", "source-race"])
def test_cancel_or_identity_race_between_hash_and_commit_leaves_no_registration(library, monkeypatch, fault):
    from app.plugins.localseriesorganizer import duplicates

    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert not publish(library, [main], "primary")["errors"]
    real_hash = duplicates.sha256_source
    stop = False

    def inject(root, name, signature, cancelled=None):
        nonlocal stop
        digest = real_hash(root, name, signature, cancelled)
        if str(name) == alias["rel"]:
            if fault == "cancel":
                stop = True
            else:
                path = Path(task["source"]) / alias["rel"]
                other = path.with_suffix(".tmp")
                other.write_bytes(path.read_bytes())
                other.replace(path)
        return digest

    monkeypatch.setattr(duplicates, "sha256_source", inject)
    result = publish(library, [alias], "candidate", cancelled=lambda: stop)
    assert result["duplicates_failed"] == int(fault == "source-race") and not result["duplicates_recorded"]
    assert not writer.previous_duplicates(db, task)
    assert (Path(task["target"]) / main["dest"]).read_bytes() == b"video data"


def test_active_registered_alias_cannot_be_published_as_an_unreviewed_second_video(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert publish(library, [main, alias], "seed")["duplicates_recorded"] == 1
    ordinary = dict(alias, dest="课/Season 01/S01E02.mp4", episode=2, status="ready")
    result = publish(library, [ordinary], "stale-preview")
    assert result["failed"] == 1 and not (Path(task["target"]) / ordinary["dest"]).exists()
    assert len(writer.previous_duplicates(db, task)) == 1


def test_promotion_undo_does_not_restore_alias_while_a_newer_video_pin_exists(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert not publish(library, [main, alias], "first")["errors"]
    fresh = video(task, "副本", 2, b"new distinct source")
    assert not publish(library, [fresh], "promoted")["errors"]
    moved = dict(fresh, episode=3, dest="课/Season 01/S01E03.mp4", previous_dest=fresh["dest"])
    assert not publish(library, [moved], "later")["errors"]
    blocked = writer.rollback(db, task, "promoted")
    assert blocked["failed"] and not writer.previous_duplicates(db, task)
    assert (Path(task["target"]) / moved["dest"]).read_bytes() == b"new distinct source"
    assert not writer.rollback(db, task, "later")["errors"]
    assert not writer.rollback(db, task, "promoted")["errors"]
    assert [item["rel"] for item in writer.previous_duplicates(db, task)] == [alias["rel"]]
    assert [item["rel"] for item in writer.previous(db, task)] == [main["rel"]]


@pytest.mark.parametrize("name", ["alias", "main"])
def test_same_size_same_mtime_content_change_forces_hash_check(library, name):
    import os

    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert publish(library, [main, alias], "seed")["duplicates_recorded"] == 1
    path = Path(task["source"]) / (alias if name == "alias" else main)["rel"]
    saved = path.stat()
    path.write_bytes(b"DIFFERENCE")
    os.utime(path, ns=(saved.st_atime_ns, saved.st_mtime_ns))
    result = publish(library, [dict(alias, duplicate_registered=True)], "again")
    assert result["duplicates_failed"] == 1 and not result["duplicates_existing"]
    assert len(writer.previous_duplicates(db, task)) == 1
    if name == "alias":
        changed = dict(alias, dest="课/Season 01/S01E02.mp4", episode=2, status="ready")
        assert publish(library, [changed], "promoted")["written"] == 1


def test_blocked_duplicate_with_valid_old_pin_never_registers(library):
    db, task = library
    main = video(task, "主片", 1)
    assert not publish(library, [main], "seed")["errors"]
    alias = dict(duplicate(task, main), duplicate_blocked=True, duplicate_canonical_status="conflict")
    result = publish(library, [alias], "blocked")
    assert not any(result[key] for key in ("duplicates_failed", "duplicates_recorded", "duplicates_existing"))
    assert not writer.previous_duplicates(db, task)


def test_untouched_alias_cannot_detach_after_canonical_moves_season(library):
    db, task = library
    main = video(task, "主片", 1)
    alias = duplicate(task, main)
    assert publish(library, [main, alias], "seed")["duplicates_recorded"] == 1
    moved = dict(main, season=2, dest="课/Season 02/S02E01.mp4", previous_dest=main["dest"])
    assert not publish(library, [moved], "move")["errors"]
    ordinary = dict(alias, dest="课/Season 01/S01E02.mp4", episode=2, status="ready")
    assert publish(library, [ordinary], "stale-preview")["failed"] == 1
    assert len(writer.previous_duplicates(db, task)) == 1
