"""从 Emby 停播通知和对应用户的条目详情提取播放证据。"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class PlaybackEvidence:
    """progress_percent 含已看标记和续播点，event_percent 只描述本次播放。"""

    watched: bool
    progress_percent: float | None
    event_percent: float | None
    played_to_completion: bool | None
    play_key: str


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value, maximum: int) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if 0 <= number <= maximum else None


_MAX_TICKS = 2**63 - 1


def _position_percent(ticks, duration: float | None) -> float | None:
    position = _number(ticks, _MAX_TICKS)
    if position == 0:
        return 0.0
    if duration and position is not None:
        return min(100.0, position * 100 / duration)
    return None


def _play_key(raw: dict, playback: dict, state: dict) -> str:
    for source in (playback, raw, state):
        value = source.get("PlaySessionId")
        if isinstance(value, str) and value.strip():
            return f"play:{value.strip()}"

    for name in ("NotificationId", "EventId"):
        value = raw.get(name)
        if isinstance(value, str) and value.strip() and value.strip() != raw.get("Event"):
            return f"event:{value.strip()}"

    # 取通知生成时间，重投同一报文仍然得到同一标识。请求时间和查询时的 LastPlayedDate 均会变化。
    for name in ("Date", "Timestamp"):
        value = raw.get(name)
        if isinstance(value, str) and "T" in value:
            try:
                date = datetime.fromisoformat(value)
            except ValueError:
                continue
            if date.year > 1:
                return f"date:{value}"
    return ""


def playback_evidence(raw: dict, detail: dict) -> PlaybackEvidence:
    """调用方已核对服务器、目标账号及条目；仅详情中的 Played 能确认当前已看状态。"""
    item = _object(raw.get("Item"))
    playback = _object(raw.get("PlaybackInfo"))
    session = _object(raw.get("Session"))
    state = _object(session.get("PlayState"))
    playing_id = _object(session.get("NowPlayingItem")).get("Id")
    if playing_id and str(playing_id) != str(item.get("Id")):
        state = {}
    user_data = _object(detail.get("UserData"))
    watched = user_data.get("Played") is True
    key = _play_key(raw, playback, state)
    if raw.get("Event") == "item.markplayed":
        progress = 100.0 if watched else None
        return PlaybackEvidence(watched, progress, progress, None, key)

    completed = playback.get("PlayedToCompletion")
    if not isinstance(completed, bool):
        completed = None
    duration = None
    for source in (playback, _object(playback.get("MediaSource")), item, detail, raw):
        duration = _number(source.get("RunTimeTicks"), _MAX_TICKS)
        if duration:
            break

    event_percent = 100.0 if completed else None
    if event_percent is None:
        for source in (playback, raw, state):
            event_percent = _position_percent(source.get("PositionTicks"), duration)
            if event_percent is None:
                event_percent = _number(source.get("PlayedPercentage"), 100)
            if event_percent is not None:
                break

    progress = 100.0 if watched else event_percent
    if progress is None:
        for snapshot in (user_data, _object(item.get("UserData"))):
            if snapshot.get("Played") is True:
                continue
            progress = _number(snapshot.get("PlayedPercentage"), 100)
            if progress is None:
                progress = _position_percent(snapshot.get("PlaybackPositionTicks"), duration)
            if progress is not None:
                break
    return PlaybackEvidence(watched, progress, event_percent, completed, key)
