"""用真实的 MoviePilot V3 事件模型测试电影与剧集防重播，只替换 Emby HTTP 传输。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.plugins import embywatchonce as plugin_module
from app.plugins.embywatchonce import EmbyWatchOnce
from app.schemas import WebhookEventInfo

EPISODE = {
    "Id": "27",
    "ServerId": "nas1",
    "Type": "Episode",
    "UserData": {"Played": True},
    "TagItems": [{"Name": "家庭"}],
}


def response(data=None, status=200):
    result = Mock(status_code=status)
    result.json.return_value = data
    return result


def event(*, user="abc", server="客厅", kind="Episode", action="playback.stop", channel="emby"):
    item_id = "51" if kind == "Movie" else "27"
    raw = {
        "Event": action,
        "User": {"Id": user},
        "Item": {
            "Type": kind,
            "Id": item_id,
            "ServerId": "nas1",
            "UserData": {"Played": True},
        },
    }
    if kind == "Episode":
        raw["Item"].update(SeriesId="10", IndexNumber=4)
    # 剧集的通用 item_id 指向整剧，电影的通用 item_id 则指向电影本身。
    return SimpleNamespace(
        event_data=WebhookEventInfo(
            event=action,
            channel=channel,
            server_name=server,
            item_id=raw["Item"].get("SeriesId", item_id),
            json_object=raw,
        )
    )


@pytest.fixture
def setup_plugin(monkeypatch):
    cfg = SimpleNamespace(type="emby", name="客厅", config={"host": "nas:8096", "apikey": "test-key"})
    helper = Mock()
    helper.get_configs.return_value = {"客厅": cfg}
    helper.get_config.side_effect = lambda name: helper.get_configs().get(name)
    monkeypatch.setattr(plugin_module, "MediaServerHelper", lambda: helper)
    http = Mock()
    factory = Mock(return_value=http)
    monkeypatch.setattr(plugin_module, "RequestUtils", factory)
    http.get_res.return_value = response(deepcopy(EPISODE))
    http.post_res.return_value = response(status=204)
    monkeypatch.setattr(EmbyWatchOnce, "RETRY_DELAYS", (0, 0, 0))
    p = EmbyWatchOnce()
    p.init_plugin({"enabled": True, "target": "客厅|abc"})
    return p, http, factory


def test_locks_exact_episode_for_exact_user(setup_plugin):
    p, http, factory = setup_plugin
    p.on_playback_stop(event())
    assert http.get_res.call_args.args[0] == "http://nas:8096/emby/Users/abc/Items/27"
    http.post_res.assert_called_once_with(
        "http://nas:8096/emby/Items/27/Tags/Add",
        json={"Tags": [{"Name": "MP-WatchOnce-abc"}]},
        allow_redirects=False,
    )
    assert factory.call_args.kwargs["headers"]["X-Emby-Token"] == "test-key"
    assert http.get_res.return_value.close.called and http.post_res.return_value.close.called


@pytest.mark.parametrize(
    "kwargs",
    [
        {"user": "other"},
        {"server": "别处"},
        {"kind": "Trailer"},
        {"kind": "Series"},
        {"kind": "Season"},
        {"kind": "Movie", "user": "other"},
        {"server": None},
        {"action": "playback.start"},
        {"channel": "plex"},
    ],
)
def test_ignores_unrelated_events(setup_plugin, kwargs):
    p, http, _ = setup_plugin
    p.on_playback_stop(event(**kwargs))
    http.get_res.assert_not_called()
    http.post_res.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"UserData": {"Played": False}},
        {"UserData": {}},
        {"UserData": {"Played": "true"}},
        {"Id": "10"},
        {"Type": "Season"},
        {"Type": "Movie"},
        {"ServerId": "another"},
        {"TagItems": [{"Name": "MP-WatchOnce-abc"}]},
        {"Tags": ["MP-WatchOnce-abc"]},
    ],
)
def test_requires_matching_watched_episode_and_missing_tag(setup_plugin, changes):
    p, http, _ = setup_plugin
    http.get_res.return_value = response({**EPISODE, **changes})
    p.on_playback_stop(event())
    http.post_res.assert_not_called()


def test_rechecks_when_history_lags(setup_plugin):
    p, http, _ = setup_plugin
    http.get_res.side_effect = [response({**EPISODE, "UserData": {"Played": False}}), response(EPISODE)]
    p.on_playback_stop(event())
    assert http.get_res.call_count == 2
    assert http.post_res.call_count == 1


def test_repeated_delivery_after_ambiguous_write(setup_plugin):
    p, http, _ = setup_plugin
    tagged = {**EPISODE, "Tags": ["MP-WatchOnce-abc"]}
    http.get_res.side_effect = [response(EPISODE), response(tagged), response(status=404)]
    http.post_res.return_value = None
    p.on_playback_stop(event())
    p.on_playback_stop(event())
    assert http.get_res.call_count == 3
    assert http.post_res.call_count == 1


@pytest.mark.parametrize(
    "config",
    [
        None,
        {"enabled": False, "target": "客厅|abc"},
        {"enabled": True},
        {"enabled": True, "target": "客厅|../abc"},
    ],
)
def test_disabled_and_invalid_config_ignore_events(setup_plugin, config):
    p, http, _ = setup_plugin
    p.init_plugin(config)
    assert not p.get_state()
    p.on_playback_stop(event())
    http.get_res.assert_not_called()


def test_disabling_during_read_cancels_write(setup_plugin):
    p, http, _ = setup_plugin

    def stop_and_return(*args, **kwargs):
        p.stop_service()
        return response(EPISODE)

    http.get_res.side_effect = stop_and_return
    p.on_playback_stop(event())
    http.post_res.assert_not_called()


def test_form_lists_enabled_users_including_admins_without_exposing_credentials(setup_plugin):
    p, http, _ = setup_plugin
    http.get_res.return_value = response(
        [
            {"Id": "abc", "Name": "小明", "Policy": {}},
            {"Id": "adm", "Name": "admin", "Policy": {"IsAdministrator": True}},
            {"Id": "off", "Name": "inactive", "Policy": {"IsDisabled": True}},
            {"Id": "oldadm", "Name": "former admin", "Policy": {"IsAdministrator": True, "IsDisabled": True}},
        ]
    )
    form, defaults = p.get_form()
    select = next(f["props"] for f in form[0]["content"] if f["props"].get("model") == "target")
    assert {item["value"]: item["title"] for item in select["items"]} == {
        "客厅|abc": "客厅 / 小明 · MP-WatchOnce-abc",
        "客厅|adm": "客厅 / admin（管理员） · MP-WatchOnce-adm",
    }
    assert "test-key" not in str(form)
    assert select["multiple"] is True
    assert defaults == {"enabled": False, "target": [], "delay_minutes": 0}
    assert any(f["props"].get("model") == "delay_minutes" for f in form[0]["content"])


def test_form_guides_selected_accounts_to_the_correct_emby_rule(setup_plugin):
    import json

    p, http, _ = setup_plugin
    servers = plugin_module.MediaServerHelper().get_configs()
    second = '书房 "B"'
    servers[second] = servers["客厅"]
    http.get_res.side_effect = [
        response([{"Id": "abc", "Name": "小明"}, {"Id": "off", "Policy": {"IsDisabled": True}}]),
        response([{"Id": "abc", "Name": "小华"}]),
    ]
    fields = p.get_form()[0][0]["content"]
    guide = next(f for f in fields if "标签限制模式" in f.get("text", ""))
    assert "屏蔽带有这些标签的项目" in guide["text"]
    assert "家长控制" in guide["text"]
    assert "保存" in guide["text"]
    assert guide["props"]["v-show"] == "Array.isArray(target) && target.length > 0"
    tags = [f["props"] for f in fields if f["props"].get("readonly")]
    assert len(tags) == 2
    for field, server, name in zip(tags, ["客厅", second], ["小明", "小华"], strict=True):
        assert server in field["label"] and name in field["label"]
        assert field["model-value"] == "MP-WatchOnce-abc"
        value = json.dumps(f"{server}|abc", ensure_ascii=False)
        assert field["v-show"] == f"Array.isArray(target) && target.includes({value})"


def test_form_keeps_saved_accounts_tag_available_when_emby_is_offline(setup_plugin):
    p, http, _ = setup_plugin
    p.update_config({"target": ["客厅|abc"], "enabled": False})
    http.get_res.return_value = response(status=503)
    fields = p.get_form()[0][0]["content"]
    tag, = [f["props"] for f in fields if f["props"].get("readonly")]
    assert "客厅" in tag["label"] and "abc" in tag["label"]
    assert tag["model-value"] == "MP-WatchOnce-abc"
    assert any(f["props"].get("type") == "warning" for f in fields)


@pytest.mark.parametrize("kind,item_id,parsed_id", [("Episode", "27", "10"), ("Movie", "51", "51")])
def test_real_emby_form_parser_locks_only_the_played_item(setup_plugin, kind, item_id, parsed_id):
    """从宿主的 Emby 表单解析器进入插件，只锁定已看的电影或具体单集。"""
    import json

    from app.modules.emby.emby import Emby

    p, http, _ = setup_plugin
    # 不配置连接，解析器的可选图片/剧集身份查询将直接跳过。
    parser = object.__new__(Emby)
    raw = event(kind=kind).event_data.json_object
    http.get_res.return_value = response({**EPISODE, "Id": item_id, "Type": kind})
    info = parser.get_webhook_message({"data": json.dumps(raw)}, {})
    assert info.item_id == parsed_id
    info.server_name = "客厅"  # EmbyModule.webhook_parser 从 URL 的 source 填写此字段。
    p.on_playback_stop(SimpleNamespace(event_data=info))
    assert http.get_res.call_args.args[0].endswith(f"/Users/abc/Items/{item_id}")
    http.post_res.assert_called_once_with(
        f"http://nas:8096/emby/Items/{item_id}/Tags/Add",
        json={"Tags": [{"Name": "MP-WatchOnce-abc"}]},
        allow_redirects=False,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"UserData": {"Played": False, "PlaybackPositionTicks": 75000000}},
        {"Type": "Episode"},
        {"TagItems": [{"Name": "MP-WatchOnce-abc"}]},
    ],
)
def test_movie_must_be_watched_match_type_and_lack_tag(setup_plugin, changes):
    p, http, _ = setup_plugin
    http.get_res.return_value = response({**EPISODE, "Id": "51", "Type": "Movie", **changes})
    p.on_playback_stop(event(kind="Movie"))
    assert http.get_res.called
    http.post_res.assert_not_called()


def test_permission_error_does_not_retry_write(setup_plugin):
    p, http, _ = setup_plugin
    http.post_res.return_value = response(status=403)
    p.on_playback_stop(event())
    assert http.get_res.call_count == http.post_res.call_count == 1


def test_sdk_sends_expected_emby_http_requests(monkeypatch):
    """运行宿主实际 HTTP 编码器，以内存响应验证最终 URL、令牌、JSON 和原有标签。"""
    import json

    from requests import Response, Session

    cfg = SimpleNamespace(type="emby", config={"host": "https://nas.invalid/media", "apikey": "test-key"})
    monkeypatch.setattr(
        plugin_module, "MediaServerHelper", lambda: SimpleNamespace(get_config=lambda name: cfg)
    )
    requests_sent = []
    tags = ["家庭"]

    def exchange(self, request, **kwargs):
        requests_sent.append((request.method, request.url))
        assert request.headers["X-Emby-Token"] == "test-key"
        reply = Response()
        reply.status_code = 200
        if request.method == "POST":
            assert request.headers["Content-Type"] == "application/json"
            assert json.loads(request.body) == {"Tags": [{"Name": "MP-WatchOnce-abc"}]}
            tags.append("MP-WatchOnce-abc")
            reply.status_code = 204
            reply._content = b""
        else:
            reply._content = json.dumps({**EPISODE, "Tags": tags}).encode()
        reply._content_consumed = True
        return reply

    monkeypatch.setattr(Session, "send", exchange)
    p = EmbyWatchOnce()
    p.init_plugin({"enabled": True, "target": "客厅|abc"})
    p.on_playback_stop(event())
    p.on_playback_stop(event())
    prefix = "https://nas.invalid/media/emby/"
    assert requests_sent == [
        ("GET", prefix + "Users/abc/Items/27"),
        ("POST", prefix + "Items/27/Tags/Add"),
        ("GET", prefix + "Users/abc/Items/27"),
    ]
    assert tags == ["家庭", "MP-WatchOnce-abc"]


def test_multiple_users_and_servers_have_independent_tags(setup_plugin):
    p, http, _ = setup_plugin
    servers = plugin_module.MediaServerHelper().get_configs()
    servers["书房"] = SimpleNamespace(type="emby", config={"host": "second:8096", "apikey": "test-key"})
    p.init_plugin({"enabled": True, "target": ["客厅|abc", "客厅|def", "书房|abc"]})
    for server, user in [("客厅", "abc"), ("客厅", "def"), ("书房", "abc"), ("书房", "def")]:
        p.on_playback_stop(event(user=user, server=server))
    assert [(c.args[0], c.kwargs["json"]["Tags"][0]["Name"]) for c in http.post_res.call_args_list] == [
        ("http://nas:8096/emby/Items/27/Tags/Add", "MP-WatchOnce-abc"),
        ("http://nas:8096/emby/Items/27/Tags/Add", "MP-WatchOnce-def"),
        ("http://second:8096/emby/Items/27/Tags/Add", "MP-WatchOnce-abc"),
    ]


def test_old_config_migrates_even_if_disabled(setup_plugin):
    p, _, _ = setup_plugin
    old = {"enabled": False, "target": "客厅|abc", "other": 1}
    p.init_plugin(old)
    assert p.get_config() == {**old, "target": ["客厅|abc"]}
    assert not p.get_state()


@pytest.fixture
def delayed(setup_plugin, monkeypatch):
    from threading import Timer

    p, http, _ = setup_plugin
    timers = []
    clock = Mock(return_value=1000)
    monkeypatch.setattr(plugin_module, "time", clock)

    def timer(*args, **kwargs):
        task = Timer(*args, **kwargs)
        task.start = Mock()
        timers.append(task)
        return task

    monkeypatch.setattr(plugin_module, "Timer", timer)
    config = {"enabled": True, "target": ["客厅|abc", "客厅|def"], "delay_minutes": "2"}
    p.init_plugin(config)
    yield p, http, config, clock, timers
    p.init_plugin({"enabled": False})


def fire(timer):
    timer.function(*timer.args, **timer.kwargs)


def test_delay_survives_restart_and_duplicate_notifications(delayed):
    p, http, config, clock, timers = delayed
    p.on_playback_stop(event())
    assert timers[-1].interval == 120
    clock.return_value = 1030
    p.on_playback_stop(event())
    p.on_playback_stop(event(user="def"))
    http.post_res.assert_not_called()
    original_timer = timers[-1]
    p.stop_service()
    restored = EmbyWatchOnce()
    restored.init_plugin({**config, "delay_minutes": 0})
    assert timers[-1].interval == 90
    restored.on_playback_stop(event())
    http.post_res.assert_not_called()
    clock.return_value = 1120
    fire(original_timer)
    http.post_res.assert_not_called()
    fire(timers[-1])
    assert http.post_res.call_args.kwargs["json"]["Tags"] == [{"Name": "MP-WatchOnce-abc"}]
    assert timers[-1].interval == 30
    clock.return_value = 1150
    fire(timers[-1])
    assert http.post_res.call_args.kwargs["json"]["Tags"] == [{"Name": "MP-WatchOnce-def"}]
    assert http.post_res.call_count == 2
    restored.stop_service()


@pytest.mark.parametrize("targets", [[], ["客厅|def"]])
def test_removing_user_cancels_pending_even_if_reselected(delayed, targets):
    p, http, config, clock, timers = delayed
    p.on_playback_stop(event())
    old_timer = timers[-1]
    p.init_plugin({**config, "target": targets})
    p.init_plugin(config)
    clock.return_value = 1200
    fire(old_timer)
    http.post_res.assert_not_called()
    assert len(timers) == 1


@pytest.mark.parametrize("detail", [{"UserData": {"Played": False}}, {"Tags": ["MP-WatchOnce-abc"]}])
def test_delayed_movie_rechecks_watched_state_and_existing_tag(delayed, detail):
    p, http, _, clock, timers = delayed
    movie = {**EPISODE, "Id": "51", "Type": "Movie"}
    http.get_res.return_value = response(movie)
    p.on_playback_stop(event(kind="Movie"))
    http.get_res.return_value = response({**movie, **detail})
    clock.return_value = 1120
    fire(timers[-1])
    assert http.get_res.call_count == 2
    http.post_res.assert_not_called()


def test_delayed_transient_failure_retries(delayed):
    p, http, _, clock, timers = delayed
    p.on_playback_stop(event())
    clock.return_value = 1120
    http.get_res.return_value = response(status=503)
    fire(timers[-1])
    http.post_res.assert_not_called()
    retry = timers[-1].interval
    assert retry > 0
    clock.return_value += retry
    http.get_res.return_value = response(EPISODE)
    fire(timers[-1])
    http.post_res.assert_called_once()


def test_real_timer_applies_delayed_tag_and_drains_durable_queue(setup_plugin):
    from threading import Event

    p, http, _ = setup_plugin
    posted = Event()

    def post(*args, **kwargs):
        posted.set()
        return response(status=204)

    http.post_res.side_effect = post
    try:
        p.init_plugin({"enabled": True, "target": ["客厅|abc"], "delay_minutes": 0.001})
        p.on_playback_stop(event())
        assert posted.wait(5)
    finally:
        p.stop_service()
    assert p.get_data("pending") == []
    assert http.get_res.call_count == 2


def test_overdue_on_restart_and_unwatched_stop(delayed):
    p, http, config, clock, timers = delayed
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False}})
    p.on_playback_stop(event())
    assert not timers
    http.get_res.return_value = response(EPISODE)
    p.on_playback_stop(event())
    p.stop_service()
    clock.return_value += 600
    restarted = EmbyWatchOnce()
    restarted.init_plugin(config)
    assert timers[-1].interval == 0
    fire(timers[-1])
    http.post_res.assert_called_once()
    restarted.stop_service()


def test_disabling_and_reenabling_discards_pending(delayed):
    p, http, config, clock, timers = delayed
    p.on_playback_stop(event())
    p.init_plugin({**config, "enabled": False})
    p.init_plugin(config)
    clock.return_value += 600
    fire(timers[-1])
    assert len(timers) == 1
    http.post_res.assert_not_called()


def test_removing_user_preserves_other_users_deadline(delayed):
    p, http, config, clock, timers = delayed
    p.on_playback_stop(event())
    clock.return_value += 30
    p.on_playback_stop(event(user="def"))
    p.init_plugin({**config, "target": ["客厅|def"]})
    clock.return_value += 120
    fire(timers[-1])
    http.post_res.assert_called_once()
    assert http.post_res.call_args.kwargs["json"]["Tags"] == [{"Name": "MP-WatchOnce-def"}]
