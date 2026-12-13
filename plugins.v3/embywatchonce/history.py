"""读取旧版打标日志，生成 MoviePilot 的记录详情页。"""

import re
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.sdk.logging import logger

_OLD_MARK = re.compile(
    r"^【INFO】(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3} (?:\[[^\]\r\n]*\] - )?"
    r"[\w.-]+ - 影视防重播已添加 (MP-WatchOnce-([A-Za-z0-9-]+))（(.+)，(Movie|Episode) ([A-Za-z0-9-]+)）$"
)


def read_legacy_history(logfile: Path, limit: int) -> list[dict]:
    """从当前日志及数字后缀的滚动日志取最近的成功记录，优先读最新文件。"""
    backups = sorted(
        (p for p in logfile.parent.glob(f"{logfile.name}.*") if p.suffix[1:].isdigit()),
        key=lambda p: int(p.suffix[1:]),
    )
    records = []
    for path in [logfile, *backups]:
        try:
            with path.open(encoding="utf-8", errors="replace") as stream:
                matches = deque(
                    (m for line in stream if (m := _OLD_MARK.fullmatch(line.rstrip("\r\n")))),
                    maxlen=limit - len(records),
                )
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning(f"影视防重播无法读取旧日志 {path.name}")
            continue
        for match in reversed(matches):
            date, tag, uid, server, kind, item_id = match.groups()
            try:
                # 宿主的日志格式化器使用进程本地时间。
                at = int(datetime.fromisoformat(date).timestamp())
            except ValueError:
                continue
            records.append(
                {
                    "time": at,
                    "server": server,
                    "account": uid,
                    "item_id": item_id,
                    "title": f"条目 {item_id}",
                    "type": "电影" if kind == "Movie" else "单集",
                    "tag": tag,
                    "mode": "旧版日志",
                }
            )
        if len(records) >= limit:
            break
    return records


def history_rows(history: list[dict], timezone_name: str) -> list[dict]:
    """按原记录顺序输出展示字段，在服务端按 MoviePilot 时区格式化时间。"""
    fields = ("record_id", "time", "server", "account", "tag", "item_id", "title", "type", "mode")
    zone = ZoneInfo(timezone_name)
    return [
        {**{key: record.get(key) for key in fields},
         "time_display": datetime.fromtimestamp(record["time"], zone).strftime("%Y-%m-%d %H:%M:%S")}
        for record in history
    ]
