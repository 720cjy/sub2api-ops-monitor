"""Every account, inside or outside a tuning roster, must be manageable or say exactly why not."""
import copy
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import account_monitor
import account_policy
import app
import test_account_policy
from test_account_monitor_e2e import (FixtureHandler, IDENTITY, SyntheticAPI, account_write_headers, fetch,
                                      running_monitor)

FULL = "adm_sc_" + "d" * 24 + "_" + "e" * 64
MODELS = {"model_mapping": {"m": "m"}}


def site_accounts():
    """79 accounts shaped like a real pool: 28 in one group, 51 in none, some paused or failed."""
    rows = {}
    for aid in range(1, 80):
        grouped = aid <= 28
        rows[aid] = dict(id=aid, name=f"Fixture {aid}", platform="openai", type="oauth", concurrency=1, priority=1,
                         schedulable=aid <= 26 or 29 <= aid <= 39, status="error" if aid >= 66 else "active",
                         groups=[{"id": 19, "name": "Pool"}] if grouped else [], credentials=copy.deepcopy(MODELS),
                         updated_at="2026-12-20T01:00:00Z", last_used_at=None, extra={}, expires_at=None)
        if grouped:
            rows[aid].update(group_ids=[19], account_groups=[{"group_id": 19, "priority": 1}])
        else:
            rows[aid].pop("groups")
    return rows


class SiteHandler(FixtureHandler):
    def result(self, path, q):
        server = self.server
        if path == "accounts":
            items = [row for row in server.rows.values()
                     if "group" not in q or int(q["group"][0]) in row.get("group_ids", [])]
            return 200, dict(items=copy.deepcopy(items), page=1, pages=1, total=len(items))
        if path.startswith("accounts/") and path[9:].isdigit():
            row = server.rows.get(int(path[9:]))
            if row and row["id"] in server.busy:
                server.touch(row, traffic=True)
            return (200, copy.deepcopy(row)) if row else (404, {"reason": "ACCOUNT_NOT_FOUND"})
        if path == "groups":
            items = [dict(id=19, name="Pool", platform="openai", status="active"),
                     dict(id=28, name="Other", platform="openai", status="active"),
                     dict(id=30, name="Wrong platform", platform="anthropic", status="active"),
                     dict(id=31, name="Stopped", platform="openai", status="inactive")]
            return 200, dict(items=items, page=1, pages=1, total=4)
        return super().result(path, q)

    def change(self, aid, body):
        row = self.server.rows[aid]
        self.server.write_log.append((aid, body))
        if self.server.refuse:
            return self.respond({}, self.server.refuse)
        if "group_ids" in body:
            row.update(group_ids=body["group_ids"], groups=[{"id": g, "name": f"G{g}"} for g in body["group_ids"]],
                       account_groups=[{"group_id": g, "priority": n + 1} for n, g in enumerate(body["group_ids"])])
        else:
            row.update(body)
        self.server.touch(row)
        return self.respond(copy.deepcopy(row))

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            return self.change(int(self.path.rsplit("/", 1)[1]), body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            return self.change(int(self.path.split("/")[-2]), body)


class SiteAPI(SyntheticAPI):
    def __init__(self, rows):
        super().__init__(FULL)
        self.RequestHandlerClass = SiteHandler
        self.rows, self.busy, self.refuse, self.clock = rows, set(), 0, 0

    def touch(self, row, traffic=False):
        self.clock += 1
        stamp = (datetime(2026, 12, 21, tzinfo=timezone.utc) + timedelta(seconds=self.clock)).isoformat()
        row["updated_at"] = stamp
        if traffic:
            row["last_used_at"] = stamp


@contextmanager
def site(rows=None, **options):
    with SiteAPI(rows or site_accounts()) as upstream:
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            options = dict(dict(manual_priority=True, manual_rest_enabled=True), **options)
            with running_monitor(upstream=upstream, overload=False, scheduling=True, reset_cards=True,
                                 scheduling_operators=IDENTITY["X-Ops-Operator"],
                                 reset_card_operators=IDENTITY["X-Ops-Operator"], tuning_accounts="all",
                                 full_admin=True, **options) as (base, _):
                yield base, upstream, account_write_headers(base)
        finally:
            upstream.shutdown()
            thread.join(3)


class SiteManagement(unittest.TestCase):
    def post(self, base, headers, path, body):
        status, _, raw = fetch(base + "/api/" + path, headers=headers, data=body)
        return status, json.loads(raw)

    def edit(self, base, headers, aid, **change):
        path = f"accounts/{aid}/site-priority"
        status, current = self.post(base, headers, path, {"action": "inspect"})
        self.assertEqual(status, 200, (aid, current))
        return self.post(base, headers, path, dict(action="change", ref=current["ref"], **change))

    def rest(self, base, headers, aid, action="start", **fields):
        path = f"accounts/{aid}/manual-rest"
        status, current = self.post(base, headers, path, {"action": "inspect"})
        self.assertEqual(status, 200, (aid, current))
        if action == "start":
            fields = dict(minutes=30, reason="maintenance")
        return self.post(base, headers, path, dict(action=action, ref=current["ref"], **fields))

    def test_operator_can_use_every_control_on_all_accounts(self):
        with site() as (base, upstream, headers):
            # Two standing members let every account join and leave the second group.
            for aid in (101, 102):
                upstream.rows[aid] = dict(copy.deepcopy(upstream.rows[1]), id=aid, group_ids=[28],
                                          groups=[{"id": 28, "name": "Other"}],
                                          account_groups=[{"group_id": 28, "priority": 1}])
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
            self.assertGreaterEqual(len(view["accounts"]), 79)
            self.assertEqual({row["groups_scope"] for row in view["accounts"]}, {"full"})
            for flag in ("scheduling", "manual_priority", "manual_rest", "manual_config"):
                self.assertTrue(view[flag + "_enabled"], flag)
            for field in ("scheduling_readonly_reason", "manual_priority_reason", "manual_rest_reason",
                          "manual_config_reason"):
                self.assertFalse(view[field], field)
            # A third of production accounts receive traffic between the read and the write.
            upstream.busy = set(range(1, 27, 3))
            refused, done = [], Counter()
            for aid in range(1, 80):
                original = copy.deepcopy(upstream.rows[aid])
                groups = original.get("group_ids", [])
                steps = [(self.edit, dict(concurrency=3)), (self.edit, dict(concurrency=1)),
                         (self.edit, dict(priority=2)), (self.edit, dict(priority=1)),
                         (self.edit, dict(group_ids=sorted({*groups, 28}))), (self.edit, dict(group_ids=groups))]
                if original["schedulable"] and original["status"] == "active":
                    steps += [(self.rest, {}), (self.rest, dict(action="restore"))]
                for run, options in steps:
                    status, reply = run(base, headers, aid, **options)
                    done[status] += 1
                    if status != 200:
                        refused.append((aid, options, reply.get("error")))
                flag = original["schedulable"]
                for desired in (not flag, flag):
                    status, reply = self.post(base, headers, f"accounts/{aid}/schedulable",
                                              dict(schedulable=desired, expected=not desired))
                    done[status] += 1
                    if status != 200:
                        refused.append((aid, "switch", reply.get("error")))
                for field in ("priority", "concurrency", "schedulable"):
                    self.assertEqual(upstream.rows[aid][field], original[field], (aid, field))
                self.assertEqual(upstream.rows[aid].get("group_ids", []), groups)
            self.assertEqual(refused, [])
            self.assertEqual(set(done), {200})
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
            self.assertEqual(view["schedule_review_accounts"], [])

    def test_twenty_switches_do_not_lock_the_remaining_accounts(self):
        with site() as (base, upstream, headers):
            fetch(base + "/api/accounts", headers=headers)  # The cached directory predates the changes.
            for aid in range(29, 39):
                self.assertEqual(self.post(base, headers, f"accounts/{aid}/schedulable",
                                           dict(schedulable=False, expected=True))[0], 200)
            for aid in range(40, 50):
                self.assertEqual(self.post(base, headers, f"accounts/{aid}/schedulable",
                                           dict(schedulable=True, expected=False))[0], 200)
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
            self.assertEqual(view["schedule_review_accounts"], [])
            self.assertFalse(view["private_access_partial"])

    def test_overview_includes_accounts_without_a_group(self):
        with site() as (base, upstream, headers):
            groups = json.loads(fetch(base + "/api/management/overview", headers=headers)[2])["groups"]
            loose = next(group for group in groups if group["id"] is None)
            # The fixture reports no availability for these accounts, so open ones stay unknown.
            self.assertEqual({k: loose.get(k) for k in ("total", "disabled", "unknown", "unavailable")},
                             dict(total=51, disabled=40, unknown=11, unavailable=None))
            self.assertEqual(sum(group["total"] for group in groups), 79)

    def test_last_healthy_member_cannot_leave_its_group(self):
        with site() as (base, upstream, headers):
            self.assertEqual(self.edit(base, headers, 40, group_ids=[28])[0], 200)
            self.assertEqual(self.post(base, headers, "accounts/40/schedulable",
                                       dict(schedulable=True, expected=False))[0], 200)
            status, reply = self.edit(base, headers, 40, group_ids=[])
            self.assertEqual(status, 409)
            self.assertIn("#28", reply["error"])
            self.assertEqual(upstream.rows[40]["group_ids"], [28])

    def test_viewer_is_refused_and_disabled_controls_name_the_setting(self):
        with site(manual_priority=False, manual_rest_enabled=False) as (base, upstream, headers):
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
            self.assertIn("OPS_ACCOUNT_MANUAL_PRIORITY_ENABLED", view["manual_priority_reason"])
            self.assertIn("OPS_ACCOUNT_MANUAL_REST_ENABLED", view["manual_rest_reason"])
            viewer = {**headers, "X-Ops-Operator": "viewer"}
            view = json.loads(fetch(base + "/api/accounts", headers=viewer)[2])
            self.assertIn("当前登录身份", view["manual_priority_reason"])
            for path, body in (("site-priority", {"action": "inspect"}), ("manual-rest", {"action": "inspect"}),
                               ("tuning/hold", {})):
                self.assertEqual(self.post(base, viewer, "accounts/1/" + path, body)[0], 403, path)
            self.assertFalse(upstream.write_log)

    def test_invalid_stale_unsafe_and_refused_changes_leave_the_account_alone(self):
        with site() as (base, upstream, headers):
            path = "accounts/1/site-priority"
            ref = self.post(base, headers, path, {"action": "inspect"})[1]["ref"]
            for bad in (dict(concurrency=0), dict(concurrency=True), dict(concurrency=1001), dict(group_ids=[19, 19]),
                        dict(group_ids=["19"]), dict(priority=-1), dict(priority=2, concurrency=2), {}):
                self.assertEqual(self.post(base, headers, path, dict(action="change", ref=ref, **bad))[0], 400, bad)
            for gid in (30, 31, 99):
                status, reply = self.edit(base, headers, 40, group_ids=[gid])
                self.assertEqual(status, 409)
                self.assertIn(f"#{gid}", reply["error"])
            upstream.rows[1]["concurrency"] = 5
            self.assertEqual(self.post(base, headers, path, dict(action="change", ref=ref, concurrency=2))[0], 409)
            for aid in range(2, 27):
                upstream.rows[aid]["schedulable"] = False
            status, reply = self.edit(base, headers, 1, group_ids=[])
            self.assertEqual(status, 409)
            self.assertIn("备用账号", reply["error"])
            self.assertFalse(upstream.write_log)
            upstream.refuse = 422
            self.assertEqual(self.edit(base, headers, 40, group_ids=[28])[0], 409)
            upstream.refuse = 0
            # A definitive refusal leaves no receipt behind, so the next attempt works.
            self.assertEqual(self.edit(base, headers, 40, group_ids=[28])[0], 200)

    def test_lost_response_is_settled_by_reading_and_never_resent(self):
        with site() as (base, upstream, headers):
            upstream.refuse = 503
            status, reply = self.edit(base, headers, 40, concurrency=4)
            self.assertEqual((status, reply["outcome"]), (409, "pending"))
            upstream.refuse = 0
            path = "accounts/40/site-priority"
            pending = self.post(base, headers, path, {"action": "inspect"})[1]
            self.assertEqual((pending["pending_field"], pending["pending_target"]), ("concurrency", 4))
            upstream.rows[40]["concurrency"] = 4
            status, reply = self.post(base, headers, path, dict(action="verify", operation_id=pending["operation_id"]))
            self.assertEqual((status, reply["concurrency"]), (200, 4))
            self.assertEqual(len(upstream.write_log), 1)

    def test_whole_group_preview_explains_every_exclusion_and_hold_keeps_traffic(self):
        rows = site_accounts()
        rows[1]["group_ids"] = [19, 28]
        rows[2]["priority"] = 7
        rows[3]["credentials"] = {}
        with site(rows) as (base, upstream, headers):
            status = json.loads(fetch(base + "/api/status", headers=headers)[2])["tuning"]
            body = dict(group_id=19, version=status["version"], key_ref=status["key_ref"])
            code, plain = self.post(base, headers, "tuning/all/preview", body)
            self.assertEqual((code, set(plain)), (200, {"eligible", "excluded"}))
            code, preview = self.post(base, headers, "tuning/all/preview", dict(body, explain=True))
            self.assertEqual(preview["excluded"], [1, 2, 3])
            reasons = preview["excluded_reasons"]
            self.assertIn("#28", reasons["1"])
            self.assertIn("优先级 7", reasons["2"])
            self.assertIn("模型映射", reasons["3"])
            started = self.post(base, headers, "tuning/all/start", dict(
                body, members=preview["eligible"], rules=dict(ttft=False, breaker=False, tps=False), auto_enroll=True))
            self.assertEqual(started[0], 200, started)
            self.assertEqual(self.post(base, headers, "accounts/9/tuning/hold", {})[0], 200)
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])["accounts"]
            row = next(row for row in view if row["id"] == 9)
            self.assertTrue(row["tuning"]["hold"] and row["schedulable"])
            self.assertFalse(upstream.write_log)


class Paging(unittest.TestCase):
    def test_busy_day_is_split_until_complete(self):
        base = datetime.now().astimezone() - timedelta(hours=1)
        records = [dict(id=n, created_at=(base - timedelta(seconds=20 * n)).isoformat(), kind="success")
                   for n in range(3000)]

        def get(client, path, query=None, **kwargs):
            if path != app.ENDPOINTS["logs"]:
                return dict(items=[], page=1, pages=1, total=0)
            begin, stop = (app.parse_time(query[key]) for key in ("start_time", "end_time"))
            found = [r for r in records if begin <= app.parse_time(r["created_at"]) <= stop]
            number = int(query["page"])
            return dict(items=found[(number-1)*100:number*100], page=number, page_size=100, total=len(found),
                        pages=max(1, -(-len(found) // 100)))

        for limit, state in ((10, "ok"), (1, "partial")):
            store = app.Store()
            with (self.subTest(limit=limit), patch.object(app.Client, "get", get), patch.object(app, "HISTORY_DAYS", 1),
                  patch.object(app, "BASE_URL", "https://example.invalid"),
                  patch.object(app, "MAX_API_PAGES", limit), patch.object(app, "DATA_RETENTION_HOURS", 24)):
                store._load_history()
                self.assertEqual(store.value["history"]["state"], state)
                kept = len(store.value["request_logs"])
                self.assertEqual(kept, 3000) if state == "ok" else self.assertGreater(kept, 1000)


class CarriedRests(test_account_policy.Integration):
    def test_whole_group_start_keeps_existing_rest_and_deadline(self):
        self.enroll_all(4)
        self.samples = {1: [test_account_policy.ev(self.tm + 1)]}
        self.tm += 70
        app.tuning_cycle(self.tm)
        rest = self.tuner.read()["event_policy"]["1"]["rest"]
        version = self.tuner.read()["control_version"]
        self.assertFalse(app.change_tuning(False, version, "operator", None))
        self.permitted.add(5)
        self.rows[5] = dict(self.original, id=5)
        rules = dict(ttft=False, breaker=False)
        self.assertEqual(app.full_scope(19, version + 1, "operator", app.writer_ref(), [2, 3, 4, 5], rules), ("", {}))
        state = self.tuner.read()
        self.assertEqual(state["pilot"]["members"], [1, 2, 3, 4, 5])
        self.assertEqual(state["event_policy"]["1"]["rest"], rest)
        self.samples = {}
        self.tm = rest["until"] + 1
        app.tuning_cycle(self.tm)
        self.assertEqual(self.rows[1]["group_ids"], [19])


# Only run the test defined here, not the inherited suite.
for name in dir(test_account_policy.Integration):
    if name.startswith("test_"):
        setattr(CarriedRests, name, None)


if __name__ == "__main__":
    unittest.main()
