"""从已有预览和发布回执汇总一级源目录，不读取媒体文件。"""
from collections import Counter
from itertools import chain


def folder(row):
    name, slash, _ = row["rel"].partition("/")
    return name if slash else None


def state(row):
    status = row.get("status")
    if row.get("ai_unresolved"):
        return "review"
    if status == "duplicate":
        if row.get("duplicate_blocked") or row.get("duplicate_registered") is None:
            return "duplicate_review"
        return "duplicate_done" if row["duplicate_registered"] else "duplicate_pending"
    if status in ("existing", "unchanged"):
        return "pending" if row.get("retry_reason") else "done"
    if status in ("ready", "new", "renamed", "changed", "repair"):
        return "pending"
    if status in ("skip", "skipped"):
        return "skipped"
    return status if status in ("missing", "conflict", "error") else "review"


def counts(plan, retry=None):
    """重试预览仅替换对应条目的状态，已整理且未进入重试清单的条目仍计入总数。"""
    totals = {name: Counter() for name in plan.get("scanned_directories", ())}
    overrides = {r["rel"]: r for r in (retry or {}).get("rows", ())}
    for row in chain(plan.get("rows", ()), plan.get("standalone_files", ())):
        name = folder(row)
        if name is not None:
            totals.setdefault(name, Counter())[state(overrides.get(row["rel"], row))] += 1
    for item in plan.get("unassigned_attachments", ()):
        name = folder(item)
        if name is not None:
            totals.setdefault(name, Counter())["unassigned"] += 1
    return totals


def confirm_published(totals, rows, result):
    """仅在回执覆盖所有可执行条目时把对应数量转为完成；部分成功须重新核对。"""
    if any(result.get(k) for k in ("failed", "standalone_failed", "attachments_failed", "duplicates_failed",
                                   "recovery_failed", "errors", "art_errors")):
        return False
    handled = [row for row in rows if row["status"] in ("ready", "existing") or
               (row["status"] == "duplicate" and row.get("duplicate_blocked") is not True
                and row.get("duplicate_registered") is not None)]
    confirmed = sum(result.get(k, 0) for k in ("written", "existing", "standalone_written",
                                                "standalone_existing", "duplicates_recorded", "duplicates_existing"))
    if confirmed != len(handled):
        return False
    for row in handled:
        name, prior = folder(row), state(row)
        if name is not None and prior in ("pending", "duplicate_pending"):
            bucket = totals[name]
            bucket[prior] -= 1
            if not bucket[prior]:
                del bucket[prior]
            bucket["done" if prior == "pending" else "duplicate_done"] += 1
    return True
