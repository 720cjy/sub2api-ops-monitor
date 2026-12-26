"""Full administrator credentials must preserve existing operations and recovery."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import account_tuning
import account_monitor
import app
import test_account_policy as policy_fixtures
from test_account_monitor_e2e import running_monitor, account_write_headers, fetch, IDENTITY


FULL = "adm_sc_" + "d" * 24 + "_" + "e" * 64


class FullAdminCredentials(unittest.TestCase):
    def config(self, full, **extra):
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("SUB2API_", "OPS_", "AUTO_ROTATION_"))}
            env.update(SUB2API_BASE_URL="https://example.invalid", SUB2API_ADMIN_API_KEY=FULL,
                       OPS_ADMIN_FULL_ACCESS=str(full).lower(), OPS_ACCOUNT_TUNING_ENABLED="true",
                       OPS_ACCOUNT_TUNING_ACCOUNT_IDS="1,2", OPS_ACCOUNT_TUNING_GROUP_IDS="19",
                       OPS_ACCOUNT_TUNING_API_KEY=FULL, OPS_ACCOUNT_TUNING_MEMBERSHIP_API_KEY=FULL,
                       OPS_ACCOUNT_SCHEDULING_API_KEY=FULL,
                       AUTO_ROTATION_STATE_FILE=str(Path(tmp) / "state.json"), **extra)
            source = ("import app,json;print(json.dumps(dict(ready=app.TUNING_READY,"
                      "writer=app.writer_ref(),group_error=app.TUNING_EXTRA_CONFIG_ERROR)))")
            out = subprocess.check_output([sys.executable, "-B", "-c", source], cwd=Path(__file__).parent,
                                          env=env, text=True, timeout=12)
            return json.loads(out)

    def test_full_scoped_key_is_a_complete_membership_reader(self):
        self.assertTrue(self.config(True)["ready"])

    def test_restricted_mode_still_rejects_incomplete_membership_reader(self):
        self.assertFalse(self.config(False)["ready"])

    def test_authorized_credential_rotation_keeps_the_existing_recovery_identity(self):
        old = "5bc49fa214dd"
        self.assertEqual(self.config(True, OPS_ACCOUNT_TUNING_AUTHORIZATION_ID=old)["writer"], old)

    def test_restricted_mode_cannot_override_its_writer_identity(self):
        real = hashlib.sha256(("d" * 24).encode()).hexdigest()[:12]
        self.assertEqual(self.config(False, OPS_ACCOUNT_TUNING_AUTHORIZATION_ID="5bc49fa214dd")["writer"], real)

    def test_full_key_covers_existing_extra_group_without_requiring_duplicate_keys(self):
        result = self.config(True, OPS_ACCOUNT_TUNING_EXTRA_GROUP_IDS="20")
        self.assertTrue(result["ready"])
        self.assertFalse(result["group_error"])

    def test_complete_full_account_projection_does_not_disable_cards_as_unknown(self):
        account = dict(id=1, platform="openai", type="oauth")
        with patch.dict(os.environ, OPS_ADMIN_FULL_ACCESS="true", SUB2API_ADMIN_API_KEY=FULL):
            full = account_monitor.normalize(account, scoped=account_monitor._limited_admin_key(FULL))
            shadow = account_monitor.normalize(dict(account, parent_account_id=2),
                                                scoped=account_monitor._limited_admin_key(FULL))
            other = account_monitor.normalize(account, scoped=account_monitor._limited_admin_key("adm_sc_other"))
            self.assertIs(full["reset_card_shadow"], False)
            self.assertIs(shadow["reset_card_shadow"], True)
            self.assertIsNone(other["reset_card_shadow"])
        with patch.dict(os.environ, OPS_ADMIN_FULL_ACCESS="false", SUB2API_ADMIN_API_KEY=FULL):
            limited = account_monitor.normalize(account, scoped=account_monitor._limited_admin_key(FULL))
            self.assertIsNone(limited["reset_card_shadow"])

    def test_named_operator_can_schedule_and_use_a_card_with_the_same_full_key(self):
        with running_monitor(full_admin=True, key=FULL, overload=False, scheduling=True,
                             reset_cards=True,
                             scheduling_operators="fixture-operator",
                             reset_card_operators="fixture-operator") as (base, upstream):
            headers = account_write_headers(base)
            accounts = json.loads(fetch(base + "/api/accounts", headers=IDENTITY)[2])
            self.assertTrue(accounts["scheduling_enabled"])
            self.assertTrue(accounts["reset_cards_enabled"])
            for desired in (False, True):
                code, _, body = fetch(base + "/api/accounts/21/schedulable", headers=headers,
                                      data={"schedulable": desired, "expected": not desired})
                self.assertEqual(code, 200, body)
            upstream.reset_card_count = 1
            route = base + "/api/accounts/21/reset-cards"
            code, _, body = fetch(route + "?prepare=1", headers=headers)
            self.assertEqual(code, 200, body)
            ticket = {"use_token": json.loads(body)["use_token"]}
            self.assertEqual(fetch(route + "/use", headers={**headers, "X-Ops-Operator": "visitor"},
                                   data=ticket)[0], 403)
            code, _, body = fetch(route + "/use", headers=headers, data=ticket)
            self.assertEqual(code, 200, body)
            self.assertEqual(json.loads(body)["outcome"], "confirmed")
            self.assertEqual(len(upstream.write_log), 3)

    def test_only_a_complete_administrator_can_prove_zero_groups_before_a_pause(self):
        resting = {"event_policy": {"1": {"rest": {"groups": [19]}}}, "pilot": {"members": [1]}}
        ungrouped = dict(id=9, platform="openai", type="oauth", schedulable=True)
        with (patch.multiple(app, TUNING_READY=True, TUNING_GROUPS={19}, TUNING_ACCOUNTS={1},
                             BASE_URL="https://unused.invalid",
                             API_KEY=FULL, SCHEDULING_API_KEY=FULL, TUNING_API_KEY=FULL,
                             membership_key=FULL),
              patch.object(app.account_tuner, "read", return_value=resting),
              patch.object(app.store.rotation, "ensure_storage"),
              patch.object(app, "read_account", return_value=ungrouped)):
            with patch.object(app, "FULL_ADMIN_ACCESS", True):
                self.assertIsNone(app.check_tuned_pause(9, ungrouped, "operator"))
                # A resting member serves no group, so an early switch-on can be undone.
                self.assertIsNone(app.check_tuned_pause(1, dict(ungrouped, id=1), "operator"))
                # An unsettled automatic write may still put it back into a group.
                resting["event_policy"]["1"]["intent"] = {"action": "return", "before": {"groups": []}}
                with self.assertRaises(app.RotationConflict):
                    app.check_tuned_pause(1, dict(ungrouped, id=1), "operator")
                del resting["event_policy"]["1"]["intent"]
                # A partial response is not proof, and grouped accounts keep their backup checks.
                for row in (dict(id=9, schedulable=True), dict(ungrouped, account_groups=None),
                            dict(ungrouped, group_ids=[19])):
                    with self.assertRaises(app.RotationConflict):
                        app.check_tuned_pause(9, row, "operator")
            with patch.object(app, "FULL_ADMIN_ACCESS", False), self.assertRaises(app.RotationConflict):
                app.check_tuned_pause(9, ungrouped, "operator")

    def test_both_existing_rests_recover_on_their_original_deadlines_with_one_full_key(self):
        fixture = policy_fixtures.Integration()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.cycle(policy_fixtures.ev(fixture.tm + 1))
        before = fixture.tuner.read()
        old_writer = before["pilot"]["writer"]
        before["pilot"]["members"] = [1, 2]
        before["event_policy"]["2"] = copy.deepcopy(before["event_policy"]["1"])
        before["event_policy"]["2"]["rest"]["until"] += 30
        fixture.rows[2].update(group_ids=[], priority=fixture.rows[1]["priority"], schedulable=False)
        fixture.tuner.save(before)
        deadlines = [before["event_policy"][str(i)]["rest"]["until"] for i in (1, 2)]
        writes = []
        keys = []

        class FullClient:
            def __init__(self, url, key):
                keys.append(key)

            def get(self, path, *args, **kwargs):
                if path.endswith("/ops/account-availability"):
                    return {}
                if path.endswith("/accounts"):
                    return {"data": {"items": copy.deepcopy(list(fixture.rows.values())), "pages": 1}}
                return {"data": copy.deepcopy(fixture.rows[int(path.rsplit("/", 1)[1])])}

            def put(self, path, body):
                aid = int(path.rsplit("/", 1)[1])
                writes.append((aid, copy.deepcopy(body)))
                fixture.rows[aid].update(body)
                return {"code": 0}

        with (patch.multiple(app, create=True, FULL_ADMIN_ACCESS=True, TUNING_AUTHORIZATION_ID=old_writer,
                             API_KEY=FULL, SCHEDULING_API_KEY=FULL, TUNING_API_KEY=FULL,
                             membership_key=FULL, TUNING_ACCOUNTS={1, 2}),
              patch.object(app, "Client", FullClient)):
            self.assertEqual(app.writer_ref(), old_writer)
            fixture.cycle(wait=3 * policy_fixtures.D - 1)
            self.assertEqual(writes, [])
            self.assertEqual([fixture.tuner.read()["event_policy"][str(i)]["rest"]["until"]
                              for i in (1, 2)], deadlines)
            fixture.cycle(wait=1)
            self.assertEqual(writes, [(1, {"group_ids": [19]})])
            fixture.cycle(wait=30)
            self.assertEqual(writes, [(1, {"group_ids": [19]}), (2, {"group_ids": [19]})])
            self.assertIs(fixture.rows[2]["schedulable"], False)
            self.assertNotIn("rest", fixture.tuner.read()["event_policy"]["2"])
            with patch.object(app, "account_tuner", account_tuning.Tuning(fixture.tuner.ledger)):
                fixture.cycle(wait=70)
            self.assertEqual(len(writes), 2)
            self.assertEqual(set(keys), {FULL})
