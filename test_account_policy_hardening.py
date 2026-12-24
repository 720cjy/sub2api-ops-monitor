from contextlib import contextmanager
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

import account_monitor
import account_policy as policy
import account_tuning
import app
import test_account_policy as existing


class AccountPolicyHardeningTests(unittest.TestCase):
    @contextmanager
    def fixture(self, *, follow=False, count=4):
        fixture = existing.Integration()
        try:
            fixture.setUp()
            (fixture.start_group if follow else fixture.enroll_all)(count)
            yield fixture
        finally:
            fixture.doCleanups()

    @contextmanager
    def after_capacity(self, change):
        def backups(backend, *args, **kwargs):
            result = read(backend, *args, **kwargs)
            self.assertTrue(result)
            change()
            return result

        read = app.EventBackend.backups
        with patch.object(app.EventBackend, "backups", backups):
            yield

    def test_automatic_503_guards_both_rosters_before_and_after_capacity(self):
        guards = {
            "rate_limit_reset_at": lambda at: at,
            "overload_until": lambda at: at,
            "temp_unschedulable_until": lambda at: at,
            "model_rate_limits": lambda at: {"m": {"rate_limit_reset_at": "invalid"}},
            "extra": lambda at: {"model_rate_limits": {"unrelated": False}},
            "expires_at": lambda at: 1,
            "schedulable": lambda at: False,
            "group_ids": lambda at: [19, 20],
        }
        for follow in (False, True):
            for late in (False, True):
                for field, value in guards.items():
                    with self.subTest(follow=follow, late=late, field=field), self.fixture(follow=follow) as f:
                        reset = datetime.fromtimestamp(f.tm + 900, timezone.utc).isoformat()

                        def change():
                            f.rows[1][field] = value(reset)

                        if late:
                            with self.after_capacity(change):
                                f.cycle(existing.ev(f.tm + 1))
                        else:
                            change()
                            f.cycle(existing.ev(f.tm + 1))
                        self.assertEqual(f.writes, [])
                        self.assertNotIn("intent", f.node())
                        self.assertIsNone(policy.ticket(f.tuner.read(), {1}))

    def test_explicit_model_mapping_change_after_capacity_blocks_old_decision(self):
        for follow in (False, True):
            with self.subTest(follow=follow), self.fixture(follow=follow) as f:
                with self.after_capacity(lambda: f.rows[1].update(credentials={"model_mapping": {"m": "other"}})):
                    f.cycle(existing.ev(f.tm + 1))
                self.assertEqual(f.writes, [])
                self.assertNotIn("intent", f.node())

    def test_reader_authorization_failure_aborts_automatic_writes_for_the_poll(self):
        for follow in (False, True):
            for status in (401, 403):
                with self.subTest(follow=follow, status=status), self.fixture(follow=follow) as f:
                    read = app.EventBackend.detail

                    def detail(backend, aid):
                        if aid == 1:
                            raise app.APIError("upstream response stays private", status=status)
                        return read(backend, aid)

                    f.samples = {aid: [existing.ev(f.tm + aid)] for aid in (1, 2)}
                    f.tm += 70
                    with patch.object(app.EventBackend, "detail", detail):
                        with self.assertRaises(app.ScopeReadError) as captured:
                            app.tuning_cycle(f.tm)
                    self.assertEqual(captured.exception.status, status)
                    self.assertIn(f"HTTP {status}", str(captured.exception))
                    self.assertNotIn("upstream response", str(captured.exception))
                    self.assertEqual(f.writes, [])
                    self.assertEqual(list(policy.tickets(f.tuner.read(), {1, 2})), [])

    def test_exact_503_preserves_model_level_exception_and_confirmation_deadline(self):
        for follow in (False, True):
            for cold in (False, True):
                with self.subTest(follow=follow, cold=cold), self.fixture(follow=follow) as f:
                    for row in f.rows.values():
                        row["credentials"] = {"model_mapping": {"m": "m", "alias": "m", "other": "other"}}
                    if cold:
                        f.rows[1]["model_rate_limits"] = {"m": f.model_limit()["m"], "other": f.model_limit()["m"]}
                    write = app.EventBackend.apply

                    def apply(backend, *args):
                        write(backend, *args)
                        f.tm += 7

                    hit = existing.ev(f.tm + 1)
                    with patch.object(app.EventBackend, "apply", apply):
                        f.cycle(hit)
                    self.assertEqual(f.writes, [{"group_ids": []}])
                    rest = f.node()["rest"]
                    self.assertEqual((rest["kind"], rest["started_at"], rest["until"]),
                                     (policy.BREAKER_HIT, f.tm, f.tm + 72 * policy.HOUR))
                    f.cycle(hit)
                    self.assertEqual(len(f.writes), 1)

    def test_model_cooldown_blocks_tps_and_first_token_writes_but_healthy_tps_still_rests(self):
        for follow in (False, True):
            for mode in ("tps_demotion", "tps_rest", "ttft"):
                for timing in ("initial", "final", "healthy"):
                    with self.subTest(follow=follow, mode=mode, timing=timing), self.fixture(follow=follow) as f:
                        def change():
                            f.rows[1]["model_rate_limits"] = f.model_limit()

                        if mode == "ttft":
                            score = policy.assess(existing.history(8), {1: policy.fresh(0)}, 19, 200)[1]
                            f.enterContext(patch.object(app, "policy_scores", return_value={1: score}))
                        else:
                            f.tps_feed()
                            f.rows[1]["priority"] = 4 if mode == "tps_rest" else 3
                            f.tps_rows(3)
                        if timing == "final":
                            with self.after_capacity(change):
                                f.cycle(wait=180)
                        else:
                            if timing == "initial":
                                change()
                            f.cycle(wait=180)
                        if timing != "healthy":
                            self.assertEqual(f.writes, [])
                            self.assertNotIn("intent", f.node())
                        elif mode == "tps_rest":
                            self.assertEqual(f.writes, [{"group_ids": []}])
                            self.assertEqual(f.node()["rest"]["until"], f.tm + 600)
                        else:
                            self.assertEqual(f.writes, [{"priority": 2 if mode == "ttft" else 4}])

    def rest_member(self, f, aid):
        f.samples = {aid: [existing.ev(f.tm + 1)]}
        f.tm += 70
        self.assertFalse(app.tuning_cycle(f.tm))
        self.assertIn("rest", f.tuner.read()["event_policy"][str(aid)])
        self.assertEqual(f.rows[aid]["group_ids"], [])

    @contextmanager
    def schedule_writes(self, f, *, lose_reply=False):
        writes = []

        def post(path, body):
            aid = int(path.split("/")[-2])
            self.assertEqual(body, {"schedulable": False})
            writes.append(aid)
            if lose_reply:
                raise app.APIError("synthetic lost reply")
            f.rows[aid].update(body)
            return {"code": 0}

        def client(url, key):
            result = f.client(url, key)
            result.post = post
            return result

        with patch.multiple(app, API_KEY="full-read-only", Client=client):
            yield writes

    def test_manual_pause_combines_group_and_model_minima_with_a_confirmed_rest(self):
        for follow in (False, True):
            for group_min, model_min, code, remaining in ((3, 1, 409, 3), (3, 3, 409, 3), (2, 1, 200, 2)):
                with self.subTest(follow=follow, minimum=(group_min, model_min)), self.fixture(follow=follow) as f:
                    self.rest_member(f, 4)
                    with self.schedule_writes(f) as writes, patch.multiple(
                            app, MIN_GROUP_CAPACITY=group_min, MIN_GROUP_MODEL_CAPACITY=model_min):
                        self.assertEqual(app.account_schedule(1, "operator", expected=True, desired=False)[0], code)
                    self.assertEqual(writes, [1] if code == 200 else [])
                    self.assertIsNone(app.schedule_journal.pending(1))
                    self.assertEqual(sum(row["group_ids"] == [19] and row["schedulable"] for row in f.rows.values()), remaining)

    def test_manual_pause_counts_each_protected_group_once_and_each_model_separately(self):
        for protect, enough in ((False, False), (True, False), (True, True)):
            with self.subTest(protect=protect, enough=enough), self.fixture(count=6) as f:
                if protect:
                    self.rest_member(f, 6)
                else:
                    f.rows[6]["schedulable"] = False
                f.rows[1].update(group_ids=[19, 20], credentials={"model_mapping": {"m": "m", "n": "n"}})
                f.rows[2]["credentials"] = {"model_mapping": {"m": "m"} if enough else {"m": "m", "n": "n"}}
                f.rows[3].update(group_ids=[19] if enough else [20], credentials={"model_mapping": {"n": "n"}})
                f.rows[4].update(group_ids=[20], credentials={"model_mapping": {"m": "m", "n": "n"}})
                f.rows[5]["platform"] = "other"
                with self.schedule_writes(f) as writes, patch.multiple(app, MIN_GROUP_CAPACITY=2, MIN_GROUP_MODEL_CAPACITY=1):
                    code = app.account_schedule(1, "operator", expected=True, desired=False)[0]
                self.assertEqual(code, 409 if protect and not enough else 200)
                self.assertEqual(writes, [1] if code == 200 else [])

    def test_adjacent_confirmed_or_unknown_pauses_and_old_rest_cannot_cover_each_other(self):
        for lost in (False, True):
            with self.subTest(lost=lost), self.fixture(count=5) as f:
                self.rest_member(f, 5)
                # A legacy pending quarantine is still listed by the upstream directory.
                app.store.rotation.entries["4:19"] = {"account_id": 4, "group_id": 19, "status": "quarantine_pending"}
                with self.schedule_writes(f, lose_reply=lost) as writes, patch.multiple(
                        app, MIN_GROUP_CAPACITY=2, MIN_GROUP_MODEL_CAPACITY=1):
                    first = app.account_schedule(1, "operator", expected=True, desired=False)[0]
                    self.assertEqual(app.account_schedule(2, "operator", expected=True, desired=False)[0], 409)
                self.assertEqual(first, 502 if lost else 200)
                self.assertEqual(writes, [1])
                self.assertEqual(bool(app.schedule_journal.pending(1)), lost)
                self.assertIsNone(app.schedule_journal.pending(2))

    def test_multiple_receipts_keep_an_independently_resolvable_operation_reachable(self):
        with self.fixture() as f:
            with patch.object(app.EventBackend, "apply", return_value=None):
                for aid in (1, 2):
                    reference = app.priority_reference(f.tuner.read(), aid, 1)
                    self.assertEqual(app.manual_priority(aid, 1, 2, reference, "operator")[0], 502)
            f.rows[1]["priority"] = 4
            state = f.tuner.read()
            first, second = policy.tickets(state, {1, 2})
            self.assertEqual(policy.ticket(state, {1, 2}), first)
            self.assertEqual([first["account_id"], second["account_id"]], [1, 2])
            backend = app.EventBackend()
            self.assertFalse(policy.reconcile(f.tuner, backend, 1, first["operation_id"], "operator"))
            self.assertFalse(policy.reconcile(f.tuner, backend, 1, second["operation_id"], "operator"))
            self.assertTrue(policy.reconcile(f.tuner, backend, 2, second["operation_id"], "operator"))
            self.assertFalse(policy.reconcile(f.tuner, backend, 2, second["operation_id"], "operator"))
            self.assertEqual(list(policy.tickets(f.tuner.read(), {1, 2})), [first])
            self.assertTrue(app.tuning_controls("operator")["unconfirmed"])
            self.assertEqual(f.writes, [])

    def test_lost_return_allows_explicit_conflict_review_after_restart_without_replay(self):
        for actual in ({"priority": 2, "concurrency": 2}, {"priority": 1, "concurrency": 7}):
            with self.subTest(actual=actual), self.fixture() as f:
                f.cycle(existing.ev(f.tm + 1))
                scheduled = f.node()["rest"]["until"]
                write = app.EventBackend.apply

                def lost(backend, *args):
                    write(backend, *args)
                    f.rows[1].update(actual)
                    raise app.APIError("synthetic lost reply")

                with patch.object(app.EventBackend, "apply", lost):
                    f.cycle(wait=3 * policy.DAY)
                intent = f.node()["intent"]
                ref = intent["id"]
                version = f.tuner.read()["control_version"]
                self.assertTrue(f.tuner.set_running(False, version, "operator"))
                fresh = account_tuning.Tuning(account_monitor.ResetCardActions(f.path, "test"))
                with patch.object(app, "account_tuner", fresh):
                    self.assertTrue(f.cycle())
                    self.assertTrue(fresh.set_running(True, version + 1, "operator"))
                    self.assertTrue(f.cycle())
                    backend = app.EventBackend()
                    conflict = {}
                    self.assertFalse(policy.reconcile(fresh, backend, 1, ref, "operator", conflict=conflict))
                    self.assertEqual(conflict, {"return_group": 19, "actual": actual})
                    self.assertFalse(policy.reconcile(fresh, backend, 1, ref, "operator",
                                                      observed_parameters={"priority": 3, "concurrency": 3}))
                    with patch.object(backend, "detail", return_value=dict(f.rows[1], concurrency=99)):
                        self.assertFalse(policy.reconcile(fresh, backend, 1, ref, "operator", observed_parameters=actual))
                    for groups in ([20], [19, 20], [19, 19], []):
                        f.rows[1]["group_ids"] = groups
                        self.assertFalse(policy.reconcile(fresh, backend, 1, ref, "operator", observed_parameters=actual))
                    f.rows[1]["group_ids"] = [19]
                    with patch.object(app, "TUNING_API_KEY", "adm_sc_" + "b" * 24 + "_" + "c" * 64):
                        self.assertFalse(policy.reconcile(fresh, backend, 1, ref, "operator", observed_parameters=actual))
                    self.assertTrue(policy.reconcile(fresh, backend, 1, ref, "operator", observed_parameters=actual))
                    self.assertFalse(policy.reconcile(fresh, backend, 1, ref, "operator", observed_parameters=actual))
                    self.assertEqual(fresh.read()["holds"], [1])
                    self.assertEqual(fresh.read()["accounts"]["1"]["current"], actual)
                    self.assertFalse(app.tuning_controls("operator")["unconfirmed"])
                    row = next(row for row in fresh.journal(1, membership_only=True)["rows"] if row["action"] == "return")
                    self.assertEqual({k: row[k] for k in ("at", "previous", "target", "original_group")},
                                     {k: intent["event"][k] for k in ("at", "previous", "target", "original_group")})
                    self.assertEqual((row["operation_id"], row["actual"], row["reviewer"], row["scheduled_return"],
                                      row["verified_at"], row["parameter_conflict"]), (ref, actual, "operator", scheduled, f.tm, True))
                    _, history = fresh.rest_history(1, policy.RETURNABLE_RESTS)
                    self.assertEqual(history["total"], 1)
                    self.assertFalse(f.cycle())
                self.assertEqual(f.writes, [{"group_ids": []}, {"group_ids": [19]}])
                self.assertEqual({key: f.rows[1][key] for key in actual}, actual)
