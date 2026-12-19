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


def high_failure(failed, completed):
    return completed >= MIN_SAMPLES and failed * 100 >= completed * HIGH_FAILURE_RATE_PERCENT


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
        "high_failure_rate": high_failure(failures, completed),
        "ttft_samples": len(ttft),
        "ttft_median_ms": round(statistics.median(ttft), 1) if ttft else None,
        "ttft_p95_ms": round(percentile(ttft, .95), 1) if ttft else None,
        "tps_by_length": {k: {"samples": len(values), "median": statistics.median(values)}
                          for k, values in by_length.items() if len(values) >= MIN_SAMPLES},
        "speed_samples": len(speed),
        "speed_median_tps": round(statistics.median(speed), 2) if speed else None,
        "output_token_samples": token_field_count,
    }


def caller_scope(item):
    for field, prefix in (("api_key_id", "api"), ("user_id", "user")):
        value = item.get(field)
        if not isinstance(value, bool) and str(value or "").isascii() and str(value or "").isdecimal() and int(value) > 0:
            return prefix + ":" + str(int(value))
    return ""


class WindowOutcomes:
    """Resolve request-list records without retaining raw logs or relying on page order."""

    def __init__(self):
        self.results = {}
        self.projections = {}
        self.failed_accounts = defaultdict(set)

    def latest(self, key):
        result = self.results.get(key)
        projection = self.projections.get(key)
        if projection and (result is None or projection[0] > result[0]):
            return (projection[0], *projection[2])
        return result

    def add(self, key, row, *metrics):
        failed = row["status"] == "error"
        rank = row["explicit_outcome"], row["ts"], failed
        account = str(row["account_id"] or "")
        if failed:
            self.failed_accounts[key].add(account)
        if row.get("_billing_projection"):
            best = self.projections.get(key)
            if best is None or rank > best[0]:
                self.projections[key] = rank, account, metrics
        else:
            best = self.results.get(key)
            if best is None or rank > best[0]:
                self.results[key] = (rank, *metrics)

    def resolve(self):
        while self.projections:
            key, (rank, account, metrics) = self.projections.popitem()
            failed = self.failed_accounts.get(key)
            # A same-account billing row cannot reverse an explicit failure.
            # A later success on a different account is retry evidence.
            if failed and (not account or "" in failed or account in failed):
                continue
            previous = self.results.get(key)
            if previous is None or rank > previous[0]:
                self.results[key] = (rank, *metrics)
        return self.results


def request_outcomes(usage: list[dict], requests: list[dict], cutoff: float) -> dict:
    """Prefer explicit business outcomes. Use the latest observation when inferring a result."""
    outcomes = {}
    # A later billed projection from another account is independent retry evidence.
    billed = defaultdict(list)
    failed = defaultdict(list)
    for row in usage:
        billed[(str(row.get("_quality_scope") or ""), row.get("request_id"))].append(row)
    for row in requests:
        if row.get("status") == "error":
            failed[(str(row.get("_quality_scope") or ""), row.get("request_id"))].append(row)
    unlinked = 0
    for request_log, source in ((False, usage), (True, requests)):
        for row in source:
            if (row.get("ts") or 0) < cutoff or row.get("status") not in ("success", "error"):
                continue
            key = row.get("request_id")
            if not key:
                unlinked += 1
                continue
            key = (str(row.get("_quality_scope") or ""), key)
            retry = False
            if row.get("_billing_projection") and row.get("status") == "success":
                linked = [b for b in billed[key]
                          if (b.get("requested_model") or b.get("model")) == (row.get("requested_model") or row.get("model"))
                          and all(b.get(k) == row.get(k) for k in ("account_id", "group_id", "ts"))]
                errors = failed[key]
                retry = (len(linked) == 1 and bool(errors)
                         and all(row.get("account_id") and e.get("account_id")
                                 and row["account_id"] != e["account_id"]
                                 and row.get("group_id") == e.get("group_id")
                                 and (row.get("ts") or 0) > (e.get("ts") or 0) for e in errors))
            # At equal timestamps, prefer request logs to billing, then a reported failure.
            rank = (request_log and row.get("explicit_outcome") is True and (not row.get("_billing_projection") or retry), row.get("ts") or 0,
                    request_log, row["status"] == "error")
            if key not in outcomes or rank > outcomes[key][0]:
                outcomes[key] = (rank, row["status"])
    successes = sum(status == "success" for _, status in outcomes.values())
    return {"requests": len(outcomes), "successes": successes, "failures": len(outcomes) - successes,
            "unlinked_records": unlinked}


def account_attempts(usage: list[dict], requests: list[dict], upstream: list[dict]) -> list[dict]:
    """Correlate observations only inside an exact caller/request/account/group."""
    def scope(row):
        return tuple(str(row.get(k) or "") for k in
                     ("_quality_scope", "request_id", "account_id", "group_id"))

    def attempt(row):
        return str(row.get("attempt_id") or "")

    def compatible(a, b):
        return (scope(a) == scope(b) and bool(a.get("request_id"))
                and not ((a.get("requested_model") or a.get("model")) and (b.get("requested_model") or b.get("model"))
                         and (a.get("requested_model") or a.get("model")) != (b.get("requested_model") or b.get("model")))
                and not (attempt(a) and attempt(b) and attempt(a) != attempt(b)))

    failures = []
    by_scope = defaultdict(list)
    by_error = defaultdict(list)
    by_attempt = {}
    finals = defaultdict(list)
    for row in requests:
        if row.get("status") == "error" and row.get("account_id"):
            finals[scope(row)].append(row)
    for origin, source in (("upstream", upstream), ("request", requests)):
        for raw in source:
            if not raw.get("account_id") or (origin == "request" and raw.get("status") != "error"):
                continue
            row = dict(raw, status="error")
            key = scope(row)
            error_id = raw.get("error_id") if origin == "request" else raw.get("id")
            matches = by_error.get((key, str(error_id)), []) if error_id else []
            known = by_attempt.get((key, attempt(row))) if attempt(row) and key[1] else None
            if known is not None:
                matches = [known]
            # A missing attempt number is not a wildcard over distinct attempts.
            if not matches and origin == "request" and not error_id and key[1]:
                candidates = by_scope[key]
                if len(candidates) == 1 and len(finals[key]) == 1:
                    old = failures[candidates[0]]
                    if compatible(old, row):
                        matches = candidates
            selected = [i for i in matches if compatible(failures[i], row)]
            if len(selected) == 1:
                i = selected[0]
                failures[i] = {**failures[i], **{k: v for k, v in row.items() if v not in (None, "")}}
            else:
                i = len(failures)
                failures.append(row)
                by_scope[key].append(i)
            if error_id:
                if i not in by_error[(key, str(error_id))]:
                    by_error[(key, str(error_id))].append(i)
            if attempt(row) and key[1]:
                by_attempt[(key, attempt(row))] = i

    bills = defaultdict(list)
    bill_attempts = defaultdict(int)
    successes = defaultdict(list)
    for row in usage:
        bills[scope(row)].append(row)
        bill_attempts[scope(row), attempt(row)] += 1
    for row in requests:
        if row.get("status") == "success":
            successes[scope(row)].append(row)
    output = []
    for row in usage:
        key = scope(row)
        candidates = by_scope[key] if key[1] else []
        exact = [i for i in candidates if attempt(row) and bill_attempts[key, attempt(row)] == 1
                 and attempt(failures[i]) == attempt(row)
                 and compatible(row, failures[i])]
        unique = []
        if len(bills[key]) == len(candidates) == len(finals[key]) == 1:
            failure = failures[candidates[0]]
            later = any(not x.get("_billing_projection")
                        and (x.get("ts") or 0) > (failure.get("ts") or 0) for x in successes[key])
            projection_conflict = any(not x.get("_billing_projection")
                                      and attempt(x) != attempt(failure) for x in successes[key])
            if (compatible(row, failure) and not later and not projection_conflict
                    and not (attempt(row) or attempt(failure))):
                unique = candidates
        match = exact or unique
        if len(match) != 1:
            output.append(row)
            continue
        i = match[0]
        # Preserve billing dimensions on a quality-only copy, never mutate the ledger.
        failures[i] = {**row, **{k: v for k, v in failures[i].items() if v not in (None, "")},
                       "status": "error"}
    return output + failures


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
             now_ts: float | None = None, assessment_ready: bool = True,
             coverage_hours: int = 168) -> dict[str, Any]:
    """Produce explainable 72-hour and 7-day quality observations."""
    current = time.time() if now_ts is None else now_ts
    hours = min(168, max(0, coverage_hours))
    recent_hours = min(hours, 72)
    start = current - hours * 3600
    current_groups = group_logs(logs, current - recent_hours * 3600, current)
    previous_groups = (group_logs(logs, current - 2 * WINDOW_SECONDS, current - WINDOW_SECONDS)
                       if assessment_ready and hours >= 144 else {})
    weekly_groups = group_logs(logs, start, current)
    background = "7d" if hours == 168 else f"{hours}h"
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
        window = (f"{recent_hours}h" if display is current_row else background) if assessment_ready else "partial"
        state = "数据不足" if not assessment_ready or not comparable else "疑似低质量" if current_evidence["severe"] or persistent else "待观察" if current_evidence["degraded"] else "正常"
        reasons = list(current_evidence["reasons"])
        if state == "疑似低质量":
            reasons.append(f"最近 {recent_hours} 小时严重退化" if current_evidence["severe"] else "连续两个 72 小时窗口退化")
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
            "window": background if assessment_ready else "partial", "metrics": summarize([]), "state": "数据不足",
            "reasons": [f"最近 {hours} 小时没有可评估请求" if assessment_ready else "用量尚未完整同步，暂不判定"], "speed_ratio": None,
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
            and start <= item["ts"] < current]
    coverage = summarize(week)
    return {
        "generated_at": current,
        "mode": "只观察",
        "assessment_ready": assessment_ready,
        "coverage_hours": hours if assessment_ready else None,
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
