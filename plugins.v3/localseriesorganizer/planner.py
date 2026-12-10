"""Read-only local series discovery, stable numbering and destination preview."""

import json
import os
import re
import stat
import subprocess
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import ai_review, duplicates
from .naming import attachment_destination, attachment_prefix_conflicts, normal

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
SUBTITLES = {'.srt', '.ass', '.ssa', '.vtt', '.sub', '.idx', '.sup', '.smi'}
OTHER_VIDEO = {'.ogv', '.m2t', '.m2p', '.mpv', '.mpeg4', '.3gpp', '.3gpp2', '.wtv',
               '.dvr-ms', '.strm', '.bdmv', '.ifo', '.bup'}
IMAGE = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif', '.tif', '.tiff', '.avif'}
ART_STEM = re.compile(r'(?:^|[-_. ])(?:poster|thumb|banner|fanart|backdrop|clearart|clearlogo|'
                      r'landscape|logo|discart)\d*$')
PARTIAL_FILE = re.compile(r'\.(?:part|partial|tmp|crdownload|downloading|aria2|'
                          r'!qb|!ut|bc!)(?=\.|$)', re.I)
SYSTEM_FILES = {'thumbs.db', 'ehthumbs.db', 'desktop.ini', 'icon\r'}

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
                  r'|[上下][集篇]$', re.I)
TOPIC_PART = re.compile(r'\([上中下]\)')
LESSON = re.compile(rf'第\s*({NUM})\s*[讲课节]|[\[【]\s*({NUM})\s*[讲课节]\s*[\]】]')
RANGE_SEPARATOR = r'\s*[-–—~至到、和与及/+&]\s*'
LESSON_RANGE_START = re.compile(rf'{NUM}{RANGE_SEPARATOR}$')
LESSON_RANGE_END = re.compile(rf'^{RANGE_SEPARATOR}第?\s*{NUM}\s*(?:[讲课节]|$)')
LESSON_SEGMENT = re.compile(rf'(?:第\s*({NUM})\s*[讲课节]|(\d+))\s*[-–—]\s*(\d+)')
COURSE_RANGE = re.compile(r'(lesson\s*)?([0-9]{1,6})\s*[-~–—]\s*(lesson\s*)?([0-9]{1,6})')
COURSE_NUMERIC = re.compile(r'([0-9]{1,6})(?:\s*\(\s*([0-9]{1,6})\s*\))?')
COURSE_LESSON = re.compile(r'(?<![a-z0-9])lesson\s*([0-9]{1,6})(?![0-9])')
COURSE_SECTION = re.compile(rf'第\s*({NUM})\s*节$')
LESSON_DETAIL = re.compile(rf'(例题?|知识点|思考题|练习题?)\s*(?:({NUM})(?:\s*[-–—~至]\s*(?:\1)?\s*({NUM}))?)?')
RESOLUTION = re.compile(r'(?<![0-9])(?:360|480|576|720|1080|1440|2160|4320)[pi]|(?:4k|8k)(?!\w)', re.I)
SEP = ' \t-—_·.、:：'
IDENTITY = ('dev', 'ino', 'size', 'mtime_ns')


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
    ctime_ns: int | None = None


def extra_ordinals(text):
    """读取前置及括号编号，跳过年份、分辨率等不代表集号的数字。"""
    first = LEADING.match(text)
    if first:
        n = number(first['plain'] or first['bracket'])
        if not ordinary_number(text, first.start(), first.end(), n):
            yield first.start(), first.end(), n, True
    for match in BRACKET.finditer(text):
        n = number(match[1])
        if not ordinary_number(text, match.start(), match.end(), n):
            yield match.start(), match.end(), n, False


def recognize(item):
    text, offsets = normalized_offsets(item.stem)
    matches = []
    for m in EXPLICIT.finditer(text):
        val = m['se'] or m['ep'] or m['cn']
        matches.append((m.start(), m.end(), number(val)))
        if m['season'] is not None:
            item.file_season = int(m['season'])
    for begin, end, n, leading in extra_ordinals(text):
        matches.append((begin, end, n))
        if leading:
            item.lead = True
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


def lesson_context(items):
    """
    从同一目录的一组文件中读取唯一讲号和课程标题，用于交叉核对文件名。
    """
    parents = {Path(item.row['rel']).parent for item in items}
    if len(parents) != 1 or len(items) < 2:
        return None, ''
    return lesson_label(next(iter(parents)).name)


def lesson_label(name):
    """
    读取目录名中的单一讲号与标题，范围、合并讲次不作为排序锚点。
    """
    folder = normal(name)
    labels = list(LESSON.finditer(folder))
    if len(labels) != 1:
        return None, ''
    label = labels[0]
    suffix = folder[label.end():].lstrip(']】')
    if LESSON_RANGE_START.search(folder[:label.start()]) or LESSON_RANGE_END.match(suffix):
        return None, ''
    return number(label[1] or label[2]), suffix.lstrip(SEP)


def lesson_segment_numbers(stems, lesson):
    """
    同组文件均使用与目录相符的“讲号-片段号”时，以片段号作为原号。
    """
    if lesson is None:
        return {}
    segments = {}
    for item, stem in stems.items():
        match = LESSON_SEGMENT.fullmatch(stem)
        if not match or number(match[1] or match[2]) != lesson or int(match[3]) < 1:
            return {}
        segments[item] = int(match[3])
    return segments


def has_distinct_lesson_details(topic, stems):
    """
    核对共用标题后的知识点或例题范围，重叠编号、版本名及无法辨认的后缀仍需复核。
    """
    if not TOPIC_PART.search(topic) or not TOPIC_PART.sub('', topic).strip(SEP):
        return False
    intervals = []
    for stem in stems:
        if not stem.startswith(topic):
            return False
        detail = LESSON_DETAIL.fullmatch(stem[len(topic):].strip(SEP))
        if not detail:
            return False
        first = number(detail[2]) if detail[2] else 0
        last = number(detail[3]) if detail[3] else first
        if last < first:
            return False
        kind = {'例题': '例', '练习题': '练习'}.get(detail[1], detail[1])
        intervals.append((kind, first, last))
    intervals.sort()
    return all(a[0] != b[0] or a[2] < b[1] for a, b in zip(intervals, intervals[1:]))


def recognize_group(items):
    patterns = defaultdict(set)
    variants = defaultdict(list)
    stems = {item: normal(item.stem) for item in items}
    lesson, topic = lesson_context(items)
    segments = lesson_segment_numbers(stems, lesson)
    inherited_part = has_distinct_lesson_details(topic, stems.values())
    for item, text in stems.items():
        recognize(item)
        if segments:
            item.candidates = [(segments[item], 0, len(item.stem))]
        if item.implicit:
            prefix, suffix, n, _, _ = item.implicit
            patterns[prefix, suffix].add(n)
        if RESOLUTION.search(text):
            variants[RESOLUTION.sub('', text).strip(SEP)].append(item)
    for siblings in variants.values():
        if len(siblings) > 1:
            for item in siblings:
                item.problems.append('疑似同名清晰度版本')
    leading = [item.candidates[0][0] for item in items if item.lead and item.candidates]
    reliable_lead = len(leading) == len(items) > 1 and len(set(leading)) == len(items)
    for item, text in stems.items():
        part_text = text[len(topic):] if inherited_part else text
        independent_segment = lesson is not None and reliable_lead and not EXPLICIT.search(text)
        if PART.search(text) or (TOPIC_PART.search(part_text) and not independent_segment):
            item.problems.append('疑似分片或分集的不同部分')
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
               estimate_bytes=0, **source_identity(st))
    return Entry(row, folder, group_path, stem, ctime_ns=st.st_ctime_ns)


def source_identity(st):
    """
    记录普通文件的设备号、节点号、大小与修改时间，用于核对预览后的变更。
    """
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


def reserved_material(path):
    """
    保留字幕、元数据、媒体库封面、下载临时文件和系统生成的文件。
    """
    name = normal(path.name)
    suffix = path.suffix.lower()
    if (name in SYSTEM_FILES or name.startswith('~$') or name.endswith('~')
            or PARTIAL_FILE.search(name) or suffix in SUBTITLES or suffix == '.nfo'):
        return True
    stem = normal(path.stem)
    return suffix in IMAGE and (stem in {'cover', 'folder'} or ART_STEM.search(stem) is not None)


def video_extensions(task):
    """
    读取任务启用的视频扩展名，统一保留小写点号前缀。
    """
    extensions = task.get('extensions') or DEFAULT_EXTENSIONS
    if isinstance(extensions, str):
        extensions = re.split(r'[,，;；\s]+', extensions)
    return {'.' + ext.strip().lower().lstrip('.') for ext in extensions if ext.strip()}


def source_directory_kind(name):
    """
    区分常规目录、忽略目录和由整张光盘占用的目录。
    """
    if name.startswith('.') or normal(name) in IGNORED_DIRS:
        return 'ignored'
    if name.upper() in ('VIDEO_TS', 'BDMV'):
        return 'disc'
    return 'directory'


def in_source_dir(rel, name):
    """映射始终使用相对任务根目录的路径，目录边界不能只匹配名称前缀。"""
    return name is None or rel.startswith(name + '/')


def validate_directory_name(name):
    if (not isinstance(name, str) or not name or name in ('.', '..') or '/' in name
            or '\x00' in name or source_directory_kind(name) != 'directory'):
        raise ValueError('请选择源目录下可扫描的一级子目录')


def scan_directory(source, name):
    validate_directory_name(name)
    child = source / name
    if child.is_symlink() or not child.is_dir():
        raise ValueError('子目录已不存在或是符号链接，请刷新目录列表')
    return child


def source_file_kind(path, extensions):
    """
    按源文件名称区分待探测视频、资料、光盘和保留文件。
    """
    if path.name.startswith('.') or reserved_material(path):
        return 'ignored'
    ext = path.suffix.lower()
    if ext in DISC:
        return 'disc'
    if ext in extensions and ext not in NONVIDEO:
        return 'video'
    if ext in DEFAULT_EXTENSIONS or ext in OTHER_VIDEO or ext in extensions:
        return 'ignored'
    return 'material'


def download_owner(rel):
    name, slash, _ = rel.partition('/')
    return name if slash else ''


def download_blocked(rel, markers):
    return '' in markers or download_owner(rel) in markers


def qb_marker(directory, names):
    for name in names:
        if name.casefold().endswith('.!qb'):
            path = directory / name
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    return path
            except FileNotFoundError:
                continue
    return None


def root_qb_marker(source):
    with os.scandir(source) as entries:
        return qb_marker(source, (entry.name for entry in entries))


def walk_error(error):
    raise ValueError(f'无法扫描目录：{error}') from error


def metadata_directory(name):
    return normal(name) in IGNORED_DIRS or name.casefold() == 'eadir'


def nested_qb_marker(directory, task):
    # 下载器可能把未选文件放进 .unwanted。只读文件名，不跟随链接或进入 NAS 元数据目录。
    for root, dirs, files in os.walk(directory, onerror=walk_error, followlinks=False):
        check_cancel(task)
        dirs[:] = [name for name in dirs if not metadata_directory(name)]
        marker = qb_marker(Path(root), files)
        if marker:
            return marker
    return None


def publication_marker(task, rows):
    source = Path(task['source'])
    marker = root_qb_marker(source)
    if marker:
        return '', marker.relative_to(source).as_posix()
    for owner in sorted({download_owner(row['rel']) for row in rows} - {''}):
        marker = nested_qb_marker(scan_directory(source, owner), task)
        if marker:
            return owner, marker.relative_to(source).as_posix()
    return None


def discover(task, source):
    extensions = video_extensions(task)
    counts = Counter()
    entries, excluded, materials, warnings = [], [], [], []
    visited, relevant = set(), set()

    def add_skip(path, st, reason, kind):
        item = base_entry(path.relative_to(source).as_posix(), st, task)
        item.row.update(status='skipped', reason=reason)
        counts[kind] += 1
        excluded.append(item.row)

    markers = {}
    selected = task.get('_source_dir')
    walk = os.walk(source, onerror=walk_error)
    if selected is not None:
        start = scan_directory(source, selected)
        before = start.lstat()
        marker = root_qb_marker(source)
        if marker:
            markers[''] = marker.name
        # fwalk 不跟随扫描入口被临时替换的符号链接。
        walk = ((root, dirs, files) for root, dirs, files, _ in os.fwalk(start, onerror=walk_error))
    for root, dirs, files in walk:
        check_cancel(task)
        directory = Path(root)
        visited.add(directory)
        owner = directory.relative_to(source).parts[0] if directory != source else ''
        if '' in markers or owner in markers:
            dirs.clear()
            continue
        marker = qb_marker(directory, files)
        if marker:
            markers[owner] = marker.relative_to(source).as_posix()
            dirs.clear()
            continue
        allowed = []
        for name in ordered(dirs):
            path = directory / name
            kind = source_directory_kind(name)
            if owner and kind != 'directory' and not metadata_directory(name) and not path.is_symlink():
                marker = nested_qb_marker(path, task)
                if marker:
                    markers[owner] = marker.relative_to(source).as_posix()
                    break
            if path.is_symlink() or kind == 'ignored' or metadata_directory(name):
                counts['ignored_dirs'] += 1
            elif kind == 'disc':
                add_skip(path, path.stat(), '完整光盘目录，需要单独导入', 'disc')
                relevant.update(path.parents)
            else:
                allowed.append(name)
        if owner in markers:
            dirs.clear()
            continue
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
            kind = source_file_kind(path, extensions)
            if kind == 'ignored':
                counts['nonvideo'] += 1
                continue
            if kind == 'disc':
                key = normal(path.stem)
                if key not in disc_stems:
                    add_skip(path, st, '光盘镜像，需要单独导入', 'disc')
                    disc_stems.add(key)
                relevant.update(path.parents)
                continue
            if kind == 'material':
                materials.append(dict(rel=path.relative_to(source).as_posix(), **source_identity(st)))
                continue
            ext = path.suffix.lower()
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
    if selected is not None and (start not in visited or not os.path.samestat(before, start.lstat())):
        raise ValueError('子目录在扫描期间发生变化，请刷新目录后重试')
    counts['empty_dirs'] = len(visited - relevant - {source})
    if markers:
        entries = [item for item in entries if not download_blocked(item.row['rel'], markers)]
        excluded = [row for row in excluded if not download_blocked(row['rel'], markers)]
        materials = [row for row in materials if not download_blocked(row['rel'], markers)]
    return entries, excluded, materials, counts, warnings, ordered(p.name for p in visited if p.parent == source), markers


def identity(row):
    return tuple(row.get(k) for k in IDENTITY)


def published(prior):
    return prior is not None and prior.get('status') not in ('conflict', 'skipped')


def attach_history(items, previous, registered_aliases=None):
    registered_aliases = registered_aliases or set()
    by_rel = {r['rel']: r for r in previous}
    present = {item.row['rel'] for item in items}
    by_identity = defaultdict(list)
    for prior in previous:
        if prior['rel'] not in present and prior.get('ino') and published(prior):
            by_identity[identity(prior)].append(prior)
    new_counts = Counter(identity(item.row) for item in items if item.row['rel'] not in by_rel
                         and item.row['rel'] not in registered_aliases)
    matched = set()
    for item in items:
        row = item.row
        prior = by_rel.get(row['rel'])
        if prior is None and row['rel'] not in registered_aliases:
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
    if 'title' in decision:
        title = decision['title']
        if (not isinstance(title, str) or not title.strip() or len(title) > 512
                or re.search(r'[/\\\x00-\x1f\x7f]', title) or title.strip() in {'.', '..'}):
            item.blockers.append('人工标题无效')
            decision.pop('title')
        else:
            decision['title'] = title.strip()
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


def ranked_keys(ranker, kind, context, candidates):
    """
    仅接受原候选键的完整排列；空值与无效回复保留规则顺序，冻结会话错误交由调用方处理。
    """
    if len(candidates) < 2:
        return None
    result = ranker(kind, context, dict(candidates))
    if (isinstance(result, list) and len(result) == len(candidates)
            and all(isinstance(key, str) for key in result) and set(result) == set(candidates)):
        return result
    return None


def rank_implicit_seasons(show, folders, old, reorder, ranker):
    """
    只排列可独立移动的隐式季；手工、缺源、合并、拆分或改名过的映射继续占据原季号。
    """
    history = defaultdict(list)
    owners = defaultdict(set)
    for row in old:
        parts = Path(row['rel']).parts
        folder = parts[1] if len(parts) >= 3 else ''
        history[folder].append(row)
        owners[row['season']].add(folder)
    eligible = {}
    movable = set()
    for folder in ordered(folders):
        members = folders[folder]
        if (not folder or season_number(folder) is not None
                or any('season' in i.decision or i.decision.get('skip') or i.blockers or i.changed for i in members)):
            continue
        if any(m['season'] is not None for i in members for m in EXPLICIT.finditer(normal(i.stem))):
            continue
        prior = history[folder]
        tracked = [i for i in members if i.prior]
        if prior or tracked:
            if not reorder or not prior:
                continue
            old_season = prior[0]['season']
            if (old_season < 1 or owners[old_season] != {folder}
                    or any(r['season'] != old_season or not published(r) or 'season' in (r.get('decision') or {})
                           for r in prior)
                    or any(i.row['rel'] != i.prior['rel'] or i.prior['show'] != show for i in tracked)
                    or {i.row['rel'] for i in tracked} != {r['rel'] for r in prior}):
                continue
            movable.add(old_season)
        eligible[folder] = folder
    order = ranked_folders(ranker, 'season', (show,), eligible)
    if order is None:
        return {}
    reserved = set(owners) - movable
    for folder, members in folders.items():
        if folder not in eligible:
            reserved.update(i.row['season'] for i in members)
    slots = movable - reserved
    next_season = 1
    while len(slots) < len(order):
        if next_season not in reserved:
            slots.add(next_season)
        next_season += 1
    return dict(zip(order, sorted(slots)))


def textbook_season_numbers(folders):
    """整剧只有相互印证的年级教材和编外课程时，将明确年级用作季号。"""
    grades = {}
    for folder, members in folders.items():
        locations = [textbook_location(item) for item in members]
        if not all(locations):
            return {}
        if folder == '编外课程':
            if any(term != 2 for term, _, _ in locations):
                return {}
            continue
        match = re.fullmatch(rf'({NUM})年级(?:上下册)?', normal(folder))
        if not match:
            return {}
        grade = number(match[1])
        if (not 1 <= grade <= 12 or grade in grades.values()
                or any(term == 2 or inner != grade for term, inner, _ in locations)):
            return {}
        grades[folder] = grade
    if grades and '编外课程' in folders:
        grades['编外课程'] = max(grades.values()) + 1
    return grades


def apply_textbook_seasons(folders, desired, old, reorder):
    """只移动没有固定约束的整季，确保季号置换或新季分配均不占用受保护的映射。"""
    history = defaultdict(list)
    owners = defaultdict(set)
    for row in old:
        parts = Path(row['rel']).parts
        folder = parts[1] if len(parts) >= 3 else ''
        history[folder].append(row)
        owners[row['season']].add(folder)
    eligible = set()
    occupied = set()
    for folder in set(folders) | set(history):
        members, prior = folders.get(folder, ()), history[folder]
        current = {i.row['rel'] for i in members}
        if (members and (not prior or reorder) and not any(
                i.changed or i.blockers or 'season' in i.decision or i.decision.get('skip')
                or (i.prior and i.prior['rel'] != i.row['rel'])
                or any(m['season'] is not None for m in EXPLICIT.finditer(normal(i.stem))) for i in members)
                and not any(r['rel'] not in current or 'season' in (r.get('decision') or {}) for r in prior)
                and len({r['season'] for r in prior}) <= 1 and all(owners[r['season']] == {folder} for r in prior)):
            eligible.add(folder)
        else:
            occupied.update(r['season'] for r in prior)
            occupied.update(i.row['season'] for i in members)
    while blocked := {folder for folder in eligible if desired[folder] in occupied}:
        eligible -= blocked
        for folder in blocked:
            occupied.update(i.row['season'] for i in folders[folder])
            occupied.update(r['season'] for r in history[folder])
    for folder in eligible:
        for item in folders[folder]:
            item.row['season'] = desired[folder]


def assign_seasons(items, previous, reorder, ranker):
    by_show = defaultdict(lambda: defaultdict(list))
    for item in items:
        by_show[item.row['show']][item.folder].append(item)
    for show, folders in by_show.items():
        old = [row for row in previous if row.get('show') == show and row.get('season') is not None]
        reserved = {row['season'] for row in old}
        if ranker is not None:
            reserved.update(i.decision['season'] for members in folders.values()
                            for i in members if 'season' in i.decision)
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
        next_season = 1
        for folder in ordered(folders):
            if ranker is not None and all('season' in i.decision for i in folders[folder]):
                for item in folders[folder]:
                    item.row['season'] = item.decision['season']
                continue
            if folder not in mapping:
                while next_season in reserved:
                    next_season += 1
                mapping[folder] = next_season
                reserved.add(next_season)
            for item in folders[folder]:
                pinned = (item.prior or {}).get('season', mapping[folder])
                item.row['season'] = item.decision.get('season', pinned)
        textbook = textbook_season_numbers(folders)
        if textbook:
            apply_textbook_seasons(folders, textbook, old, reorder)
        elif ranker is not None:
            ranked = rank_implicit_seasons(show, folders, old, reorder, ranker)
            mapping.update(ranked)
            for folder, season in ranked.items():
                for item in folders[folder]:
                    item.row['season'] = season
        for n, owners in claims.items():
            for owner in owners:
                if len(owners) > 1 or any(other != owner and v == n for other, v in mapping.items()):
                    for item in folders[owner]:
                        item.problems.append(f'多个目录使用同一季号 {n}')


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


def group_ordinal(path):
    """
    读取小课目录的明确讲号或独立前置数字。
    """
    name = Path(path).name
    n, _ = lesson_label(name)
    if n is not None:
        return n
    text = normal(name)
    match = LEADING.match(text)
    if match:
        n = number(match['plain'] or match['bracket'])
        if not ordinary_number(text, match.start(), match.end(), n):
            return n
    return None


def ranked_folders(ranker, kind, context, labels):
    """
    仅在目录之间仍有歧义时请求排序；不同序号按数值递增，同号之间可采纳建议。
    """
    if len(labels) < 2:
        return None
    ordinals = {path: group_ordinal(path) for path in labels}
    numbered = {path: n for path, n in ordinals.items() if n is not None}
    if len(set(numbered.values())) == len(labels):
        return sorted(numbered, key=numbered.get)
    order = ranked_keys(ranker, kind, context, labels)
    if order is None:
        return None
    anchors = iter(sorted((path for path in order if path in numbered), key=numbered.get))
    return [next(anchors) if path in numbered else path for path in order]


def rank_pending_episodes(items, assigned, cross_group, ranker):
    """
    在待分配的位置中排序小课及其无号视频；保留已分配、明确原号、冲突和手工位置。
    """
    reviewed_groups = {i.group_path for i in items if i.row.get("ai_reviewed")}
    eligible = [i for i in items if i not in assigned and i.group_path not in reviewed_groups and not i.blockers and not i.problems
                and not i.decision.get('skip') and 'episode' not in i.decision
                and (cross_group or i.row['original'] is None)]
    if len(eligible) < 2:
        return items
    groups = defaultdict(list)
    for i in eligible:
        groups[i.group_path].append(i)
    first = eligible[0].row
    context = (first['show'], first['season_name'])
    labels = {path: groups[path][0].row['group'] or '默认小课' for path in ordered(groups)}
    group_order = ranked_folders(ranker, 'group', context, labels)
    ranked = [i for path in group_order for i in groups[path]] if group_order else eligible
    replacements = {}
    for path, members in groups.items():
        unknown = {i.row['rel']: i for i in members if i.row['original'] is None}
        candidates = {rel: i.stem for rel, i in unknown.items()}
        order = ranked_keys(ranker, 'episode', context + (labels[path],), candidates)
        if order:
            replacements.update(zip(unknown.values(), (unknown[key] for key in order)))
    next_item = iter(replacements.get(i, i) for i in ranked)
    eligible_set = set(eligible)
    return [next(next_item) if i in eligible_set else i for i in items]


def course_file_ordinal(stem):
    """从范围课程文件名读取课号和节号，整课用节号零，两种介绍排在第一课前。"""
    text = normal(stem).strip()
    if PART.search(text) or MULTI.search(text) or TOPIC_PART.search(text):
        return None
    if text in ('课程介绍', '自我介绍'):
        return 0, 0 if text == '课程介绍' else 1
    simple = COURSE_NUMERIC.fullmatch(text)
    if simple:
        lesson, section = int(simple[1]), int(simple[2] or 0)
        return (lesson, section) if lesson and (not simple[2] or section) else None
    match = COURSE_LESSON.search(text)
    if not match or not int(match[1]) or any(extra_ordinals(text)):
        return None
    tail = text[match.end():].strip()
    section = COURSE_SECTION.search(tail)
    title = tail[:section.start()] if section else tail
    # 多个课号、非末尾节号或另外的分片/合并标记仍交给常规核对。
    if (re.search(r'lesson\s*[0-9]', title) or EXPLICIT.search(text[:match.start()] + ' ' + title)
            or PART.search(title) or re.match(r'^[-~–—]\s*\d', title)
            or re.search(r'\(\s*\d+\s*\)$', title)):
        return None
    part = number(section[1]) if section else 0
    return (int(match[1]), part) if not section or part else None


TEXTBOOK_TERM = re.compile(rf'(?P<grade>{NUM})年级(?P<half>[上下])册')
TEXTBOOK_EXTRA = re.compile(rf'({NUM})年级编外课程[:：_ -]+(.+)')
TEXTBOOK_LESSON = re.compile(rf'第\s*({NUM})\s*[课讲]')
TEXTBOOK_PAIR = re.compile(rf'第\s*({NUM})\s*、\s*({NUM})\s*课')
TEXTBOOK_LABEL = re.compile(r'[（(【\[]\s*([上中下])\s*[）)】\]]|(?<=[)】\]])([上中下])$')
TEXTBOOK_PREFIX = re.compile(r'^\s*(?:(\d{1,5})(?=\s|[课件])\s*)?'
                             r'(?:课时\s*(\d+)\s*[_ -]*)?(?:(?:课件|件)\s*\d+\s*[_ -]*)?')
TEXTBOOK_VARIANT = re.compile(r'(?:原版|修复版|修订版|修正版|高清版|重制版|完整版|备选|备用|版本|字幕版|配音版|国语版|粤语版|英语版|日语版|[蓝藍]光|bdremux|\b(?:[hx]26[45]|avc|hevc|v[0-9]+)\b)', re.I)


@dataclass
class TextbookSession:
    """教材目录和文件名提供的学期、课号、课时与分节证据。"""

    term: int
    grade: int
    folder: str
    lesson: int | None
    lead: int | None
    hour: int | None
    stage: int | None
    subsection: int | None
    topic: str
    numbered_pair: bool


def textbook_location(item):
    """只在明确的教材册或按年级建立的编外课程目录内采用课时规则。"""
    parts = Path(item.group_path).parts
    if len(parts) not in (1, 2):
        return None
    first = normal(parts[0])
    term = TEXTBOOK_TERM.fullmatch(first)
    if term:
        return int(term['half'] == '下'), number(term['grade']), parts[1] if len(parts) == 2 else ''
    extra = TEXTBOOK_EXTRA.fullmatch(first)
    if extra and normal(item.folder) == '编外课程' and len(parts) == 1:
        return 2, number(extra[1]), parts[0]
    return None


def textbook_session(item, location):
    """从完整文件名读取课时位置，并记录不能自动决定的编号或文件版本。"""
    term, grade, folder = location
    text = re.sub(r'\.(?:mpg|mpeg|avi|mp4|wmv)$', '', normal(item.stem)).strip()
    parent = normal(folder)
    label = list(TEXTBOOK_LESSON.finditer(text))
    parent_labels = list(TEXTBOOK_LESSON.finditer(parent))
    prefix = TEXTBOOK_PREFIX.match(text)
    pairs = list(TEXTBOOK_PAIR.finditer(text))
    pair = pairs[0] if pairs else None
    lesson = number(label[0][1]) if label else None
    if parent_labels:
        parent_number = number(parent_labels[0][1])
        if lesson is not None and lesson != parent_number:
            item.problems.append('文件课号与所属课目录不同')
        lesson = parent_number
    if pair:
        lesson = number(pair[1])
    alternate_range = rf'第\s*{NUM}\s*(?:课|讲)?\s*(?:[/~至到及与和&+]\s*|、\s*第?){NUM}\s*[课讲]'
    if (len(label) > 1 or len(parent_labels) > 1 or len(pairs) > 1 or pair and number(pair[2]) != number(pair[1]) + 1
            or label and pair or MULTI.search(text) or MULTI.search(parent)
            or re.search(alternate_range, TEXTBOOK_PAIR.sub('', text)) or re.search(alternate_range, parent)
            or re.search('合并|连播|合讲', text)
            or any(m['se'] or m['ep'] or m[0][-1] not in '课讲' for m in EXPLICIT.finditer(text))):
        item.problems.append('疑似多集合一或含其他明确集号')
    if PART.search(text):
        item.problems.append('疑似分片或分集的不同部分')
    if TEXTBOOK_VARIANT.search(text) or RESOLUTION.search(text):
        item.problems.append('疑似同课的不同版本，请核对源文件')
    if re.search('破解失败|不能试听|下载失败|文件损坏', text):
        item.problems.append('文件名标为失败或不可用，请核对源文件')
    start = pair.end() if pair else label[0].end() if label else prefix.end()
    topic = text[start:].strip(SEP)
    marks = list(TEXTBOOK_LABEL.finditer(topic))
    stage = None
    subsection = None
    if marks:
        mark = marks[-1]
        symbol = mark[1] or mark[2]
        stage = '上中下'.index(symbol) + 1
        end = mark.end()
        tail = topic[end:].strip()
        inherited = any((m[1] or m[2]) == symbol for m in TEXTBOOK_LABEL.finditer(parent))
        sub = re.fullmatch(r'(?:\((\d+)\)|-(\d+))', tail) if inherited else None
        if sub:
            subsection = int(sub[1] or sub[2])
            end = len(topic)
        elif tail == '1' and prefix.end() and '课件' in prefix[0]:
            end = len(topic)
        elif tail and not re.fullmatch(r'(?:[-—]+[\u4e00-\u9fff]{2,4})+', tail):
            item.problems.append('课时分节后存在未识别的版本或片段标记')
        if len(marks) > 1:
            item.problems.append('课时标题包含多个分节标记')
        topic = topic[:mark.start()] + topic[end:]
    topic_key = re.sub(r'[\W_]+', '', topic)
    return TextbookSession(term, grade, folder, lesson, int(prefix[1]) if prefix[1] else None,
                           int(prefix[2]) if prefix[2] else None, stage, subsection, topic_key, bool(pair))


def check_textbook_siblings(members, evidence):
    """核对同一课内的课时标识；同节版本、整课混入分节和目录冲突均保留复核。"""
    units = [evidence[item] for item in members]
    stages = [u.stage for u in units]
    hours = [u.hour for u in units]
    suffixes = [u.subsection for u in units]
    distinct = len(members) > 1
    same_title = len({u.topic for u in units}) == 1
    complete_stages = all(stages) and len(set(stages)) == len(stages)
    complete_hours = all(hours) and len(set(hours)) == len(hours)
    inherited_sections = (all(suffixes) and len(set(stages)) == 1 and
                          set(suffixes) == set(range(1, len(members) + 1)))
    ordered_hours = [hour for stage, hour in sorted((s, h) for s, h in zip(stages, hours) if h and s)]
    hours_agree = ordered_hours == sorted(set(ordered_hours))
    reason = ''
    if any(u.numbered_pair for u in units):
        if (all(u.numbered_pair for u in units) and distinct and same_title and complete_stages and complete_hours
                and hours_agree and not any(item.problems for item in members)):
            reason = '课程顺序待核对：标题共用两个课号，但文件另有独立课时和分节'
        else:
            reason = '标题含有多个课号，请核对是否合并'
    elif len({u.folder for u in units}) > 1:
        reason = '不同课目录使用同一课号，请核对来源'
    elif distinct and any(stages):
        if not same_title or not (complete_stages or inherited_sections):
            reason = '同课分节名称不同、重复或与整课混用，请核对源文件'
        elif not hours_agree:
            reason = '明确课时重复或与上中下顺序冲突，请核对源文件'
    elif distinct and not complete_hours:
        reason = '同一课号未见独立课时，可能存在多个版本'
    if reason:
        for item in members:
            item.problems.append(reason)


def textbook_course_order(items):
    """以完整教材季为范围，先分上下册和课号，再以同课证据排列各次课时。"""
    locations = {item: textbook_location(item) for item in items}
    if not all(locations.values()):
        return None
    evidence = {item: textbook_session(item, location) for item, location in locations.items()}
    families = defaultdict(list)
    terms = defaultdict(list)
    for item, unit in evidence.items():
        item.row['original'] = unit.lesson
        item.numbered_title = item.stem
        term = unit.grade, unit.term
        family = unit.lesson if unit.lesson is not None else (unit.folder or unit.topic)
        families[term, family].append(item)
        terms[term].append(item)
    for members in families.values():
        check_textbook_siblings(members, evidence)
    result = []
    for term, members in sorted(terms.items()):
        def key(item):
            unit = evidence[item]
            return (unit.lesson is None, unit.lesson or 0, natural(unit.folder if unit.term == 2 else ''),
                    natural(unit.topic) if unit.lesson is None else (), unit.hour or unit.stage or 0,
                    unit.subsection or 0, natural(item.row['rel']), item.row['rel'])
        ordered_members = sorted(members, key=key)
        # 平铺学期有时遗漏文件内的课号。仅在整册前缀与全部已知课号相符时用它插入。
        if all(evidence[i].lead for i in members):
            by_lead = sorted(ordered_members, key=lambda i: evidence[i].lead)
            lessons = [evidence[i].lesson for i in by_lead if evidence[i].lesson is not None]
            positions = {item: index for index, item in enumerate(by_lead)}
            groups = (sorted(family, key=key) for (which, _), family in families.items() if which == term)
            if lessons == sorted(lessons) and all(
                    all(positions[a] < positions[b] for a, b in zip(group, group[1:])) for group in groups):
                ordered_members = by_lead
        result.extend(ordered_members)
    return result


def range_course_order(items):
    """整季均由范围小课和明确课号构成、且出现节次时，按文件中的课号与节次排序。"""
    textbook = textbook_course_order(items)
    if textbook is not None:
        return textbook
    for group in {item.group_path for item in items}:
        bounds = COURSE_RANGE.fullmatch(normal(group).strip())
        if not bounds:
            return None
        first_label, first, last_label, last = bounds.groups()
        low, high = int(first), int(last)
        if (bool(first_label) != bool(last_label) or not 0 < low <= high
                or (not first_label and 1900 <= low <= high <= 2099)):
            return None
    keys = {item: course_file_ordinal(item.stem) for item in items}
    if None in keys.values() or not any(lesson and section for lesson, section in keys.values()):
        return None
    counts = Counter(keys.values())
    split = {lesson for lesson, section in counts if lesson and section}
    for item, (lesson, section) in keys.items():
        item.row['original'] = lesson or None
        item.numbered_title = item.stem
        if counts[lesson, section] > 1:
            label = f'第 {lesson} 课' if lesson else item.stem
            if lesson and section:
                label += f'第 {section} 节'
            item.problems.append(f'{label}重复，请核对源文件')
        if lesson in split and (lesson, 0) in counts:
            item.problems.append(f'第 {lesson} 课同时存在整课与分节，请核对源文件')
    return sorted(items, key=lambda item: (keys[item], natural(item.row['rel']), item.row['rel']))


def ordinary_episode_order(items):
    """按一般剧集、单讲小节及各小课原号，确定待分配顺序。"""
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
    return ordered_items, cross_group


def transfer_unpublished_reservations(items, aliases, missing):
    """将同内容组最早的未发布保留号交给保留文件，避开其他来源的固定集号。"""
    by_row = {id(item.row): item for item in items}
    owners = defaultdict(set)
    for prior in missing:
        owners[prior['show'], prior['season'], prior['episode']].add(prior['rel'])
    for item in items:
        row, prior = item.row, item.prior
        if item not in aliases:
            n = item.decision.get('episode') or (prior or {}).get('episode')
            if n:
                owners[row['show'], row['season'], n].add(row['rel'])
    reservations = defaultdict(set)
    for alias, (canonical, _, _) in aliases.items():
        main = by_row.get(id(canonical))
        if not main or published(main.prior) or 'episode' in main.decision:
            continue
        for item in (alias, main):
            p = item.prior
            if (not p or published(p) or not p.get('episode') or 'episode' in (p.get('decision') or {})
                    or (p['show'], p['season']) != (canonical['show'], canonical['season'])):
                continue
            slot = (p['show'], p['season'], p['episode'])
            if not owners[slot] - {canonical['rel']}:
                reservations[main].add(p['episode'])
    for main, numbers in reservations.items():
        row = main.row
        for n in sorted(numbers):
            slot = row['show'], row['season'], n
            if not owners[slot] - {row['rel']}:
                prior = main.prior or dict(status='conflict', show=row['show'], season=row['season'])
                main.prior = dict(prior, episode=n)
                owners[slot].add(row['rel'])
                break


def assign_episodes(items, missing, reorder, ranker, *, preserve_titles=False):
    course = range_course_order(items)
    ordered_items, cross_group = (course, False) if course is not None else ordinary_episode_order(items)
    if ranker is not None:
        ordered_items = ai_review.reconcile(ordered_items, ranker, reorder)
    sequential = course is not None or cross_group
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
    if not sequential:
        for item in ordered_items:
            n = item.row['original']
            if item not in assigned and n is not None and n > 0 and n not in occupied:
                item.row['episode'] = n
                occupied.add(n)
                assigned.add(item)
    if ranker is not None and course is None:
        ordered_items = rank_pending_episodes(ordered_items, assigned, cross_group, ranker)
    if ranker is not None and not sequential:
        ai_review.allocate_before_anchors(ordered_items, assigned, occupied)
    next_episode = max(occupied, default=0) + 1 if incremental or not sequential else 1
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
        row['title'] = item.decision.get('title', title or item.stem)
        prior = item.prior
        if published(prior) and (item.pinned or (
                reorder and preserve_titles and row['show'] == prior['show']
                and row['episode'] == prior['episode'] and identity(row) == identity(prior))):
            row['title'] = item.decision.get('title', prior['title'])
            row['season_name'] = prior['season_name']
            row['action'] = prior.get('action', row['action'])
            if row['season'] == prior['season'] and row['title'] == prior['title']:
                row['dest'] = prior['dest']
                continue
        row['dest'] = destination(row)
    if ranker is not None:
        ai_review.validate_numbering(ordered_items)


def directory_aliases(directory, cache):
    """
    缓存目录中所有实际名称，检查大小写及 Unicode 规范化后的冲突。
    """
    if directory not in cache:
        names = defaultdict(set)
        if directory.is_dir():
            for child in directory.iterdir():
                names[normal(child.name)].add(child.name)
        cache[directory] = names
    return cache[directory]


def inspect_dest(rows, target, previous, reorder, listing):
    # Detect aliases on case-insensitive libraries even when the staging host is case-sensitive.
    owners = {r['dest']: r for r in previous if published(r) and r.get('dest')}
    show_names = defaultdict(set)
    for item in rows:
        show_names[normal(safe_component(item.row['show'], 100))].add(item.row['show'])
    for item in rows:
        row = item.row
        if len(show_names[normal(safe_component(row['show'], 100))]) > 1:
            item.blockers.append('剧名清洗或大小写规范化后发生冲突')
        parts = Path(row['dest']).parts
        current = target
        for idx, part in enumerate(parts):
            names = directory_aliases(current, listing).get(normal(part), set())
            current = current / part
            if names - {part} or current.is_symlink():
                item.blockers.append('目标路径存在同名或符号链接冲突')
                break
            if not names:
                if idx == len(parts) - 1 and row['dest'] not in owners:
                    sidecar = current.with_suffix('.nfo')
                    if directory_aliases(current.parent, listing).get(normal(sidecar.name)):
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


def inspect_attachment_target(target, attachment, prior, listing):
    """
    核对同一源附件的已登记目标，返回冲突原因和需要发布的数据量。
    """
    dest = target / attachment['dest']
    names = directory_aliases(dest.parent, listing).get(normal(dest.name), set())
    if not names:
        if 'previous_rel' in attachment:
            return '改名前登记的附件目标已缺失，请核对原映射', 0
        return '', attachment['size']
    if names != {dest.name}:
        return '目标已有大小写或 Unicode 同名冲突，请核对目标目录', 0
    if prior:
        try:
            st = dest.lstat()
        except FileNotFoundError:
            return '扫描时附件目标已变化，请重新扫描', 0
        if stat.S_ISREG(st.st_mode) and source_identity(st) == prior.get('target_identity'):
            return '', 0 if identity(prior) == identity(attachment) else attachment['size']
    return '已有未获清单确认或已修改的同名目标，请核对目标文件', 0


def source_path_missing(source, rel):
    """
    仅在源目录内确认原路径缺失，不穿过符号链接，也不把不可读取的路径认作缺失。
    """
    path = Path(rel)
    if path.is_absolute() or '..' in path.parts:
        return False
    current = source
    for part in path.parts:
        current = current / part
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                return False
        except FileNotFoundError:
            return True
        except OSError:
            return False
    return False


def match_attachment_move(row, attachment, owner, prior, missing_paths, unique_sources, source):
    """
    同集目录改名时只接续新旧清单中唯一、身份未变且位于两侧视频同目录的附件。
    """
    old_video, new_video = Path(owner['rel']), Path(row['rel'])
    old_rel, new_rel = Path(prior['rel']), Path(attachment['rel'])
    if (row.get('previous_rel') == owner['rel'] and identity(row) == identity(owner)
            and row['dest'] == owner['dest'] and old_video.parent != new_video.parent
            and source_path_missing(source, owner['rel']) and prior['rel'] in missing_paths
            and old_video.parent == old_rel.parent and new_video.parent == new_rel.parent
            and old_rel.name == new_rel.name and identity(prior) == identity(attachment)
            and identity(attachment) in unique_sources):
        attachment['previous_rel'] = prior['rel']
        return ''
    return f"原附件 {prior['rel']} 的归属或源身份未能唯一确认，请核对后重扫"


def assign_attachments(rows, materials, target, previous, listing, task, previous_standalone=()):
    """
    以物理源目录为界，将资料交给最终集号最小的可发布视频，并单独报告无法归属的资料。
    """
    anchors = {}
    for row in rows:
        if row['status'] in ('ready', 'existing'):
            folder = Path(row['rel']).parent
            rank = (row['episode'], row['season'], row['show'], row['rel'])
            if folder not in anchors or rank < anchors[folder][0]:
                anchors[folder] = (rank, row)
    source = Path(task['source']).expanduser().resolve()
    owned = {a['dest']: (row, a) for row in previous if published(row) for a in row.get('attachments', [])}
    known_sources = {a['rel'] for _, a in owned.values()}
    present = {m['rel'] for m in materials}
    missing_paths = {rel for rel in known_sources - present if source_path_missing(source, rel)}
    missing_signatures = {identity(a) for _, a in owned.values() if a['rel'] in missing_paths}
    old_counts = Counter(identity(a) for _, a in owned.values())
    current_counts = Counter(identity(m) for m in materials)
    unique_sources = {sig for sig, count in old_counts.items() if count == current_counts[sig] == 1}
    adopted = set()
    unassigned = []
    candidates = defaultdict(list)
    independent_sources = {m['rel'] for m in previous_standalone}
    current_identities = {m['rel']: identity(m) for m in materials}
    missing_independent = {identity(m) for m in previous_standalone
                           if current_identities.get(m['rel']) != identity(m)}
    for material in materials:
        check_cancel(task)
        rel = material['rel']
        anchor = anchors.get(Path(rel).parent)
        if anchor and rel not in independent_sources and identity(material) in missing_independent:
            unassigned.append(dict(rel=rel, reason='疑似历史独立资料更名，保留旧映射并等待确认'))
            continue
        if anchor and rel in independent_sources:
            unassigned.append(dict(rel=rel, reason='原独立资料已有清单映射，请先撤销原映射再改为分集附件'))
            continue
        if anchor:
            row = anchor[1]
            dest, reason = attachment_destination(Path(row['dest']), rel)
            if dest:
                candidates[normal(dest)].append((row, dict(material, dest=dest)))
                continue
        else:
            reason = '同目录无可发布的视频，保留源附件'
        unassigned.append(dict(rel=rel, reason=reason))
    for siblings in candidates.values():
        check_cancel(task)
        if len(siblings) > 1:
            unassigned.extend(dict(rel=a['rel'], reason='多个附件的目标名规范化后冲突，请区分源附件名后重扫')
                              for _, a in siblings)
            continue
        row, attachment = siblings[0]
        owner, prior = owned.get(attachment['dest'], (None, None))
        if prior and prior['rel'] != attachment['rel']:
            reason = match_attachment_move(row, attachment, owner, prior, missing_paths, unique_sources, source)
            if reason:
                unassigned.append(dict(rel=attachment['rel'], reason=reason))
                continue
        elif not prior and attachment['rel'] not in known_sources and identity(attachment) in missing_signatures:
            unassigned.append(dict(rel=attachment['rel'], reason='疑似历史附件移动，原目标或归属不同，请核对旧映射'))
            continue
        reason, size = inspect_attachment_target(target, attachment, prior, listing)
        if reason:
            unassigned.append(dict(rel=attachment['rel'], reason=reason))
            continue
        row.setdefault('attachments', []).append(attachment)
        if 'previous_rel' in attachment:
            adopted.add(attachment['previous_rel'])
        if task.get('transfer', 'link') != 'link':
            row['estimate_bytes'] += size
    for _, prior in owned.values():
        if prior['rel'] in missing_paths and prior['rel'] not in adopted:
            unassigned.append(dict(rel=prior['rel'], reason=f"已登记的源附件缺失，原目标按现状保留：{prior['dest']}"))
    return sorted(unassigned, key=lambda a: (natural(a['rel']), a['rel']))


def protect_standalone_seasons(rows, previous, standalone):
    """已登记的独立资料不能由季重排自动改变归属，也不能与新增的同名季目录混用。"""
    seasonal = {normal(str(Path(*Path(a['dest']).parts[:2]))) for a in standalone
                if a.get('season') is not None}
    parallel = {normal(str(Path(*Path(a['dest']).parts[:2]))) for a in standalone
                if a.get('season') is None and len(Path(a['dest']).parts) >= 3}
    old = {r['rel']: r for r in previous if published(r) and r.get('dest')}
    historical_shows = defaultdict(set)
    for asset in standalone:
        historical_shows[normal(Path(asset['dest']).parts[0])].add(asset['show'])
    blocked_shows = set()
    for row in rows:
        if row['status'] not in ('ready', 'existing'):
            continue
        prior = old.get(row.get('previous_rel') or row['rel'])
        new_dir = normal(str(Path(row['dest']).parent))
        if prior:
            old_dir = normal(str(Path(prior['dest']).parent))
            if old_dir != new_dir and ({old_dir, new_dir} & seasonal):
                blocked_shows.update((row['show'], prior['show']))
        # 清洗名相同但原剧名不同时，也不得将新视频混入旧独立资料剧目录。
        names = historical_shows.get(normal(Path(row['dest']).parts[0]), set())
        if new_dir in parallel or names - {row['show']}:
            blocked_shows.add(row['show'])
    for row in rows:
        if row['status'] in ('ready', 'existing') and row['show'] in blocked_shows:
            row.update(status='conflict', reason='剧季目录与已登记的独立资料归属冲突，请先撤销原独立资料映射再整理',
                       estimate_bytes=0)
    return blocked_shows


def assign_standalone(rows, materials, unassigned, previous, previous_standalone, target, listing, task, blocked_shows=()):
    """
    将没有同目录可发布视频的普通资料放入明确的季目录，或剧目录。

    保留相对于归属父目录的原始文件路径；历史映射发生归属变化、冲突或源缺失时
    仅报告问题，不产生第二份文件。此处仅计算预览，不创建目录。
    """
    source_ancestors, source_shows = defaultdict(set), defaultdict(set)
    target_shows = defaultdict(set)
    target_seasons = set()
    planned = {}
    # 目标路径的所有组件必须与其他计划一致，避免大小写、Unicode 及文件/目录别名。
    components = defaultdict(set)
    destinations = defaultdict(list)
    planned_dirs = set()

    def register(dest, owner=None):
        path = Path(dest)
        for depth in range(1, len(path.parts) + 1):
            prefix = str(Path(*path.parts[:depth]))
            components[normal(prefix)].add(prefix)
            if depth < len(path.parts):
                planned_dirs.add(normal(prefix))
        destinations[normal(str(path))].append(owner)

    for row in rows:
        if not row.get('dest') or not row.get('show'):
            continue
        rel, dest = Path(row['rel']), Path(row['dest'])
        target_shows[normal(dest.parts[0])].add(row['show'])
        parts = rel.parts
        if len(parts) >= 2:
            source_shows[parts[0]].add(row['show'])
        if row['status'] not in ('ready', 'existing') and not (
                row['status'] == 'missing' and row.get('target_identity')):
            continue
        if row.get('episode', 0) <= 0:
            continue
        target_seasons.add(normal(str(dest.parent)))
        for folder in rel.parents:
            if len(folder.parts) >= 2:
                source_ancestors[folder].add((row['show'], row['season'], str(dest.parent)))
        register(row['dest'])
        for asset in row.get('attachments', ()):
            register(asset['dest'])
    # 保留历史视频及附件的占用；已登记附件不得自动转换为独立资料。
    attached = {asset['rel']: asset for row in previous if published(row) for asset in row.get('attachments', ())}
    history = {asset['rel']: asset for asset in previous_standalone}
    historical_targets = defaultdict(set)
    for m in [*attached.values(), *previous_standalone]:
        historical_targets[normal(m['dest'])].add(m['rel'])
    by_rel = {m['rel']: m for m in materials}
    source = Path(task['source']).expanduser().resolve()
    missing_signatures = {identity(m) for rel, m in {**attached, **history}.items()
                          if rel not in by_rel or identity(by_rel[rel]) != identity(m)}
    for row in previous:
        if published(row) and row.get('dest') and row.get('show'):
            path = Path(row['dest'])
            target_shows[normal(path.parts[0])].add(row['show'])
            target_seasons.add(normal(str(path.parent)))
    for item in previous_standalone:
        target_shows[normal(Path(item['dest']).parts[0])].add(item['show'])
        if item.get('season') is not None:
            target_seasons.add(normal(str(Path(*Path(item['dest']).parts[:2]))))
    remaining = []

    for item in unassigned:
        check_cancel(task)
        rel = item['rel']
        if item['reason'] != '同目录无可发布的视频，保留源附件':
            remaining.append(item)
            continue
        if rel in attached:
            remaining.append(dict(rel=rel, reason='已登记为分集附件，保留原映射'))
            continue
        path = Path(rel)
        parts = path.parts
        show, season, folder, subpath = None, None, None, None
        for ancestor in path.parents:
            matches = source_ancestors.get(ancestor, ())
            if not matches:
                continue
            if len(matches) != 1:
                break
            # 同一源季内尽可能保留小课目录等中间层级，避免同名讲义目录被合并。
            candidate = next(iter(matches))
            if show is not None and candidate != (show, season, folder):
                break
            show, season, folder = candidate
            subpath = path.relative_to(ancestor)
        if show is None:
            if len(parts) >= 2:
                names = source_shows.get(parts[0], set())
                if len(names) > 1:
                    remaining.append(dict(rel=rel, reason='父目录对应多个剧，无法确定独立资料归属'))
                    continue
                show = next(iter(names)) if names else parts[0]
                subpath = Path(*parts[1:])
            elif task.get('root_show'):
                show, subpath = task['root_show'], path
            else:
                remaining.append(dict(rel=rel, reason='源根目录的资料没有对应剧，请设置根目录剧名'))
                continue
            folder = safe_component(show, 100)
        if show in blocked_shows:
            remaining.append(dict(rel=rel, reason='所属剧季重排或已登记资料目录存在冲突，保留原映射'))
            continue
        dest = Path(folder) / subpath
        if source_directory_kind(dest.parts[0]) != 'directory':
            remaining.append(dict(rel=rel, reason='清洗后的目标剧目录是系统或光盘保留目录，禁止写入'))
            continue
        if historical_targets.get(normal(str(dest)), set()) - {rel}:
            remaining.append(dict(rel=rel, reason='独立资料目标已由其他历史资料登记，保留原映射'))
            continue
        if season is None and len(dest.parts) >= 3 and normal(str(Path(*dest.parts[:2]))) in target_seasons:
            remaining.append(dict(rel=rel, reason='独立资料的原目录名与已知季目录冲突，请核对'))
            continue
        prior = history.get(rel)
        if not prior and identity(by_rel[rel]) in missing_signatures:
            remaining.append(dict(rel=rel, reason='疑似历史资料更名，保留原映射并等待确认'))
            continue
        if prior and (prior['dest'] != str(dest) or prior.get('show') != show or prior.get('season') != season):
            remaining.append(dict(rel=rel, reason=f"独立资料归属变化，保留原映射：{prior['dest']}"))
            continue
        if prior and (prior.get('source_root') and prior['source_root'] != str(source)
                      or identity(prior) != identity(by_rel[rel])):
            remaining.append(dict(rel=rel, reason='已登记独立资料的来源或文件身份已变化，请核对原映射'))
            continue
        if any(len(os.fsencode(part)) > 255 for part in dest.parts):
            remaining.append(dict(rel=rel, reason='独立资料原目录或文件名超过目标文件名长度上限'))
            continue
        asset = dict(by_rel[rel], dest=str(dest), show=show, season=season)
        planned[rel] = (asset, prior)
        target_shows[normal(dest.parts[0])].add(show)
        register(dest, rel)

    ready = []
    for rel, (asset, prior) in planned.items():
        check_cancel(task)
        dest = Path(asset['dest'])
        if len(target_shows[normal(dest.parts[0])]) != 1:
            remaining.append(dict(rel=rel, reason='独立资料所属剧名清洗或规范化后发生冲突'))
            continue
        reason = ''
        current = target
        for idx, part in enumerate(dest.parts):
            prefix = normal(str(Path(*dest.parts[:idx + 1])))
            names = directory_aliases(current, listing).get(normal(part), set())
            current = current / part
            if len(components[prefix]) != 1 or names - {part} or current.is_symlink():
                reason = '目标目录或文件存在同名、规范化或符号链接冲突'
                break
            if idx < len(dest.parts) - 1:
                if prefix in destinations or (names and not current.is_dir()):
                    reason = '目标目录位置已被文件占用'
                    break
            elif len(destinations[prefix]) != 1 or prefix in planned_dirs:
                reason = '独立资料与其他计划目标冲突'
                break
        if not reason and prior and not (target / dest).is_file():
            reason = '已登记的独立资料目标缺失，请核对原映射'
        if not reason:
            reason, size = inspect_attachment_target(target, asset, prior, listing)
        if reason:
            remaining.append(dict(rel=rel, reason=reason))
            continue
        ready.append(dict(asset, status='existing' if prior and not size else 'ready',
                          reason='沿用独立资料映射' if prior and not size else '',
                          estimate_bytes=size if task.get('transfer', 'link') != 'link' else 0))
    for rel, prior in history.items():
        if rel not in by_rel and in_source_dir(rel, task.get('_source_dir')):
            remaining.append(dict(rel=rel, reason=f"已登记的独立资料源文件缺失，保留原映射：{prior['dest']}"))
    return (sorted(ready, key=lambda a: (natural(a['rel']), a['rel'])),
            sorted(remaining, key=lambda a: (natural(a['rel']), a['rel'])))



def _scope_excluded_rows(excluded, items, overrides):
    """确定无法探测的源所属季；未知季的疑点必须在剧内所有执行范围中提示。"""
    locations = defaultdict(set)
    for item in items:
        parts = Path(item.row["rel"]).parts
        key = parts[:2] if len(parts) >= 3 else parts[:1]
        locations[key].add((item.row["show"], item.row["season"]))
    for row in excluded:
        parts = Path(row["rel"]).parts
        key = parts[:2] if len(parts) >= 3 else parts[:1]
        options = locations.get(key, set())
        if len(options) == 1:
            row["show"], row["season"] = next(iter(options))
        else:
            number = season_number(parts[1]) if len(parts) >= 3 else None
            if number is not None:
                row["season"] = number
            else:
                row["ai_scope_unknown"] = True
        if overrides.get(row["rel"], {}).get("skip") is True:
            row.update(decision={"skip": True}, ai_acknowledged=True)

def plan(task: dict, previous: list[dict], overrides: dict | None = None, reorder: bool = False,
         ranker: Callable[[str, tuple[str, ...], dict[str, str]], list[str] | None] | None = None,
         *, preserve_titles: bool = False, previous_standalone=(), previous_duplicates=()) -> dict:
    """
    根据源目录和已发布清单构建整理预览。

    :param task: 源目录、目标目录及整理选项。
    :param previous: 既有映射与保留项。
    :param overrides: 本次人工指定的剧名、季集号和复核决定。
    :param reorder: 是否明确请求重排已发布条目。
    :param ranker: 可选排序回调，接收候选类型、上下文标签和键到名称的映射，返回完整键排列。
    :param preserve_titles: 重排时沿用同剧、同集号且源文件身份未变的已发布标题和传输动作。
    :param previous_standalone: 已登记的独立资料映射。
    :param previous_duplicates: 已登记的源视频摘要及对应分集身份。
    :return: 包含视频、附件、独立资料、冲突及空间估计的预览。
    """
    if not task.get('source') or not task.get('target'):
        raise ValueError('需要填写源目录和目标目录')
    source = Path(task['source']).expanduser().resolve()
    target = Path(task['target']).expanduser().resolve()
    if source == target or source in target.parents or target in source.parents:
        raise ValueError('源目录与目标目录重叠')
    if not source.is_dir() or target.exists() and not target.is_dir():
        raise ValueError('源或目标目录无效')
    items, excluded, materials, counts, warnings, scanned_directories, markers = discover(task, source)
    previous_duplicates = [r for r in previous_duplicates if r.get('source_root') == str(source)]
    known_aliases = {(r['rel'], identity(r['source_sig'])) for r in previous_duplicates}
    preserved = {item.row['rel'] for item in items if (item.row['rel'], identity(item.row)) in known_aliases}
    directory = task.get('_source_dir')
    local_history, outside = [], []
    for row in previous:
        if in_source_dir(row['rel'], directory) and not download_blocked(row['rel'], markers):
            local_history.append(row)
        else:
            outside.append(row)
    missing = attach_history(items, local_history, preserved)
    for item in items:
        apply_decision(item, overrides or {})
    assign_seasons(items, previous, reorder, ranker)
    if ranker is not None:
        _scope_excluded_rows(excluded, items, overrides or {})
    aliases = duplicates.find_duplicates(items, local_history, previous_duplicates, source, task, natural, published)
    if aliases:
        if not reorder:
            transfer_unpublished_reservations(items, aliases, missing + outside)
        items = [item for item in items if item not in aliases]
    seasons = defaultdict(list)
    held = defaultdict(set)
    for prior in missing + outside:
        held[prior['show'], prior['season']].add(prior['episode'])
    for item in items:
        seasons[item.row['show'], item.row['season']].append(item)
    for key, members in seasons.items():
        check_cancel(task)
        assign_episodes(members, held[key], reorder, ranker, preserve_titles=preserve_titles)
        largest = max(item.row['episode'] for item in members)
        if largest >= 1000:
            warnings.append(f'{key[0]} 第 {key[1]} 季含四位及以上集号（E1000 起，最大 E{largest}），请核对 Emby 入库及排序')
    listing = {}
    inspect_dest(items, target, previous, reorder, listing)
    if outside:
        other_destinations = {normal(r['dest']) for r in outside if r.get('dest')}
        for item in items:
            if normal(item.row['dest']) in other_destinations:
                item.blockers.append('目标已有其他源目录的映射，请在全量扫描中核对')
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
    blocked_shows = protect_standalone_seasons(rows, previous, previous_standalone)
    publishing = [row for row in rows if row['status'] in ('ready', 'existing')]
    protected = attachment_prefix_conflicts(publishing, (r for r in previous if published(r)))
    for row in publishing:
        if row['rel'] in protected:
            row.update(status='conflict', reason=protected[row['rel']], estimate_bytes=0)
    rows.extend(duplicates.apply_duplicate_rows(aliases))
    seen = {row['rel'] for row in rows}
    for prior in missing:
        if prior['rel'] not in seen:
            row = dict(prior, status='missing', reason='源文件缺失，保留映射', estimate_bytes=0)
            if ranker is not None and (overrides or {}).get(prior['rel'], {}).get('skip') is True:
                row.update(decision={"skip": True}, ai_acknowledged=True)
            row.pop('attachments', None)
            rows.append(row)
    rows.sort(key=lambda r: (natural(r['show']), r['show'], r['season'], r['episode'],
                             natural(r['rel']), r['rel']))
    unassigned = assign_attachments(rows, materials, target, local_history, listing, task, previous_standalone)
    standalone, unassigned = assign_standalone(rows, materials, unassigned, previous, previous_standalone,
                                               target, listing, task, blocked_shows)
    if markers:
        unassigned = [row for row in unassigned if not download_blocked(row['rel'], markers)]
    return dict(rows=rows, skipped=dict(counts), warnings=warnings, unassigned_attachments=unassigned,
                download_markers=markers,
                scanned_directories=scanned_directories,
                standalone_files=standalone,
                estimated_bytes=sum(r['estimate_bytes'] for r in rows) + sum(a['estimate_bytes'] for a in standalone))
