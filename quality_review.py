"""Read-only account and group recommendations. No credentials, clients or mutation callbacks."""
from __future__ import annotations

from collections import defaultdict
from statistics import median
import math

from account_tuning import WINDOW, MIN_ATTEMPTS, band, closed_window
from quality_sampler import Counts, MIN_SLOTS

ORDER = ("复核移组", "建议降并发", "建议升并发", "排查共性", "先补容量", "排查异常", "维持", "继续采样")
OVERLOAD = ("reduce", "severe")


def level(sample):
    return band(vars(sample))


def pair_level(pair):
    older, newer = map(level, pair)
    return older if older == newer else "mixed"


def comparable(view, aid, key, sample):
    cohort = view.peers[key]
    others = [c for other, c in cohort.items() if other != aid]
    baseline = median(c.rate for c in others) if len(others) >= 2 else None
    widespread = len(cohort) >= 3 and sum(level(c) in OVERLOAD for c in cohort.values()) * 2 > len(cohort)
    return dict(**sample.view(), peers=len(others), median=baseline, widespread=widespread,
                worse=baseline is not None and sample.total >= MIN_ATTEMPTS and
                sample.rate >= baseline + .05 - 1e-12)


class Index:
    def __init__(self, window, accounts):
        self.accounts = defaultdict(Counts)
        self.groups = defaultdict(Counts)
        self.conditions = defaultdict(set)
        self.peers = defaultdict(dict)
        self.cells = {}
        self.issues = set(window.issues)
        self.proxy_risk = set()
        self.routed = defaultdict(set)
        for (aid, key), cell in window.cells.items():
            if aid not in accounts:
                continue
            gid, model, stream, tier, effort = key
            if not gid or gid in accounts[aid]["groups"]:
                self.accounts[aid].add(cell)
            if gid not in accounts[aid]["groups"] or not model:
                self.issues.add(aid)
                continue
            self.groups[aid, gid].add(cell)
            self.conditions[aid, gid].add(key)
            self.cells[aid, key] = cell
            if cell.overloaded:
                proxy = accounts[aid]["proxy"]
                if proxy:
                    self.routed[proxy].add(aid)
                for observed in window.proxies.get(aid, ()):
                    self.routed[observed].add(aid)
                    if observed != proxy:
                        self.issues.add(aid)
        for (aid, key), cell in self.cells.items():
            if (cell.total >= MIN_ATTEMPTS and aid not in self.issues and key[2] is not None
                    and accounts[aid]["enabled"]):
                self.peers[key][aid] = cell
        for members in self.routed.values():
            if len(members) > 1:
                self.proxy_risk.update(members)


def capacity(aid, account, groups, accounts, loads, blocked, views, minimum, start, recent):
    """Reserve headroom once per physical backup, including all its other workloads."""
    if not account["route_known"]:
        return {"ready": False, "reason": "代理路径未核实"}
    models = set(account["models"])
    if not models:
        return {"ready": False, "reason": "模型支持范围未知"}
    if any(scope[1] not in models for v in views for gid in groups for scope in v.conditions[aid, gid]):
        return {"ready": False, "reason": "实际使用的模型与账号映射不一致"}
    demand = loads[aid]["windows"]
    if any(w["samples"] < MIN_SLOTS or w["peak"] is None for w in demand):
        return {"ready": False, "reason": "峰值并发采样不足"}
    peak = max(w["peak"] for w in demand)
    if not peak:
        return {"ready": False, "reason": "未观测到可核实的峰值需求"}
    required = math.ceil(peak * 1.2)
    slots = {}
    for key, other in accounts.items():
        if (key == aid or key in blocked or key in recent or not other["active"] or not other["complete"]
                or not other["route_known"] or not other["enabled"]
                or other["exhausted"] or (other["proxy"] and other["proxy"] == account["proxy"])
                or other["platform"] != account["platform"] or not set(groups).intersection(other["groups"])
                or not loads[key]["since"] or loads[key]["since"] > start
                or any(key in v.issues or key in v.proxy_risk
                       or (v.accounts[key].failed and v.accounts[key].failed * 100 >= v.accounts[key].total)
                       or v.accounts[key].errors.get("限流") or v.accounts[key].errors.get("认证或额度")
                       for v in views)):
            continue
        samples = loads[key]["windows"]
        if all(w["samples"] >= MIN_SLOTS and w["peak"] is not None for w in samples):
            free = other["limit"] - max(w["peak"] for w in samples)
            if free > 0:
                slots[key] = free
    # Same backups can serve multiple models. Use the minimum independently
    # available capacity, never the sum of per-model or per-group maxima.
    pools = [{other for other in slots if gid in accounts[other]["groups"]
              and model in accounts[other]["available_models"]} for gid in groups for model in models]
    count = min(map(len, pools))
    spare = min(sum(slots[k] for k in pool) for pool in pools)
    ready = count >= minimum and spare >= required
    return dict(ready=ready, backups=count, spare=spare, required=required, minimum=minimum,
                reason="余量满足要求" if ready else "可核实的逐模型备用数量或并发余量不足")


def group_report(aid, gid, label, views):
    samples = [v.groups[aid, gid] for v in views]
    keys = set.union(*(v.conditions[aid, gid] for v in views))
    conditions = []
    for key in sorted(keys, key=str):
        _, model, stream, tier, effort = key
        comparison = [comparable(v, aid, key, v.cells.get((aid, key), Counts())) for v in views]
        conditions.append(dict(model=model, stream=stream, tier=tier, effort=effort, windows=comparison))
    common = any(c["widespread"] and c["overloaded"] for row in conditions for c in row["windows"])
    specific = bool(conditions) and all(c["worse"] for row in conditions for c in row["windows"])
    healthy = any(c["total"] >= MIN_ATTEMPTS and c["failed"] / c["total"] < .01
                  for row in conditions for c in row["windows"])
    impact = all(s.impacted >= 10 and s.finals and s.impacted * 100 >= s.finals * 2 for s in samples)
    return dict(id=gid, name=label, windows=[s.view() for s in samples], conditions=conditions,
                level=pair_level(samples), common=common, specific=specific, healthy=healthy,
                impact=impact, review=False, reason="")


def assess(row, aid, accounts, loads, views, blocked, minimum, start, recent):
    account, load = accounts[aid], loads[aid]
    current = account["limit"]
    samples = [v.accounts[aid] for v in views]
    group_rows = row["groups"]
    category = pair_level(samples)
    row["windows"] = [s.view() for s in samples]
    row["load"] = load["windows"]
    row["impacted"] = sum(s.impacted for s in samples)
    if not account["enabled"] or not account["active"] or aid in blocked:
        return "维持", "账号已暂停、暂不可用或有待核对的操作"
    if any(aid in v.issues for v in views):
        return "继续采样", "请求、重试或分组归属不完整"
    if any(aid in v.proxy_risk for v in views) or any(g["common"] for g in group_rows):
        return "排查共性", "同模型多号同时过载或共用代理异常，先查上游与代理"
    if account["exhausted"] or any(s.errors.get("认证或额度") or s.errors.get("限流") for s in samples):
        return "排查异常", "存在认证、额度或限流错误，先单独核查"
    if not account["complete"]:
        return "继续采样", "完整分组关系未核实"
    if any(s.total < MIN_ATTEMPTS for s in samples):
        return "继续采样", "每个完整窗口至少需要 300 次尝试"
    if not load["since"] or load["since"] > start or (row["changed"] or 0) > start:
        return "继续采样", "当前配置下尚未观察两个完整窗口"
    if any(g["level"] in OVERLOAD and g["healthy"] for g in group_rows):
        return "排查异常", "仅部分模型或条件异常，先复核路由"
    if current <= 2 and any(g["level"] == "severe" for g in group_rows):
        for group in group_rows:
            if group["level"] != "severe":
                group["reason"] = "未持续严重过载，保留"
            elif len(group_rows) <= 1:
                group["reason"] = "仅剩一个分组，保留"
            elif not account["route_known"]:
                group["reason"] = "代理路径未核实"
            elif not group["specific"]:
                group["reason"] = "同条件对照不足，或过载率差距未达到 5 个百分点"
            elif not group["impact"]:
                group["reason"] = "关联最终失败未连续达到每窗 10 条且占比 2%"
            elif any(c["errors"].get("请求错误") or c["errors"].get("客户端取消") for c in group["windows"]):
                group["reason"] = "先排查客户端及请求错误"
            elif not set(c["model"] for c in group["conditions"]) <= set(account["models"]):
                group["reason"] = "异常请求的模型映射未核实"
            else:
                cap = capacity(aid, account, [group["id"]], accounts, loads, blocked, views, minimum, start, recent)
                group["capacity"] = cap
                group["review"] = cap["ready"]
                group["reason"] = "仅复核该组" if group["review"] else cap["reason"]
        candidates = [g for g in group_rows if g["review"]]
        if candidates:
            # Never suggest removing multiple memberships at once.
            first = max(candidates, key=lambda g: sum(w["impacted"] for w in g["windows"]))
            for g in candidates:
                if g is not first:
                    g.update(review=False, reason="先复核影响最大的组，再重新评估")
            return "复核移组", f"仅复核移出「{first['name']}」，其他分组保留"
        if any("capacity" in g for g in group_rows):
            return "先补容量", "降并发后仍严重过载，备用容量尚未核实或不足"
        return "排查异常", next(g["reason"] for g in group_rows if g["level"] == "severe")
    if category in OVERLOAD:
        target = min(current, 2 if category == "severe" else 4)
        if target == current:
            return "维持", "已达到或低于该档并发上限，继续观察"
        if any(g["level"] not in OVERLOAD for g in group_rows):
            return "排查异常", "并发影响所有分组，部分组正常或证据不足"
        cap = capacity(aid, account, account["groups"], accounts, loads, blocked, views, minimum, start, recent)
        row["capacity"] = cap
        if not cap["ready"]:
            return "先补容量", cap["reason"]
        row["target"] = target
        return "建议降并发", "连续两窗明确过载为主，先观察降低并发后的表现"
    if category == "stable":
        if row["unstable"]:
            return "排查异常", "近 24 小时失败率偏高，暂停增加并发"
        if any(c["total"] >= MIN_ATTEMPTS and c["failed"]*100 >= c["total"]
               for g in group_rows for condition in g["conditions"] for c in condition["windows"]):
            return "排查异常", "部分分组或模型失败率偏高，暂停增加并发"
        if current >= 6:
            return "维持", "已达到参考并发上限"
        counts = [s.total for s in samples]
        if min(counts)*1.5 < max(counts):
            return "维持", "两窗流量相差超过 1.5 倍"
        if any(s["samples"] < MIN_SLOTS or s["full"] * 10 < s["samples"] for s in row["load"]):
            return "维持", "需求未确认，缺少持续满载并排队的证据"
        if row["speed"] != "正常" or aid in recent or set(account["available_models"]) != set(account["models"]):
            return "维持", "速度未确认稳定或近期出现异常"
        row["target"] = min(6, current+2)
        return "建议升并发", "两窗流量稳定，满载并排队采样均达到 10%"
    if category == "mixed":
        return "维持", "两个窗口分档不一致"
    return "排查异常", "失败未满足过载条件，排查其他原因"


def review(accounts, loads, windows, speed, attempts, now, blocked, changes, minimum, warning=""):
    end = closed_window(now)
    start = end - 2*WINDOW
    if len(windows) != 2 or any(not w or w.end != t for w, t in zip(windows, (end-WINDOW, end))):
        warning = warning or "窗口采集尚未完成"
        windows = []
    views = [Index(w, accounts) for w in windows]
    by_account = defaultdict(list)
    for item in speed:
        by_account[item["account_id"]].append(item)
    recent, daily = set(), defaultdict(Counts)
    trend = defaultdict(lambda: [Counts() for _ in range(4)])
    for attempt in attempts:
        key = str(attempt.get("account_id") or "")
        stamp = attempt.get("ts") or 0
        if key not in accounts or not now-86400 <= stamp < now:
            continue
        slot = int((stamp-(now-86400)) // 21600)
        if attempt["status"] == "error":
            if stamp >= now - 600:
                recent.add(key)
            daily[key].failed += 1
            trend[key][slot].failed += 1
        elif attempt["status"] == "success":
            daily[key].success += 1
            trend[key][slot].success += 1
    # A recently changed backup has not established its capacity under this configuration.
    recent.update(key for key, stamp in changes.items() if stamp > start)
    rows = []
    for aid, account in accounts.items():
        speeds = by_account[aid]
        states = {item["state"] for item in speeds}
        speed_state = next((s for s in ("疑似低质量", "待观察", "正常") if s in states), "数据不足")
        groups = [group_report(aid, gid, name, views) if views else
                  dict(id=gid, name=name, windows=[], conditions=[], review=False, reason="")
                  for gid, name in account["groups"].items()]
        row = dict(id=aid, name=account["name"], groups=groups, current=account["limit"], target=None,
                   verified=changes.get(aid), observed=loads.get(aid, {}).get("changed"),
                   changed=max(changes.get(aid) or 0, loads.get(aid, {}).get("changed") or 0) or None,
                   since=loads.get(aid, {}).get("since"),
                   speed=speed_state, daily=daily[aid].view(), impacted=0, windows=[], load=[],
                   trend=[dict(total=w.total, failed=w.failed) for w in trend[aid]],
                   unstable=bool(daily[aid].failed and daily[aid].failed*5 >= daily[aid].total))
        if warning:
            action, reason = "继续采样", warning
            row["windows"] = [v.accounts[aid].view() for v in views]
            row["load"] = loads.get(aid, {}).get("windows", [])
            for group in groups:
                group.update(review=False, reason="采样未完成，暂不判断")
        else:
            action, reason = assess(row, aid, accounts, loads, views, blocked, minimum, start, recent)
        risk = [row["daily"], *row["windows"]]
        row.update(action=action, reason=reason,
                   unstable=any(x["failed"] and x["failed"]*5 >= x["total"] for x in risk))
        rows.append(row)
    rows.sort(key=lambda r: (ORDER.index(r["action"]), -r["impacted"], not r["unstable"], r["id"]))
    unlinked = sum(n for w in windows for (aid, gid), n in w.unlinked.items()
                   if aid in accounts and (not gid or gid in accounts[aid]["groups"]))
    return dict(rows=rows, start=start, end=end, warning=warning,
                unlinked=unlinked, min_samples=MIN_SLOTS)
