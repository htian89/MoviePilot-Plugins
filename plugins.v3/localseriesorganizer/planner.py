"""Read-only local series discovery, stable numbering and destination preview."""

import json
import os
import re
import stat
import subprocess
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

MODERN = {'.mp4', '.mkv', '.m4v', '.mov', '.webm', '.ts', '.m2ts', '.mts'}
LEGACY = {'.avi', '.dat', '.vob', '.rm', '.rmvb', '.flv', '.wmv', '.asf', '.mpg',
          '.mpeg', '.mpe', '.m1v', '.m2v', '.3gp', '.3g2', '.ogm', '.f4v', '.divx'}
DEFAULT_EXTENSIONS = sorted(MODERN | LEGACY)
DISC = {'.iso', '.img', '.nrg', '.mdf', '.mds', '.ccd', '.cue', '.bin', '.cdi'}
IGNORED_DIRS = {'@eadir', '#recycle', '$recycle.bin', 'system volume information',
                '@recycle', '@recyclebin', 'lost+found', '__macosx'}
NONVIDEO = {'.mp3', '.m4a', '.aac', '.wav', '.flac', '.ape', '.ogg', '.wma', '.pdf',
            '.doc', '.docx', '.ppt', '.pptx', '.xls', '.xlsx', '.txt', '.jpg', '.png',
            '.srt', '.ass', '.nfo', '.part', '.tmp', '.crdownload', '.downloading'}
CN = '零〇一二两三四五六七八九十百千万'
NUM = rf'[0-9{CN}]+'
EXPLICIT = re.compile(
    rf'(?<![a-z0-9])s(?P<season>\d+)\s*[-_. ]?\s*e(?P<se>\d+)'
    rf'|(?<![a-z])(?:ep(?:isode)?|e)\s*[-_. ]?\s*(?P<ep>\d+)'
    rf'|第\s*(?P<cn>{NUM})\s*[讲集课节回章期话部]', re.I)
LEADING = re.compile(rf'^\s*(?:(?P<plain>{NUM})(?=$|[.、：:\s_\-—])|'
                     rf'[\[【(（]\s*(?P<bracket>{NUM})\s*[\]】)）])')
BRACKET = re.compile(rf'[\[【(]\s*({NUM})\s*[\]】)]')
SEASON = re.compile(rf'(?<![a-z0-9])(?:season|s)\s*(\d+)(?![a-z0-9])|第\s*({NUM})\s*季', re.I)
MULTI = re.compile(r'(?:e\d+\s*[-~至到&+]\s*(?:s\d+e|e)?\d+|e\d+\s*e\d+'
                   rf'|第?{NUM}\s*[-~至到&+]\s*第?{NUM}\s*[讲集课节]|合集|合订|合辑)', re.I)
PART = re.compile(r'(?<![a-z])(?:part|pt|cd|disc|disk)\s*[-_. ]?\s*\d+|分[片段]\s*\d+'
                  r'|[（(](?:上|中|下)[）)]|[上下][集篇]$', re.I)
RESOLUTION = re.compile(r'(?<![0-9])(?:360|480|576|720|1080|1440|2160|4320)[pi]|(?:4k|8k)(?!\w)', re.I)
SEP = ' \t-—_·.、:：'
IDENTITY = ('dev', 'ino', 'size', 'mtime_ns')


def normal(text):
    return unicodedata.normalize('NFKC', text).casefold()


def natural(text):
    return tuple((1, int(token)) if token.isdecimal() else (0, token)
                 for token in re.split(r'(\d+)', normal(text)) if token)


def ordered(values):
    return sorted(values, key=lambda value: (natural(value), value))


def number(value):
    if value.isdecimal():
        return int(value)
    digits = dict(zip('零〇一二两三四五六七八九', (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
    total = section = current = 0
    for char in value:
        if char.isdecimal() or char in digits:
            current = current * 10 + (int(char) if char.isdecimal() else digits[char])
        elif char == '万':
            total += (section + current or 1) * 10000
            section = current = 0
        else:
            section += (current or 1) * {'十': 10, '百': 100, '千': 1000}[char]
            current = 0
    return total + section + current


def season_number(name):
    match = SEASON.search(normal(name))
    return number(match.group(1) or match.group(2)) if match else None


def display_component(text):
    normalized, offsets = normalized_offsets(text)
    match = LEADING.match(normalized)
    if match:
        trimmed = text[offsets[match.end() - 1] + 1:].lstrip(SEP)
        if trimmed:
            return trimmed
    return text


def normalized_offsets(text):
    # Keep a mapping to original characters, including compatibility ligatures.
    pieces = [unicodedata.normalize('NFKC', char).casefold() for char in text]
    return ''.join(pieces), [i for i, piece in enumerate(pieces) for _ in piece]


def ordinary_number(text, start, end, n):
    if 1900 <= n <= 2099 or (n in (360, 480, 576, 720, 1080, 1440, 2160, 4320) and
                             re.match(r'[pi]\b', text[end:])):
        return True
    if re.search(r'(?:v(?:er(?:sion)?)?|版本|年龄)\s*$', text[:start]):
        return True
    if re.match(r'\s*(?:[岁年月日个次种步人斤秒米连]|kg|km|hz|fps|bit|[kp]\b|版)', text[end:]):
        return True
    return bool(re.match(r'\d{4}[-./年]\d{1,2}[-./月]\d{1,2}', text[start:])
                or re.match(r'\d{8}(?!\d)', text[start:]) and 19000101 <= n <= 20991231)


@dataclass(eq=False)
class Entry:
    row: dict
    folder: str
    group_path: str
    stem: str
    problems: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    candidates: list = field(default_factory=list)
    implicit: tuple = ()
    numbered_title: str = ''
    marker: str = ''
    file_season: int | None = None
    lead: bool = False
    multiple: bool = False
    prior: dict | None = None
    decision: dict = field(default_factory=dict)
    pinned: bool = False
    changed: bool = False


def recognize(item):
    text, offsets = normalized_offsets(item.stem)
    matches = []
    for m in EXPLICIT.finditer(text):
        val = m['se'] or m['ep'] or m['cn']
        matches.append((m.start(), m.end(), number(val)))
        if m['season'] is not None:
            item.file_season = int(m['season'])
    first = LEADING.match(text)
    if first:
        val = number(first['plain'] or first['bracket'])
        if not ordinary_number(text, first.start(), first.end(), val):
            item.lead = True
            matches.append((first.start(), first.end(), val))
    for m in BRACKET.finditer(text):
        val = number(m[1])
        if not ordinary_number(text, m.start(), m.end(), val):
            matches.append((m.start(), m.end(), val))
    for begin, end, n in sorted(set(matches)):
        start, stop = offsets[begin], offsets[end - 1] + 1
        item.candidates.append((n, start, stop))
    if not item.candidates:
        # A bare number becomes an ordinal only with a repeating prefix/suffix.
        numbers = list(re.finditer(r'\d+', text))
        if len(numbers) == 1:
            m = numbers[0]
            n = int(m[0])
            if text[:m.start()].strip(SEP) and not ordinary_number(text, m.start(), m.end(), n):
                item.implicit = (text[:m.start()], text[m.end():], n, offsets[m.start()], offsets[m.end() - 1] + 1)
    if MULTI.search(text):
        item.problems.append('疑似多集合一')
    if PART.search(text):
        item.problems.append('疑似分片或分集的不同部分')


def recognize_group(items):
    patterns = defaultdict(set)
    variants = defaultdict(list)
    for item in items:
        recognize(item)
        if item.implicit:
            prefix, suffix, n, _, _ = item.implicit
            patterns[prefix, suffix].add(n)
        text = normal(item.stem)
        if RESOLUTION.search(text):
            variants[RESOLUTION.sub('', text).strip(SEP)].append(item)
    for siblings in variants.values():
        if len(siblings) > 1:
            for item in siblings:
                item.problems.append('疑似同名清晰度版本')
    leading = [item.candidates[0][0] for item in items if item.lead and item.candidates]
    reliable_lead = len(leading) == len(items) > 1 and len(set(leading)) == len(items)
    for item in items:
        if item.implicit:
            prefix, suffix, n, start, end = item.implicit
            if len(patterns[prefix, suffix]) > 1:
                item.candidates.append((n, start, end))
        item.numbered_title = item.stem
        if not item.candidates:
            continue
        n, start, end = item.candidates[0]
        item.row['original'] = n
        item.marker = item.stem[start:end]
        item.multiple = len({candidate[0] for candidate in item.candidates}) > 1
        if item.multiple:
            if not (reliable_lead and item.lead):
                item.problems.append('存在多个疑似编号：' + '、'.join(str(c[0]) for c in item.candidates))
        else:
            before = item.stem[:start].rstrip(SEP)
            after = item.stem[end:].lstrip(SEP)
            item.numbered_title = ' '.join(part for part in (before, after) if part)


def check_cancel(task):
    callback = task.get('_cancelled')
    if callback and callback():
        raise InterruptedError('扫描已取消')


def probe(path, task):
    args = ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-probesize', '5000000',
            '-analyzeduration', '5000000', '-show_entries',
            'stream=codec_type,codec_name:stream_disposition=attached_pic:format=duration',
            '-of', 'json', str(path)]
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            try:
                deadline = time.monotonic() + 15
                while True:
                    check_cancel(task)
                    try:
                        data, _ = process.communicate(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
            if process.returncode:
                return {}, 'ffprobe 无法读取媒体信息'
        info = json.loads(data)
        streams = info.get('streams', [])
        if not any(s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')
                   for s in streams):
            return {}, 'ffprobe 未发现非封面视频流'
        return info, ''
    except InterruptedError:
        raise
    except FileNotFoundError:
        return {}, '缺少 ffprobe，无法确认视频流'
    except subprocess.TimeoutExpired:
        return {}, 'ffprobe 探测超时'
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return {}, 'ffprobe 无法读取媒体信息'


def base_entry(rel, st, task):
    parts = Path(rel).parts
    folder = parts[1] if len(parts) >= 3 else ''
    group_path = '/'.join(parts[2:-1])
    group = ' / '.join(display_component(p) for p in parts[2:-1])
    stem = Path(rel).stem
    row = dict(rel=rel, dest='', show=parts[0] if len(parts) >= 2 else task.get('root_show') or '',
               season=0, episode=0, season_name=folder or '默认季', group=group, title=stem,
               original=None, action=task.get('transfer', 'link'), status='ready', reason='',
               size=st.st_size, mtime_ns=st.st_mtime_ns, dev=st.st_dev, ino=st.st_ino,
               estimate_bytes=0)
    return Entry(row, folder, group_path, stem)


def discover(task, source):
    extensions = task.get('extensions') or DEFAULT_EXTENSIONS
    if isinstance(extensions, str):
        extensions = re.split(r'[,，;；\s]+', extensions)
    extensions = {'.' + ext.strip().lower().lstrip('.') for ext in extensions if ext.strip()}
    counts = Counter()
    entries, excluded, warnings = [], [], []
    visited, relevant = set(), set()

    def add_skip(path, st, reason, kind):
        item = base_entry(path.relative_to(source).as_posix(), st, task)
        item.row.update(status='skipped', reason=reason)
        counts[kind] += 1
        excluded.append(item.row)

    def walk_error(error):
        raise ValueError(f'无法扫描目录：{error}') from error

    for root, dirs, files in os.walk(source, onerror=walk_error):
        check_cancel(task)
        directory = Path(root)
        visited.add(directory)
        allowed = []
        for name in ordered(dirs):
            path = directory / name
            if path.is_symlink() or name.startswith('.') or normal(name) in IGNORED_DIRS:
                counts['ignored_dirs'] += 1
            elif name.upper() in ('VIDEO_TS', 'BDMV'):
                add_skip(path, path.stat(), '完整光盘目录，需要单独导入', 'disc')
                relevant.update(path.parents)
            else:
                allowed.append(name)
        dirs[:] = allowed
        disc_stems = set()
        for name in ordered(files):
            check_cancel(task)
            path = directory / name
            try:
                st = path.lstat()
            except FileNotFoundError:
                warnings.append(f'扫描期间文件消失：{path.relative_to(source)}')
                continue
            if not stat.S_ISREG(st.st_mode) or name.startswith('.'):
                counts['ignored'] += 1
                continue
            ext = path.suffix.lower()
            if ext in DISC:
                key = normal(path.stem)
                if key not in disc_stems:
                    add_skip(path, st, '光盘镜像，需要单独导入', 'disc')
                    disc_stems.add(key)
                relevant.update(path.parents)
                continue
            if ext not in extensions or ext in NONVIDEO or re.search(r'\.(part|tmp|partial)\.', name, re.I):
                counts['nonvideo'] += 1
                continue
            item = base_entry(path.relative_to(source).as_posix(), st, task)
            mode = task.get('compat', 'original')
            if ext not in MODERN and mode in ('remux', 'transcode'):
                item.row['action'] = mode
            if ext in {'.dat', '.vob'} or ext not in DEFAULT_EXTENSIONS or item.row['action'] == 'transcode':
                info, reason = probe(path, task)
                if reason:
                    add_skip(path, st, reason, 'probe')
                    continue
                streams = info['streams']
                item.row['streams'] = [s.get('codec_type') for s in streams]
                duration = info.get('format', {}).get('duration')
                if duration is not None:
                    try:
                        item.row['duration'] = float(duration)
                    except (ValueError, TypeError):
                        pass
            if ext in ('.dat', '.vob') and item.row['action'] in ('link', 'copy', 'link_copy'):
                item.row['reason'] = '已确认视频流，建议换封装以提高播放器兼容性'
            entries.append(item)
            relevant.update(path.parents)
    counts['empty_dirs'] = len(visited - relevant - {source})
    return entries, excluded, counts, warnings


def identity(row):
    return tuple(row.get(k) for k in IDENTITY)


def published(prior):
    return prior is not None and prior.get('status') not in ('conflict', 'skipped')


def attach_history(items, previous):
    by_rel = {r['rel']: r for r in previous}
    present = {item.row['rel'] for item in items}
    by_identity = defaultdict(list)
    for prior in previous:
        if prior['rel'] not in present and prior.get('ino') and published(prior):
            by_identity[identity(prior)].append(prior)
    new_counts = Counter(identity(item.row) for item in items if item.row['rel'] not in by_rel)
    matched = set()
    for item in items:
        row = item.row
        prior = by_rel.get(row['rel'])
        if prior is None:
            options = by_identity[identity(row)]
            if len(options) == 1 and new_counts[identity(row)] == 1:
                prior = options[0]
            elif options:
                item.blockers.append('多个可能的源文件身份，须核实历史映射')
        if prior is not None:
            item.prior = prior
            matched.add(prior['rel'])
            if published(prior):
                row.update(previous_dest=prior['dest'], previous_rel=prior['rel'],
                           old_dest=prior['dest'], old_rel=prior['rel'],
                           previous_identity={k: prior.get(k) for k in IDENTITY})
                item.changed = identity(prior) != identity(row)
                if (item.changed and prior.get('modified_hardlink') and
                        (row['dev'], row['ino']) == (prior['dev'], prior['ino'])):
                    item.blockers.append('源与目标是同一硬链接，内容已被原地改写，请人工核对这两个路径')
                elif item.changed:
                    state = '目标产物尚待核实'
                    target = prior.get('target_identity')
                    if target:
                        state = ('目标硬链接仍指向旧文件' if (prior.get('dev'), prior.get('ino')) ==
                                 (target.get('dev'), target.get('ino')) and
                                 (row['dev'], row['ino']) != (target.get('dev'), target.get('ino'))
                                 else '目标产物已记录，执行时重新核实')
                    item.problems.append('同路径源文件已替换或内容变化；' + state)
    return [r for r in previous if r['rel'] not in matched]


def apply_decision(item, overrides):
    rel, prior = item.row['rel'], item.prior
    stored = (prior or {}).get('decision') or {}
    requested = overrides.get(rel, {})
    if not isinstance(requested, dict):
        item.blockers.append('人工设置格式无效')
        requested = {}
    # A previous review authorizes only the source version that was reviewed.
    stored = dict(stored)
    if item.changed:
        stored.pop('accept', None)
    decision = {**stored, **requested}
    for key in ('season', 'episode'):
        if key in decision:
            n = decision[key]
            if isinstance(n, str) and n.isdecimal() and len(n) <= 9:
                n = int(n)
            if type(n) is not int or n < (0 if key == 'season' else 1) or n > 999999999:
                item.blockers.append('人工季集号无效')
                decision.pop(key)
            else:
                decision[key] = n
    if 'show' in decision:
        show = decision['show']
        if not isinstance(show, str) or not show.strip() or re.search(r'[/\\\x00]', show) or show.strip() in {'.', '..'}:
            item.blockers.append('人工剧名无效')
            decision.pop('show')
        else:
            decision['show'] = show.strip()
    for key in ('accept', 'skip'):
        if key in decision and not isinstance(decision[key], bool):
            item.blockers.append('人工确认值无效')
            decision.pop(key)
    item.decision = decision
    if decision:
        item.row['decision'] = dict(decision)
    if 'show' in decision:
        item.row['show'] = decision['show']
    elif prior and prior.get('show'):
        item.row['show'] = prior['show']
    if not item.row['show']:
        item.blockers.append('缺少剧目录，请指定剧名')


def assign_seasons(items, previous):
    by_show = defaultdict(lambda: defaultdict(list))
    for item in items:
        by_show[item.row['show']][item.folder].append(item)
    for show, folders in by_show.items():
        old = [row for row in previous if row.get('show') == show and row.get('season') is not None]
        reserved = {row['season'] for row in old}
        mapping = {}
        for row in old:
            parts = Path(row['rel']).parts
            key = parts[1] if len(parts) >= 3 else ''
            if 'season' not in (row.get('decision') or {}):
                mapping.setdefault(key, row['season'])
        claims = defaultdict(list)
        for folder in ordered(folders):
            n = season_number(folder)
            if n is not None:
                claims[n].append(folder)
                reserved.add(n)
        for n, owners in claims.items():
            for owner in owners:
                mapping.setdefault(owner, n)
                if len(owners) > 1 or any(other != owner and v == n for other, v in mapping.items()):
                    for item in folders[owner]:
                        item.problems.append(f'多个目录使用同一季号 {n}')
        next_season = 1
        for folder in ordered(folders):
            if folder not in mapping:
                while next_season in reserved:
                    next_season += 1
                mapping[folder] = next_season
                reserved.add(next_season)
            for item in folders[folder]:
                pinned = (item.prior or {}).get('season', mapping[folder])
                item.row['season'] = item.decision.get('season', pinned)


def safe_component(text, max_bytes=170):
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', ' ', text)
    clean = re.sub(r'\s+', ' ', clean).strip(' .')
    clean = clean.encode('utf8')[:max_bytes].decode('utf8', errors='ignore').rstrip(' .')
    if re.fullmatch(r'(?i:con|nul|prn|aux|com[1-9]|lpt[1-9])(?:\..*)?', clean):
        clean = '_' + clean
    return clean or '未命名'


def destination(row):
    show = safe_component(row['show'], 100)
    action = row['action']
    suffix = {'remux': '.mkv', 'transcode': '.mp4'}.get(action) or Path(row['rel']).suffix.lower()
    prefix = f"{show} - S{row['season']:02d}E{row['episode']:02d} - "
    # Leave room for the thumbnail suffix and temporary sidecar publication.
    title = safe_component(row['title'].replace(' · ', ' '), max(32, 225 - len(prefix.encode('utf8'))))
    return f"{show}/Season {row['season']:02d}/{prefix}{title}{suffix}"


def numbered_order(item):
    n = item.row['original']
    return (natural(item.group_path), item.group_path, n is None, n or 0, natural(item.numbered_title),
            natural(item.row['rel']), item.row['rel'])


def assign_episodes(items, missing, reorder):
    groups = defaultdict(list)
    for item in items:
        groups[item.group_path].append(item)
    labels = Counter(members[0].row['group'] for members in groups.values())
    for path, members in groups.items():
        if labels[members[0].row['group']] > 1:
            for item in members:
                item.row['group'] = path.replace('/', ' / ')
        recognize_group(members)
    occurrences = defaultdict(list)
    for item in items:
        if item.row['original'] is not None:
            occurrences[item.row['original']].append(item)
        if item.file_season is not None and item.file_season != item.row['season']:
            item.problems.append(f"文件季号 {item.file_season} 与目录季号 {item.row['season']} 不同")
    cross_group = any(len({i.group_path for i in members}) > 1 for members in occurrences.values())
    for n, members in occurrences.items():
        frequency = Counter(i.group_path for i in members)
        for item in members:
            if frequency[item.group_path] > 1:
                item.problems.append(f'同一小课内原号 {n} 重复')
    if cross_group:
        ordered_items = sorted(items, key=numbered_order)
    else:
        ordered_items = sorted(items, key=lambda i: (natural(i.numbered_title), natural(i.row['rel']), i.row['rel']))
    occupied = set(missing)
    assigned = set()
    # Published numbers and quarantined reservations take precedence over requests for occupied slots.
    for item in ordered_items:
        row, prior = item.row, item.prior
        if not prior or reorder:
            continue
        if (row['show'], row['season']) != (prior['show'], prior['season']):
            continue
        n = prior['episode']
        if item.decision.get('episode', n) != n or not n:
            continue
        item.pinned = True
        row['episode'] = n
        occupied.add(n)
        assigned.add(item)
    for item in ordered_items:
        if item in assigned or 'episode' not in item.decision:
            continue
        n = item.decision['episode']
        if n in occupied:
            item.blockers.append(f'人工指定集号 {n} 已占用')
        else:
            item.row['episode'] = n
            occupied.add(n)
            assigned.add(item)
    incremental = bool(missing) or any(item.pinned for item in items)
    if not cross_group:
        for item in ordered_items:
            n = item.row['original']
            if item not in assigned and n is not None and n > 0 and n not in occupied:
                item.row['episode'] = n
                occupied.add(n)
                assigned.add(item)
    next_episode = max(occupied, default=0) + 1 if incremental or not cross_group else 1
    for item in ordered_items:
        row = item.row
        if item not in assigned:
            while next_episode in occupied:
                next_episode += 1
            row['episode'] = next_episode
            occupied.add(next_episode)
            next_episode += 1
        if item.multiple:
            title = item.stem
        elif cross_group:
            title = ' · '.join(s for s in (item.marker, item.numbered_title) if s)
        else:
            title = item.numbered_title
        if not item.numbered_title and not item.multiple:
            if not cross_group or not item.marker:
                title = f"第 {row['original'] or row['episode']} {'课' if row['group'] else '集'}"
        if row['group'] and (cross_group or not item.numbered_title):
            title = row['group'] + ' · ' + title
        row['title'] = title or item.stem
        prior = item.prior
        if item.pinned and published(prior):
            for key in ('title', 'dest', 'season_name'):
                row[key] = prior[key]
            row['action'] = prior.get('action', row['action'])
        else:
            row['dest'] = destination(row)


def inspect_dest(rows, target, previous, reorder):
    # Detect aliases on case-insensitive libraries even when the staging host is case-sensitive.
    owners = {r['dest']: r for r in previous if published(r) and r.get('dest')}
    show_names = defaultdict(set)
    for item in rows:
        show_names[normal(safe_component(item.row['show'], 100))].add(item.row['show'])
    listing = {}

    def aliases(directory):
        if directory not in listing:
            names = defaultdict(set)
            if directory.is_dir():
                for child in directory.iterdir():
                    names[normal(child.name)].add(child.name)
            listing[directory] = names
        return listing[directory]

    for item in rows:
        row = item.row
        if len(show_names[normal(safe_component(row['show'], 100))]) > 1:
            item.blockers.append('剧名清洗或大小写规范化后发生冲突')
        parts = Path(row['dest']).parts
        current = target
        for idx, part in enumerate(parts):
            names = aliases(current).get(normal(part), set())
            current = current / part
            if names - {part} or current.is_symlink():
                item.blockers.append('目标路径存在同名或符号链接冲突')
                break
            if not names:
                if idx == len(parts) - 1 and row['dest'] not in owners:
                    sidecar = current.with_suffix('.nfo')
                    if aliases(current.parent).get(normal(sidecar.name)):
                        item.blockers.append('目标同名 NFO 已存在且不属于清单')
                break
            if idx != len(parts) - 1:
                if not current.is_dir():
                    item.blockers.append('目标目录位置已由文件占用')
                    break
            else:
                owner = owners.get(row['dest'])
                if not current.is_file() or not owner or ('target_identity' in owner and not owner['target_identity']):
                    item.blockers.append('目标同名文件未获清单确认')
                elif owner is not item.prior and not reorder:
                    item.blockers.append('目标路径由其他清单条目占用')


def plan(task: dict, previous: list[dict], overrides: dict | None = None, reorder: bool = False) -> dict:
    """Build a deterministic preview without creating directories or changing the library."""
    if not task.get('source') or not task.get('target'):
        raise ValueError('需要填写源目录和目标目录')
    source = Path(task['source']).expanduser().resolve()
    target = Path(task['target']).expanduser().resolve()
    if source == target or source in target.parents or target in source.parents:
        raise ValueError('源目录与目标目录重叠')
    if not source.is_dir() or target.exists() and not target.is_dir():
        raise ValueError('源或目标目录无效')
    items, excluded, counts, warnings = discover(task, source)
    missing = attach_history(items, previous)
    for item in items:
        apply_decision(item, overrides or {})
    assign_seasons(items, previous)
    seasons = defaultdict(list)
    held = defaultdict(set)
    for prior in missing:
        held[prior['show'], prior['season']].add(prior['episode'])
    for item in items:
        seasons[item.row['show'], item.row['season']].append(item)
    for key, members in seasons.items():
        check_cancel(task)
        assign_episodes(members, held[key], reorder)
        largest = max(item.row['episode'] for item in members)
        if largest >= 1000:
            warnings.append(f'{key[0]} 第 {key[1]} 季含四位及以上集号（E1000 起，最大 E{largest}），请核对 Emby 入库及排序')
    inspect_dest(items, target, previous, reorder)
    rows = list(excluded)
    for item in items:
        row, prior = item.row, item.prior
        accepted = item.decision.get('accept') is True
        if item.decision.get('skip'):
            row.update(status='skipped', reason='人工跳过')
            counts['manual'] += 1
        elif item.blockers or item.problems and not accepted and not (item.pinned and published(prior) and not item.changed):
            reasons = item.blockers + item.problems
            row.update(status='conflict', reason='；'.join(dict.fromkeys(reasons)))
        elif published(prior) and prior['dest'] == row['dest'] and not item.changed and prior['rel'] == row['rel']:
            row.update(status='existing', reason='沿用已发布映射')
        elif item.changed and accepted:
            row['replace_confirmed'] = True
        if row['status'] == 'ready' and row['action'] != 'link':
            row['estimate_bytes'] = row['size']
        rows.append(row)
    seen = {row['rel'] for row in rows}
    for prior in missing:
        if prior['rel'] not in seen:
            rows.append(dict(prior, status='missing', reason='源文件缺失，保留映射', estimate_bytes=0))
    rows.sort(key=lambda r: (natural(r['show']), r['show'], r['season'], r['episode'],
                             natural(r['rel']), r['rel']))
    return dict(rows=rows, skipped=dict(counts), warnings=warnings,
                estimated_bytes=sum(r['estimate_bytes'] for r in rows))
