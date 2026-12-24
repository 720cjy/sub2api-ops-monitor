"""Run the normal policy engine for two groups against one synthetic provider."""
import unittest
from unittest.mock import patch

import account_policy as policy
import account_tuning
import app
import test_account_policy as fixtures


class MultipleGroups(unittest.TestCase):
    def fixture(self):
        fixture = fixtures.Integration()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def test_deleted_account_can_close_automatic_rest_or_unconfirmed_write(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                f = self.fixture()
                state = f.tuner.read()
                node = state["event_policy"]["1"]
                if pending:
                    with patch.object(app.EventBackend, "apply", side_effect=app.APIError("response lost")):
                        f.cycle(fixtures.ev(f.tm+1))
                    state = f.tuner.read()
                    intent = state["event_policy"]["1"]["intent"]
                    self.assertEqual(intent["action"], "remove")
                    self.assertNotIn("reviewed_at", f.tuner.journal(1)["rows"][0])
                else:
                    node["rest"] = {"kind":"503_exact_overload", "groups":[19], "until":f.tm+1800}
                    f.tuner.save(state)
                with patch.object(app, "SCHEDULING_API_KEY", "adm_sc_fixture_scheduler"):
                    records = app.management_pending_operations("operator")
                    self.assertEqual([row["kind"] for row in records], ["tuning"])
                    change = dict(account_id=1, operation_id=records[0]["operation_id"], tuning_group=None)
                    self.assertEqual(app.close_missing_account("viewer", change)[0], 403)
                    self.assertEqual(app.close_missing_account("operator", change)[0], 409)
                    with patch.object(app, "read_account", side_effect=app.APIError(
                            "restricted lookup", status=404, reason="SCOPED_ACCOUNT_NOT_FOUND")):
                        self.assertEqual(app.close_missing_account("operator", change)[0], 503)
                    self.assertTrue(policy.active(f.tuner.read()))
                    with patch.object(app, "read_account", side_effect=app.APIError(
                            "missing", status=404, reason="ACCOUNT_NOT_FOUND")):
                        self.assertEqual(app.close_missing_account("operator", change)[0], 200)
                        self.assertEqual(app.close_missing_account("operator", change)[0], 409)
                    self.assertEqual(app.management_pending_operations("operator"), [])
                    current = f.tuner.read()
                    self.assertTrue(current["paused"])
                    self.assertFalse(current.get("pilot"))
                    self.assertFalse(policy.active(current))
                    self.assertEqual(f.writes, [])
                    event = f.tuner.journal(1)["rows"][0]
                    self.assertEqual(event["evidence"], "ACCOUNT_NOT_FOUND")
                    self.assertEqual(event["group"], 19)
                    if pending:
                        self.assertEqual(event["interrupted_operation"], intent["id"])
                        original = f.tuner.journal(1)["rows"][1]
                        self.assertEqual(original["reviewer"], "operator")
                        self.assertEqual(original["reviewed_at"], event["at"])
                        self.assertEqual(original["action"], "remove")
                        self.assertNotIn("verified_at", original)
                f.doCleanups()

    def test_conflicting_original_event_rolls_back_deleted_account_review(self):
        f = self.fixture()
        with patch.object(app.EventBackend, "apply", side_effect=app.APIError("response lost")):
            f.cycle(fixtures.ev(f.tm+1))
        before = f.tuner.read()
        ref = before["event_policy"]["1"]["intent"]["id"]
        with f.tuner.ledger._db() as db:
            db.execute("UPDATE tuning_journal SET record=json_set(record,'$.account_id','2') WHERE ref=?", (ref,))
        with (patch.object(app, "SCHEDULING_API_KEY", "adm_sc_fixture_scheduler"),
              patch.object(app, "read_account", side_effect=app.APIError(
                  "missing", status=404, reason="ACCOUNT_NOT_FOUND"))):
            pending = app.management_pending_operations("operator")
            op = dict(account_id=1, operation_id=pending[0]["operation_id"], tuning_group=None)
            with self.assertRaisesRegex(ValueError, "不一致"):
                app.close_missing_account("operator", op)
            self.assertEqual(f.tuner.read(), before)
            self.assertEqual(app.management_pending_operations("operator"), pending)
            self.assertEqual(f.tuner.journal(1)["total"], 1)
            self.assertEqual(f.writes, [])

    def test_extra_group_health_cannot_be_hidden_by_a_healthy_primary(self):
        f = self.fixture()
        extra = app.TuningRuntime(20)
        extra.tuner = account_tuning.Tuning(f.tuner.ledger, 20)
        extra.status["error"] = "调参读取失败"
        with (patch.object(app, "extra_tuning_runtimes", {20:extra}),
              patch.object(app.store, "last_poll_completed", app.time.monotonic()),
              patch.dict(app.store.value, connected=True),
              patch.object(app.store, "rotation_readiness", {"required":False}),
              patch.dict(app.primary_tuning_runtime.status, error="")):
            health = app.store.health()
            self.assertFalse(health["ok"])
            self.assertIn("#20", health["error"])
            self.assertEqual(health["tuning"]["error"], "")
            self.assertEqual(health["additional_tuning"]["20"]["error"], "调参读取失败")
            extra.status["error"] = ""
            self.assertTrue(app.store.health()["ok"])
            with patch.object(app, "TUNING_EXTRA_CONFIG_ERROR", True):
                self.assertFalse(app.store.health()["ok"])

    def test_standalone_schedule_missing_account_is_recoverable_without_resubmission(self):
        f = self.fixture()
        with patch.object(app, "SCHEDULING_API_KEY", "adm_sc_fixture_scheduler"):
            for aid in (1, 2):
                app.schedule_journal.begin(aid, "b"*32, False)
            records = app.management_pending_operations("operator")
            self.assertEqual([r["kind"] for r in records], ["schedule", "schedule"])
            self.assertNotEqual(records[0]["operation_id"], records[1]["operation_id"])
            op = dict(account_id=1, operation_id=records[0]["operation_id"])
            self.assertEqual(app.close_missing_account("operator", {**op, "account_id":2})[0], 409)
            self.assertEqual(app.close_missing_account("operator", op)[0], 409)
            with patch.object(app, "read_account", side_effect=app.APIError(
                    "restricted", status=404, reason="SCOPED_ACCOUNT_NOT_FOUND")):
                self.assertEqual(app.close_missing_account("operator", op)[0], 503)
            self.assertIsNotNone(app.schedule_journal.pending(1))
            with patch.object(app, "read_account", side_effect=app.APIError(
                    "missing", status=404, reason="ACCOUNT_NOT_FOUND")):
                self.assertEqual(app.close_missing_account("operator", op)[0], 200)
                self.assertEqual(app.close_missing_account("operator", op)[0], 409)
            self.assertIsNone(app.schedule_journal.pending(1))
            self.assertIsNotNone(app.schedule_journal.pending(2))
            self.assertEqual(app.management_pending_operations("operator"), records[1:])
            self.assertEqual(f.tuner.journal(1)["rows"][0]["action"], "schedule")
            self.assertEqual(f.writes, [])

    def test_deleted_account_in_extra_group_keeps_primary_rest_and_all_group_consent(self):
        f = self.fixture()
        root = f.tuner.read()
        root["event_policy"]["1"]["rest"] = {"kind":"503_exact_overload", "groups":[19], "until":f.tm+1800}
        extra = app.TuningRuntime(20)
        extra.tuner = account_tuning.Tuning(f.tuner.ledger, 20)
        root["group_tuning"] = {"20": dict(
            trial=None, accounts={}, holds=[], paused=True, control_version=3,
            pilot=dict(id=4, members=[4], group=20, writer=app.writer_ref(), confirmed_at=f.tm,
                       auto_enroll=True, approved_by="operator"),
            event_policy={"4": dict(rest=dict(kind="503_exact_overload", groups=[20], until=f.tm+1800))})}
        f.tuner.save(root)
        with (patch.object(app, "SCHEDULING_API_KEY", "adm_sc_fixture_scheduler"),
              patch.object(app, "extra_tuning_runtimes", {20: extra}),
              patch.object(app, "read_account", side_effect=app.APIError("missing", status=404,
                                                                       reason="ACCOUNT_NOT_FOUND"))):
            _, record = app.management_pending_operations("operator")
            change = dict(account_id=4, operation_id=record["operation_id"], tuning_group=20)
            self.assertEqual(app.close_missing_account("operator", {**change, "tuning_group":19})[0], 409)
            self.assertEqual(app.close_missing_account("operator", change)[0], 200)
        self.assertEqual(f.tuner.read()["event_policy"], root["event_policy"])
        current = extra.tuner.read()
        self.assertTrue(current["pilot"]["auto_enroll"])
        self.assertEqual(current["pilot"]["members"], [])
        self.assertNotIn("id", current["pilot"])
        self.assertEqual(current["control_version"], 4)
        self.assertFalse(policy.active(current))
        self.assertEqual(extra.tuner.journal(1)["rows"][0]["profile_group"], 20)
        self.assertEqual(f.writes, [])

    def test_scoped_write_preserves_group_added_after_final_read(self):
        f = self.fixture()
        f.attach_before_group_write = 22
        f.samples = {1:[fixtures.ev(f.tm+1, ref="one")]}
        f.tm += 70
        with (patch.object(app, "TUNING_GROUP_WRITE_KEYS", {19: "adm_sc_"+"d"*24+"_"+"e"*64}),
              patch.object(app.time, "time", side_effect=lambda: f.tm)):
            app.tuning_cycle(f.tm)
            self.assertEqual(f.rows[1]["group_ids"], [22])
            self.assertEqual(f.writes, [{"group_ids":[]}])
            self.assertIn("intent", f.node())
            self.assertNotIn("rest", f.node())
            app.tuning_cycle(f.tm+70)
            self.assertEqual(f.rows[1]["group_ids"], [22])
            self.assertEqual(f.writes, [{"group_ids":[]}])

    def test_two_groups_restore_independently_and_exclude_shared_accounts(self):
        f = self.fixture()
        f.rows.update({aid: dict(f.original, id=aid, group_ids=[20]) for aid in (4,5,6)})
        f.rows[7] = dict(f.original, id=7, group_ids=[19,20])
        f.permitted = {1,4}
        extra = app.TuningRuntime(20)
        extra.tuner = account_tuning.Tuning(f.tuner.ledger, 20)
        def roster(_client, group, **_options):
            return sorted(i for i, row in f.rows.items() if group in row["group_ids"])
        with (patch.object(app, "extra_tuning_runtimes", {20: extra}),
              patch.object(app, "group_candidates", side_effect=roster),
              patch.object(app, "TUNING_GROUP_WRITE_KEYS", {
                  19: "adm_sc_"+"d"*24+"_"+"e"*64, 20: "adm_sc_"+"f"*24+"_"+"e"*64,
              }),
              patch.object(app.time, "time", side_effect=lambda: f.tm)):
            args = (20,0,"operator",app.writer_ref())
            self.assertEqual(extra.run(lambda: app.full_scope(*args))[1], {
                "eligible": [4,5,6], "excluded":[7]})
            with patch.object(app, "policy_logs", return_value={}):
                self.assertEqual(extra.run(lambda: app.full_scope(
                    *args, [4,5,6], dict(ttft=False, breaker=True, tps=False), auto_enroll=True)), ("", {}))
            begin = f.tm
            f.samples = {1:[fixtures.ev(begin+1, ref="one")], 4:[fixtures.ev(begin+1, ref="four")]}
            f.tm += 70
            self.assertFalse(app.tuning_cycle(f.tm))
            self.assertFalse(extra.run(lambda: app.tuning_cycle(f.tm)))
            self.assertEqual(f.rows[1]["group_ids"], [])
            self.assertEqual(f.rows[4]["group_ids"], [])
            self.assertEqual(f.rows[7]["group_ids"], [19,20])
            root = f.tuner.read()
            self.assertEqual(root["event_policy"]["1"]["rest"]["groups"], [19])
            self.assertEqual(root["group_tuning"]["20"]["event_policy"]["4"]["rest"]["groups"], [20])
            f.rows[1]["group_ids"] = [20]
            self.assertIsNone(extra.run(lambda: app.EventBackend().inspect(1, {20}, candidate=True)))
            f.rows[1]["group_ids"] = []
            version = extra.tuner.read()["control_version"]
            self.assertFalse(extra.run(lambda: app.change_tuning(False, version, "operator", None)))
            f.samples = {}
            f.tm = max(root["event_policy"]["1"]["rest"]["until"],
                       root["group_tuning"]["20"]["event_policy"]["4"]["rest"]["until"]) + 1
            app.tuning_cycle(f.tm)
            extra.run(lambda: app.tuning_cycle(f.tm))
            self.assertEqual(f.rows[1]["group_ids"], [19])
            self.assertEqual(f.rows[4]["group_ids"], [])
            extra.tuner = account_tuning.Tuning(f.tuner.ledger, 20)
            self.assertEqual(extra.tuner.read()["event_policy"]["4"]["rest"]["groups"], [20])
            ref = extra.run(lambda: app.return_reference(extra.tuner.read(), 4))
            self.assertFalse(extra.run(lambda: app.manual_return(4, ref, "operator")))
            self.assertEqual(f.rows[4]["group_ids"], [20])
            self.assertTrue(all(row.get("profile_group") == 20 for row in extra.tuner.journal(1)["rows"]))
            self.assertTrue(all("profile_group" not in row for row in f.tuner.journal(1)["rows"]))
            self.assertEqual(extra.run(lambda: app.retire_tuning_group("operator", {
                "group_id":20, "version":version,
            }))[0], 409)
            current_version = extra.tuner.read()["control_version"]
            code, response = extra.run(lambda: app.retire_tuning_group("operator", {
                "group_id":20, "version":current_version,
            }))
            self.assertEqual(code, 200, response)
            retired = f.tuner.read()
            self.assertNotIn("20", retired["group_tuning"])
            self.assertEqual(retired["retired_tuning_groups"], {"20":current_version+1})
            self.assertEqual(extra.tuner.read()["control_version"], current_version+1)
            self.assertEqual(retired["pilot"]["group"], 19)
