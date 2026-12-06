"""Use a local Emby stand-in and JSON round-trips to exercise reconciliation."""

import importlib.util
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[3] / "plugins.v3/embyaccessschedule/backend.py"
RED = "0" * 48
GREEN = "1" * 48
THURSDAY = [RED] * 3 + ["0" * 27 + "11" + "0" * 19] + [RED] * 3


@pytest.fixture(scope="module")
def backend():
    spec = importlib.util.spec_from_file_location("access_schedule_backend", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rule(week=None, **identity):
    return {
        "server": "示例服务器 A", "server_id": "nas-1", "user_id": "u1", "name": "测试用户",
        "week": [[] for _ in range(7)] if week is None else week,
        **identity,
    }


class Client:
    def __init__(self, server_id="nas-1"):
        self.user = {
            "Id": "u1", "Name": "测试用户", "ServerId": server_id,
            "Policy": {
                "IsDisabled": False, "IsAdministrator": False,
                "AccessSchedules": [{"DayOfWeek": "Sunday", "StartHour": 8}],
            },
        }
        self.writes = []
        self.after_write_error = None
        self.before_write_error = None
        self.offline = False

    def read_user(self, server_id, user_id):
        if self.offline:
            raise ConnectionError("http://server?api_key=SECRET")
        return deepcopy(self.user)

    def write_policy(self, user_id, policy):
        assert user_id == self.user["Id"]
        if self.before_write_error:
            raise self.before_write_error
        self.user["Policy"] = deepcopy(policy)
        self.writes.append(policy["IsDisabled"])
        if self.after_write_error:
            raise self.after_write_error


class Deployment:
    def __init__(self, backend):
        self.backend = backend
        self.client = Client()
        self.clients = {"示例服务器 A": self.client}
        self.disk = {}
        self.owned = {}

    def persist(self, value):
        self.disk = json.loads(json.dumps(value))

    def sync(self, rules, when="2024-02-01T06:30:00Z", persist=None):
        return self.backend.sync(
            rules, self.owned, self.clients.__getitem__, persist or self.persist,
            datetime.fromisoformat(when.replace("Z", "+00:00")),
        )

    def restart(self):
        self.owned = deepcopy(self.disk)


@pytest.fixture
def dep(backend):
    return Deployment(backend)


def test_parser_retains_individual_full_weeks_and_discards_extra_fields(backend):
    raw = [rule([RED] * 7, extra="ignored"), rule([GREEN] * 7, server_id="nas-2")]
    assert backend.parse_rules(raw) == [rule(), rule([[[0, 1440]]] * 7, server_id="nas-2")]
    assert backend.parse_rules([]) == []


def test_legacy_slots_become_separate_minute_windows_without_mutating_input(backend):
    legacy = [rule(["1" + "0" * 19 + "11" + "0" * 25 + "1"] + [RED] * 6)]
    original = deepcopy(legacy)
    assert backend.parse_rules(legacy) == [rule([[[0, 30], [600, 660], [1410, 1440]]] + [[]] * 6)]
    assert legacy == original


def test_minute_ranges_are_sorted_and_merged_without_mutating_input(backend):
    raw = [rule([[[1411, 1440], [7, 12], [3, 8], [12, 13], [6, 7]]] + [[]] * 6)]
    original = deepcopy(raw)
    normalized = backend.parse_rules(raw)
    assert normalized == [rule([[[3, 13], [1411, 1440]]] + [[]] * 6)]
    normalized[0]["week"][0][1][1] = 1439
    assert raw == original


@pytest.mark.parametrize("bad", [
    None, {}, [{}], [rule([RED] * 6)], [rule(RED * 7)], [rule([RED[:-1]] * 7)],
    [rule(["x" * 48] * 7)], [rule([["1"] * 48] * 7)], [rule(user_id="../u1")],
    [rule([RED] + [[]] * 6)], [rule([None] + [[]] * 6)],
    [rule(server_id="nas:1")], [rule(server="")], [rule(name=None)],
    [rule(), rule(server="另一连接", name="不同名称")],
])
def test_invalid_config_and_duplicate_stable_ids_are_rejected(backend, bad):
    with pytest.raises(ValueError):
        backend.parse_rules(bad)


@pytest.mark.parametrize("interval", [
    None, [], [1], [1, 2, 3], [True, 5], [3, False], ["1", 3], [2.5, 3],
    [-1, 4], [0, 1441], [0, 0], [1440, 1439],
])
def test_invalid_minute_range_rejects_the_whole_week(backend, interval):
    with pytest.raises(ValueError):
        backend.parse_rules([rule([[[0, 1], interval]] + [[]] * 6)])


def test_beijing_boundary_preserves_policy_and_recovers_after_restart(dep):
    schedule = [rule(THURSDAY)]
    initial = deepcopy(dep.client.user["Policy"])
    row, = dep.sync(schedule, "2024-02-01T06:29:59Z")
    assert row["server"] == "示例服务器 A" and row["name"] == "测试用户"
    assert "允许" in row["state"] and "14:30" in row["next_change"]
    assert not dep.client.writes
    row, = dep.sync(schedule)
    assert "禁用" in row["state"] and "02-08 13:30" in row["next_change"]
    assert dep.client.user["Policy"] == dict(initial, IsDisabled=True)
    dep.sync(schedule, "2024-02-02T08:18:00+08:00")
    assert dep.client.writes == [True]
    dep.restart()
    dep.client.user["Policy"]["EnableAudioPlaybackTranscoding"] = True
    dep.client.user["Name"] = "新名称"
    row, = dep.sync(schedule, "2024-02-08T06:09:00Z")
    assert row["name"] == "新名称" and "允许" in row["state"]
    assert dep.client.user["Policy"] == dict(initial, EnableAudioPlaybackTranscoding=True)
    assert dep.client.writes == [True, False]
    assert dep.disk == {}


def test_cross_week_one_continuous_window_and_second_window(dep):
    monday = [[0, 13], [607, 643]]
    schedule = [rule([monday] + [[]] * 5 + [[[1427, 1440]]])]
    row, = dep.sync(schedule, "2026-12-06T23:59:59+08:00")
    assert "允许" in row["state"] and row["next_change"] == "2026-12-07 00:13"
    row, = dep.sync(schedule, "2026-12-07T00:13:00+08:00")
    assert "禁用" in row["state"] and row["next_change"] == "2026-12-07 10:07"
    dep.restart()
    row, = dep.sync(schedule, "2026-12-07T02:07:00Z")
    assert "允许" in row["state"] and row["next_change"] == "2026-12-07 10:43"
    assert dep.client.writes == [True, False]
    row, = dep.sync(schedule, "2026-12-07T10:43:19+08:00")
    assert "禁用" in row["state"] and row["next_change"] == "2026-12-13 23:47"


def test_midnight_boundary_and_one_minute_window(dep):
    schedule = [rule([[[1439, 1440]]] + [[]] * 6)]
    row, = dep.sync(schedule, "2026-12-07T23:58:59+08:00")
    assert "禁用" in row["state"] and row["next_change"] == "2026-12-07 23:59"
    row, = dep.sync(schedule, "2026-12-07T23:59:00+08:00")
    assert "允许" in row["state"] and row["next_change"] == "2026-12-08 00:00"


@pytest.mark.parametrize(("day", "state"), [([], "禁用"), ([[0, 1440]], "允许")])
def test_unchanging_minute_schedule_has_no_weekly_boundary(dep, day, state):
    row, = dep.sync([rule([day] * 7)])
    assert state in row["state"] and row["next_change"] == "整周无切换"


def test_preexisting_disabled_never_becomes_owned_or_enabled(dep):
    dep.client.user["Policy"]["IsDisabled"] = True
    dep.sync([rule()])
    dep.restart()
    dep.sync([rule([GREEN] * 7)])
    dep.sync([])
    assert dep.client.user["Policy"]["IsDisabled"] and not dep.client.writes
    assert not dep.disk


def test_known_owned_removed_while_offline_restores_after_restart(dep):
    dep.sync([rule()])
    dep.client.offline = True
    row, = dep.sync([])
    assert dep.disk and "待" in row["state"] and "SECRET" not in str(row)
    dep.restart()
    dep.client.offline = False
    dep.sync([])
    dep.sync([])
    assert not dep.client.user["Policy"]["IsDisabled"] and not dep.disk
    assert dep.client.writes == [True, False]


def test_connection_rename_survives_removal(dep):
    dep.sync([rule()])
    dep.clients["新连接"] = dep.clients.pop("示例服务器 A")
    dep.sync([rule(server="新连接")])
    dep.restart()
    dep.sync([])
    assert dep.client.writes == [True, False] and not dep.disk


def test_same_named_users_on_different_servers_are_independent(dep):
    other = dep.clients["示例服务器 B"] = Client("nas-2")
    first, second = dep.sync([rule(), rule([GREEN] * 7, server="示例服务器 B", server_id="nas-2")])
    assert first["server"] == "示例服务器 A" and second["server"] == "示例服务器 B"
    assert dep.client.user["Policy"]["IsDisabled"] and not other.user["Policy"]["IsDisabled"]
    dep.sync([rule(server="示例服务器 B", server_id="nas-2")])
    assert not dep.client.user["Policy"]["IsDisabled"] and other.user["Policy"]["IsDisabled"]


@pytest.mark.parametrize("actual", [
    {"ServerId": "nas-2"}, {"Id": "u2"}, {"Policy": {"IsDisabled": False}},
    {"Policy": {"IsAdministrator": False}}, {"Policy": {"IsAdministrator": True, "IsDisabled": False}},
    {"Policy": {"IsAdministrator": 0, "IsDisabled": 0}},
])
def test_identity_mismatch_admin_or_incomplete_policy_is_never_written(dep, actual):
    dep.client.user.update(actual)
    row, = dep.sync([rule()])
    assert row["state"] and not dep.client.writes and not dep.disk


def test_owned_admin_or_replacement_server_never_restored(dep):
    dep.sync([rule()])
    dep.client.user["Policy"]["IsAdministrator"] = True
    dep.sync([])
    dep.client.user.update(ServerId="nas-2")
    dep.client.user["Policy"]["IsAdministrator"] = False
    dep.sync([])
    assert dep.client.writes == [True] and dep.disk


@pytest.mark.parametrize("admin_flag", [True, None])
def test_observed_enabled_releases_ownership_even_when_account_is_protected(dep, admin_flag):
    dep.sync([rule()])
    policy = dep.client.user["Policy"]
    policy.update(IsDisabled=False, IsAdministrator=admin_flag)
    dep.sync([rule()])
    policy.update(IsDisabled=True, IsAdministrator=False)
    dep.sync([])
    assert dep.client.user["Policy"]["IsDisabled"] and dep.client.writes == [True]
    assert not dep.disk


def test_timeout_before_disable_retries_after_observing_enabled(dep):
    dep.client.before_write_error = TimeoutError()
    row, = dep.sync([rule()])
    assert dep.disk and "待" in row["state"]
    dep.restart()
    dep.client.before_write_error = None
    dep.sync([rule()])
    dep.sync([])
    assert dep.client.writes == [True, False]


def test_timeout_after_disable_does_not_claim_manual_disable(dep):
    dep.client.after_write_error = TimeoutError()
    dep.sync([rule()])
    dep.restart()
    dep.client.after_write_error = None
    dep.sync([rule()])
    row, = dep.sync([])
    assert dep.client.user["Policy"]["IsDisabled"] and dep.client.writes == [True]
    assert "核对" in row["state"] and dep.disk
    dep.client.user["Policy"]["IsDisabled"] = False
    dep.sync([])
    assert not dep.disk


def test_uncertain_restore_never_overrides_subsequent_manual_disable(dep):
    dep.sync([rule()])
    dep.client.after_write_error = TimeoutError()
    dep.sync([])
    assert not dep.client.user["Policy"]["IsDisabled"]
    dep.client.user["Policy"]["IsDisabled"] = True  # administrator, before reconciliation
    dep.restart()
    dep.client.after_write_error = None
    row, = dep.sync([])
    assert "核对" in row["state"] and dep.client.writes == [True, False]


def test_rejected_restore_remains_retryable(dep):
    dep.sync([rule()])
    dep.client.before_write_error = PermissionError()
    dep.sync([])
    dep.restart()
    dep.client.before_write_error = None
    dep.sync([])
    assert not dep.disk and dep.client.writes == [True, False]


def test_persistence_failure_prevents_untracked_writes(dep):
    def failed(value):
        raise OSError("db")

    row, = dep.sync([rule()], persist=failed)
    assert "待" in row["state"] and not dep.client.writes
    assert dep.disk == dep.owned == {}


def test_forged_ownership_key_cannot_authorize_another_user(dep):
    dep.sync([rule()])
    record, = dep.disk.values()
    record["user_id"] = "forged"
    dep.client.user["Id"] = "forged"
    dep.restart()
    dep.sync([])
    assert dep.client.writes == [True]
