"""AI 语义复核只解除可解释的编号疑点，保留真实安全限制。"""
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import planner


@pytest.fixture
def task(tmp_path):
    return dict(id="test", source=str(tmp_path / "source"), target=str(tmp_path / "target"))


def put(task, *rels):
    for rel in rels:
        path = Path(task["source"], rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode())


def test_review_can_resolve_semantic_collisions_and_freeze_group_order(task):
    names = ["课程/S01/主题课/第2课 认识猫.mp4", "课程/S01/主题课/第2课 认识狗.mp4"]
    put(task, *names)
    assert all(r["status"] == "conflict" for r in planner.plan(task, [])["rows"])
    calls = []

    def rank(kind, context, candidates):
        calls.append((kind, context, candidates))
        return names[::-1] if kind == "review" else None

    result = {r["rel"]: r for r in planner.plan(task, [], ranker=rank)["rows"]}
    assert [r["status"] for r in result.values()] == ["ready", "ready"]
    assert result[names[1]]["episode"] < result[names[0]]["episode"]
    assert all(r["ai_reviewed"] and r["ai_review_reason"] for r in result.values())
    reviews = [c for c in calls if c[0] == "review"]
    assert len(reviews) == 1 and set(reviews[0][2]) == set(names)


@pytest.mark.parametrize("reply", [None, [], ["bogus"]])
def test_review_refusal_leaves_conflicts(task, reply):
    put(task, "课程/S01/主题课/第2课 认识猫.mp4", "课程/S01/主题课/第2课 认识狗.mp4")
    rows = planner.plan(task, [], ranker=lambda *args: reply)["rows"]
    assert all(r["status"] == "conflict" and not r.get("ai_reviewed") for r in rows)


@pytest.mark.parametrize("names", [
    ["EP02 Part 1.mp4", "EP02 Part 2.mp4"],
    ["EP02 甲.mp4", "EP02 乙.mp4"],
    ["第2课 主题.mp4", "第2课 主题(1).mp4"],
    ["第2课 主题 720p.mp4", "第2课 主题 1080p.mp4"],
    ["第2课 主题 原版.mp4", "第2课 主题 修复版.mp4"],
    ["第2课 主题 国语版.mp4", "第2课 主题 英语版.mp4"],
    ["第2课 主题 H264.mp4", "第2课 主题 H265.mp4"],
    ["第2课 主题 V1.mp4", "第2课 主题 V2.mp4"],
    ["电影（上）.mp4", "电影（下）.mp4"],
    ["正片上集.mp4", "正片下集.mp4"],
])
def test_review_never_bypasses_technical_explicit_or_version_conflicts(task, names):
    put(task, *["课程/S01/主题课/" + n for n in names])
    rows = planner.plan(task, [], ranker=lambda kind, ctx, candidates: list(candidates))["rows"]
    assert any(r["status"] == "conflict" for r in rows)
    assert not any(r.get("ai_reviewed") for r in rows)


def test_ai_review_preserves_target_conflicts(task):
    names = ["课程/S01/主题课/第2课 认识猫.mp4", "课程/S01/主题课/第2课 认识狗.mp4"]
    put(task, *names)
    rank = lambda kind, ctx, candidates: list(candidates)
    preview = planner.plan(task, [], ranker=rank)
    row = preview["rows"][0]
    p = Path(task["target"], row["dest"])
    p.parent.mkdir(parents=True)
    p.write_bytes(b"foreign")
    rows = planner.plan(task, [], ranker=rank)["rows"]
    assert any(r["status"] == "conflict" for r in rows)
    assert p.read_bytes() == b"foreign"


def test_review_order_respects_ordinary_numbered_anchor_after_allocation(task):
    names = ["课程/S01/主题课/第2课 Alpha.mp4", "课程/S01/主题课/第2课 Beta.mp4",
             "课程/S01/主题课/第5课 Zulu.mp4"]
    put(task, *names)
    rows = {r["rel"]: r for r in planner.plan(task, [], ranker=lambda kind, ctx, candidates: list(candidates))["rows"]}
    assert rows[names[2]]["episode"] == 5
    assert rows[names[0]]["episode"] < rows[names[1]]["episode"] < 5
    assert all(r["status"] == "ready" for r in rows.values())


def test_review_does_not_claim_success_when_anchor_interval_cannot_fit(task):
    names = ["课程/S01/主题课/第1课 Alpha.mp4", "课程/S01/主题课/第1课 Beta.mp4",
             "课程/S01/主题课/第2课 Zulu.mp4"]
    put(task, *names)
    rows = {r["rel"]: r for r in planner.plan(task, [], ranker=lambda kind, ctx, candidates: list(candidates))["rows"]}
    assert rows[names[2]]["episode"] == 2
    assert any(r["status"] == "conflict" for r in rows.values())
    assert not any(r.get("ai_reviewed") for r in rows.values())


def test_manual_title_override_does_not_change_source_and_preserves_explicit_number(task):
    """实物核对后的标题修正只影响目标展示名，仍保留原始来源身份。"""
    rel = "课程/S01/未知标题.mp4"
    put(task, rel)
    row, = planner.plan(task, [], overrides={rel: {"title": "第十四课 普希金（下）", "episode": 15, "accept": True}})["rows"]
    assert row["rel"] == rel and row["title"] == "第十四课 普希金（下）" and row["episode"] == 15
    assert "普希金" in row["dest"] and Path(task["source"], rel).exists()


@pytest.mark.parametrize("title", ["", "../other", "a\nname", "x" * 513, False])
def test_invalid_manual_title_override_remains_conflict(task, title):
    rel = "课程/S01/未知标题.mp4"
    put(task, rel)
    row, = planner.plan(task, [], overrides={rel: {"title": title, "accept": True}})["rows"]
    assert row["status"] == "conflict" and "标题" in row["reason"]


def test_review_cannot_reverse_clear_course_numbers(task):
    """同一课的两个片段不能因模型建议而越过已明确的后续课号。"""
    names = ["课程/S01/主题课/第2课 Alpha.mp4", "课程/S01/主题课/第2课 Beta.mp4",
             "课程/S01/主题课/第5课 Zulu.mp4"]
    put(task, *names)
    rows = {r["rel"]: r for r in planner.plan(task, [], ranker=lambda kind, ctx, candidates: [names[2], *names[:2]])["rows"]}
    assert rows[names[2]]["episode"] == 5
    assert any(r["status"] == "conflict" for r in rows.values())
    assert not any(r.get("ai_reviewed") for r in rows.values())


def test_textbook_versions_stay_unresolved_even_with_distinct_hour_markers(task):
    """教材目录也不能把明确的不同版本当成独立课时自动发布。"""
    names = ["课/1年级上下册/一年级上册/课时1 第2课 主题 原版.mp4",
             "课/1年级上下册/一年级上册/课时2 第2课 主题 修复版.mp4"]
    put(task, *names)
    rows = planner.plan(task, [], ranker=lambda kind, ctx, candidates: list(candidates))["rows"]
    assert all(r["status"] == "conflict" and not r.get("ai_reviewed") for r in rows)
