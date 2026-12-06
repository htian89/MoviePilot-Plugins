"""Emby 停播进度与单次播放身份。实时用户数据可能比通知更早或更晚。"""

import pytest
from app.plugins.embywatchonce.completion import playback_evidence


def stop(raw, detail):
    return playback_evidence({"Event": "playback.stop", **raw}, detail)


def test_final_position_overrides_older_resume_and_keeps_threshold_inclusive():
    evidence = stop(
        {"PlaybackInfo": {"PositionTicks": 58}, "Item": {"RunTimeTicks": 100}},
        {"UserData": {"Played": False, "PlayedPercentage": 83}},
    )
    assert evidence.progress_percent == 58
    assert evidence.event_percent == 58
    assert not evidence.watched


def test_completed_stop_counts_when_emby_has_already_cleared_its_resume_position():
    evidence = stop(
        {"PlaybackInfo": {"PlayedToCompletion": True, "PositionTicks": 0}},
        {"RunTimeTicks": 100, "UserData": {"Played": False, "PlaybackPositionTicks": 0}},
    )
    assert evidence.played_to_completion is True
    assert evidence.progress_percent == evidence.event_percent == 100
    assert not evidence.watched


def test_partial_replay_of_watched_item_retains_actual_stop_progress():
    evidence = stop(
        {"PlaybackInfo": {"PlayedToCompletion": False, "PositionTicks": 5}},
        {"RunTimeTicks": 100, "UserData": {"Played": True, "PlayedPercentage": 100}},
    )
    assert evidence.watched
    assert evidence.progress_percent == 100
    assert evidence.event_percent == 5
    assert evidence.played_to_completion is False


def test_sticky_watched_flag_does_not_establish_a_second_completed_play():
    evidence = stop({}, {"UserData": {"Played": True}})
    assert evidence.watched
    assert evidence.progress_percent == 100
    assert evidence.event_percent is None
    assert evidence.played_to_completion is None


def test_zero_stop_position_overrides_resume_even_when_runtime_is_missing():
    evidence = stop(
        {"PlaybackInfo": {"PositionTicks": 0}},
        {"UserData": {"PlayedPercentage": 95}},
    )
    assert evidence.event_percent == evidence.progress_percent == 0


def test_stop_cannot_use_another_items_session_state_after_autoplay():
    evidence = stop(
        {
            "Item": {"Id": "27", "RunTimeTicks": 100},
            "Session": {
                "NowPlayingItem": {"Id": "28"},
                "PlayState": {"PositionTicks": 95, "PlaySessionId": "next-episode"},
            },
        },
        {"Id": "27"},
    )
    assert evidence.event_percent is None
    assert not evidence.play_key


def test_server_unplayed_overrides_stale_webhook_watched_user_data():
    evidence = stop(
        {"Item": {"UserData": {"Played": True, "PlayedPercentage": 100}}},
        {"UserData": {"Played": False}},
    )
    assert not evidence.watched
    assert evidence.progress_percent is None


@pytest.mark.parametrize(
    "raw, detail, expected, event_expected",
    [
        ({"PlaybackInfo": {"PositionTicks": 60, "MediaSource": {"RunTimeTicks": 120}},
          "Item": {"RunTimeTicks": 150}}, {}, 50, 50),
        ({"Session": {"PlayState": {"PositionTicks": 45}}}, {"RunTimeTicks": 60}, 75, 75),
        ({"PlaybackInfo": {"PositionTicks": 0}}, {"RunTimeTicks": 100, "UserData": {"PlayedPercentage": 99}}, 0, 0),
        ({"PlaybackInfo": {"PositionTicks": 101}}, {"RunTimeTicks": 100}, 100, 100),
        ({"PlaybackInfo": {"PlayedPercentage": 62.5}}, {}, 62.5, 62.5),
        ({}, {"UserData": {"PlayedPercentage": 82.4}}, 82.4, None),
        ({}, {"RunTimeTicks": 500, "UserData": {"PlaybackPositionTicks": 210}}, 42, None),
        ({"Item": {"RunTimeTicks": 200, "UserData": {"PlaybackPositionTicks": 101}}}, {}, 50.5, None),
        ({"Item": {"UserData": {"PlayedPercentage": 83}}}, {"UserData": {"PlayedPercentage": 25}}, 25, None),
        ({"TranscodingInfo": {"CompletionPercentage": 98}}, {}, None, None),
    ],
)
def test_progress_sources(raw, detail, expected, event_expected):
    evidence = stop(raw, detail)
    assert evidence.progress_percent == expected
    assert evidence.event_percent == event_expected


@pytest.mark.parametrize(
    "raw, detail",
    [
        ({"PlaybackInfo": {"PositionTicks": -1}}, {"RunTimeTicks": 100}),
        ({"PlaybackInfo": {"PositionTicks": "NaN"}}, {"RunTimeTicks": 100}),
        ({"PlaybackInfo": {"PositionTicks": 10}}, {"RunTimeTicks": 0}),
        ({"PlaybackInfo": {"PositionTicks": True}}, {"RunTimeTicks": 100}),
        ({"PlaybackInfo": {"PositionTicks": 10**500}}, {"RunTimeTicks": 100}),
        ({"PlaybackInfo": {"PlayedToCompletion": "true"}}, {"UserData": {"Played": "true"}}),
        ({"PlaybackInfo": "bad", "Item": None, "Session": [1]}, {"UserData": [42]}),
        ({}, {"UserData": {"PlayedPercentage": float("inf")}}),
        ({}, {"UserData": {"PlayedPercentage": 150}}),
    ],
)
def test_unusable_progress_is_unknown(raw, detail):
    evidence = stop(raw, detail)
    assert evidence.progress_percent is None
    assert evidence.event_percent is None
    assert not evidence.watched


def test_play_session_identifies_retries_even_with_different_event_dates():
    def key(play, date):
        return stop({"Date": date, "PlaybackInfo": {"PlaySessionId": play}, "Session": {"Id": "tv"}}, {}).play_key

    first = key("one", "2026-03-08T11:15:16.1234567Z")
    assert first
    assert first == key("one", "2026-03-08T11:15:17Z")
    assert first != key("two", "2026-03-08T11:15:16.1234567Z")


def test_retry_key_is_from_event_payload_even_if_live_item_state_changes():
    raw = {"Date": "2026-03-08T11:15:16.1234567Z", "Session": {"Id": "tv"}}
    old = {"UserData": {"LastPlayedDate": "2026-03-08T09:00:00Z", "PlayCount": 1}}
    new = {"UserData": {"LastPlayedDate": "2026-03-08T12:00:00Z", "PlayCount": 2}}
    key = stop(raw, old).play_key
    assert key and key == stop(dict(raw), new).play_key
    assert key != stop({**raw, "Date": "2026-03-08T12:00:00Z"}, new).play_key


def test_unique_event_id_identifies_separate_stops():
    first = stop({"EventId": "event-one"}, {}).play_key
    assert first
    assert first != stop({"EventId": "event-two"}, {}).play_key


@pytest.mark.parametrize("date", [None, "", "not a timestamp", "2026-02-01", "0001-01-01T00:00:00Z"])
def test_permanent_ids_and_invalid_timestamps_cannot_distinguish_plays(date):
    raw = {
        "Date": date, "EventId": "playback.stop", "Session": {"Id": "device-session"},
        "Item": {"Id": "movie", "DateCreated": "2026-02-01T00:00:00Z"},
    }
    assert not stop(raw, {"UserData": {"Played": True, "PlayCount": 11}}).play_key


@pytest.mark.parametrize("watched, expected", [(True, 100), (False, None)])
def test_manual_mark_uses_current_user_state(watched, expected):
    evidence = playback_evidence(
        {"Event": "item.markplayed", "Item": {"UserData": {"Played": True}}},
        {"UserData": {"Played": watched, "PlayedPercentage": 85}},
    )
    assert evidence.progress_percent == evidence.event_percent == expected
