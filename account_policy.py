"""Opt-in 503 / output TPS policy. Only JSON-safe, non-customer data is checkpointed."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone
import secrets

import account_monitor

HOUR = 3600
DAY = 24 * HOUR
OVERLAP = 300
LAG = 60
USAGE = "/api/v1/admin/usage"
ERRORS = "/api/v1/admin/ops/upstream-errors"


def stamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing timezone")
    return dt.timestamp()


def positive(n):
    return type(n) is int and n > 0


def pages(read, path, params, start):
    """Read a closed error range or a descending usage prefix, rejecting incomplete pages."""
    seen = set()
    last = float("inf")
    for page in range(1, 101):
        data = read(path, dict(params, page=page))
        items, count, total = data["items"], data["pages"], data["total"]
        if (not isinstance(items, list) or type(count) is not int or count < 0
                or type(total) is not int or total < 0 or (not items and total)):
            raise ValueError("invalid policy page")
        for item in items:
            i = item["id"]
            if not positive(i) or i in seen or len(seen) >= total:
                raise ValueError("unstable policy page")
            seen.add(i)
            at = stamp(item["created_at"])
            if path == USAGE:
                if at > last:
                    raise ValueError("usage not descending")
                last = at
            yield item, at
        if page >= count:
            if len(seen) != total:
                raise ValueError("incomplete policy page")
            return
        if last < start:
            return
    raise ValueError("policy pagination limit")


def collect(read, start, end, pilot, groups):
    """Count distinct parent logs per account. Never treat a gateway 503 as proof."""
    def relevant(aid, at):
        # One stalled pilot may widen the shared query beyond another pilot's dedup buffer.
        return positive(aid) and aid in pilot and max(start, pilot[aid] - OVERLAP) <= at < end

    result = defaultdict(list)
    lo, hi = [datetime.fromtimestamp(s, timezone.utc) for s in (start, end)]
    params = dict(start_date=lo.date().isoformat(), end_date=hi.date().isoformat(), timezone="UTC",
                  sort_by="created_at", sort_order="desc", page_size=1000, exact_total="true")
    for row, at in pages(read, USAGE, params, start):
        aid = row.get("account_id")
        if not (relevant(aid, at) and positive(row.get("group_id")) and row["group_id"] in groups):
            continue
        tokens, duration = row.get("output_tokens"), row.get("duration_ms")
        if positive(tokens) and positive(duration):
            result[aid].append((at, "u"+str(row["id"]), "slow" if tokens*1000 < 20*duration else "ok"))
    params = dict(start_time=lo.isoformat(), end_time=hi.isoformat(), view="all", page_size=500)
    for row, logged in pages(read, ERRORS, params, start):
        if not start <= logged < end or not positive(row.get("group_id")) or row["group_id"] not in groups:
            continue
        detail = read(f'{ERRORS}/{row["id"]}')
        if detail.get("id") != row["id"] or detail.get("group_id") != row["group_id"]:
            raise ValueError("upstream detail mismatch")
        hits = {}
        for (account, at, _, _), overloaded in account_monitor._failed_attempts(detail, 0, float("inf")):
            aid = int(account)
            if overloaded and relevant(aid, logged):
                hits[aid] = min(at, hits.get(aid, at))
        for aid, at in hits.items():
            result[aid].append((at, "e"+str(row["id"]), "503"))
    return result


def fresh(at, *, strike=0, watch=0):
    return dict(since=at, cursor=at, hour=at, slow=[], seen={}, strike=strike, watch=watch)


def restored(node, now):
    # A short TPS rest does not discharge a 503 strike or renew its observation period.
    if node["rest"]["kind"] == "overload":
        return fresh(now, watch=now+DAY)
    return fresh(now, strike=node["strike"], watch=node["watch"])


def advance(previous, priority, events, end):
    """Simulate new observations in time order, consuming each low sample once."""
    node = deepcopy(previous)
    if "rest" in node or end <= node["cursor"]:
        return node, priority, ""
    reason = ""

    def recover(until):
        nonlocal priority, reason
        elapsed = int((until - node["hour"]) // HOUR)
        if elapsed > 0:
            if priority > 1:
                priority = max(1, priority-elapsed)
                reason = "整小时未满三次低速，提升优先级"
            node["hour"] += elapsed * HOUR

    def rest(kind, at):
        duration = 72*HOUR if kind == "overload" else HOUR
        node.update(rest=dict(kind=kind, seconds=duration, at=at), cursor=end, hour=end, slow=[])
        node["seen"] = {k: v for k, v in node["seen"].items() if v >= end-OVERLAP}
        reason = "503 再次过载，移组静置 72 小时" if kind == "overload" else "优先级 4 后仍低速，移组静置 1 小时"
        return node, 4, reason

    deferred = node.pop("deferred", None)
    accepted = []
    for at, ref, kind in sorted(events, key=lambda x: (x[0], x[2] != "503", x[1])):
        if at < node["since"] or at >= end or ref in node["seen"]:
            continue
        # Overlap absorbs delayed ingestion. The cursor never rolls back.
        node["seen"][ref] = end if kind == "503" else at
        accepted.append((at, kind))
    # A confirmed second overload always outranks a short rest in the same poll.
    for at, kind in accepted:
        if kind == "503":
            if at < node["watch"] or (node["strike"] - 2*DAY < at < node["strike"]):
                if at > end-DAY:
                    return rest("overload", at)
            node["strike"] = max(node["strike"], at + DAY)
    if deferred:
        age_limit = DAY if deferred["kind"] == "overload" else HOUR
        if deferred["at"] > end-age_limit:
            return rest(deferred["kind"], deferred["at"])
        reason = "容量保护等待已过期，继续观察"
    for at, kind in accepted:
        at = max(at, node["cursor"])
        recover(at)
        if kind == "503":
            priority, reason = 4, "首次 503 过载，优先级设为 4"
            node.update(hour=at, slow=[])
        elif kind == "slow":
            node["slow"] = [s for s in node["slow"] if s > at-HOUR] + [at]
            if priority == 4:
                if at > end-HOUR:
                    return rest("tps", at)
                continue
            if len(node["slow"]) >= 3:
                priority += 1
                reason = "一小时内三次低于 20 tok/s，降低优先级"
                node.update(hour=at, slow=[])
    recover(end)
    node["slow"] = [s for s in node["slow"] if s > end-HOUR]
    node["seen"] = {k: v for k, v in node["seen"].items() if v >= end-OVERLAP}
    node["cursor"] = end
    return node, priority, reason


def active(state):
    return any("rest" in v or "intent" in v for v in state.get("event_policy", {}).values())


def checkpoint(tuner, state, aid, node, reason="", event=None):
    state.setdefault("event_policy", {})[str(aid)] = node
    summary = state["accounts"].setdefault(str(aid), {})
    if reason:
        summary.update(reason=reason, pending="intent" in node)
        for key in ("decision", "sample", "previous", "target"):
            summary.pop(key, None)
    summary.update(rest_until=node.get("rest", {}).get("until"), slow_count=len(node["slow"]),
                   watch_until=max(node["strike"], node["watch"]))
    tuner.save(state, event=event)


def settle(tuner, state, aid, node, now):
    intent = node["intent"]
    record = intent["event"]
    saved = intent["next"]
    if intent["action"] == "return":
        saved = restored(node, now)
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
    record["verified_at"] = now
    if "rest" in saved:
        record["rest_until"] = saved["rest"]["until"]
    state["accounts"][str(aid)].update(current=record["target"], verified_at=now, changed_at=now)
    checkpoint(tuner, state, aid, saved, record["reason"], (intent["id"], record))


def process(tuner, state, backend, aid, events, end, groups, max_resting=1, *, verify=False):
    """Must hold tuning and rotation write locks. Persist intent before any mutation."""
    key = str(aid)
    node = state["event_policy"][key]
    now = backend.now()
    resting = node.get("rest")
    if aid in state["holds"]:
        return "人工暂挂"
    if "intent" in node:
        intent = node["intent"]
        if not set(intent["before"]["groups"] or intent["expected"]["groups"]) <= groups:
            return "原分组不在试点内，待核对"
        if backend.matches(aid, intent["expected"]):
            settle(tuner, state, aid, node, now)
            return ""
        return "写入结果待核对，未重发"
    if resting and now < resting["until"]:
        return ""
    if not verify and not resting and end <= node["cursor"]:
        return ""
    before = backend.inspect(aid, groups, resting)
    if before is None:
        return "授权、分组或调度状态变化"
    priority = before["priority"]
    action = "adjust"
    if verify:
        if resting or before != state["pilot"]["original"] or len(before["groups"]) != 1:
            return "核验前账号发生变化，未移组"
        planned = deepcopy(node)
        planned["rest"] = dict(kind="verify", seconds=0, at=now, groups=before["groups"])
        action, reason, target = "remove", "核验移组，立即自动恢复", []
    elif resting:
        action, reason = "return", "到期恢复原分组"
        target = resting["groups"]
        planned = None
    else:
        planned, priority, reason = advance(node, priority, events, end)
        target = before["groups"]
        if "rest" in planned:
            action = "remove"
            planned["rest"]["groups"] = target
            target = []
        if priority == before["priority"] and action == "adjust":
            checkpoint(tuner, state, aid, planned, reason)
            return ""
    after = dict(before, priority=priority, groups=target)
    reserved = sum("rest" in item or item.get("intent", {}).get("action") == "remove"
                   for item in state["event_policy"].values())
    if action == "remove" and reserved >= max_resting:
        if verify:
            return "有其他未结移组"
        # Preserve the trigger for bounded re-evaluation without replaying old pages.
        planned["deferred"] = planned.pop("rest")
        reason = "静置名额已满，保留分组并等待复核"
        if priority == before["priority"]:
            checkpoint(tuner, state, aid, planned, reason)
            return reason
        action, after = "adjust", dict(before, priority=priority)
    if not backend.allowed(aid, before, after):
        return "备用容量不足或状态已变化"
    ref = secrets.token_hex(16)

    def params(x):
        return dict(priority=x["priority"], concurrency=x["concurrency"])

    record = dict(kind="policy", action=action, at=backend.now(), account_id=key, reason=reason,
                  previous=params(before), target=params(after))
    if state.get("pilot", {}).get("checking"):
        record["actor"] = state["pilot"]["operator"]
    intent = dict(id=ref, action=action, expected=after, before=before, next=planned, event=record)
    pending = dict(node, intent=intent)
    checkpoint(tuner, state, aid, pending, reason+"，结果待核对", (ref, record))
    backend.apply(aid, before, after)
    if backend.matches(aid, after):
        settle(tuner, state, aid, pending, backend.now())
        return reason if planned and "deferred" in planned else ""
    return "写入结果待核对，未重发"


def ticket(state, pilot):
    for key, node in state.get("event_policy", {}).items():
        intent = node.get("intent")
        if intent and int(key) in pilot:
            event = intent["event"]
            return dict(account_id=int(key), operation_id=intent["id"], before=event["previous"],
                        after=event["target"], action=intent["action"], phase="policy")
    return None


def reconcile(tuner, backend, aid, ref, actor):
    """A human may acknowledge a definitely unapplied request. Never resend it here."""
    state = tuner.read()
    node = state.get("event_policy", {}).get(str(aid), {})
    intent = node.get("intent")
    if not intent or intent["id"] != ref:
        return False
    if not set(intent["before"]["groups"] or intent["expected"]["groups"]) <= backend.scope():
        return False
    if backend.matches(aid, intent["expected"]):
        settle(tuner, state, aid, node, backend.now())
        return True
    if not backend.matches(aid, intent["before"]):
        return False
    node.pop("intent")
    if state.get("pilot", {}).get("checking") and intent["action"] == "remove":
        state["pilot"]["checking"] = False
        state["control_version"] += 1
    state["holds"] = sorted(set(state["holds"]) | {aid})
    event = dict(intent["event"], reviewer=actor, reviewed_at=backend.now())
    checkpoint(tuner, state, aid, node, "人工核对未执行，账号暂挂", (ref, event))
    return True
