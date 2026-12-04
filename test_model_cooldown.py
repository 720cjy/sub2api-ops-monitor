import json
import os
import time
from datetime import datetime, timezone
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

with tempfile.TemporaryDirectory() as import_data:
    with patch.dict(os.environ, {"AUTO_ROTATION_STATE_FILE": str(Path(import_data) / "state.json")}):
        import app

from model_cooldown import Call, Observer, Replay, upstream_calls

MODEL = "gpt-6.1-sol"
OTHER = "gpt-5.6-sol"
ORIGIN = 1_790_000_000


def profile():
    return {
        "status": "active",
        "schedulable": True,
        "auto_pause_on_expired": True,
        "expires_at": None,
        "credentials": {
            "temp_unschedulable_enabled": True,
            "temp_unschedulable_rules": [
                {"scope": "model", "error_code": 503, "duration_minutes": 15, "keywords": ["server_is_overloaded"]}
            ],
        },
    }


def event(i, offset, outcome="overload", account=1, model=MODEL, request=None):
    at = ORIGIN + offset
    status = {"success": 200, "error": 502, "overload": 503}[outcome]
    return Call(str(i), account, model, model, at, at, outcome, status, request or str(i), "/v1/responses")


class CooldownTest(unittest.TestCase):
    def setUp(self):
        self.accounts = {i: profile() for i in range(1, 5)}

    def replay(self, calls, windows=()):
        return Replay(self.accounts, list(windows), 2).run(calls)

    def test_model_policy_migrates_to_new_defaults_and_persists_edits(self):
        with tempfile.TemporaryDirectory() as data:
            filename = Path(data) / "rotation.json"
            with patch.object(app, "AUTO_ROTATION_STATE_FILE", filename):
                legacy = app.RotationStore()
                legacy.save()
                with patch.multiple(app, MODEL_COOLDOWN_GROUP_ID=19, MODEL_COOLDOWN_ENFORCE=True):
                    store = app.RotationStore()
                    self.assertFalse(store.enabled)
                    self.assertEqual(store.strategies[0]["cooldowns"], [900, 1800])
                    self.assertIn("server_is_overloaded", store.strategies[0]["keywords"])
                    edited = [store.strategies[0] | {"cooldowns": [900, 2700], "keywords": ["capacity"], "followup_minutes": 20}]
                    store.set_settings(edited, False, store.probe_model, store.settings_revision, "fixture")
                    self.assertEqual(app.RotationStore().strategies, edited)

    def test_model_policy_uses_operator_duration_and_keywords(self):
        self.accounts[1]["credentials"]["temp_unschedulable_rules"][0]["keywords"] = ["capacity"]
        strategy = {"id": "custom", "name": "容量", "keywords": ["capacity"],
                    "cooldowns": [900, 2700], "followup_minutes": 20, "minimum_spare": 2}
        first = replace(event("first", 0), messages=("server_is_overloaded capacity",))
        second = replace(event("second", 930), messages=("server_is_overloaded capacity",))
        spare = [event("spare-2", 920, "success", 2), event("spare-3", 921, "success", 3)]
        replay = Replay(self.accounts, [(1, MODEL, ORIGIN, ORIGIN + 900),
                                       (1, MODEL, ORIGIN + 930, ORIGIN + 1830)], 2, [strategy])
        first_decision, second_decision = replay.run([first, *spare, second])
        self.assertEqual(first_decision["event"], "native_cooldown")
        self.assertEqual(second_decision["event"], "recommend_45")
        self.assertEqual(second_decision["suggested_minutes"], 45)
        self.assertTrue(second_decision["can_extend"])

        replay = Replay(self.accounts, [], 2, [strategy])
        result = replay.run([first, *spare, replace(second, messages=("server_is_overloaded",))])
        self.assertEqual(len(result), 1)

    def test_model_mode_stock_defaults_and_write_health(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(
                app, AUTO_ROTATION_STATE_FILE=Path(td) / "state.json",
                MODEL_COOLDOWN_GROUP_ID=19, STOCK_ROTATION=True, PROBE_ENABLED=True):
            store = app.Store()
            rotation = store.rotation
            self.assertFalse(rotation.probe_enabled)
            rotation.set_settings(rotation.strategies, rotation.probe_enabled,
                                  rotation.probe_model, rotation.settings_revision)
            rotation.enabled = True
            rotation.capability_error = ""
            store.model_cooldown.value["unconfirmed_writes"] = 1
            store.update_rotation_readiness()
            self.assertIn("未确认", store.rotation_readiness["error"])

    def test_restart_and_rollback_do_not_enable_a_different_target_or_legacy_rotation(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(
                app, AUTO_ROTATION_STATE_FILE=Path(td) / "state.json", BASE_URL="https://stage.invalid",
                MODEL_COOLDOWN_GROUP_ID=19, MODEL_COOLDOWN_ENFORCE=True):
            rotation = app.RotationStore()
            rotation.enabled = True
            rotation.save()
            raw = json.loads(app.AUTO_ROTATION_STATE_FILE.read_text())
            self.assertFalse(raw["enabled"] or raw["resume_after_network"])
            self.assertTrue(app.RotationStore().enabled)
            for key, value in (("BASE_URL", "https://prod.invalid"), ("MODEL_COOLDOWN_GROUP_ID", 20),
                               ("MODEL_COOLDOWN_GROUP_ID", 0), ("MODEL_COOLDOWN_ENFORCE", False)):
                with patch.object(app, key, value):
                    self.assertFalse(app.RotationStore().enabled)
            del raw["model_target"]
            raw["enabled"] = True
            app.AUTO_ROTATION_STATE_FILE.write_text(json.dumps(raw))
            self.assertFalse(app.RotationStore().enabled)

    def test_replay_cache_keeps_only_matches_and_refreshes_when_keywords_change(self):
        observer = Observer(19, 2)
        row = {"id": 1, "ts": ORIGIN, "group_id": 19, "model": MODEL}
        read = Mock(return_value={"upstream_errors": [
            {"account_id": 1, "upstream_status_code": 503,
             "upstream_response_body": "server_is_overloaded capacity private text"}
        ]})
        observer.refresh([row], [], self.accounts, ORIGIN + 1, read)
        self.assertEqual(observer.calls[0].messages, ("server_is_overloaded",))
        strategy = {"id": "edited", "keywords": ["capacity"], "cooldowns": [900, 1800]}
        observer.refresh([row], [], self.accounts, ORIGIN + 2, read, strategies=[strategy])
        self.assertEqual(set(observer.calls[0].messages), {"server_is_overloaded", "capacity"})
        self.assertNotIn("private text", repr(observer.details))

    def test_custom_first_duration_and_native_conflicts(self):
        rule = self.accounts[1]["credentials"]["temp_unschedulable_rules"][0]
        rule["duration_minutes"] = 20
        strategy = {"id": "custom", "keywords": rule["keywords"], "cooldowns": [1200, 1800]}
        calls = [replace(event("first", 0), messages=("server_is_overloaded",)),
                 event("spare-2", 1198, "success", 2), event("spare-3", 1199, "success", 3),
                 replace(event("second", 1200), messages=("server_is_overloaded",))]
        windows = [(1, MODEL, ORIGIN, ORIGIN + 1200), (1, MODEL, ORIGIN + 1200, ORIGIN + 2400)]
        def run():
            return Replay(self.accounts, windows, 2, [strategy]).run(calls)
        self.assertEqual(run()[-1]["event"], "recommend_30")
        self.assertTrue(run()[-1]["can_extend"])
        strategy["cooldowns"][0] = 900
        self.assertEqual(run()[-1]["event"], "native_rule_mismatch")
        self.assertFalse(run()[-1]["can_extend"])
        strategy["cooldowns"][0] = 1200
        rule["keywords"] = ["different"]
        self.assertFalse(run()[-1]["can_extend"])

    def test_first_rule_sync_is_opt_in_versioned_and_preserves_other_rules(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(
                app, AUTO_ROTATION_STATE_FILE=Path(td) / "rotation.json",
                MODEL_COOLDOWN_GROUP_ID=19, MODEL_RULE_EDIT=False):
            store = app.RotationStore()
            account = profile() | {"platform": "openai", "group_ids": [19], "id": 1}
            rules = account["credentials"]["temp_unschedulable_rules"]
            rules[0]["duration_minutes"] = 20
            rules.append({"error_code": 429, "scope": "account"})
            client = Mock()
            client.get.return_value = {"data": account}
            payload = dict(account_id=1, strategy_id=store.strategies[0]["id"],
                           settings_revision=store.settings_revision)
            def check():
                return store.first_rule(client, payload, "operator", False)
            def sync():
                return store.first_rule(client, payload, "operator", True)
            payload["version"] = check()["version"]
            with self.assertRaises(ValueError):
                sync()
            with patch.object(app, "MODEL_RULE_EDIT", True):
                rules[0]["duration_minutes"] = 19
                with self.assertRaises(app.RotationConflict):
                    sync()
                payload["version"] = check()["version"]
                rules.append({"error_code": 503, "scope": "account"})
                with self.assertRaises(ValueError):
                    sync()
                rules.pop()
                account["group_ids"].append(20)
                with self.assertRaises(ValueError):
                    sync()
                account["group_ids"].pop()
                client.post.assert_not_called()
                with self.assertRaises(app.APIError):
                    sync()
                client.post.side_effect = lambda path, body: account["credentials"].update(body["credentials"])
                sync()
                body = client.post.call_args.args[1]
                self.assertEqual(set(body["credentials"]), {"temp_unschedulable_rules"})
                self.assertEqual(body["account_ids"], [1])
                self.assertEqual(body["credentials"]["temp_unschedulable_rules"][1], rules[1])
                self.assertFalse(check()["changed"])

    def test_activation_rejects_backend_without_native_extension(self):
        with patch.object(app, "unwrap", side_effect=lambda value: value):
            client = type("Client", (), {"get": lambda self, _: {"policy": True, "extend": False}})()
            with self.assertRaises(app.APIError):
                app.check_model_policy_support(client)

    def test_capability_requires_exact_positive_group(self):
        client = Mock()
        with patch.object(app, "MODEL_COOLDOWN_GROUP_ID", 19):
            for group in (None, 0, 39, True, "19", 19.0):
                client.get.return_value = {"protocol": "model-cooldown-cas-v1", "extend": True, "group_id": group}
                with self.assertRaises(app.APIError):
                    app.check_model_policy_support(client)

    def test_poll_extends_only_confirmed_repeat_once(self):
        with tempfile.TemporaryDirectory() as td, patch.multiple(
                app, AUTO_ROTATION_STATE_FILE=Path(td) / "state.json",
                MODEL_COOLDOWN_GROUP_ID=19, MODEL_COOLDOWN_ENFORCE=True):
            store = app.Store()
            now = int(time.time())
            started = now - 5
            accounts = {str(i): a | {"group_ids": [19], "platform": "openai", "id": i}
                        for i, a in self.accounts.items()}
            strategy = store.rotation.strategies[0]
            accounts["1"]["credentials"]["temp_unschedulable_rules"][0]["keywords"] = strategy["keywords"]
            accounts["1"]["extra"] = {"model_rate_limits": {MODEL: {"reason": {
                "triggered_at_unix": started, "until_unix": started + 900,
                "matched_keyword": "server_is_overloaded", "status_code": 503,
            }}}}
            store.rotation.enabled = True
            store.rotation.started_at = store.model_cooldown.started = now - 1100
            store.model_cooldown.native.add((1, MODEL, started - 915, started - 15))
            store.history_done = True
            store.usage_history_before = datetime.fromtimestamp(now - 6000, timezone.utc)
            store.value["sources"] = {k: {"state": "ok"} for k in ("accounts", "usage", "upstream")}
            store.source_cursors = {"usage": now, "upstream": now}
            store.value["usage_logs"] = [
                dict(id=i, group_id=19, account_id=i, model=MODEL, ts=started - 4) for i in (2, 3)]
            store.value["upstream_errors"] = [
                dict(id=i, group_id=19, model=MODEL, ts=t, request_id=str(i))
                for i, t in enumerate([started - 915, started], 1)]
            client = Mock()
            def get(path):
                if path.endswith("/capabilities"):
                    return {"protocol": "model-cooldown-cas-v1", "extend": True, "group_id": 19}
                if path.endswith("/accounts/1"):
                    return accounts["1"]
                return {"upstream_errors": [
                    {"account_id": 1, "upstream_status_code": 503, "message": "server_is_overloaded"}]}
            client.get.side_effect = get
            client.post.return_value = {"account_id": 1, "model": MODEL, "triggered_at_unix": started,
                                        "until_unix": started + 1800}
            with patch.object(app, "Client", return_value=client), patch.object(app.time, "sleep"):
                for _ in range(2):
                    store._ensure_model_cooldown(accounts)
                    store.model_cooldown_thread.join(2)
                    self.assertTrue(store.model_cooldown.decisions[0]["applied"])
            client.post.assert_called_once_with("/api/v1/admin/accounts/1/model-cooldown/extend",
                {"group_id": 19, "model": MODEL, "triggered_at_unix": started, "minutes": 30})

    def test_escalation_and_reset(self):
        results = self.replay([
            event("first", 0), event("other-model", 500, "success", model=OTHER),
            event("spare2", 905, "success", 2), event("spare3", 912, "success", 3),
            event("second", 930), event("spare2-again", 1800, "success", 2),
            event("spare3-again", 1820, "success", 3), event("third", 1870),
            event("first-ok", 2800, "success"), event("second-ok", 2810, "success"),
        ])
        self.assertEqual(
            [x["event"] for x in results],
            ["native_cooldown", "recommend_30", "recommend_30", "first_success", "reset_base"],
        )
        self.assertEqual([x["suggested_minutes"] for x in results], [15, 30, 30, None, 15])
        self.assertTrue(all(not x["applied"] for x in results))

    def test_persisted_window_and_dedup(self):
        results = self.replay([
            event("first", 0, request="same"), event("duplicate", 7, request="same"),
            event("before-actual-expiry", 904), event("new-return", 1840),
        ], [(1, MODEL, ORIGIN, ORIGIN + 910)])
        self.assertEqual(
            [x["event"] for x in results],
            ["native_cooldown", "during_native_cooldown", "hold_for_capacity"],
        )
        self.assertEqual(results[0]["native_until_basis"], "observed_native_state")
        self.assertEqual(results[-1]["consecutive_overloads"], 2)

    def test_third_overload_does_not_add_a_third_tier(self):
        calls = [
            event("first", 0), event("second", 930), event("third", 2760),
            event("spare-2", 2750, "success", 2), event("spare-3", 2751, "success", 3),
        ]
        results = self.replay(calls, [
            (1, MODEL, ORIGIN + 930, ORIGIN + 1830),
            (1, MODEL, ORIGIN + 930, ORIGIN + 2730),
            (1, MODEL, ORIGIN + 2760, ORIGIN + 3660),
        ])
        self.assertEqual(results[-1]["event"], "recommend_30")
        self.assertEqual(results[-1]["cooldown_key"], MODEL)

    def test_one_success_retains_the_confirmed_tier_on_recurrence(self):
        calls = [
            event("first", 0), event("second", 930), event("successful-return", 2750, "success"),
            event("spare-2", 2751, "success", 2), event("spare-3", 2752, "success", 3),
            event("overload-after-one-success", 2760), event("next-success", 4570, "success"),
            event("second-success", 4580, "success"),
        ]
        results = self.replay(calls, [
            (1, MODEL, ORIGIN + 930, ORIGIN + 2730),
            (1, MODEL, ORIGIN + 2760, ORIGIN + 4560),
        ])
        self.assertEqual(
            [r["event"] for r in results[2:]],
            ["first_success", "recommend_30", "first_success", "reset_base"],
        )

    def test_enforcement_requires_active_new_scope_and_matching_receipt(self):
        observer = Observer(19, 2, enforce=True)
        observer.started = ORIGIN
        calls = []

        def extend(account_id, request):
            calls.append((account_id, request))
            return {
                "account_id": account_id, "model": OTHER if len(calls) == 1 else request["model"],
                "triggered_at_unix": request["triggered_at_unix"],
                "until_unix": request["triggered_at_unix"] + request["minutes"] * 60,
            }

        item = {"event": "recommend_30", "account_id": 1, "cooldown_key": MODEL,
                "triggered_at_unix": ORIGIN, "timestamp": ORIGIN + 8, "native_until": ORIGIN + 900,
                "applied": False, "can_extend": True, "suggested_minutes": 30}
        outside = item | {"timestamp": ORIGIN - 1}
        expired = item | {"native_until": ORIGIN + 11}
        hold = item | {"event": "hold_for_capacity"}
        observer.apply_decisions([outside, expired, hold, item | {"can_extend": False}], extend, ORIGIN + 12)
        observer.apply_decisions([item], extend, ORIGIN + 12, enabled_since=ORIGIN + 9)
        self.assertEqual(calls, [])
        observer.apply_decisions([item], extend, ORIGIN + 12)
        self.assertEqual(item["application"], "unconfirmed_receipt")
        self.assertFalse(item["applied"])
        observer.apply_decisions([item], extend, ORIGIN + 13)
        self.assertEqual(len(calls), 1)
        item = item | {"triggered_at_unix": ORIGIN + 1, "native_until": ORIGIN + 901}
        observer.apply_decisions([item], extend, ORIGIN + 13)
        self.assertTrue(item["applied"])
        self.assertEqual(item["applied_until"], ORIGIN + 1801)
        repeated = item | {"applied": False}
        observer.apply_decisions([repeated], extend, ORIGIN + 14)
        self.assertTrue(repeated["applied"])
        self.assertEqual([r["triggered_at_unix"] for _, r in calls], [ORIGIN, ORIGIN + 1])

    def test_write_requires_previous_window_and_spare_capacity_at_dispatch(self):
        calls = [event("first", 0), event("s2", 914, "success", 2),
                 event("s3", 915, "success", 3), event("repeat", 920)]
        windows = [(1, MODEL, ORIGIN + 920, ORIGIN + 1820)]
        observer = Observer(19, 2, True)
        observer.started = ORIGIN - 1
        post = Mock(side_effect=TimeoutError)
        def dispatch():
            replay = Replay(self.accounts, windows, 2)
            decisions = replay.run(calls)
            with patch("model_cooldown.time.time", return_value=ORIGIN + 925):
                observer.apply_decisions(decisions, post, ORIGIN + 925, replay=replay)
            return decisions[1]["application"]
        self.assertEqual(dispatch(), "previous_window_unconfirmed")
        windows.append((1, MODEL, ORIGIN, ORIGIN + 900))
        calls.append(event("spare-overload", 921, account=2))
        self.assertEqual(dispatch(), "capacity_changed")
        post.assert_not_called()
        calls.pop()
        self.assertEqual(dispatch(), "TimeoutError")
        self.assertEqual(dispatch(), "TimeoutError")
        post.assert_called_once()

    def test_rotation_log_merges_confirmed_model_cooldowns_with_legacy_events(self):
        with tempfile.TemporaryDirectory() as data:
            with patch.object(app, "AUTO_ROTATION_STATE_FILE", Path(data) / "state.json"):
                store = app.Store()
        observer = Observer(19, 2)
        decisions = self.replay([
            event("confirmed", 0), event("estimated", 10, model=OTHER),
            event("confirmed-extension", 930), event("spare-2", 920, "success", 2),
            event("spare-3", 923, "success", 3),
        ], [(1, MODEL, ORIGIN, ORIGIN + 900), (1, MODEL, ORIGIN + 930, ORIGIN + 1830)])
        decisions[-1].update(applied=True, applied_until=ORIGIN + 2730)
        observer.decisions = list(reversed(decisions))
        observer.confirmed_decisions = [item for item in observer.decisions if item.get("cooldown_key")]
        observer.names = {1: "account01"}
        store.model_cooldown = observer
        legacy = {"at": "2020-01-01T00:00:00+08:00", "action": "removed", "account_id": 2, "group_id": 19}
        store.rotation.events = [legacy]
        _, result = store.snapshot(None, None)
        rows = result["rotation"]["events"]
        self.assertEqual([row["action"] for row in rows], ["model_extended", "model_cooled", "removed"])
        self.assertEqual([row["cooldown_model"] for row in rows[:2]], [MODEL, MODEL])
        self.assertEqual([row["duration_seconds"] for row in rows[:2]], [1800, 900])
        self.assertEqual(rows[0]["account_name"], "account01")
        self.assertEqual(rows[-1], legacy)

    def test_gap_and_non_overload_break_first_return_condition(self):
        results = self.replay([
            event("first", 0), event("other", 920, "error"), event("second", 1000),
            event("long-gap", 4500),
        ])
        self.assertEqual(
            [(x["event"], x["consecutive_overloads"]) for x in results],
            [("native_cooldown", 1), ("other_error", 1), ("native_cooldown", 1), ("native_cooldown", 1)],
        )

    def test_reserve_uses_the_same_model_and_excludes_cooling_accounts(self):
        results = self.replay([
            event("first", 0), event("healthy2", 603, "success", 2),
            event("unhealthy2", 610, "overload", 2), event("other3", 905, "success", 3, OTHER),
            event("healthy4", 910, "success", 4), event("second", 940),
        ])
        self.assertEqual(results[-1]["event"], "hold_for_capacity")
        self.assertEqual(results[-1]["spare_accounts_estimate"], 1)

    def test_only_explicit_upstream_overload_can_trigger(self):
        row = {"id": 81, "created_at": "2026-12-04T02:00:00Z", "requested_model": MODEL,
               "request_id": "private", "message": "Recovered upstream error 503", "account_id": 4}
        calls = upstream_calls(row, {"upstream_errors": [
            {"account_id": 3, "upstream_status_code": 503, "message": "server_is_overloaded"},
            {"account_id": 4, "upstream_status_code": 503, "message": "service unavailable"},
        ]})
        self.assertEqual([(a.account, a.outcome) for a in calls], [(3, "overload"), (4, "error")])
        self.assertNotEqual(calls[0].request, row["request_id"])

    def test_observer_reuses_details_and_filters_group_and_records(self):
        observer = Observer(19, 2)
        accounts = {"1": profile() | {"name": "account01"}}
        upstream = [{"id": 1, "ts": ORIGIN, "group_id": 19, "model": MODEL,
                     "request_id": "private"}, {"id": 2, "ts": ORIGIN, "group_id": 20}]
        usage = [
            {"id": 3, "ts": ORIGIN + 100, "group_id": 19, "model": OTHER, "account_id": 1,
             "inbound_endpoint": "/v1/responses", "request_id": "private"},
            {"id": 4, "ts": ORIGIN + 100, "group_id": 20, "model": MODEL, "account_id": 1},
        ]
        fetched = []
        def detail(id):
            fetched.append(id)
            return {"upstream_errors": [
                {"account_id": 1, "upstream_status_code": 503, "message": "server_is_overloaded"}
            ]}
        for _ in range(2):
            observer.refresh(upstream, usage, accounts, ORIGIN + 1000, detail)
        self.assertEqual(fetched, [1])
        payload = observer.snapshot({"account": ["account01"], "limit": ["1"]})
        self.assertEqual(payload["calls_total"], 2)
        self.assertEqual(payload["state"], "ready")
        self.assertEqual(payload["calls"][0]["model"], OTHER)
        self.assertNotIn("request", payload["calls"][0])
        self.assertNotIn("id", payload["decisions"][0])

    def test_detail_budget_and_partial_does_not_publish_advice(self):
        observer = Observer(19, 2)
        rows = [{"id": i, "ts": ORIGIN, "group_id": 19, "model": MODEL} for i in range(1, 24)]
        detail = {"upstream_errors": [{"account_id": 1, "upstream_status_code": 503,
                                      "message": "server_is_overloaded"}]}
        def load(_):
            return detail
        observer.refresh(rows, [], {"1": profile()}, ORIGIN+10, load)
        snapshot = observer.snapshot({})
        self.assertEqual(snapshot["state"], "loading")
        self.assertEqual(snapshot["pending_details"], 3)
        self.assertFalse(snapshot["decisions"])
        observer.refresh(rows, [], {"1": profile()}, ORIGIN+10, load)
        self.assertEqual(observer.snapshot({})["state"], "ready")
        observer.set_waiting("source unavailable")
        self.assertFalse(observer.snapshot({})["decisions"])

    def test_api_inherits_host_proxy_auth_and_opt_in(self):
        handler = object.__new__(app.Handler)
        handler.path = "/api/model-cooldown"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {"Host": "localhost:8095"}
        with patch.object(app, "REMOTE_BIND_REQUIRES_OPERATOR", True), \
             patch.object(app, "AUDIT_PROXY_SECRET", "x"*32), \
             patch.object(app.store, "model_cooldown", Observer(19, 2)), \
             patch.object(handler, "send_json", side_effect=lambda status, *a: status), \
             patch.object(handler, "send_bytes", side_effect=lambda status, *a: status):
            self.assertEqual(handler.do_GET(), 403)
            handler.headers |= {"X-Ops-Proxy-Secret": "x"*32, "X-Ops-Operator": "test"}
            self.assertEqual(handler.do_GET(), 200)
            handler.headers["Host"] = "unknown.example"
            self.assertEqual(handler.do_GET(), 403)
            handler.headers["Host"] = "localhost:8095"
            with patch.object(app.store, "model_cooldown", None):
                handler.do_GET()
                self.assertEqual(handler.send_bytes.call_args.args[0], 404)


if __name__ == "__main__":
    unittest.main()
