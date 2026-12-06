"""验证市场安装的 V3 实现能读取本地版配置及 SQLite 去重记录。"""

from app.plugins.customrsssubscribe import CustomRssSubscribe
from app.plugins.customrsssubscribe.engine import HistoryStore, parse_feeds


def test_market_plugin_reuses_local_config_and_history(monkeypatch, tmp_path):
    plugin = CustomRssSubscribe()
    assert plugin.get_data_path().name == "CustomRssSubscribe"
    monkeypatch.setattr(plugin, "get_data_path", lambda: tmp_path)

    config = {
        "enabled": True,
        "feeds": '[{"id":"tv","url":"https://example.test/rss","interval_minutes":15,'
                 '"downloader":"qb","save_path":"/downloads/tv"}]',
    }
    feed, = parse_feeds(config["feeds"])
    item = {"title": "First episode", "enclosure": "https://example.test/first.torrent"}
    store = HistoryStore(tmp_path / "history.sqlite3")
    record_id = store.prepare(feed, item, item["enclosure"])
    store.finish(record_id, "qb", "a" * 40)

    plugin.init_plugin(config)
    job, retry_job = plugin.get_service()
    assert retry_job['kwargs']['minutes'] == 1
    assert job["kwargs"]["minutes"] == 15
    assert job["func_kwargs"]["feed_id"] == "tv"
    monkeypatch.setattr(plugin, "_fetch", lambda feed: [item])
    result = job["func"](**job["func_kwargs"])
    assert result["duplicate"] == 1
    assert result["downloaded"] == 0
    assert plugin.history()["total"] == 1
