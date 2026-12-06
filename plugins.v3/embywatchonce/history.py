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


def _replay_action(record: dict, plugin_id: str) -> dict:
    menu = {
        "component": "VMenu",
        "props": {"activator": "parent", "location": "bottom end", "close-on-content-click": True},
        "content": [
            {
                "component": "VCard",
                "props": {"title": "删除并允许重播？", "max-width": 360},
                "content": [
                    {
                        "component": "VCardText",
                        "text": f"将「{record['server']}」上「{record['account']}」的《{record['title']}》设为未看，"
                        "移除该账号的屏蔽标签并删除这条记录。",
                    },
                    {
                        "component": "VCardActions",
                        "content": [
                            {"component": "VBtn", "text": "取消"},
                            {
                                "component": "VBtn",
                                "props": {"color": "error", "variant": "tonal"},
                                "text": "删除并允许重播",
                                "events": {
                                    "click": {
                                        "method": "post",
                                        "api": f"plugin/{plugin_id}/history/{record['record_id']}/replay",
                                    }
                                },
                            },
                        ],
                    },
                ],
            }
        ],
    }
    return {
        "component": "td",
        "content": [
            {
                "component": "VBtn",
                "text": "删除",
                "props": {"size": "small", "variant": "text", "color": "error"},
                "content": [menu],
            }
        ],
    }


def history_page(history: list[dict], timezone_name: str, plugin_id: str) -> list[dict]:
    if not history:
        return [
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal", "title": "打标记录"},
                "text": "暂无打标记录。Emby 确认添加标签后，记录会显示在这里。",
            }
        ]

    zone = ZoneInfo(timezone_name)
    headings = ("打标时间", "影视名称", "类型", "Emby 账号", "服务器", "标记方式", "屏蔽标签", "操作")
    rows = []
    for record in history:
        values = (
            datetime.fromtimestamp(record["time"], zone).strftime("%Y-%m-%d %H:%M:%S"),
            record["title"],
            record["type"],
            record["account"],
            record["server"],
            record["mode"],
            record["tag"],
        )
        cells = [{"component": "td", "text": value} for value in values]
        cells.append(_replay_action(record, plugin_id))
        rows.append({"component": "tr", "content": cells})
    return [
        {
            "component": "VCard",
            "props": {
                "title": "打标记录",
                "subtitle": f"最近 {len(rows)} 条 · {timezone_name}",
                "variant": "flat",
            },
            "content": [
                {
                    "component": "VTable",
                    "props": {"density": "compact", "hover": True},
                    "content": [
                        {
                            "component": "thead",
                            "content": [
                                {
                                    "component": "tr",
                                    "content": [
                                        {"component": "th", "props": {"scope": "col"}, "text": h}
                                        for h in headings
                                    ],
                                }
                            ],
                        },
                        {"component": "tbody", "content": rows},
                    ],
                }
            ],
        }
    ]
