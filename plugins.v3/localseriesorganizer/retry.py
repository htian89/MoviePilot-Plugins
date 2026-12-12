"""在完整编号预览上筛出尚未发布、待补产物和需要人工复核的条目。"""

import json
import os
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path

from . import artwork, mappings, planner, writer


class _Tree:
    """单次预览内缓存目录名和签名；所有读取均从已固定的根目录描述符开始。"""

    def __init__(self, root):
        self.root = root
        self.folders = {}
        self.signatures = {}
        self.subtitles = {}

    def names(self, folder):
        """每个目录只枚举一次，同时核对父级拼写和等价名。"""
        if folder not in self.folders:
            entries = defaultdict(set)
            if self.root is not None and (not folder.parts or self.present(folder)):
                try:
                    with writer._directory(folder, start=self.root) as fd:
                        for name in os.listdir(fd):
                            entries[planner.normal(name)].add(name)
                except FileNotFoundError:
                    pass
            self.folders[folder] = entries
        return self.folders[folder]

    def present(self, path):
        """区分真正缺失和名称大小写或 Unicode 不唯一的情况。"""
        matches = self.names(path.parent).get(planner.normal(path.name))
        if matches and matches != {path.name}:
            raise ValueError(f"路径存在等价名称：{path}")
        return bool(matches)

    def signature(self, path):
        """返回已核实的普通文件身份，缺失时返回空值。"""
        if path not in self.signatures:
            self.signatures[path] = writer._signature_at(self.root, path) if self.present(path) else None
        return self.signatures[path]

    def matching_subtitles(self, media):
        """与 writer 一致，按同扩展名视频的最长主名归属字幕，缓存同目录的分组。"""
        key = media.parent, media.suffix.lower()
        if key not in self.subtitles:
            names = [name for values in self.names(media.parent).values() for name in values]
            stems = {Path(name).stem for name in names if Path(name).suffix.lower() == key[1]}
            groups = defaultdict(list)
            for name in sorted(names):
                subtitle = Path(name)
                if subtitle.suffix.lower() not in writer._SUBTITLES:
                    continue
                prefix = subtitle.stem
                while prefix:
                    if prefix in stems:
                        groups[prefix].append(media.parent / name)
                        break
                    prefix = prefix.rpartition(".")[0]
            self.subtitles[key] = groups
        return self.subtitles[key].get(media.stem, ())


def _needed(target, files, path, kind, uid, label):
    """判断缺失的可补产物，已占用或被修改的目标登记为复核。"""
    saved = files.get(str(path))
    try:
        live = target.signature(path)
    except (ValueError, OSError) as exc:
        raise ValueError(f"{label}目标无法核对：{path} · {exc}") from exc
    if saved and (saved.get("kind") != kind or saved.get("owner") != uid):
        raise ValueError(f"{label}目标已有其他清单登记：{path}")
    if live and (not saved or live != saved.get("sig")):
        raise ValueError(f"{label}目标已有外部文件或在发布后发生变化：{path}")
    return live is None


def _required_subtitles(row, uid, source, target, files, registered):
    """核对新字幕、缺失的登记字幕与保留的旧版无来源字段记录。"""
    media, dest = writer._relative(row["rel"]), writer._relative(row["dest"])
    pending = []
    matched = set()
    for sub in source.matching_subtitles(media):
        output = dest.with_name(dest.stem + sub.name[len(media.stem):])
        matched.add(str(output))
        if _needed(target, files, output, "subtitle", uid, "字幕"):
            try:
                sig = source.signature(sub)
            except (ValueError, OSError) as exc:
                raise ValueError(f"字幕来源无法核对：{sub}") from exc
            if not sig:
                raise ValueError(f"字幕来源在扫描中消失：{sub}")
            pending.append(dict(rel=str(sub), dest=str(output), **sig))
    for name in registered.get(uid, ()):
        if name not in matched and _needed(target, files, writer._relative(name), "subtitle", uid, "字幕"):
            raise ValueError(f"已登记字幕的目标与匹配来源均缺失：{name}")
    return pending


def _required_attachments(row, uid, old_sources, target, files):
    """保留新附件、源版本更新或缺失附件，冻结之前已发布的附件位置及归属。"""
    pending = []
    for item in row.get("attachments", ()):
        path = writer._relative(item["dest"])
        old = old_sources.get(item.get("previous_rel") or item["rel"])
        if old and (old["dest"] != str(path) or old["owner"] != uid):
            raise ValueError(f"重试不能迁移已有附件映射：{old['dest']} → {path}")
        missing = _needed(target, files, path, "attachment", uid, "附件")
        if (missing or not old or old["rel"] != item["rel"]
                or planner.identity(old["source_sig"]) != planner.identity(item)):
            pending.append(item)
    return pending


def _reason(row, assets):
    """将可执行工作的类别列为简明的预览说明。"""
    labels = []
    if row["status"] == "ready":
        labels.append("待发布")
    if assets.get("media"):
        labels.append("补视频")
    if row.get("attachments"):
        labels.append("补附件")
    for key, title in (("subtitles", "补字幕"), ("nfo", "补 NFO"), ("art", "补图片"), ("ai_art", "重试 AI 图片")):
        if assets.get(key):
            labels.append(title)
    return "、".join(labels)


def _retry_ai(task, row, kind, path, target, files, uid, sourced):
    """仅重试已登记、身份未变且没有成功记录或原始素材的 AI 图片。"""
    if task.get("art") != "ai" or kind in ("fanart", "season_fanart") or (kind == "episode" and not task.get("ai_episodes")):
        return False
    saved = files.get(str(path))
    if not saved or saved["kind"] != "art" or saved["owner"] != (uid if kind == "episode" else ""):
        return False
    try:
        sig = target.signature(path)
    except (OSError, ValueError):
        return False
    if not sig or sig != saved["sig"]:
        return False
    mark = "/".join(str(sig[k]) for k in writer._SIG)
    status = task.get("_retry_art_marks", {}).get(mark)
    if status not in (None, "pending") or (status is None and kind == "episode"):
        return False
    rel = writer._relative(row["rel"])
    key = (kind, rel if kind == "episode" else (rel.parts[:2] if kind == "season" else rel.parts[:1]), str(path))
    if key not in sourced:
        image = artwork.source_art(task, row, Path(task["source"]) / rel, kind)
        sourced[key] = image is not None
        if hasattr(image, "close"):
            image.close()
    if sourced[key]:
        return False
    if status == "pending":
        return True
    template = ("template", str(path), artwork.title_of(kind, row), row["show"])
    if template not in sourced:
        sourced[template] = artwork.is_generated_cover(task, row, kind, Path(task["target"]) / path)
    return sourced[template]


def _assets(row, uid, task, source, target, files, registered, old_sources, shared, sourced):
    """检查单集产物并记录缺失共享产物的可用候选。"""
    dest = writer._relative(row["dest"])
    assets = row["retry_assets"]
    assets["media"] = _needed(target, files, dest, "media", uid, "视频")
    row["attachments"] = _required_attachments(row, uid, old_sources, target, files)
    assets["subtitles"] = _required_subtitles(row, uid, source, target, files, registered)
    own_nfo = dest.with_suffix(".nfo")
    if _needed(target, files, own_nfo, "nfo", uid, "NFO"):
        assets["nfo"].append(str(own_nfo))
    for path in (dest.parent / "season.nfo", Path(dest.parts[0]) / "tvshow.nfo"):
        if _needed(target, files, path, "shared", "", "NFO"):
            shared["nfo", str(path)].append(row)
    if not task.get("art_locked"):
        locations = artwork.locations(row)
        if task.get("art") == "ai":
            # 新版受管的季横图也可补齐；旧库在下次普通执行时随确认的底图一并升级。
            name = artwork.season_fanart(row)
            if name in files:
                locations["season_fanart"] = name
        for kind, name in locations.items():
            path = Path(name)
            try:
                present = target.present(path)
            except (ValueError, OSError) as exc:
                raise ValueError(f"图片目标无法核对：{path} · {exc}") from exc
            label = "art"
            if present:
                if not _retry_ai(task, row, kind, path, target, files, uid, sourced):
                    continue
                label = "ai_art"
            if kind == "episode":
                assets[label].append(name)
            else:
                shared[label, name].append(row)
    # 写入器对字幕总是复制；同一映射上的已登记附件保持独立估算。
    estimate = sum(sub["size"] for sub in assets["subtitles"])
    if (assets["media"] or row.get("replace_confirmed")) and row.get("action") != "link":
        estimate += row.get("size", 0)
    if task.get("transfer", "link") != "link":
        estimate += sum(item["size"] for item in row["attachments"])
    row["estimate_bytes"] = estimate


def _choose_shared(shared):
    """先安排可选代表较少的季资源，优先由本来就需处理的分集补同剧或同季产物。"""
    for (kind, path), candidates in sorted(shared.items(), key=lambda pair: (len(pair[1]), pair[0])):
        options = [row for row in candidates if row["status"] in ("ready", "existing")]
        if options:
            row = next((r for r in options if _reason(r, r["retry_assets"])), options[0])
            row["retry_assets"][kind].append(path)


def _select_rows(data, task, previous, snapshot, source, target):
    """用发布清单核实归属，只处理可执行或需复核的条目。"""
    files, pins, subs, materials = {}, {}, defaultdict(list), {}
    for kind, key, encoded in snapshot:
        info = json.loads(encoded)
        if kind == "pin":
            pins[info["rel"]] = key, info
        elif kind == "file":
            files[key] = info
            if info["kind"] == "subtitle":
                subs[info["owner"]].append(key)
            if info["kind"] == "attachment":
                materials[info["rel"]] = dict(info, dest=key)
    priors = {p["rel"]: p for p in previous if planner.published(p)}
    shared, sourced = defaultdict(list), {}
    rows = []
    for original in data["rows"]:
        planner.check_cancel(task)
        row = dict(original)
        if row["status"] == "duplicate" and row.get("duplicate_registered"):
            continue
        rows.append(row)
        if row["status"] not in ("ready", "existing"):
            row["retry_reason"] = row.get("reason") or "需人工核对"
            continue
        old_rel = row.get("previous_rel") or row["rel"]
        uid, pin = pins.get(old_rel, (None, None))
        prior = pin or priors.get(old_rel)
        row["retry_assets"] = dict(media=False, subtitles=[], nfo=[], art=[], ai_art=[])
        try:
            if prior and any(row.get(k) != prior.get(k) for k in ("dest", "show", "season", "episode")):
                raise ValueError("重试保留已发布映射，请在完整预览中单独核对路径或季集调整")
            if (prior or row["status"] == "existing") and not pin:
                raise ValueError("当前任务缺少已发布映射，请重新扫描核对")
            _assets(row, uid, task, source, target, files, subs, materials, shared, sourced)
        except (OSError, ValueError) as exc:
            row.update(status="conflict", reason=str(exc), retry_reason=str(exc), estimate_bytes=0)
    _choose_shared(shared)
    selected_by_source = {row["rel"]: row for row in rows}
    for row in rows:
        if row["status"] in ("ready", "existing"):
            row["retry_reason"] = _reason(row, row["retry_assets"])
        elif row["status"] == "duplicate" and not row.get("duplicate_blocked"):
            canonical = selected_by_source.get(row.get("duplicate_of"))
            if canonical and canonical["status"] not in ("ready", "existing"):
                reason = "保留文件的发布条件尚需核对：" + (canonical.get("reason") or canonical["rel"])
                row.update(duplicate_blocked=True, duplicate_canonical_status=canonical["status"],
                           reason=reason, retry_reason=reason)
    return [r for r in rows if r["retry_reason"]]


def select_retry(db: Path, task: dict, data: dict, previous: list, previous_standalone: list) -> dict:
    """
    从全量预览中选择可重试的媒体及资料，保留现有季集编号和复核项。

    :param db: 整理台账，使用只读 SQLite 快照。
    :param task: 本次任务的源、目标及传输、生图配置。
    :param data: planner.plan 计算的完整预览。
    :param previous: 本次扫描引用的原映射及保留项。
    :param previous_standalone: 本次预览已由规划器核对的独立资料历史。
    :return: 缩小后的候选、工作原因、空间估计和统计。
    """
    source, target = writer._absolute(task["source"]), writer._absolute(task["target"])
    records, pending = mappings._read_snapshot(Path(db), writer._scope(task, target))
    if pending:
        raise ValueError("整理清单存在未完成事务，请稍后重新扫描")
    with ExitStack() as stack:
        src = _Tree(stack.enter_context(writer._directory(source)))
        try:
            fd = stack.enter_context(writer._directory(target))
        except FileNotFoundError:
            fd = None
        rows = _select_rows(data, task, previous, records, src, _Tree(fd))
    docs = [dict(a, retry_reason="待发布独立资料") for a in data.get("standalone_files", ()) if a["status"] == "ready"]
    eligible = sum(r["status"] in ("ready", "existing") for r in rows)
    duplicate_count = sum(r["status"] == "duplicate" and not r.get("duplicate_blocked") for r in rows)
    summary = dict(eligible=eligible + len(docs), review=len(rows) - eligible - duplicate_count,
                   unassigned=len(data.get("unassigned_attachments", ())),
                   healthy_omitted=len(data["rows"]) - len(rows) + len(data.get("standalone_files", ())) - len(docs))
    if duplicate_count:
        summary["duplicates_pending"] = duplicate_count
    return dict(data, rows=rows, standalone_files=docs, retry_only=True, retry_summary=summary,
                estimated_bytes=sum(r.get("estimate_bytes", 0) for r in [*rows, *docs]))
