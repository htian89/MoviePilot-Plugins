import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest


MODULE = Path(__file__).resolve().parents[3] / 'plugins.v3/localseriesorganizer/planner.py'


def plan(task, previous=(), **kwargs):
    assert MODULE.exists(), '目录扫描与编号规划器尚未实现'
    spec = importlib.util.spec_from_file_location('local_series_planner', MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.plan(task, list(previous), **kwargs)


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
        path.write_bytes(b'ordinary test file')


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
