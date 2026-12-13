"""观看完成规则及每个账号、条目的独立计数。"""

import re
from dataclasses import dataclass
from math import isfinite

from .completion import PlaybackEvidence


def emby_identifier(value) -> str:
    """只接受可作为 Emby 单个路径段的 ID。"""
    value = str(value) if type(value) in (str, int) else ""
    return value if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", value) else ""


@dataclass(frozen=True)
class CompletionRule:
    mode: str
    percent: float
    required: int
    delay: float
    libraries: tuple[str, ...]

    @classmethod
    def from_config(cls, config: dict, target: str | None = None):
        rules = config.get("account_rules", {}) if target is not None else {}
        if not isinstance(rules, dict):
            raise TypeError("账号规则必须是字典")
        overrides = rules.get(target, {})
        if not isinstance(overrides, dict):
            raise TypeError("单个账号的播放规则必须是字典")
        libraries = overrides.get("libraries", [])
        if not isinstance(libraries, list) or not all(emby_identifier(value) for value in libraries):
            raise ValueError
        config = {**config, **overrides}
        mode = config.get("completion_mode", "watched")
        number = re.fullmatch(r"([0-9]+)(?:\.0+)?", str(config.get("required_plays", 1)).strip())
        required = int(number[1]) if number else 0
        if mode not in ("watched", "progress") or required < 1:
            raise ValueError
        percent = float(str(config.get("progress_percent", 90))) if mode == "progress" else 100.0
        if not 1 <= percent <= 100:
            raise ValueError
        delay = float(config.get("delay_minutes") or 0) * 60
        if not isfinite(delay) or delay < 0:
            raise ValueError
        return cls(mode, percent, required, delay, tuple(sorted({str(value) for value in libraries})))

    @property
    def signature(self) -> list:
        # 不限媒体库沿用旧版签名；调整次数或延迟仍可使用相同条件下的完成证据。
        return [self.mode, self.percent, *self.libraries]

    def qualifies(self, evidence: PlaybackEvidence) -> bool:
        if self.mode == "watched":
            return evidence.watched
        return evidence.progress_percent is not None and evidence.progress_percent >= self.percent

    def advance(self, previous: dict, evidence: PlaybackEvidence, key: str) -> dict:
        """已看状态只在首次或转换时计数。后续重播需要本场证据。"""
        keys = previous.get("keys", [])
        qualifies = self.qualifies(evidence)
        new_completion = (
            not keys
            or (evidence.watched and not previous.get("watched"))
            or (evidence.event_percent is not None and evidence.event_percent >= self.percent)
            or (previous.get("above") is False and qualifies)
        )
        # 缺少场次和日期的报文即使略有不同，也只能确认其中一次完成。
        unidentified_repeat = not evidence.play_key and any(k.startswith("payload:") for k in keys)
        if qualifies and new_completion and key not in keys and not unidentified_repeat:
            keys = [*keys, key]
        if not keys:
            return {}
        above = qualifies if evidence.progress_percent is not None else previous.get("above")
        return {"rule": self.signature, "keys": keys, "watched": evidence.watched, "above": above}
