"""各个 Emby 账号的规则、媒体库范围和持久化延迟任务。"""

from urllib.parse import parse_qs, urlsplit

import pytest
from app.plugins import embywatchonce as plugin_module

from tests.v3.embywatchonce.test_embywatchonce import (
    EPISODE,
    event,
    fire,
    play,
    response,
)

pytest_plugins = ("tests.v3.embywatchonce.test_embywatchonce",)


def configure(plugin, base, **overrides):
    plugin.init_plugin({**base, "account_rules": {f"客厅|{uid}": rule for uid, rule in overrides.items()}})


def test_form_metadata_is_never_persisted_with_account_preferences(delayed):
    p, _, config, _, _ = delayed
    saved = {**config, "servers": ["客厅"], "account_rules": {"客厅|abc": {"libraries": ["kids"]}}}
    received = {**saved, "watchonce_form": [{"component": "div", "text": "outdated"}]}
    p.update_config(received)
    p.init_plugin(received)
    assert p.get_config() == saved


def library_response(http, *, memberships, media=EPISODE):
    """模拟同一账号的详情和按媒体库递归查询的实际返回形状。"""
    def get(url, **kwargs):
        parts = urlsplit(url)
        path = parts.path.removeprefix("/emby/").split("/")
        assert path[0] == "Users" and path[2] == "Items"
        if len(path) == 4:
            assert path[3] == media["Id"]
            return response(media)
        query = parse_qs(parts.query)
        assert query["Recursive"][0].lower() == "true"
        assert query["Ids"] == [media["Id"]]
        parent, = query["ParentId"]
        result = memberships[path[1], parent]
        if type(result) is int:
            return response(status=result)
        if isinstance(result, bool):
            result = {"Items": [media] if result else []}
        return response(result)
    http.get_res.side_effect = get


def test_accounts_override_only_their_own_fields_and_keep_legacy_defaults(delayed):
    p, http, config, clock, timers = delayed
    base = {**config, "completion_mode": "progress", "progress_percent": 75,
            "required_plays": 2, "delay_minutes": 0}
    configure(p, base, abc={"progress_percent": 90, "delay_minutes": 2})
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False}})
    for uid in ("abc", "def"):
        p.on_playback_stop(play("one", 80, user=uid))
        p.on_playback_stop(play("two", 85, user=uid))
    assert [call.kwargs["json"]["Tags"][0]["Name"] for call in http.post_res.call_args_list] == ["MP-WatchOnce-def"]
    assert not timers
    p.on_playback_stop(play("three", 90))
    p.on_playback_stop(play("four", 95))
    assert timers[-1].interval == 120
    clock.return_value += 120
    fire(timers[-1])
    assert http.post_res.call_args.kwargs["json"]["Tags"][0]["Name"] == "MP-WatchOnce-abc"


@pytest.mark.parametrize("kind,item_id", [("Movie", "51"), ("Episode", "27")])
def test_only_scoped_items_count_and_unrestricted_account_works(delayed, kind, item_id):
    p, http, config, _, _ = delayed
    configure(p, {**config, "delay_minutes": 0}, abc={"required_plays": 2, "libraries": ["tv", "movie"]})
    media = {**EPISODE, "Id": item_id, "Type": kind}
    memberships = {("abc", "tv"): False, ("abc", "movie"): False}
    library_response(http, memberships=memberships, media=media)
    message = play("outside", 100, kind=kind)
    message.event_data.json_object["Item"]["ParentId"] = "tv"
    p.on_playback_stop(message)
    assert not p.get_data("completions")
    p.on_playback_stop(play("unscoped", 100, kind=kind, user="def"))
    assert http.post_res.call_args.kwargs["json"]["Tags"][0]["Name"] == "MP-WatchOnce-def"
    memberships["abc", "tv"] = True
    p.on_playback_stop(play("first", 100, kind=kind))
    assert http.post_res.call_count == 1
    p.on_playback_stop(play("second", 100, kind=kind))
    assert http.post_res.call_args.kwargs["json"]["Tags"][0]["Name"] == "MP-WatchOnce-abc"


def test_same_user_id_on_another_server_keeps_its_own_rule(delayed):
    p, http, config, _, _ = delayed
    servers = plugin_module.MediaServerHelper().get_configs()
    servers["卧室"] = servers["客厅"]
    base = {**config, "target": ["卧室|abc", "客厅|abc"], "delay_minutes": 0}
    configure(p, base, abc={"required_plays": 2})
    p.on_playback_stop(play("one", 100))
    http.post_res.assert_not_called()
    p.on_playback_stop(play("one", 100, server="卧室"))
    http.post_res.assert_called_once()


@pytest.mark.parametrize("bad", [
    {"required_plays": 0}, {"libraries": "tv"}, {"libraries": [None]}, {"delay_minutes": -1}, None,
])
def test_invalid_rule_disables_only_its_account(delayed, bad):
    p, http, config, _, _ = delayed
    configure(p, {**config, "delay_minutes": 0}, abc=bad)
    assert p.get_state()
    p.on_playback_stop(event())
    http.get_res.assert_not_called()
    p.on_playback_stop(event(user="def"))
    http.post_res.assert_called_once()


@pytest.mark.parametrize("failure", [503, {"Unexpected": []}])
def test_scoped_pending_survives_library_query_failure_then_rechecks_membership(delayed, failure):
    p, http, config, clock, timers = delayed
    configure(p, config, abc={"libraries": ["kids"]})
    memberships = {("abc", "kids"): True}
    library_response(http, memberships=memberships)
    p.on_playback_stop(event())
    memberships["abc", "kids"] = failure
    clock.return_value += 120
    fire(timers[-1])
    http.post_res.assert_not_called()
    assert len(p.get_data("pending")) == 1
    clock.return_value += timers[-1].interval
    memberships["abc", "kids"] = True
    fire(timers[-1])
    http.post_res.assert_called_once()
    assert p.get_data("pending") == []


def test_changed_library_scope_rechecks_even_for_previously_unrestricted_job(delayed):
    p, http, config, clock, timers = delayed
    p.on_playback_stop(event())
    configure(p, config, abc={"libraries": ["kids"]})
    library_response(http, memberships={("abc", "kids"): False})
    clock.return_value += 120
    fire(timers[-1])
    http.post_res.assert_not_called()
    assert p.get_data("pending") == []


@pytest.mark.parametrize("changed", [{"completion_mode": "watched"}, {"progress_percent": 99}])
def test_incompatible_pending_playback_evidence_cannot_execute(delayed, changed):
    p, http, config, clock, timers = delayed
    config = {**config, "completion_mode": "progress", "progress_percent": 75}
    p.init_plugin(config)
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False}})
    p.on_playback_stop(play("one", 80))
    configure(p, config, abc=changed)
    clock.return_value += 120
    fire(timers[-1])
    http.post_res.assert_not_called()
    assert p.get_data("pending") == []


@pytest.mark.parametrize("legacy_mode,override,expected", [
    ("progress", {}, True),
    ("progress", {"completion_mode": "watched"}, False),
    ("watched", {}, False),
])
def test_unsigned_progress_job_from_previous_version(delayed, legacy_mode, override, expected):
    p, http, config, clock, timers = delayed
    p.save_data("pending", [{
        "server": "客厅", "user": "abc", "item_id": "27", "item_type": "Episode", "server_id": "nas1",
        "due": clock.return_value, "require_watched": False, "play_keys": ["play:legacy"],
    }])
    configure(p, {**config, "completion_mode": legacy_mode, "progress_percent": 80}, abc=override)
    http.get_res.return_value = response({**EPISODE, "UserData": {"Played": False}})
    if timers:
        fire(timers[-1])
    assert http.post_res.call_count == int(expected)
    assert p.get_data("pending") == []


def test_extra_required_play_keeps_confirmed_count_but_waits_for_new_play(delayed):
    p, http, config, clock, timers = delayed
    p.on_playback_stop(play("one", 100))
    configure(p, config, abc={"required_plays": 2})
    clock.return_value += 120
    fire(timers[-1])
    p.on_playback_stop(play("one", 100))
    assert not p.get_data("pending")
    http.post_res.assert_not_called()
    p.on_playback_stop(play("two", 100))
    assert [row["due"] for row in p.get_data("pending")] == [clock.return_value + 120]


def test_changed_scope_resets_only_affected_partial_count(delayed):
    p, http, config, _, _ = delayed
    base = {**config, "required_plays": 2, "delay_minutes": 0}
    p.init_plugin(base)
    for uid in ("abc", "def"):
        p.on_playback_stop(play("one", 100, user=uid))
    configure(p, base, abc={"libraries": ["tv"]})
    library_response(http, memberships={("abc", "tv"): True})
    for uid in ("abc", "def"):
        p.on_playback_stop(play("two", 100, user=uid))
    assert [call.kwargs["json"]["Tags"][0]["Name"] for call in http.post_res.call_args_list] == ["MP-WatchOnce-def"]


def test_lowering_required_plays_keeps_earlier_sessions_in_the_unlock_record(delayed):
    p, _, config, _, _ = delayed
    base = {**config, "required_plays": 2, "delay_minutes": 0}
    p.init_plugin(base)
    p.on_playback_stop(play("old", 100))
    configure(p, base, abc={"required_plays": 1})
    p.on_playback_stop(play("new", 100))
    assert p.get_data("history")[0]["play_keys"] == ["play:old", "play:new"]
