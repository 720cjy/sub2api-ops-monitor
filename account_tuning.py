"""Account-level tuning policy and durable, single-trial dispatch."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import secrets
import time

WINDOW = 3 * 60 * 60
MIN_ATTEMPTS = 300
PRIORITY_RPM = 6
BACKUP_RPM = 8
MIN_GROUP_REQUESTS = 100
LAG = 120
TRIAL_TIMEOUT = 2 * WINDOW
JOURNAL_LIMIT = 5000
JOURNAL_PAGE_SIZE = 20
ACCOUNT_PATH = "/api/v1/admin/accounts/"


def ids(name, limit=None):
    raw = os.getenv(name, "").strip()
    if not raw:
        return frozenset()
    parts = [part.strip() for part in raw.split(",")]
    if limit is not None and len(parts) > limit:
        raise ValueError(f"{name} 最多允许 {limit} 个 ID")
    if any(not re.fullmatch(r"[1-9][0-9]{0,17}", part) for part in parts):
        raise ValueError(f"{name} 必须是正整数 ID 列表")
    return frozenset(map(int, parts))


def configured():
    return os.getenv("OPS_ACCOUNT_TUNING_ENABLED", "").strip().lower() == "true"


def band(sample):
    total = sample["success"] + sample["failed"]
    if total < MIN_ATTEMPTS:
        return "insufficient"
    errors, overloads = sample["failed"] / total, sample["overloaded"] / total
    if errors < .01 and overloads < .01:
        return "stable"
    # Do not lower accounts whose error rate is driven principally by unrelated failures.
    if sample["overloaded"] < 3 or overloads < .01 or overloads < errors / 2:
        return "observe"
    if errors >= .10:
        return "severe"
    return "reduce"


def proposal(first, second, current):
    category = band(second)
    if category != band(first):
        return None
    concurrency, priority = current["concurrency"], current["priority"]
    rates = [(sample["success"] + sample["failed"]) / 180 for sample in (first, second)]
    if category == "stable":
        if min(rates) * 1.5 < max(rates):
            return None
        concurrency = max(concurrency, min(6, concurrency + 2))
    elif category in ("reduce", "severe"):
        concurrency = min(concurrency, 2 if category == "severe" else 4)
    else:
        return None

    if category == "stable" and min(rates) >= PRIORITY_RPM:
        priority = min(priority, 2)
    elif category == "severe" and max(rates) <= BACKUP_RPM:
        priority = max(priority, 3)
    desired = {"concurrency": concurrency, "priority": priority}
    return desired if desired != current else None


def group_regression(before, after):
    if min(before["requests"], after["requests"]) < MIN_GROUP_REQUESTS:
        return None
    if min(before["requests"], after["requests"]) * 1.5 < max(before["requests"], after["requests"]):
        return None
    # Compare the difference to 2/100 exactly, including at the rollback boundary.
    before_n, after_n = before["requests"], after["requests"]
    failure_delta = after["failures"] * before_n - before["failures"] * after_n
    if 100 * failure_delta >= 2 * before_n * after_n:
        return True
    for metric in ("p95", "queue_p95"):
        baseline, observed = before[metric], after[metric]
        if baseline is not None and observed is not None and observed >= max(baseline * 1.25, baseline + 100):
            return True
    return False if before["p95"] is not None and after["p95"] is not None else None


def parameters(row):
    concurrency, priority = row.get("concurrency"), row.get("priority")
    if type(concurrency) is int and concurrency > 0 and type(priority) is int and priority >= 0:
        return {"concurrency": concurrency, "priority": priority}
    return None


def hold_reference(state, aid):
    if aid not in state.get("holds", []):
        return None
    ref = state.get("hold_refs", {}).get(str(aid))
    # Legacy holds bind to persisted state, then a new hold receives a new nonce.
    if ref is None:
        ref = hashlib.sha256(json.dumps([state.get("pilot"), aid, state.get("accounts", {}).get(str(aid))],
                                       sort_keys=True).encode()).hexdigest()[:32]
    # Old writers retain unknown keys. Bind the nonce to the persisted hold context.
    binding = [ref, state.get("pilot"), aid, state.get("accounts", {}).get(str(aid))]
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()[:32]


class Tuning:
    def __init__(self, ledger, group=None):
        self.ledger = ledger
        self.group = group

    def read(self):
        with self.ledger._db() as db:
            return self._read(db)

    def _read(self, db):
        root = self._read_site(db)
        if self.group is None:
            return root
        group = str(self.group)
        return root.get("group_tuning", {}).get(group, {
            "trial": None, "window": None, "accounts": {}, "holds": [], "paused": True,
            "control_version": root.get("retired_tuning_groups", {}).get(group, 0)})

    def _read_site(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS account_tuning_state (
            site TEXT PRIMARY KEY, state TEXT NOT NULL)""")
        result = db.execute("SELECT state FROM account_tuning_state WHERE site=?", (self.ledger.site,)).fetchone()
        if result is None:
            return {"trial": None, "window": None, "accounts": {}, "holds": []}
        return json.loads(result[0])

    def _save(self, db, state):
        if self.group is not None:
            root = self._read_site(db)
            root.setdefault("paused", False)
            root.setdefault("group_tuning", {})[str(self.group)] = state
            state = root
        elif not state.get("pilot") and ("manual_rests" in state or "manual_priorities" in state):
            # A manual-only first operation must not create an ambiguous handoff state.
            state.setdefault("paused", True)
        db.execute("""INSERT INTO account_tuning_state(site,state) VALUES(?,?)
            ON CONFLICT(site) DO UPDATE SET state=excluded.state""", (self.ledger.site, json.dumps(state)))

    @staticmethod
    def _journal_schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS tuning_journal (
            seq INTEGER PRIMARY KEY, site TEXT NOT NULL, ref TEXT NOT NULL, record TEXT NOT NULL,
            UNIQUE(site, ref))""")
        db.execute("CREATE INDEX IF NOT EXISTS tuning_by_site ON tuning_journal(site, seq)")

    def _record(self, db, ref, event):
        if self.group is not None:
            event = {**event, "profile_group": self.group}
        if event.get("kind") in ("missing_account", "manual_rest", "retire_group"):
            self._record_management_review(db, ref, event)
            return
        self._journal_schema(db)
        db.execute("""INSERT INTO tuning_journal(site,ref,record) VALUES(?,?,?)
            ON CONFLICT(site,ref) DO UPDATE SET record=excluded.record""",
                   (self.ledger.site, ref, json.dumps(event)))
        db.execute("""DELETE FROM tuning_journal WHERE site=? AND seq <= (
            SELECT seq FROM tuning_journal WHERE site=? ORDER BY seq DESC LIMIT 1 OFFSET ?)""",
                   (self.ledger.site, self.ledger.site, JOURNAL_LIMIT))

    def review_deleted_write(self, db, intent, audit):
        """Close the original dispatch journal entry without claiming that it succeeded."""
        self._journal_schema(db)
        ref = intent["id"]
        original = intent.get("event")
        if (not isinstance(original, dict) or original.get("kind") != "policy"
                or original.get("account_id") != audit["account_id"]
                or original.get("action") != intent["action"] or "verified_at" in original
                or "reviewed_at" in original):
            raise ValueError("原调参写入记录不完整，未结案")
        expected = dict(original)
        if "profile_group" in audit:
            expected["profile_group"] = audit["profile_group"]
        saved = db.execute("SELECT record FROM tuning_journal WHERE site=? AND ref=?",
                           (self.ledger.site, ref)).fetchone()
        if saved and json.loads(saved[0]) != expected:
            raise ValueError("原调参日志和操作回执不一致，未结案")
        # Very old writes can have aged out of the bounded journal. Their original event
        # is still present in the dispatch intent. Keep that evidence in the same transaction.
        self._record(db, ref, dict(expected, reviewed_at=audit["at"], reviewer=audit["actor"],
                                   review_reason="主站已明确确认账号删除，原写入结果未知"))

    @staticmethod
    def _review_schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS tuning_reviews (
            site TEXT, operation_id TEXT, account_id INTEGER, actor TEXT, reviewed_at REAL,
            record TEXT, PRIMARY KEY(site,operation_id))""")

    def _record_management_review(self, db, ref, event):
        # Older builds display every journal row as a tuning change.
        self._review_schema(db)
        record = {**event, "operation_id": ref}
        db.execute("INSERT INTO tuning_reviews VALUES(?,?,?,?,?,?)",
                   (self.ledger.site, ref, record.get("account_id"), record.get("reviewer", record["actor"]),
                    record["at"], json.dumps(record)))
        db.execute("""DELETE FROM tuning_reviews WHERE rowid IN (
            SELECT rowid FROM tuning_reviews WHERE site=?
            AND json_extract(record, '$.kind') IN ('missing_account', 'manual_rest', 'retire_group')
            ORDER BY rowid DESC LIMIT -1 OFFSET ?)""", (self.ledger.site, JOURNAL_LIMIT))

    def journal(self, page, *, priority_only=False, membership_only=False):
        # Filter before count and pagination. Other audit events remain in the same ledger.
        where = "site=? AND json_extract(record, '$.profile_group') IS ?"
        if priority_only:
            where += """ AND json_type(record, '$.previous.priority') = 'integer'
                         AND json_type(record, '$.target.priority') = 'integer'
                         AND json_extract(record, '$.previous.priority') != json_extract(record, '$.target.priority')"""
        elif membership_only:
            where += """ AND json_extract(record, '$.kind') = 'policy'
                         AND json_extract(record, '$.action') IN ('remove','return')"""
        with self.ledger._db() as db:
            self._journal_schema(db)
            self._review_schema(db)
            db.execute("BEGIN")
            args = (self.ledger.site, self.group)
            stream = "SELECT seq,record FROM tuning_journal WHERE " + where
            order = "seq DESC"
            if not (priority_only or membership_only):
                stream += """ UNION ALL SELECT 0,record FROM tuning_reviews
                    WHERE site=? AND json_extract(record, '$.profile_group') IS ?
                    AND json_extract(record, '$.kind') IN ('missing_account', 'manual_rest', 'retire_group')"""
                args += (self.ledger.site, self.group)
                order = "json_extract(record, '$.at') DESC, seq DESC"
            total = db.execute(f"SELECT COUNT(*) FROM ({stream})", args).fetchone()[0]
            page = max(1, min(page, (total + JOURNAL_PAGE_SIZE - 1) // JOURNAL_PAGE_SIZE))
            rows = db.execute(f"""SELECT record FROM ({stream})
                ORDER BY {order} LIMIT ? OFFSET ?""",
                              (*args, JOURNAL_PAGE_SIZE, (page - 1) * JOURNAL_PAGE_SIZE))
            return {"page": page, "total": total, "rows": [json.loads(row[0]) for row in rows]}

    def rest_history(self, page, kinds):
        """Snapshot active rests and verified returns together, before paging completed stays."""
        with self.ledger._db() as db:
            self._journal_schema(db)
            db.execute("BEGIN")
            state = self._read(db)
            events = db.execute("""SELECT record FROM tuning_journal WHERE site=?
                AND json_extract(record, '$.profile_group') IS ?
                AND json_extract(record, '$.kind')='policy'
                AND json_extract(record, '$.action') IN ('remove','return')
                AND json_type(record, '$.verified_at') IN ('integer','real')
                AND json_extract(record, '$.verified_at') > 0 ORDER BY seq""", (self.ledger.site, self.group)).fetchall()
        starts, completed = {}, []
        for raw, in events:
            event = json.loads(raw)
            if event.get("rest_kind") not in kinds:
                continue
            removed = event["action"] == "remove"
            due = event.get("rest_until" if removed else "scheduled_return")
            # Pre-upgrade returns did not carry a start time. Only use a matching
            # prior removal, never the rule-hit time or a guessed duration.
            key = (event["account_id"], event.get("original_group"), event["rest_kind"], due)
            if removed:
                if due:
                    starts[key] = event["verified_at"] if key not in starts else None
                continue
            start = starts.pop(key, None)
            if not event.get("rest_started_at") and start and start <= event["verified_at"]:
                event["rest_started_at"] = start
            completed.append({field: event[field] for field in (
                "at", "account_id", "rest_kind", "original_group", "rest_started_at",
                "scheduled_return", "verified_at", "manual", "external", "actor", "kept_disabled") if field in event})
        completed.sort(key=lambda row: row["verified_at"], reverse=True)
        total = len(completed)
        page = max(1, min(page, (total + JOURNAL_PAGE_SIZE - 1) // JOURNAL_PAGE_SIZE))
        offset = (page - 1) * JOURNAL_PAGE_SIZE
        return state, {"page": page, "total": total, "rows": completed[offset:offset + JOURNAL_PAGE_SIZE]}

    def save(self, state, *, event=None, discard=None):
        with self.ledger._db() as db:
            self._save(db, state)
            if discard:
                # The write provably never ran. Keep no journal row that would wait for a review.
                db.execute("DELETE FROM tuning_journal WHERE site=? AND ref=?", (self.ledger.site, discard))
            trial = state.get("trial")
            if trial and trial.get("event") and trial["phase"] == "review":
                record = {**trial["event"], "review_reason": state["accounts"][str(trial["id"])]["reason"]}
                self._record(db, trial["operation_id"], record)
            if event:
                self._record(db, *event)

    def set_running(self, running, version, actor, *, reset_events=False):
        """Under tuning_write_lock, reject stale controls even across a pause/resume pair."""
        state = self.read()
        current = not state.get("paused", False)
        if state.get("control_version", 0) != version or current == running:
            return False
        state.update(paused=not running, control_version=version + 1)
        stamp = time.time()
        if running:
            if reset_events:
                from account_policy import POLICY, fresh
                for key, node in state.get("event_policy", {}).items():
                    if "rest" in node and "intent" not in node:
                        node["policy"] = POLICY
                    elif "intent" not in node:
                        state["event_policy"][key] = fresh(stamp)
                        summary = state["accounts"].get(key, {})
                        for field in ("score", "waiting_503", "slow_count", "watch_until", "reason"):
                            summary.pop(field, None)
            # An old baseline cannot justify an automatic rollback after a long pause.
            self._expire(state, stamp, "暂停期间试点观察已超时，待人工核对")
        event = {"kind": "start" if running else "pause", "at": stamp, "actor": actor}
        self.save(state, event=(secrets.token_hex(16), event))
        return True

    @staticmethod
    def review_ticket(state):
        trial = state["trial"]
        if not trial or trial["phase"] not in ("unknown", "review"):
            return None
        # Existing ledgers predate operation IDs. Bind their review to the saved trial and window.
        summary = state["accounts"].get(str(trial["id"]), {})
        operation_id = trial.get("operation_id")
        if not operation_id:
            legacy = json.dumps([state["window"], trial], sort_keys=True).encode()
            operation_id = hashlib.sha256(legacy).hexdigest()[:32]
        return {"account_id": trial["id"], "operation_id": operation_id,
                "before": summary.get("previous", trial["before"]), "after": summary.get("target", trial["after"]),
                "phase": trial["phase"]}

    def close_review(self, account_id, operation_id, actor):
        state = self.read()
        ticket = self.review_ticket(state)
        if not ticket or (ticket["account_id"], ticket["operation_id"]) != (account_id, operation_id):
            return False
        event = state["trial"].get("event")
        state["trial"] = None
        self.mark_hold(state, account_id)
        summary = state["accounts"].setdefault(str(account_id), {})
        summary.update(pending=False, reason="人工已核对并结案，账号自动调参暂挂")
        with self.ledger._db() as db:
            self._review_schema(db)
            db.execute("INSERT INTO tuning_reviews VALUES(?,?,?,?,?,?)",
                       (self.ledger.site, operation_id, account_id, actor, time.time(), json.dumps(ticket)))
            self._save(db, state)
            if event:
                event.update(reviewed_at=time.time(), reviewer=actor)
                self._record(db, operation_id, event)
        return True

    @staticmethod
    def mark_hold(state, account_id, *, schedule=False):
        # Only a newly created scheduling hold can be released by the switch.
        # Unmarked (including legacy) holds and later reviews take precedence.
        if account_id not in state["holds"]:
            state["holds"].append(account_id)
            state.setdefault("hold_refs", {})[str(account_id)] = secrets.token_hex(16)
            if schedule:
                state.setdefault("schedule_holds", []).append(account_id)
        if not schedule:
            state.setdefault("hold_refs", {})[str(account_id)] = secrets.token_hex(16)
        if not schedule and account_id in state.get("schedule_holds", ()):
            state["schedule_holds"].remove(account_id)

    def hold(self, account_id, *, schedule=False):
        state = self.read()
        if account_id in state["holds"] and (schedule or account_id not in state.get("schedule_holds", ())):
            return
        self.mark_hold(state, account_id, schedule=schedule)
        self.save(state)

    def resume(self, account_id, live):
        state = self.read()
        if not self._resume(state, account_id, live, "人工解除自动调参暂挂"):
            return False
        self.save(state)
        return True

    def resume_scheduled(self, db, account_id, live):
        """Called inside the verified schedule receipt transaction."""
        state = self._read(db)
        if account_id not in state.get("schedule_holds", ()) or account_id not in state["holds"]:
            return False
        if not self._resume(state, account_id, live, "调度已开启，自动解除调度暂挂"):
            return False
        self._save(db, state)
        return True

    @staticmethod
    def _resume(state, account_id, live, reason):
        trial = state["trial"]
        node = state.get("event_policy", {}).get(str(account_id))
        if (trial and trial["id"] == account_id) or (node and "intent" in node):
            return False
        summary = state["accounts"].setdefault(str(account_id), {})
        stamp = time.time()
        if account_id in state["holds"]:
            if node and "rest" not in node:
                node.update(since=stamp, cursor=stamp, changed=stamp, hour=stamp, slow=[], seen={})
                node.pop("deferred", None)
                node.pop("tps_slow_at", None)
                node.pop("score", None)
                summary.pop("score", None)
                summary["waiting_503"] = False
            state["holds"].remove(account_id)
            state.get("hold_refs", {}).pop(str(account_id), None)
        if account_id in state.get("schedule_holds", ()):
            state["schedule_holds"].remove(account_id)
        summary.update(reason=reason, current=live, verified_at=stamp, pending=False)
        return True

    @staticmethod
    def _expire(state, stamp, reason):
        trial = state["trial"]
        if trial and trial["phase"] == "observing" and stamp >= trial["applied_at"] + TRIAL_TIMEOUT + LAG:
            trial["phase"] = "review"
            state["accounts"][str(trial["id"])].update(reason=reason, pending=True)
            return True
        return False

    def expire_unobserved_trial(self, stamp):
        state = self.read()
        if self._expire(state, stamp, "试点回读采样无法完成，待人工核对"):
            self.save(state)

    def dispatch(self, backend, state, trial, desired, final_phase):
        account_id = trial["id"]
        trial["phase"] = "unknown"
        trial["operation_id"] = secrets.token_hex(16)
        state["trial"] = trial
        summary = state["accounts"][str(account_id)]
        action = "恢复调参前参数" if final_phase == "restored" else "应用自动调参"
        summary.update(reason=f"{action}结果待核对", pending=True,
                       target=desired, previous=trial["after"] if final_phase == "restored" else trial["before"])
        # Only normalized parameters and aggregate evidence belong in the log.
        # Commit the intent with the trial; readback updates the same row.
        event = trial["event"] = {
            "at": backend.now(), "account_id": str(account_id),
            "kind": "restore" if final_phase == "restored" else "adjust",
            "previous": summary["previous"], "target": desired,
            "decision": summary.get("decision"), "sample": summary.get("sample"),
            "window": summary.get("window"),
        }
        self.save(state, event=(trial["operation_id"], event))
        # A timeout may have applied the change. Only an authoritative read
        # that shows the desired values may clear this pending state.
        changed = {key: value for key, value in desired.items() if value != summary["previous"][key]}
        backend.write(account_id, changed)
        if parameters(backend.detail(account_id)) != desired:
            return
        verified_at = backend.now()
        summary.update(current=desired, verified_at=verified_at, reason=action, pending=False, changed_at=verified_at)
        if final_phase == "restored":
            self.mark_hold(state, account_id)
            state["trial"] = None
        else:
            trial.update(phase=final_phase, applied_at=backend.now())
        event["verified_at"] = verified_at
        self.save(state, event=(trial["operation_id"], event))

    def step(self, backend, end, windows, pilot, groups):
        """Called with Monitor mutation serialization after reading closed-window samples."""
        state = self.read()
        if state.get("paused"):
            return
        trial = state["trial"]
        if trial:
            if trial["phase"] != "observing":
                return
            account_id = trial["id"]
            # Evaluate the first complete, aligned window after the write.
            if end - WINDOW < trial["applied_at"]:
                return
            summary = state["accounts"][str(account_id)]
            live = backend.detail(account_id)
            if (account_id in state["holds"] or account_id not in pilot or parameters(live) != trial["after"]
                    or not backend.in_scope(live, groups) or set(backend.groups(live)) != set(map(int, trial["baseline"]))):
                summary.update(reason="账号已暂停、移出试点或被人工修改，已停止自动调参", pending=False)
                self.mark_hold(state, account_id)
                state["trial"] = None
                self.save(state)
                return
            observed = backend.group_metrics(end, tuple(map(int, trial["baseline"])))
            verdicts = [group_regression(before, observed[group]) for group, before in trial["baseline"].items()]
            if True in verdicts:
                if not backend.safe_change(account_id, live, trial["before"], groups, restoring=True):
                    summary.update(reason="试点指标恶化，恢复前无法核实当前容量或状态", pending=True)
                    trial["phase"] = "review"
                    self.save(state)
                    return
                self.dispatch(backend, state, trial, trial["before"], "restored")
            elif None not in verdicts:
                summary.update(reason="自动调参已通过试点窗口观察", pending=False)
                state["trial"] = None
                state["window"] = end
                self.save(state)
            elif end >= trial["applied_at"] + TRIAL_TIMEOUT:
                summary.update(reason="试点样本不足以确认效果，待人工核对", pending=True)
                trial["phase"] = "review"
                self.save(state)
            return
        if state["window"] == end:
            return
        older, recent = windows
        state["accounts"] = {key: value for key, value in state["accounts"].items() if int(key) in pilot}
        state["window"] = end
        candidates = []
        for account_id in sorted(pilot):
            sample = recent[account_id]
            current = state["accounts"].setdefault(str(account_id), {})
            current.update(sample=sample, window=end)
            if account_id in state["holds"]:
                current["reason"] = "自动调参已暂挂，等待人工恢复"
            elif band(sample) in ("severe", "reduce", "stable"):
                candidates.append(({"severe": 0, "reduce": 1, "stable": 2}[band(sample)], account_id))
                current["reason"] = "等待两个窗口达到调参条件"
            else:
                current["reason"] = "样本不足或尚未达到调参条件"
        for _, account_id in sorted(candidates):
            summary = state["accounts"][str(account_id)]
            live = backend.detail(account_id)
            current = parameters(live)
            summary.update(current=current, verified_at=backend.now())
            if not current or not backend.in_scope(live, groups):
                summary["reason"] = "账号已暂停或不在完整试点范围"
                continue
            desired = proposal(older[account_id], recent[account_id], current)
            if desired is None:
                continue
            baseline = backend.group_metrics(end, sorted(backend.groups(live)))
            if any(item["requests"] < MIN_GROUP_REQUESTS or item["p95"] is None for item in baseline.values()):
                summary["reason"] = "试点分组的请求结果或延迟样本不足"
                continue
            if not backend.safe_change(account_id, live, desired, groups):
                summary["reason"] = "未通过完整分组、当前参数或逐模型备用容量核对"
                continue
            summary["decision"] = band(recent[account_id])
            trial = {"id": account_id, "before": current, "after": desired, "baseline": baseline}
            self.dispatch(backend, state, trial, desired, "observing")
            return
        self.save(state)


def closed_window(stamp):
    return int(stamp - LAG) // WINDOW * WINDOW


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc)
