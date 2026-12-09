"""在本地编号规划中复核可解释的语义疑点，保持其他安全约束。"""
import re
import unicodedata
from collections import Counter, defaultdict

_SOFT = ("疑似分片或分集的不同部分", "同一小课内原号 ", "存在多个疑似编号：", "课程顺序待核对：")
# 技术分片、明确影视集号、真多集与疑似版本，均不接受模型释放原安全限制。
_HARD_MARKER = re.compile(
    r"(?<![a-z])(?:part|pt|cd|disc|disk)\s*[-_. ]?\s*\d+|分[片段]\s*\d+|"
    r"(?<![a-z0-9])(?:s\d+e\d+|ep?\s*\d+)(?![a-z0-9])|第\s*[0-9一二三四五六七八九十百零〇]+\s*集|"
    r"合集|合订|合辑|合并|连播|\b(?:720p|1080p|2160p|4k|[hx]26[45]|hevc|avc|v[0-9]+)\b|"
    r"(?:原版|修复版|修订版|修正版|高清版|重制版|完整版|字幕版|配音版|国语版|粤语版|英语版|日语版|版本|备选|备用|蓝光|破解失败|不能试听|下载失败)", re.I)
_COURSE_EVIDENCE = re.compile(r"第\s*[0-9一二三四五六七八九十百零〇]+(?:\s*、\s*[0-9一二三四五六七八九十百零〇]+)?\s*[课讲节]|课时\s*\d+|年级[上下]册|编外课程")
_COPY_SUFFIX = re.compile(r"\s*\(\s*\d+\s*\)\s*$")


def _normalized(value):
    """归一化显示名称，保守识别出明显只是副本序号差异的标签。"""
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _reviewable(item, repeated):
    """只允许语义性疑点自动复核，不接受身份变化、手工选择或技术冲突。"""
    return bool(
        item.problems and not item.blockers and not item.changed and not item.decision
        and item.file_season is None and not _HARD_MARKER.search(_normalized(item.stem))
        and _COURSE_EVIDENCE.search(_normalized(item.stem + " " + item.group_path))
        and repeated[_COPY_SUFFIX.sub("", _normalized(item.stem))] == 1
        and all(reason.startswith(_SOFT) for reason in item.problems)
    )


def _frozen_number(item, reorder):
    """增量预览沿用历史保留号，手工集号与明确影视编号不能由 AI 移动。"""
    if "episode" in item.decision:
        return item.decision["episode"]
    if not reorder and item.prior and item.prior.get("episode"):
        return item.prior["episode"]
    if _HARD_MARKER.search(_normalized(item.stem)) and item.row.get("original"):
        return item.row["original"]
    return None


def reconcile(items, ranker, reorder):
    """
    以物理小课作为语义复核边界，响应必须完整覆盖候选并保持固定锚点。

    :param items: 已经规则排序、但尚未分配目标集号的视频。
    :param ranker: 冻结式 AI 排序回调，复核模式仅接受完整排列。
    :param reorder: 是否明确允许重排历史映射。
    :return: 验证后的顺序；未通过的语义疑点原样保留。
    """
    groups = defaultdict(list)
    for item in items:
        groups[item.group_path].append(item)
    replacements = {}
    for group in groups.values():
        repeated = Counter(_COPY_SUFFIX.sub("", _normalized(i.stem)) for i in group)
        reviewable = {i for i in group if _reviewable(i, repeated)}
        if not reviewable:
            continue
        # 若模型建议移动本地固定锚点，则不能证明其顺序可落地，保留复核。
        fixed = {i: _frozen_number(i, reorder) for i in group}
        candidates = {}
        for item in group:
            note = "；".join(item.problems + item.blockers)
            label = item.stem + ("；本地疑点：" + note if note else "")
            if item not in reviewable:
                label += "；固定锚点，相对顺序不得改变"
            if fixed[item] is not None:
                label += f"；保留集号 {fixed[item]}"
            candidates[item.row["rel"]] = label
        row = group[0].row
        context = (row["show"], row["season_name"], row.get("group") or "默认小课")
        order = ranker("review", context, dict(candidates))
        if (not isinstance(order, list) or len(order) != len(candidates)
                or not all(isinstance(key, str) for key in order) or set(order) != set(candidates)):
            continue
        by_rel = {item.row["rel"]: item for item in group}
        proposal = [by_rel[key] for key in order]
        if [i for i in group if i not in reviewable] != [i for i in proposal if i not in reviewable]:
            continue
        numbers = [fixed[i] for i in proposal if fixed[i] is not None]
        if any(a >= b for a, b in zip(numbers, numbers[1:])):
            continue
        # 明确课号的相对先后同样是锚点；只在多候选编号疑点时将原号交给语义判断。
        def course_numbers(order):
            return [i.row["original"] for i in order if i.row.get("original") is not None
                    and not any(reason.startswith("存在多个疑似编号：") for reason in i.problems)]
        baseline = course_numbers(group)
        proposed = course_numbers(proposal)
        if baseline == sorted(baseline) and proposed != sorted(proposed):
            continue
        for item in reviewable:
            item.row["ai_reviewed"] = True
            item.row["ai_review_reason"] = "AI 复核确认独立课时：" + "；".join(item.problems)
            item.problems.clear()
            # 语义冲突中的原号不是明确集号；按复核相对顺序分配，保留完整原名。
            item.row["original"] = None
            item.numbered_title = item.stem
            item.marker = ""
            item.multiple = False
        replacements.update(zip(group, proposal))
    return [replacements.get(item, item) for item in items]


def allocate_before_anchors(items, assigned, occupied):
    """仅使用固定锚点之前真正可用的编号，不移动已占用位置。"""
    groups = defaultdict(list)
    for item in items:
        groups[item.group_path].append(item)
    for group in groups.values():
        previous = 0
        for index, item in enumerate(group):
            if item in assigned:
                previous = max(previous, item.row["episode"])
                continue
            if not item.row.get("ai_reviewed"):
                continue
            following = next((other.row["episode"] for other in group[index + 1:] if other in assigned), None)
            if following is None:
                continue
            candidate = previous + 1
            while candidate < following and candidate in occupied:
                candidate += 1
            if candidate < following:
                item.row["episode"] = candidate
                assigned.add(item)
                occupied.add(candidate)
                previous = candidate


def validate_numbering(items):
    """最终集号必须实现已确认顺序；否则撤回该组的自动语义确认。"""
    groups = defaultdict(list)
    for item in items:
        groups[item.group_path].append(item)
    for group in groups.values():
        if not any(item.row.get("ai_reviewed") for item in group):
            continue
        numbers = [item.row["episode"] for item in group]
        if all(a < b for a, b in zip(numbers, numbers[1:])):
            continue
        for item in group:
            if item.row.pop("ai_reviewed", False):
                item.row.pop("ai_review_reason", None)
                item.problems.append("AI 建议与保留集号不一致，请重排或人工核对")
