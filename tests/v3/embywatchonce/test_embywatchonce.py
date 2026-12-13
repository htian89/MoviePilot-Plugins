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
    p.save_data("unlocked_plays", {})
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


def form_nodes(items):
    for node in items:
        yield node
        yield from form_nodes(node.get("content", []))


def test_form_filters_servers_and_displays_only_account_names(setup_plugin):
    import json

    p, http, _ = setup_plugin
    p.update_config({})
    servers = plugin_module.MediaServerHelper().get_configs()
    servers["Plex"] = SimpleNamespace(type="plex", config={"host": "plex", "apikey": "private"})
    servers["Jellyfin"] = SimpleNamespace(type="jellyfin", config={"host": "jellyfin", "apikey": "private"})
    http.get_res.side_effect = [
        response([
            {"Id": "abc", "Name": "小明", "Policy": {}},
            {"Id": "adm", "Name": "admin", "Policy": {"IsAdministrator": True}},
            {"Id": "off", "Name": "inactive", "Policy": {"IsDisabled": True}},
        ]),
        response({"Items": [{"ItemId": "25", "Name": "动画电影", "CollectionType": "movies"}]}),
    ]
    form, defaults = p.get_form()
    assert "ga-5" in form[0]["props"]["class"].split()
    switch_row, scope, rules, emby = form[0]["content"]
    assert [group["props"]["aria-label"] for group in (scope, rules, emby)] == ["适用账号", "播放规则", "Emby 端设置"]
    assert [n["props"].get("model") for n in form_nodes([scope]) if n["component"] == "VSelect"] == [None, "target"]
    cards = [n for n in form_nodes([rules]) if n["component"] == "fieldset"]
    assert [n["content"][0]["text"] for n in cards] == ["客厅 / 小明", "客厅 / admin"]
    for card, user_id in zip(cards, ("abc", "adm"), strict=True):
        account = "客厅|" + user_id
        account_key = json.dumps(account, ensure_ascii=False)
        assert card["binding"] == {"show": "account", "account": account}
        assert account_key in card["props"]["v-show"]
        fields = [n for n in form_nodes([card]) if n["component"] in ("VSelect", "VTextField")]
        assert {n["binding"]["field"] for n in fields} == {
            "libraries", "completion_mode", "progress_percent", "required_plays", "delay_minutes",
        }
        for node in fields:
            props = node["props"]
            assert node["binding"]["account"] == account
            assert account_key in props["model-value"] and account_key in props["onUpdate:modelValue"]
            assert props["mobile-layout"] is False
    by_label = {n["props"]["label"]: n["props"] for n in form_nodes([cards[0]]) if "label" in n.get("props", {})}
    rules_field = by_label["播放完成条件"]
    assert {i["value"] for i in rules_field["items"]} == {"watched", "progress"}
    progress = by_label["最低播放进度（%）"]
    assert progress["min"] == 1 and progress["max"] == 100 and "completion_mode" in progress["v-show"]
    count = by_label["允许播放次数"]
    assert count["min"] == count["step"] == 1 and "完成条件" in count["hint"]
    assert by_label["屏蔽延迟（分钟）"]["min"] == 0
    libraries = by_label["适用媒体库"]
    assert libraries["items"] == [{"title": "动画电影", "value": "25"}]
    assert libraries["multiple"] and libraries["closable-chips"] and "全部媒体库" in libraries["hint"]
    fields = list(form_nodes(form))
    servers_field, users_field = [f["props"] for f in form_nodes([scope]) if f["component"] == "VSelect"]
    assert servers_field["items"] == ["客厅"]
    assert servers_field["multiple"] and users_field["multiple"]
    assert all(f["mobile-layout"] is False for f in (servers_field, users_field, rules_field))
    assert users_field["model"] == "target"
    options, _ = json.JSONDecoder().raw_decode(users_field["items"][2:].lstrip())
    assert {item["value"]: item["title"] for item in options} == {
        "客厅|abc": "客厅 / 小明",
        "客厅|adm": "客厅 / admin",
    }
    assert "private" not in str(form) and "test-key" not in str(form)
    assert [call.args[0].split("/emby/")[1] for call in http.get_res.call_args_list] == ["Users", "Library/VirtualFolders/Query"]
    assert defaults.pop("watchonce_form") == form
    assert defaults == {
        "enabled": False, "servers": [], "target": [], "delay_minutes": 0, "notify": False,
        "completion_mode": "watched", "progress_percent": 90, "required_plays": 1, "account_rules": {},
    }
    switches = switch_row["content"]
    assert [f["props"]["model"] for f in switches] == ["enabled", "notify"]
    assert all(f["component"] == "VSwitch" for f in switches)
    by_model = {f["props"]["model"]: f["props"] for f in fields if "model" in f.get("props", {})}
    assert by_model["enabled"]["label"] == "启用插件"
    assert by_model["notify"]["label"] == "发送消息通知" and "恢复播放" in by_model["notify"]["hint"]
    assert "item.markplayed" in str(form) and "播放停止" in str(form)


def test_form_guides_selected_accounts_to_the_correct_emby_rule(setup_plugin):
    import json

    p, http, _ = setup_plugin
    servers = plugin_module.MediaServerHelper().get_configs()
    second = '书房 "B"'
    servers[second] = SimpleNamespace(type="emby", config={
        "host": "http://internal-b:8096", "apikey": "test-key",
        "play_host": "https://viewer:private-pass@media.example:8443/reverse/web/index.html?api_key=private-key#!/home",
    })
    http.get_res.side_effect = [
        response([{"Id": "abc", "ServerId": "server-A", "Name": "小明"}, {"Id": "off", "Policy": {"IsDisabled": True}}]),
        response([{"Id": "abc", "ServerId": "server-B", "Name": "小华"}]),
        response({"Items": [{"ItemId": "25", "Name": "客厅电影", "CollectionType": "movies"}]}),
        response({"Items": [{"ItemId": "61", "Name": "书房剧集", "CollectionType": "tvshows"}]}),
    ]
    rules, emby = p.get_form()[0][0]["content"][-2:]
    libraries = [n["props"]["items"] for n in form_nodes([rules]) if n.get("props", {}).get("label") == "适用媒体库"]
    assert libraries == [[{"title": "客厅电影", "value": "25"}], [{"title": "书房剧集", "value": "61"}]]
    guides = [n for n in form_nodes([emby]) if n["component"] == "details"]
    assert len(guides) == 2
    assert "家长控制" in str(guides[0]) and "屏蔽带有这些标签的项目" in str(guides[0])
    assert "保存" in str(guides[0]) and "item.markplayed" in str(guides[1])
    assert guides[0]["props"]["v-show"] == "Array.isArray(target) && target.length > 0"
    assert all(not guide["props"].get("open") for guide in guides)
    rows = [n for n in emby["content"] if any(c.get("props", {}).get("readonly") for c in form_nodes([n]))]
    assert len(rows) == 2
    for row, server, name, page, server_id in zip(
        rows, ["客厅", second], ["小明", "小华"],
        ["http://nas:8096/web/index.html", "https://media.example:8443/reverse/web/index.html"],
        ["server-A", "server-B"], strict=True,
    ):
        nodes = list(form_nodes([row]))
        field, = [n for n in nodes if n.get("props", {}).get("readonly")]
        copy, = [n for n in nodes if n.get("text") == "复制"]
        assert copy["props"]["type"] == "button" and copy["props"]["onClick"]
        assert server in field["props"]["label"] and name in field["props"]["label"]
        assert field["props"]["model-value"] == "MP-WatchOnce-abc"
        value = json.dumps(f"{server}|abc", ensure_ascii=False)
        assert row["props"]["v-show"] == f"Array.isArray(target) && target.includes({value})"
        dialog, = [n for n in nodes if n["component"] == "dialog"]
        assert server in str(dialog) and name in str(dialog)
        link, = [node for node in nodes if node["component"] == "a"]
        assert link in list(form_nodes([dialog]))
        href = f"{page}#!/users/user?userId=abc&tab=parentalcontrol&serverId={server_id}"
        assert link["props"]["href"] == href
        visible_text = [n.get("text") for n in form_nodes([link])]
        assert href in visible_text and any("打开家长控制页面" in (text or "") for text in visible_text)
        assert link["props"]["target"] == "_blank" and "noopener" in link["props"]["rel"].split()
    assert "private-pass" not in str(emby) and "private-key" not in str(emby)


def test_form_keeps_saved_accounts_tag_available_when_emby_is_offline(setup_plugin):
    import json

    p, http, _ = setup_plugin
    p.update_config({"target": ["客厅|abc"], "enabled": False, "account_rules": {"客厅|abc": {"libraries": ["25"]}}})
    http.get_res.return_value = response(status=503)
    form, defaults = p.get_form()
    fields = list(form_nodes(form))
    assert defaults["servers"] == ["客厅"]
    select = next(f["props"] for f in fields if f.get("props", {}).get("model") == "target")
    options, _ = json.JSONDecoder().raw_decode(select["items"][2:].lstrip())
    assert [(item["title"], item["value"]) for item in options] == [("客厅 / abc", "客厅|abc")]
    tag, = [f["props"] for f in fields if f.get("props", {}).get("readonly")]
    assert "客厅" in tag["label"] and "abc" in tag["label"]
    assert tag["model-value"] == "MP-WatchOnce-abc"
    link, = [n for n in fields if n["component"] == "a"]
    assert link["props"]["href"] == "http://nas:8096/web/index.html#!/users/user?userId=abc&tab=parentalcontrol"
    scope = form[0]["content"][1]
    assert any(n.get("props", {}).get("type") == "warning" for n in form_nodes([scope]))
    libraries, = [n["props"] for n in fields if n.get("props", {}).get("label") == "适用媒体库"]
    assert not libraries.get("disabled") and libraries["closable-chips"] and libraries["items"] == []
    assert "无法读取" in libraries["hint"] and "移除" in libraries["hint"]


def test_form_keeps_tag_without_link_when_saved_server_is_removed(setup_plugin):
    p, _, _ = setup_plugin
    plugin_module.MediaServerHelper().get_configs().clear()
    p.update_config({"target": ["已移除|abc"]})
    nodes = list(form_nodes(p.get_form()[0]))
    assert any(n.get("props", {}).get("model-value") == "MP-WatchOnce-abc" for n in nodes)
    assert not any(n["component"] == "a" for n in nodes)
    assert any("此服务器没有可用地址" in n.get("text", "") for n in nodes)


@pytest.mark.parametrize(("config", "expected"), [
    ({"play_host": "javascript:alert(1)", "host": "[::1]:8096/reverse/"}, "http://[::1]:8096/reverse/web/index.html"),
    ({"play_host": "https://emby.example/web/"}, "https://emby.example/web/index.html"),
    ({"play_host": "https://a.example:bad", "host": "file:///etc"}, ""),
])
def test_parental_link_browser_address(config, expected):
    from app.plugins.embywatchonce.form import emby_web_app

    assert emby_web_app(config) == expected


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
    assert p.get_config() == {**old, "target": ["客厅|abc"], "servers": ["客厅"]}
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


def history_rows(plugin):
    return [list(row.values()) for row in plugin.history_records()["data"]]


def test_history_lists_confirmed_tag_once_and_survives_reload(setup_plugin):
    p, http, _ = setup_plugin
    p.save_data("history", [])
    notice = event()
    notice.event_data.json_object["User"]["Name"] = "小明"
    detail = {**EPISODE, "SeriesName": "海岸", "ParentIndexNumber": 1, "IndexNumber": 4, "Name": "归来"}
    http.get_res.side_effect = [response(detail), response({**detail, "Tags": ["MP-WatchOnce-abc"]})]
    p.on_playback_stop(notice)
    p.on_playback_stop(notice)
    restarted = EmbyWatchOnce()
    row, = history_rows(restarted)
    for expected in ["海岸 S01E04 归来", "小明", "客厅", "立即标记", "MP-WatchOnce-abc"]:
        assert expected in row
    http.post_res.assert_called_once()


def test_delayed_history_uses_completion_time_and_preserves_webhook_names(delayed):
    p, http, config, clock, timers = delayed
    p.save_data("history", [])
    notice = event(kind="Movie")
    notice.event_data.json_object["User"]["Name"] = "小华"
    notice.event_data.json_object["Item"]["Name"] = "星海"
    http.get_res.return_value = response({**EPISODE, "Id": "51", "Type": "Movie"})
    p.on_playback_stop(notice)
    assert not history_rows(p)
    p.stop_service()
    restarted = EmbyWatchOnce()
    restarted.init_plugin(config)
    clock.return_value += 120
    fire(timers[-1])
    row, = history_rows(restarted)
    assert all(value in row for value in ["小华", "星海", "延迟标记"])
    assert restarted.get_data("history")[0]["time"] == clock.return_value
    restarted.stop_service()


def test_skips_and_failed_writes_do_not_create_history(setup_plugin):
    p, http, _ = setup_plugin
    p.save_data("history", [])
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False}})
    p.on_playback_stop(event())
    http.get_res.return_value = response(EPISODE)
    http.post_res.return_value = response(status=403)
    p.on_playback_stop(event())
    assert not history_rows(p)
    assert p.history_records()["data"] == []


def test_history_newest_first_and_bounded(setup_plugin, monkeypatch):
    p, http, _ = setup_plugin
    p.save_data("history", [])
    monkeypatch.setattr(p, "HISTORY_LIMIT", 2)
    for name in ("第一部", "第二部", "第三部"):
        http.get_res.return_value = response({**EPISODE, "Type": "Movie", "Id": "51", "Name": name})
        p.on_playback_stop(event(kind="Movie"))
    latest, previous = history_rows(p)
    assert "第三部" in latest and "第二部" in previous
    assert len(p.get_data("history")) == 2


def test_pending_from_previous_version_uses_detail_title_and_user_id(delayed):
    p, http, config, clock, timers = delayed
    p.save_data("history", [])
    p.save_data("pending", [{
        "server": "客厅", "user": "abc", "item_id": "27", "item_type": "Episode",
        "server_id": "nas1", "due": clock.return_value,
    }])
    p.init_plugin(config)
    http.get_res.return_value = response({**EPISODE, "Name": "重逢"})
    fire(timers[-1])
    row, = history_rows(p)
    assert "重逢" in row and "abc" in row and "MP-WatchOnce-abc" in row


def test_upgrade_imports_only_confirmed_log_entries_once(setup_plugin, monkeypatch, tmp_path):
    p, http, _ = setup_plugin
    p.del_data("history")
    monkeypatch.setattr(plugin_module, "settings", SimpleNamespace(LOG_PATH=tmp_path, TZ="Asia/Shanghai"))
    logs = tmp_path / "plugins"
    logs.mkdir()
    prefix = "【INFO】2026-12-06 09:00:00,123 [-] - embywatchonce - "
    filename = logs / "embywatchonce.log"
    filename.with_suffix(".log.1").write_text(prefix + "影视防重播已添加 MP-WatchOnce-abc（客厅，Episode 27）\n")
    filename.write_text(
        prefix + "影视防重播处理失败（客厅，条目 51）\n"
        + prefix.replace("09:00", "09:01") + "影视防重播已添加 MP-WatchOnce-def（客厅，Movie 51）\n"
    )
    def get(url, **kwargs):
        if url.endswith("/Users"):
            return response([{"Id": "abc", "Name": "小明"}, {"Id": "def", "Name": "小华"}])
        assert "/Items?Ids=" in url
        return response({"Items": [{**EPISODE, "Name": "归来"}, {"Id": "51", "Type": "Movie", "Name": "星海"}]})

    http.get_res.side_effect = get
    p.init_plugin({})
    newest, oldest = history_rows(p)
    assert all(v in newest for v in ("小华", "星海", "旧版日志", "MP-WatchOnce-def"))
    assert all(v in oldest for v in ("小明", "归来", "旧版日志", "MP-WatchOnce-abc"))
    reloaded = EmbyWatchOnce()
    reloaded.init_plugin({})
    assert history_rows(reloaded) == [newest, oldest]
    assert http.get_res.call_count == 2
    http.post_res.assert_not_called()


def test_old_log_for_unavailable_server_still_shows_ids(setup_plugin, monkeypatch, tmp_path):
    p, http, _ = setup_plugin
    p.del_data("history")
    monkeypatch.setattr(plugin_module, "settings", SimpleNamespace(LOG_PATH=tmp_path, TZ="Asia/Shanghai"))
    logs = tmp_path / "plugins"
    logs.mkdir()
    (logs / "embywatchonce.log").write_text(
        "【INFO】2026-12-06 09:00:00,123 [-] - embywatchonce - 影视防重播已添加 MP-WatchOnce-abc（旧服务器，Movie 51）\n"
    )
    p.init_plugin({})
    row, = history_rows(p)
    assert all(v in row for v in ("旧服务器", "abc", "条目 51", "旧版日志"))
    http.get_res.assert_not_called()


@pytest.fixture
def replay_case(setup_plugin):
    """模拟 Emby 用该用户的专属标签屏蔽条目，并保留另一用户的标签。"""
    p, http, _ = setup_plugin
    record = {"time": 1000, "server": "客厅", "account": "小明", "item_id": "27",
              "title": "归来", "type": "单集", "mode": "旧版日志", "tag": "MP-WatchOnce-abc"}
    p.save_data("history", [record, {**record, "account": "小李", "tag": "MP-WatchOnce-def"}])
    config = {"enabled": True, "target": ["客厅|abc", "客厅|def"]}
    p.init_plugin(config)
    tags = {"MP-WatchOnce-abc": "101", "MP-WatchOnce-def": "102", "家庭": "103"}
    state = {"played": True, "tags": tags, "fail_unplayed": False, "fail_remove": False, "server_id": "nas1"}
    writes = []

    def get(url, **kwargs):
        path = url.split("/emby/")[1]
        detail = {**EPISODE, "ServerId": state["server_id"],
                  "TagItems": [{"Id": i, "Name": k} for k, i in tags.items()],
                  "UserData": {"Played": state["played"]}}
        if path == "Users/abc":
            return response({"Id": "abc", "ServerId": "nas1", "Name": "小明"})
        if path.startswith("Items?Ids=27"):
            return response({"Items": [detail]})
        assert path.split("?")[0] == "Users/abc/Items/27"
        if "MP-WatchOnce-abc" in tags:
            return response(status=404)
        return response(detail)

    def post(url, json, **kwargs):
        path = url.split("/emby/")[1]
        writes.append(path)
        if path == "Items/27/Tags/Delete":
            assert [pair["Name"] for pair in json["Tags"]] == ["MP-WatchOnce-abc"]
            if state["fail_remove"]:
                return response(status=403)
            tags.pop("MP-WatchOnce-abc", None)
        elif path == "Users/abc/PlayedItems/27/Delete":
            if state["fail_unplayed"]:
                return response(status=403)
            state["played"] = False
        else:
            assert path == "Items/27/Tags/Add"
            assert json["Tags"][0]["Name"] == "MP-WatchOnce-abc"
            tags["MP-WatchOnce-abc"] = "101"
        return response(status=204)

    http.get_res.side_effect, http.post_res.side_effect = get, post
    return p, state, writes, config


def test_replay_migrates_existing_rows_and_delete_button_targets_one_record(replay_case):
    p, state, writes, config = replay_case
    records = p.get_data("history")
    ids = [row["record_id"] for row in records]
    assert len(set(ids)) == 2
    p.init_plugin(config)
    assert ids == [row["record_id"] for row in p.get_data("history")]
    rows = p.history_records()["data"]
    assert [r["record_id"] for r in rows] == ids
    assert [(r["server"], r["account"], r["tag"]) for r in rows] == [
        ("客厅", "小明", "MP-WatchOnce-abc"), ("客厅", "小李", "MP-WatchOnce-def")
    ]
    assert all(r["time_display"] and "play_keys" not in r for r in rows)
    assert p.replay(ids[0])["success"]
    assert p.get_data("history") == [records[1]]
    assert state["played"] is False
    assert set(state["tags"]) == {"家庭", "MP-WatchOnce-def"}
    assert writes == ["Items/27/Tags/Delete", "Users/abc/PlayedItems/27/Delete"]
    assert p.replay(ids[0])["success"]
    p.on_playback_stop(event())
    assert len(writes) == 2
    state["played"] = True
    p.on_playback_stop(event())
    assert writes[-1] == "Items/27/Tags/Add"
    assert p.get_data("history")[0]["record_id"] not in ids
    p.replay(ids[0])
    assert state["played"] is True


@pytest.mark.parametrize("failure", ["fail_remove", "fail_unplayed"])
def test_failed_replay_retains_record_and_can_retry(replay_case, failure):
    from fastapi import HTTPException

    p, state, _, _ = replay_case
    rid = p.get_data("history")[0]["record_id"]
    state[failure] = True
    with pytest.raises(HTTPException):
        p.replay(rid)
    assert len(p.get_data("history")) == 2
    assert "MP-WatchOnce-abc" in state["tags"]
    state[failure] = False
    assert p.replay(rid)["success"]
    assert len(p.get_data("history")) == 1


def test_replay_cancels_only_matching_delayed_task(replay_case, monkeypatch):
    p, _, _, _ = replay_case
    monkeypatch.setattr(p, "_schedule_next", lambda: None)
    a = plugin_module._Item("客厅", "abc", "27", "Episode", "nas1")
    b = plugin_module._Item("客厅", "def", "27", "Episode", "nas1")
    p._queue_item(a, 300)
    p._queue_item(b, 600)
    p.replay(p.get_data("history")[0]["record_id"])
    assert list(p._pending) == [b]
    assert [row["user"] for row in p.get_data("pending")] == ["def"]
    p.init_plugin({})


def test_replay_refuses_changed_server_identity(replay_case):
    from fastapi import HTTPException

    p, state, writes, _ = replay_case
    state["server_id"] = "other"
    with pytest.raises(HTTPException):
        p.replay(p.get_data("history")[0]["record_id"])
    assert not writes
    assert len(p.get_data("history")) == 2


def test_replay_route_requires_active_admin_and_post(replay_case):
    from app.api.dependencies.auth import get_current_user
    from fastapi import FastAPI, Header, HTTPException
    from fastapi.testclient import TestClient

    p, state, writes, _ = replay_case
    routes = p.get_api()
    assert all(route["auth"] == "bear" for route in routes)
    app = FastAPI()
    def current_user(role: str = Header(default="")):
        if not role:
            raise HTTPException(401)
        return SimpleNamespace(is_active=role != "inactive", is_superuser=role == "admin")
    app.dependency_overrides[get_current_user] = current_user
    for route in routes:
        app.add_api_route(route["path"], route["endpoint"], methods=route["methods"], dependencies=route["dependencies"])
    rid = p.get_data("history")[0]["record_id"]
    path = f"/history/{rid}/replay"
    with TestClient(app) as client:
        assert client.get(path, headers={"role": "admin"}).status_code == 405
        assert client.post(path).status_code == 401
        assert client.post(path, headers={"role": "normal"}).status_code == 403
        assert client.post(path, headers={"role": "inactive"}).status_code == 401
        assert client.get("/history/records", headers={"role": "normal"}).status_code == 403
        assert client.get("/history/records", headers={"role": "admin"}).json()["data"][0]["record_id"] == rid
        batch = "/history/replay-batch"
        assert client.post(batch, json={"record_ids": [rid]}).status_code == 401
        assert client.post(batch, json={"record_ids": [rid]}, headers={"role": "normal"}).status_code == 403
        for invalid in ([], [rid] * 101, [rid, None]):
            assert client.post(batch, json={"record_ids": invalid}, headers={"role": "admin"}).status_code == 422
        assert not writes
        assert client.post(path, headers={"role": "admin"}).json()["success"]
        assert state["played"] is False


def test_batch_replay_reports_each_result_and_keeps_failed_rows(replay_case):
    plugin, state, writes, _ = replay_case
    first, other = plugin.get_data("history")
    other["server"] = "已离线"
    plugin.save_data("history", [first, other])
    good_id, offline_id = first["record_id"], other["record_id"]
    outcome = plugin.replay_batch([offline_id, good_id, good_id])["data"]
    assert outcome["succeeded"] == [good_id]
    assert [failure["record_id"] for failure in outcome["failed"]] == [offline_id]
    assert "Emby" in outcome["failed"][0]["message"]
    assert plugin.get_data("history") == [other]
    assert state["played"] is False and set(state["tags"]) == {"家庭", "MP-WatchOnce-def"}
    old_writes = writes.copy()
    assert plugin.replay_batch([good_id])["data"] == {"succeeded": [good_id], "failed": []}
    assert writes == old_writes


def test_replay_handles_already_unlocked_record_without_resetting_progress(replay_case):
    p, state, writes, _ = replay_case
    state["tags"].pop("MP-WatchOnce-abc")
    state["played"] = False
    assert p.replay(p.get_data("history")[0]["record_id"])["success"]
    assert not writes
    assert len(p.get_data("history")) == 1


def play(session, percent, **kwargs):
    message = event(**kwargs)
    raw = message.event_data.json_object
    raw["PlaybackInfo"] = {"PlaySessionId": session, "PositionTicks": percent}
    raw["Item"]["RunTimeTicks"] = 100
    return message


@pytest.fixture
def counted(setup_plugin):
    p, http, _ = setup_plugin
    config = {"enabled": True, "servers": ["客厅"], "target": ["客厅|abc", "客厅|def"],
              "completion_mode": "progress", "progress_percent": "80", "required_plays": "2"}
    p.save_data("completions", {})
    p.init_plugin(config)
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False}})
    yield p, http, config
    p.init_plugin({"enabled": False})


def test_counted_sessions_survive_restart_and_scope_per_account(counted):
    p, http, config = counted
    p.on_playback_stop(play("early", 79))
    p.on_playback_stop(play("one", 80))
    p.on_playback_stop(play("two", 90, user="def"))
    p.stop_service()
    p = EmbyWatchOnce()
    p.init_plugin(config)
    p.on_playback_stop(play("one", 81))
    http.post_res.assert_not_called()
    p.on_playback_stop(play("two", 80))
    p.on_playback_stop(play("three", 82, user="def"))
    assert [c.kwargs["json"]["Tags"][0]["Name"] for c in http.post_res.call_args_list] == [
        "MP-WatchOnce-abc", "MP-WatchOnce-def"]


@pytest.mark.parametrize("mode", ["watched", "progress"])
def test_watched_is_full_progress_but_short_replay_does_not_increment(counted, mode):
    p, http, config = counted
    p.init_plugin({**config, "completion_mode": mode})
    http.get_res.return_value = response(EPISODE)
    p.on_playback_stop(play("one", 20))  # 已看计作 100%
    p.on_playback_stop(play("two", 10))  # 已看状态仍在，短暂重播
    http.post_res.assert_not_called()
    last = play("three", 91)
    last.event_data.json_object["PlaybackInfo"]["PlayedToCompletion"] = True
    p.on_playback_stop(last)
    http.post_res.assert_called_once()


def test_manual_watched_notification_and_retry(counted):
    p, http, config = counted
    p.init_plugin({**config, "required_plays": 1})
    p.on_playback_stop(play("manual", 0, action="item.markplayed"))
    http.post_res.assert_not_called()
    http.get_res.return_value = response(EPISODE)
    p.on_playback_stop(play("manual", 0, action="item.markplayed"))
    http.post_res.assert_called_once()


def test_only_configured_server_can_process_events(counted):
    p, http, config = counted
    p.init_plugin({**config, "servers": [], "required_plays": 1})
    p.on_playback_stop(play("other", 100))
    assert not p.get_state()
    http.get_res.assert_not_called()


def test_progress_only_delay_starts_at_second_completion_and_survives_restart(delayed, monkeypatch):
    p, http, config, clock, timers = delayed
    config = {**config, "completion_mode": "progress", "progress_percent": 85, "required_plays": 2, "notify": True}
    notify = Mock()
    monkeypatch.setattr(EmbyWatchOnce, "post_message", notify)
    p.init_plugin(config)
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False}})
    p.on_playback_stop(play("first", 85))
    assert not timers
    clock.return_value += 10
    p.on_playback_stop(play("second", 86))
    assert timers[-1].interval == 120
    p.stop_service()
    p = EmbyWatchOnce()
    p.init_plugin(config)
    p.on_playback_stop(play("second", 86))
    notify.assert_not_called()
    clock.return_value += 120
    fire(timers[-1])
    http.post_res.assert_called_once()
    notify.assert_called_once()
    assert p.get_data("pending") == []


@pytest.mark.parametrize("enabled", [False, True])
def test_configured_notification_for_successful_replay(replay_case, enabled, monkeypatch):
    p, _, _, config = replay_case
    p.init_plugin({**config, "notify": enabled})
    notify = Mock(side_effect=RuntimeError("channel unavailable"))
    monkeypatch.setattr(p, "post_message", notify)
    rid = p.get_data("history")[0]["record_id"]
    assert p.replay(rid)["success"]
    assert p.replay(rid)["success"]
    assert notify.call_count == int(enabled)


@pytest.mark.parametrize("required", [1, 2])
def test_old_stop_after_replay_cannot_count_in_new_cycle(replay_case, required):
    p, state, writes, config = replay_case
    config = {**config, "completion_mode": "progress", "progress_percent": 80, "required_plays": required}
    p.init_plugin(config)
    p.replay(p.get_data("history")[0]["record_id"])  # 从未看开始
    for i in range(required):
        p.on_playback_stop(play(f"old-{i}", 90))
    assert writes[-1] == "Items/27/Tags/Add"
    p.replay(p.get_data("history")[0]["record_id"])
    n = len(writes)
    p.stop_service()
    p = EmbyWatchOnce()
    p.init_plugin(config)
    for i in range(required):
        p.on_playback_stop(play(f"old-{i}", 90))
    for i in range(required - 1):
        p.on_playback_stop(play(f"new-{i}", 80))
    assert len(writes) == n
    assert state["played"] is False
    p.on_playback_stop(play("new-final", 80))
    assert writes[n:] == ["Items/27/Tags/Add"]


@pytest.mark.parametrize("mode", ["progress", "watched"])
def test_new_play_count_on_short_replay_is_not_another_completion(counted, mode):
    p, http, config = counted
    p.init_plugin({**config, "completion_mode": mode})
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": True, "PlayCount": 1}})
    p.on_playback_stop(play("full", 100))
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": True, "PlayCount": 2}})
    p.on_playback_stop(play("early-exit", 5))
    http.post_res.assert_not_called()
    p.on_playback_stop(play("full-again", 100))
    http.post_res.assert_called_once()


def test_snapshot_progress_can_cross_threshold_again_after_a_short_session(counted):
    p, http, _ = counted
    for session, value in [("one", 85), ("still-high", 85), ("restarted", 20), ("two", 92)]:
        message = event()
        raw = message.event_data.json_object
        raw["PlaybackInfo"] = {"PlaySessionId": session}
        raw["Item"]["UserData"] = {"Played": False, "PlayedPercentage": value}
        http.get_res.return_value = response({**EPISODE, "UserData": raw["Item"]["UserData"]})
        p.on_playback_stop(message)
        if session != "two":
            http.post_res.assert_not_called()
    http.post_res.assert_called_once()


def test_unidentified_rewatch_can_use_new_authoritative_watched_state(replay_case):
    p, state, writes, _ = replay_case
    p.replay(p.get_data("history")[0]["record_id"])
    state["played"] = True
    p.on_playback_stop(event())
    p.replay(p.get_data("history")[0]["record_id"])
    n = len(writes)
    p.on_playback_stop(event())
    assert len(writes) == n
    state["played"] = True
    p.on_playback_stop(event())
    assert writes[n:] == ["Items/27/Tags/Add"]


def test_unknown_notification_cannot_increment_when_live_playcount_changes(counted):
    p, http, _ = counted
    notice = play("", 82)
    for count in (1, 2):
        http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False, "PlayCount": count}})
        p.on_playback_stop(notice)
    http.post_res.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"required_plays": 0}, {"required_plays": 1.5}, {"progress_percent": 101},
    {"progress_percent": "nan"}, {"completion_mode": "unknown"},
])
def test_invalid_completion_rule_does_not_block(counted, changes):
    p, http, config = counted
    p.init_plugin({**config, **changes})
    p.on_playback_stop(play("test", 100))
    assert not p.get_state()
    http.get_res.assert_not_called()
