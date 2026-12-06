from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.plugins import embyaccessschedule as plugin_module
from app.plugins.embyaccessschedule import EmbyAccessSchedule

ACCOUNT = {"server": "NAS", "server_id": "nas1", "user_id": "user1", "name": "测试用户"}
DENY = {**ACCOUNT, "week": [[] for _ in range(7)]}


@pytest.fixture
def host(monkeypatch):
    storage = {}
    policy = {"IsDisabled": False, "IsAdministrator": False, "BlockedTags": ["private"]}
    def user():
        return {"Id": "user1", "ServerId": "nas1", "Name": "测试用户", "Policy": deepcopy(policy)}

    def response(payload=None):
        obj = Mock(status_code=200)
        obj.json.return_value = payload
        return obj

    def get(url, **kwargs):
        if url.endswith("Users/Query"):
            return response({"Items": [user(), {**user(), "Id": "admin", "Policy": {"IsAdministrator": True}}],
                             "TotalRecordCount": 2})
        assert url.endswith("Users/user1")
        if http.offline:
            return None
        return response(user())

    def post(url, json, **kwargs):
        assert url.endswith("Users/user1/Policy")
        assert kwargs.get("allow_redirects") is False
        policy.update(deepcopy(json))
        return response()

    cfg = SimpleNamespace(type="emby", config={"host": "http://nas.test:8096", "apikey": "test-only"})
    helper = Mock()
    helper.get_config.side_effect = lambda name: cfg if name == "NAS" else None
    helper.get_configs.return_value = {"NAS": cfg}
    http = Mock(offline=False)
    http.get_res.side_effect = get
    http.post_res.side_effect = post
    monkeypatch.setattr(plugin_module, "MediaServerHelper", lambda: helper)
    def transport(**kwargs):
        assert kwargs["verify"] is True
        assert kwargs["headers"]["X-Emby-Token"] == "test-only"
        return http
    monkeypatch.setattr(plugin_module.emby, "RequestUtils", transport)
    def new_plugin():
        p = EmbyAccessSchedule()
        monkeypatch.setattr(p, "get_data", lambda key: deepcopy(storage.get(key)))
        monkeypatch.setattr(p, "save_data", lambda key, value: storage.update({key: deepcopy(value)}))
        monkeypatch.setattr(p, "update_config", lambda conf: True)
        monkeypatch.setattr(p, "get_config", lambda: None)
        return p
    return new_plugin, policy, http


def test_weekly_rule_at_host_entrypoints(host):
    fresh, policy, http = host
    p = fresh()
    p.init_plugin({"enabled": True, "rules": [{**ACCOUNT, "week": ["0" * 48] * 7}]})
    assert policy == {"IsDisabled": True, "IsAdministrator": False, "BlockedTags": ["private"]}
    assert p.get_form()[1]["accounts"] == [ACCOUNT]
    assert p.get_form()[1]["rules"] == [DENY]
    assert p.status()["rows"][0]["name"] == "测试用户"
    assert p.get_render_mode() == ("vue", "dist/assets")
    job, = p.get_service()
    job["func"](**job["func_kwargs"])
    assert http.post_res.call_count == 1
    p.stop_service()
    assert policy["IsDisabled"]
    p.init_plugin({"enabled": True, "rules": [{**ACCOUNT, "week": [[[0, 1440]]] * 7}]})
    assert not policy["IsDisabled"]
    job["func"](**job["func_kwargs"])
    assert not policy["IsDisabled"]


def test_disable_plugin_restores_after_connection_recovers_and_restart(host):
    fresh, policy, http = host
    p = fresh()
    p.init_plugin({"enabled": True, "rules": [DENY]})
    p.stop_service()
    http.offline = True
    p = fresh()
    p.init_plugin({"enabled": False, "rules": [DENY]})
    assert policy["IsDisabled"] and p.get_state()
    http.offline = False
    job, = p.get_service()
    job["func"](**job["func_kwargs"])
    assert not policy["IsDisabled"]
    assert not p.get_state()
    recovered = p.status()["rows"]
    assert recovered
    job["func"](**job["func_kwargs"])
    assert p.status()["rows"] == recovered


def test_invalid_minute_range_restores_last_good_legacy_config_across_restart(host):
    fresh, policy, _ = host
    p = fresh()
    p.init_plugin({"enabled": True, "rules": [DENY]})
    p.save_data("last_config", {"enabled": True, "rules": [{**ACCOUNT, "week": ["0" * 48] * 7}]})
    p.stop_service()
    p = fresh()
    p.init_plugin({"enabled": True, "rules": [{**ACCOUNT, "week": [[[10, 9]]] + [[]] * 6}]})
    assert policy["IsDisabled"] and p.get_state()
    assert p.get_form()[1]["form_error"]
    assert p.get_form()[1]["rules"] == [DENY]


def test_empty_install_no_jobs_or_writes(host):
    fresh, policy, http = host
    p = fresh()
    p.init_plugin(None)
    assert not p.get_state() and not p.get_service() and not policy["IsDisabled"]
    http.post_res.assert_not_called()


def test_two_connections_can_refer_to_one_account(host):
    fresh, _, _ = host
    helper = plugin_module.MediaServerHelper()
    connections = helper.get_configs.return_value
    connections["备用"] = connections["NAS"]
    assert fresh().get_form()[1]["accounts"] == [ACCOUNT, {**ACCOUNT, "server": "备用"}]


def test_shutdown_recovery_retries_initial_config_read(host, monkeypatch):
    fresh, policy, _ = host
    p = fresh()
    p.init_plugin({"enabled": True, "rules": [DENY]})
    p.stop_service()
    p = fresh()
    get_data = p.get_data
    def unavailable(key):
        raise OSError("store temporarily unavailable")
    monkeypatch.setattr(p, "get_data", unavailable)
    p.init_plugin({"enabled": False, "rules": [DENY]})
    assert policy["IsDisabled"]
    assert p.get_state()
    monkeypatch.setattr(p, "get_data", get_data)
    job, = p.get_service()
    job["func"](**job["func_kwargs"])
    assert not policy["IsDisabled"]
    assert not p.get_state()
