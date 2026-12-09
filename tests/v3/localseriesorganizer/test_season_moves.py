import os
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from app.plugins.localseriesorganizer import writer


def video(task, season, episode=1):
    rel = f"课{season}-{episode}.mp4"
    src = Path(task["source"]) / rel
    src.write_text(rel)
    st = src.stat()
    return dict(rel=rel, dest=f"数学/Season {season:02}/S{season:02}E{episode:02}.mp4", show="数学",
                season=season, episode=episode, title=rel, season_name=f"单元{season}",
                action="link", status="ready", dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


def move(row, season):
    return dict(row, previous_rel=row["rel"], previous_dest=row["dest"], season=season,
                dest=f"数学/Season {season:02}/S{season:02}E{row['episode']:02}.mp4")


def publish(lib, rows, run="move", cancelled=None):
    writer_db, task, *_ = lib
    return writer.publish(writer_db, task, rows, run, None, cancelled)


@pytest.fixture
def lib(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    task = dict(id="course", source=str(src), target=str(tmp_path / "library"), transfer="link")
    db = tmp_path / "series.db"
    rows = [video(task, season) for season in range(1, 6)] + [video(task, 2, 2)]
    assert not writer.publish(db, task, rows, "initial", None, None)["errors"]
    root = tmp_path / "library/数学"
    for row in rows:
        src_file = tmp_path / "picture"
        src_file.write_text(row["rel"])
        thumb = Path(row["dest"]).with_name(Path(row["dest"]).stem + "-thumb.jpg")
        files = {str(thumb): src_file}
        if row["episode"] == 1:
            files[f"数学/season{row['season']:02}-poster.jpg"] = src_file
        assert not writer.install_art(db, task, row, "art", files)["errors"]
    return db, task, root, rows


def snapshot(root):
    return {str(p.relative_to(root)): (p.stat().st_ino, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def test_season_permutation_and_empty_destination_preserve_posters_and_undo(lib):
    db, task, root, rows = lib
    original = snapshot(root)
    mapping = {1: 2, 2: 3, 3: 1, 5: 6}
    moved = [move(row, mapping[row["season"]]) for row in rows if row["season"] in mapping]
    result = publish(lib, moved)
    assert not result["errors"], result
    for old, new in mapping.items():
        poster = root / f"season{new:02}-poster.jpg"
        assert (poster.stat().st_ino, poster.read_bytes()) == original[f"season{old:02}-poster.jpg"]
        nfo = ET.parse(root / f"Season {new:02}/season.nfo")
        assert (nfo.findtext("title"), nfo.findtext("seasonnumber")) == (f"单元{old}", str(new))
    assert not (root / "season05-poster.jpg").exists() and not (root / "Season 05/season.nfo").exists()
    assert (root / "season04-poster.jpg").stat().st_ino == original["season04-poster.jpg"][0]
    for row in moved:
        dest = Path(task["target"]) / row["dest"]
        assert dest.read_text() == row["rel"]
        assert dest.with_name(dest.stem + "-thumb.jpg").read_text() == row["rel"]
    repeat = [dict(row, previous_dest=row["dest"], status="existing") for row in moved]
    assert publish(lib, repeat, "retry")["existing"] == len(moved)
    assert not writer.rollback(db, task, "move")["errors"]
    assert snapshot(root) == original


@pytest.mark.parametrize("relative", ["season01-poster.jpg", "season06-poster.jpg", "Season 06/season.nfo", "Season 01/season.nfo"])
def test_manual_or_external_shared_file_rejects_entire_season_move(lib, relative):
    _, _, root, rows = lib
    path = root / relative
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_text("手工文件")
    before = snapshot(root)
    result = publish(lib, [move(rows[0], 6)])
    assert result["failed"] == 1 and any(relative in e for e in result["errors"]), result
    assert snapshot(root) == before


def test_partial_old_season_does_not_take_shared_art(lib):
    _, _, root, rows = lib
    before = snapshot(root)
    result = publish(lib, [move(rows[-1], 6)])
    assert not result["errors"]
    assert (root / "season02-poster.jpg").stat().st_ino == before["season02-poster.jpg"][0]
    assert not (root / "season06-poster.jpg").exists()


def test_source_without_a_poster_leaves_a_clean_destination(lib):
    db, task, root, rows = lib
    bare = video(task, 7)
    publish(lib, [bare], "bare")
    result = publish(lib, [move(bare, 1), move(rows[0], 7)])
    assert not result["errors"], result
    assert not (root / "season01-poster.jpg").exists()
    assert (root / "season07-poster.jpg").read_text() == rows[0]["rel"]
    assert not writer.rollback(db, task, "move")["errors"]
    assert (root / "season01-poster.jpg").read_text() == rows[0]["rel"]
    assert not (root / "season07-poster.jpg").exists()


def test_process_interruption_during_shared_file_install_recovers_entire_season(lib):
    db, task, root, rows = lib
    before = snapshot(root)
    moved = [move(rows[0], 6)]
    pid = os.fork()
    if not pid:
        real = writer._move
        def interrupt(src, name, dst, dest):
            real(src, name, dst, dest)
            if dest == "season06-poster.jpg":
                os._exit(74)
        writer._move = interrupt
        publish(lib, moved)
        os._exit(2)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 74
    assert len(writer.previous(db, task)) == len(rows)
    assert snapshot(root) == before
    assert publish(lib, moved)["written"] == 1


def test_cancellation_while_staging_season_poster_preserves_all_files(lib, monkeypatch):
    _, _, root, rows = lib
    before = snapshot(root)
    staged = []
    real = writer._stage_owned
    def stage(tx, path, *args):
        res = real(tx, path, *args)
        if path.name == "season01-poster.jpg":
            staged.append(path)
        return res
    monkeypatch.setattr(writer, "_stage_owned", stage)
    result = publish(lib, [move(rows[0], 6)], cancelled=lambda: bool(staged))
    assert (result["written"], result["skipped"]) == (0, 1)
    assert snapshot(root) == before


def test_undo_waits_for_newer_episode_using_renumbered_season(lib):
    db, task, root, rows = lib
    publish(lib, [move(rows[0], 6)])
    publish(lib, [video(task, 6, episode=2)], "later")
    blocked = writer.rollback(db, task, "move")
    assert blocked["failed"] and (root / "season06-poster.jpg").exists()
    assert not writer.rollback(db, task, "later")["errors"]
    assert not writer.rollback(db, task, "move")["errors"]
    assert (root / "season01-poster.jpg").read_text() == rows[0]["rel"]


def test_same_run_additions_and_newly_generated_season_art_undo_with_migration(lib, tmp_path):
    db, task, root, rows = lib
    bare = video(task, 7)
    publish(lib, [bare], "initial-bare")
    original = snapshot(root)
    moved = move(bare, 6)
    also = video(task, 6, episode=2)
    also["season_name"] = moved["season_name"]

    def art(_, row, src, dst, scratch):
        image = scratch / "poster.jpg"
        image.write_bytes(b"fresh")
        return {f"数学/season{row['season']:02}-poster.jpg": image}

    result = writer.publish(db, task, [moved, also], "move", None, None, artwork=art)
    assert result["written"] == 2 and not result["errors"]
    assert (root / "season06-poster.jpg").read_bytes() == b"fresh"
    assert not writer.rollback(db, task, "move")["errors"]
    assert snapshot(root) == original


def test_case_alias_of_external_season_poster_blocks_move(lib):
    _, _, root, rows = lib
    alias = root / "Season06-Poster.JPG"
    alias.write_bytes(b"external")
    before = snapshot(root)
    result = publish(lib, [move(rows[0], 6)])
    assert result["failed"] == 1 and any(alias.name in msg for msg in result["errors"])
    assert snapshot(root) == before


def test_migration_rejects_destination_season_metadata_directory_used_by_unchanged_season(lib):
    _, _, root, rows = lib
    row = dict(move(rows[0], 6), dest="数学/Season 04/independent.mp4")
    before = snapshot(root)
    result = publish(lib, [row])
    assert result["failed"] == 1 and result["errors"]
    assert snapshot(root) == before


@pytest.mark.parametrize("blocked", ["late", "prefilter", "preview"])
def test_failed_season_reorder_never_publishes_new_episode_or_its_materials_into_old_mapping(lib, monkeypatch, blocked):
    db, task, root, rows = lib
    moved = [move(rows[0], 2), move(rows[1], 1), move(rows[-1], 1)]
    later = video(task, 2, 3)
    notes = Path(task["source"]) / "notes.pdf"
    notes.write_bytes(b"do not attach to old season")
    st = notes.stat()
    later["attachments"] = [dict(rel=notes.name, dest="数学/Season 02/S02E03(notes).pdf",
                                 dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)]
    if blocked == "late":
        (root / "season01-poster.jpg").write_bytes(b"manual")
    elif blocked == "prefilter":
        monkeypatch.setattr(writer, "_material_conflicts", lambda *_: {moved[0]["rel"]: "资料前缀冲突"})
    else:
        moved[0].update(status="conflict", reason="必须核实")
    before = snapshot(root)
    result = publish(lib, [*moved, later])
    assert result["failed"] and result["skipped"] and result["written"] == result["attachments_written"] == 0, result
    assert result["failed"] + result["skipped"] == 4
    assert snapshot(root) == before
    assert len(writer.previous(db, task)) == len(rows)


def test_season_reorder_post_commit_exception_reloads_pins_before_dependent_writes(lib, monkeypatch):
    db, task, root, rows = lib
    original = writer._Store.remember
    failures = []
    def fail_after_commit(store, changes):
        if not failures and any(kind == "pin" and old and new and old["season"] != new["season"]
                                for kind, _, old, new in changes):
            failures.append(True)
            raise RuntimeError("post-commit")
        return original(store, changes)
    monkeypatch.setattr(writer._Store, "remember", fail_after_commit)
    result = publish(lib, [move(rows[0], 6), video(task, 6, 2)])
    assert failures and result["failed"] == 0 and result["written"] == 2, result
    assert (root / "season06-poster.jpg").read_text() == rows[0]["rel"]
    assert {p["episode"] for p in writer.previous(db, task) if p["season"] == 6} == {1, 2}


def test_rollback_refuses_new_external_poster_where_both_seasons_were_bare(lib):
    db, task, root, _ = lib
    a, b = video(task, 7), video(task, 8)
    publish(lib, [a, b], "bare")
    assert not publish(lib, [move(a, 8), move(b, 7)])["errors"]
    external = root / "season07-poster.jpg"
    external.write_bytes(b"B artwork added manually after swap")
    show_before = (root / "tvshow.nfo").read_bytes()
    result = writer.rollback(db, task, "move")
    assert result["failed"] and any("season07-poster.jpg" in msg for msg in result["errors"])
    assert external.read_bytes() == b"B artwork added manually after swap"
    assert (root / "tvshow.nfo").read_bytes() == show_before
    assert (root / "Season 07/S07E01.mp4").read_text() == b["rel"]


def test_late_alias_created_during_episode_staging_prevents_season_publication(lib, monkeypatch):
    _, _, root, rows = lib
    real = writer._prepare_episode
    alias = root / "Season06-Poster.JPG"
    def amend(*args):
        result = real(*args)
        alias.write_text("manual")
        return result
    monkeypatch.setattr(writer, "_prepare_episode", amend)
    result = publish(lib, [move(rows[0], 6)])
    assert result["failed"] and any(alias.name in msg for msg in result["errors"])
    assert alias.read_text() == "manual" and not (root / "season06-poster.jpg").exists()
    assert (root / "Season 01/S01E01.mp4").exists()
