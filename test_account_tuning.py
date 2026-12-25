import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import account_monitor
import account_tuning as tuning
import app


HEALTHY = {"success": 600, "failed": 0, "overloaded": 0}
OVERLOADED = {"success": 600, "failed": 90, "overloaded": 87}
HEALTHY_GROUP = {"requests": 690, "failures": 6, "p95": 200, "queue_p95": 50}
WINDOW = tuning.WINDOW


class TuningTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.ledger = account_monitor.ResetCardActions(Path(directory) / "state.sqlite3", "test")
        self.tuner = tuning.Tuning(self.ledger)
        self.end = 3 * WINDOW
        self.clock = self.end + 120
        self.settings = {"concurrency": 4, "priority": 2}
        self.pilot, self.groups = {21}, {19}
        self.backend = Mock()
        self.backend.detail.side_effect = lambda _: {"id": 21, **self.settings}
        self.backend.in_scope.return_value = True
        self.backend.groups.return_value = [19]
        self.backend.group_metrics.return_value = {"19": HEALTHY_GROUP}
        self.backend.safe_change.return_value = True
        self.backend.write.side_effect = lambda _, values: self.settings.update(values)
        self.backend.now.side_effect = lambda: self.clock

    def trial(self, sample=OVERLOADED):
        self.tuner.step(self.backend, self.end, ({21: sample}, {21: sample}), self.pilot, self.groups)

    def verify_trial(self, metrics=HEALTHY_GROUP):
        self.backend.group_metrics.return_value = {"19": metrics}
        self.clock += 2 * WINDOW
        self.tuner.step(self.backend, self.end + 2 * WINDOW, (), self.pilot, self.groups)

    def test_applies_parameters_and_restores_degraded_trial_once(self):
        self.trial()
        self.assertEqual(self.settings, {"concurrency": 2, "priority": 3})
        self.assertEqual(self.tuner.read()["trial"]["phase"], "observing")
        self.verify_trial(dict(HEALTHY_GROUP, failures=30))
        self.assertEqual(self.settings, {"concurrency": 4, "priority": 2})
        self.assertEqual(self.tuner.read()["holds"], [21])
        self.assertIsNone(self.tuner.read()["trial"])
        self.trial()
        self.assertEqual(self.backend.write.call_count, 2)
        log = tuning.Tuning(self.ledger).journal(1)
        self.assertEqual(log["total"], 2)
        revert, change = log["rows"]
        self.assertEqual([revert["kind"], change["kind"]], ["restore", "adjust"])
        self.assertEqual(change["previous"], revert["target"])
        self.assertEqual(change["target"], revert["previous"])
        self.assertEqual(change["sample"], OVERLOADED)
        self.assertEqual(change["decision"], "severe")
        self.assertEqual(change["verified_at"], self.end + 120)
        self.assertEqual(revert["verified_at"], self.clock)

    def test_rest_history_pairs_exact_legacy_events_before_paging_and_skips_unverified_writes(self):
        state = self.tuner.read()
        kind = "tps_slow_10m"
        def record(ref, action, at, **values):
            event = dict(kind="policy", account_id="21", original_group=19, rest_kind=kind,
                         at=at, action=action, verified_at=at, **values)
            self.tuner.save(state, event=(ref, event))
        record("remove1","remove",10,rest_until=610)
        record("return1","return",25,scheduled_return=610,manual=True)
        record("remove2","remove",50,rest_until=650)
        record("return2","return",650,scheduled_return=650)
        record("unmatched","return",800,scheduled_return=801)
        record("standalone","return",900,scheduled_return=920,rest_started_at=320)
        record("pending","return",None,scheduled_return=1000)
        with patch.object(tuning, "JOURNAL_PAGE_SIZE", 2):
            _, first = self.tuner.rest_history(1, [kind])
            self.assertEqual(first["total"], 4)
            self.assertEqual(first["rows"][0]["rest_started_at"],320)
            self.assertNotIn("rest_started_at",first["rows"][1])
            _, last = self.tuner.rest_history(99, [kind])
            self.assertEqual(last["page"], 2)
            self.assertEqual([r["rest_started_at"] for r in last["rows"]], [50,10])
            self.assertTrue(last["rows"][1]["manual"])
            self.assertEqual(self.tuner.rest_history(1, ["503_exact_overload"])[1]["total"],0)

    def test_priority_distribution_counts_only_enabled_accounts_in_numeric_order(self):
        rows = [{"schedulable": True, "priority": p} for p in (10, 2, 0, 2, True, -5, "3")]
        rows.append({"schedulable": True})
        rows.extend({"priority": 2, "schedulable": state} for state in (False, None, 1, "true"))
        rows.append({"priority": 10})
        result = app.priority_distribution(rows)
        self.assertEqual(result, [{"priority": 0, "count": 1}, {"priority": 2, "count": 2},
                                  {"priority": 10, "count": 1}, {"priority": None, "count": 4}])

    def test_journal_is_bounded_paged_and_site_specific(self):
        with patch.object(tuning, "JOURNAL_LIMIT", 23):
            for v in range(26):
                self.assertTrue(self.tuner.set_running(bool(v % 2), v, str(v)))
        self.assertEqual(self.tuner.journal(1)["total"], 23)
        self.assertEqual(len(self.tuner.journal(1)["rows"]), 20)
        self.assertEqual([e["actor"] for e in self.tuner.journal(20)["rows"]], ["5", "4", "3"])
        other = tuning.Tuning(account_monitor.ResetCardActions(self.ledger.database, "other"))
        self.assertEqual(other.journal(1)["rows"], [])

    def test_journal_failure_prevents_dispatch_and_rolls_back_state(self):
        with patch.object(self.tuner, "_record", side_effect=OSError):
            with self.assertRaises(OSError):
                self.trial()
            with self.assertRaises(OSError):
                self.tuner.set_running(False, 0, "test")
        self.backend.write.assert_not_called()
        state = self.tuner.read()
        self.assertIsNone(state["trial"])
        self.assertNotIn("paused", state)

    def test_paused_cycle_does_not_sample_or_reverse_and_stale_samples_cannot_dispatch(self):
        self.enterContext(patch.object(tuning.time, "time", side_effect=lambda: self.clock))
        self.trial()
        self.assertTrue(self.tuner.set_running(False, 0, "a"))
        self.verify_trial(dict(HEALTHY_GROUP, failures=100))
        self.backend.write.assert_called_once()
        self.assertEqual(self.tuner.read()["trial"]["phase"], "observing")
        self.enterContext(patch.object(app,"policy_control_available",return_value=True))
        def toggle(*_):
            self.assertTrue(self.tuner.set_running(False, 2, "b"))
            self.assertTrue(self.tuner.set_running(True, 3, "b"))
            return {}
        with (patch.object(app, "account_tuner", self.tuner), patch.object(self.tuner, "step") as step,
              patch.object(app, "tuning_group_samples", side_effect=toggle) as collect):
            self.assertIn("已暂停", app.tuning_cycle(self.clock))
            collect.assert_not_called()
            self.assertFalse(self.tuner.set_running(True, 0, "a"))
            self.assertTrue(self.tuner.set_running(True, 1, "a"))
            self.assertIn("已暂停", app.tuning_cycle(self.clock))
            collect.assert_not_called()
            step.assert_not_called()

    def test_resume_after_observation_timeout_requires_review_instead_of_stale_rollback(self):
        self.trial()
        self.tuner.set_running(False, 0, "ops")
        with patch.object(tuning.time, "time", return_value=self.clock + tuning.TRIAL_TIMEOUT + tuning.LAG):
            self.assertTrue(self.tuner.set_running(True, 1, "ops"))
        self.verify_trial(dict(HEALTHY_GROUP, failures=200))
        self.backend.write.assert_called_once()
        self.assertEqual(self.tuner.read()["trial"]["phase"], "review")
        entry = self.tuner.journal(1)["rows"][-1]
        self.assertIn("暂停期间", entry["review_reason"])
        self.assertIn("verified_at", entry)

    def test_tuning_control_interrupts_sampling_without_stopping_daily_metrics(self):
        from threading import Event
        signal = Event()
        signal.set()
        with (patch.object(account_monitor, "_config", return_value=("http://127.0.0.1", "test")),
              patch.object(account_monitor, "_get", return_value={"total": 0}) as read,
              patch.object(app.primary_tuning_runtime, "wakeup", signal)):
            with self.assertRaises(InterruptedError):
                account_monitor.tuning_attempts(tuning.utc(self.end), self.pilot, cancel=signal)
            with self.assertRaises(InterruptedError):
                app.tuning_group_samples(self.end, self.groups)
            read.assert_not_called()
            account_monitor._DailyOverloadReader(None, "", "").get("/daily")
            read.assert_called_once()

    def test_rollback_threshold_is_exact_across_different_window_volumes(self):
        baseline = dict(HEALTHY_GROUP, requests=1000, failures=10)
        for failed, degraded in ((35, False), (36, True), (37, True)):
            with self.subTest(failed=failed):
                observed = dict(baseline, requests=1200, failures=failed)
                self.assertIs(tuning.group_regression(baseline, observed), degraded)

        self.backend.group_metrics.return_value = {"19": baseline}
        self.trial()
        self.verify_trial(dict(baseline, requests=1200, failures=36))
        self.assertEqual(self.settings, {"concurrency": 4, "priority": 2})
        self.assertIsNone(self.tuner.read()["trial"])

    def test_stable_account_steps_to_six_and_pending_trial_does_not_write_again(self):
        self.trial(HEALTHY)
        self.assertEqual(self.settings, {"concurrency": 6, "priority": 2})
        self.trial(HEALTHY)
        self.verify_trial()
        self.assertEqual(self.backend.write.call_count, 1)
        self.assertIsNone(self.tuner.read()["trial"])

    def test_requires_matching_complete_windows_and_rejects_other_error_types(self):
        self.trial({"success": 157, "failed": 20, "overloaded": 20})
        self.end += WINDOW
        self.tuner.step(self.backend, self.end, ({21: HEALTHY}, {21: OVERLOADED}), self.pilot, self.groups)
        self.end += WINDOW
        self.trial({"success": 600, "failed": 90, "overloaded": 1})
        self.backend.write.assert_not_called()

    def test_timeout_persists_unknown_across_worker_restart(self):
        self.backend.write.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.trial()
        fresh = tuning.Tuning(self.ledger)
        self.assertEqual(fresh.read()["trial"]["phase"], "unknown")
        self.assertNotIn("verified_at", fresh.journal(1)["rows"][0])
        fresh.step(self.backend, self.end + WINDOW, (), self.pilot, self.groups)
        self.backend.write.assert_called_once()
        self.assertFalse(fresh.resume(21, {"concurrency": 9, "priority": 9}))
        self.assertFalse(fresh.resume(21, self.settings))
        ticket = fresh.review_ticket(fresh.read())
        self.assertTrue(fresh.close_review(21, ticket["operation_id"], "operator"))
        closed = fresh.journal(1)["rows"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reviewer"], "operator")
        self.assertNotIn("verified_at", closed[0])
        self.assertTrue(fresh.resume(21, self.settings))
        self.assertFalse(fresh.read()["accounts"]["21"]["pending"])

    def test_manual_hold_and_external_change_win_over_automatic_restore(self):
        self.trial()
        self.tuner.hold(21)
        self.settings["priority"] = 8
        self.verify_trial(dict(HEALTHY_GROUP, p95=800))
        self.assertEqual(self.backend.write.call_count, 1)
        self.assertEqual(self.settings["priority"], 8)
        self.assertEqual(self.tuner.read()["holds"], [21])

    def test_does_not_restore_if_backup_capacity_can_no_longer_be_verified(self):
        self.trial(HEALTHY)
        self.backend.safe_change.return_value = False
        self.verify_trial(dict(HEALTHY_GROUP, queue_p95=200))
        self.assertEqual(self.backend.write.call_count, 1)
        self.assertEqual(self.tuner.read()["trial"]["phase"], "review")

    def test_high_load_high_overload_reduces_only_concurrency(self):
        self.settings.update(concurrency=6, priority=2)
        self.trial({"success": 1496, "failed": 204, "overloaded": 204})
        self.assertEqual(self.settings, {"concurrency": 2, "priority": 2})
        self.backend.write.assert_called_once_with(21, {"concurrency": 2})

    def test_low_traffic_zero_failures_does_not_promote_priority(self):
        self.settings.update(priority=6)
        self.trial({"success": 300, "failed": 0, "overloaded": 0})
        self.assertEqual(self.settings, {"concurrency": 6, "priority": 6})
        self.backend.write.assert_called_once_with(21, {"concurrency": 6})

    def test_priority_can_change_independently_when_concurrency_is_already_six(self):
        self.settings.update(concurrency=6, priority=6)
        self.trial(dict(HEALTHY, success=1200))
        self.backend.write.assert_called_once_with(21, {"priority": 2})
        self.assertEqual(self.settings, {"concurrency": 6, "priority": 2})

    def test_closing_removed_trial_survives_restart_and_unlocks_other_accounts(self):
        self.backend.write.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.trial()
        restarted = tuning.Tuning(self.ledger)
        ticket = restarted.review_ticket(restarted.read())
        self.assertFalse(restarted.close_review(22, ticket["operation_id"], "Alice"))
        self.assertTrue(restarted.close_review(21, ticket["operation_id"], "Alice"))
        self.assertFalse(restarted.close_review(21, ticket["operation_id"], "Alice"))
        self.assertIn(21, restarted.read()["holds"])
        with self.ledger._db() as db:
            self.assertEqual(db.execute("SELECT actor FROM tuning_reviews").fetchone()[0], "Alice")
        self.backend.write.reset_mock(side_effect=True)
        restarted.step(self.backend, self.end+WINDOW, ({22:HEALTHY}, {22:HEALTHY}), {22}, self.groups)
        self.backend.write.assert_called_once_with(22, {"concurrency": 6})

    def test_partial_membership_view_blocks_both_directions(self):
        row = dict(id=21, platform="openai", type="oauth", schedulable=True, status="active",
                   group_ids=[19], concurrency=4, priority=2)
        writer = Mock()
        writer.get.return_value = row
        reader = Mock()
        reader.get.return_value = dict(row, group_ids=[19, 20])
        backend = app.TuningBackend(writer, {}, membership_reader=reader)
        with patch.object(app, "schedule_journal", Mock(pending=Mock(return_value=None))), patch.object(backend, "backups", return_value=True):
            for desired in (dict(concurrency=6, priority=2), dict(concurrency=2, priority=3)):
                self.assertFalse(backend.safe_change(21, row, desired, {19}))
            with patch.multiple(app, API_KEY="adm_sc_limited", TUNING_MEMBERSHIP_KEY=""):
                self.assertFalse(app.TuningBackend(writer, {}).full_groups_match(21, row))
        writer.put.assert_not_called()

    def test_partial_configuration_rejects_control_and_reports_configuration_error(self):
        with patch.multiple(app, TUNING_ENABLED=True, TUNING_READY=False, TUNING_ACCOUNTS={21}), \
                patch.object(app.primary_tuning_runtime, "status", {"last_evaluated_at": None, "error": "", "waiting": ""}), \
                patch.object(app, "tuning_cycle") as cycle:
            app.tuning_loop()
            self.assertFalse(app.tuning_controls("operator")["can_control"])
            self.assertIn("受限写入密钥", app.store.health()["tuning"]["error"])
            cycle.assert_not_called()

    def test_sampling_error_retries_then_updates_health(self):
        class StopLoop(Exception):
            pass
        self.enterContext(patch.object(app,"policy_control_available",return_value=True))
        statuses = []
        def wait(_):
            statuses.append(app.store.health()["tuning"])
            if len(statuses) == 2:
                raise StopLoop()
        with patch.multiple(app, TUNING_ENABLED=True, TUNING_READY=True, account_tuner=self.tuner), \
                patch.object(app.primary_tuning_runtime, "status", {"last_evaluated_at":None}), \
                patch.object(app, "tuning_cycle", side_effect=[RuntimeError(), ""]), \
                patch.object(app.primary_tuning_runtime.wakeup, "wait", side_effect=wait):
            with self.assertRaises(StopLoop):
                app.tuning_loop()
        self.assertIn("业务错误", statuses[0]["error"])
        self.assertTrue(statuses[1]["last_evaluated_at"])
        self.assertEqual(statuses[1]["error"], "")

    def test_fresher_readback_wins_until_new_directory_read(self):
        self.trial()
        state = self.tuner.read()
        stale = dict(id=21, concurrency=4, priority=2)
        for stamp, expected in [(self.clock-1,2),(self.clock+1,4)]:
            self.assertEqual(app.tuning_display(stale, state, {"directory_started_at":stamp})["current"]["concurrency"], expected)

    def test_group_log_window_capacity(self):
        stamp = tuning.utc(self.end - 15).isoformat()
        for total, size in ((0, 100), (4001, 100), (50000, 100), (4001, 80), (50001, 100)):
            seen = []
            def read(path, query):
                self.assertEqual(path, app.ENDPOINTS["logs"])
                self.assertEqual(query["page_size"], 100)
                number = query["page"]
                seen.append(number)
                offset = (number - 1) * size
                items = [{"group_id": 19, "request_id": str(n), "created_at": stamp,
                          "kind": "error" if n % 5 == 0 else "success", "duration_ms": 125,
                          "queue_wait_ms": 8} for n in range(offset, min(total, offset + size))]
                return {"page": number, "page_size": size, "pages": max(1, (total+size-1)//size),
                        "total": total, "items": items}
            with self.subTest(total=total, size=size):
                if total > app.TUNING_GROUP_LOG_LIMIT:
                    with self.assertRaisesRegex(ValueError, "50000"):
                        app.tuning_group_sample(self.end, 19, read)
                    self.assertEqual(seen, [1])
                    continue
                metrics = app.tuning_group_sample(self.end, 19, read)
                self.assertEqual(metrics, {"requests": total, "failures": (total+4)//5,
                                           "p95": 125 if total else None, "queue_p95": 8 if total else None})
                self.assertEqual(seen, list(range(1, max(1, (total+size-1)//size)+1)))

    def test_oversized_second_group_never_dispatches_first_group_results(self):
        def read(_, query):
            total = 0 if query["group_id"] == "19" else 50001
            return {"total": total, "pages": 1, "items": []}
        tuner = Mock()
        tuner.read.return_value = {"trial": None, "window": None}
        readers = [Mock(get=read), Mock(get=read)]
        with patch.multiple(app, account_tuner=tuner, TUNING_GROUPS={19, 20}), \
             patch.object(account_monitor, "_config", return_value=("https://example.invalid", "fixture")), \
             patch.object(account_monitor, "_DailyOverloadReader", side_effect=readers) as make_reader, \
             patch.object(account_monitor, "tuning_attempts", return_value={}):
            with self.assertRaisesRegex(app.TuningSampleError, "超过 50000"):
                app.tuning_group_samples(self.clock, app.TUNING_GROUPS)
        self.assertEqual(make_reader.call_count, 2)
        tuner.step.assert_not_called()

    def test_changed_or_overlapping_group_pages_abort_sampling(self):
        stamp = tuning.utc(self.end - 1).isoformat()
        item = {"group_id": 19, "request_id": "one", "created_at": stamp, "kind": "success"}
        first = {"page": 1, "page_size": 1, "pages": 2, "total": 2, "items": [item]}
        for change in ({}, {"page": 1}, {"total": 3, "pages": 3}, {"items": []},
                       {"items": [dict(item, group_id=20)]}):
            second = {**first, "page": 2, **change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                app.tuning_group_sample(self.end, 19, Mock(side_effect=[first, second]))

    def test_group_pagination_gaps_are_rejected(self):
        request = {"request_id": "request", "group_id": 19, "kind": "success", "duration_ms": 20,
                   "created_at": tuning.utc(self.end - 15).isoformat()}
        read = Mock(return_value={"pages": 1, "total": 2, "items": [request]})
        with patch.object(account_monitor, "_config", return_value=("https://example.invalid", "fixture")), \
                patch.object(account_monitor, "_DailyOverloadReader", return_value=Mock(get=read)):
            with self.assertRaisesRegex(ValueError, "分页不完整"):
                app.tuning_group_samples(self.end, self.groups)

    def test_old_writes_always_blocked_and_model_backup_required(self):
        def row(account_id, model):
            return {"id": account_id, "type": "oauth", "platform": "openai",
                    "group_ids": [19], "schedulable": True, "status": "active",
                    "credentials": {"model_mapping": {model: model}}, **self.settings}

        target, other = row(21, "model-a"), row(22, "model-b")
        client = Mock()
        client.get.side_effect = lambda path, *_args, **_options: (
            {"items": [target, other], "pages": 1} if path.endswith("/accounts") else
            {"data": target if path.endswith("/21") else other})
        client.put.return_value = {"code": 0}
        backend = app.TuningBackend(client, {}, membership_reader=client)
        desired = {"concurrency": 2, "priority": 3}
        with patch.object(app, "schedule_journal", Mock(pending=Mock(return_value=None), pending_pauses=Mock(return_value=set()))):
            self.assertFalse(backend.safe_change(21, target, desired, self.groups))
            other["credentials"] = target["credentials"]
            self.assertTrue(backend.safe_change(21, target, desired, self.groups))
            target["group_ids"] = [19, 20]
            self.assertFalse(backend.safe_change(21, target, desired, self.groups))
        for extra in ({"group_ids": []}, {"schedulable": False}):
            with self.subTest(extra=extra), self.assertRaises(app.APIError):
                backend.write(21, {**desired, **extra})
        for change in (desired, {"priority": 3}, {"concurrency": 2}):
            with self.assertRaises(app.APIError):
                backend.write(21, change)
        client.put.assert_not_called()


class TuningHttpTests(unittest.TestCase):
    def test_legacy_windows_cannot_activate_unverified_pilot(self):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from urllib.parse import parse_qs, urlsplit

        from test_account_monitor_e2e import fetch

        end = 30 * WINDOW
        started = end + tuning.LAG + 1
        account = {"id": 21, "status": "active", "platform": "openai", "type": "oauth", "schedulable": True,
                   "concurrency": 4, "priority": 2, "group_ids": [19],
                   "credentials": {"model_mapping": {"model-a": "model-a"}}}
        spare = {**account, "id": 22}
        writes = []
        all_groups = [19, 20]

        class Upstream(BaseHTTPRequestHandler):
            def send_data(self, body):
                encoded = json.dumps({"code": 0, "data": body}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                if "/ops/upstream-errors" in url.path:
                    self.send_data({"items": [], "pages": 0, "total": 0})
                elif url.path.endswith("/ops/requests"):
                    if query.get("kind") == ["success"]:
                        self.send_data({"items": [], "pages": 600, "total": 600})
                    else:
                        sample_at = tuning.utc(end - 5).isoformat()
                        rows = [{"group_id": 19, "request_id": str(index), "created_at": sample_at,
                                 "kind": "success", "duration_ms": 135} for index in range(120)]
                        size = int(query["page_size"][0])
                        number = int(query["page"][0])
                        self.send_data({"items": rows[(number-1)*size:number*size], "pages": (len(rows)+size-1)//size,
                                        "page": number, "page_size": size, "total": len(rows)})
                elif url.path.endswith("/21"):
                    full = self.headers.get("x-api-key") == "fixture-read-key"
                    self.send_data({**account, "group_ids": all_groups if full else [19]})
                elif url.path.endswith("/22"):
                    self.send_data(spare)
                else:
                    self.send_error(404)

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                writes.append((self.path, body, self.headers.get("x-api-key")))
                account.update(body)
                self.send_data(account)

        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
            thread = threading.Thread(target=upstream.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{upstream.server_port}"
            self.assertEqual(fetch(url + "/api/v1/admin/accounts/21")[0], 200)
            ledger = account_monitor.ResetCardActions(Path(directory) / "state.sqlite3", url)
            tuner = tuning.Tuning(ledger)
            try:
                with (patch.object(app, "policy_control_available", return_value=True),
                      patch.object(app, "BASE_URL", url), patch.object(app, "API_KEY", "fixture-read-key"),
                      patch.object(app, "TUNING_API_KEY", "adm_sc_fixture-write-key"),
                      patch.object(app, "TUNING_ACCOUNTS", frozenset({21})),
                      patch.object(app, "TUNING_GROUPS", frozenset({19})),
                      patch.object(app, "account_tuner", tuner),
                      patch.object(app, "schedule_journal", account_monitor.ScheduleJournal(ledger)),
                      patch.object(app, "AUTO_ROTATION_STATE_FILE", Path(directory) / "rotation.json"),
                      patch.object(app, "store", app.Store()),
                      patch.object(account_monitor, "_config", return_value=(url, "fixture-read-key"))):
                    app.tuning_cycle(started)
                    self.assertEqual(writes, [])
                    all_groups.remove(20)
                    end += WINDOW
                    app.tuning_cycle(started + WINDOW)
                    app.tuning_cycle(started + WINDOW + 1)
            finally:
                upstream.shutdown()
                thread.join(timeout=3)
            self.assertEqual(writes, [])
            self.assertIsNone(tuner.read()["trial"])
