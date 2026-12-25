"""Read-only account quality analysis for the operations dashboard.

Quality recommendations deliberately never change Sub2API account groups.
The quality feed uses the same output-token / total-duration TPS shown in
Sub2API's usage page. It is an end-to-end rate, not post-first-text speed.
"""

from __future__ import annotations

import math
import statistics
import time
from collections import defaultdict
from typing import Any

MIN_SAMPLES = 20
MIN_PEERS = 2
MIN_OUTPUT_TOKENS = 10
WINDOW_SECONDS = 72 * 3600
WEEK_SECONDS = 7 * 24 * 3600
WATCH_SPEED_RATIO = .8
SUSPECT_SPEED_RATIO = .6
WATCH_TTFT_RATIO = 1.25
SUSPECT_TTFT_RATIO = 1.5
MIN_ABSOLUTE_SAMPLES = 10
HIGH_FAILURE_RATE_PERCENT = 20
# Fixed pilot floors, independent of the currently available account pool.
# Bucket by output length because total-duration TPS is much lower for short replies.
TPS_FLOORS = ((10, 32, 2.0), (32, 128, 8.0), (128, 512, 18.0), (512, None, 28.0))


def positive_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def measured_tps(log: dict[str, Any]) -> float | None:
    """Match the Sub2API usage page: output tokens divided by total duration."""
    if log.get("status") != "success":
        return None
    tokens = positive_number(log.get("output_tokens"))
    duration = positive_number(log.get("duration_ms"))
    if tokens is None or tokens < MIN_OUTPUT_TOKENS or duration is None:
        return None
    return tokens * 1000 / duration


def metric(value):
    # Never accept booleans, NaN or unbounded numbers from upstream.
    if isinstance(value, bool):
        return None
    try:
        number = positive_number(value)
    except OverflowError:
        return None
    return number if number is not None and 1e-6 <= number <= 2**53 - 1 else None


def recent_tps(usage_logs, accounts, cutoff, now_ts):
    """Select up to ten distinct successful requests per visible account before validating TPS."""
    selected = defaultdict(dict)
    oldest_ts = {}
    for row in usage_logs:
        aid = str(row.get("account_id") or "")
        ts = row.get("ts")
        if (aid not in accounts or row.get("status") != "success" or type(ts) not in (int, float)
                or not oldest_ts.get(aid, cutoff) <= ts <= now_ts):
            continue
        group = str(row.get("group_id") or "")
        if group and group not in accounts[aid]["groups"]:
            continue
        # The store normally supplies newest first. Use ID to break ties across poll pages.
        ident = str(row.get("id") or "")
        rank = (ts, int(ident) if len(ident) <= 20 and ident.isascii() and ident.isdigit() else 0)
        bucket = selected[aid]
        identity = ("request", str(row["request_id"])) if row.get("request_id") else ("usage", ident)
        if not identity[1] or (identity in bucket and bucket[identity][0] >= rank):
            continue
        if len(bucket) == 10 and identity not in bucket:
            oldest = min(bucket, key=lambda key: bucket[key][0])
            if rank <= bucket[oldest][0]:
                continue
            del bucket[oldest]
        bucket[identity] = (rank, row)
        if len(bucket) == 10:
            # Skip older history on the normal newest-first path, still handle ties and reordering.
            oldest_ts[aid] = min(item[0][0] for item in bucket.values())

    result = []
    for aid, account in accounts.items():
        samples = []
        for (ts, _), row in sorted(selected[aid].values(), key=lambda entry: entry[0], reverse=True):
            tokens, duration = metric(row.get("output_tokens")), metric(row.get("duration_ms"))
            speed = tokens * 1000 / duration if tokens and duration else None
            first = metric(row.get("first_token_ms"))
            model = str(row.get("requested_model") or row.get("model") or "").strip()
            samples.append(dict(at=ts, model=model[:120] if "@" not in model else "",
                                output=tokens, duration_ms=duration, tps=speed,
                                first_ms=first if first and duration and first <= duration else None))
        speeds = [s["tps"] for s in samples if s["tps"] is not None]
        firsts = [s["first_ms"] for s in samples if s["first_ms"] is not None]
        result.append(dict(id=aid, name=account["name"],
                           priority=account.get("priority"), schedulable=account.get("schedulable"),
                           groups=[dict(id=g, name=n) for g, n in account["groups"].items()],
                           samples=samples, valid=len(speeds),
                           average_tps=statistics.fmean(speeds) if speeds else None,
                           average_first_ms=statistics.fmean(firsts) if firsts else None,
                           slow=sum(speed < 20 for speed in speeds)))
    return result


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * fraction
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def key_for(log: dict[str, Any]) -> tuple | None:
    account_id = str(log.get("account_id") or "")
    model = str(log.get("requested_model") or log.get("model") or "")
    if not account_id or not model:
        return None
    stream = log.get("stream")
    return (account_id, model, stream if isinstance(stream, bool) else None,
            str(log.get("service_tier") or "unknown"),
            str(log.get("reasoning_effort") or "unknown"), str(log.get("group_id") or ""))


def summarize(logs: list[dict[str, Any]]) -> dict[str, Any]:
    ttft = []
    speed = []
    by_length: dict[int, list[float]] = defaultdict(list)
    errors: dict[str, int] = defaultdict(int)
    successes = 0
    token_field_count = 0
    for log in logs:
        if log.get("output_tokens") not in (None, ""):
            token_field_count += 1
        if log.get("status") == "success":
            successes += 1
            first = positive_number(log.get("first_token_ms"))
            if first is not None:
                ttft.append(first)
            value = measured_tps(log)
            if value is not None:
                speed.append(value)
                tokens = positive_number(log["output_tokens"])
                for lower, upper, _ in TPS_FLOORS:
                    if lower <= tokens and (upper is None or tokens < upper):
                        by_length[lower].append(value)
                        break
        elif log.get("status") == "error":
            code = log.get("status_code")
            if isinstance(code, str) and code.isdecimal() and len(code) <= 3:
                code = int(code)
            category = "限流" if code == 429 else "认证或额度" if code in (401, 402, 403) else "上游错误" if isinstance(code, int) and code >= 500 else "其他错误"
            errors[category] += 1
    failures = sum(errors.values())
    completed = successes + failures
    failure_rate = 100 * failures / completed if completed else None
    return {
        "requests": len(logs),
        "successes": successes,
        "errors": dict(errors),
        "attempts_with_outcome": completed,
        "failure_rate_percent": round(failure_rate, 2) if failure_rate is not None else None,
        "high_failure_rate": completed >= MIN_SAMPLES and failure_rate >= HIGH_FAILURE_RATE_PERCENT,
        "ttft_samples": len(ttft),
        "ttft_median_ms": round(statistics.median(ttft), 1) if ttft else None,
        "ttft_p95_ms": round(percentile(ttft, .95), 1) if ttft else None,
        "tps_by_length": {k: {"samples": len(values), "median": statistics.median(values)}
                          for k, values in by_length.items() if len(values) >= MIN_SAMPLES},
        "speed_samples": len(speed),
        "speed_median_tps": round(statistics.median(speed), 2) if speed else None,
        "output_token_samples": token_field_count,
    }


def outcome_rank(row, request_log=True):
    """Explicit outcomes first, then newest, then request log over billing, then failure."""
    return (row.get("status") in ("success", "error"), request_log and row.get("explicit_outcome") is True,
            row.get("ts") or 0, request_log, row.get("status") == "error")


def request_outcomes(usage: list[dict], requests: list[dict], cutoff: float) -> dict:
    """Prefer explicit business outcomes. Use the latest observation when inferring a result."""
    outcomes = {}
    unlinked = 0
    for request_log, source in ((False, usage), (True, requests)):
        for row in source:
            if (row.get("ts") or 0) < cutoff or row.get("status") not in ("success", "error"):
                continue
            key = row.get("request_id")
            if not key:
                unlinked += 1
                continue
            rank = outcome_rank(row, request_log)
            if key not in outcomes or rank > outcomes[key][0]:
                outcomes[key] = (rank, row["status"])
    successes = sum(status == "success" for _, status in outcomes.values())
    return {"requests": len(outcomes), "successes": successes, "failures": len(outcomes) - successes,
            "unlinked_records": unlinked}


MODEL_BUCKET_LIMIT = 500


def model_stats(logs, start, end, accounts=None, groups=None):
    """Aggregate the retained request log, independent of pagination and upstream attempts."""
    outcomes = {}
    for index, row in enumerate(logs):
        ts = row.get("ts")
        if ts is None or not start <= ts < end or row.get("status") not in ("success", "error"):
            continue
        if accounts is not None:
            account = accounts.get(str(row.get("account_id") or ""))
            group = str(row.get("group_id") or "")
            if not account or (group and group not in account["groups"]):
                continue
        # The store has already deduplicated overlapping pages by record ID or fingerprint.
        # Distinct log IDs can still describe the same client request.
        key = str(row["request_id"]) if row.get("request_id") else index
        previous = outcomes.get(key)
        if previous is None or outcome_rank(row) > outcome_rank(previous):
            outcomes[key] = row

    def label(value):
        if isinstance(value, str) and len(value) <= 160 and "@" not in value and value.isprintable():
            return value.strip()
        return ""

    buckets = {}
    for row in outcomes.values():
        model = label(row.get("model")) or "未知模型"
        group_id = str(row.get("group_id") or "")
        group = label(row.get("group_name"))
        if group == group_id:  # normalize_log also uses the ID as a last-resort log display value.
            group = ""
        if groups is not None:
            group = label(groups.get(group_id)) or (group if accounts is None else "")
        channel = label(row.get("channel")) or group or label(row.get("platform")) or "未知渠道"
        key = (model, channel)
        # Model names can originate in client input. Bound both the response and the number of counters.
        if key not in buckets and len(buckets) >= MODEL_BUCKET_LIMIT:
            key = None
        if key not in buckets:
            buckets[key] = dict(model=model if key else "其他模型与渠道", channel=channel if key else "",
                                requests=0, successes=0, failures=0, first_samples=0, duration_samples=0,
                                first_ms=0, duration_ms=0)
        bucket = buckets[key]
        bucket["requests"] += 1
        if row["status"] == "error":
            bucket["failures"] += 1
            continue
        bucket["successes"] += 1
        duration = metric(row.get("duration_ms"))
        first = metric(row.get("first_token_ms"))
        if duration:
            bucket["duration_ms"] += duration
            bucket["duration_samples"] += 1
        if first and row.get("stream") is not False and (not duration or first <= duration):
            bucket["first_ms"] += first
            bucket["first_samples"] += 1

    for bucket in buckets.values():
        for field in ("first", "duration"):
            samples = bucket[field + "_samples"]
            total = bucket.pop(field + "_ms")
            bucket["avg_" + field + "_ms"] = total / samples if samples else None
    rows = [buckets[key] for key in sorted(k for k in buckets if k is not None)]
    if None in buckets:
        rows.append(buckets[None])
    return dict(rows=rows, requests=len(outcomes), combined=None in buckets)


def account_attempts(usage: list[dict], requests: list[dict], upstream: list[dict]) -> list[dict]:
    failures = []
    upstream_by_request: dict[tuple, set[tuple]] = defaultdict(set)
    identified = set()

    def keys(row: dict) -> tuple[tuple, tuple]:
        scope = str(row.get("request_id") or ""), str(row.get("account_id") or "")
        detail = str(row.get("group_id") or ""), str(row.get("attempt_id") or "")
        return scope, detail

    for row in upstream:
        if row.get("account_id"):
            scope, detail = keys(row)
            if scope[0] and detail[1] and (scope, detail) in identified:
                continue
            failures.append(dict(row, status="error"))
            if scope[0]:
                upstream_by_request[scope].add(detail)
                if detail[1]:
                    identified.add((scope, detail))
    request_only = set()
    for row in requests:
        if row["status"] != "error" or not row.get("account_id"):
            continue
        scope, detail = keys(row)
        group, attempt = detail
        if scope[0] and any((not group or not known_group or group == known_group)
                            and (not attempt or not known_attempt or attempt == known_attempt)
                            for known_group, known_attempt in upstream_by_request.get(scope, ())):
            continue
        if scope[0]:
            if (scope, detail) in request_only:
                continue
            request_only.add((scope, detail))
        failures.append(row)
    return usage + failures


def group_logs(logs: list[dict[str, Any]], start: float, end: float) -> dict[tuple, list[dict[str, Any]]]:
    groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for log in logs:
        timestamp = log.get("ts")
        key = key_for(log)
        if key is not None and isinstance(timestamp, (int, float)) and start <= timestamp < end:
            groups[key].append(log)
    return groups


def group_summaries(groups: dict[tuple, list[dict[str, Any]]]) -> dict[tuple, dict[str, Any]]:
    return {key: summarize(items) for key, items in groups.items()}


def peers_for(key: tuple, summaries: dict[tuple, dict[str, Any]], field: str, count_field: str) -> list[float]:
    comparable = key[1:]
    return [float(row[field]) for other, row in summaries.items()
            if other[0] != key[0] and other[1:] == comparable
            and row[count_field] >= MIN_SAMPLES and row[field] is not None]


def evidence(key: tuple, row: dict[str, Any], summaries: dict[tuple, dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {"speed_ratio": None, "ttft_ratio": None,
                              "degraded": False, "severe": False, "reasons": [], "signals": set()}
    ratios = []
    for bucket, own in row["tps_by_length"].items():
        peers = [other["tps_by_length"][bucket]["median"] for other_key, other in summaries.items()
                 if other_key != key and other_key[1:] == key[1:] and bucket in other["tps_by_length"]]
        if len(peers) >= MIN_PEERS:
            baseline = statistics.median(peers)
            ratios.append((own["median"] / baseline, bucket, baseline, len(peers)))
            if own["median"] / baseline < WATCH_SPEED_RATIO:
                result["signals"].add(("relative_tps", bucket))
    if ratios:
        speed_ratio, bucket, baseline, peer_count = min(ratios)
        result.update(speed_ratio=round(speed_ratio, 3), peer_speed_median_tps=round(baseline, 2),
                      speed_bucket_median_tps=round(row["tps_by_length"][bucket]["median"], 2),
                      speed_peer_count=peer_count,
                      speed_bucket_min_tokens=bucket)
        if speed_ratio < WATCH_SPEED_RATIO:
            result["degraded"] = True
            result["severe"] = speed_ratio < SUSPECT_SPEED_RATIO
            result["reasons"].append(f"同输出长度档（起点 {bucket} token）的速度比为 {speed_ratio:.2f}")
    if row["ttft_samples"] >= MIN_SAMPLES:
        peers = peers_for(key, summaries, "ttft_p95_ms", "ttft_samples")
        if len(peers) >= MIN_PEERS:
            baseline = statistics.median(peers)
            result["peer_ttft_p95_ms"] = round(baseline, 1)
            ttft_ratio = row["ttft_p95_ms"] / baseline if baseline > 0 else None
            result["ttft_ratio"] = round(ttft_ratio, 3) if ttft_ratio is not None else None
            if ttft_ratio is not None and ttft_ratio > WATCH_TTFT_RATIO:
                result["signals"].add(("ttft", None))
            if ttft_ratio is not None and ttft_ratio > SUSPECT_TTFT_RATIO:
                result["degraded"] = result["severe"] = True
                result["reasons"].append("首字耗时 P95 高于同组的 1.5 倍")
            elif ttft_ratio is not None and ttft_ratio > WATCH_TTFT_RATIO:
                result["degraded"] = True
                result["reasons"].append("首字耗时 P95 高于同组的 1.25 倍")
    return result


def absolute_tps_evidence(logs: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {"checked": False, "degraded": False, "severe": False, "reasons": [], "signals": set()}
    for lower, upper, floor in TPS_FLOORS:
        values = []
        for log in logs:
            tokens = positive_number(log.get("output_tokens"))
            tps = measured_tps(log)
            if tokens is not None and tps is not None and lower <= tokens and (upper is None or tokens < upper):
                values.append(tps)
        if len(values) < MIN_ABSOLUTE_SAMPLES:
            continue
        result["checked"] = True
        median = statistics.median(values)
        if median < floor:
            result["signals"].add(("absolute_tps", lower))
        label = f"{lower}–{upper - 1}" if upper is not None else f"{lower}+"
        if median < floor * SUSPECT_SPEED_RATIO:
            result["degraded"] = result["severe"] = True
            result["reasons"].append(f"{label} token 请求的 TPS 中位数 {median:.1f}，低于固定底线 {floor:g} 的 60%")
        elif median < floor:
            result["degraded"] = True
            result["reasons"].append(f"{label} token 请求的 TPS 中位数 {median:.1f}，低于固定底线 {floor:g}")
    return result


def evaluate(logs: list[dict[str, Any]], account_names: dict[str, str] | None = None,
             now_ts: float | None = None, assessment_ready: bool = True) -> dict[str, Any]:
    """Produce explainable 72-hour and 7-day quality observations."""
    current = time.time() if now_ts is None else now_ts
    current_groups = group_logs(logs, current - WINDOW_SECONDS, current)
    previous_groups = group_logs(logs, current - 2 * WINDOW_SECONDS, current - WINDOW_SECONDS)
    weekly_groups = group_logs(logs, current - WEEK_SECONDS, current)
    recent = group_summaries(current_groups)
    previous = group_summaries(previous_groups)
    weekly = group_summaries(weekly_groups)
    rows = []
    accounts = {str(key): value for key, value in (account_names or {}).items()}
    for key in sorted(set(recent) | set(weekly),
                      key=lambda item: (item[0], item[1], -1 if item[2] is None else int(item[2]), item[3], item[4])):
        current_row = recent.get(key, summarize([]))
        weekly_row = weekly.get(key, summarize([]))
        current_evidence = evidence(key, current_row, recent)
        prior_evidence = evidence(key, previous.get(key, summarize([])), previous)
        absolute_current = absolute_tps_evidence(current_groups.get(key, []))
        absolute_prior = absolute_tps_evidence(previous_groups.get(key, []))
        for combined, absolute in ((current_evidence, absolute_current), (prior_evidence, absolute_prior)):
            combined["degraded"] |= absolute["degraded"]
            combined["severe"] |= absolute["severe"]
            combined["signals"].update(absolute["signals"])
            combined["reasons"].extend(absolute["reasons"])
        comparable = (current_evidence["speed_ratio"] is not None or
                      current_evidence["ttft_ratio"] is not None or absolute_current["checked"])
        persistent = bool(current_evidence["signals"] & prior_evidence["signals"])
        display = current_row if comparable or current_row["requests"] >= MIN_SAMPLES else weekly_row
        window = "72h" if display is current_row else "7d"
        state = "数据不足" if not assessment_ready or not comparable else "疑似低质量" if current_evidence["severe"] or persistent else "待观察" if current_evidence["degraded"] else "正常"
        reasons = list(current_evidence["reasons"])
        if state == "疑似低质量":
            reasons.append("最近 72 小时严重退化" if current_evidence["severe"] else "连续两个 72 小时窗口退化")
        rows.append({
            "account_id": key[0], "account_name": accounts.get(key[0], key[0]), "group_id": key[5],
            "model": key[1], "stream": key[2], "service_tier": key[3],
            "reasoning_effort": key[4], "window": window, "metrics": display,
            "state": state, "reasons": reasons if assessment_ready else ["用量尚未完整同步，暂不判定"],
            "speed_bucket_min_tokens": current_evidence.get("speed_bucket_min_tokens"),
            "speed_bucket_median_tps": current_evidence.get("speed_bucket_median_tps"),
            "speed_peer_count": current_evidence.get("speed_peer_count"),
            "persistent": persistent,
            "recent_metrics": current_row,
            "week_requests": weekly_row["requests"],
            "week_speed": weekly_row["speed_median_tps"],
            "speed_ratio": current_evidence["speed_ratio"],
            "ttft_ratio": current_evidence["ttft_ratio"],
            "peer_speed_median_tps": current_evidence.get("peer_speed_median_tps"),
            "peer_ttft_p95_ms": current_evidence.get("peer_ttft_p95_ms"),
            "previous_window_degraded": prior_evidence["degraded"],
            "absolute_tps_checked": absolute_current["checked"],
        })
    represented = {row["account_id"] for row in rows}
    for account_id, name in accounts.items():
        if account_id in represented:
            continue
        rows.append({
            "account_id": account_id, "account_name": name, "model": "—",
            "stream": None, "service_tier": "unknown", "reasoning_effort": "unknown",
            "window": "7d", "metrics": summarize([]), "state": "数据不足",
            "reasons": ["最近 7 天没有可评估请求"], "speed_ratio": None,
            "ttft_ratio": None, "peer_speed_median_tps": None,
            "peer_ttft_p95_ms": None, "previous_window_degraded": False,
            "absolute_tps_checked": False,
        })
    order = {"疑似低质量": 0, "待观察": 1, "正常": 2, "数据不足": 3}
    rows.sort(key=lambda row: (order[row["state"]], -row["metrics"]["requests"], row["account_id"], row["model"]))
    account_states: dict[str, str] = {}
    for row in rows:
        account_id = row["account_id"]
        if account_id not in account_states or order[row["state"]] < order[account_states[account_id]]:
            account_states[account_id] = row["state"]
    week = [item for item in logs if isinstance(item.get("ts"), (int, float))
            and current - WEEK_SECONDS <= item["ts"] < current]
    coverage = summarize(week)
    return {
        "generated_at": current,
        "mode": "只观察",
        "assessment_ready": assessment_ready,
        "minimum_samples": MIN_SAMPLES,
        "minimum_peers": MIN_PEERS,
        "minimum_absolute_samples": MIN_ABSOLUTE_SAMPLES,
        "absolute_tps_floors": [
            {"output_tokens": f"{lower}–{upper - 1}" if upper is not None else f"{lower}+",
             "minimum_tps": floor}
            for lower, upper, floor in TPS_FLOORS],
        "coverage": {"request_logs": coverage["requests"],
                     "output_tokens": coverage["output_token_samples"],
                     "measured_speed": coverage["speed_samples"]},
        "states": {state: sum(value == state for value in account_states.values()) for state in order},
        "rows": rows,
    }
