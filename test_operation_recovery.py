"""Manual operations must survive a single upstream hiccup without stranding the account."""
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

import account_policy
import app
import test_account_policy as fixtures


class ManualRecovery(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.Integration()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.extra_group_schedule()

    def rest(self):
        return self.case.tuner.read().get("manual_rests", {}).get("1")

    def pause(self):
        # The fixture stamps every write with the same time, so start each pause from an older one.
        self.case.rows[1]["updated_at"] = "2026-12-20T01:00:00Z"
        code, reply = self.case.change_site_account(app.manual_rest)
        self.assertEqual((code, reply.get("outcome")), (200, "resting"), reply)
        self.case.tm += 61

    def cycle(self, wait=30):
        app.manual_rest_cycle(self.case.tm)
        self.case.tm += wait

    def resumed(self):
        return self.case.rows[1]["schedulable"] and self.rest() is None

    def test_failed_precheck_read_is_retried(self):
        self.pause()
        with patch.object(app, "read_schedule", side_effect=app.APIError("HTTP 502")):
            self.cycle()
        self.assertEqual((self.rest()["phase"], self.case.rows[1]["schedulable"]), ("resting", False))
        self.cycle()
        self.assertTrue(self.resumed())
        self.assertEqual(self.case.writes, [{"schedulable": False}, {"schedulable": True}])

    def test_upstream_backoff_is_retried_but_a_refusal_needs_review(self):
        for status, phase in ((429, "resting"), (403, "review")):
            with self.subTest(status=status):
                self.pause()
                with patch.object(app, "_account_schedule", return_value=(status, {"outcome": "rejected"})):
                    self.cycle()
                self.assertEqual(self.rest()["phase"], phase)
                if phase == "resting":
                    self.cycle()
                    self.assertTrue(self.resumed())

    def test_ledger_failure_before_an_intent_leaves_nothing_to_review(self):
        begin = app.schedule_journal.begin
        with patch.object(app.schedule_journal, "begin", side_effect=sqlite3.OperationalError("locked")):
            self.case.change_site_account(app.manual_rest)
        self.assertIsNone(self.rest())
        self.assertEqual(self.case.writes, [])
        self.pause()
        with patch.object(app.schedule_journal, "begin", side_effect=[sqlite3.OperationalError("locked")]):
            self.cycle()
        self.assertEqual(self.rest()["phase"], "resting")
        self.assertEqual(app.schedule_journal.begin, begin)
        self.cycle()
        self.assertTrue(self.resumed())
        self.assertEqual(self.case.writes, [{"schedulable": False}, {"schedulable": True}])

    def test_cooldown_at_the_deadline_only_delays_the_return(self):
        for field in ("rate_limit_reset_at", "overload_until", "temp_unschedulable_until"):
            with self.subTest(field=field):
                self.pause()
                self.case.rows[1][field] = app.utc_iso(app.datetime.fromtimestamp(self.case.tm + 40, app.timezone.utc))
                self.cycle()
                self.assertEqual((self.rest()["phase"], self.case.rows[1]["schedulable"]), ("resting", False))
                self.cycle()
                self.cycle()
                self.assertTrue(self.resumed())
                self.case.rows[1][field] = None

    def test_upstream_bookkeeping_during_the_pause_is_not_an_outside_edit(self):
        def at(offset):
            return app.utc_iso(app.datetime.fromtimestamp(self.case.tm + offset, app.timezone.utc))

        for name, fields in (("limit", lambda: dict(rate_limited_at=at(-50), rate_limit_reset_at=at(-5))),
                             ("overload", lambda: dict(overload_until=at(-5))),
                             ("cooldown", lambda: dict(temp_unschedulable_until=at(-5))),
                             ("model", lambda: dict(extra={"model_rate_limits": {"m": {"rate_limit_reset_at": at(-5)}}})),
                             ("credits", lambda: dict(extra={"codex_credits_snapshot": {"fetched_at": 7}})),
                             ("cards", lambda: dict(extra={"codex_credits_snapshot": {"fetched_at": 8},
                                                           "codex_reset_credit_snapshot": {"available_count": 1}}))):
            with self.subTest(name=name):
                original = dict(self.case.rows[1])
                self.pause()
                self.case.rows[1].update(fields(), updated_at=at(-30))
                self.cycle()
                self.assertTrue(self.resumed())
                self.case.rows[1] = original
        self.pause()
        self.case.rows[1].update(notes="edited on the main site", updated_at=at(-30))
        self.cycle()
        self.assertEqual(self.rest()["phase"], "review")

    def test_expired_or_edited_account_still_needs_review(self):
        for change in (dict(expires_at=1), dict(status="error"), dict(rate_limit_reset_at="unreadable"), dict(priority=9)):
            with self.subTest(change=change):
                original = dict(self.case.rows[1])
                self.pause()
                self.case.rows[1].update(change)
                self.cycle()
                self.assertEqual((self.rest()["phase"], self.case.rows[1]["schedulable"]), ("review", False))
                state = self.case.tuner.read()
                del state["manual_rests"]["1"]
                self.case.tuner.save(state)
                self.case.rows[1] = original

    def test_confirmed_pause_starts_its_timer_after_a_failed_readback(self):
        read, calls = app.priority_context, []

        def flaky(*args):
            calls.append(args)
            if self.case.writes:
                raise app.APIError("HTTP 502")
            return read(*args)

        with patch.object(app, "priority_context", side_effect=flaky):
            code, reply = self.case.change_site_account(app.manual_rest)
        self.assertEqual(code, 502)
        self.assertIn("已暂停", reply["error"])
        self.cycle()
        self.assertEqual(self.rest()["phase"], "resting")
        self.case.tm += 61
        self.cycle()
        self.assertTrue(self.resumed())
        self.assertEqual(len(self.case.writes), 2)

    def test_change_during_a_failed_readback_is_not_adopted(self):
        read = app.priority_context

        def flaky(*args):
            if self.case.writes:
                raise app.APIError("HTTP 502")
            return read(*args)

        with patch.object(app, "priority_context", side_effect=flaky):
            self.case.change_site_account(app.manual_rest)
        self.case.rows[1]["priority"] = 9
        self.cycle(wait=120)
        self.cycle()
        self.assertEqual(self.rest()["phase"], "review")
        self.assertFalse(self.case.rows[1]["schedulable"])

    def test_hold_releases_a_stale_overload_candidate(self):
        extra = app.extra_tuning_runtimes[20].tuner
        state = extra.read()
        state["event_policy"]["1"]["deferred"] = dict(kind=account_policy.BREAKER_HIT, at=self.case.tm)
        extra.save(state)
        self.assertIn("503", app.site_operation_conflict(self.case.tuner.read(), 1))
        extra.hold(1)
        self.assertEqual(app.site_operation_conflict(self.case.tuner.read(), 1), "")

    def test_unusable_members_do_not_use_up_the_backup_scan(self):
        rows = self.case.rows
        later = app.utc_iso(app.datetime.fromtimestamp(app.time.time() + 3600, app.timezone.utc))
        unusable = (dict(schedulable=False), dict(rate_limit_reset_at=later), dict(overload_until=later),
                    dict(temp_unschedulable_until=later))
        for aid in range(100, 180):
            rows[aid] = dict(rows[2], id=aid, **unusable[aid % 4])
        healthy = [rows.pop(2), rows.pop(3)]
        rows.update({200 + n: dict(row, id=200 + n) for n, row in enumerate(healthy)})
        backend = app.TuningBackend(app.Client("", app.API_KEY), {}, app.Client("", app.API_KEY))
        self.assertTrue(backend.backups(1, rows[1], group_minima={20: 1}))


class Throttled(unittest.TestCase):
    """Sub2API limits administrator keys before running a handler, so HTTP 429 means nothing was written."""

    def setUp(self):
        self.case = fixtures.Integration()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def refuse_once(self, wanted):
        make, refused = self.case.client, []

        def client(url, key):
            result = make(url, key)
            put = result.put

            def limited(path, body):
                if not refused and wanted(body):
                    refused.append(body)
                    raise app.APIError("HTTP 429", status=429)
                return put(path, body)

            result.put = limited
            return result

        self.enterContext(patch.object(app, "Client", side_effect=client))
        return refused

    def assertSettled(self):
        self.assertNotIn("intent", self.case.node())
        self.assertTrue(all("verified_at" in row for row in self.case.tuner.journal(1)["rows"]))

    def test_removal_and_return_are_retried(self):
        refused = self.refuse_once(lambda body: body.get("group_ids") == [])
        hit = fixtures.ev(self.case.tm + 1)
        self.assertEqual(self.case.cycle(hit), account_policy.THROTTLED)
        self.assertEqual((len(refused), self.case.rows[1]["group_ids"]), (1, [19]))
        self.assertSettled()
        self.case.cycle(hit, wait=10)
        self.assertEqual(self.case.rows[1]["group_ids"], [])
        refused.clear()
        refused = self.refuse_once(lambda body: body.get("group_ids") == [19])
        self.case.cycle(wait=3 * fixtures.D)
        self.assertEqual((len(refused), self.case.rows[1]["group_ids"]), (1, []))
        self.assertIn("rest", self.case.node())
        self.assertSettled()
        self.case.cycle(wait=10)
        self.assertEqual(self.case.rows[1]["group_ids"], [19])
        self.assertSettled()

    def test_manual_priority_reports_that_nothing_changed(self):
        self.refuse_once(lambda body: "priority" in body)
        ref = app.priority_reference(self.case.tuner.read(), 1, 1)
        code, reply = app.manual_priority(1, 1, 3, ref, "operator")
        self.assertEqual((code, reply["outcome"], reply["priority"]), (409, "conflict", 1))
        self.assertSettled()
        ref = app.priority_reference(self.case.tuner.read(), 1, 1)
        self.assertEqual(app.manual_priority(1, 1, 3, ref, "operator")[0], 200)


class Contention(unittest.TestCase):
    def test_waiting_operator_gets_in_between_automatic_decisions(self):
        case = fixtures.Integration()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.enroll_all(6)
        begin, entered, order = threading.Event(), [], []

        def slow(*args, **kwargs):
            order.append(args[3])
            begin.set()
            time.sleep(.3)
            return ""

        def operate():
            begin.wait(5)
            with app.site_operation_lock(5):
                entered.append(len(order))

        operator = threading.Thread(target=operate)
        operator.start()
        self.addCleanup(operator.join)
        case.samples = {i: [fixtures.ev(case.tm + 1)] for i in range(1, 7)}
        case.tm += 10
        with patch.object(account_policy, "process", side_effect=slow):
            app.tuning_cycle(case.tm)
        operator.join(5)
        self.assertEqual(len(order), 6)
        self.assertLess(entered[0], 6)
        self.assertFalse(app.operation_waiters)


if __name__ == "__main__":
    unittest.main()
