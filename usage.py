"""Read-only Sub2API usage summaries. Never return raw logs or upstream payloads."""

from __future__ import annotations

import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
DAY = timedelta(days=1)
TOKENS = ("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens")
COSTS = ("cost", "actual_cost", "account_cost")
STATS = "/api/v1/admin/usage/stats"
SNAPSHOT = "/api/v1/admin/dashboard/snapshot-v2"


# Do not let simultaneous dashboard loads monopolize the HTTP workers or CPU.
REPORT_SLOTS = threading.BoundedSemaphore(2)


class Busy(RuntimeError):
    def __init__(self, delay):
        super().__init__("用量查询繁忙，请稍后重试")
        self.delay = delay


class InvalidQuery(ValueError):
    pass


class Unavailable(RuntimeError):
    pass


def parse_query(query, today):
    if any(len(values) != 1 or key not in {"range", "start", "end", "granularity", "account_id"}
           for key, values in query.items()):
        raise InvalidQuery("用量查询参数无效")
    params = {key: values[0] for key, values in query.items()}
    preset = params.get("range", "today")
    unit = params.get("granularity", "hour")
    accounts = params["account_id"].split(",") if "account_id" in params else []
    if unit not in ("hour", "day"):
        raise InvalidQuery("请按小时或按天查询")
    if len(accounts) > (500 if preset == "24h" else 1) or any(
            not re.fullmatch("[1-9][0-9]{0,18}", key) or int(key) >= 2**63 for key in accounts):
        raise InvalidQuery("账号编号无效")
    start = end = today
    if preset == "custom":
        try:
            start, end = (date.fromisoformat(params[k]) for k in ("start", "end"))
        except (KeyError, ValueError):
            raise InvalidQuery("请选择开始和结束日期") from None
        if end < start or end > today:
            raise InvalidQuery("开始日期不能晚于结束日期，结束日期不能晚于今天")
    elif "start" in params or "end" in params:
        raise InvalidQuery("请选择自定义日期")
    elif preset == "yesterday":
        start = end = today - DAY
    elif preset in ("7d", "14d", "30d"):
        start = today - (int(preset[:-1]) - 1) * DAY
    elif preset == "month":
        start = today.replace(day=1)
    elif preset == "last_month":
        end = today.replace(day=1) - DAY
        start = end.replace(day=1)
    elif preset not in ("today", "24h"):
        raise InvalidQuery("未知时间范围")
    if (end - start).days >= (366 if unit == "day" else 31):
        raise InvalidQuery("按小时最多查询 31 天，按天最多查询 366 天")
    return preset, start, end, unit, accounts


def display_name(name, fallback):
    if not isinstance(name, str) or "@" in name:
        return fallback
    return name.strip()[:120] or fallback


def directory(store, max_age):
    """Caller holds store.lock. The poller replaces these maps on each refresh."""
    sources = store.value["sources"]
    source = sources["accounts"]
    try:
        stamp = datetime.fromisoformat(source["updated_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        stamp = 0
    if source["state"] != "ok" or not 0 <= time.time() - stamp <= max_age:
        raise Unavailable("账号目录尚未同步或已过期，请稍后重试")
    groups = store.group_names if sources["groups"]["state"] == "ok" else {}
    return store.account_names, groups, store.value["group_stats"]["account_ids_by_group"] or {}


def catalog(store, max_age=180):
    with store.lock:
        names, groups, members = directory(store, max_age)
        return {
            "accounts": [{"id": key, "name": display_name(name, f"账号 #{key}")} for key, name in names.items()],
            "groups": [{"id": key, "name": display_name(groups.get(key), f"分组 #{key}"), "members": ids}
                       for key, ids in members.items() if ids],
        }


def number(value, *, count=False):
    if (type(value) not in (int, float) or not 0 <= value <= 2**53 - 1
            or (count and not isinstance(value, int))):
        raise Unavailable("主站用量字段缺失或无效，无法可靠统计")
    return value


def stats(data):
    values = {key: number(data.get("total_" + key), count=True) for key in ("requests", *TOKENS)}
    values["total_tokens"] = sum(values[k] for k in TOKENS)
    values["cost"] = number(data.get("total_cost"))
    values["actual_cost"] = number(data.get("total_actual_cost"))
    account_cost = data.get("total_account_cost")
    values["account_cost"] = None if account_cost is None else number(account_cost)
    values["average_duration_ms"] = number(data.get("average_duration_ms"))
    return values


def charts(data, start, end, unit, account):
    if (data.get("start_date"), data.get("end_date"), data.get("granularity")) != (str(start), str(end), unit):
        raise Unavailable("图表日期与查询不一致")
    result = {}
    seen = set()
    sections = ("trend",) if account else ("trend", "models", "groups")
    for section in sections:
        result[section] = []
        for row in data.get(section) or []:
            item = {key: number(row[key], count=True) for key in ("requests", "total_tokens")}
            item["actual_cost"] = number(row["actual_cost"])
            if section == "trend":
                stamp = datetime.strptime(row["date"], "%Y-%m-%d %H:%M" if unit == "hour" else "%Y-%m-%d")
                if not start <= stamp.date() <= end or stamp.minute or stamp in seen:
                    raise Unavailable("趋势日期重复或超出查询范围")
                seen.add(stamp)
                item["date"] = stamp.strftime("%Y-%m-%d %H:00" if unit == "hour" else "%Y-%m-%d")
                item.update({key: number(row[key], count=True) for key in TOKENS})
                item["cost"] = number(row["cost"])
            elif section == "models":
                item["name"] = display_name(row["model"], "未知模型")
            else:
                group = row.get("group_id")
                fallback = f"分组 #{group}" if type(group) is int and group > 0 else "未分组"
                item["name"] = display_name(row.get("group_name"), fallback)
            result[section].append(item)
    return result


def calendar_report(read, start, end, unit, account):
    params = {"start_date": str(start), "end_date": str(end), "timezone": "Asia/Shanghai"}
    if account:
        params["account_id"] = account
    summary = stats(read(STATS, params))
    result = dict(start=str(start), end=str(end), summary=summary)
    try:
        data = read(SNAPSHOT, dict(params, granularity=unit, include_stats="false", include_users_trend="false",
                                   include_trend="true", include_group_stats="false" if account else "true",
                                   include_model_stats="false" if account else "true"))
        breakdown = charts(data, start, end, unit, account)
        if summary["requests"] and not breakdown["trend"]:
            raise Unavailable("主站趋势缺失")
        result.update(breakdown)
    except (Unavailable, KeyError, ValueError, TypeError, AttributeError):
        # The dashboard endpoint may be unavailable to an otherwise valid usage reader.
        result["warning"] = "主站图表暂不可用，汇总数据仍可查看"
    return result


def expanded_usage(row):
    """Stock restricted usage DTOs contain IDs only. Never retain a related object."""
    return (type(row.get("id")) is int and row["id"] > 0 and all(
        type(row.get(field+"_id")) is int and row[field+"_id"] > 0
        and isinstance(row.get(field), dict) and type(row[field].get("id")) is int
        and row[field]["id"] == row[field+"_id"] for field in ("account", "group")))


def rolling_report(store, unit, selected, max_age, scoped, confirm_history=None):
    # The upstream stats API accepts inclusive calendar dates only. Use one
    # snapshot for all accounts so a poll cannot split the trailing window.
    with store.lock:
        logs = store.value["usage_logs"]  # replaced, never modified, by the sync worker
        end = store.source_cursors.get("usage")
        before = store.usage_history_before
        groups = store.group_names if store.value["sources"]["groups"]["state"] == "ok" else {}
        if scoped:
            names, groups, memberships = directory(store, max_age)
            visible = {gid: set(ids) for gid, ids in memberships.items()}
        ready = store.value["sources"]["usage"]["state"] == "ok"
    if (not ready or end is None or not 0 <= time.time() - end <= max_age
            or before is None or before.timestamp() > end - 86400):
        raise Unavailable("近 24 小时用量尚未完整同步，请稍后重试")
    start = end - 86400

    def empty():
        return dict.fromkeys(("requests", "total_tokens", *TOKENS, *COSTS), 0)

    summary = empty()
    accounts = {key: empty() for key in selected}
    trend = defaultdict(lambda: defaultdict(int))
    models = defaultdict(lambda: defaultdict(int))
    by_group = defaultdict(lambda: defaultdict(int))
    moved = []
    elapsed = timed = 0
    for row in logs:
        ts = row["ts"]
        if ts is None or ts >= end:
            continue
        if ts < start:  # newest first
            break
        aid = str(row["account_id"])
        if selected and aid not in selected:
            continue
        group = str(row["group_id"] or "")
        if scoped and aid not in names:
            continue
        if scoped and group and aid not in visible.get(group, ()):
            # A historical link is not a current membership. Require both original
            # associations and a fresh same-key confirmation before returning totals.
            if not confirm_history or row.get("expanded_usage") is not True:
                continue
            moved.append(row)
        tokens = {key: number(row.get(key), count=True) for key in TOKENS}
        cost = number(row.get("total_cost"))
        actual = number(row.get("actual_cost"))
        base = cost if row.get("account_stats_cost") is None else number(row["account_stats_cost"])
        rate = row.get("account_rate_multiplier")
        account_cost = base * (1 if rate is None else number(rate))
        if row["duration_ms"] not in (None, ""):
            elapsed += number(row["duration_ms"])
            timed += 1
        stamp = datetime.fromtimestamp(ts, BEIJING).strftime("%Y-%m-%d %H:00" if unit == "hour" else "%Y-%m-%d")
        detail = [summary, trend[stamp]]
        if selected:
            detail.append(accounts[aid])
        for bucket in detail:
            bucket["cost"] += cost
            bucket["account_cost"] += account_cost
            for key, value in tokens.items():
                bucket[key] += value
        if not selected:
            detail.extend((models[display_name(row["requested_model"], "未知模型")], by_group[group]))
        for bucket in detail:
            bucket["requests"] += 1
            bucket["total_tokens"] += sum(tokens.values())
            bucket["actual_cost"] += actual
    if moved:
        confirm_history(moved)
    summary["average_duration_ms"] = elapsed / timed if timed else None
    result = dict(start=datetime.fromtimestamp(start, BEIJING).isoformat(),
                  end=datetime.fromtimestamp(end, BEIJING).isoformat(),
                  summary=summary, trend=[dict(values, date=k) for k, values in sorted(trend.items())])
    if selected:
        result["accounts"] = [dict(values, id=k, name=selected[k]) for k, values in accounts.items()]
    else:
        result["models"] = [dict(values, name=k) for k, values in models.items()]
        result["groups"] = [dict(values, name=display_name(groups.get(k), f"分组 #{k}" if k not in ("0", "") else "未分组"))
                            for k, values in by_group.items()]
    return result


def report(query, store, read, max_age=180, scoped=False, confirm_history=None):
    preset, start, end, unit, accounts = parse_query(query, datetime.now(BEIJING).date())
    selected = {}
    check_directory = accounts or (scoped and preset == "24h")
    if check_directory:
        with store.lock:
            names, _, memberships = directory(store, max_age)
            if not set(accounts) <= names.keys():
                raise InvalidQuery("账号不可用，请刷新账号目录")
            selected = {key: display_name(names[key], f"账号 #{key}") for key in accounts}
    if not REPORT_SLOTS.acquire(blocking=False):
        raise Busy(2)
    try:
        if preset == "24h":
            result = rolling_report(store, unit, selected, max_age, scoped, confirm_history)
        else:
            result = calendar_report(read, start, end, unit, accounts[0] if accounts else None)
        if check_directory:
            with store.lock:
                latest, _, current = directory(store, max_age)
                if not set(accounts) <= latest.keys() or (scoped and (names.keys() != latest.keys() or memberships != current)):
                    raise Unavailable("账号可见范围已变更，请刷新后重试")
        return result
    finally:
        REPORT_SLOTS.release()
