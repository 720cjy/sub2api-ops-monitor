"""Synthetic coverage for the priority journal and the latest-request read model."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import account_monitor
import account_tuning
import app
import quality
from test_account_monitor_e2e import fetch, running_monitor, IDENTITY


def example(n, **updates):
    return dict({"id": n, "ts": n, "request_id": "req-" + str(n), "status": "success",
                 "account_id": 7, "group_id": 19, "output_tokens": n, "duration_ms": 1000,
                 "first_token_ms": 300, "model": "m"}, **updates)


def directory():
    return {"7": {"name": "Seven", "groups": {"19": "Visible"}},
            "8": {"name": "Eight", "groups": {}}}


class RecentTPS(unittest.TestCase):
    def test_directory_fields_do_not_infer_off_or_priority_from_bad_data(self):
        for priority, flag in [(None, None), (-1, 1), (True, 0), ("4", "false"), (2**53, [])]:
            accounts = app.quality_sampler.directory(
                {"7": dict(priority=priority, schedulable=flag)}, {}, complete=True, now=10,
                available=lambda *_: True, models=lambda _: [], groups=lambda _: [])
            row, = quality.recent_tps([], accounts, 0, 10)
            self.assertIsNone(row["schedulable"])
            self.assertIsNone(row["priority"])

    def test_schedule_ledger_failure_leaves_tps_visible_but_read_only(self):
        view = dict(rows=[dict(id="7", priority=1, schedulable=True)], directory_updated_at=100)
        with patch.object(app, "schedule_readonly_reason", return_value=""), \
                patch.object(app.schedule_journal, "changes", side_effect=OSError("unavailable")):
            app.recent_tps_controls(view, "operator")
        self.assertFalse(view["scheduling_enabled"])
        self.assertIn("调度记录", view["scheduling_readonly_reason"])
        self.assertEqual(view["rows"][0]["priority"], 1)

    def test_receipt_check_prioritizes_pending_and_rechecks_directory_visibility(self):
        store = app.Store()
        for key in ("usage", "accounts"):
            store.value["sources"][key] = dict(state="ok", updated_at=app.now())
        store.quality_sampler.accounts = directory()
        changes = {7: {"schedulable": True}, 8: {"schedule_operation_id": "a"*32}}

        def check(ids):
            self.assertEqual(list(ids), [8, 7])
            self.assertFalse(store.lock.locked() or store.quality_lock.locked())
            store.value["sources"]["accounts"] = {"state": "error"}
            return {8:"visible", 7:"visible"}, {7:{"schedulable":True}}

        with patch.object(app, "schedule_readonly_reason", return_value=""), \
                patch.object(app.schedule_journal, "changes", return_value=changes), \
                patch.object(account_monitor, "receipt_access", side_effect=check) as access:
            result = store.recent_tps_snapshot("operator")
        access.assert_called_once()
        self.assertIn("error", result)
        self.assertNotIn("rows", result)

    def test_last_ten_before_validation_and_dedup(self):
        logs = [example(i) for i in range(1, 11)]
        logs += [example(11, duration_ms=0), example(20, request_id="req-10", output_tokens=20)]
        logs += [example(25, account_id=42), example(26, group_id=42), example(27, status="error"),
                 example(31), example(28, ts=None), example(29, ts=-1)]
        for items in (logs, reversed(logs)):
            row, empty = quality.recent_tps(items, directory(), 0, 30)
            self.assertEqual([s["at"] for s in row["samples"]], [20, 11, *range(9, 1, -1)])
            self.assertEqual((row["valid"], row["slow"]), (9, 8))
            self.assertAlmostEqual(row["average_tps"], (20 + sum(range(2, 10))) / 9)
            self.assertIsNone(row["samples"][1]["tps"])
            self.assertEqual(empty["samples"], [])
            self.assertIsNone(empty["average_tps"])

    def test_arithmetic_mean_short_reply_threshold_and_tie(self):
        logs = [example(2, output_tokens=1, duration_ms=50, first_token_ms=10, request_id=None),
                example(10, ts=2, output_tokens=120, duration_ms=3000, request_id=None),
                example(3, output_tokens=1, duration_ms=100, first_token_ms=120)]
        row = quality.recent_tps(logs, directory(), 2, 3)[0]
        self.assertEqual([s["tps"] for s in row["samples"]], [10, 40, 20])
        self.assertAlmostEqual(row["average_tps"], 70 / 3)
        self.assertEqual(row["average_first_ms"], 155)
        self.assertEqual(row["slow"], 1)

    def test_invalid_values_are_not_zeroes(self):
        values = [None, "bad", 0, -3, float("nan"), float("inf"), 10**500, True, {}]
        rows = [example(n, duration_ms=value) for n, value in enumerate(values, 1)]
        row = quality.recent_tps(rows, directory(), 0, 20)[0]
        self.assertEqual((row["valid"], row["slow"], row["average_tps"]), (0, 0, None))
        self.assertEqual(len(row["samples"]), len(values))
        json.dumps(row, allow_nan=False)

    def test_snapshot_minimizes_data_and_hides_stale_results(self):
        store = app.Store()
        self.assertIn("error", store.recent_tps_snapshot())
        for key in ("usage", "accounts"):
            store.value["sources"][key] = dict(state="ok", updated_at=app.now())
        store.quality_sampler.accounts = directory()
        store.value["usage_logs"] = [app.normalize_usage(dict(example(30), created_at=app.now(),
                                                    model="private@example.org", api_key="hidden"))]
        with patch.object(app, "Client", side_effect=AssertionError("unexpected upstream call")):
            data = store.recent_tps_snapshot()
        self.assertFalse(data["complete"])
        self.assertEqual(data["rows"][0]["average_tps"], 30)
        self.assertNotRegex(json.dumps(data), r"req-30|private|hidden|request_id|api_key")
        store.value["sources"]["usage"]["updated_at"] = "2000-01-01T00:00:00Z"
        self.assertIn("error", store.recent_tps_snapshot())
        store.value["sources"]["usage"]["updated_at"] = app.now()

        def change_visibility(*_):
            store.value["sources"]["accounts"] = {"state": "error"}
            return [{"name": "hidden"}]

        with patch.object(quality, "recent_tps", side_effect=change_visibility):
            self.assertNotIn("rows", store.recent_tps_snapshot())
        self.assertNotIn("rows", store.recent_tps_snapshot())

    def test_priority_filter_before_paging(self):
        with tempfile.TemporaryDirectory() as folder:
            tuner = account_tuning.Tuning(account_monitor.ResetCardActions(Path(folder) / "db", "test"))
            state = tuner.read()
            for n in range(23):
                for name, item in (("pause", {}), ("adjust", {"priority": 3}), ("restore", {"priority": 1})):
                    event = dict(kind=name, at=n, previous=dict(priority=3, concurrency=2),
                                 target=dict(concurrency=1, **item))
                    tuner.save(state, event=(name + str(n), event))
            self.assertEqual(tuner.journal(1)["total"], 69)
            first = tuner.journal(1, priority_only=True)
            self.assertEqual((first["total"], len(first["rows"])), (23, 20))
            last = tuner.journal(99, priority_only=True)
            self.assertEqual(last["page"], 2)
            self.assertEqual([r["at"] for r in last["rows"]], [2, 1, 0])
            self.assertEqual(tuner.read(), state)

    def test_dashboard_views_require_monitor_identity(self):
        with running_monitor(overload=False) as (base, _):
            tps = base + "/api/quality?view=recent-tps"
            logs = base + "/api/tuning/logs?kind=priority"
            for url in (tps, logs):
                self.assertEqual(fetch(url)[0], 403)
            self.assertEqual(fetch(logs + "&kind=all", headers=IDENTITY)[0], 400)
            self.assertEqual(json.loads(fetch(logs, headers=IDENTITY)[2])["total"], 0)
            for _ in range(25):
                status, _, raw = fetch(tps, headers=IDENTITY)
                if status == 200:
                    break
                time.sleep(.1)
            self.assertEqual(status, 200, raw[:100])
            self.assertIn("rows", json.loads(raw))
