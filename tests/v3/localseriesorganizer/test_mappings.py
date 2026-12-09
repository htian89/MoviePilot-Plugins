import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import mappings, writer


def put(conn, scope, object_kind, name, **data):
    """向指定任务的真实台账添加测试对象。"""
    conn.execute("INSERT INTO series_objects VALUES (?,?,?,?)", (scope, object_kind, name, json.dumps(data)))


@pytest.fixture
def ledger(tmp_path):
    """包含直接来源、历史字幕、生成资源和失去所属集的资料。"""
    db = tmp_path / "library?#.sqlite3"
    task = dict(id="math", source=str(tmp_path / "source"), target=str(tmp_path / "library"))
    scope = writer._scope(task, Path(task["target"]))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript(writer._SCHEMA)
        put(conn, scope, "pin", "first", rel="数学课/01.dAt", dest="数学/Season 01/S01E01.mkv",
            season=1, episode=1, show="数学", title="代数入门", season_name="一年级", action="remux", run="v")
        put(conn, scope, "pin", "other", rel="演讲/发言.mp4", dest="talk/Season 02/EP1.mp4", season=2,
            episode=1, show="演讲会", title="演讲", season_name="下半场", action="link", run="v")
        files = [
            ("数学/Season 01/S01E01.mkv", "media", "first", {}),
            ("数学/Season 01/S01E01(讲义).pdf", "attachment", "first", {"rel": "数学课/讲义.pdf"}),
            ("数学/Season 01/S01E01.zh-Hans.forced.srt", "subtitle", "first", {}),
            ("数学/Season 01/S01E01.en.srt", "subtitle", "first", {"rel": "数学课/原始英语.srt"}),
            ("数学/Season 01/旧版.srt", "subtitle", "first", {}),
            ("数学/Season 01/S01E01.nfo", "nfo", "first", {}),
            ("数学/Season 01/S01E01-thumb.jpg", "art", "first", {}),
            ("数学/Season 01/season.nfo", "shared", "", {}),
            ("数学/season01-poster.jpg", "art", "", {}),
            ("数学/tvshow.nfo", "shared", "", {}),
            ("数学/fanart.jpg", "art", "", {}),
            ("数学/Season 09/旧.pdf", "attachment", "gone", {"rel": "旧课程/材料.pdf"}),
            ("talk/Season 02/EP1.mp4", "media", "other", {}),
        ]
        for dest, kind, owner, extra in files:
            put(conn, scope, "file", dest, kind=kind, owner=owner, run="file-run", **extra)
        other = writer._scope(dict(task, id="other"), Path(task["target"]))
        put(conn, other, "file", "不公开/foreign.mkv", owner="", run="other-task")
        conn.execute("INSERT INTO series_changes(scope,run,state,work,journal) VALUES (?,'job','pending','lost','{}')",
                     (other,))
    return db, task


def test_direct_related_shared_or_orphan_provenance_and_facets(ledger):
    db, task = ledger
    result = mappings.query_mappings(db, task)
    assert result["total"] == 13 and not result["pending"]
    assert result["shows"] == [{"show": "数学", "count": 12}, {"show": "演讲会", "count": 1}]
    assert result["source_root"] == task["source"] and result["target_root"] == task["target"]
    lookup = {Path(r["dest"]).name: r for r in result["rows"]}
    assert lookup["S01E01.mkv"] == dict(kind="media", show="数学", season=1, episode=1, title="代数入门",
        source_rel="数学课/01.dAt", dest="数学/Season 01/S01E01.mkv", owner_rel="数学课/01.dAt",
        source_kind="exact", source_root="", owner_root="", action="remux", run="file-run")
    assert (lookup["S01E01.zh-Hans.forced.srt"]["source_rel"],
            lookup["S01E01.zh-Hans.forced.srt"]["source_kind"]) == ("数学课/01.zh-Hans.forced.srt", "inferred")
    assert lookup["S01E01.en.srt"]["source_kind"] == "exact" and lookup["S01E01.en.srt"]["source_rel"] == "数学课/原始英语.srt"
    for name in ("S01E01-thumb.jpg", "S01E01.nfo", "旧版.srt"):
        assert lookup[name]["source_kind"] == "related" and lookup[name]["source_rel"] == ""
        assert lookup[name]["owner_rel"] == "数学课/01.dAt"
    for name in ("tvshow.nfo", "fanart.jpg", "season.nfo", "season01-poster.jpg"):
        assert lookup[name]["source_kind"] == "none" and lookup[name]["source_rel"] == ""
    assert lookup["season.nfo"]["season"] == lookup["season01-poster.jpg"]["season"] == 1
    assert lookup["fanart.jpg"]["season"] is None and lookup["tvshow.nfo"]["episode"] is None
    assert lookup["旧.pdf"]["source_kind"] == "exact" and lookup["旧.pdf"]["owner_rel"] == ""
    assert lookup["旧.pdf"]["source_rel"] == "旧课程/材料.pdf" and lookup["旧.pdf"]["season"] == 9


def test_paging_filtering_search_and_scope_use_only_the_ledger(ledger):
    db, task = ledger
    math = mappings.query_mappings(db, task, show="数学", season="1", page="2", page_size="4")
    assert math["total"] == 9 and math["page"] == 2 and math["page_size"] == 4
    all_math = mappings.query_mappings(db, task, show="数学", season=1)
    assert all_math["rows"][4:8] == math["rows"]
    assert all(r["season"] == 1 for r in all_math["rows"])
    assert [(s["season"], s["count"]) for s in math["seasons"]] == [(1, 9), (9, 1)]
    assert math["seasons"][0]["season_name"] == "一年级"
    assert mappings.query_mappings(db, task, query=task["source"] + "/数学课/讲义.pdf")["total"] == 1
    assert mappings.query_mappings(db, task, query=task["target"] + "/数学/season01-poster.JPG")["total"] == 1
    assert mappings.query_mappings(db, task, kind="nfo", query=task["source"] + "/数学课/01.dAt")["total"] == 1
    assert mappings.query_mappings(db, task, query="代数入门", kind="art")["total"] == 1
    assert mappings.query_mappings(db, task, page=999)["rows"] == []
    assert mappings.query_mappings(db, dict(task, target=task["target"]+"2"))["total"] == 0
    assert not Path(task["source"]).exists() and not Path(task["target"]).exists()


def test_picture_facets_include_only_registered_video_shows_and_seasons(ledger):
    """图片选择排除纯资料剧、仅有资料的季和孤立媒体，同一接口默认映射统计不变。"""
    db, task = ledger
    scope = writer._scope(task, Path(task["target"]))
    with closing(sqlite3.connect(db)) as conn, conn:
        put(conn, scope, "file", "资料剧/附录.pdf", kind="standalone", owner="doc", show="资料剧", season=None, rel="资料剧/附录.pdf")
        put(conn, scope, "file", "孤立视频/Season 04/EP01.mp4", kind="media", owner="gone")
        put(conn, scope, "pin", "special", rel="数学课/花絮.mp4", dest="数学/Season 00/S00E01.mp4",
            season=0, episode=1, show="数学", title="花絮", season_name="特别篇")
        put(conn, scope, "file", "数学/Season 00/S00E01.mp4", kind="media", owner="special")
    ordinary = mappings.query_mappings(db, task, kind="media", show="数学")
    assert {r["show"] for r in ordinary["shows"]} >= {"数学", "资料剧", "孤立视频"}
    assert {r["season"] for r in ordinary["seasons"]} == {0, 1, 9}
    options = mappings.query_mappings(db, task, kind="media", facet_kind="media", show="数学", page_size=1)
    assert {r["show"]: r["count"] for r in options["shows"]} == {"数学": 2, "演讲会": 1}
    assert [(r["season"], r["season_name"], r["count"]) for r in options["seasons"]] == [(0, "特别篇", 1), (1, "一年级", 1)]


@pytest.mark.parametrize("filters", [dict(page=False), dict(page=0), dict(page_size=101), dict(page_size=0),
                                     dict(season=-1), dict(season=True), dict(kind="bogus"), dict(facet_kind="bad"), dict(query=[1])])
def test_invalid_filters_report_errors_even_before_first_publish(tmp_path, filters):
    task = dict(id="t", source="/source", target="/library")
    with pytest.raises(ValueError):
        mappings.query_mappings(tmp_path / "missing.db", task, **filters)


def test_absent_empty_or_pending_database_does_not_create_files_or_recover(ledger, tmp_path, monkeypatch):
    db, task = ledger
    missing = tmp_path / "nonexistent" / "empty.db"
    assert mappings.query_mappings(missing, task)["rows"] == [] and not missing.parent.exists()
    empty = tmp_path / "zero.db"
    empty.touch()
    assert mappings.query_mappings(empty, task)["total"] == 0 and empty.stat().st_size == 0
    scope = writer._scope(task, Path(task["target"]))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO series_changes(scope,run,state,work,journal) VALUES (?,'work','pending','lost','{}')", (scope,))
    monkeypatch.setattr(writer, "_recover", lambda *_: pytest.fail("只读查询不可恢复写入"))
    before = db.read_bytes(), db.stat().st_mtime_ns, sorted(tmp_path.iterdir())
    assert mappings.query_mappings(db, task)["pending"] is True
    assert before == (db.read_bytes(), db.stat().st_mtime_ns, sorted(tmp_path.iterdir()))


def test_reader_exposes_only_committed_wal_and_reports_busy_exclusive_ledger(ledger):
    db, task = ledger
    with closing(sqlite3.connect(db)) as writer_conn:
        writer_conn.execute("BEGIN EXCLUSIVE")
        with pytest.raises((ValueError, RuntimeError), match="忙|锁"):
            mappings.query_mappings(db, task)
        writer_conn.rollback()
        writer_conn.execute("PRAGMA journal_mode=WAL")
        scope = writer._scope(task, Path(task["target"]))
        put(writer_conn, scope, "file", "数学/Season 03/a.pdf", run="committed", rel="a.pdf")
        writer_conn.commit()
        put(writer_conn, scope, "file", "数学/Season 03/b.pdf", run="uncommitted", rel="b.pdf")
        result = mappings.query_mappings(db, task)
        assert result["total"] == 14
        assert all(r["run"] != "uncommitted" for r in result["rows"])
        writer_conn.rollback()


def test_checkpointed_wal_uses_sqlite_snapshot_without_altering_committed_data(ledger):
    db, task = ledger
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    before = db.read_bytes(), db.stat().st_mtime_ns
    assert mappings.query_mappings(db, task)["total"] == 13
    assert before == (db.read_bytes(), db.stat().st_mtime_ns)


def test_source_root_changes_keep_per_file_and_owner_roots_distinct(ledger):
    db, task = ledger
    scope = writer._scope(task, Path(task["target"]))
    with closing(sqlite3.connect(db)) as conn, conn:
        for kind, name, root in [("pin", "first", "/original/course"),
                                 ("file", "数学/Season 01/S01E01.en.srt", "/original/subtitles"),
                                 ("file", "数学/Season 09/旧.pdf", "/archive/handouts")]:
            conn.execute("UPDATE series_objects SET data=json_set(data,'$.source_root',?) "
                         "WHERE scope=? AND kind=? AND name=?", (root, scope, kind, name))
    before = mappings.query_mappings(db, task)
    assert before["source_root"] == task["source"]
    updated = dict(task, source="/replacement")
    result = mappings.query_mappings(db, updated)
    assert result["source_root"] == "/replacement" and result["rows"] == before["rows"]
    lookup = {Path(row["dest"]).name: row for row in result["rows"]}
    assert (lookup["S01E01.mkv"]["source_root"], lookup["S01E01.mkv"]["owner_root"]) == ("/original/course", "/original/course")
    assert lookup["S01E01.en.srt"]["source_root"] == "/original/subtitles"
    assert lookup["S01E01.zh-Hans.forced.srt"]["source_root"] == "/original/course"
    assert lookup["S01E01.zh-Hans.forced.srt"]["source_kind"] == "inferred"
    assert lookup["S01E01(讲义).pdf"]["source_root"] == "" and lookup["S01E01(讲义).pdf"]["owner_root"] == "/original/course"
    assert lookup["旧.pdf"]["source_root"] == "/archive/handouts" and not lookup["旧.pdf"]["owner_root"]
    assert not lookup["S01E01-thumb.jpg"]["source_root"] and lookup["S01E01-thumb.jpg"]["owner_root"] == "/original/course"
    for search in ["/original/subtitles/数学课/原始英语.srt", "/replacement/数学课/讲义.pdf", "/archive/handouts/旧课程/材料.pdf"]:
        assert mappings.query_mappings(db, updated, query=search)["total"] == 1
    for search in ["/replacement/数学课/01.dAt", "/replacement/数学课/原始英语.srt", "/original/course/数学课/讲义.pdf"]:
        assert mappings.query_mappings(db, updated, query=search)["total"] == 0
    assert mappings.query_mappings(db, updated, kind="nfo", query="/original/course/数学课/01.dAt")["total"] == 1


def test_exclusive_writer_falls_back_to_last_committed_snapshot_and_refreshes(ledger):
    from datetime import datetime, timedelta

    db, task = ledger
    cache = mappings.SnapshotCache()
    scope = writer._scope(task, Path(task["target"]))
    initial = mappings.query_mappings(db, task, cache=cache)
    assert not initial["stale"] and datetime.fromisoformat(initial["snapshot_at"]).utcoffset() == timedelta(0)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        conn.execute("BEGIN EXCLUSIVE")
        put(conn, scope, "file", "数学/Season 03/新增.pdf", kind="standalone", rel="新增.pdf", season=3, show="数学")
        conn.execute("INSERT INTO series_changes(scope,run,state,work,journal) VALUES (?,'work','pending','w','{}')", (scope,))
        locked = mappings.query_mappings(db, task, cache=cache)
        assert locked == dict(initial, stale=True) and not locked["pending"]
        filtered = mappings.query_mappings(db, task, cache=cache, show="数学", season=1, page=2, page_size=2)
        assert filtered["stale"] and filtered["total"] == 9 and len(filtered["rows"]) == 2
        with pytest.raises(mappings.SnapshotBusy):
            mappings._read_snapshot(db, scope, timeout=0)
        conn.commit()
    fresh = mappings.query_mappings(db, task, cache=cache)
    assert not fresh["stale"] and fresh["pending"] and fresh["total"] == 14
    assert datetime.fromisoformat(fresh["snapshot_at"]) > datetime.fromisoformat(initial["snapshot_at"])


def test_seed_does_not_create_empty_db_and_busy_snapshots_never_cross_scopes(ledger, tmp_path, monkeypatch):
    db, task = ledger
    cache = mappings.SnapshotCache()
    empty = tmp_path / "not-created" / "ledger.db"
    assert cache.seed(empty, task) and not empty.parent.exists()
    assert cache.seed(db, task)
    real_read = mappings._read_snapshot
    waits = []

    def quick_read(path, scope, timeout=0.35):
        waits.append(timeout)
        return real_read(path, scope, timeout=0.01)

    monkeypatch.setattr(mappings, "_read_snapshot", quick_read)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        for other in (dict(task, id="other"), dict(task, target=task["target"]+"2")):
            with pytest.raises(mappings.SnapshotBusy):
                mappings.query_mappings(db, other, cache=cache)
        assert not cache.seed(db, dict(task, id="new"))
        assert mappings.query_mappings(db, task, cache=cache)["stale"]
        assert 0 < waits[-1] < waits[0] <= 2
        with pytest.raises(ValueError, match="页码"):
            mappings.query_mappings(db, task, page=-1, cache=cache)
    empty.parent.mkdir()
    with closing(sqlite3.connect(empty)) as conn:
        conn.execute("CREATE TABLE example (n)")
        conn.commit()
        conn.execute("BEGIN EXCLUSIVE")
        old = mappings.query_mappings(empty, task, cache=cache)
        assert old["stale"] and old["total"] == 0 and not old["pending"]


def test_cache_does_not_hide_sqlite_corruption_or_bad_object_json(ledger):
    db, task = ledger
    cache = mappings.SnapshotCache()
    assert cache.seed(db, task)
    good = db.read_bytes()
    db.write_bytes(b"invalid sqlite" * 100)
    with pytest.raises(ValueError, match="无法读取") as problem:
        mappings.query_mappings(db, task, cache=cache)
    assert not isinstance(problem.value, mappings.SnapshotBusy)
    db.write_bytes(good)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE series_objects SET data='broken json' WHERE name='first'")
    with pytest.raises(ValueError, match="无法解析"):
        mappings.query_mappings(db, task, cache=cache)


def test_cache_evicts_old_scopes_and_oversized_results(ledger, monkeypatch):
    db, task = ledger
    cache = mappings.SnapshotCache(max_entries=1)
    small = mappings.SnapshotCache(max_bytes=150)
    assert cache.seed(db, task) and small.seed(db, task)
    other = dict(task, id="other")
    assert cache.seed(db, other)
    real_read = mappings._read_snapshot
    monkeypatch.setattr(mappings, "_read_snapshot", lambda path, scope, timeout: real_read(path, scope, timeout=0))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        for missing in (cache, small):
            with pytest.raises(mappings.SnapshotBusy):
                mappings.query_mappings(db, task, cache=missing)
        response = mappings.query_mappings(db, other, cache=cache)
        assert response["stale"] and response["total"] == 1 and response["pending"]


def test_simultaneous_same_scope_queries_cannot_replace_a_newer_snapshot(ledger, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    db, task = ledger
    scope = writer._scope(task, Path(task["target"]))
    cache = mappings.SnapshotCache()
    captured, release, joined = Event(), Event(), Event()
    calls = []
    real_read = mappings._read_snapshot

    def pause_after_read(path, scoped, timeout):
        rows = real_read(path, scoped, timeout=timeout)
        calls.append(scoped)
        if len(calls) == 1:
            captured.set()
            assert release.wait(5)
        return rows

    class ObservedRead(mappings.Future):
        """确认第二个请求正在等待首次读取，再让首次读取返回。"""

        def result(self, timeout=None):
            joined.set()
            return super().result(timeout=timeout)

    monkeypatch.setattr(mappings, "Future", ObservedRead)
    monkeypatch.setattr(mappings, "_read_snapshot", pause_after_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(mappings.query_mappings, db, task, cache=cache)
        assert captured.wait(5)
        with closing(sqlite3.connect(db)) as conn, conn:
            put(conn, scope, "file", "新增.pdf", kind="standalone", rel="新增.pdf")
        second = pool.submit(mappings.query_mappings, db, task, cache=cache)
        try:
            assert joined.wait(5)
        finally:
            release.set()
        old = first.result(timeout=5)
        assert second.result(timeout=5) == old and old["total"] == 13 and not old["stale"]
        assert calls == [scope]
    latest = mappings.query_mappings(db, task, cache=cache)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        assert mappings.query_mappings(db, task, cache=cache) == dict(latest, stale=True)
    assert latest["total"] == 14


def test_cold_query_waits_for_short_writer_then_returns_its_commit(ledger, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    db, task = ledger
    scope = writer._scope(task, Path(task["target"]))
    cache = mappings.SnapshotCache()
    started = Event()
    real_read = mappings._read_snapshot

    def observe_read(path, scoped, timeout):
        started.set()
        return real_read(path, scoped, timeout=timeout)

    monkeypatch.setattr(mappings, "_read_snapshot", observe_read)
    with ThreadPoolExecutor(max_workers=1) as pool, closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        put(conn, scope, "file", "热身/新资料.pdf", kind="standalone", rel="新资料.pdf")
        response = pool.submit(mappings.query_mappings, db, task, cache=cache)
        try:
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                response.result(timeout=0.45)
        finally:
            conn.commit()
        data = response.result(timeout=5)
    assert data["total"] == 14 and not data["stale"]


def test_preheating_failure_cannot_stop_a_worker_or_hide_error_in_a_query(ledger, monkeypatch):
    db, task = ledger
    cache = mappings.SnapshotCache()
    assert cache.seed(db, task)

    def unexpected(*args, **kwargs):
        raise RuntimeError("injected cache failure")

    monkeypatch.setattr(mappings, "_read_snapshot", unexpected)
    assert not cache.seed(db, task)
    with pytest.raises(RuntimeError, match="injected"):
        mappings.query_mappings(db, task, cache=cache)


def replacement_ledger(path, scope):
    """在另一 inode 中建立同一任务只有一条不同映射的已提交台账。"""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(writer._SCHEMA)
        put(conn, scope, "file", "新库/新资料.pdf", kind="standalone", owner="doc", rel="新资料.pdf",
            show="新库", season=None)


def test_replacement_database_locked_at_same_path_never_serves_former_rows(ledger, tmp_path, monkeypatch):
    db, task = ledger
    scope = writer._scope(task, Path(task["target"]))
    cache = mappings.SnapshotCache()
    assert mappings.query_mappings(db, task, cache=cache)["total"] == 13
    other = tmp_path / "replacement.db"
    replacement_ledger(other, scope)
    other.replace(db)
    real_read = mappings._read_snapshot
    waits = []

    def short_read(path, scoped, timeout):
        waits.append(timeout)
        return real_read(path, scoped, timeout=0)

    monkeypatch.setattr(mappings, "_read_snapshot", short_read)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        with pytest.raises(mappings.SnapshotBusy):
            mappings.query_mappings(db, task, cache=cache)
        assert waits[-1] > 0.35
        conn.rollback()
        new = mappings.query_mappings(db, task, cache=cache)
        assert new["total"] == 1 and new["rows"][0]["show"] == "新库" and not new["stale"]
        conn.execute("BEGIN EXCLUSIVE")
        assert mappings.query_mappings(db, task, cache=cache) == dict(new, stale=True)


@pytest.mark.parametrize("during_busy", [False, True])
def test_replacement_during_read_or_before_busy_fallback_reopens_new_database(ledger, tmp_path, monkeypatch, during_busy):
    db, task = ledger
    scope = writer._scope(task, Path(task["target"]))
    cache = mappings.SnapshotCache()
    assert cache.seed(db, task)
    other = tmp_path / "next.db"
    replacement_ledger(other, scope)
    real_read = mappings._read_snapshot

    def replace_after_attempt(path, scoped, timeout):
        try:
            return real_read(path, scoped, timeout=0)
        finally:
            if other.exists():
                other.replace(db)

    monkeypatch.setattr(mappings, "_read_snapshot", replace_after_attempt)
    with closing(sqlite3.connect(db)) as old_conn:
        if during_busy:
            old_conn.execute("BEGIN EXCLUSIVE")
        new = mappings.query_mappings(db, task, cache=cache)
        assert new["total"] == 1 and new["rows"][0]["show"] == "新库" and not new["stale"]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        assert mappings.query_mappings(db, task, cache=cache) == dict(new, stale=True)


def test_duplicate_mapping_follows_canonical_pin_and_retains_history(ledger):
    """重复记录可检索；保留文件重新定季时跟随当前台账，撤销后不冒充已发布。"""
    db, task = ledger
    scope = writer._scope(task, Path(task["target"]))
    sig = dict(dev=1, ino=2, size=3, mtime_ns=4)
    old_dest = "数学/Season 01/S01E01.mkv"
    new_dest = "数学/Season 03/S03E02.mkv"
    digest = "a" * 64
    with closing(sqlite3.connect(db)) as conn, conn:
        pin = json.loads(conn.execute("SELECT data FROM series_objects WHERE scope=? AND kind='pin' AND name='first'",
                                      (scope,)).fetchone()[0])
        pin.update(sig, dest=new_dest, season=3, episode=2)
        conn.execute("UPDATE series_objects SET data=? WHERE scope=? AND kind='pin' AND name='first'",
                     (json.dumps(pin), scope))
        conn.execute("UPDATE series_objects SET name=? WHERE scope=? AND kind='file' AND name=?",
                     (new_dest, scope, old_dest))
        put(conn, scope, "duplicate", "数学课/副本.dat", rel="数学课/副本.dat", canonical_uid="first",
            canonical_rel="数学课/01.dAt", canonical_sig=sig, canonical_dest=old_dest,
            source_sig=sig, source_root=task["source"], sha256=digest, show="数学", season=1, episode=1, run="dup")
    result = mappings.query_mappings(db, task, kind="duplicate", show="数学", season=3, query=digest)
    row, = result["rows"]
    assert row["duplicate_valid"] and row["dest"] == new_dest
    assert row["owner_rel"] == "数学课/01.dAt" and row["source_rel"] == "数学课/副本.dat"
    assert row["canonical_dest"] == old_dest and row["duplicate_sha256"] == digest and row["run"] == "dup"
    assert mappings.query_mappings(db, task, kind="duplicate", query="副本")["total"] == 1
    assert mappings.query_mappings(db, task, facet_kind="media")["shows"] == [
        {"show": "数学", "count": 1}, {"show": "演讲会", "count": 1}]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM series_objects WHERE scope=? AND kind='file' AND name=?", (scope, new_dest))
    row, = mappings.query_mappings(db, task, kind="duplicate")["rows"]
    assert not row["duplicate_valid"] and not row["dest"] and row["canonical_dest"] == old_dest
    assert row["duplicate_reason"]
