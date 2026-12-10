import re
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.plugins.localseriesorganizer import planner


def plan(task, previous=(), **kwargs):
    return planner.plan(task, list(previous), **kwargs)


@pytest.fixture
def task(tmp_path):
    source = tmp_path / 'input'
    source.mkdir()
    return dict(id='demo', name='样例', source=str(source), target=str(tmp_path / 'output'),
                transfer='link', compat='original', extensions=[])


def put(task, *names):
    for name in names:
        path = Path(task['source']) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.fsencode(name))


def by_rel(result):
    return {row['rel']: row for row in result['rows']}


def test_directory_interpretation_and_explicit_season_priority(task):
    names = ['专题/第一季/第一讲 演示.mp4', '专题/散集.mp4', '专题/选修2/A/B/1.mp4',
             '专题/选修10/演示.mp4', '专题/Season 7/S02E99 示范.mkv', '根目录视频.mp4',
             '资料/章节/笔记.pdf', '专题/@eaDir/不应入库.mp4']
    put(task, *reversed(names))
    result = plan(task)
    rows = by_rel(result)
    assert [rows[name]['season'] for name in names[:5]] == [1, 2, 3, 4, 7]
    assert rows[names[2]]['group'] and rows[names[2]]['title'].endswith('第 1 课')
    assert rows[names[4]]['status'] == 'conflict' and '2' in rows[names[4]]['reason']
    assert rows[names[5]]['status'] == 'conflict'
    assert names[-1] not in rows and result['skipped']['empty_dirs'] >= 1
    approved = by_rel(plan(task, overrides={names[5]: {'show': '根目录专题', 'accept': True}}))
    assert approved[names[5]]['dest'].startswith('根目录专题/Season 01/')
    assert approved[names[5]]['status'] == 'ready'


def test_original_numbers_natural_sort_title_and_ordinary_numbers(task):
    names = ['第十一讲 保留Case！', 'ＥＰ０３ 若干，标点', '2024 年回顾', '13连胜', '3岁入门',
             '10kg提重', '图示2 之后', '图示10 之前', '1080p素材', '第１０００课']
    files = ['专题/' + name + '.mp4' for name in names]
    put(task, *files)
    result = plan(task)
    rows = list(by_rel(result)[key] for key in files)
    assert [(r['episode'], r['title']) for r in rows[:2]] == [(11, '保留Case！'), (3, '若干，标点')]
    assert all(r['original'] is None and r['episode'] > 1000 for r in rows[2:-1])
    assert rows[6]['episode'] < rows[7]['episode']
    assert rows[-1]['episode'] == 1000 and 'S01E1000' in rows[-1]['dest']
    assert result['warnings'] and '1000' in ' '.join(result['warnings'])


def test_grouped_duplicates_preserve_original_markers_and_same_group_clashes(task):
    names = ['纸艺/阶段/10 进阶/第０５课 展开.mp4', '纸艺/阶段/02 入门/第０５课 对折.mp4',
             '纸艺/阶段/02 入门/第七课 压线.mp4', '纸艺/阶段/10 进阶/第七课 定形.mp4',
             '纸艺/阶段/10 进阶/第七课 备选.mp4']
    put(task, *names)
    rows = by_rel(plan(task))
    assert rows[names[1]]['title'] == '入门 · 第０５课 · 对折'
    assert rows[names[1]]['episode'] == 1 and rows[names[0]]['episode'] == 3
    assert rows[names[2]]['status'] == 'ready'
    assert {rows[key]['status'] for key in names[-2:]} == {'conflict'}
    assert sorted(r['episode'] for r in rows.values()) == list(range(1, 6))
    reviewed = by_rel(plan(task, overrides={names[-2]: {'accept': True}, names[-1]: {'skip': True}}))
    assert reviewed[names[-2]]['status'] == 'ready' and reviewed[names[-1]]['status'] == 'skipped'


def test_numbered_lesson_uses_segment_ordinals_across_groups(task):
    """目录讲号与文件名前缀一致时保留片段原号，并为不同小课接续编号。"""
    first = '课程/基础课/[第十二讲] 加法/'
    second = '课程/基础课/第十三讲 减法/'
    names = [first + '12-2.mp4', first + '第１２讲－１０.mp4',
             second + '13-1.flv', second + '13-2.mp4']
    put(task, *reversed(names))
    rows = by_rel(plan(task))
    assert [rows[n]['original'] for n in names] == [2, 10, 1, 2]
    assert all(rows[n]['status'] == 'ready' for n in names)
    assert rows[names[0]]['episode'] < rows[names[1]]['episode']
    assert len({rows[n]['dest'] for n in names}) == 4
    assert '１２讲－１０' in rows[names[1]]['title']


@pytest.mark.parametrize('folder,names', [
    ('第3讲', ['4-1.mp4', '4-2.mp4']),
    ('无讲号', ['3-1.mp4', '3-2.mp4']),
    ('第3讲', ['3-1.mp4', '第３讲－１.flv']),
    ('第3讲', ['3–1.mp4', '3–1.flv']),
    ('第3讲至第4讲', ['3-1.mp4', '3-2.mp4']),
    ('第3讲至4讲', ['3-1.mp4', '3-2.mp4']),
    ('第3至第4讲', ['4-1.mp4', '4-2.mp4']),
])
def test_ambiguous_lesson_segments_still_require_review(task, folder, names):
    """缺少唯一讲号、讲号不符或片段重号时保留冲突。"""
    put(task, *['课程/基础课/' + folder + '/' + name for name in names])
    assert {r['status'] for r in plan(task)['rows']} == {'conflict'}


def test_repeated_segment_and_previously_published_number(task):
    """同组重复的片段保留核对状态，升级识别规则后沿用已发布的编号及路径。"""
    prefix = '课程/基础课/第4讲 行程/'
    names = [prefix + n for n in ('4-1.mp4', '第4讲-1.flv', '4-2.mp4')]
    put(task, *names)
    rows = by_rel(plan(task))
    assert [rows[n]['status'] for n in names] == ['conflict', 'conflict', 'ready']
    previous = dict(rows[names[2]], original=4, episode=18, title='原有课程',
                    dest='课程/Season 01/课程 - S01E18 - 原有课程.mp4')
    restored = by_rel(plan(task, previous=[previous]))[names[2]]
    assert (restored['status'], restored['episode'], restored['dest']) == ('existing', 18, previous['dest'])


def test_course_topic_part_markers_use_sibling_and_folder_evidence(task):
    """唯一前置序号和继承自目录的课程标题可分别消除上下篇误判。"""
    numbered = '课程/基础课/第3讲 巧算/'
    inherited = '课程/基础课/[16讲] 奇偶分析（上）/'
    names = [numbered + '(1)例1（上）.mp4', numbered + '(2)例1（下）.mp4',
             inherited + '奇偶分析（上）例1-例2.flv', inherited + '奇偶分析（上）例3.flv',
             inherited + '奇偶分析（上）知识点.flv']
    put(task, *names)
    rows = by_rel(plan(task))
    assert all(rows[n]['status'] == 'ready' for n in names)
    assert all('上' in rows[n]['title'] or '下' in rows[n]['title'] for n in names)


def test_separate_part_and_duplicate_ordinals_remain_reviewable(task):
    """独立分片标记、重复前置序号和缺少讲号的文件仍需核对。"""
    names = ['课程/阶段/第5讲 课程（上）/课程（上）例1（下）.mp4',
             '课程/阶段/第5讲 课程（上）/课程（上）例2.mp4',
             '课程/阶段/第6讲 课程/(1)课题（上）.mp4',
             '课程/阶段/第6讲 课程/(1)课题（下）.mp4',
             '课程/阶段/第7讲 课程/(1)课题（上） Part 1.mp4',
             '课程/阶段/第7讲 课程/(2)课题（下） Part 2.mp4',
             '课程/阶段/无讲号/(1)样片（上）.mp4', '课程/阶段/无讲号/(2)样片（下）.mp4',
             '课程/阶段/第8讲 课程/(1) S01E03 访谈（上）.mp4',
             '课程/阶段/第8讲 课程/(2) S01E03 访谈（下）.mp4']
    put(task, *names)
    rows = by_rel(plan(task))
    for name in [names[0], *names[2:]]:
        assert rows[name]['status'] == 'conflict' and '分片' in rows[name]['reason']


@pytest.mark.parametrize('titles', [('v1', 'v2'), ('例1 v1', '例1 v2'), ('高清', '标清'),
                                    ('例1-例3', '例题2'), ('例2-1', '例3'), ('例1', '例01')])
def test_shared_lesson_title_alone_cannot_turn_versions_into_episodes(task, titles):
    """同一课程的多个版本仍需核对。"""
    put(task, *[f'课程/阶段/第3讲 奇偶（上）/奇偶（上） {title}.mp4' for title in titles])
    assert all(r['status'] == 'conflict' for r in plan(task)['rows'])


def test_consistent_numbered_titles_and_multiple_episode_markers(task):
    names = ['练习1', '练习4', '收尾6', 'S01E05E06 合集', '图册 1080p', '图册 720p', '总结 Part 1']
    keys = ['作品/' + name + '.mkv' for name in names]
    put(task, *keys)
    rows = by_rel(plan(task))
    assert [rows[key]['original'] for key in keys[:3]] == [1, 4, None]
    assert [rows[key]['status'] for key in keys[3:]] == ['conflict'] * 4
    put(task, '新课/16 第12课 文字.mp4')
    ambiguous = by_rel(plan(task))['新课/16 第12课 文字.mp4']
    assert ambiguous['status'] == 'conflict' and all(n in ambiguous['title'] for n in ['16', '第12课'])
    put(task, '新课/17 第20课 文字.mp4')
    consistent = by_rel(plan(task))['新课/16 第12课 文字.mp4']
    assert consistent['original'] == 16 and all(n in consistent['title'] for n in ['16', '第12课'])


def test_incremental_pins_renames_changes_gaps_and_reorder(task):
    old = '工坊/乙季/10 后组/EP07 测量.mp4'
    old2 = '工坊/乙季/10 后组/EP09 制作.mp4'
    put(task, old, old2)
    previous = plan(task)['rows']
    new = '工坊/乙季/02 前组/EP07 新增.mp4'
    put(task, new, '工坊/甲季/单集.mp4')
    rows = by_rel(plan(task, previous))
    assert [rows[n]['episode'] for n in (old, old2, new)] == [7, 9, 10]
    assert rows[new]['season'] == 1 and rows['工坊/甲季/单集.mp4']['season'] == 2
    reordered = by_rel(plan(task, previous, reorder=True))
    assert [reordered[n]['episode'] for n in (old, old2, new)] == [2, 3, 1]
    assert reordered[old]['old_dest'] == rows[old]['dest']
    moved = old.replace('测量', '已重命名')
    (Path(task['source']) / old).rename(Path(task['source']) / moved)
    changed = Path(task['source']) / old2
    changed.unlink()
    changed.write_bytes(b'different content')
    updated = by_rel(plan(task, previous))
    assert updated[moved]['episode'] == 7 and updated[moved]['dest'] == rows[old]['dest']
    assert updated[moved]['old_rel'] == old and updated[moved]['status'] in ('ready', 'existing')
    assert updated[old2]['status'] == 'conflict'
    approved = by_rel(plan(task, previous, overrides={old2: {'accept': True}}))
    assert approved[old2]['replace_confirmed'] and approved[old2]['status'] == 'ready'
    (Path(task['source']) / moved).unlink()
    assert by_rel(plan(task, previous))[old]['status'] == 'missing'


def test_skips_discs_unknown_non_video_and_symlinks(task):
    names = ['合集/光盘/VIDEO_TS/VTS_01_1.VOB', '合集/光盘/VIDEO_TS/VTS_01_2.VOB',
             '合集/镜像/碟片.iso', '合集/镜像/副盘.mdf', '合集/镜像/副盘.mds',
             '合集/第三季/损坏.DAT', '合集/第三季/document.pdf', '合集/第三季/partial.mp4.part']
    put(task, *names)
    os.symlink(Path(task['source']).parent, Path(task['source']) / 'outside')
    result = plan(task)
    assert result['skipped']['disc'] == 3
    rows = result['rows']
    assert not [r for r in rows if r['status'] == 'ready']
    dat = by_rel(result)[names[5]]
    assert dat['status'] == 'skipped' and dat['reason']
    assert all('VTS_01_' not in r['rel'] for r in rows)


def test_probe_legacy_media_and_estimate_conversion(task):
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg or not shutil.which('ffprobe'):
        pytest.skip('requires ffmpeg and ffprobe')
    key = '示例/第4课.dat'
    path = Path(task['source']) / key
    path.parent.mkdir()
    subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'color=s=48x48:r=25',
                    '-t', '0.2', '-c:v', 'mpeg1video', '-f', 'mpeg', str(path)], check=True)
    task['compat'] = 'remux'
    result = plan(task)
    row = by_rel(result)[key]
    assert row['status'] == 'ready' and row['action'] == 'remux' and row['dest'].endswith('.mkv')
    assert result['estimated_bytes'] > 0
    task['compat'] = 'transcode'
    row = by_rel(plan(task))[key]
    assert row['action'] == 'transcode' and row['dest'].endswith('.mp4')


def test_foreign_output_override_collision_and_escaping_paths(task):
    keys = ['作品/EP01 原片.mp4', '作品/EP02 新片.mp4']
    put(task, *keys)
    rows = by_rel(plan(task))
    owned = rows[keys[0]]
    target_file = Path(task['target']) / owned['dest']
    target_file.parent.mkdir(parents=True)
    target_file.write_bytes(b'unmanaged')
    collision = by_rel(plan(task, overrides={keys[0]: {'accept': True}}))
    assert collision[keys[0]]['status'] == 'conflict'
    altered = by_rel(plan(task, [owned], overrides={keys[1]: {'accept': True, 'episode': 1}}))
    assert altered[keys[1]]['status'] == 'conflict'
    invalid = by_rel(plan(task, overrides={keys[1]: {'show': '../escape', 'episode': -2, 'accept': True}}))
    assert invalid[keys[1]]['status'] == 'conflict'
    assert all('..' not in Path(r['dest']).parts for r in invalid.values())
    task['target'] = str(Path(task['source']) / 'bad')
    with pytest.raises(ValueError):
        plan(task)


def test_scan_cancellation_is_checked_while_collecting_files(task):
    put(task, *(f'练习/曲目{n}.mp4' for n in range(8)))
    callbacks = iter([False, False, True])
    task['_cancelled'] = lambda: next(callbacks, True)
    with pytest.raises(InterruptedError):
        plan(task)
    assert not Path(task['target']).exists()


def test_duplicate_season_numbers_confirmable_and_publication_reservations_are_stable(task):
    keys = ['工艺/S01/EP02 甲.mp4', '工艺/第一季/EP03 乙.mp4']
    put(task, *keys)
    rows = by_rel(plan(task))
    assert all(rows[key]['status'] == 'conflict' for key in keys)
    initial = '另一部/第一季/课/EP15 一号.mp4'
    repeat = '另一部/第一季/课/EP15 五号.mp4'
    put(task, initial, repeat)
    previous = [r for r in plan(task)['rows'] if r['show'] == '另一部']
    put(task, '另一部/第一季/课/EP15 三号.mp4')
    updated = by_rel(plan(task, previous))
    assert all(updated[r['rel']]['episode'] == r['episode'] for r in previous)
    assert len({r['episode'] for r in updated.values() if r['show'] == '另一部'}) == 3


def test_mid_title_date_version_and_common_numeric_suffix_rules(task):
    keys = ['作品/版本 v2', '作品/版本 v3', '作品/案例2010', '作品/案例2011', '作品/儿童5岁',
            '作品/儿童6岁', '作品/演示10 手势', '作品/演示2 手势', '作品/2024.02.26 会谈']
    put(task, *(k + '.mkv' for k in keys))
    rows = by_rel(plan(task))
    assert [rows[k + '.mkv']['original'] for k in keys] == [None] * 6 + [10, 2, None]


def test_duplicate_target_series_with_cleaned_names_cannot_mix(task):
    put(task, 'a?b/EP1 开端.mp4', 'a:b/EP2 终局.mp4')
    assert [r['status'] for r in plan(task)['rows']] == ['conflict', 'conflict']


def test_explicit_reorder_releases_episode_slots_without_ignoring_missing_or_zero(task):
    put(task, '独奏/Season 0/S00E07 序曲.mp4', '独奏/Season 0/S00E09 落幕.mp4')
    previous = plan(task)['rows']
    Path(task['source'], previous[0]['rel']).unlink()
    put(task, '独奏/Season 0/EP07 新作.mp4')
    rows = by_rel(plan(task, previous, reorder=True))
    new = rows['独奏/Season 0/EP07 新作.mp4']
    assert new['episode'] == 10 and new['season'] == 0


def test_numbered_ideographs_can_mix_with_decimal_digits(task):
    put(task, '作品/第1百零二课 配色.mp4', '作品/第十3讲 光影.mp4')
    rows = by_rel(plan(task))
    assert rows['作品/第1百零二课 配色.mp4']['original'] == 102
    assert rows['作品/第十3讲 光影.mp4']['original'] == 13


def test_unnumbered_episodes_order_by_title_across_groups(task):
    a, b = '作品/阶段/A/Zebra.mp4', '作品/阶段/Z/Apple.mp4'
    put(task, a, b)
    rows = by_rel(plan(task))
    assert [rows[key]['episode'] for key in (b, a)] == [1, 2]


def test_existing_nfo_without_video_is_still_a_foreign_conflict(task):
    put(task, '手作/第1课 模板.mp4')
    [row] = plan(task)['rows']
    metadata = (Path(task['target']) / row['dest']).with_suffix('.nfo')
    metadata.parent.mkdir(parents=True)
    metadata.write_text('<manual/>')
    [updated] = plan(task, overrides={row['rel']: {'accept': True}})['rows']
    assert updated['status'] == 'conflict' and metadata.read_text() == '<manual/>'


def test_different_raw_group_paths_keep_distinct_labels_after_cleaning(task):
    put(task, '手作/第一季/01 入门/EP1 平面.mp4', '手作/第一季/02 入门/EP1 立体.mp4')
    a, b = plan(task)['rows']
    assert a['group'] != b['group'] and all('入门' in row['title'] for row in [a, b])


def test_in_place_edit_to_published_hardlink_requires_inspection_even_after_accept(task):
    key = '演示/第一讲 原片.mp4'
    put(task, key)
    [published] = plan(task)['rows']
    src = Path(task['source']) / key
    dst = Path(task['target']) / published['dest']
    dst.parent.mkdir(parents=True)
    os.link(src, dst)
    src.write_bytes(b'in-place changes are visible in both paths')
    published.update(status='existing', target_identity=None, modified_hardlink=True)
    [row] = plan(task, [published], overrides={key: {'accept': True}})['rows']
    assert row['status'] == 'conflict' and '原地' in row['reason'] and '硬链接' in row['reason']


def test_attachments_use_first_publishable_episode_in_physical_directory(task):
    """附件沿用同目录可发布的最小集号和最终文件名，保留原文件身份与扩展名大小写。"""
    folder = '课程/第一季/入门/'
    videos = [folder + name for name in ['EP09 复习.mp4', 'EP02 讲解.mp4', 'EP01 预告.mp4']]
    materials = [folder + name for name in ['abc.PDF', 'worksheet.v2.xyz', '习题图.PNG', '讲义']]
    put(task, *videos)
    choices = {videos[-1]: {'skip': True}}
    before = by_rel(plan(task, overrides=choices))
    put(task, *reversed(materials))
    result = plan(dict(task, transfer='copy'), overrides=choices)
    rows = by_rel(result)
    assert set(rows) == set(videos)
    assert [rows[v]['episode'] for v in videos] == [before[v]['episode'] for v in videos]
    owner = rows[videos[1]]
    assert 'attachments' not in rows[videos[0]] and 'attachments' not in rows[videos[2]]
    episode = Path(owner['dest'])
    expected = []
    for rel in materials:
        src = Path(task['source']) / rel
        st = src.stat()
        expected.append(dict(rel=rel, dest=str(episode.with_name(f'{episode.stem}({src.stem}){src.suffix}')),
                             dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns))
    assert owner.get('attachments') == expected
    assert result['unassigned_attachments'] == []
    assert result['estimated_bytes'] == sum(rows[v]['size'] for v in videos[:2]) + sum(a['size'] for a in expected)
    assert plan(task, overrides=choices)['estimated_bytes'] == 0


def test_standalone_materials_keep_relative_structure_and_never_inherit_episode(task):
    """独立资料按最近的明确季放置，找不到季则与季并列，不占集号。"""
    video = '课程/S01/入门/EP01 讲解.mp4'
    assigned = '课程/S01/入门/同行笔记.pdf'
    faces = ['课程/S01/单元说明.pdf', '课程/S01/入门/更多/示例.xlsx', '课程/S02/资料.txt',
             '独立资料/附录.doc', '总目录.md', '课程/公共资料/嵌套/ABC.PDF']
    put(task, video, assigned, *faces, '课程/S02/EP01E02.mp4')
    result = plan(task)
    assert [a['rel'] for a in by_rel(result)[video].get('attachments', [])] == [assigned]
    items = {a['rel']: (a['dest'], a['season']) for a in result['standalone_files']}
    assert items == {
        faces[0]: ('课程/Season 01/单元说明.pdf', 1),
        faces[1]: ('课程/Season 01/入门/更多/示例.xlsx', 1),
        faces[2]: ('课程/S02/资料.txt', None),
        faces[3]: ('独立资料/附录.doc', None),
        faces[5]: ('课程/公共资料/嵌套/ABC.PDF', None),
    }
    assert [a['rel'] for a in result['unassigned_attachments']] == ['总目录.md']


def test_standalone_preserves_same_named_subdirectories_under_each_lesson(task):
    """有相同名称的讲义子目录时保留各小课的目录层级，不因扁平化产生冲突。"""
    docs = ['课程/S01/讲1/讲义/练习.pdf', '课程/S01/讲2/讲义/练习.pdf']
    put(task, '课程/S01/讲1/EP01.mp4', '课程/S01/讲2/EP02.mp4', *docs)
    (Path(task['source']) / '课程/S01/空目录').mkdir()
    preview = plan(task)
    assert {a['dest'] for a in preview['standalone_files']} == {
        '课程/Season 01/讲1/讲义/练习.pdf', '课程/Season 01/讲2/讲义/练习.pdf'}
    assert not preview['unassigned_attachments']
    assert all(a['season'] == 1 for a in preview['standalone_files'])


def test_standalone_rejects_distinct_shows_with_same_sanitized_destination(task):
    """不同剧名不能因为清洗规则并入同一个目标剧目录，即使文件名不同。"""
    a, b = 'Math:1/handouts/a.pdf', 'Math?1/practice/b.pdf'
    put(task, a, b)
    preview = plan(task)
    assert not preview['standalone_files']
    assert {m['rel'] for m in preview['unassigned_attachments']} == {a, b}
    Path(task['source'], b).unlink()
    put(task, 'Math?1/EP01.mp4')
    preview = plan(task)
    assert not preview['standalone_files'] and [r['rel'] for r in preview['unassigned_attachments']] == [a]


@pytest.mark.parametrize('replace_old', [False, True])
def test_standalone_renamed_into_episode_folder_does_not_duplicate(task, replace_old):
    """独立资料改名进入分集目录，旧源已消失时不能作为新附件发布。"""
    old, new = '课程/公共/notes.pdf', '课程/S01/new.pdf'
    video = '课程/S01/EP01.mp4'
    put(task, old)
    [prior] = plan(task)['standalone_files']
    put(task, video)
    Path(task['source'], old).rename(Path(task['source'], new))
    if replace_old:
        Path(task['source'], old).write_bytes(b'new content')
    preview = plan(task, previous_standalone=[prior])
    assert not by_rel(preview)[video].get('attachments')
    assert not preview['standalone_files']
    assert {a['rel'] for a in preview['unassigned_attachments']} == {old, new}


def test_standalone_does_not_map_into_reserved_system_folder_after_show_cleanup(task):
    """普通源目录清洗后若变成系统专用目录，不能发布到该目录。"""
    rel = '@eaDir /handout.pdf'
    put(task, rel)
    preview = plan(task)
    assert not preview['standalone_files']
    assert [r['rel'] for r in preview['unassigned_attachments']] == [rel]


def test_standalone_conflicts_and_previous_mapping_never_duplicate(task):
    """目标路径或历史归属冲突时保留原文件，不绕过预览检查。"""
    video = '课程/S01/课/EP01 讲解.mp4'
    doc = '课程/S01/资料/课件.pdf'
    unsafe = '课程/S01/别名/附录.pdf'
    alias = '课程/S01/Ｂ/其他.pdf'
    alias2 = '课程/S01/B/另一个.pdf'
    put(task, video, doc, unsafe, alias, alias2)
    dest = Path(task['target'], '课程/Season 01/别名')
    dest.parent.mkdir(parents=True)
    dest.symlink_to(Path(task['source'], '课程/S01/别名'))
    preview = plan(task)
    [asset] = preview['standalone_files']
    assert asset['rel'] == doc and asset['dest'] == '课程/Season 01/资料/课件.pdf'
    assert {a['rel'] for a in preview['unassigned_attachments']} == {unsafe, alias, alias2}
    prior = dict(asset, dest='课程/Other/课件.pdf', target_identity={})
    blocked = plan(task, previous_standalone=[prior])
    assert not blocked['standalone_files']
    assert doc in {a['rel'] for a in blocked['unassigned_attachments']}



def test_attachment_filter_keeps_subtitles_art_downloads_and_filtered_video_out(task):
    """忽略专用旁车、下载中间件、链接及视频过滤结果，同时保留普通图片。"""
    folder = '课程/'
    files = ['EP01 样例.mp4', 'EP01 样例.zh.ssa', 'EP01 样例.sup', 'EP01 样例.nfo', 'poster.jpg',
             'folder.png', 'season01-poster.webp', 'EP01 样例-thumb.jpeg', '.ignored.txt',
             'EP03.part.mp4', 'unfinished.pdf.part', 'unfinished.mp4.baiduyun.downloading.cfg',
             'unfinished.baiduyun.downloading.mp4', 'unfinished.downloading', 'unfinished.crdownload',
             'Thumbs.db', 'desktop.ini', '~$注册表.xlsx', '镜像.iso', '其他.avi', '其他.abcvideo',
             '.cache/内容.txt', '@eaDir/内容.txt', '课文插图.JPG']
    put(task, *(folder + name for name in files))
    Path(task['source'], folder, '外部资料.pdf').symlink_to(Path(task['source'], folder, files[-1]))
    result = plan(dict(task, extensions=['mp4', 'abcvideo']))
    row = by_rel(result)[folder + files[0]]
    assert [a['rel'] for a in row.get('attachments', [])] == [folder + files[-1]]
    assert result['unassigned_attachments'] == []
    assert folder + 'unfinished.baiduyun.downloading.mp4' not in by_rel(result)


def test_attachment_conflicts_and_too_long_names_preserve_source_files(task):
    """报告完整文件名超长、源名规范化冲突及目标非托管文件，视频仍可发布。"""
    video = '课程/EP02 入门.mp4'
    long_name = '课程/习题.' + 'x' * 227
    conflicts = ['课程/ABC.pdf', '课程/ＡＢＣ.PDF', long_name, '课程/外部.doc', '课程/外部2.doc']
    put(task, video, *conflicts, '课程/同行.txt')
    dest = Path(task['target'], by_rel(plan(task))[video]['dest'])
    dest.parent.mkdir(parents=True)
    for stem, ext in [('外部', 'doc'), ('外部2', 'DOC')]:
        dest.with_name(f'{dest.stem}({stem}).{ext}').write_bytes(b'foreign')
    result = plan(task)
    row = by_rel(result)[video]
    assert row['status'] == 'ready'
    assert [a['rel'] for a in row.get('attachments', [])] == ['课程/同行.txt']
    reasons = {a['rel']: a['reason'] for a in result['unassigned_attachments']}
    assert set(reasons) == set(conflicts)
    assert '长' in reasons[long_name] and '冲突' in reasons[conflicts[0]]
    assert all(Path(task['source'], rel).is_file() for rel in conflicts)


def test_existing_row_refreshes_attachments_and_missing_row_drops_old_plan(task):
    """已发布集可接收新附件，失踪集不携带先前的待执行附件。"""
    video, material = '课程/EP01 基础.mp4', '课程/笔记.pdf'
    put(task, video, material)
    [initial] = plan(task)['rows']
    target = Path(task['target'], initial['dest'])
    target.parent.mkdir(parents=True)
    target.write_bytes(b'published video')
    target_attachment = target.with_name(f'{target.stem}(笔记).pdf')
    target_attachment.write_bytes(b'published file')
    st = target_attachment.stat()
    sig = dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)
    prior = dict(initial, attachments=[dict(rel=material, dest=str(target_attachment.relative_to(task['target'])),
                                            target_identity=sig)])
    put(task, '课程/新增.doc')
    result = plan(task, [prior])
    [existing] = result['rows']
    assert existing['status'] == 'existing'
    assert {a['rel'] for a in existing.get('attachments', [])} == {material, '课程/新增.doc'}
    assert result['unassigned_attachments'] == []
    Path(task['source'], video).unlink()
    result = plan(task, [prior])
    assert 'attachments' not in result['rows'][0]
    assert {a['rel'] for a in result['unassigned_attachments']} == {material}
    assert [a['dest'] for a in result['standalone_files']] == ['课程/新增.doc']


def test_attachment_estimate_counts_only_data_to_copy(task):
    """复制模式重扫时只估算新增或源身份已改变的附件，并拒绝目标被改写的附件。"""
    video, material = '工坊/EP02 演示.mp4', '工坊/练习.pdf'
    put(task, video, material)
    task['transfer'] = 'copy'
    [previous] = plan(task)['rows']
    [asset] = previous['attachments']
    dest = Path(task['target'], asset['dest'])
    dest.parent.mkdir(parents=True)
    shutil.copyfile(Path(task['source'], material), dest)
    st = dest.stat()
    asset['target_identity'] = dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)
    assert plan(task, [previous])['estimated_bytes'] == 0
    Path(task['source'], material).write_bytes(b'updated source')
    changed = plan(task, [previous])
    [updated] = changed['rows'][0]['attachments']
    assert updated['size'] != asset['size'] and updated['size'] == changed['estimated_bytes']
    dest.write_bytes(b'updated outside plugin')
    blocked = plan(task, [previous])
    assert 'attachments' not in blocked['rows'][0]
    assert [entry['rel'] for entry in blocked['unassigned_attachments']] == [material]


def test_invalid_attachment_name_is_reported_and_symlink_output_is_preserved(task):
    """保留不能原样组成安全名称的源资料及已有目标符号链接。"""
    video, invalid, linked = '工坊/EP02 演示.mp4', '工坊/数值:示例.txt', '工坊/示例.xlsx'
    put(task, video, invalid, linked)
    initial = plan(task)
    [asset] = initial['rows'][0]['attachments']
    dest = Path(task['target'], asset['dest'])
    dest.parent.mkdir(parents=True)
    dest.symlink_to(Path(task['source'], linked))
    result = plan(task)
    assert 'attachments' not in result['rows'][0] and dest.is_symlink()
    assert {a['rel'] for a in result['unassigned_attachments']} == {invalid, linked}


def test_long_attachment_names_shorten_only_the_material_stem(task):
    """同前缀资料使用可重复的短摘要区分，保留视频主名、原扩展名与清单中的全名。"""
    video = '课程/EP02 说明与演示.mp4'
    prefix = '📐复习é' * 20
    rels = [f'课程/{prefix}{label}.PdF' for label in ('答案', '题目')]
    put(task, video, *reversed(rels))
    preview = plan(task)
    [row] = preview['rows']
    assert preview['unassigned_attachments'] == []
    attachments = row.get('attachments', [])
    assert {a['rel'] for a in attachments} == set(rels)
    assert attachments == plan(task)['rows'][0]['attachments']
    assert len({a['dest'] for a in attachments}) == 2
    for asset in attachments:
        name = Path(asset['dest']).name
        episode = Path(row['dest']).stem
        match = re.fullmatch(re.escape(episode) + r'\((.+)~([0-9a-f]{10})\)\.PdF', name)
        assert match and Path(asset['rel']).stem.startswith(match[1])
        assert len(name.encode('utf-8')) <= 255 < len(f'{episode}({Path(asset["rel"]).stem}).PdF'.encode())


def test_literal_attachment_name_matching_a_shortened_name_is_held(task):
    """短文件恰与另一个附件缩名相同时，两个原件均保留待处理。"""
    video, long_rel = '课程/EP01 说明与演示.mp4', '课程/' + '习' * 82 + '.pdf'
    put(task, video, long_rel)
    [row] = plan(task)['rows']
    [asset] = row.get('attachments', [])
    result_name = Path(asset['dest']).stem
    literal_stem = result_name[len(Path(row['dest']).stem) + 1:-1]
    literal_rel = f'课程/{literal_stem}.pdf'
    put(task, literal_rel)
    preview = plan(task)
    assert 'attachments' not in preview['rows'][0]
    assert {a['rel'] for a in preview['unassigned_attachments']} == {long_rel, literal_rel}


def record_published_files(task, rows):
    """
    为已发布视频及其资料建立目标副本，并记录副本的磁盘身份。
    """
    for row in rows:
        for entry in [row, *row.get('attachments', [])]:
            dest = Path(task['target']) / entry['dest']
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(task['source']) / entry['rel'], dest)
            st = dest.stat()
            entry['target_identity'] = dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)


@pytest.mark.parametrize('obstacle', [None, 'old_source', 'source_alias', 'ledger_alias', 'changed_target',
                                      'missing_target', 'other_owner', 'changed_source'])
def test_course_directory_rename_adopts_only_verified_unique_attachment(task, obstacle):
    """整课改名可接续同一集的附件；来源或账本歧义、目标失效时保留待核对。"""
    old = Path('课程/S01/原讲')
    new = old.with_name('更新后的讲名')
    video, material = old / 'EP01 例题.mp4', old / '笔记.pdf'
    put(task, str(video), str(material))
    [prior] = plan(task)['rows']
    [asset] = prior['attachments']
    target = Path(task['target'])
    record_published_files(task, [prior])
    source = Path(task['source'])
    (source / old).rename(source / new)
    new_material = new / material.name
    history = [prior]
    if obstacle == 'old_source':
        (source / old).mkdir()
        (source / old / material.name).symlink_to(source / new_material)
    elif obstacle == 'source_alias':
        os.link(source / new_material, source / '另一份资料.pdf')
    elif obstacle == 'ledger_alias':
        prior['attachments'].append(dict(asset, rel=str(old / '另一份资料.pdf'), dest=asset['dest'] + '.alias'))
    elif obstacle == 'changed_target':
        (target / asset['dest']).write_bytes(b'replaced by someone else')
    elif obstacle == 'missing_target':
        (target / asset['dest']).unlink()
    elif obstacle == 'other_owner':
        prior['attachments'] = []
        history.append(dict(prior, rel='另一课/EP03 演示.mp4', episode=3, ino=-1, dest='另一课/旧集.mp4',
                            attachments=[asset]))
    elif obstacle == 'changed_source':
        (source / new_material).write_bytes(b'edited content')
    preview = plan(dict(task, transfer='copy'), history)
    row = by_rel(preview)[str(new / video.name)]
    assert row['previous_rel'] == str(video)
    assert row['status'] == ('conflict' if obstacle == 'other_owner' else 'ready')
    if obstacle:
        assert 'attachments' not in row
        assert str(new_material) in {a['rel'] for a in preview['unassigned_attachments']}
    else:
        assert preview['unassigned_attachments'] == []
        assert row.get('attachments') == [{k: v for k, v in dict(
            asset, rel=str(new_material), previous_rel=str(material)).items() if k != 'target_identity'}]
        assert row['estimate_bytes'] == 0


def test_missing_attachment_lists_its_original_destination_during_reorder(task):
    """重排时展示已消失的源资料和保留的原目标，避免旧集号前缀没有出处。"""
    video, material = '课程/S01/A/EP02 例题.mp4', '课程/S01/A/笔记.pdf'
    put(task, video, material)
    [prior] = plan(task)['rows']
    [asset] = prior['attachments']
    target_file = Path(task['target'], asset['dest'])
    target_file.parent.mkdir(parents=True)
    shutil.copyfile(Path(task['source'], material), target_file)
    st = target_file.stat()
    asset['target_identity'] = dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)
    Path(task['source'], material).unlink()
    preview = plan(task, [prior], overrides={video: {'episode': 3}}, reorder=True)
    [row] = preview['rows']
    assert row['episode'] == 3 and 'attachments' not in row
    [held] = preview['unassigned_attachments']
    assert held['rel'] == material and '缺失' in held['reason'] and '保留' in held['reason']
    assert asset['dest'] in held['reason'] and target_file.is_file()


def test_reorder_blocks_both_episodes_when_attachment_prefixes_exchange_owners(task):
    """两课含同名讲义且互换完整集名前缀时同时阻断，并允许独立课程继续发布。"""
    a, b, c = '课程/S01/初级/EP01 练习.mp4', '课程/S01/进阶/EP02 练习.mp4', '课程/S01/独立/EP03 复习.mp4'
    docs = [str(Path(v).with_name('notes.pdf')) for v in (a, b)]
    put(task, a, b, c, *docs)
    initial = plan(task)['rows']
    record_published_files(task, initial)
    preview = plan(task, initial, overrides={a: {'episode': 2}, b: {'episode': 1}}, reorder=True)
    rows = by_rel(preview)
    assert rows[a]['status'] == rows[b]['status'] == 'conflict'
    assert all('附件' in rows[v]['reason'] and '归属' in rows[v]['reason'] for v in (a, b))
    assert rows[c]['status'] == 'existing'
    assert {x['rel'] for x in preview['unassigned_attachments']} == set(docs)


def test_attachment_conflict_holds_dependent_moves_but_releases_independent_move(task):
    """重排依赖一个已阻断的视频腾出路径时一并阻断，其他迁移仍可执行。"""
    rows = [f'课程/S01/{i}/EP0{i} 练习.mp4' for i in range(1, 5)]
    a, b, c, d = rows
    put(task, *rows, '课程/S01/1/资料.pdf')
    initial = plan(task)['rows']
    record_published_files(task, initial)
    moves = {a: {'episode': 5}, b: {'episode': 1}, c: {'episode': 2}, d: {'episode': 6}}
    states = by_rel(plan(task, initial, overrides=moves, reorder=True))
    assert [states[rel]['status'] for rel in rows] == ['conflict', 'conflict', 'conflict', 'ready']



def test_exact_attachment_source_keeps_ownership_when_a_known_hardlink_goes_missing(task):
    """有精确源路径的附件可以随集重排，其他已消失的硬链接资料独立报告。"""
    first, second = '课程/S01/甲/EP01 例题.mp4', '课程/S01/乙/EP02 答案.mp4'
    doc, alias = '课程/S01/甲/讲义.pdf', '课程/S01/乙/讲义.pdf'
    put(task, first, second, doc)
    source = Path(task['source'])
    os.link(source / doc, source / alias)
    history = plan(task)['rows']
    record_published_files(task, history)
    (source / alias).unlink()
    preview = plan(task, history, overrides={first: {'episode': 4}}, reorder=True)
    [moved] = by_rel(preview)[first].get('attachments', [])
    assert moved['rel'] == doc and 'previous_rel' not in moved
    assert [entry['rel'] for entry in preview['unassigned_attachments']] == [alias]


def test_ai_season_order_for_chinese_courses_skips_numbered_and_manual_seasons(task):
    """二十六个中文课程目录只把未指定季号的目录交给排序。"""
    desired = [f'{grade}年级{term}' for grade in '一二三四五六' for term in ['秋季班', '寒假班', '春季班', '暑假班']]
    files = [f'奥数/{folder}/第1课 认识图形.mp4' for folder in desired]
    explicit, manual = '奥数/第3季/EP01 明确.mp4', '奥数/手工课程/EP01 保留.mp4'
    put(task, *reversed(files), explicit, manual)
    calls = []

    def rank(kind, context, candidates):
        calls.append((kind, context, candidates))
        return desired

    rows = by_rel(plan(task, overrides={manual: {'season': 9}}, ranker=rank))
    assert [(k, ctx) for k, ctx, _ in calls] == [('season', ('奥数',))]
    assert set(calls[0][2]) == set(desired) and set(calls[0][2].values()) == set(desired)
    assert [rows[f]['season'] for f in files] == [n for n in range(1, 27) if n not in (3, 9)]
    assert rows[explicit]['season'] == 3 and rows[manual]['season'] == 9
    assert all(row['episode'] == 1 and row['status'] == 'ready' for row in rows.values())


def test_only_valid_explicit_ai_reorder_can_move_simple_published_seasons(task):
    """普通扫描冻结已发布季，只有经核验的明确重排才移动简单目录；缺源季与人工选择保留。"""
    keys = [f'课程/{n}/第1讲.mp4' for n in ['专业', '基础', '留位', '人工']]
    put(task, *keys, '课程/留位/第2讲.mp4')
    history = plan(task, overrides={keys[-1]: {'season': 12}})['rows']
    (Path(task['source']) / '课程/留位/第2讲.mp4').unlink()
    baseline = by_rel(plan(task, history, reorder=True))
    old = by_rel({'rows': history})
    eligible = sorted(keys[:2], key=lambda rel: old[rel]['season'], reverse=True)
    sequence = [Path(k).parent.name for k in eligible]
    calls = []

    def rank(kind, context, candidates):
        calls.append((kind, candidates))
        return sequence

    unchanged = by_rel(plan(task, history, ranker=rank))
    assert not calls and [unchanged[k]['season'] for k in keys] == [old[k]['season'] for k in keys]
    reordered = by_rel(plan(task, history, reorder=True, ranker=rank))
    assert [k for k, _ in calls] == ['season'] and set(calls[0][1]) == set(sequence)
    assert [reordered[k]['season'] for k in eligible] == sorted(old[k]['season'] for k in eligible)
    assert [reordered[k]['season'] for k in keys[2:]] == [old[k]['season'] for k in keys[2:]]
    invalid = by_rel(plan(task, history, reorder=True, ranker=lambda *_: sequence[:1]))
    assert [invalid[k]['season'] for k in keys] == [baseline[k]['season'] for k in keys]


def test_ai_mixed_group_suggestions_respect_numbered_lessons_and_segment_numbers(task):
    """语义小课可在讲号间穿插，AI 颠倒的明确讲号继续按数值排列。"""
    groups = ['第十讲 进阶', '预备知识', '第二讲 基础']
    paths = {g: [f'课程/S01/{g}/EP{n:02d} 内容.mp4' for n in (1, 2)] for g in groups}
    put(task, *(f for files in paths.values() for f in files))
    calls = []

    def rank(kind, context, candidates):
        calls.append((kind, context, candidates))
        return groups

    result = by_rel(plan(task, ranker=rank))
    assert [k for k, _, _ in calls] == ['group']
    assert [result[f]['episode'] for g in [groups[2], groups[1], groups[0]] for f in paths[g]] == list(range(1, 7))
    assert all(r['status'] == 'ready' for r in result.values())


def test_ai_does_not_call_ranker_for_fully_numbered_courses(task):
    """显式季号、讲号与片段号本身足以定位时避免调用模型。"""
    groups = ['第十一讲', '第二讲']
    paths = [f'课程/S05/{g}/{n}.mp4' for g in groups for n in [1, 2]]
    put(task, *paths)
    calls = []
    rows = by_rel(plan(task, ranker=lambda *args: calls.append(args)))
    assert not calls
    assert [rows[f]['episode'] for f in paths] == [3, 4, 1, 2]


def test_ai_ranks_only_new_unnumbered_episodes_and_keeps_manual_and_frozen_slots(task):
    """无号新增视频可语义排序，已有号、人工指定和历史发布的集不进入候选。"""
    fixed, first = '课程/S01/第5讲 正片.mp4', '课程/S01/起步作品.mp4'
    put(task, fixed, first)
    history = plan(task)['rows']
    keys = [f'课程/S01/{name}.mp4' for name in ['复习', '导言', '附录']]
    manual = '课程/S01/手工条目.mp4'
    put(task, *keys, manual)
    calls = []

    def rank(kind, context, candidates):
        calls.append((kind, context, candidates))
        return keys

    rows = by_rel(plan(task, history, overrides={manual: {'episode': 10}}, ranker=rank))
    assert [k for k, _, _ in calls] == ['episode'] and set(calls[0][2]) == set(keys)
    assert set(calls[0][2].values()) == {'复习', '导言', '附录'}
    assert [rows[k]['episode'] for k in keys] == [11, 12, 13]
    assert rows[fixed]['episode'] == 5 and rows[first]['episode'] == 6 and rows[manual]['episode'] == 10


@pytest.mark.parametrize('reply', [None, [], ['未知'], '字串', {'key': 1}, [None, None], [['x'], ['y']], 'duplicate'])
def test_invalid_ai_order_falls_back_to_unmodified_rule_preview(task, reply):
    """非法、缺项、重复、异常回复均沿用确定性规则且不拆散冲突项。"""
    put(task, '课程/甲季/开头.mp4', '课程/甲季/结尾.mp4', '课程/乙季/总结.mp4')
    expected = plan(task)
    def rank(kind, context, candidates):
        if reply == 'duplicate':
            candidates.clear()
            return ['a', 'a']
        return reply
    assert plan(task, ranker=rank) == expected




def test_changed_candidate_set_in_frozen_ai_preview_aborts_planning(task):
    """已冻结会话发现未预览的候选必须中断执行，不能变成静默的规则回退。"""
    put(task, '课程/S01/导言.mp4', '课程/S01/结语.mp4')
    def frozen(kind, context, candidates):
        raise ValueError('排序输入与预览不一致，请重新扫描')
    with pytest.raises(ValueError, match='排序输入与预览不一致'):
        plan(task, ranker=frozen)


def test_explicit_folder_ordinals_need_no_ai_request_for_seasons(task):
    """没有 Season 标签但所有目录都有清晰、唯一的前置序号时，仍可直接安排课程。"""
    folders = ['02 基础', '10 进阶', '01 导读']
    files = [f'绘画/{folder}/EP01 预习.mp4' for folder in folders]
    put(task, *files)
    calls = []
    rows = by_rel(plan(task, ranker=lambda *args: calls.append(args)))
    assert not calls
    assert [rows[f]['season'] for f in files] == [2, 3, 1]


def test_safe_semantic_season_reorder_can_release_a_new_explicit_claim(task):
    """可安全重排的旧季腾出季号后，新显式季不残留旧映射引起的冲突。"""
    a, b, explicit = '课程/入门/EP01 A.mp4', '课程/进阶/EP01 B.mp4', '课程/S01/EP01 C.mp4'
    put(task, a, b)
    history = plan(task)['rows']
    put(task, explicit)
    rows = by_rel(plan(task, history, reorder=True, ranker=lambda *_: ['进阶', '入门']))
    assert [rows[key]['season'] for key in (explicit, b, a)] == [1, 2, 3]
    assert rows[explicit]['status'] == 'ready'


def test_single_implicit_season_leaves_manually_claimed_number_free_without_model(task):
    """仅余一个待定季不需要调用模型，同时保留人工指定的第一季。"""
    implicit, manual = '课程/A/第1讲.mp4', '课程/Z/第1讲.mp4'
    put(task, implicit, manual)
    calls = []
    rows = by_rel(plan(task, overrides={manual: {'season': 1}}, ranker=lambda *args: calls.append(args)))
    assert not calls and rows[implicit]['season'] == 2 and rows[manual]['season'] == 1


def test_ai_can_break_ties_between_equal_lessons_but_cannot_reverse_lesson_numbers(task):
    """同讲号内可排序，两个第十讲都必须在已识别的第二讲之后。"""
    folders = ['第10讲 下册', '第10讲 上册', '第2讲']
    keys = [f'课程/S01/{folder}/EP01 示范.mp4' for folder in folders]
    put(task, *keys)
    rows = by_rel(plan(task, ranker=lambda *_: folders))
    assert [rows[key]['episode'] for key in keys] == [2, 3, 1]


def test_embedded_file_season_protects_implicit_directory_from_ai_season_moves(task):
    """目录无季标记且视频含 SxxExx 时保留规则编号，避免有效映射因 AI 调序变成冲突。"""
    a, b = '课程/A/S01E05 讲解.mp4', '课程/B/S02E03 讲解.mp4'
    put(task, a, b)
    calls = []
    def reverse(kind, context, candidates):
        calls.append(kind)
        return list(reversed(candidates))
    rows = by_rel(plan(task, ranker=reverse))
    assert not calls
    assert [(rows[k]['season'], rows[k]['status']) for k in (a, b)] == [(1, 'ready'), (2, 'ready')]


def test_explicit_ai_reorder_keeps_preexisting_split_and_shared_season_mappings(task):
    """旧清单中一个目录跨季或不同目录合季时，只重排与其独立的简单季。"""
    files = ['课/拆分/EP01.mp4', '课/拆分/EP02.mp4', '课/合并甲/EP03.mp4', '课/合并乙/EP04.mp4',
             '课/入门/EP05.mp4', '课/提高/EP06.mp4']
    put(task, *files)
    history = by_rel(plan(task))
    for key, season in zip(files, [11, 12, 13, 13, 14, 15]):
        history[key]['season'] = season
        history[key]['dest'] = planner.destination(history[key])
    seen = []
    def rank(kind, context, candidates):
        seen.append((kind, set(candidates)))
        return ['提高', '入门']
    result = by_rel(plan(task, list(history.values()), reorder=True, ranker=rank))
    assert seen == [('season', {'提高', '入门'})]
    assert [result[k]['season'] for k in files] == [11, 12, 13, 13, 15, 14]


def test_ai_ignores_conflicting_originals_and_keeps_unassigned_material_with_lowest_episode(task):
    """AI 仅调换无号集，不处理同目录重复原号，附件绑定最终最小可发布集。"""
    folder = '课/Season 1/'
    videos = [folder + s for s in ['EP08 同号.mp4', 'EP08 备选.mp4', '引言.mp4', '结语.mp4']]
    material = folder + '笔记.pdf'
    put(task, *videos, material)
    calls = []
    def rank(kind, context, candidates):
        calls.append(set(candidates))
        return [videos[3], videos[2]]
    rows = by_rel(plan(task, ranker=rank))
    assert calls == [set(videos[2:])]
    assert all(rows[k]['status'] == 'conflict' and '重复' in rows[k]['reason'] for k in videos[:2])
    assert rows[videos[3]]['episode'] < rows[videos[2]]['episode']
    assert [a['rel'] for a in rows[videos[3]].get('attachments', [])] == [material]


def test_approved_season_move_keeps_published_titles_for_the_same_source_and_episode(task):
    """季号调整沿用已确认的集名、季名和换封装，原季原集沿用原目标。"""
    moved = '奥数/春季班/第12讲 巧算/12-1.flv'
    unchanged = '奥数/秋季班/第3讲 应用题/3-1.flv'
    put(task, moved, unchanged)
    old_choices = {rel: {'accept': True, 'episode': 7} for rel in (moved, unchanged)}
    history = by_rel(plan(task, overrides=old_choices))
    for rel, row in history.items():
        row.update(status='existing', title='第7课 · 既有标题', season_name='已发布季名', action='remux')
        row['dest'] = f"奥数/Season {row['season']:02d}/奥数 - S{row['season']:02d}E07 - 原文件名（历史）.mkv"
    record_published_files(task, history.values())
    choices = {moved: {'season': 11}}
    ordinary = by_rel(plan(task, list(history.values()), overrides=choices, reorder=True))
    assert ordinary[moved]['title'] != history[moved]['title']
    rows = by_rel(plan(task, list(history.values()), overrides=choices, reorder=True, preserve_titles=True))
    assert rows[moved]['decision'] == {'accept': True, 'episode': 7, 'season': 11}
    assert (rows[moved]['episode'], rows[moved]['title'], rows[moved]['season_name'], rows[moved]['action']) == (
        7, '第7课 · 既有标题', '已发布季名', 'remux')
    assert rows[moved]['status'] == 'ready' and rows[moved]['previous_dest'] == history[moved]['dest']
    assert rows[moved]['dest'] == '奥数/Season 11/奥数 - S11E07 - 第7课 既有标题.mkv'
    assert rows[unchanged]['status'] == 'existing'
    assert all(rows[unchanged][key] == history[unchanged][key] for key in ('title', 'dest', 'action', 'season_name'))


@pytest.mark.parametrize('change', ['source', 'episode', 'show', 'unpublished'])
def test_title_preservation_does_not_reuse_different_or_unpublished_media(task, change):
    """来源、集号、剧名有变或未发布时不借用已登记的标题、传输动作与文件名。"""
    rel = '专题/春季班/EP02 新标题.flv'
    put(task, rel)
    [old] = plan(task, overrides={rel: {'accept': True, 'episode': 2}})['rows']
    old.update(status='existing', title='人工核对过的旧标题', season_name='旧季名', action='remux',
               dest='专题/Season 01/专题 - S01E02 - 人工核对过的旧标题.mkv')
    choices = {'accept': True, 'season': 4}
    if change == 'source':
        Path(task['source'], rel).write_bytes(b'new lesson at the same source path')
    elif change == 'episode':
        choices['episode'] = 6
    elif change == 'show':
        choices['show'] = '另一部专题'
    else:
        old['status'] = 'conflict'
    [row] = plan(task, [old], overrides={rel: choices}, reorder=True, preserve_titles=True)['rows']
    assert row['title'] == '新标题' and row['season_name'] == '春季班' and row['action'] == 'link'
    assert row['dest'].endswith('新标题.flv') and row['dest'].startswith(row['show'] + '/Season 04/')


def test_numbered_range_courses_order_whole_lessons_and_sections_across_directories(task):
    """范围标签有误时仍依各文件明确的课号和节号顺序，保留原题。"""
    names = ['001~020/课程介绍', '001~020/自我介绍',
             'Lesson1-Lesson10/新国际音标Lesson01第1节', 'Lesson1-Lesson10/新国际音标Lesson01第2节',
             '001~020/02', 'Lesson1-Lesson10/Lesson03', '021-040/Lesson21Madornot第2节',
             'Lesson41-Lesson45/Lesson 48 The silent village 第3节 ', 'Lesson41-Lesson45/Lesson49',
             '061-080/Lesson 63 A title with spaces 第1节', '081-100/081(1)', '081-100/081(2)', '141-144/144']
    keys = ['语言课/Season 1/' + n + '.mp4' for n in names]
    put(task, *reversed(keys))
    rows = plan(task, ranker=lambda *_: pytest.fail('明确的课程和节次不应请求排序'))['rows']
    assert [r['rel'] for r in rows] == keys
    assert [r['episode'] for r in rows] == list(range(1, len(rows) + 1))
    assert [r['original'] for r in rows] == [None, None, 1, 1, 2, 3, 21, 48, 49, 63, 81, 81, 144]
    assert all(r['status'] == 'ready' and r['title'] == Path(r['rel']).stem for r in rows)


def test_numeric_course_sections_sort_numerically_and_duplicates_require_review(task):
    """数字与括号节次按数值排序，同键重复与整课混入分节均须人工决定。"""
    names = ['001~020/01(1)', '001~020/01(2)', '001~020/01(10)', '021-040/02',
             '021-040/021(1)', 'Lesson21-Lesson40/Lesson21Other title第1节',
             '021-040/022', '021-040/022(1)', '021-040/022(2)', '021-040/023']
    keys = ['课程/Season 1/' + n + '.mkv' for n in names]
    put(task, *reversed(keys))
    rows = by_rel(plan(task))
    assert [rows[k]['episode'] for k in keys[:4]] == [1, 2, 3, 4]
    assert all(rows[k]['status'] == 'ready' for k in [*keys[:4], keys[-1]])
    assert all(rows[k]['status'] == 'conflict' and '重复' in rows[k]['reason'] for k in keys[4:6])
    assert all(rows[k]['status'] == 'conflict' and '整课' in rows[k]['reason'] for k in keys[6:9])
    approved = by_rel(plan(task, overrides={keys[4]: {'accept': True, 'episode': 15}, keys[5]: {'skip': True}}))
    assert approved[keys[4]]['status'] == 'ready' and approved[keys[4]]['episode'] == 15
    assert approved[keys[5]]['status'] == 'skipped'


def test_range_course_default_pins_reorder_and_manual_numbers(task):
    names = ['课程/Season 1/001-020/01(1).mp4', '课程/Season 1/001-020/01(2).mp4',
             '课程/Season 1/021-040/021.mp4']
    put(task, *names)
    row = by_rel(plan(task))[names[1]]
    prior = dict(row, status='existing', episode=8, title='原来标题', dest='课程/Season 01/原有的第八集.mp4')
    unchanged = by_rel(plan(task, [prior]))
    assert [unchanged[n]['episode'] for n in names] == [9, 8, 10]
    assert unchanged[names[1]]['dest'] == prior['dest']
    moved = by_rel(plan(task, [prior], reorder=True, overrides={names[2]: {'episode': 12}}))
    assert [moved[n]['episode'] for n in names] == [1, 2, 12]
    assert moved[names[1]]['previous_dest'] == prior['dest'] and moved[names[1]]['title'] == '01(2)'


@pytest.mark.parametrize('other', ['普通目录/021.mp4', '021-040/花絮.mp4', '021-040/Lesson21-Lesson22.mp4',
                                   '021-040/Lesson21 第1节 第2节.mp4', '040-021/021.mp4'])
def test_compound_lesson_order_requires_whole_season_evidence(task, other):
    """普通目录、无关标题或文件名内多个课节号均不启用课程专用识别。"""
    names = ['课程/Season 1/001-020/05(1).mp4', '课程/Season 1/001-020/05(2).mp4']
    put(task, *names, '课程/Season 1/' + other)
    rows = by_rel(plan(task))
    assert [rows[n]['original'] for n in names] == [1, 2]


def test_whole_lessons_without_split_do_not_force_contiguous_renumbering(task):
    names = ['课程/Season 1/001-020/005.mp4', '课程/Season 1/021-040/031.mp4']
    put(task, *names)
    assert [r['episode'] for r in plan(task)['rows']] == [5, 31]


def test_lesson_word_in_english_title_is_distinct_from_a_second_lesson_number(task):
    """英文标题可含 lesson 单词；第二处带数字的课号才表示另一堂课。"""
    names = ['英语/Season 1/Lesson1-Lesson10/Lesson01 Lessons from the past 第1节.mp4',
             '英语/Season 1/Lesson1-Lesson10/Lesson01 Lessons from the past 第2节.mp4',
             '英语/Season 1/Lesson1-Lesson10/Lesson03 An English lesson.mp4']
    put(task, *names)
    assert [r['original'] for r in plan(task)['rows']] == [1, 1, 3]


def test_year_ranges_with_numbered_takes_keep_their_ordinary_interpretation(task):
    names = ['历史/Season 1/2010-2019/2016(1).mp4', '历史/Season 1/2010-2019/2016(2).mp4']
    put(task, *names)
    assert [r['original'] for r in plan(task)['rows']] == [1, 2]


def test_confirmed_course_duplicate_and_high_skip_slot_leave_contiguous_release_numbers(task):
    names = ['课程/Season 1/001-020/01(1).mp4', '课程/Season 1/001-020/01(2).mp4',
             '课程/Season 1/001-020/Lesson01Copy第2节.mp4', '课程/Season 1/021-040/021.mp4']
    put(task, *names)
    rows = by_rel(plan(task, reorder=True, overrides={names[1]: {'accept': True},
                                                        names[2]: {'skip': True, 'episode': 156}}))
    assert [rows[n]['episode'] for n in names] == [1, 2, 156, 3]
    assert [rows[n]['status'] for n in names] == ['ready', 'ready', 'skipped', 'ready']


@pytest.mark.parametrize('stem', ['Part 1 Lesson02 Grammar第1节', '合集 Lesson02 Grammar第1节',
                                  'Lesson02 Grammar（上）第1节'])
def test_range_lesson_preserves_ambiguous_combined_and_split_markers(task, stem):
    """前缀或课名中的分片、合集与上下篇标记仍须按常规规则复核。"""
    prefix = '课程/Season 1/001-020/'
    ambiguous = prefix + stem + '.mp4'
    put(task, ambiguous, prefix + 'Lesson02 Grammar第2节.mp4')
    row = by_rel(plan(task))[ambiguous]
    assert row['status'] == 'conflict'
    assert '分片' in row['reason'] or '集合' in row['reason']


@pytest.mark.parametrize('stem', ['[19] Lesson02Grammar第1节', '19 - Lesson02Grammar第1节',
                                  'Lesson02 Grammar [19] 第1节'])
def test_range_lesson_preserves_additional_leading_or_bracketed_number(task, stem):
    """英文课号与普通前置编号或括号编号并存时，保留原有多编号复核。"""
    prefix = '课程/Season 1/001-020/'
    ambiguous = prefix + stem + '.mp4'
    put(task, ambiguous, prefix + 'Lesson02Grammar第2节.mp4')
    row = by_rel(plan(task))[ambiguous]
    assert row['status'] == 'conflict' and '多个' in row['reason']


def test_range_lesson_keeps_technical_numbers_and_numeric_section_whitelist(task):
    prefix = '课程/Season 1/001-020/'
    keys = [prefix + stem + '.mp4' for stem in ('[2024] Lesson01 Grammar第1节',
                                                '2024 - Lesson01 Grammar第2节', '02(1)')]
    put(task, *keys)
    rows = by_rel(plan(task))
    assert [rows[k]['original'] for k in keys] == [1, 1, 2]
    assert all(rows[k]['status'] == 'ready' for k in keys)


def test_textbook_terms_sort_by_semester_lesson_and_independent_class(task):
    names = [
        '语文/三年级上下册/三年级上册/第三年级-第2课：乙/课时1_课件3_第二课_乙（上）.flv',
        '语文/三年级上下册/三年级上册/第三年级-第2课：乙/课时2_课件3_第二课_乙（中）.flv',
        '语文/三年级上下册/三年级上册/第三年级-第2课：乙/课时3_课件3_第二课_乙（下）.mpg.flv',
        '语文/三年级上下册/三年级上册/第十课：甲/甲.flv',
        '语文/三年级上下册/三年级下册/第1课：儿歌【上】/第1课_儿歌[上](1).flv',
        '语文/三年级上下册/三年级下册/第1课：儿歌【上】/第1课_儿歌[上](2).flv',
    ]
    put(task, *reversed(names))
    rows = by_rel(plan(task, reorder=True))
    assert [(rows[k]['status'], rows[k]['episode']) for k in names] == [('ready', i) for i in range(1, 7)]
    frozen = dict(rows[names[-1]], status='existing', episode=70)
    assert by_rel(plan(task, [frozen]))[names[-1]]['episode'] == 70


def test_flat_textbook_uses_lesson_semester_and_unique_class_evidence(task):
    names = ['语文/五年级上下册/五年级上册/' + f + '.flv' for f in [
        '01 课时1_课件3_第一课_诗经（上）', '02 课时2_课件3_第一课_诗经（下）',
        '03课件1 秋天与冬天（上）', '04 课件2 秋天与冬天（下）',
        '05 课件1 第三课_楚辞（上）', '06 课件1 第三课_楚辞（下）',
    ]]
    names += ['语文/五年级上下册/五年级下册/' + f + '.flv' for f in [
        '课时1_课件3_第一讲_诗经（上）', '课时2_课件3_第一课_诗经（下）', '课件1 第十课_独立课时']]
    put(task, *reversed(names))
    rows = by_rel(plan(task, reorder=True))
    assert [(rows[k]['status'], rows[k]['episode']) for k in names] == [('ready', i) for i in range(1, 10)]


def test_supplemental_course_uses_verified_sibling_parts_and_grade_order(task):
    names = ['语文/编外课程/' + n + '.flv' for n in
             ['三年级编外课程：彼得潘/彼得潘(上)', '三年级编外课程：彼得潘/彼得潘(下)',
              '十年级编外课程：诗词/古代文学—诗词（上）', '十年级编外课程：诗词/古代文学—诗词（下）']]
    put(task, *reversed(names))
    rows = by_rel(plan(task, reorder=True))
    assert [(rows[k]['status'], rows[k]['episode']) for k in names] == [('ready', i) for i in range(1, 5)]


@pytest.mark.parametrize('bad', [
    ['05 课件1 第三课_汉乐府（上）', '06 课件1 第三课_汉乐府（上）'],
    ['第一课_同题(上) CD1', '第一课_同题(下) CD2'],
    ['第一课_同题(上) Part1', '第一课_同题(下) Part2'],
    ['第一课_同题1080p(上)', '第一课_同题720p(上)'],
    ['第一课_合集(上)', '第一课_合集(下)'],
    ['第一课_甲(上)', '第一课_乙(下)'],
    ['第一课_同题', '第一课_同题(上)'],
    ['课时1_课件1_第七、八课_现代文学(上)', '课时2_课件2_第七、八课_现代文学(下)'],
    ['破解失败！该课程不能试听'],
])
def test_textbook_keeps_ambiguous_or_unusable_sources_in_review_without_blocking_other_lessons(task, bad):
    names = ['文学/五年级上下册/五年级上册/' + n + '.flv' for n in bad + ['第九课_确定（上）', '第九课_确定（下）']]
    put(task, *names)
    rows = by_rel(plan(task, reorder=True))
    assert all(rows[n]['status'] == 'conflict' for n in names[:-2])
    assert all(rows[n]['status'] == 'ready' for n in names[-2:])
    if '第七、八课' in bad[0]:
        assert all('课程顺序待核对：' in rows[n]['reason'] for n in names[:-2])


def test_explicit_textbook_grades_precede_supplement_and_freeze_existing_seasons(task):
    names = ['课程/一年级上下册/一年级上册/第一课.flv', '课程/二年级上下册/二年级上册/第一课.flv',
             '课程/编外课程/一年级编外课程：山河/山河.flv']
    put(task, *names)
    def no_rank(*_):
        pytest.fail('明确年级不能交给模型重排')
    fresh = by_rel(plan(task, ranker=no_rank, reorder=True))
    assert [fresh[n]['season'] for n in names] == [1, 2, 3]
    previous = [dict(fresh[n], season=s, status='existing') for n, s in zip(names, [2, 3, 1])]
    fixed = by_rel(plan(task, previous))
    assert [fixed[n]['season'] for n in names] == [2, 3, 1]
    updated = by_rel(plan(task, previous, reorder=True, ranker=no_rank))
    assert [updated[n]['season'] for n in names] == [1, 2, 3]
    manual = by_rel(plan(task, previous, overrides={names[0]: {'season': 9}}, reorder=True))
    assert manual[names[0]]['season'] == 9


@pytest.mark.parametrize('bad', [
    ['课时1_第一课_题目（上）', '课时1_第一课_题目（下）'],
    ['第一课、二课_合堂', '第1／2课_合堂'],
    ['EP01_第一课_课程（上）', 'EP02_第一课_课程（下）'],
])
def test_textbook_conflicting_exact_session_or_alternate_episode_markers_stay_protected(task, bad):
    files = ['课/三年级上下册/三年级上册/' + name + '.flv' for name in bad]
    put(task, *files)
    assert all(r['status'] == 'conflict' for r in plan(task)['rows'])


def test_textbook_ai_review_does_not_receive_nonadjacent_or_contradictory_class_ranges(task):
    names = ['第一、三课_课程', '第六、七课_另一课程']
    files = ['课/五年级上下册/五年级上册/课时' + str(hour) + '_' + name + part + '.flv'
             for i, name in enumerate(names) for hour, part in
             ([(1, '(上)'), (2, '(下)')] if i == 0 else [(1, '(下)'), (2, '(上)')])]
    put(task, *files)
    assert all(row['status'] == 'conflict' and '课程顺序待核对：' not in row['reason']
               for row in plan(task)['rows'])


def test_bulk_accept_keeps_reviewed_numbers_and_excludes_physical_conflicts(task):
    names = ['课程/第1课 ' + lesson + '.mp4' for lesson in ('入门', '写作', '进阶')]
    put(task, *names, '课程/第10课 正常.mp4')
    rows = by_rel(plan(task))
    blocked = Path(task['target']) / rows[names[-1]]['dest']
    blocked.parent.mkdir(parents=True)
    blocked.write_bytes(b'foreign')
    rows = by_rel(plan(task))
    allowed = {key: row for key, row in rows.items() if row.get('can_accept_current')}
    assert set(allowed) == set(names[:2])
    choices = {key: dict(show=r['show'], season=r['season'], episode=r['episode'], accept=True)
               for key, r in allowed.items()}
    reviewed = by_rel(plan(task, overrides=choices))
    assert all(reviewed[key]['status'] == 'ready' and reviewed[key]['dest'] == rows[key]['dest'] for key in allowed)
    assert reviewed[names[-1]]['status'] == 'conflict' and blocked.read_bytes() == b'foreign'


def test_course_title_number_and_matching_paragraph_ordinals(task):
    names = []
    for lesson, unit in ((2,'一'),(3,'二')):
        folder = f'课程/写作课/第{lesson}讲 观察（{unit}）'
        files = [f'{folder}/（{i}）观察（{unit}）第{han}段.mp4' for i, han in enumerate('一二三四', 1)]
        put(task, *files, f'{folder}/课程导读.mp4')
        names.extend(files)
    rows = by_rel(plan(task))
    assert all(rows[n]['status'] == 'ready' for n in names)
    assert [rows[n]['original'] for n in names] == [1,2,3,4] * 2
    assert all(Path(n).stem[3:] in rows[n]['title'] for n in names)
    assert [rows[n]['episode'] for n in names] == [1,2,3,4,6,7,8,9]


@pytest.mark.parametrize('stem', ['(2)观察（一）第三段','(2)观察（一）第二段 Part 1',
                                  '(2)观察（一）EP03第二段','(2)观察（一）第二段合集',
                                  '(2)观察（一）第二段 v2'])
def test_course_paragraph_ambiguity_is_still_reviewed(task, stem):
    put(task, '课程/写作课/课程说明.mp4', f'课程/写作课/{stem}.mp4')
    assert by_rel(plan(task))[f'课程/写作课/{stem}.mp4']['status'] == 'conflict'


def test_course_paragraph_keeps_title_with_spacing_and_detects_contradictory_label(task):
    valid = '课程/  （０２） 观察（二十） - 第２段.mp4'
    wrong = '课程/（一） 观察（一） 第三段.mp4'
    put(task, valid, wrong, '课程/导读.mp4')
    rows = by_rel(plan(task))
    assert rows[valid]['status'] == 'ready' and rows[valid]['original'] == 2
    assert '观察（二十）' in rows[valid]['title']
    assert rows[wrong]['status'] == 'conflict' and '段号' in rows[wrong]['reason']
