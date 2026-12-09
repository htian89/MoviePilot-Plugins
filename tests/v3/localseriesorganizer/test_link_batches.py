import json
import os
import sqlite3
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import writer


@pytest.fixture
def library(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    task = dict(id="course", source=str(source), target=str(tmp_path / "library"), transfer="link", compat="original")
    return tmp_path / "state.db", task


def episode(lib, number, season=1, action="link"):
    _, task = lib
    title = f"EP{number}"
    path = Path(task["source"]) / f"{title}.mp4"
    path.write_bytes(title.encode())
    st = path.stat()
    return dict(rel=path.name, dest=f"Show/S{season:02}/{title}.mp4", season=season, episode=number,
                show="Show", title=title, action=action, status="ready",
                dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


def run(lib, rows, run_id="fresh", cancelled=None):
    return writer.publish(*lib, rows, run_id, None, cancelled)


def journals(lib, run_id="fresh"):
    with sqlite3.connect(lib[0]) as db:
        result = db.execute("SELECT work, journal FROM series_changes WHERE state='done' AND run=? ORDER BY id",
                            (run_id,)).fetchall()
    entries = [(work, json.loads(raw)) for work, raw in result]
    return [(work, parsed) for work, parsed in entries if any(k == "pin" for k, *_ in parsed["changes"])]


def test_new_links_share_bounded_physical_work_with_separate_episode_undo(library):
    rows = [episode(library, n) for n in range(1, 16)]
    rows += [episode(library, 16, season=2), episode(library, 17, season=2, action="copy")]
    assert run(library, rows)["written"] == len(rows)
    commits = journals(library)
    assert len(commits) == len(rows)
    assert len({work for work, _ in commits}) == 4
    assert all(len([k for k, *_ in j["changes"] if k == "pin"]) == 1 for _, j in commits)
    assert commits[0][0] == commits[11][0] != commits[12][0]
    target = Path(library[1]["target"])
    manual = target / rows[0]["dest"]
    manual.unlink()
    manual.symlink_to(Path(library[1]["source"]) / rows[0]["rel"])
    result = writer.rollback(*library, "fresh")
    assert result["failed"] == 1 and manual.is_symlink()
    assert not any((target / row["dest"]).exists() for row in rows[1:])


def test_mixed_existing_copy_and_fallback_modes_are_singletons(library):
    existing = episode(library, 1)
    run(library, [existing], "first")
    rows = [episode(library, 2), episode(library, 3), dict(existing, status="existing"), episode(library, 4),
            episode(library, 5, action="link_copy"), episode(library, 6, action="copy")]
    results = run(library, rows)
    assert (results["written"], results["existing"]) == (5, 1)
    groups = [work for work, _ in journals(library)]
    assert len(set(groups)) == 4 and groups[0] == groups[1]


def test_install_race_is_reversed_before_retrying_other_episodes(library, monkeypatch):
    rows = [episode(library, n) for n in range(1, 5)]
    target = Path(library[1]["target"])
    manual = target / rows[1]["dest"]
    attempts = []
    real = writer._move

    def race(src, name, dst, dest):
        if dest.endswith(".mp4"):
            attempts.append(dest)
        if dest == manual.name and not manual.exists():
            manual.write_bytes(b"manual")
        return real(src, name, dst, dest)

    monkeypatch.setattr(writer, "_move", race)
    result = run(library, rows)
    assert result["written"] == 3 and result["failed"] == 1 and manual.read_bytes() == b"manual", result
    assert attempts.count("EP1.mp4") == 2
    assert len(writer.previous(*library)) == 3


def test_crash_after_second_install_recovers_whole_incomplete_group(library):
    rows = [episode(library, n) for n in (1, 2, 3)]
    pid = os.fork()
    if not pid:
        real = writer._move
        def crash(src, name, dst, dest):
            real(src, name, dst, dest)
            if dest == "EP2.mp4":
                os._exit(73)
        writer._move = crash
        run(library, rows)
        os._exit(2)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 73
    assert writer.previous(*library) == []
    target = Path(library[1]["target"])
    assert not list(target.rglob("*.mp4")) and not list(target.glob(".localseries/*"))
    assert run(library, rows, "retry")["written"] == 3


def test_cancellation_during_preparation_discards_only_the_uncommitted_group(library, monkeypatch):
    rows = [episode(library, n) for n in range(1, 17)]
    prepared = []
    real = writer._prepare_episode
    def mark(tx, root, row, *args):
        prepared.append(row["episode"])
        return real(tx, root, row, *args)
    monkeypatch.setattr(writer, "_prepare_episode", mark)
    result = run(library, rows, cancelled=lambda: 14 in prepared)
    assert (result["written"], result["failed"], result["skipped"]) == (12, 0, 4), result
    assert {r["episode"] for r in writer.previous(*library)} == set(range(1, 13))
    assert prepared == list(range(1, 15))


def test_post_commit_cleanup_failure_preserves_committed_count_without_reinstall(library, monkeypatch):
    rows = [episode(library, n) for n in (1, 2, 3)]
    real = writer._discard_work
    failed = []
    def fail_once(store, work):
        if not failed:
            failed.append(work)
            raise OSError("injected cleanup failure")
        return real(store, work)
    monkeypatch.setattr(writer, "_discard_work", fail_once)
    result = run(library, rows)
    assert result["failed"] == 0 and result["written"] == 3 and not result["existing"], result
    assert any("cleanup failure" in message for message in result["errors"])
    assert len(journals(library)) == len(rows)
    assert len({work for work, _ in journals(library)}) == 1
    assert not list(Path(library[1]["target"]).glob(".localseries/*"))


@pytest.mark.parametrize("installed", [False, True])
def test_unresolved_recovery_stops_later_groups_and_preserves_durable_status(library, monkeypatch, installed):
    rows = [episode(library, n) for n in range(1, 14)]
    if not installed:
        real = writer._move
        def fail_media(src, name, dst, dest):
            if dest == "EP2.mp4":
                raise OSError("cannot install")
            return real(src, name, dst, dest)
        monkeypatch.setattr(writer, "_move", fail_media)
    with monkeypatch.context() as patch:
        def fail_cleanup(*args):
            raise OSError("workspace unavailable")
        patch.setattr(writer, "_discard_work", fail_cleanup)
        result = run(library, rows)
    assert result.get("recovery_failed"), result
    assert result["written"] == (12 if installed else 0) and result["existing"] == 0, result
    assert result["skipped"] + result["written"] + result["failed"] == len(rows)
    assert not (Path(library[1]["target"]) / rows[-1]["dest"]).exists()
    assert len(writer.previous(*library)) == (12 if installed else 0)


def test_repeated_source_and_overlapping_subtitle_targets_keep_the_original_owner(library):
    db, task = library
    a, b, c = [episode(library, n) for n in range(1, 4)]
    src = Path(task["source"])
    (src / "EP1.en.srt").write_bytes(b"first")
    (src / "EP2.srt").write_bytes(b"second")
    a["dest"] = "Show/S01/lesson.mp4"
    b["dest"] = "Show/S01/lesson.en.mp4"
    duplicate = dict(c, episode=4, dest="Show/S01/other.mp4")
    result = run(library, [a, b, c, duplicate])
    assert result["written"] == 2 and result["failed"] == 2, result
    assert (Path(task["target"]) / "Show/S01/lesson.en.srt").read_bytes() == b"first"
    assert {p["rel"] for p in writer.previous(db, task)} == {a["rel"], c["rel"]}


def test_late_subtitle_edit_during_batch_preparation_is_rechecked(library, monkeypatch):
    rows = [episode(library, n) for n in (1, 2)]
    source = Path(library[1]["source"]) / "EP1.en.srt"
    source.write_bytes(b"original")
    real = writer._prepare_episode
    def edit_after_second(tx, root, row, *args):
        written = real(tx, root, row, *args)
        if row["episode"] == 2 and source.read_bytes() == b"original":
            source.write_bytes(b"updated")
        return written
    monkeypatch.setattr(writer, "_prepare_episode", edit_after_second)
    result = run(library, rows)
    assert result["written"] == 2 and not result["errors"]
    assert (Path(library[1]["target"]) / "Show/S01/EP1.en.srt").read_bytes() == b"updated"
