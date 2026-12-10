from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest


PLUGIN = Path(__file__).resolve().parents[3] / 'plugins.v3/customrsssubscribe'
spec = spec_from_file_location('rss_detail_engine', PLUGIN / 'engine.py')
engine = module_from_spec(spec)
spec.loader.exec_module(engine)

SITE = 'https://tracker.test'
FEED = {'id': 'tv', 'name': 'TV', 'url': SITE + '/rss.php?passkey=private',
        'downloader': 'qb', 'save_path': '/downloads'}
DOWNLOAD = SITE + '/download.php?downhash=private'
HASH = 'a' * 40


@pytest.fixture
def store(tmp_path):
    return engine.HistoryStore(tmp_path / 'history.sqlite3')


@pytest.mark.parametrize(('fields', 'path'), [
    ({'link': SITE + '/details.php?hit=1&id=17&passkey=private#private'}, '/details.php?id=17'),
    ({'link': DOWNLOAD, 'guid': '/detail/81?signature=private'}, '/detail/81'),
    ({'link': '/torrents/77?token=private'}, '/torrents/77'),
    ({'link': '/torrents.php?id=2&torrentid=9&secret=private'}, '/torrents.php?id=2&torrentid=9'),
])
def test_saves_only_navigable_identity_from_rss(store, fields, path):
    record = store.prepare(FEED, {'title': 'Film', **fields}, DOWNLOAD)
    store.finish(record, 'qb', HASH)
    assert store.query()['items'][0].get('detail_url') == SITE + path
    assert store.add_favorite(record).get('detail_url') == SITE + path


@pytest.mark.parametrize('candidate', [
    'javascript:alert(1)', 'magnet:?xt=urn:btih:' + HASH,
    'https://user:secret@tracker.test/details.php?id=1',
    'https://tracker.test.evil.example/details.php?id=1',
    'https://tracker.test:8888/details.php?id=1', 'https://tracker.test:0/detail/1', 'http://tracker.test/detail/1',
    'https://tracker.test\\@evil.example/details.php?id=1',
    '/download.php?downhash=private', '/download/12/secret.torrent', '/announce?id=1',
    '/details.php?id=1&id=2', '/torrents.php?action=download&id=1',
    '/private/secret/details.php?id=1', '/torrents/1/secret', '/detail/12.torrent',
    '/detail/' + HASH, 'https://[bad-host/details.php?id=1',
])
def test_signed_download_and_unrelated_links_stay_private(candidate):
    assert engine._detail_page(FEED['url'], candidate) == ''


def test_rediscovery_backfills_same_feed_without_adding_history_or_losing_favorite(store):
    record = store.prepare(FEED, {'title': 'Film'}, DOWNLOAD)
    store.finish(record, 'qb', HASH)
    favorite = store.add_favorite(record)['id']
    other = dict(FEED, url='https://other.test/rss')
    assert store.prepare(other, {'title': 'Film', 'link': 'https://other.test/detail/2'}, DOWNLOAD) is None
    assert store.get_favorite(favorite).get('detail_url') == ''
    assert store.prepare(FEED, {'title': 'Film', 'link': '/detail/23?sig=private'}, DOWNLOAD) is None
    row, = store.query()['items']
    assert (row['id'], row['detail_url']) == (record, SITE + '/detail/23')
    store.delete_history(record)
    store = engine.HistoryStore(store.path)
    assert store.query_favorites()['items'][0]['detail_url'] == SITE + '/detail/23'

    def submit(snapshot, verify):
        verify(HASH)
        return engine.ExistingTask('qb', HASH)

    assert store.redownload_favorite(favorite, submit)['reused']
    assert store.query()['total'] == 0
    assert store.get_favorite(favorite)['detail_url'] == SITE + '/detail/23'
    def create(snapshot, verify):
        verify(HASH)
        return engine.CreatedTask('qb', HASH, 123, 'qbittorrent')
    assert store.redownload_favorite(favorite, create)['success']
    assert store.query()['items'][0]['detail_url'] == SITE + '/detail/23'


def test_detached_favorite_learns_detail_from_original_enclosure(store):
    record = store.prepare(FEED, {'title': 'Film'}, DOWNLOAD)
    store.finish(record, 'qb', HASH)
    store.add_favorite(record)
    store.delete_history(record)
    store.prepare(FEED, {'title': 'Film', 'link': '/detail/4'}, DOWNLOAD)
    assert store.query_favorites()['items'][0].get('detail_url') == SITE + '/detail/4'


def test_detached_favorite_with_rotated_enclosure_learns_only_after_hash_verification(store):
    record = store.prepare(FEED, {'title': 'Film'}, DOWNLOAD)
    store.finish(record, 'qb', HASH)
    store.add_favorite(record)
    store.delete_history(record)
    renewed = SITE + '/download.php?downhash=rotated'
    record = store.prepare(FEED, {'title': 'Film', 'link': '/detail/36'}, renewed)
    assert store.query_favorites()['items'][0]['detail_url'] == ''
    store.claim_hash(renewed, HASH)
    store.finish(record, 'qb', HASH)
    assert store.query_favorites()['items'][0]['detail_url'] == SITE + '/detail/36'


def test_verified_rotated_enclosure_can_fill_missing_page_only_with_same_source(store):
    record = store.prepare(FEED, {'title': 'Film'}, DOWNLOAD)
    store.finish(record, 'qb', HASH)
    store.add_favorite(record)
    for site in ('https://other.test', SITE):
        feed = dict(FEED, url=site + '/rss.php?passkey=private')
        renewed = site + '/download.php?downhash=rotated'
        store.prepare(feed, {'title': 'Film', 'link': '/detail/96'}, renewed)
        with pytest.raises(engine.DuplicateTorrent):
            store.claim_hash(renewed, HASH)
        expected = SITE + '/detail/96' if site == SITE else ''
        assert store.query()['items'][0].get('detail_url') == expected
        assert store.query_favorites()['items'][0].get('detail_url') == expected


def test_schema_upgrade_recovers_only_identifiable_legacy_records_and_detached_favorites(store):
    def save(enclosure):
        identifier = store.prepare(FEED, {'title': 'Film'}, SITE + enclosure)
        store.finish(identifier, 'qb', f'{identifier:040x}')
        return identifier

    detached = save('/download.php?id=51&passkey=private')
    store.add_favorite(detached)
    store.delete_history(detached)
    original = save('/download.php?id=52&sign=private')
    legacy = save('/download.php?id=53&sign=private')
    opaque = save('/download.php?downhash=private')
    with store._connection() as db:
        db.execute('UPDATE downloads SET favorite_settings=NULL WHERE id=?', (legacy,))
        for table in ('downloads', 'rss_favorites'):
            if any(row['name'] == 'detail_url' for row in db.execute(f'PRAGMA table_info({table})')):
                db.execute(f'ALTER TABLE {table} DROP COLUMN detail_url')

    upgraded = engine.HistoryStore(store.path)
    items = {row['id']: row for row in upgraded.query()['items']}
    assert items[original].get('detail_url') == SITE + '/details.php?id=52'
    assert items[legacy].get('detail_url') == ''
    assert items[opaque].get('detail_url') == ''
    assert upgraded.query_favorites()['items'][0].get('detail_url') == SITE + '/details.php?id=51'
    upgraded.backfill_detail_urls([dict(FEED, id='different'), dict(FEED, url=SITE + '/other-rss')])
    assert upgraded.add_favorite(legacy).get('detail_url') == ''
    upgraded.backfill_detail_urls([FEED])
    assert upgraded.query_favorites()['items'][0]['detail_url'] == SITE + '/details.php?id=53'
    assert upgraded.get_favorite(1)['detail_url'] == SITE + '/details.php?id=51'


@pytest.mark.parametrize('rotate', [True, False])
@pytest.mark.parametrize('new_link', ['/detail/19', ''])
def test_failed_row_adopted_by_new_subscription_origin_uses_its_detail(store, rotate, new_link):
    shared = 'https://cdn.test/item'
    record = store.prepare(FEED, {'title': 'Old', 'link': '/detail/18'}, shared)
    store.claim_hash(shared, HASH)
    store.fail(record, 'failure')
    replacement = dict(FEED, url='https://other.test/rss')
    item = {'title': 'New', 'link': new_link}
    url = shared + '/rotated' if rotate else shared
    if rotate:
        store.prepare(replacement, item, url)
        with pytest.raises(engine.DuplicateTorrent):
            store.claim_hash(url, HASH)
    else:
        store.prepare(replacement, item, url)
    with store._connection() as db:
        db.execute("UPDATE downloads SET next_retry_at='2001-01-01T00:00:00+00:00' WHERE id=?", (record,))
    pending, = store.due_items(replacement)
    assert store.prepare(replacement, pending, url, rediscovered=False) == record
    store.finish(record, 'qb', HASH)
    expected = 'https://other.test' + new_link if new_link else ''
    assert store.query()['items'][0]['detail_url'] == expected
    assert store.add_favorite(record)['detail_url'] == expected
