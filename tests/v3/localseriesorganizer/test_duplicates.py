"""课程源视频按内容去重及既有映射保护。"""
import hashlib
import os
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import planner


@pytest.fixture
def task(tmp_path):
    return dict(id="test", source=str(tmp_path / "in"), target=str(tmp_path / "out"), transfer="link")


def put(task, rel, contents):
    path = Path(task["source"], rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return rel


def scan(task, previous=(), **kwargs):
    return {r["rel"]: r for r in planner.plan(task, list(previous), **kwargs)["rows"]}


def known(row, uid="pin"):
    return dict(row, status="existing", canonical_uid=uid, target_identity=dict(dev=2, ino=43, size=row["size"], mtime_ns=6))


def sig(row):
    return {key: row[key] for key in planner.IDENTITY}


def test_equal_sha_drops_only_alias_and_preserves_dense_numbering(task):
    alias = put(task, "课/S01/a(1).mp4", b"same")
    main = put(task, "课/S01/a.mp4", b"same")
    other = put(task, "课/S01/b.mp4", b"diff")
    rows = scan(task)
    assert [rows[k]["episode"] for k in (main, other)] == [1, 2]
    d = rows[alias]
    assert d["status"] == "duplicate" and d["duplicate_of"] == main and d["estimate_bytes"] == 0
    assert d["sha256"] == hashlib.sha256(b"same").hexdigest() and not d["duplicate_registered"]
    assert d["duplicate_identity"] == sig(rows[main])
    assert all(d[k] == rows[main][k] for k in ("show", "season", "episode", "dest"))


def test_scope_skip_and_preexisting_pins(task):
    a = put(task, "课/S01/a.mp4", b"same")
    b = put(task, "课/S01/a(1).mp4", b"same")
    c = put(task, "课/S02/a.mp4", b"same")
    rows = scan(task, overrides={a: {"skip": True}})
    assert rows[b]["status"] == rows[c]["status"] == "ready" and rows[a]["duplicate_of"] == b
    assert scan(dict(task, duplicate_scope="task"))[c]["status"] == "duplicate"
    one = known(rows[b])
    assert scan(task, [one])[a]["duplicate_of"] == b
    second = known(dict(one, rel=a, episode=7, **sig(rows[a])), "pin2")
    second["dest"] = "课/Season 01/old-7.mp4"
    held = scan(task, [one, second])
    assert held[a]["status"] == held[b]["status"] == "existing"
    assert held[a]["episode"] == 7 and held[b]["dest"] == one["dest"]


def test_registered_pair_fast_path_and_lost_canonical(task, monkeypatch):
    from app.plugins.localseriesorganizer import duplicates
    a = put(task, "课/S01/a.mp4", b"same")
    b = put(task, "课/S01/a(1).mp4", b"same")
    rows = scan(task)
    pin = known(rows[a])
    record = dict(rel=b, source_sig=sig(rows[b]), sha256=rows[b]["sha256"], canonical_rel=a,
                  canonical_sig=sig(pin), canonical_uid="pin", canonical_dest=pin["dest"],
                  canonical_target_sig=pin["target_identity"], source_ctime_ns=Path(task["source"], b).stat().st_ctime_ns,
                  canonical_ctime_ns=Path(task["source"], a).stat().st_ctime_ns, source_root=task["source"], show="课", season=1, episode=pin["episode"])
    with monkeypatch.context() as patch:
        patch.setattr(duplicates, "sha256_source", lambda *_: pytest.fail("已登记关系不应重读文件"))
        assert scan(task, [pin], previous_duplicates=[record])[b]["duplicate_registered"]
    Path(task["source"], a).unlink()
    assert scan(task, [pin], previous_duplicates=[record])[b]["status"] in ("conflict", "duplicate")


def test_hash_refuses_symlinks_stale_files_and_cancellation(task):
    from app.plugins.localseriesorganizer import duplicates
    rel = put(task, "safe/one.mp4", b"1" * 100)
    root = Path(task["source"])
    path = root / rel
    expected = planner.source_identity(path.stat())
    assert duplicates.sha256_source(root, rel, expected) == hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(InterruptedError):
        duplicates.sha256_source(root, rel, expected, lambda: True)
    with pytest.raises((ValueError, OSError)):
        duplicates.sha256_source(root, rel, dict(expected, size=3))
    (root / "alias").symlink_to(root / "safe", target_is_directory=True)
    with pytest.raises((ValueError, OSError)):
        duplicates.sha256_source(root, "alias/one.mp4", expected)
    os.rename(path, path.with_suffix(".old"))
    path.symlink_to(path.with_suffix(".old"))
    with pytest.raises((ValueError, OSError)):
        duplicates.sha256_source(root, rel, expected)


def test_reserves_earliest_unpublished_slot_and_keeps_later_pin(task):
    a = put(task, '课/S01/(3)趣题巧解例3.mp4', b'same')
    b = put(task, '课/S01/(3)趣题巧解例3(1).mp4', b'same')
    c = put(task, '课/S01/后续.mp4', b'other')
    rows = scan(task)
    history = [dict(rows[a], episode=135, status='conflict'), dict(rows[b], episode=134, status='conflict'),
               known(dict(rows[c], episode=136))]
    result = scan(task, history)
    assert result[a]['status'] == 'ready' and result[b]['status'] == 'duplicate'
    assert result[a]['episode'] == result[b]['episode'] == 134
    assert result[c]['episode'] == 136 and result[c]['dest'] == history[2]['dest']


def registered_pair(task):
    a = put(task, "课/S01/正片.mp4", b"same")
    b = put(task, "课/S01/正片(1).mp4", b"same")
    rows = scan(task)
    pin = known(rows[a])
    return a, b, pin, dict(rel=b, source_sig=sig(rows[b]), sha256=rows[b]["sha256"], canonical_rel=a,
                           canonical_sig=sig(pin), canonical_uid="pin", canonical_dest=pin["dest"],
                           canonical_target_sig=pin["target_identity"], source_ctime_ns=Path(task["source"], b).stat().st_ctime_ns,
                  canonical_ctime_ns=Path(task["source"], a).stat().st_ctime_ns, source_root=task["source"],
                           show=pin["show"], season=1, episode=pin["episode"])


def test_target_change_rehashes_sources_and_keeps_alias_pending(task, monkeypatch):
    from app.plugins.localseriesorganizer import duplicates
    a, b, pin, record = registered_pair(task)
    original = duplicates.sha256_source
    calls = []
    def tracked(root, rel, *args):
        calls.append(rel)
        return original(root, rel, *args)
    monkeypatch.setattr(duplicates, 'sha256_source', tracked)
    for target_sig in (None, dict(pin['target_identity'], ino=999)):
        calls.clear()
        rows = scan(task, [dict(pin, target_identity=target_sig)], previous_duplicates=[record])
        assert set(calls) == {a, b}
        assert rows[b]['status'] == 'duplicate' and not rows[b]['duplicate_registered']


def test_known_alias_does_not_publish_when_canonical_changes_or_has_unreadable_content(task, monkeypatch):
    from app.plugins.localseriesorganizer import duplicates
    a, b, pin, record = registered_pair(task)
    real = duplicates.sha256_source
    def unreadable(root, rel, *args):
        if rel == a:
            raise OSError('unavailable')
        return real(root, rel, *args)
    monkeypatch.setattr(duplicates, 'sha256_source', unreadable)
    rows = scan(task, [dict(pin, target_identity=None)], previous_duplicates=[record])
    assert rows[b]['status'] == 'conflict' and '重复' in rows[b]['reason']
    monkeypatch.setattr(duplicates, 'sha256_source', real)
    put(task, a, b'changed sufficient to place it in another size group')
    assert scan(task, [pin], previous_duplicates=[record])[b]['status'] == 'conflict'


def test_changed_alias_releases_record_and_same_inode_other_source_root_rehashes(task, monkeypatch, tmp_path):
    from app.plugins.localseriesorganizer import duplicates
    a, b, pin, record = registered_pair(task)
    relocated = dict(task, source=str(tmp_path / 'another'))
    new_dir = Path(relocated['source'], '课/S01')
    new_dir.mkdir(parents=True)
    for name in (a, b):
        os.link(Path(task['source'], name), Path(relocated['source'], name))
    assert not scan(relocated, [pin], previous_duplicates=[record])[b]['duplicate_registered']
    put(task, b, b'diff')
    rows = scan(task, [pin], previous_duplicates=[record])
    assert rows[b]['status'] == 'ready' and rows[b]['episode'] != rows[a]['episode']


def test_failed_hash_never_certifies_a_duplicate_and_unique_sizes_are_not_read(task, monkeypatch):
    from app.plugins.localseriesorganizer import duplicates
    a = put(task, '课/S01/E1.mp4', b'same')
    b = put(task, '课/S01/E1(1).mp4', b'same')
    c = put(task, '课/S01/E2.mp4', b'unique')
    real = duplicates.sha256_source
    def unreadable(root, rel, *args):
        assert rel != c
        if rel == a:
            raise OSError('不可读')
        return real(root, rel, *args)
    monkeypatch.setattr(duplicates, 'sha256_source', unreadable)
    rows = scan(task)
    assert rows[a]['status'] == 'conflict' and 'SHA256' in rows[a]['reason']
    assert rows[b]['status'] == 'conflict' and rows[c]['status'] == 'ready'


def test_explicit_episode_numbers_are_retained_when_an_alias_has_another_number(task):
    a = put(task, '剧/S01/EP01.mp4', b'same')
    b = put(task, '剧/S01/EP02.mp4', b'same')
    c = put(task, '剧/S01/EP03.mp4', b'diff')
    rows = scan(task)
    assert [rows[k]['episode'] for k in (a, b, c)] == [1, 1, 3]
    assert rows[b]['duplicate_of'] == a


def test_changed_alias_with_missing_original_uses_stored_digest_before_publishing(task):
    a, b, pin, record = registered_pair(task)
    Path(task['source'], a).unlink()
    Path(task['source'], b).unlink()
    put(task, b, b'same')
    rows = scan(task, [pin], previous_duplicates=[record])
    assert rows[b]['status'] in ('conflict', 'duplicate') and not rows[b].get('duplicate_registered')
    put(task, b, b'diff')
    assert scan(task, [pin], previous_duplicates=[record])[b]['status'] == 'ready'


def test_published_relocation_reuses_existing_registration_and_destination(task, monkeypatch):
    from app.plugins.localseriesorganizer import duplicates
    a, b, pin, record = registered_pair(task)
    # 源文件目录沿用已发布映射的新季，新位置由 UID 指向。
    pin.update(season=4, dest='课/Season 04/新位置.mp4')
    monkeypatch.setattr(duplicates, 'sha256_source', lambda *_: pytest.fail('已确认的重排不应重新计算摘要'))
    row = scan(task, [pin], previous_duplicates=[record])[b]
    assert row['duplicate_registered'] and row['season'] == 4 and row['dest'] == pin['dest']


def test_single_published_pin_moves_seasons_without_reclassifying_its_registered_alias(task):
    a, b, pin, record = registered_pair(task)
    preview = scan(task, [pin], previous_duplicates=[record], overrides={a: {'season': 2}})
    assert preview[a]['season'] == preview[b]['season'] == 2 and preview[b]['duplicate_of'] == a
    moved = dict(pin, season=2, decision={'season': 2}, dest=preview[a]['dest'])
    rows = scan(task, [moved], previous_duplicates=[record])
    assert rows[b]['duplicate_registered'] and rows[b]['dest'] == moved['dest']
    independent = scan(task, [moved], previous_duplicates=[record], overrides={b: {'season': 3}})
    assert independent[b]['status'] == 'ready' and independent[b]['season'] == 3
    refreshed = scan(task, [dict(moved, target_identity=dict(moved['target_identity'], ino=31))],
                     previous_duplicates=[record])
    assert refreshed[b]['status'] == 'duplicate' and not refreshed[b]['duplicate_registered']


def test_blocked_canonical_cannot_register_alias_even_when_an_old_pin_exists(task):
    a, b, pin, _ = registered_pair(task)
    target = Path(task['target'], Path(pin['dest']).parts[0], 'SEASON 01')
    target.mkdir(parents=True)
    rows = scan(task, [pin])
    assert rows[a]['status'] == rows[b]['duplicate_canonical_status'] == 'conflict'
    assert rows[b]['status'] == 'duplicate' and not rows[b]['duplicate_registered']


@pytest.mark.parametrize('changed', ['alias', 'main', 'legacy'])
def test_cached_relation_reverified_for_preserved_mtime_or_missing_ctime(task, monkeypatch, changed):
    from app.plugins.localseriesorganizer import duplicates
    a, b, pin, record = registered_pair(task)
    if changed == 'legacy':
        del record['source_ctime_ns']
    else:
        path = Path(task['source'], b if changed == 'alias' else a)
        st = path.stat()
        path.write_bytes(b'diff')
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        assert path.stat().st_ctime_ns != st.st_ctime_ns
    original = duplicates.sha256_source
    calls = []
    def tracked(root, rel, *args):
        calls.append(rel)
        return original(root, rel, *args)
    monkeypatch.setattr(duplicates, 'sha256_source', tracked)
    rows = scan(task, [pin], previous_duplicates=[record])
    assert set(calls) == {a, b} and not rows[b].get('duplicate_registered')
    if changed == 'main':
        assert rows[b]['status'] == 'conflict'
    elif changed == 'alias':
        assert rows[b]['status'] == 'ready'
    else:
        assert rows[b]['status'] == 'duplicate'


def test_manual_episode_choice_has_priority_and_contradictions_require_review(task):
    a = put(task, '剧/S01/a.mp4', b'same')
    b = put(task, '剧/S01/a(1).mp4', b'same')
    rows = scan(task, overrides={b: {'episode': 7}})
    assert rows[b]['status'] == 'ready' and rows[a]['duplicate_of'] == b and rows[a]['episode'] == 7
    contested = scan(task, overrides={a: {'episode': 2}, b: {'episode': 7}})
    assert all(r['status'] == 'conflict' and '集号' in r['reason'] for r in contested.values())
