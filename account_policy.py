"""Opt-in TTFT/TPS scheduling and independent upstream 503 breaker. Persist aggregate signals only."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timezone
import math
import secrets

import account_monitor

HOUR = 3600
DAY = 24 * HOUR
POLICY = "ttft_503"
# Never reuse v0.1.22's status-only deferred removals as proof of overload.
BREAKER_HIT = "503_exact_overload"
TPS_REST = "tps_slow_10m"
BREAKER_RESTS = (BREAKER_HIT, "upstream503")
RETURNABLE_RESTS = (*BREAKER_RESTS, TPS_REST)
TPS_WINDOW = 10
TPS_MIN_RATE = 15
TPS_REST_SECONDS = 10 * 60
POLL = 10
OVERLAP = 60
LAG = 0
THROTTLED = "主站限流，本次未执行，稍后重试"
ERRORS = "/api/v1/admin/ops/upstream-errors"


class IncompleteSample(ValueError):
    def __init__(self, truncated, events, missing_count=0):
        super().__init__("上游尝试详情已截断或缺失")
        self.truncated = dict(truncated)
        self.confirmed_hits = sum(map(len, events.values()))
        self.missing_count = missing_count


def stamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing timezone")
    return dt.timestamp()


def positive(n):
    return type(n) is int and n > 0


def pages(read, path, params):
    """Read a closed error range, rejecting incomplete pages."""
    seen = set()
    for page in range(1, 101):
        data = read(path, dict(params, page=page))
        items, count, total = data["items"], data["pages"], data["total"]
        if (not isinstance(items, list) or len(items) > params.get("page_size", 500)
                or type(count) is not int or count < 0
                or type(total) is not int or total < 0 or (not items and total)):
            raise ValueError("invalid policy page")
        for item in items:
            i = item["id"]
            if not positive(i) or i in seen or len(seen) >= total:
                raise ValueError("unstable policy page")
            seen.add(i)
            at = stamp(item["created_at"])
            yield item, at
        if page >= count:
            if len(seen) != total:
                raise ValueError("incomplete policy page")
            return
    raise ValueError("policy pagination limit")


def collect(read, start, end, pilot, groups):
    """Require both status and the complete overload message on one attributable upstream attempt."""
    result = defaultdict(list)
    truncated = {}
    lo, hi = [datetime.fromtimestamp(s, timezone.utc) for s in (start, end)]
    params = dict(start_time=lo.isoformat(), end_time=hi.isoformat(), view="all", page_size=500)
    for row, logged in pages(read, ERRORS, params):
        if not start <= logged < end or not positive(row.get("group_id")) or row["group_id"] not in groups:
            continue
        detail = read(f'{ERRORS}/{row["id"]}')
        if (not positive(detail.get("id")) or detail["id"] != row["id"]
                or not positive(detail.get("group_id")) or detail["group_id"] != row["group_id"]
                or stamp(detail["created_at"]) != logged):
            raise ValueError("upstream detail mismatch")
        hits = {}
        try:
            attempts = account_monitor._failed_attempts(detail, 0, float("inf"), for_breaker=True)
        except account_monitor.TruncatedAttempts:
            truncated[str(row["id"])] = logged
            continue
        for (account, at, status, _), matched in attempts:
            aid = int(account)
            if (status == 503 and matched and aid in pilot
                    and logged >= pilot[aid] - OVERLAP and at < end):
                hits[aid] = max(at, hits.get(aid, at))
        for aid, at in hits.items():
            result[aid].append((at, "e"+str(row["id"]), BREAKER_HIT))
    if truncated:
        # A missing attempt may have failed over through any account in this group.
        # Preserve verified positive evidence for diagnostics, but certify no clean accounts.
        raise IncompleteSample(truncated, result)
    return result


def fresh(at):
    return dict(since=at, cursor=at, changed=at, seen={}, policy=POLICY)


def assess(rows, nodes, group, end):
    """One bounded view of the whole group's last hour. Persist counts only."""
    windows = defaultdict(list)
    peers = defaultdict(Counter)
    tps = defaultdict(list)
    seen = set()
    for row in rows:  # Store._merge_records returns newest first.
        at = row.get("ts")
        if type(at) not in (int, float) or not math.isfinite(at) or at >= end:
            continue
        if at < end - HOUR:
            break
        aid = row.get("account_id")
        if (not positive(aid) or not positive(row.get("group_id")) or row["group_id"] != group
                or row.get("status") != "success"):
            continue
        request = row.get("request_id")
        if not isinstance(request, str) or not request.strip():
            if not positive(row.get("id")):
                continue
            request = row["id"]
        if (aid, request) in seen:
            continue
        seen.add((aid, request))
        node = nodes.get(aid)
        eligible = node is not None and at >= node["since"]
        duration, tokens = row.get("duration_ms"), row.get("output_tokens")
        if not positive(duration):
            continue
        if eligible and positive(tokens) and tokens >= 128 and len(tps[aid]) < TPS_WINDOW:
            tps[aid].append((at, tokens * 1000 < TPS_MIN_RATE * duration))
        ttft = row.get("first_token_ms")
        if row.get("stream") is not True or not positive(ttft) or ttft > duration:
            continue
        model = row.get("requested_model") or row.get("model")
        bucket = (model, row.get("service_tier") or "default", row.get("reasoning_effort") or "-")
        if any(not isinstance(value, str) or not value.strip() or len(value) > 180 for value in bucket):
            continue
        slow = ttft > 5000
        peers[bucket][aid, slow] += 1
        if eligible and at >= node.get("ttft_since", 0) and len(windows[aid, bucket]) < 10:
            windows[aid, bucket].append((at, slow))

    signals = {}
    for aid, node in nodes.items():
        speeds = tps[aid]
        # The warning is rolling. An action requires a completely new batch, including after a restart.
        low = sum(slow for _, slow in speeds)
        fresh_count = sum(at > node["changed"] and at >= node.get("tps_since", 0) for at, _ in speeds)
        signals[aid] = dict(at=end, tps_count=len(speeds), low_tps=low, tps_new=fresh_count,
                            warning=len(speeds) == TPS_WINDOW and low >= 3,
                            full=0, worst=0, behind=0, severe=0, healthy=0)
    for (aid, bucket), samples in windows.items():
        if len(samples) != 10:
            continue
        score = signals[aid]
        slow = sum(flag for _, flag in samples)
        score["full"] += 1
        score["worst"] = max(score["worst"], slow)
        # Changes need genuinely new traffic in each affected cohort, never idle time.
        if sum(at > nodes[aid]["changed"] for at, _ in samples) < 5:
            continue
        others = peers[bucket]
        counts = [(other, bad, n) for (other, bad), n in others.items() if other != aid]
        total = sum(n for _, _, n in counts)
        if total < 30 or len({other for other, _, _ in counts}) < 3:
            continue
        # Exact comparison to a 15 percentage point excess over the other accounts.
        behind = (10 * slow - 15) * total >= 100 * sum(n for _, bad, n in counts if bad)
        if behind and slow >= 5:
            score["behind"] += 1
            score["severe"] += int(slow >= 7)
        elif not behind and slow <= 2:
            score["healthy"] += 1
    return signals


def priority_step(priority, score):
    # The write is account-wide. A single bad model must not demote all its traffic.
    if priority == 1 and score["behind"] >= 2:
        return 2, "至少两类请求首字超 5 秒达 5/10，落后同类至少 15 个百分点"
    if priority == 2 and score["severe"] >= 2:
        return 3, "至少两类请求首字超 5 秒达 7/10，落后同类至少 15 个百分点"
    if priority > 1 and score["healthy"] and score["healthy"] == score["full"]:
        return priority - 1, "各满窗首字慢请求至多 2/10，新增样本充足，恢复一档"
    return priority, ""


def pending_overload(node):
    return node.get("deferred", {}).get("kind") == BREAKER_HIT


def tps_batch(score):
    return score.get("tps_new") == TPS_WINDOW


def slow_backup(node, score, stamp):
    # Breaker polls run more often than usage assessments. A quiet poll isn't a recovery.
    if score and tps_batch(score):
        return score["warning"]
    return "tps_slow_at" in node and node["tps_slow_at"] > stamp - HOUR


def may_adjust(score, *, adjust=True, tps=False):
    if not score:
        return False
    if adjust and score["behind"] >= 2:
        return True
    if tps:
        return tps_batch(score) and (score["warning"] or score["low_tps"] <= 1)
    return adjust and score["full"] and score["full"] == score["healthy"]


def _plan_poll(previous, events, end):
    """Resolve the breaker before checking whether the target can serve traffic."""
    node = deepcopy(previous)
    node["cursor"] = end
    node["seen"] = {k: v for k, v in node["seen"].items() if v >= end - OVERLAP}
    hit = node["deferred"]["at"] if pending_overload(node) else None
    node.pop("deferred", None)
    since = max(node["since"], node.get("breaker_since", 0))
    for at, ref, kind in events:
        if kind != BREAKER_HIT or ref in node["seen"] or not since <= at < end:
            continue
        node["seen"][ref] = end
        hit = at if hit is None else max(at, hit)
    if hit is not None:
        node["rest"] = dict(kind=BREAKER_HIT, seconds=72*HOUR, at=hit)
        node.pop("score", None)
    return node


def advance(previous, priority, events, end, score=None, *, adjust=True, tps=False):
    if "rest" in previous or end <= previous["cursor"]:
        return deepcopy(previous), priority, ""
    return _finish_poll(_plan_poll(previous, events, end), priority, score, adjust=adjust, tps=tps)


def _finish_poll(node, priority, score, *, adjust, tps):
    if "rest" in node:
        return node, priority, "上游 503 与指定过载文案同时命中，移组静置 72 小时"
    if score is None:
        return node, priority, ""
    node["score"] = score
    target, reason = priority_step(priority, score) if adjust else (priority, "")
    rule = "ttft"
    if tps:
        # TTFT alone cannot promote a slow account. Either signal can demote it by one.
        if target < priority:
            target, reason = priority, ""
        if tps_batch(score) and score["at"] > node.get("tps_since", 0):
            node["tps_since"] = score["at"]  # Exclusive end. Consume even neutral and best-rank batches.
            node.pop("tps_slow_at", None)
            evidence = f'TPS 低于 {TPS_MIN_RATE} tok/s 的新请求 {score["low_tps"]}/{TPS_WINDOW}'
            if score["warning"]:
                node["tps_slow_at"] = score["at"]
                if priority == 4:
                    node["rest"] = dict(kind=TPS_REST, seconds=TPS_REST_SECONDS, at=score["at"])
                    return node, priority, evidence + "，4 档持续低速，移组静置 10 分钟"
                target, reason, rule = priority + 1, evidence + "，降低一档", "tps"
            elif (score["low_tps"] <= 1 and priority > 1 and target == priority
                  and (not adjust or score["worst"] <= 2)):
                target, reason, rule = priority - 1, evidence + "，恢复一档", "tps"
    if target != priority:
        node["priority_rule"] = rule
    return node, target, reason


def active(state):
    return any("rest" in v or "intent" in v for v in state.get("event_policy", {}).values())


def stage(state, aid, node, reason=""):
    state.setdefault("event_policy", {})[str(aid)] = node
    summary = state["accounts"].setdefault(str(aid), {})
    if not reason and summary.get("waiting_503") and "deferred" not in node:
        summary.pop("reason", None)
    if reason:
        summary.update(reason=reason, pending="intent" in node)
        for key in ("decision", "sample", "previous", "target"):
            summary.pop(key, None)
    for key in ("slow_count", "watch_until", "score"):
        summary.pop(key, None)
    summary["rest_until"] = node.get("rest", {}).get("until")
    if node.get("score"):
        summary["score"] = node["score"]
    summary["waiting_503"] = pending_overload(node)


def checkpoint(tuner, state, aid, node, reason="", event=None):
    stage(state, aid, node, reason)
    tuner.save(state, event=event)


def resumed_sampling(node, now):
    saved = fresh(now)
    # Returning an old rest is not consent to start a new scheduling policy.
    if node.get("policy") != POLICY:
        saved["policy"] = "legacy"
    return saved


def schedule_only_rest(state, aid, node):
    """A scheduling hold stops traffic and tuning, but need not strand a confirmed 503 rest."""
    return (aid in state["holds"] and aid in state.get("schedule_holds", ())
            and node.get("rest", {}).get("kind") in BREAKER_RESTS
            and ("intent" not in node or node["intent"]["action"] == "return"))


def record_external_return(tuner, state, backend, aid, node, groups, actor, *, observed=None):
    rest = node["rest"]
    if rest.get("kind") not in RETURNABLE_RESTS or not rest.get("groups") or not set(rest["groups"]) <= groups:
        return False
    intent = node.get("intent")
    if observed is None and not intent:
        observed = backend.inspect(aid, groups, breaker_return=rest["kind"] in BREAKER_RESTS)
    if not observed or observed["groups"] != rest["groups"]:
        return False
    now = backend.now()
    params = {key: observed[key] for key in ("priority", "concurrency")}
    record = dict(kind="policy", action="return", external=True, at=now, verified_at=now,
                  account_id=str(aid), original_group=rest["groups"][0], rest_kind=rest["kind"],
                  scheduled_return=rest["until"], reason="主站已回原分组，Monitor 回读确认",
                  previous=params, target=params)
    if intent:
        # Keep the original intent, parameters and actor in the same journal entry.
        ref = intent["id"]
        record = dict(intent["event"], external=True, verified_at=now, reviewer=actor, reviewed_at=now,
                      operation_id=ref, parameter_conflict=True, actual=params,
                      reason="人工确认已回原组，保留主站实际参数，账号暂挂")
        record.setdefault("scheduled_return", rest["until"])
        record.setdefault("original_group", rest["groups"][0])
        tuner.mark_hold(state, aid)
    else:
        ref = secrets.token_hex(16)
        if actor:
            record["actor"] = actor
    if observed.get("schedulable") is False:
        record["kept_disabled"] = True
    if rest.get("started_at"):
        record["rest_started_at"] = rest["started_at"]
    state["accounts"].setdefault(str(aid), {}).update(current=params, verified_at=now)
    checkpoint(tuner, state, aid, resumed_sampling(node, now), record["reason"], (ref, record))
    return True


def settle(tuner, state, aid, node, now):
    intent = node["intent"]
    record = intent["event"]
    saved = intent["next"]
    # An operator may have toggled a policy while this receipt was outstanding.
    if saved is not None:
        if node.get("tps_since", 0) > saved.get("tps_since", 0):
            saved.pop("tps_slow_at", None)
        for field in ("ttft_since", "breaker_since", "tps_since"):
            if field in node:
                saved[field] = max(node[field], saved.get(field, 0))
    if intent["action"] == "return":
        if intent["expected"].get("schedulable") is False:
            record["kept_disabled"] = True
        # Keep both confirmed timestamps even when the removal rolls out of the journal.
        if node["rest"].get("started_at"):
            record["rest_started_at"] = node["rest"]["started_at"]
        saved = resumed_sampling(node, now)
        if node["rest"]["kind"] == "verify":
            pilot = state["pilot"]
            pilot["checking"] = False
            # A human changing parameters during the probe invalidates the test.
            if intent["expected"] == pilot["original"]:
                pilot["verified_at"] = now
                record["reason"] = "移组核验通过，已恢复原组和原参数，等待单独开启"
            else:
                record["reason"] = "原组已恢复，参数发生变化，请重新核验"
            state["control_version"] += 1
    elif "rest" in saved:
        saved["rest"]["until"] = now + saved["rest"]["seconds"]
        saved["rest"]["started_at"] = now
        saved["rest"]["ref"] = intent["id"]
    if intent["action"] == "adjust":
        saved["changed"] = now
        if record.get("manual"):
            # Restart performance sampling without losing unprocessed 503 events.
            saved.update(ttft_since=now, tps_since=now)
            saved.pop("score", None)
            saved.pop("tps_slow_at", None)
    record["verified_at"] = now
    if "rest" in saved:
        record["rest_until"] = saved["rest"]["until"]
    state["accounts"][str(aid)].update(current=record["target"], verified_at=now, changed_at=now)
    checkpoint(tuner, state, aid, saved, record["reason"], (intent["id"], record))


def process(tuner, state, backend, aid, events, end, groups, *, verify=False, score=None, restore_actor=None):
    """Must hold tuning and rotation write locks. Persist intent before any mutation."""
    key = str(aid)
    node = state["event_policy"][key]
    now = backend.now()
    resting = node.get("rest")
    if restore_actor is not None and (not restore_actor or verify or "intent" in node or not resting
                                      or resting.get("kind") not in RETURNABLE_RESTS):
        return "无可手动恢复的已确认静置记录"
    held = aid in state["holds"]
    if held and (restore_actor is not None or not schedule_only_rest(state, aid, node)):
        return "人工暂挂"
    if "intent" in node:
        intent = node["intent"]
        if not set(intent["before"]["groups"] or intent["expected"]["groups"]) <= groups:
            return "原分组不在试点内，待核对"
        if backend.matches(aid, intent["expected"]):
            settle(tuner, state, aid, node, backend.now())
            return ""
        return "写入结果待核对，未重发"
    if resting and restore_actor is None and now < resting["until"]:
        return ""
    breaker_return = bool(resting and resting["kind"] in BREAKER_RESTS)
    if breaker_return and (resting["groups"] != [state["pilot"]["group"]]
                           or not positive(resting["groups"][0])):
        return "503 原分组与当前授权不符，保留静置"
    if not verify and not resting and end <= node["cursor"]:
        return ""
    rules = state.get("rules", {})
    adjust = rules.get("ttft", True)
    tps = rules.get("tps") is True
    if not rules.get("breaker", True) and not resting and not verify:
        events = ()
        node = {k: v for k, v in node.items() if k != "deferred"}
    actionable = may_adjust(score, adjust=adjust, tps=tps)
    if not resting and not verify and not events and not pending_overload(node) and not actionable:
        # A clean breaker poll or a warning needs no account-detail reads.
        planned, _, _ = advance(node, 1, (), end, score, adjust=adjust, tps=tps)
        checkpoint(tuner, state, aid, planned, "")
        return ""
    planned = _plan_poll(node, events, end) if not resting and not verify else None
    models = None
    breaker_removal = False
    if not resting and not verify:
        breaker_removal = planned is not None and planned.get("rest", {}).get("kind") == BREAKER_HIT
        before = backend.inspect(aid, groups, automatic=True, breaker_removal=breaker_removal)
        if before:
            models = before.pop("models")
    else:
        before = backend.inspect(aid, groups, resting, breaker_return=breaker_return)
    if before is None:
        if resting and record_external_return(tuner, state, backend, aid, node, groups, restore_actor):
            return ""
        return backend.return_block or "授权、分组或调度状态变化"
    if held and before.get("schedulable") is not False:
        return "调度暂挂与接单状态不一致，请核对"
    priority = before["priority"]
    action = "adjust"
    if verify:
        if resting or before != state["pilot"]["original"] or len(before["groups"]) != 1:
            return "核验前账号发生变化，未移组"
        planned = deepcopy(node)
        planned["rest"] = dict(kind="verify", seconds=0, at=now, groups=before["groups"])
        action, reason, target = "remove", "核验移组，立即自动恢复", []
    elif resting:
        action, reason = "return", "手动恢复原分组" if restore_actor else "到期恢复原分组"
        target = resting["groups"]
        planned = None
    else:
        planned, priority, reason = _finish_poll(planned, priority, score, adjust=adjust, tps=tps)
        target = before["groups"]
        if "rest" in planned:
            action = "remove"
            planned["rest"]["groups"] = target
            target = []
        if priority == before["priority"] and action == "adjust":
            checkpoint(tuner, state, aid, planned, reason)
            return ""
    rule = planned.pop("priority_rule") if action == "adjust" else None
    after = dict(before, priority=priority, groups=target)
    uncertain = any(item.get("intent", {}).get("action") == "remove"
                    for item in state["event_policy"].values())
    allowed = not (action == "remove" and uncertain) and backend.allowed(
        aid, before, after, models=models, breaker_removal=breaker_removal)
    if action == "remove" and not allowed:
        reason = "移组回执待核对" if uncertain else "备用容量不足或状态已变化"
        if planned["rest"]["kind"] == TPS_REST:
            # A stale slowdown must never become an unconditional queued removal.
            planned.pop("rest")
            checkpoint(tuner, state, aid, planned, "TPS 低速未移组，等待新样本 · " + reason)
        elif not verify:
            planned["deferred"] = planned.pop("rest")
            checkpoint(tuner, state, aid, planned, "503 移组等待复核 · " + reason)
        return reason
    if not allowed:
        if rule == "tps":
            checkpoint(tuner, state, aid, planned, "TPS 未调档，等待新样本 · 备用容量不足或状态已变化")
        if breaker_return:
            return backend.return_block or "回组权限或账号状态已变化，请核对"
        return "备用容量不足或状态已变化"
    def params(x):
        return dict(priority=x["priority"], concurrency=x["concurrency"])

    record = dict(kind="policy", action=action, at=backend.now(), account_id=key, reason=reason,
                  previous=params(before), target=params(after))
    if rule:
        record["rule"] = rule
    if action in ("remove", "return"):
        rest = resting if action == "return" else planned["rest"]
        record.update(rest_kind=rest["kind"], original_group=rest["groups"][0])
        if action == "return":
            record["scheduled_return"] = rest["until"]
            if restore_actor:
                record.update(manual=True, actor=restore_actor)
    if rule == "tps" or (action == "remove" and record["rest_kind"] == TPS_REST):
        record.update(sample_at=score["at"], low_tps=score["low_tps"])
    if state.get("pilot", {}).get("checking"):
        record["actor"] = state["pilot"]["operator"]
    return dispatch(tuner, state, backend, aid, node, before, after, planned, record)


def dispatch(tuner, state, backend, aid, node, before, after, planned, record):
    """Both operator and automatic writes require durable intent and exact readback."""
    ref = secrets.token_hex(16)
    intent = dict(id=ref, action=record["action"], expected=after, before=before, next=planned, event=record)
    pending = dict(node, intent=intent)
    checkpoint(tuner, state, aid, pending, record["reason"]+"，结果待核对", (ref, record))
    try:
        backend.apply(aid, before, after)
    except RuntimeError as exc:
        # Sub2API applies its rate limit before the handler runs, so 429 proves nothing was written.
        # The unchanged node keeps its cursor, rest or deferred signal and is evaluated again next poll.
        if getattr(exc, "status", None) != 429 or state.get("pilot", {}).get("checking"):
            raise
        stage(state, aid, node, THROTTLED)
        tuner.save(state, discard=ref)
        return THROTTLED
    if backend.matches(aid, after):
        settle(tuner, state, aid, pending, backend.now())
        return ""
    return "写入结果待核对，未重发"


def tickets(state, pilot):
    for key, node in state.get("event_policy", {}).items():
        intent = node.get("intent")
        if intent and int(key) in pilot:
            event = intent["event"]
            row = dict(account_id=int(key), operation_id=intent["id"], before=event["previous"],
                       after=event["target"], action=intent["action"], phase="policy")
            rest = node.get("rest", {})
            if intent["action"] == "return" and rest.get("kind") in RETURNABLE_RESTS and len(rest.get("groups", ())) == 1:
                row["return_group"] = rest["groups"][0]
            yield row


def ticket(state, pilot):
    return next(tickets(state, pilot), None)


def reconcile(tuner, backend, aid, ref, actor, *, observed_parameters=None, conflict=None):
    """Close a verified result with fresh observations. Never resend it here."""
    state = tuner.read()
    node = state.get("event_policy", {}).get(str(aid), {})
    intent = node.get("intent")
    if not actor or not intent or intent["id"] != ref or not backend.can_review(state, aid):
        return False
    original = intent["before"]["groups"] or intent["expected"]["groups"]
    if original != [state["pilot"]["group"]] or set(original) != backend.scope():
        return False
    rest = node.get("rest", {})
    return_conflict = (intent["action"] == "return" and rest.get("kind") in RETURNABLE_RESTS
                       and rest.get("groups") == original)
    if observed_parameters is not None and not return_conflict:
        return False
    observed = backend.inspect(aid, backend.scope(), review=True,
                               breaker_return=return_conflict and rest["kind"] in BREAKER_RESTS)
    if observed is None:
        return False
    if observed.get("schedulable") != intent["expected"].get("schedulable"):
        return False
    actual = {key: observed[key] for key in ("priority", "concurrency")}
    if return_conflict and observed["groups"] == original and observed != intent["expected"]:
        if observed_parameters == actual:
            return record_external_return(tuner, state, backend, aid, node, backend.scope(), actor, observed=observed)
        if conflict is not None:
            conflict.update(return_group=original[0], actual=actual)
        return False
    if observed_parameters is not None and (observed["groups"] != original or observed_parameters != actual):
        return False
    if observed == intent["expected"]:
        settle(tuner, state, aid, node, backend.now())
        return True
    if observed != intent["before"]:
        return False
    node.pop("intent")
    if state.get("pilot", {}).get("checking") and intent["action"] == "remove":
        state["pilot"]["checking"] = False
        state["control_version"] += 1
    tuner.mark_hold(state, aid)
    event = dict(intent["event"], reviewer=actor, reviewed_at=backend.now())
    checkpoint(tuner, state, aid, node, "人工核对未执行，账号暂挂", (ref, event))
    return True
