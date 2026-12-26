from datetime import datetime, timezone
from http.client import IncompleteRead
import itertools
import json
import sqlite3
import threading
import unittest
from unittest.mock import MagicMock, patch

import account_monitor
import account_policy as policy
import app
import test_account_policy as fixtures


Client = app.Client


class Recovery(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.Integration()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.enroll_all(6)
        self.enterContext(patch.multiple(app.primary_tuning_runtime, recovery_failures=(None, None, {}),
                                         breaker_retry=(None, None, {})))
        self.enterContext(patch.multiple(app.store, value={**app.store.value, "connected": True},
                                         last_poll_completed=app.time.monotonic()))

    def rest(self, *members):
        f = self.case
        f.samples = {aid: [fixtures.ev(f.tm + 1, ref=f"e{aid}")] for aid in members}
        f.tm += 10
        self.assertFalse(app.tuning_cycle(f.tm))
        f.samples = {}
        self.assertEqual(f.writes, [{"group_ids": []}] * len(members))
        return f.tuner.read()["event_policy"][str(members[0])]["rest"]["until"]

    def run_poll(self):
        with patch.object(app.primary_tuning_runtime.wakeup, "wait", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                app.tuning_loop()

    def test_brief_manual_operation_is_not_reported_as_a_tuning_failure(self):
        lock = app.tuning_action_lock()
        lock.__enter__()
        release = threading.Timer(.3, lock.__exit__, (None, None, None))
        release.start()
        self.addCleanup(release.join)
        self.run_poll()
        self.assertEqual(app.primary_tuning_runtime.status["error"], "")

    def test_operations_can_run_while_overload_details_are_sampled(self):
        entered = []

        def sample(*args, **kwargs):
            with app.site_operation_lock(0), app.tuning_write_lock:
                entered.append(True)
            return {}

        with patch.object(app, "policy_logs", side_effect=sample):
            self.case.tm += 10
            app.tuning_cycle(self.case.tm)
        self.assertEqual(entered, [True])

    def test_hold_placed_during_sampling_wins_over_the_sampled_overload(self):
        f = self.case
        f.tm += 10

        def sample(*args, **kwargs):
            state = f.tuner.read()
            f.tuner.mark_hold(state, 1)
            f.tuner.save(state)
            return {1: [(f.tm - 5, "e1", policy.BREAKER_HIT)]}

        with patch.object(app, "policy_logs", side_effect=sample):
            app.tuning_cycle(f.tm)
        self.assertEqual(f.writes, [])

    def test_stuck_lock_is_still_reported(self):
        with app.tuning_action_lock(), patch.object(app.time, "monotonic", side_effect=itertools.count(0, 10)):
            self.run_poll()
        self.assertIn("BlockingIOError", app.primary_tuning_runtime.status["error"])

    def test_truncated_body_isolated_across_three_recovery_polls(self):
        f = self.case
        f.tm = self.rest(1, 2)
        client = Client("https://example.invalid", "synthetic")
        response = MagicMock()
        response.__enter__.return_value.read.side_effect = IncompleteRead(b"synthetic partial body")
        original = app.read_account

        def read(reader, aid, **kwargs):
            return original(client if aid == "1" else reader, aid, **kwargs)

        with patch.object(app, "read_account", side_effect=read), \
                patch.object(client, "_urlopen", return_value=response):
            for _ in range(3):
                self.run_poll()
                self.assertEqual(f.rows[1]["group_ids"], [])
                self.assertEqual(f.rows[2]["group_ids"], [19])
                self.assertEqual(f.writes.count({"group_ids": [19]}), 1)
                self.assertIn("账号读写未确认", app.primary_tuning_runtime.status["waiting"])
                f.tm += 10
        self.run_poll()
        self.run_poll()
        self.assertEqual(f.rows[1]["group_ids"], [19])
        self.assertEqual(f.writes.count({"group_ids": [19]}), 2)

    def test_lost_return_body_preserves_intent_and_next_pass_only_reads(self):
        f = self.case
        f.tm = self.rest(1, 2)
        client = Client("https://example.invalid", "synthetic")
        response = MagicMock()
        response.__enter__.return_value.read.side_effect = IncompleteRead(b"synthetic partial body")
        original_apply = app.EventBackend.apply

        def send(request):
            self.assertEqual(request.method, "PUT")
            self.assertTrue(request.full_url.endswith("/1"))
            self.assertIn("intent", f.node())
            fields = json.loads(request.data)
            f.rows[1].update(fields)
            f.writes.append(fields)
            return response

        def apply(backend, member, before, after):
            if member == 1:
                backend.client = client
            return original_apply(backend, member, before, after)

        with patch.object(app.EventBackend, "apply", apply), patch.object(client, "_urlopen", side_effect=send) as http:
            self.run_poll()
            self.assertIn("intent", f.node())
            self.assertEqual(f.rows[2]["group_ids"], [19])
            tuning = app.store.health()["tuning"]
            self.assertEqual(tuning["unconfirmed_count"], 1)
            self.assertEqual(tuning["overdue_reasons"], {"unconfirmed": 1})
            self.run_poll()
            http.assert_called_once()
        self.assertNotIn("intent", f.node())
        self.assertEqual(f.writes.count({"group_ids": [19]}), 2)

    def test_account_reader_can_raise_incomplete_read_directly(self):
        f = self.case
        f.tm = self.rest(1, 2)
        original = app.EventBackend.inspect

        def inspect(backend, member, *args, **kwargs):
            if member == 1:
                raise IncompleteRead(b"")
            return original(backend, member, *args, **kwargs)

        with patch.object(app.EventBackend, "inspect", inspect):
            app.tuning_cycle(f.tm)
        self.assertEqual(f.rows[1]["group_ids"], [])
        self.assertEqual(f.rows[2]["group_ids"], [19])
        self.assertEqual(f.writes.count({"group_ids": [19]}), 1)

    def test_scope_or_ledger_failure_does_not_continue_writes(self):
        f = self.case
        f.tm = self.rest(1, 2)
        for error in (sqlite3.DatabaseError("test"), app.APIError("test", status=403)):
            with self.subTest(error=type(error)), patch.object(app.EventBackend, "inspect", side_effect=error):
                with self.assertRaises(type(error)):
                    app.tuning_cycle(f.tm)
                self.assertEqual(f.writes, [{"group_ids": []}, {"group_ids": []}])

    def test_long_real_reader_returns_at_safe_checkpoint_then_finishes_all_details(self):
        f = self.case
        due = self.rest(1)
        f.tm = due - 9
        began = f.tm
        reads = []
        created = datetime.fromtimestamp(f.tm - 1, timezone.utc).isoformat()
        rows = [dict(id=i, created_at=created, group_id=19, account_id=2, upstream_status_code=500)
                for i in range(1, 202)]
        original_apply = app.EventBackend.apply
        restored = []

        def apply(backend, member, before, after):
            restored.append((f.tm, len(reads)))
            return original_apply(backend, member, before, after)

        def read(_opener, _base, _key, path, params=None, *, timeout):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 25)
            if path == policy.ERRORS:
                return dict(items=rows, total=len(rows), pages=1)
            row = rows[int(path.rsplit("/", 1)[1]) - 1]
            reads.append((row["id"], f.tm))
            return row

        def wait(delay):
            f.tm += delay

        wake = app.threading.Event()
        with patch.object(policy, "collect", f.collect), patch.object(account_monitor, "_get", side_effect=read), \
                patch.object(app.primary_tuning_runtime, "wakeup", wake), patch.object(wake, "wait", side_effect=wait), \
                patch.object(app.time, "monotonic", side_effect=lambda: f.tm), \
                patch.object(account_monitor, "_admin_read_meter", account_monitor._AdminReadMeter()), \
                patch.object(app.EventBackend, "apply", apply):
            self.assertFalse(app.tuning_cycle(began))
        (returned_at, detail_count), = restored
        self.assertAlmostEqual(returned_at, due)
        self.assertTrue(0 < detail_count < len(rows))
        self.assertEqual([i for i, _ in reads], list(range(1, 202)))
        self.assertTrue(all(second - first >= .599 for (_, first), (_, second) in zip(reads, reads[1:])))
        self.assertEqual(f.tuner.read()["event_policy"]["2"]["cursor"], began)
        self.assertEqual(f.rows[1]["group_ids"], [19])

    def test_reader_cancellation_leaves_cursor_at_last_complete_window(self):
        f = self.case
        app.primary_tuning_runtime.wakeup.clear()
        cursor = f.node()["cursor"]
        f.tm += 10
        row = dict(id=1, account_id=1, group_id=19, upstream_status_code=500,
                   created_at=datetime.fromtimestamp(f.tm - 1, timezone.utc).isoformat())

        def read(_opener, _base, _key, path, params=None, **kwargs):
            self.assertEqual(path, policy.ERRORS)
            app.primary_tuning_runtime.wakeup.set()
            return dict(items=[row], total=1, pages=1)

        with patch.object(policy, "collect", f.collect), \
                patch.object(account_monitor, "_admin_read_meter", account_monitor._AdminReadMeter()), \
                patch.object(account_monitor, "_get", side_effect=read) as upstream:
            with self.assertRaises(InterruptedError):
                app.tuning_cycle(f.tm)
            upstream.assert_called_once()
        self.assertEqual(f.node()["cursor"], cursor)
        self.assertFalse(f.writes)

    def test_disabled_existing_503_rest_keeps_its_deadline_and_only_restores_membership(self):
        f = self.case
        f.rows[1].update(priority=2, concurrency=1)
        due = self.rest(1, 2)
        old = f.node()["rest"]
        f.rows[1].pop("group_ids")  # Stock omits membership fields when no groups remain.
        f.rows[1]["schedulable"] = False
        f.tm = due - 1
        f.switches(False, False)
        self.run_poll()
        self.assertEqual(f.node()["rest"], old)
        self.assertEqual(len(f.writes), 2)
        f.tm = due + 13 * 3600
        with patch.object(app, "account_tuner", type(f.tuner)(f.tuner.ledger)):
            self.run_poll()
            self.run_poll()
        self.assertEqual(f.writes, [{"group_ids": []}] * 2 + [{"group_ids": [19]}] * 2)
        self.assertEqual(f.rows[1]["group_ids"], [19])
        self.assertIs(f.rows[1]["schedulable"], False)
        self.assertEqual((f.rows[1]["priority"], f.rows[1]["concurrency"]), (2, 1))
        self.assertNotIn("rest", f.node())
        self.assertEqual(app.tuning_health()["overdue_count"], 0)
        _, history = f.tuner.rest_history(1, policy.RETURNABLE_RESTS)
        row, = [r for r in history["rows"] if r.get("kept_disabled")]
        self.assertEqual((row["account_id"], row["scheduled_return"], row["rest_started_at"]),
                         ("1", due, old["started_at"]))

    def test_schedule_hold_only_permits_disabled_503_return_not_new_actions(self):
        f = self.case
        due = self.rest(1)
        f.tuner.hold(1, schedule=True)
        f.rows[1]["schedulable"] = False
        state = f.tuner.read()
        self.assertIsNone(app.return_reference(state, 1))
        self.assertEqual(app.breaker_status(state, {}, True)[0]["phase"], "resting")
        f.tm = due - 1
        self.run_poll()
        self.assertEqual(len(f.writes), 1)
        f.tm = due
        f.rows[1]["schedulable"] = True  # A stale hold cannot cause a live return.
        self.run_poll()
        self.assertEqual(len(f.writes), 1)
        f.rows[1]["schedulable"] = False
        self.run_poll()
        self.assertNotIn("rest", f.node())
        self.assertEqual(f.tuner.read()["schedule_holds"], [1])
        self.assertEqual(f.tuner.read()["holds"], [1])
        self.assertIs(f.rows[1]["schedulable"], False)
        f.cycle(fixtures.ev(f.tm + 1))
        self.assertEqual(f.writes, [{"group_ids": []}, {"group_ids": [19]}])

    def test_manual_hold_supersedes_switch_hold_and_global_pause_still_wins(self):
        f = self.case
        f.tm = self.rest(1)
        f.rows[1]["schedulable"] = False
        f.tuner.hold(1, schedule=True)
        f.tuner.save(dict(f.tuner.read(), paused=True))
        self.run_poll()
        self.assertEqual(app.tuning_health()["overdue_reasons"], {"paused": 1})
        f.tuner.hold(1)
        f.tuner.save(dict(f.tuner.read(), paused=False))
        self.run_poll()
        self.assertEqual(app.tuning_health()["overdue_reasons"], {"held": 1})
        self.assertEqual(f.node()["rest"]["until"], f.tm)
        self.assertEqual(len(f.writes), 1)

    def test_external_disabled_legacy_503_return_is_read_only(self):
        f = self.case
        f.tm = self.rest(1)
        state = f.tuner.read()
        state["event_policy"]["1"]["rest"]["kind"] = "upstream503"
        f.tuner.save(state)
        f.rows[1].update(group_ids=[19], schedulable=False)
        self.run_poll()
        self.run_poll()
        self.assertNotIn("rest", f.node())
        row, = f.tuner.rest_history(1, policy.RETURNABLE_RESTS)[1]["rows"]
        self.assertTrue(row["external"] and row["kept_disabled"])
        self.assertEqual(f.writes, [{"group_ids": []}])

    def test_disabled_return_rechecks_scope_cooldown_and_two_stable_boolean_reads(self):
        f = self.case
        due = f.tm = self.rest(1)
        f.rows[1]["schedulable"] = False
        reset = datetime.fromtimestamp(due + 60, timezone.utc).isoformat()
        for change in (dict(group_ids=[20]), dict(group_ids=[19, 20]), dict(schedulable=0),
                       dict(schedulable=None), dict(status="error"), dict(expires_at=1),
                       dict(rate_limit_reset_at=reset), dict(overload_until=reset)):
            with self.subTest(change=change), patch.dict(f.rows[1], change):
                self.run_poll()
                self.assertEqual(f.node()["rest"]["until"], due)
                self.assertNotIn("intent", f.node())
        blocked = app.breaker_status(f.tuner.read(), {}, True)[0]
        self.assertIn("冷却", blocked["blocked_reason"])
        self.assertNotIn("blocked_reason", app.breaker_status(f.tuner.read(), {"1": "one"}, False)[0])
        with patch.object(app.EventBackend, "detail", return_value=dict(f.rows[1], schedulable=True)):
            self.run_poll()
        with patch.object(app.EventBackend, "detail", return_value=dict(f.rows[1], groups=[{"id": 20}])):
            self.run_poll()
        self.assertIn("两路分组", app.breaker_status(f.tuner.read(), {}, True)[0]["blocked_reason"])
        self.assertNotIn("intent", f.node())
        original = app.EventBackend.allowed
        def flip(backend, *args, **kwargs):
            f.rows[1]["schedulable"] = True
            return original(backend, *args, **kwargs)
        with patch.object(app.EventBackend, "allowed", flip):
            self.run_poll()
        self.assertEqual(len(f.writes), 1)
        self.assertNotIn("intent", f.node())
        f.rows[1].update(schedulable=False, rate_limit_reset_at=reset)
        f.tm += 61
        self.run_poll()
        self.assertNotIn("rest", f.node())
        self.assertEqual(len(f.writes), 2)

    def test_disabled_receipt_is_checked_after_lost_reply_without_rewriting(self):
        f = self.case
        f.tm = self.rest(1)
        f.rows[1]["schedulable"] = False
        original = app.EventBackend.apply
        def lose_reply(backend, *args):
            original(backend, *args)
            raise IncompleteRead(b"")
        with patch.object(app.EventBackend, "apply", lose_reply):
            self.run_poll()
        receipt = f.node()["intent"]
        self.assertIs(receipt["expected"]["schedulable"], False)
        with patch.dict(f.rows[1], schedulable=True):
            self.run_poll()
            self.assertEqual(f.node()["intent"], receipt)
        self.run_poll()
        self.assertNotIn("rest", f.node())
        self.assertEqual(f.writes, [{"group_ids": []}, {"group_ids": [19]}])

    def test_disabled_return_rejected_by_upstream_can_be_reviewed_without_replay(self):
        f = self.case
        f.tm = self.rest(1)
        f.rows[1]["schedulable"] = False
        with patch.object(app.EventBackend, "apply", side_effect=app.APIError("denied", status=403)):
            self.run_poll()
        ref = f.node()["intent"]["id"]
        self.run_poll()
        self.assertTrue(policy.reconcile(f.tuner, app.EventBackend(), 1, ref, "operator"))
        self.run_poll()
        self.assertNotIn("intent", f.node())
        self.assertEqual(f.tuner.read()["holds"], [1])
        self.assertEqual(f.node()["rest"]["until"], f.tm)
        self.assertEqual(f.writes, [{"group_ids": []}])

    def test_disabled_tps_and_unconfirmed_schedule_are_never_bypassed(self):
        f = self.case
        due = self.rest(1, 2)
        state = f.tuner.read()
        state["event_policy"]["1"]["rest"]["kind"] = policy.TPS_REST
        f.tuner.save(state)
        for aid in (1, 2):
            f.rows[aid]["schedulable"] = False
        app.schedule_journal.begin(2, "c"*32, True)
        f.tm = due
        self.run_poll()
        self.assertEqual(f.writes, [{"group_ids": []}] * 2)
        self.assertEqual(app.tuning_health()["overdue_count"], 2)

    def test_disabled_manual_503_return_uses_group_only_and_consumes_reference(self):
        f = self.case
        self.rest(1)
        f.rows[1]["schedulable"] = False
        ref = app.return_reference(f.tuner.read(), 1)
        self.assertFalse(app.manual_return(1, ref, "operator"))
        self.assertTrue(app.manual_return(1, ref, "operator"))
        self.assertEqual(f.writes, [{"group_ids": []}, {"group_ids": [19]}])
        self.assertIs(f.rows[1]["schedulable"], False)

    def test_health_reports_new_ledger_overdue_paused_held_and_read_failure(self):
        f = self.case
        f.tm = self.rest(1) + 600
        f.rows[1]["schedulable"] = None  # Missing evidence must still block a group write.
        f.switches(False, False)
        self.run_poll()
        health = app.store.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["rotation"]["overdue_count"], 0)
        self.assertEqual(health["tuning"]["overdue_count"], 1)
        self.assertEqual(health["tuning"]["oldest_overdue_seconds"], 600)
        self.assertEqual(health["tuning"]["overdue_reasons"], {"restore_failed": 1})
        self.assertEqual(health["tuning"]["unconfirmed_count"], 0)
        self.assertEqual(health["tuning"]["recovery_mode"], "recovery_only")
        f.tuner.save(dict(f.tuner.read(), holds=[1]))
        self.assertEqual(app.store.health()["tuning"]["overdue_reasons"], {"held": 1})
        f.tuner.save(dict(f.tuner.read(), paused=True))
        paused = app.store.health()
        self.assertTrue(paused["ok"])
        self.assertEqual(paused["tuning"]["overdue_reasons"], {"paused": 1})
        f.rows[1]["schedulable"] = True
        f.tuner.save(dict(f.tuner.read(), paused=False, holds=[]))
        self.run_poll()
        self.assertEqual(app.store.health()["tuning"]["overdue_count"], 0)
        with patch.object(f.tuner, "read", side_effect=sqlite3.DatabaseError("synthetic")):
            broken = app.store.health()
        self.assertFalse(broken["ok"])
        self.assertIsNone(broken["tuning"]["unconfirmed_count"])

    def test_truncation_keeps_cursor_and_recovers_on_complete_resample(self):
        f = self.case
        due = self.rest(4)
        f.tm = due - 180
        f.tps_feed(breaker=True)
        f.tps_rows(3, aid=3)
        app.store.source_cursors["usage"] = due + 600
        f.snapshot.update(connected=True, last_error="", last_success_at=None)
        clock = f.tm
        cursors = {str(aid): f.tuner.read()["event_policy"][str(aid)]["cursor"] for aid in (1, 2, 3)}
        rows = {i: dict(id=i, group_id=19, account_id=i, created_at=datetime.fromtimestamp(clock+i, timezone.utc).isoformat(),
                        upstream_errors=[dict(account_id=i, upstream_status_code=503 if i == 1 else 500,
                                              message=fixtures.MESSAGE if i == 1 else "synthetic", dropped_earlier_attempts=i == 2)])
                for i in (1, 2)}
        shown = {1, 2}

        def read(path, params=None):
            if path == policy.ERRORS:
                listings = [rows[i] for i in sorted(shown)]
                return dict(items=listings, total=len(listings), pages=1)
            return rows[int(path.rsplit("/", 1)[-1])]

        with patch.object(policy, "collect", f.collect), \
                patch.object(account_monitor._DailyOverloadReader, "get", side_effect=read) as requests:
            self.assertIn("不完整", f.cycle(wait=180))
            self.assertEqual(f.rows[4]["group_ids"], [19])
            self.assertEqual(f.writes, [{"group_ids": []}, {"group_ids": [19]}])
            health = app.store.health()["tuning"]["breaker_gap"]
            self.assertEqual((health["end"], health["confirmed_hits"], health["truncated_count"]), (due, 1, 1))
            self.assertNotIn("ids", health)
            self.assertEqual(requests.call_count, 3)
            self.assertIn("等待重采", f.cycle(wait=10))
            self.assertEqual(requests.call_count, 3)
            shown.remove(2)
            self.assertIn("不完整", f.cycle(wait=10))
            self.assertEqual(app.store.health()["tuning"]["breaker_gap"]["missing_count"], 1)
            self.assertEqual({i: f.tuner.read()["event_policy"][i]["cursor"] for i in cursors}, cursors)
            shown.add(2)
            rows[2]["upstream_errors"][0]["dropped_earlier_attempts"] = False
            self.assertFalse(f.cycle(wait=40))
        self.assertNotIn("breaker_gap", f.tuner.read())
        self.assertEqual(f.writes, [{"group_ids": []}, {"group_ids": [19]}, {"group_ids": []}, {"priority": 2}])

    def test_expired_gap_keeps_later_events_in_same_sample_range(self):
        f = self.case
        at = f.tm
        rows = [dict(id=aid, group_id=19, account_id=aid,
                     created_at=datetime.fromtimestamp(at + offset, timezone.utc).isoformat(),
                     upstream_errors=[dict(account_id=aid, upstream_status_code=503, message=fixtures.MESSAGE,
                                           dropped_earlier_attempts=aid == 1)])
                for aid, offset in ((1, 1), (2, 100))]

        def read(path, params=None):
            if path != policy.ERRORS:
                return rows[int(path.rsplit("/", 1)[1]) - 1]
            result = [row for row in rows if params["start_time"] <= row["created_at"] < params["end_time"]]
            return dict(items=result, total=len(result), pages=1)

        with patch.object(policy, "collect", f.collect), patch.object(account_monitor._DailyOverloadReader, "get", side_effect=read):
            self.assertIn("不完整", f.cycle(wait=180))
            self.assertFalse(f.writes)
            f.tm = at + policy.DAY + policy.OVERLAP + 5
            self.assertFalse(app.tuning_cycle(f.tm))
        self.assertEqual(f.writes, [{"group_ids": []}])
        self.assertEqual(f.rows[1]["group_ids"], [19])
        self.assertEqual(f.rows[2]["group_ids"], [])
        health = app.store.health()["tuning"]
        self.assertNotIn("breaker_gap", health)
        self.assertEqual(health["last_breaker_gap"]["reason"], "outside_backfill")
        self.assertLess(health["last_breaker_gap"]["end"], at + 100)


if __name__ == "__main__":
    unittest.main()
