"""Read-only evidence for account recommendations. Never store upstream bodies or request IDs."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import math
import sqlite3
import threading
import time
from urllib.error import HTTPError

import account_monitor
import quality
from account_tuning import WINDOW, closed_window, utc

GROUP_LIMIT = 50_000
SLOT = 60
SLOTS = WINDOW // SLOT
MIN_SLOTS = math.ceil(SLOTS * .9)


class Incomplete(ValueError):
    pass


def read_error(exc, label):
    # Upstream error strings can contain response bodies, identities and signed URLs.
    if isinstance(exc, Incomplete):
        return str(exc)
    if isinstance(exc, HTTPError) and exc.code in (401, 403):
        return f"{label}（HTTP {exc.code}），请核对采集身份和读取权限"
    if isinstance(exc, HTTPError) and exc.code == 429:
        return f"{label}（HTTP 429），读取受限，等待重试"
    if isinstance(exc, TimeoutError):
        return f"{label}，请求超时或后台读取预算不足"
    return f"{label}，请核对接口、读取权限和采样预算"


def timestamp(value):
    stamp = account_monitor._timestamp(value)
    if not stamp:
        raise Incomplete("时间不可核实")
    return datetime.fromisoformat(stamp).timestamp()


def identifier(value):
    text = str(value)
    return text if len(text) <= 19 and text.isascii() and text.isdecimal() and int(text) > 0 else ""


def digest(value):
    return hashlib.blake2s(str(value).encode(), digest_size=16).digest() if value else None


def readable(value):
    value = str(value or "").strip()
    return value[:120] if "@" not in value else ""


def ledger_status(ledger):
    """No schema creation, migration or write locks from a quality request."""
    path = ledger.database
    try:
        path.stat()
    except FileNotFoundError:
        try:
            path.with_name(path.name + '.initialized').stat()
        except FileNotFoundError:
            return set(), {}
        raise Incomplete("操作记录缺失") from None
    blocked, changes = set(), {}
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)
    try:
        db.execute("BEGIN")
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if ("operations" not in tables or version not in (0, 1)
                or ("schedule_operations" in tables) != (version == 1)):
            raise Incomplete("操作记录结构不可核实")
        site = (ledger.site,)
        blocked.update(str(x) for x, in db.execute(
            "SELECT DISTINCT account_id FROM operations WHERE site=? AND outcome IN ('pending','unknown')", site))
        if 'schedule_operations' in tables:
            blocked.update(str(x) for x, in db.execute(
                "SELECT account_id FROM schedule_operations WHERE site=? AND pending=1", site))
        if 'account_tuning_state' in tables:
            item = db.execute("SELECT state FROM account_tuning_state WHERE site=?", site).fetchone()
            if item:
                state = json.loads(item[0])
                if state["trial"]:
                    blocked.add(str(state["trial"]["id"]))
                blocked.update(map(str, state["holds"]))
                for key, row in state["accounts"].items():
                    if row.get("pending"):
                        blocked.add(key)
                    if row.get("changed_at"):
                        stamp = row["changed_at"]
                        if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
                            raise Incomplete("操作记录时间无效")
                        changes[key] = stamp
    finally:
        db.close()
    return blocked, changes


def directory(accounts, names, *, complete, available, models, groups, now, stock_projection=False):
    """Allowlist only the fields needed for capacity and configuration continuity."""
    result = {}
    for aid, row in accounts.items():
        if not identifier(aid):
            continue
        ids = sorted(set(map(str, groups(row))))
        raw = row.get("group_ids", row.get("groups"))
        # Stock v0.2.30 projects restricted accounts to group_ids only. A custom
        # full reader also receives both expanded relations. Check each row,
        # never infer grant scope for other accounts or for writes.
        expanded = (stock_projection and identifier(row.get("id")) == aid
                    and all(field in row for field in ("group_ids", "groups", "account_groups"))
                    and isinstance(raw, list) and all(type(i) is int and i > 0 for i in raw))
        verified = (complete or expanded) and bool(ids) and isinstance(raw, list) and len(ids) == len(raw)
        for attr, key in (("groups", "id"), ("account_groups", "group_id")):
            if attr in row:
                values = row[attr]
                if not isinstance(values, list) or any(not isinstance(v, dict) for v in values) or (
                        sorted(identifier(v.get(key)) for v in values) != ids):
                    verified = False
        if verified and any(identifier(link.get("account_id", aid)) != aid
                            for link in row.get("account_groups", ())):
            verified = False
        limit = row.get("concurrency")
        valid = type(limit) is int and limit > 0
        supported = sorted(models(row))
        mapping = (row.get("credentials") or {}).get("model_mapping") if supported else {}
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        try:
            usage = float(extra.get("codex_7d_used_percent") or extra.get("used_7d_percent") or 0)
            exhausted = not math.isfinite(usage) or not 0 <= usage < 100
        except (ValueError, TypeError, OverflowError):
            exhausted = True
        signature = digest(json.dumps([ids, limit, row.get("priority"), row.get("schedulable"), verified,
                                       row.get("status"), row.get("proxy_id"), row.get("proxy_mode"),
                                       row.get("platform"), row.get("load_factor"), mapping,
                                       row.get("account_groups") and
                                       sorted([(g.get("group_id"), g.get("priority")) for g in row["account_groups"]
                                               if isinstance(g, dict)], key=lambda pair: str(pair[0]))], sort_keys=True))
        result[aid] = dict(name=readable(row.get("name")) or f"账号 #{aid}",
                           groups={g: readable(names.get(g)) or f"分组 #{g}" for g in ids},
                           complete=verified, limit=limit if valid else None, signature=signature,
                           platform=row.get("platform"), proxy=identifier(row.get("proxy_id")),
                           route_known=(row.get("proxy_mode") in ("direct", "none") or
                                        (bool(identifier(row.get("proxy_id"))) and row.get("proxy_mode") != "random")),
                           exhausted=exhausted,
                           models=supported, available_models=[m for m in supported if available(row, m, now)],
                           active=(valid and available(row, None, now) and row.get("is_available") is not False
                                   and not row.get("is_rate_limited") and not row.get("has_error")),
                           enabled=row.get("schedulable") is True)
    return result


class LoadHistory:
    """One sample per UTC minute. The first group in ops/concurrency is not an attribution."""
    def __init__(self):
        self.bins = {}
        self.config = {}

    def observe(self, now, accounts):
        current = {}
        for key, account in accounts.items():
            old = self.config.get(key)
            same = old and old["signature"] == account["signature"] and 0 <= now-old["seen"] <= 150
            changed = old.get("changed") if old else None
            if old and old["limit"] != account["limit"]:
                changed = now
            current[key] = dict(signature=account["signature"], limit=account["limit"], seen=now,
                                since=old["since"] if same else now, changed=changed)
        self.config = current

    def add(self, now, accounts, data):
        if data.get("enabled") is not True or not isinstance(data.get("account"), dict):
            raise Incomplete("未取得账号排队数据")
        stamp = timestamp(data["timestamp"])
        if abs(now - stamp) > SLOT:
            raise Incomplete("并发采样已过期")
        slot = int(stamp // SLOT)
        samples = {}
        for aid, account in accounts.items():
            row = data["account"].get(aid) or {}
            busy, wait = row.get("current_in_use"), row.get("waiting_in_queue")
            if (identifier(row.get("account_id")) != aid or not account["limit"]
                    or row.get("max_capacity") != account["limit"]
                    or type(busy) is not int or type(wait) is not int or min(busy, wait) < 0):
                continue
            samples[aid] = (busy, wait)
        if not samples:
            raise Incomplete("账号并发采样为空")
        self.bins.setdefault(slot, samples)
        self.bins = {k: v for k, v in self.bins.items() if k >= slot-3*SLOTS-5}

    def snapshot(self, end, accounts):
        result = {}
        for aid, account in accounts.items():
            cfg = self.config.get(aid, {})
            windows = []
            for start in (end-2*WINDOW, end-WINDOW):
                series = [self.bins.get(i, {}).get(aid) for i in range(start//SLOT, (start+WINDOW)//SLOT)]
                valid = [v for v in series if v is not None]
                full = sum(busy >= (account["limit"] or math.inf) and wait > 0 for busy, wait in valid)
                windows.append(dict(samples=len(valid), full=full,
                                    peak=max((busy+wait for busy, wait in valid), default=None)))
            result[aid] = dict(windows=windows, since=cfg.get("since"), changed=cfg.get("changed"))
        return result


@dataclass
class Counts:
    success: int = 0
    failed: int = 0
    overloaded: int = 0
    finals: int = 0
    impacted: int = 0
    recovered: int = 0
    unknown: int = 0
    errors: Counter = field(default_factory=Counter)

    def add(self, other):
        for key in ("success", "failed", "overloaded", "finals", "impacted", "recovered", "unknown"):
            setattr(self, key, getattr(self, key) + getattr(other, key))
        self.errors.update(other.errors)

    @property
    def total(self):
        return self.success + self.failed

    @property
    def rate(self):
        return self.overloaded / self.total if self.total else 0

    def view(self):
        return {**vars(self), "total": self.total, "errors": dict(self.errors)}


@dataclass
class Window:
    end: int
    cells: dict = field(default_factory=lambda: defaultdict(Counts))
    issues: set = field(default_factory=set)
    unlinked: Counter = field(default_factory=Counter)
    proxies: dict = field(default_factory=lambda: defaultdict(set))


def paged(read, path, start, end, *, upstream=False):
    size = 500 if upstream else 100
    query = dict(start_time=utc(start).isoformat(), end_time=utc(end).isoformat(), page_size=size)
    if upstream:
        query["view"] = "all"
    page, expected, seen = 1, None, set()
    while True:
        data = read(path, dict(query, page=page))
        total, count, items = data["total"], data.get("page_size", size), data["items"]
        if (type(total) is not int or not 0 <= total <= (account_monitor.DAILY_LOG_LIMIT if upstream else 1_000_000)
                or type(count) is not int or not 1 <= count <= size):
            raise Incomplete("采样记录超过上限或分页信息异常")
        pages = max(1, math.ceil(total/count))
        if (data.get("page", page) != page or expected not in (None, (total, count))
                or data.get("pages", pages) not in ((0, 1) if not total else (pages,))
                or not isinstance(items, list) or len(items) != min(count, total-(page-1)*count)):
            raise Incomplete("日志分页不完整")
        expected = total, count
        for row in items:
            if upstream:
                key = identifier(row.get("id"))
            else:
                key = digest((quality.caller_scope(row), row.get("request_id"), row.get("created_at"), row.get("kind"),
                              row.get("error_id"), row.get("id"), row.get("attempt_id")))
            if not key or key in seen:
                raise Incomplete("日志分页重复或缺少标识")
            seen.add(key)
            yield row
        if page == pages:
            return
        page += 1


def failure_kind(status, overload):
    if overload:
        return "503 过载"
    if status == 429:
        return "限流"
    if status in (401, 402, 403):
        return "认证或额度"
    if status == 499:
        return "客户端取消"
    if 400 <= status < 500:
        return "请求错误"
    return "其他上游错误"


def scope(row):
    return (identifier(row.get("group_id")), readable(row.get("requested_model") or row.get("model")),
            row.get("stream") if type(row.get("stream")) is bool else None,
            readable(row.get("service_tier")), readable(row.get("reasoning_effort")))


def merge_scope(first, second):
    """Enrich only matching dimensions, never guess a group from current membership."""
    if first[0] != second[0] or not first[0]:
        return None
    merged = []
    for a, b in zip(first, second):
        if a not in (None, "") and b not in (None, "") and a != b:
            return None
        merged.append(b if a in (None, "") else a)
    return tuple(merged)


def collect_window(end, read, normalize):
    """Correlate distinct attempts with a single explicit final result, then discard identities."""
    start = end - WINDOW
    out = Window(end)
    outcomes, attempts = quality.WindowOutcomes(), defaultdict(list)
    raw_counts, unique = Counter(), {}
    successes, uncertain_order = set(), set()
    path = "/api/v1/admin/ops/upstream-errors"
    for item in paged(read, path, start, end, upstream=True):
        key = identifier(item.get("id"))
        detail = read(f"{path}/{key}")
        if identifier(detail.get("id")) != key:
            raise Incomplete("错误详情与列表不匹配")
        rid = detail.get("request_id") or detail.get("client_request_id")
        request = digest((quality.caller_scope(detail), rid)) if rid else None
        context = scope(detail)
        raw = detail.get("upstream_errors")
        raw = json.loads(raw) if isinstance(raw, str) and raw else raw
        # A detail at the inclusive end can still contain earlier attempts.
        # Only in-window events may affect flags, proxies and recovery order.
        if raw:
            if not isinstance(raw, list) or len(raw) > 128:
                raise Incomplete("上游尝试日志格式或数量异常")
            observed = timestamp(detail["created_at"])
            raw = [event for event in raw
                   if start <= (int(event.get("at_unix_ms") or 0)/1000 or observed) < end]
            if not raw:
                continue
            detail = dict(detail, upstream_errors=raw)
        elif timestamp(detail["created_at"]) == end:
            continue
        for event in raw or ():
            actor = identifier(event.get("account_id"))
            if event.get("dropped_earlier_attempts") or not actor:
                raise Incomplete("上游重试记录截断或账号归属缺失")
            if event.get("group_id") and identifier(event["group_id"]) != context[0]:
                out.issues.add(actor)
            if not event.get("at_unix_ms") or not event.get("upstream_request_id"):
                uncertain_order.add(request)
            if identifier(event.get("proxy_id")):
                out.proxies[actor].add(identifier(event["proxy_id"]))
        events = account_monitor._failed_attempts(detail, start, end)
        if not raw:
            uncertain_order.add(request)
        if not events:
            out.issues.add(identifier(detail.get("account_id")))
        for (aid, stamp, status, upstream_id), overloaded in events:
            identity = aid, stamp, status, digest(upstream_id)
            if identity in unique:
                if unique[identity] != (request, context, overloaded):
                    out.issues.add(aid)
                continue
            unique[identity] = request, context, overloaded
            if len(unique) > 100_000:
                raise Incomplete("上游尝试超过采样上限")
            attempts[request or ('unlinked', key)].append((stamp, aid, context, status, overloaded))
            if not request:
                out.unlinked[aid, context[0]] += 1
                out.issues.add(aid)
            if overloaded and identifier(detail.get("proxy_id")):
                out.proxies[aid].add(identifier(detail["proxy_id"]))

    for item in paged(read, "/api/v1/admin/ops/requests", start, end):
        row = normalize(item)
        stamp, status = row["ts"], row["status"]
        aid = identifier(row["account_id"])
        ctx = scope(item)
        if stamp == end:
            # An inclusive upstream end belongs to the next window.
            continue
        raw_counts[ctx[0]] += 1
        if raw_counts[ctx[0]] > GROUP_LIMIT:
            raise Incomplete("单组 3 小时超过 5 万条请求")
        if stamp is None or not start <= stamp < end or status not in ("success", "error"):
            raise Incomplete("请求时间或结果不可核实")
        request = digest((row.get("_quality_scope", ""), row["request_id"])) if row["request_id"] else None
        if not request:
            if not aid:
                continue
            out.issues.add(aid)
            out.unlinked[aid, ctx[0]] += 1
            request = ("row", aid, ctx[0], out.unlinked[aid, ctx[0]])
        rank = row["explicit_outcome"], stamp, status == "error"
        old = outcomes.latest(request)
        if old and (old[1][0] != ctx[0] or old[0] == rank and old[2] != aid):
            out.issues.update((aid, old[2]))
        outcomes.add(request, row, ctx, aid, status, row["status_code"])
        if status == "success" and aid:
            if request in successes:
                out.issues.add(aid)
            successes.add(request)
        if not row["explicit_outcome"] and aid:
            out.issues.add(aid)

    results = outcomes.resolve()
    for request, records in attempts.items():
        outcome = results.get(request)
        last = max(x[0] for x in records)
        final_context = None
        for stamp, aid, ctx, status, overloaded in records:
            merged = None
            if outcome:
                merged = merge_scope(ctx, outcome[1])
                if merged is None:
                    out.issues.add(aid)
                    if outcome[2]:
                        out.issues.add(outcome[2])
                else:
                    ctx = merged
                    if stamp == last:
                        final_context = ctx
            cell = out.cells[(aid, ctx)]
            cell.failed += 1
            cell.overloaded += int(overloaded)
            cell.errors[failure_kind(status, overloaded)] += 1
            if (not outcome or merged is None
                    or request in uncertain_order or not outcome[0][0]
                    or (outcome[3] == "success" and (not outcome[2] or last >= outcome[0][1]))):
                cell.unknown += 1
                out.issues.add(aid)
                if outcome and outcome[2]:
                    out.issues.add(outcome[2])
            elif outcome[3] == "success":
                cell.recovered += 1
        if outcome and outcome[3] == "error":
            final = [x for x in records if x[0] == last]
            if (len(final) != 1 or final[0][1] != outcome[2] or final_context is None
                    or request in successes or request in uncertain_order):
                out.issues.update(x[1] for x in records)
                if outcome[2]:
                    out.issues.add(outcome[2])
                continue
            _, aid, ctx, _, overload = final[0]
            if not outcome[0][0]:
                out.issues.add(aid)
                continue
            cell = out.cells[(aid, final_context)]
            cell.finals += 1
            cell.impacted += int(overload)
    for request, (rank, ctx, aid, status, code) in results.items():
        if not aid:
            continue
        cell = out.cells[(aid, ctx)]
        if status == "success":
            cell.success += 1
            cell.finals += int(rank[0])
        elif request not in attempts:
            # A gateway status cannot by itself establish an upstream overload.
            cell.failed += 1
            cell.errors[failure_kind(code if type(code) is int else 0, False)] += 1
            cell.finals += int(rank[0])
            cell.unknown += 1
            out.issues.add(aid)
    # A client-only error without an assigned account must not block unrelated accounts.
    out.issues.discard("")
    return out


def reader():
    base, key = account_monitor._config()
    return account_monitor._DailyOverloadReader(account_monitor._opener(), base, key).get


class Sampler:
    """Bounded background GETs. A slow or denied read must not block primary polling."""
    def __init__(self):
        self.lock = threading.Lock()
        self.load = LoadHistory()
        self.accounts = {}
        self.windows = {}
        self.message = "等待采集"
        self.load_message = "等待并发采样"
        self.running = False
        self.retry = self.next_load = 0

    def update(self, accounts, stamp):
        with self.lock:
            self.accounts = accounts
            self.load.observe(stamp, accounts)

    def sample_load(self):
        with self.lock:
            if not self.accounts or self.next_load > time.time():
                return
            self.next_load = (int(time.time())//SLOT+1)*SLOT
            accounts = self.accounts
        try:
            data = reader()("/api/v1/admin/ops/concurrency")
            with self.lock:
                self.load.add(time.time(), accounts, data)
                self.load_message = ""
        except Exception as exc:
            with self.lock:
                self.load_message = read_error(exc, "并发占用或排队采样不可用")
                self.next_load = time.time() + 120

    def _collect(self, end, normalize):
        try:
            read = reader()
            for boundary in (end, end-WINDOW):
                with self.lock:
                    if boundary in self.windows:
                        continue
                window = collect_window(boundary, read, normalize)
                with self.lock:
                    self.windows[boundary] = window
            with self.lock:
                self.message = ""
        except Exception as exc:
            with self.lock:
                self.message = read_error(exc, "尝试详情或请求日志未完整取得")
                self.retry = time.time() + 180
        finally:
            with self.lock:
                self.running = False

    def snapshot(self, now, normalize, enabled):
        end = closed_window(now)
        with self.lock:
            keys = (end-WINDOW, end)
            self.windows = {k: v for k, v in self.windows.items() if k in keys}
            if not enabled:
                return self.accounts, {}, [], "未启用过载采样", ""
            if len(self.windows) < 2 and self.accounts and not self.running and now >= self.retry:
                self.running = True
                self.message = "正在后台核对两个完整窗口，采集完成后自动刷新"
                threading.Thread(target=self._collect, args=(end, normalize), daemon=True,
                                 name="quality-evidence").start()
            return (self.accounts, self.load.snapshot(end, self.accounts),
                    [self.windows.get(k) for k in keys], self.message, self.load_message)
