"""课程附件在预览、发布及清单核对时使用的目标命名规则。"""

import hashlib
import re
import unicodedata
from collections import defaultdict
from pathlib import Path


def attachment_destination(episode: Path | str, rel: Path | str) -> tuple[str | None, str]:
    """
    在完整视频主名后追加括号与源附件主名。名称过长时只截短括号内的主名，
    并附上源文件名的 SHA-256 短摘要，以区分开头相同的资料。

    :param episode: 已确定的目标视频相对路径。
    :param rel: 源附件相对路径。
    :return: 目标附件相对路径和空字符串，或无法安全命名时的空路径及原因。
    """
    episode, material = Path(episode), Path(rel)
    prefix, ending = episode.stem + '(', ')' + material.suffix
    name = prefix + material.stem + ending
    if re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', name) or name.endswith((' ', '.')):
        return None, '附件目标名含不兼容字符，请调整源附件名后重扫'
    try:
        name_size = len(name.encode('utf-8'))
    except UnicodeEncodeError:
        return None, '附件目标名含非 UTF-8 字符，请调整源文件名后重扫'
    if name_size > 255:
        digest = '~' + hashlib.sha256(material.name.encode('utf-8')).hexdigest()[:10]
        available = 255 - len((prefix + digest + ending).encode('utf-8'))
        if available < 0:
            return None, '视频主名、资料扩展名与摘要合计过长，请缩短视频标题或附件扩展名后重扫'
        # 仅保留完整的 UTF-8 字符，扩展名沿用源文件的大小写。
        stem = material.stem.encode('utf-8')[:available].decode('utf-8', errors='ignore')
        name = prefix + stem + digest + ending
    return str(episode.with_name(name)), ''


def normal(text):
    """
    为跨文件系统名称比较建立大小写与 Unicode 兼容等价键。
    """
    return unicodedata.normalize('NFKC', text).casefold()


def attachment_prefix_conflicts(rows, previous):
    """
    核对每份已登记附件的实际目标，列出会交换其完整剧集前缀的原归属和接收方。
    """
    incoming = defaultdict(list)
    by_owner = {}
    for row in rows:
        dest = Path(row['dest'])
        incoming[normal(str(dest.parent)), normal(dest.stem)].append(row)
        by_owner[row.get('previous_rel') or row['rel']] = row
    conflicts = {}
    occupied = {}
    for prior in previous:
        if prior['rel'] in by_owner:
            old = Path(prior['dest'])
            occupied[by_owner[prior['rel']]['rel']] = (normal(str(old.parent)), normal(old.stem))
        for asset in prior.get('attachments', []):
            path = Path(asset['dest'])
            parent = normal(str(path.parent))
            for bracket in re.finditer(r'\(', path.name):
                stem = path.name[:bracket.start()]
                matches = incoming.get((parent, normal(stem)))
                if not matches:
                    continue
                # 用旧文件中的原始前缀长度核对缩名，避免等价字符的 UTF-8 字节数不同。
                expected, _ = attachment_destination(path.with_name(stem + '.mp4'), asset['rel'])
                if expected != asset['dest']:
                    continue
                for row in matches:
                    if (row.get('previous_rel') or row['rel']) == prior['rel']:
                        continue
                    reason = (f"附件 {asset['rel']}（原目标 {asset['dest']}）的归属是 {prior['rel']}，"
                              f"重排后与 {row['rel']} 的目标文件名前缀冲突，请调整映射")
                    conflicts[row['rel']] = reason
                    if prior['rel'] in by_owner:
                        conflicts[by_owner[prior['rel']]['rel']] = reason
    # 被阻断的剧集不会腾出原目标，沿相同目标前缀传递到依赖此次迁出的条目。
    pending = list(conflicts)
    while pending:
        held = pending.pop()
        for dependent in incoming.get(occupied.get(held), ()):
            rel = dependent['rel']
            if rel not in conflicts:
                conflicts[rel] = f"目标依赖 {held} 腾出原文件名前缀；请先核对关联附件的归属"
                pending.append(rel)
    return conflicts
