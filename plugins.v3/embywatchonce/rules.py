"""观看完成规则及每个账号、条目的独立计数。"""

import re
from dataclasses import dataclass

from .completion import PlaybackEvidence


@dataclass(frozen=True)
class CompletionRule:
    mode: str
    percent: float
    required: int

    @classmethod
    def from_config(cls, config: dict):
        mode = config.get("completion_mode", "watched")
        number = re.fullmatch(r"([0-9]+)(?:\.0+)?", str(config.get("required_plays", 1)).strip())
        required = int(number[1]) if number else 0
        if mode not in ("watched", "progress") or required < 1:
            raise ValueError
        percent = float(str(config.get("progress_percent", 90))) if mode == "progress" else 100.0
        if not 1 <= percent <= 100:
            raise ValueError
        return cls(mode, percent, required)

    @property
    def signature(self) -> list:
        return [self.mode, self.percent]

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
