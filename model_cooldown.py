"""Replay native model cooldowns and optionally extend confirmed overload windows."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import threading
import time

ZONE = timezone(timedelta(hours=8))
MARKERS = ("server_is_overloaded", "our servers are currently overloaded")
FOLLOWUP_SECONDS = 30 * 60
CAPACITY_LOOKBACK = 15 * 60
SHARED_FAILURE_SECONDS = 120
BASE_MINUTES = 15
SUPPORTED_SECOND_MINUTES = (30, 45)
LOOKBACK_SECONDS = 90 * 60
DETAILS_PER_POLL = 20


def parse_time(value) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None

def stamp(value: float | None) -> str | None:
    return datetime.fromtimestamp(value, ZONE).isoformat(timespec="seconds") if value is not None else None


def int_value(value, default=0) -> int:
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return default


def identity(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:24]


def model_name(value) -> str:
    return value.strip()[:160] if isinstance(value, str) else ""


def timestamp_millis(value) -> float | None:
    millis = int_value(value)
    return millis / 1000 if 0 < millis < 4_102_444_800_000 else None


def object_json(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def is_overload(status, *messages) -> bool:
    return int_value(status) == 503 and any(
        word in text.lower() for word in MARKERS for text in messages if isinstance(text, str)
    )


@dataclass(frozen=True)
class Call:
    id: str
    account: int
    model: str
    requested: str
    timestamp: float
    observed_at: float
    outcome: str
    status: int
    request: str
    endpoint: str
    first_token_ms: int | None = None
    duration_ms: int | None = None
    recovered: bool | None = None
    messages: tuple[str, ...] = ()


def usage_call(row: dict) -> Call | None:
    ended = row.get("ts") or parse_time(row.get("created_at"))
    account = int_value(row.get("account_id"))
    requested = model_name(row.get("model") or row.get("requested_model"))
    model = model_name(row.get("upstream_model")) or requested
    if not ended or not account or not model or row.get("id") in (None, ""):
        return None
    duration = max(0, int_value(row.get("duration_ms")))
    return Call(
        f"usage:{row['id']}", account, model, requested, ended - duration / 1000, ended,
        "success", 200, identity(row["request_id"]) if row.get("request_id") else "",
        str(row.get("inbound_endpoint") or "")[:120],
        int_value(row["first_token_ms"]) if row.get("first_token_ms") is not None else None, duration,
    )


def upstream_calls(row: dict, detail: dict, keywords=MARKERS) -> list[Call]:
    items = detail.get("upstream_errors")
    if isinstance(items, str):
        items = json.loads(items) if items.strip() else None
    if not isinstance(items, list):
        items = [{
            "account_id": detail.get("account_id") or row.get("account_id"),
            "upstream_status_code": detail.get("upstream_status_code"),
            "message": detail.get("upstream_error_message"),
            "detail": detail.get("upstream_error_detail"),
        }]
    observed = row.get("ts") or parse_time(row.get("created_at") or detail.get("created_at"))
    request = identity(row["request_id"]) if row.get("request_id") else ""
    requested = model_name(detail.get("requested_model") or row.get("requested_model") or row.get("model") or detail.get("model"))
    model = model_name(detail.get("upstream_model") or row.get("upstream_model")) or requested
    endpoint = str(row.get("inbound_endpoint") or detail.get("inbound_endpoint") or "")[:120]
    recovered = str(detail.get("message") or row.get("message") or "").startswith("Recovered")
    calls = []
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        account = int_value(item.get("account_id"))
        event_model = model_name(item.get("upstream_model")) or model
        status = int_value(item.get("upstream_status_code"))
        timestamp = timestamp_millis(item.get("at_unix_ms")) or observed
        if not account or not event_model or timestamp is None:
            continue
        if not status and not item.get("kind"):
            continue
        messages = tuple(item[key].lower() for key in ("message", "detail", "upstream_response_body")
                         if status == 503 and isinstance(item.get(key), str))
        overload = is_overload(status, *messages)
        # Retain only configured matches, never raw response bodies in the replay cache.
        matches = tuple(word for word in keywords if any(word in message for message in messages)) if overload else ()
        calls.append(Call(
            f"ops:{row['id']}:{position}", account, event_model, requested, timestamp, timestamp,
            "overload" if overload else "error", status, request, endpoint, recovered=recovered,
            messages=matches,
        ))
    return calls


def configured_rules(account: dict) -> list[dict]:
    credentials = object_json(account.get("credentials"))
    if credentials.get("temp_unschedulable_enabled") is not True:
        return []
    rules = credentials.get("temp_unschedulable_rules")
    return [
        r for r in rules if isinstance(r, dict)
        and int_value(r.get("error_code")) == 503
        and (r.get("scope") or "model") == "model"
        and 0 < int_value(r.get("duration_minutes")) <= 1440
        and isinstance(r.get("keywords"), list)
        and r["keywords"] and all(isinstance(k, str) and k.strip() for k in r["keywords"])
    ] if isinstance(rules, list) else []


def valid_tiers(seconds):
    return (len(seconds) == 2 and all(type(s) is int and s % 60 == 0 for s in seconds)
            and 0 < seconds[0] < seconds[1] and seconds[1] // 60 in SUPPORTED_SECOND_MINUTES)


def first_rule_plan(account, strategy):
    credentials = object_json(account.get("credentials"))
    rules = credentials.get("temp_unschedulable_rules")
    candidates = configured_rules(account)
    if (not isinstance(account.get("credentials"), dict)
            or len(candidates) != 1 or candidates[0].get("scope") != "model"
            or any(not isinstance(r, dict) for r in rules)
            or sum(int_value(r.get("error_code")) == 503 for r in rules) != 1):
        raise ValueError("主站规则不可见、未启用、含多条 503 或未明确指定模型级，请先在 Sub2API 核对")
    if not valid_tiers(strategy["cooldowns"]) or not strategy["keywords"]:
        raise ValueError("请先保存有效的两档时长和首档关键词")
    original = candidates[0]
    before = {key: original[key] for key in ("duration_minutes", "keywords")}
    after = {"duration_minutes": strategy["cooldowns"][0] // 60, "keywords": strategy["keywords"]}
    # Keep native spelling/order when equivalent. The first matching keyword is recorded upstream.
    if [k.strip().lower() for k in before["keywords"]] == [k.lower() for k in after["keywords"]]:
        after["keywords"] = before["keywords"]
    updated = [r | after if r is original else r for r in rules]
    return before, after, updated


def native_windows(accounts: dict[int, dict]) -> list[tuple]:
    result = []
    for account_id, account in accounts.items():
        limits = object_json(object_json(account.get("extra")).get("model_rate_limits"))
        for name, data in limits.items():
            value = object_json(data)
            reason = object_json(value.get("reason") or value.get("rate_limit_reason"))
            started = int_value(reason.get("triggered_at_unix"))
            end = int_value(reason.get("until_unix"))
            match = str(reason.get("matched_keyword") or "").strip().lower()
            if (int_value(reason.get("status_code")) == 503
                    and (match in MARKERS or object_json(value.get("monitor_cooldown_policy")).get("error_id"))
                    and 0 < started < end):
                result.append((account_id, model_name(name), float(started), float(end)))
    return result


@dataclass
class Cycle:
    failures: int = 0
    successes: int = 0
    until: float = 0
    previous_attempt: str = ""
    first_return_seen: bool = False
    confirmed_minutes: int = 0
    strategy_id: str | None = None
    base_minutes: int = BASE_MINUTES
    native_key: str = ""
    confirmed_until: float | None = None


@dataclass
class Replay:
    accounts: dict[int, dict]
    windows: list[tuple]
    minimum_spare: int
    strategies: list[dict] | None = None
    cycles: dict[tuple[int, str], Cycle] = field(default_factory=dict)
    recent_success: dict[str, dict[int, float]] = field(default_factory=lambda: defaultdict(dict))
    recent_overload: dict[str, deque] = field(default_factory=lambda: defaultdict(deque))
    unavailable: dict[tuple[int, str], list[tuple[float, float]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    windows_by_model: dict[tuple[int, str], list[tuple[float, float]]] = field(
        default_factory=lambda: defaultdict(list)
    )

    def __post_init__(self):
        for account, model, start, due in self.windows:
            self.windows_by_model[account, model].append((start, due))

    def find_window(self, call: Call) -> tuple[str, float, float] | None:
        for model in dict.fromkeys((call.model, call.requested)):
            match = min(
                ((abs(start - call.timestamp), start, -end)
                 for start, end in self.windows_by_model.get((call.account, model), [])
                 if abs(start - call.timestamp) <= 4),
                default=None,
            )
            if match:
                return model, match[1], -match[2]
        return None

    def capacity(self, now: float, name: str, target: int) -> tuple[int, int]:
        burst = self.recent_overload[name]
        while burst and burst[0][0] < now - SHARED_FAILURE_SECONDS:
            burst.popleft()
        recently_overloaded = len({account for _, account in burst})
        spare = 0
        for account, seen in self.recent_success[name].items():
            if account == target or not now - CAPACITY_LOOKBACK <= seen <= now:
                continue
            profile = self.accounts.get(account, {})
            if profile.get("schedulable") is not True or profile.get("status") != "active":
                continue
            expires = parse_time(profile.get("expires_at"))
            if profile.get("auto_pause_on_expired") and expires is not None and expires <= now:
                continue
            if any((parse_time(profile.get(field)) or 0) > now for field in (
                "temp_unschedulable_until", "overload_until", "rate_limit_reset_at",
            )):
                continue
            limits = object_json(object_json(profile.get("extra")).get("model_rate_limits"))
            limit = object_json(limits.get(name))
            limited_at = parse_time(limit.get("rate_limited_at"))
            limit_until = parse_time(limit.get("rate_limit_reset_at"))
            if limit_until and (limited_at is None or limited_at <= now) and now < limit_until:
                continue
            intervals = self.unavailable.get((account, name), [])
            confirmed = self.windows_by_model.get((account, name), [])
            if any(start <= now < end for start, end in (*intervals, *confirmed)):
                continue
            spare += 1
        return spare, recently_overloaded

    def strategy_for(self, call: Call) -> dict | None:
        if self.strategies is None:
            return {"id": "native-default", "cooldowns": [900, 1800]}
        return next((rule for rule in self.strategies
                     if (not rule["keywords"] or any(
                         keyword.casefold() in message for keyword in rule["keywords"] for message in call.messages
                     )) and valid_tiers(rule["cooldowns"])), None)

    def run(self, calls: list[Call]) -> list[dict]:
        decisions = []
        seen_failures = set()
        seen_successes = set()
        for call in sorted(calls, key=lambda x: (x.timestamp, x.outcome == "success", x.id)):
            at = call.timestamp
            key = (call.account, call.model)
            cycle = self.cycles.setdefault(key, Cycle())
            if call.outcome == "success":
                success = (key, call.request or call.id)
                if success in seen_successes:
                    continue
                seen_successes.add(success)
                self.recent_success[call.model][call.account] = call.observed_at
                if not cycle.failures or at < cycle.until or (
                    call.request and call.request == cycle.previous_attempt
                ):
                    continue
                cycle.successes += 1
                cycle.first_return_seen = True
                if cycle.successes == 2:
                    decisions.append(self.decision(call, "reset_base", cycle.base_minutes, cycle))
                    self.cycles.pop(key)
                else:
                    decisions.append(self.decision(call, "first_success", None, cycle))
                continue
            if call.outcome != "overload":
                if cycle.failures and at >= cycle.until:
                    cycle.successes = 0
                    if not cycle.first_return_seen:
                        cycle.first_return_seen = True
                        decisions.append(self.decision(call, "other_error", None, cycle))
                continue
            duplicate = (key, call.request or call.id)
            if duplicate in seen_failures:
                continue
            seen_failures.add(duplicate)
            self.recent_overload[call.model].append((at, call.account))
            actual = self.find_window(call)
            account = self.accounts.get(call.account, {})
            rules = configured_rules(account)
            strategy = self.strategy_for(call)
            native_key = actual[0] if actual else call.model
            if cycle.native_key and cycle.native_key != native_key:
                cycle = self.cycles[key] = Cycle()
            cycle.native_key = native_key
            if len(rules) == 1:
                cycle.base_minutes = int_value(rules[0]["duration_minutes"])
            if not actual:
                if len(rules) != 1 or (call.messages and not any(
                    k.strip().lower() in message for k in rules[0]["keywords"] for message in call.messages
                )):
                    cycle.first_return_seen = True
                    cycle.successes = 0
                    continue
                actual_end = at + cycle.base_minutes * 60
                basis = "estimated_from_rule"
            else:
                actual_end = actual[2]
                basis = "observed_native_state"
            self.unavailable[key].append((at, actual_end))
            if cycle.failures and at < cycle.until:
                cycle.until = max(cycle.until, actual_end)
                if actual and actual_end == cycle.until:
                    cycle.confirmed_until = actual_end
                decisions.append(self.decision(call, "during_native_cooldown", None, cycle, basis=basis))
                continue
            mismatch = strategy and (len(rules) != 1 or cycle.base_minutes * 60 != strategy["cooldowns"][0])
            if strategy and self.strategies is not None:
                try:
                    before, after, _ = first_rule_plan(account, strategy)
                    mismatch = before != after
                except ValueError:
                    mismatch = True
            if mismatch:
                strategy = None
            strategy_id = strategy["id"] if strategy else None
            seconds = max(60, int_value(strategy.get("followup_minutes"), 30) * 60) if strategy else FOLLOWUP_SECONDS
            same_strategy = strategy_id is not None and strategy_id == cycle.strategy_id
            consecutive = (
                same_strategy and cycle.failures and not cycle.first_return_seen and at <= cycle.until + seconds
            )
            retains_tier = (same_strategy and cycle.successes == 1
                            and cycle.confirmed_minutes > cycle.base_minutes and at <= cycle.until + seconds)
            previous_confirmed = cycle.confirmed_until == cycle.until
            cycle.confirmed_until = actual_end if actual else None
            cycle.failures = cycle.failures + 1 if consecutive else 1
            cycle.successes, cycle.until, cycle.previous_attempt = 0, actual_end, call.request
            cycle.first_return_seen = False
            cycle.strategy_id = strategy_id
            cycle.confirmed_minutes = round((actual[2] - actual[1]) / 60) if actual else 0
            spare, burst = self.capacity(at, call.model, call.account)
            minutes = cycle.confirmed_minutes or cycle.base_minutes
            event = "native_rule_mismatch" if mismatch else "native_cooldown"
            if strategy and (cycle.failures >= 2 or retains_tier):
                minutes = strategy["cooldowns"][1] // 60
                event = f"recommend_{minutes}"
                minimum = max(self.minimum_spare, int_value(strategy.get("minimum_spare")))
                if spare < minimum or (burst >= 3 and spare < minimum + 1):
                    event = "hold_for_capacity"
            decision = self.decision(call, event, minutes, cycle, spare, burst, basis)
            if strategy:
                decision["strategy_name"] = strategy.get("name", "模型级 503 静置")
                decision["minimum_spare"] = max(self.minimum_spare, int_value(strategy.get("minimum_spare")))
            if actual:
                decision.update(cooldown_key=actual[0], triggered_at_unix=int(actual[1]),
                                can_extend=bool(strategy and previous_confirmed
                                                and actual[2] - actual[1] == strategy["cooldowns"][0]))
                if event.startswith("recommend_") and not previous_confirmed:
                    decision["application"] = "previous_window_unconfirmed"
            decisions.append(decision)
        return decisions

    @staticmethod
    def decision(call, event, minutes, cycle, spare=None, burst=None, basis=None) -> dict:
        return {
            "id": call.id, "event": event, "account_id": call.account, "model": call.model,
            "timestamp": call.observed_at, "native_until": cycle.until,
            "native_until_basis": basis, "consecutive_overloads": cycle.failures,
            "suggested_minutes": minutes, "spare_accounts_estimate": spare,
            "overloaded_accounts_2m": burst, "applied": False,
        }


class Observer:
    """Consumes cached usage and upstream indexes. Only event detail needs an API read."""

    def __init__(self, group_id: int, min_spare: int, enforce: bool = False):
        self.group_id = group_id
        self.min_spare = min_spare
        self.enforce = enforce
        self.started = time.time()
        self.lock = threading.Lock()
        self.details: dict[int, tuple[float, list[Call]]] = {}
        self.keywords = set(MARKERS)
        self.native: set[tuple] = set()
        self.value = {"state": "waiting", "pending_details": 0}
        self.calls: list[Call] = []
        self.decisions: list[dict] = []
        self.confirmed_decisions: list[dict] = []
        self.names: dict[int, str] = {}
        self.rule_summary = []
        self.receipts: dict[tuple, dict] = {}
        self.failed_writes: dict[tuple, str] = {}
        self.writing = False

    def refresh(self, upstream, usage, accounts, through, read_detail, extend=None, *,
                strategies=None, enabled_since=None, capability=None, writable_accounts=None):
        lower = through - LOOKBACK_SECONDS
        accounts = {int(i): value for i, value in accounts.items()}
        keywords = set(MARKERS)
        for strategy in strategies or []:
            keywords.update(k.lower() for k in strategy["keywords"])
        for account in accounts.values():
            for rule in configured_rules(account):
                keywords.update(k.strip().lower() for k in rule["keywords"])
        if keywords != self.keywords:
            self.details.clear()
            self.keywords = keywords
        self.details = {i: item for i, item in self.details.items() if item[0] >= lower}
        self.native = {x for x in self.native if x[3] >= lower}
        self.native.update(x for x in native_windows(accounts) if x[3] >= lower)
        self.receipts = {key: receipt for key, receipt in self.receipts.items() if receipt["until_unix"] >= lower}
        self.failed_writes = {key: error for key, error in self.failed_writes.items() if key[2] >= lower}
        candidates = [
            (str(r["id"]), r) for r in upstream
            if int_value(r.get("group_id")) == self.group_id and r.get("ts") is not None
            and lower <= r["ts"] <= through and int_value(r.get("id")) > 0
        ]
        missing = [(int(id), r) for id, r in candidates if int(id) not in self.details]
        missing.sort(key=lambda pair: pair[1]["ts"], reverse=extend is not None)
        detail_error = ""
        for id, row in missing[:DETAILS_PER_POLL]:
            try:
                value = read_detail(id)
                if not isinstance(value, dict) or not value:
                    raise ValueError("上游错误详情为空")
                self.details[id] = (row["ts"], upstream_calls(row, value, keywords))
            except Exception as exc:
                detail_error = type(exc).__name__
                break
        pending = sum(id not in self.details for id, _ in missing)
        calls = [
            x for row in usage if int_value(row.get("group_id")) == self.group_id
            and (x := usage_call(row)) and lower <= x.observed_at <= through
        ]
        for id, _ in candidates:
            calls.extend(x for x in self.details.get(int(id), (None, []))[1] if lower <= x.observed_at <= through)
        labels = {i: str(a.get("name") or i)[:140] for i, a in accounts.items()}
        replay = Replay(accounts, list(self.native), self.min_spare, strategies)
        decisions = replay.run(calls) if not pending else []
        if writable_accounts is not None:
            for item in decisions:
                if item.get("can_extend") and str(item["account_id"]) not in writable_accounts:
                    item.update(can_extend=False, application="shared_account")
        self.apply_decisions(decisions, extend if self.enforce else None, time.time(), enabled_since, replay)
        with self.lock:
            self.writing = bool(self.enforce and extend and not pending)
            self.calls = sorted(calls, key=lambda x: (x.observed_at, x.id), reverse=True)
            self.decisions = sorted(decisions, key=lambda x: (x["timestamp"], x["id"]), reverse=True)
            if not pending:
                self.confirmed_decisions = [item for item in self.decisions if item.get("cooldown_key")]
            self.names = labels
            self.rule_summary = [
                {"id": i, "name": labels[i],
                 "minutes": [int_value(rule["duration_minutes"]) for rule in configured_rules(account)]}
                for i, account in accounts.items()
            ]
            self.value = {
                "state": "partial" if detail_error else "loading" if pending else "ready",
                "pending_details": pending,
                "detail_error": detail_error or None,
                "unconfirmed_writes": len(self.failed_writes),
                "through": stamp(through), "write_capability": capability,
            }

    def apply_decisions(self, decisions, extend, now, enabled_since=None, replay=None):
        for item in decisions:
            if "cooldown_key" not in item:
                continue
            key = (item["account_id"], item["cooldown_key"], item["triggered_at_unix"])
            receipt = self.receipts.get(key)
            if receipt:
                item.update(applied=True, applied_until=receipt["until_unix"], application="confirmed",
                            cooldown_level=2, cooldown_levels=2)
                continue
            if key in self.failed_writes:
                item["application"] = self.failed_writes[key]
                continue
            if not extend:
                continue
            minutes = item.get("suggested_minutes")
            if minutes not in SUPPORTED_SECOND_MINUTES or item["event"] != f"recommend_{minutes}":
                continue
            if not item.get("can_extend"):
                item.setdefault("application", "native_rule_mismatch")
                continue
            if replay is not None:
                now = time.time()
            if (min(key[2], item["timestamp"]) < max(self.started, enabled_since or 0)
                    or item["native_until"] <= now):
                item["application"] = "outside_active_window"
                continue
            if replay is not None:
                spare, burst = replay.capacity(now, item["model"], key[0])
                if spare < item["minimum_spare"] + int(burst >= 3):
                    item["application"] = "capacity_changed"
                    item["spare_accounts_estimate"] = spare
                    continue
            request = {"group_id": self.group_id, "model": key[1], "triggered_at_unix": key[2], "minutes": minutes}
            try:
                result = extend(key[0], request)
            except Exception as exc:
                # A timeout can follow a committed write. Never resubmit this window blindly.
                item["application"] = self.failed_writes[key] = type(exc).__name__
                continue
            target = key[2] + minutes * 60
            until = result.get("until_unix") if isinstance(result, dict) else None
            if (not isinstance(result, dict) or result.get("account_id") != key[0]
                    or result.get("model") != key[1] or result.get("triggered_at_unix") != key[2]
                    or type(until) is not int or until != target):
                item["application"] = self.failed_writes[key] = "unconfirmed_receipt"
                continue
            self.receipts[key] = result
            self.native.add((*key, until))
            item.update(applied=True, applied_until=until, application="confirmed",
                        cooldown_level=2, cooldown_levels=2)

    def set_waiting(self, reason):
        with self.lock:
            self.value = self.value | {"state": "waiting", "source_error": reason}
            self.decisions = []
            self.writing = False

    def rotation_events(self, limit: int) -> list[dict]:
        with self.lock:
            decisions, names = self.confirmed_decisions[:limit], self.names
        events = []
        for decision in decisions:
            triggered = decision["triggered_at_unix"]
            confirmed = decision["applied"]
            until = decision["applied_until"] if confirmed else decision["native_until"]
            events.append({
                "at": stamp(triggered), "error_at": stamp(decision["timestamp"]),
                "action": "model_extended" if confirmed and decision.get("cooldown_level", 2) > 1 else "model_cooled",
                "account_id": decision["account_id"],
                "account_name": names.get(decision["account_id"]),
                "group_id": self.group_id, "cooldown_model": decision["cooldown_key"],
                "strategy_name": decision.get("strategy_name", "模型级 503 静置"),
                "error_count": decision["consecutive_overloads"],
                "cooldown_level": decision.get("cooldown_level", 1), "cooldown_levels": 2,
                "duration_seconds": int(until - triggered), "restore_at": stamp(until),
                "reason": "上游 503 过载", "actor": "监控工具" if confirmed else "Sub2API",
            })
        return events

    def snapshot(self, query):
        def value(k):
            return query.get(k, [""])[0].strip()[:160].casefold()
        account, model, outcome = value("account"), value("model"), value("outcome")
        limit = min(1000, max(1, int_value(value("limit"), 100)))
        with self.lock:
            labels, summary = self.names, dict(self.value)
            calls, decisions = self.calls, self.decisions
            enforcing = self.writing
        def matches(i, m):
            return (not account or account == str(i) or account in labels.get(i, "").casefold()) and (
                not model or model in m.casefold()
            )
        matching_calls = [x for x in calls if matches(x.account, x.model) and (not outcome or x.outcome == outcome)]
        matching_decisions = [x for x in decisions if matches(x["account_id"], x["model"])]
        return {
            "mode": "enforce" if enforcing else "shadow", "enforcement": enforcing,
            "group_id": self.group_id, **summary,
            "calls_total": len(matching_calls), "decisions_total": len(matching_decisions),
            "calls": [{
                "account_id": x.account, "account_name": labels.get(x.account, str(x.account)),
                "model": x.model, "requested_model": x.requested, "time": stamp(x.observed_at),
                "outcome": x.outcome, "status_code": x.status, "inbound_endpoint": x.endpoint,
                "first_token_ms": x.first_token_ms, "duration_ms": x.duration_ms,
            } for x in matching_calls[:limit]],
            "decisions": [
                {k: v for k, v in x.items() if k not in ("id", "timestamp")} | {
                    "account_name": labels.get(x["account_id"], str(x["account_id"])),
                    "time": stamp(x["timestamp"]), "native_until": stamp(x["native_until"]),
                    "applied_until": stamp(x.get("applied_until")),
                }
                for x in matching_decisions[:limit]
            ],
        }
