"""Emby 每周播放时段与禁用归属。"""

import re
from datetime import datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
LEGACY_DAY = re.compile(r"[01]{48}")
MINUTES_PER_DAY = 24 * 60
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
UNCERTAIN = "上次写入结果不明，请管理员核对账号的禁用归属"


def _account(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError("账号规则必须是对象")  # noqa: TRY004 -- all invalid persisted JSON uses ValueError
    for field in ("server", "name"):
        value = item.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("账号规则缺少服务器连接名或账号显示名")
    for field in ("server_id", "user_id"):
        value = item.get(field)
        if not isinstance(value, str) or not ID.fullmatch(value):
            raise ValueError("服务器 ID 或账号 ID 格式无效")
    return {field: item[field] for field in ("server", "server_id", "user_id", "name")}


def _key(account: dict) -> str:
    return f"{account['server_id']}:{account['user_id']}"


def _minute_ranges(day: list) -> list[list[int]]:
    for interval in day:
        if not isinstance(interval, list) or len(interval) != 2:
            raise ValueError("时段需要起止两个分钟数")
        start, end = interval
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= MINUTES_PER_DAY:
            raise ValueError("时段起止必须为 0 至 1440 的整数，且开始早于结束")

    merged = []
    for start, end in sorted(day):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _parse_week(week: list) -> list[list[list[int]]]:
    if not isinstance(week, list) or len(week) != 7:
        raise ValueError("每周时间表需要七天")
    if all(isinstance(day, str) and LEGACY_DAY.fullmatch(day) for day in week):
        return [[[m.start() * 30, m.end() * 30] for m in re.finditer("1+", day)] for day in week]
    if not all(isinstance(day, list) for day in week):
        raise ValueError("每天需要有效的时段列表，或全周使用旧版 48 位时间表")
    return [_minute_ranges(day) for day in week]


def parse_rules(raw: list) -> list[dict]:
    """整份配置校验成功后才交给调用方替换。"""
    if not isinstance(raw, list):
        raise ValueError("账号规则必须是列表")  # noqa: TRY004 -- caller restores the last valid configuration
    rules = {}
    for item in raw:
        account = _account(item)
        key = _key(account)
        if key in rules:
            raise ValueError("同一服务器的账号存在重复规则")
        rules[key] = dict(account, week=_parse_week(item.get("week")))
    return list(rules.values())


def _schedule(week: list[list[list[int]]], now: datetime) -> tuple[bool, str]:
    minute = now.hour * 60 + now.minute
    allowed = any(start <= minute < end for start, end in week[now.weekday()])
    boundaries = set()
    for day, intervals in enumerate(week):
        offset = day * MINUTES_PER_DAY
        for start, end in intervals:
            # 连续跨日时，前一天的结束和次日的开始在同一分钟抵消，周末亦然。
            boundaries.symmetric_difference_update((offset + start, (offset + end) % MINUTES_PER_WEEK))
    if not boundaries:
        return allowed, "整周无切换"
    current = now.weekday() * MINUTES_PER_DAY + minute
    following = min((b for b in boundaries if b > current), default=MINUTES_PER_WEEK + min(boundaries))
    change = now.replace(second=0, microsecond=0) + timedelta(minutes=following - current)
    return allowed, change.strftime("%Y-%m-%d %H:%M")


class _StorageError(Exception):
    """持久化失败，暂停该账号的本次操作。"""


def _store(owned: dict, persist, key: str, record: dict | None):
    if owned.get(key) == record:
        return
    updated = owned.copy()
    if record is None:
        del updated[key]
    else:
        updated[key] = record
    try:
        persist(updated)
    except Exception as exc:
        raise _StorageError from exc
    owned.clear()
    owned.update(updated)


def _write(client, account, policy, disable, save) -> str:
    # 写前落盘。若进程在远端写入与本地确认之间退出，重启可展示结果未明。
    save(dict(account, phase="disabling" if disable else "enabling"))
    try:
        client.write_policy(account["user_id"], dict(policy, IsDisabled=disable))
    except PermissionError:
        # 服务端明确拒绝，原先确认的归属仍有效。
        save(None if disable else dict(account, phase="disabled"))
        return "待同步，Emby 拒绝更新账号策略"
    except Exception:  # noqa: BLE001 -- an unacknowledged remote write has an unknown outcome
        return "待回读，Emby 策略写入结果不明"
    save(dict(account, phase="disabled") if disable else None)
    return "时段外已禁用" if disable else "允许播放，账号已恢复"


def _reconcile(account, phase, allow, client_for, save, row) -> str:
    try:
        client = client_for(account["server"])
        user = client.read_user(account["server_id"], account["user_id"])
    except PermissionError:
        return "待同步，Emby 拒绝读取账号策略"
    except Exception:  # noqa: BLE001 -- isolate each server and keep credentials out of error rows
        return "待同步，无法连接服务器或读取账号"
    if (not isinstance(user, dict) or user.get("Id") != account["user_id"]
            or user.get("ServerId") != account["server_id"]):
        return "待同步，服务器或账号身份不匹配"
    if isinstance(user.get("Name"), str) and user["Name"].strip():
        row["name"] = account["name"] = user["Name"]
    policy = user.get("Policy")
    if not isinstance(policy, dict) or type(policy.get("IsDisabled")) is not bool:
        return "待同步，Emby 返回的账号策略不完整"
    if phase is not None:
        # 账号启用后，上次禁用的归属即结束；仍禁用时记住最新核实的连接。
        save(dict(account, phase=phase) if policy["IsDisabled"] else None)
    if type(policy.get("IsAdministrator")) is not bool:
        return "待同步，Emby 返回的账号策略不完整"
    if policy["IsAdministrator"]:
        return "受保护的管理员账号，已跳过"
    if policy["IsDisabled"]:
        if phase is None:
            return "账号已被手动禁用"
        if phase != "disabled":
            return UNCERTAIN
        if not allow:
            return "时段外已禁用"
        return _write(client, account, policy, False, save)
    if allow:
        return "允许播放"
    return _write(client, account, policy, True, save)


def sync(rules: list, owned: dict, client_for, persist, now: datetime) -> list[dict]:
    """核对受管规则，以及已移除但仍有恢复记录的账号。调用方负责串行执行。"""
    if not isinstance(owned, dict):
        raise TypeError("账号禁用记录格式无效")
    now = now.astimezone(BEIJING) if now.tzinfo else now.replace(tzinfo=BEIJING)
    active = {_key(rule): rule for rule in parse_rules(rules)}
    rows = []
    for key in dict.fromkeys([*active, *owned]):
        rule = active.get(key)
        allow, next_change = _schedule(rule["week"], now) if rule else (True, "无")
        metadata = rule or {}
        row = {
            "server": metadata.get("server", "未知服务器"), "name": metadata.get("name", "未知账号"),
            "state": "", "next_change": next_change,
        }
        rows.append(row)
        phase = None
        if key in owned:
            record = owned[key]
            try:
                previous = _account(record)
                phase = record.get("phase")
                if key != _key(previous) or phase not in ("disabling", "disabled", "enabling"):
                    raise ValueError
            except ValueError:
                row["state"] = "恢复记录损坏，请管理员核对"
                continue
            if not rule:
                metadata = previous
                row.update(server=previous["server"], name=previous["name"])
        account = _account(metadata)
        try:
            row["state"] = _reconcile(account, phase, allow, client_for, partial(_store, owned, persist, key), row)
        except _StorageError:
            row["state"] = "待同步，保存账号禁用记录失败"
    return rows
