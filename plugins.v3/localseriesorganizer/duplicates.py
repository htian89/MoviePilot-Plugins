"""按稳定文件身份计算视频内容摘要，规划同内容源之间的关联。"""
import hashlib
import os
import re
import stat
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

IDENTITY = ('dev', 'ino', 'size', 'mtime_ns')
DIR_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def signature(row):
    """提取可持久化的文件身份。"""
    return {key: row.get(key) for key in IDENTITY}


@contextmanager
def _open_source(root, rel):
    """从根目录描述符逐级打开普通文件，拒绝父目录跳转和链接。"""
    path = Path(rel)
    if not path.parts or path.is_absolute() or '..' in path.parts:
        raise ValueError('源文件路径无效')
    if isinstance(root, int):
        fd = os.dup(root)
        parts = path.parts
    else:
        base = Path(root).absolute()
        if '..' in base.parts:
            raise ValueError('源目录路径无效')
        fd = os.open(base.anchor, DIR_FLAGS)
        parts = (*base.parts[1:], *path.parts)
    try:
        for part in parts[:-1]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        file_fd = os.open(parts[-1], FILE_FLAGS, dir_fd=fd)
        try:
            yield file_fd
        finally:
            os.close(file_fd)
    finally:
        os.close(fd)


def _check_file(fd, expected):
    """校验普通文件及预览记录的设备、节点、长度和修改时间。"""
    st = os.fstat(fd)
    actual = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    if (not stat.S_ISREG(st.st_mode) or actual != tuple(expected[k] for k in IDENTITY)
            or expected.get('ctime_ns', st.st_ctime_ns) != st.st_ctime_ns):
        raise ValueError('源文件身份已变化')
    return st.st_ctime_ns


def source_ctime_ns(root, rel, expected):
    """逐级核实普通文件后读取状态变更时间，仅用于确认重复来源的摘要缓存。"""
    with _open_source(root, rel) as fd:
        return _check_file(fd, expected)


def sha256_source(root, rel, expected, cancelled=None):
    """分块读取指定身份的文件，返回 SHA256，结束前重新验证路径和文件。"""
    digest = hashlib.sha256()
    with _open_source(root, rel) as fd:
        expected = dict(expected, ctime_ns=_check_file(fd, expected))
        while True:
            if cancelled and cancelled():
                raise InterruptedError('扫描已取消')
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            digest.update(block)
        _check_file(fd, expected)
        with _open_source(root, rel) as live:
            _check_file(live, expected)
    return digest.hexdigest()


def find_duplicates(items, previous, records, source, task, natural, published):
    """复用仍有效的登记，按范围和大小仅对可能相同的源文件分组计算摘要。"""
    by_rel = {item.row['rel']: item for item in items}
    by_uid = {p['canonical_uid']: p for p in previous if p.get('canonical_uid') and published(p)}
    current = {id(item.prior): item for item in items if item.prior is not None}

    def scope(row):
        return () if task.get('duplicate_scope') == 'task' else (row['show'], row['season'])

    aliases, digests = {}, {}
    unconfirmed = set()

    def read_hash(item):
        if item not in digests:
            try:
                expected = dict(signature(item.row), ctime_ns=item.ctime_ns)
                digests[item] = sha256_source(source, item.row['rel'], expected, task.get('_cancelled'))
            except InterruptedError:
                raise
            except (ValueError, OSError) as exc:
                item.blockers.append(f'无法确认视频 SHA256，请重新扫描：{exc}')
                digests[item] = None
        return digests[item]

    for record in records:
        item = by_rel.get(record['rel'])
        if not item or item.blockers or published(item.prior) or record.get('source_root') != str(source):
            continue
        pin = by_uid.get(record.get('canonical_uid'))
        main = current.get(id(pin)) if pin is not None else None
        canonical = main.row if main else pin
        if canonical and scope(item.row) != scope(canonical) and any(
                key in item.decision and item.decision[key] not in (record.get(key), canonical[key])
                for key in ('show', 'season')):
            continue
        digest = record.get('sha256')
        if not re.fullmatch('[0-9a-f]{64}', digest or ''):
            unconfirmed.add(item)
            continue
        usable_main = main and not main.decision.get('skip') and not main.blockers
        old_pin = (pin and signature(pin) == record.get('canonical_sig')
                   and pin.get('source_root') in (None, '', str(source))
                   and not (pin.get('decision') or {}).get('skip'))
        stable_main = usable_main and not main.changed and main.ctime_ns == record.get('canonical_ctime_ns')
        if old_pin and not main and record.get('canonical_ctime_ns') is not None:
            # 发现阶段也会排除链接和无法探测的视频，它们不能当成“源确实缺失”。
            try:
                source_ctime_ns(source, pin['rel'], record['canonical_sig'])
            except FileNotFoundError:
                stable_main = True
            except (OSError, ValueError):
                pass
        if (old_pin and stable_main and pin.get('target_identity')
                and pin['target_identity'] == record.get('canonical_target_sig')
                and signature(item.row) == record.get('source_sig')
                and item.ctime_ns == record.get('source_ctime_ns')):
            aliases[item] = (canonical, digest, True)
            if main:
                digests[main] = digest
            continue

        # 记录失效后重新读源；仅当确认副本已变为另一内容时解除旧关系。
        if item.row['size'] != record['source_sig']['size']:
            continue
        alias_hash = read_hash(item)
        same_size = usable_main and main.row['size'] == item.row['size']
        main_hash = read_hash(main) if same_size else None
        if old_pin and main_hash and not main.changed and main_hash != digest:
            main.blockers.append('已登记主片 SHA256 与当前源内容不同，请核对已发布映射')
        if alias_hash == digest:
            if usable_main and main_hash == digest and not main.blockers:
                aliases[item] = (canonical, digest, False)
            else:
                unconfirmed.add(item)

    groups = defaultdict(list)
    for item in items:
        if item not in aliases and not item.blockers:
            groups[scope(item.row), item.row['size']].append(item)

    def priority(item):
        suffix = bool(re.search(r'[（(]\s*[0-9]+\s*[)）]$', item.stem))
        confirmed_pin = published(item.prior) and not item.changed and bool(item.prior.get('target_identity'))
        return (not confirmed_pin, not published(item.prior), 'episode' not in item.decision,
                suffix, natural(item.row['rel']), item.row['rel'])

    for members in groups.values():
        if len(members) < 2 or all(published(item.prior) for item in members):
            continue
        by_hash = defaultdict(list)
        for item in members:
            digest = read_hash(item)
            if digest:
                by_hash[digest].append(item)
        for digest, matches in by_hash.items():
            candidates = [item for item in matches if not item.decision.get('skip') and item not in unconfirmed]
            if len(matches) < 2 or not candidates:
                continue
            requested = {item.decision['episode'] for item in candidates if 'episode' in item.decision}
            if len(requested) > 1 and not any(published(item.prior) for item in candidates):
                for item in matches:
                    item.blockers.append('SHA256 相同的源文件指定了不同的人工集号，请核对设置')
                continue
            main = min(candidates, key=priority)
            for item in matches:
                if item is not main and not published(item.prior):
                    aliases[item] = (main.row, digest, False)
    for item in unconfirmed - aliases.keys():
        item.blockers.append('原重复来源的对应分集缺失或身份已变化，请核对登记')
    return aliases


def apply_duplicate_rows(aliases):
    """在最终集号和目标确定后生成重复来源行，保留重复源自身的文件身份。"""
    for alias, (canonical, digest, registered) in aliases.items():
        same_destination = (not canonical.get('previous_dest') or
                            canonical['previous_dest'] == canonical['dest'])
        registered = registered and same_destination and canonical.get('status') == 'existing'
        status = canonical.get('status')
        blocked = status not in ('ready', 'existing')
        if blocked:
            reason = 'SHA256 相同，对应主片尚待核对，暂不登记'
        else:
            reason = 'SHA256 相同，已登记到同一分集' if registered else 'SHA256 相同，待对应分集确认后登记'
        alias.row.update({key: canonical[key] for key in ('show', 'season', 'episode', 'dest')})
        alias.row['season_name'] = canonical.get('season_name') or alias.row['season_name']
        alias.row.update(status='duplicate', reason=reason, estimate_bytes=0, duplicate_of=canonical['rel'],
                         duplicate_identity=signature(canonical), sha256=digest, duplicate_registered=registered,
                         duplicate_blocked=blocked, duplicate_canonical_status=status)
        yield alias.row
