import json
import io
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

with tempfile.TemporaryDirectory() as import_data:
    with patch.dict(os.environ, {"AUTO_ROTATION_STATE_FILE": str(Path(import_data) / "state.json")}):
        import app


class FakeClient:
    def __init__(self):
        self.groups = {1: {10, 20, 30}, 2: {10}}
        self.writes = []
        self.mode = "normal"
        self.unreadable = False
        self.failed_source = ""
        self.history_starts = []
        self.since_calls = []
        self.unreadable_account_ids = set()
        self.before_change_group = None
        self.detail_overrides = {}
        self.probes = []
        self.receipts = {}
        self.versions = {}

    def get(self, path, query=None, *, deadline=None):
        if path.endswith("/accounts"):
            if self.failed_source == "accounts":
                raise app.APIError("账号分页不可用")
            return {"items": [{"id": n, "group_ids": sorted(g)} for n, g in self.groups.items()]}
        if path.endswith("/groups"):
            return {"items": [{"id": 10, "name": "生产"}]}
        if self.unreadable:
            raise app.APIError("回读超时")
        account_id = int(path.rsplit("/", 1)[1])
        if account_id in self.unreadable_account_ids:
            raise app.APIError("账号详情读取失败")
        account = {"id": account_id, "platform": "openai", "type": "oauth", "status": "active", "schedulable": True,
                   "credentials": {"model_mapping": {"gpt-6-sol": "gpt-6-sol"}}}
        account.update(self.detail_overrides.get(account_id, {}))
        if self.groups[account_id]:
            account["groups"] = [{"id": g} for g in self.groups[account_id]]
        return {"data": account}

    def put(self, path, payload):
        account_id = int(path.rsplit("/", 1)[1])
        requested = set(payload["group_ids"])
        self.writes.append((account_id, requested))
        if self.mode not in {"mismatch", "timeout_no_apply"}:
            self.groups[account_id] = requested
        if self.mode == "timeout_then_unreadable":
            self.unreadable = True
        if self.mode.startswith("timeout"):
            raise app.APIError("写入超时")

    def check_rotation_support(self, probe, action="remove"):
        return None

    def change_group(self, account_id, command):
        operation = command["operation_id"]
        if operation in self.receipts:
            return self.receipts[operation]
        if self.before_change_group:
            self.before_change_group()
        aid, gid, member = int(account_id), command["group_id"], command["member"]
        previous = self.versions.get((aid, gid))
        if member and (command["restore_of"], command["expected_membership_version"]) != previous:
            raise app.RejectedWrite("成员关系已被接管", 409)
        if str(aid) in self.unreadable_account_ids:
            raise app.RejectedWrite("无权限", 403)
        groups = set(self.groups[aid])
        if member:
            groups.add(gid)
        else:
            groups.discard(gid)
        try:
            self.put(f"/accounts/{aid}", {"group_ids": sorted(groups)})
        finally:
            applied = self.mode not in {"timeout_no_apply", "mismatch"}
            self.receipts[operation] = {"status": "applied" if applied else "rejected", "changed": applied, "http_status": 409,
                                        "account_id": aid, "group_id": gid, "member": member, "operation_id": operation,
                                        "membership_version": "v-" + operation}
            if applied:
                self.versions[aid, gid] = (operation, "v-" + operation)
        return self.receipts[operation]

    def operation_result(self, operation):
        if self.unreadable:
            raise app.APIError("操作结果待核对")
        if operation not in self.receipts:
            raise app.OperationNotRecorded("尚无回执")
        return self.receipts[operation]

    def probe_account(self, operation, model):
        self.probes.append((str(self.receipts[operation]["account_id"]), model))

    def head(self, path):
        if self.failed_source == "logs_missing" and path == app.ENDPOINTS["logs"]:
            raise app.APIError(f"HTTP 404 {path}: not found")
        if self.failed_source == "logs" and path == app.ENDPOINTS["logs"]:
            raise app.APIError("请求日志暂时超时")
        if path == app.ENDPOINTS["logs"]:
            return [{"id": 1, "status_code": 200, "created_at": app.now()}]
        return []

    def window(self, path, start, end, on_page):
        self.history_starts.append(start)
        self.head(path)

    def since(self, path, start, end):
        self.since_calls.append((path, start, end))
        return self.head(path)

    def usage_window(self, start, end, on_page):
        if self.failed_source == "usage":
            raise app.APIError("用量接口暂时超时")
        return None

    account_index = app.Client.account_index


class OpsRegressionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        override = patch.object(app, "AUTO_ROTATION_STATE_FILE", Path(directory.name) / "state.json")
        override.start()
        self.addCleanup(override.stop)
        mutation_path = patch.object(app, "GROUP_MUTATION_PATH", "/api/v1/admin/accounts/{account_id}/group-memberships")
        mutation_path.start()
        self.addCleanup(mutation_path.stop)
        self.client = FakeClient()
        self.rotation = app.RotationStore()
        self.rotation.enabled = False
        self.rotation.probe_enabled = False
        self.rotation.set_settings([
            {"id": "one", "name": "过载", "platforms": ["openai"], "group_ids": [10], "status_codes": [503], "keywords": ["overloaded"], "cooldowns": [60, 120]},
        ], False, self.rotation.probe_model, self.rotation.settings_revision)
        self.accounts = {"1": {"id": 1, "group_ids": [10, 20], "platform": "openai", "status": "active", "schedulable": True}, "2": {"id": 2, "group_ids": [10], "platform": "openai", "status": "active", "schedulable": True}}
        self.error = {"id": 1, "account_id": 1, "group_id": 10, "status_code": 503, "message": "overloaded", "platform": "openai", "model": "gpt-6-sol"}

    def removal_id(self):
        return self.rotation.entries["1:10"]["remove_command"]["operation_id"]

    def remove(self, **kwargs):
        self.rotation.handle_error(self.client, self.error, self.accounts, 100, **kwargs)

    def setup_stock_scheduling(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        ledger = app.account_monitor.ResetCardActions(app.AUTO_ROTATION_STATE_FILE.with_suffix(".sqlite3"), "fixture")
        for override in (patch.object(app.store, "rotation", self.rotation),
                         patch.object(app, "schedule_journal", app.account_monitor.ScheduleJournal(ledger)),
                         patch.object(app, "STOCK_ROTATION", True), patch.object(app, "API_KEY", "fixture"),
                         patch.object(app, "Client", return_value=self.client)):
            override.start()
            self.addCleanup(override.stop)
        return dict(self.error, created_at="1970-01-01T00:01:39Z")

    def test_pilot_only_handles_overload_for_enrolled_account_and_group(self):
        error = self.setup_stock_scheduling()
        self.client.groups[3] = {10}
        self.accounts["3"] = {**self.accounts["2"], "id":3}
        with patch.multiple(app, TUNING_ACCOUNTS={2}, TUNING_ACCOUNT_IDS={"2"}, TUNING_GROUP_IDS={"10"}, TUNING_GROUPS={10}):
            self.rotation.run(self.client, [dict(error, account_id=2, id=22)], self.accounts, 100)
            self.assertEqual(self.client.writes, [])
            self.rotation.run(self.client, [error], self.accounts, 101)
            self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_pilot_pause_preserves_existing_hold_only_on_definite_rejection(self):
        self.setup_stock_scheduling()
        tuner = app.account_tuning.Tuning(app.schedule_journal.store)
        with patch.multiple(app, TUNING_ENABLED=True, TUNING_READY=False, TUNING_ACCOUNTS={2}, account_tuner=tuner):
            with patch.object(app, "begin_schedule_change", side_effect=app.RotationConflict("capacity")):
                status, result = app.account_schedule(2, "operator", expected=True, desired=False)
                self.assertEqual((status, result["tuning_hold"]), (409, False))
            with patch.object(self.client, "post", side_effect=app.RejectedWrite("denied", 403), create=True):
                for prior in (False, True):
                    if prior:
                        tuner.hold(2)
                    status, result = app.account_schedule(2, "operator", expected=True, desired=False)
                    self.assertEqual((status, result["tuning_hold"]), (403, prior))

    def test_pilot_uncertain_pause_keeps_tuning_on_hold(self):
        self.setup_stock_scheduling()
        tuner = app.account_tuning.Tuning(app.schedule_journal.store)
        with patch.multiple(app, TUNING_ENABLED=True, TUNING_READY=False, TUNING_ACCOUNTS={2}, account_tuner=tuner), patch.object(self.client, "post", side_effect=TimeoutError, create=True):
            status, result = app.account_schedule(2, "operator", expected=True, desired=False)
            self.assertEqual((status, result["tuning_hold"]), (502, True))
            self.assertIsNotNone(app.schedule_journal.pending(2))

    def test_stock_skips_pending_pause_even_after_restart(self):
        error = self.setup_stock_scheduling()
        with patch.object(self.client, "post", create=True, side_effect=app.APIError("delayed pause")) as write:
            status, result = app.account_schedule(2, "operator", expected=True, desired=False)
            self.assertEqual((status, result["outcome"]), (502, "pending"))
            write.assert_called_once()
        ledger = app.schedule_journal.store
        reopened = app.account_monitor.ResetCardActions(ledger.database, "fixture")
        with patch.object(app, "schedule_journal", app.account_monitor.ScheduleJournal(reopened)):
            self.rotation.run(self.client, [error], self.accounts, 100)
        self.assertEqual(self.client.writes, [])
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        # After the operator verifies that the delayed pause did not take effect,
        # the still-fresh original 503 can be retried without a new error.
        status, result = app.account_schedule(2, "operator", acknowledge=result["operation_id"])
        self.assertEqual((status, result["schedulable"]), (200, True))
        self.rotation.run(self.client, [], self.accounts, 101)
        self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_stock_rechecks_if_pause_is_confirmed_during_standby_read(self):
        error = self.setup_stock_scheduling()
        started = []
        raw_get = self.client.get

        def get(path, query=None, **kwargs):
            old_state = raw_get(path, query, **kwargs)
            if path.endswith("/accounts/2") and not started:
                started.append(True)
                status, result = app.account_schedule(2, "operator", expected=True, desired=False)
                self.assertEqual((status, result["outcome"]), (200, "confirmed"))
            return old_state

        def pause(path, body):
            self.client.detail_overrides[2] = dict(body)

        with patch.object(self.client, "get", get), patch.object(self.client, "post", pause, create=True):
            self.rotation.run(self.client, [error], self.accounts, 100)
            self.rotation.run(self.client, [], self.accounts, 101)
        self.assertTrue(started)
        self.assertEqual(self.client.writes, [])

    def test_pause_after_quarantine_checks_other_healthy_group_members(self):
        error = self.setup_stock_scheduling()
        self.rotation.run(self.client, [error], self.accounts, 100)
        self.assertEqual(self.client.writes, [(1, {20, 30})])
        raw_get = self.client.get

        def read_directory(path, query=None, **kwargs):
            if path.endswith("/accounts"):
                return {"items": [raw_get(f"/accounts/{aid}")["data"] for aid in self.client.groups]}
            return raw_get(path, query, **kwargs)

        def pause(path, body):
            self.client.detail_overrides[2] = dict(body)

        with patch.object(self.client, "get", read_directory), patch.object(self.client, "post", side_effect=pause, create=True) as write:
            status, result = app.account_schedule(2, "operator", expected=True, desired=False)
            self.assertEqual((status, result["outcome"]), (409, "not_sent"))
            write.assert_not_called()
            def expired(path, *args, **kwargs):
                if path.endswith("/accounts"):
                    raise app.CapacityDeferred("deadline")
                return raw_get(path, *args, **kwargs)

            with patch.object(self.client, "get", expired):
                status, result = app.account_schedule(2, "operator", expected=True, desired=False)
                self.assertEqual((status, result["outcome"]), (503, "not_sent"))
                write.assert_not_called()
            self.client.groups[3] = {10}
            # Earlier state files may store numeric timestamps as strings.
            self.rotation.entries["3:10"] = {"account_id": 3, "group_id": 10, "status": "ready",
                                             "errors": [], "restored_at": str(time.time())}
            self.rotation.recent_failures[json.dumps(["openai", "10", ""])] = {"3": time.time() - 10}
            status, result = app.account_schedule(2, "operator", expected=True, desired=False)
            self.assertEqual((status, result["outcome"]), (200, "confirmed"))
            write.assert_called_once()

    def test_late_pause_directory_result_releases_account_lock_and_cannot_dispatch(self):
        error = self.setup_stock_scheduling()
        self.rotation.run(self.client, [error], self.accounts, 100)
        self.client.groups[3] = {10}  # The eventual directory response would allow pausing account 2.
        get = self.client.get
        release = threading.Event()
        list_reads = []

        def directory(path, query=None, **kwargs):
            if path.endswith("/accounts"):
                list_reads.append(threading.current_thread())
                if not release.wait(3):
                    raise AssertionError("test did not release the directory")
                return {"items": [get(f"/accounts/{aid}")["data"] for aid in self.client.groups]}
            return get(path, query, **kwargs)

        def pause(path, body):
            self.client.detail_overrides[2] = dict(body)

        with (patch.object(app, "STOCK_SCAN_SECONDS", .1), patch.object(self.client, "get", directory),
              patch.object(self.client, "post", side_effect=pause, create=True) as write):
            try:
                start = time.monotonic()
                status, result = app.account_schedule(2, "operator", expected=True, desired=False)
                self.assertLess(time.monotonic() - start, 1)
                self.assertEqual((status, result["outcome"]), (503, "not_sent"))
                self.assertEqual(app.account_schedule(2, "operator")[0], 200)
                self.assertEqual(app.account_schedule(2, "operator", expected=True, desired=False)[0], 503)
                self.assertEqual(len(list_reads), 1)
            finally:
                release.set()
                for thread in list_reads:
                    thread.join(1)
            self.assertFalse(list_reads[0].is_alive())
            self.assertIsNone(app.schedule_journal.pending(2))
            write.assert_not_called()
            status, result = app.account_schedule(2, "operator", expected=True, desired=False)
            self.assertEqual((status, result["outcome"]), (200, "confirmed"))
            write.assert_called_once()

    def test_empty_baseline_survives_restart_and_first_new_error_rotates(self):
        self.rotation.started_at = 0
        self.rotation.run(self.client, [], self.accounts, 10, allow_new_rotations=False)
        self.assertFalse(self.rotation.baseline_complete)
        self.rotation.run(self.client, [], self.accounts, 11)
        restored = app.RotationStore()
        self.assertTrue(restored.baseline_complete)
        self.assertFalse(restored.seen_error_ids)
        restored.enabled = True
        restored.started_at = 0
        restored.run(self.client, [dict(self.error, created_at="1970-01-01T00:00:12Z")], self.accounts, 12)
        self.assertEqual(self.client.groups[1], {20, 30})

    def test_legacy_and_idless_baseline(self):
        path = app.AUTO_ROTATION_STATE_FILE
        legacy = json.loads(path.read_text())
        legacy.pop("baseline_complete")
        legacy["seen_error_ids"] = ["upstream:123"]
        path.write_text(json.dumps(legacy))
        self.assertTrue(app.RotationStore().baseline_complete)
        legacy["seen_error_ids"] = []
        path.write_text(json.dumps(legacy))
        rotation = app.RotationStore()
        rotation.enabled = True
        rotation.started_at = 11
        event = dict(self.error, id=None, created_at="1970-01-01T00:00:10Z")
        rotation.run(self.client, [event], self.accounts, 10)
        self.assertIn(app.error_dedup_id(event), rotation.seen_error_ids)
        self.assertFalse(self.client.writes)

    def test_damaged_state_is_preserved_and_repaired_file_recovers_account(self):
        self.remove()
        self.rotation.save()
        path = app.AUTO_ROTATION_STATE_FILE
        backup = path.read_bytes()
        for damaged in (b"{", b"{}", b'{"entries":{"1:10":null}}', b"\xff"):
            with self.subTest(contents=damaged):
                path.write_bytes(damaged)
                rotation = app.RotationStore()
                with self.assertRaises(app.RotationStorageError):
                    rotation.set_enabled(True)
                with self.assertRaises(app.RotationStorageError):
                    rotation.run(self.client, [], self.accounts, 200)
                self.assertEqual(path.read_bytes(), damaged)
                self.assertEqual(len(self.client.writes), 1)
        path.unlink()
        with self.assertRaises(app.RotationStorageError):
            rotation.restore_one(self.client, self.accounts, "1:10", 200, "old")
        self.assertFalse(path.exists())
        path.write_bytes(backup)
        rotation.run(self.client, [], self.accounts, 200)
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertFalse(rotation.storage_error)

    def test_runtime_corruption_blocks_group_changes(self):
        self.remove()
        self.rotation.save()
        path = app.AUTO_ROTATION_STATE_FILE
        path.write_bytes(b"damaged")
        with self.assertRaises(app.RotationStorageError):
            self.rotation.restore_one(self.client, self.accounts, "1:10", 300, self.removal_id())
        self.assertEqual(path.read_bytes(), b"damaged")
        self.assertEqual(len(self.client.writes), 1)

    def test_settings_and_toggle_rollback_if_disk_write_fails(self):
        store = app.Store()
        rotation = store.rotation
        before = rotation.snapshot()
        original = app.AUTO_ROTATION_STATE_FILE.read_bytes()
        handler = object.__new__(app.Handler)
        handler.allowed_write = lambda: True
        handler.send_json = lambda code, body: (code, body)
        for route in ("settings", "toggle"):
            data = {"enabled": True} if route == "toggle" else {
                "cooldowns_hours": [2], "strategies": [], "probe_enabled": True, "settings_revision": rotation.settings_revision}
            payload = json.dumps(data).encode()
            handler.headers = {"Content-Length": str(len(payload))}
            handler.rfile = io.BytesIO(payload)
            handler.path = "/api/rotation/" + route
            with patch.object(app, "store", store), patch.object(app, "Client", return_value=self.client), patch.object(Path, "replace", side_effect=PermissionError()):
                code, _ = handler.do_POST()
            self.assertEqual(code, 503)
            self.assertTrue(rotation.storage_error)
            for key in ("enabled", "probe_enabled", "strategies", "settings_revision", "cooldowns", "events"):
                self.assertEqual(rotation.snapshot()[key], before[key])
            self.assertEqual(app.AUTO_ROTATION_STATE_FILE.read_bytes(), original)
            rotation.ensure_storage()

    def test_write_ahead_failure_never_claims_an_unissued_removal(self):
        with patch.object(Path, "replace", side_effect=PermissionError()):
            with self.assertRaises(app.RotationStorageError):
                self.remove()
        self.assertFalse(self.client.writes)
        self.assertNotIn(app.error_dedup_id(self.error), self.rotation.seen_error_ids)
        self.client.groups[1].remove(10)  # An administrator later removes the membership.
        self.rotation.run(self.client, [], self.accounts, 500)
        self.assertFalse(self.rotation.snapshot()["active"])
        self.assertFalse(self.client.writes)

    def test_unissued_restore_is_not_marked_pending(self):
        self.remove()
        self.rotation.save()
        with patch.object(Path, "replace", side_effect=PermissionError()), self.assertRaises(app.RotationStorageError):
            self.rotation.restore_one(self.client, self.accounts, "1:10", 110, self.removal_id())
        self.assertNotIn("restore_pending_groups", self.rotation.entries["1:10"])
        self.assertEqual(len(self.client.writes), 1)
        self.assertTrue(self.rotation.restore_one(self.client, self.accounts, "1:10", 111, self.removal_id()))
        self.assertEqual(len(self.client.writes), 2)

    def test_restart_after_restore_intent_replays_original_once(self):
        self.remove()
        with patch.object(self.rotation, "process_command", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.rotation.restore_due(self.client, self.accounts, 161)
        recovered = app.RotationStore()
        command = recovered.entries["1:10"]["restore_command"].copy()
        recovered.probe_enabled = True
        with patch.object(self.client, "change_group", wraps=self.client.change_group) as post:
            recovered.run(self.client, [], self.accounts, 163)
            app.RotationStore().run(self.client, [], self.accounts, 400)
            post.assert_called_once_with("1", command)
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertEqual(self.client.probes, [("1", self.error["model"])])
        self.assertEqual(app.RotationStore().entries["1:10"]["status"], "ready")

    def test_restore_replay_requires_scope_probe_and_original_membership_version(self):
        self.remove()
        with patch.object(self.rotation, "process_command", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.rotation.restore_due(self.client, self.accounts, 161)
        recovered = app.RotationStore()
        recovered.probe_enabled = True
        with patch.object(self.client, "change_group", wraps=self.client.change_group) as post:
            recovered.reconcile_pending(self.client, self.accounts, 162, can_restore=False)
            with patch.object(self.client, "operation_result", side_effect=app.APIError("回查超时")):
                recovered.reconcile_pending(self.client, self.accounts, 163)
            with patch.object(self.client, "probe_account", side_effect=app.APIError("模型不可用")):
                recovered.reconcile_pending(self.client, self.accounts, 164)
            recovered.reconcile_pending(self.client, self.accounts, 200)
            post.assert_not_called()
            self.client.versions[1, 10] = ("human", "new-version")
            recovered.reconcile_pending(self.client, self.accounts, 765)
            self.assertEqual(post.call_count, 1)
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(recovered.entries["1:10"]["rejection_status"], 409)

    def test_lookup_missing_receipt_is_distinct_from_denial_or_mismatched_body(self):
        client = app.Client("https://monitor.invalid", "")
        op = "0" * 32
        absent = {"status": "not_received", "operation_id": op}
        other = dict(absent, operation_id="other")
        for status, payload, expected in (
            (404, {}, app.APIError), (404, other, app.APIError),
            (404, absent, app.OperationNotRecorded), (403, absent, app.APIError), (503, {}, app.APIError),
        ):
            response = app.urllib.error.HTTPError(client.base_url, status, "", {}, io.BytesIO(json.dumps(payload).encode()))
            with patch.object(client, "_urlopen", side_effect=response), self.assertRaises(expected) as caught:
                client.operation_result(op)
            self.assertIs(type(caught.exception), expected)
        with patch.object(client, "get", return_value=absent):
            with self.assertRaises(app.OperationNotRecorded):
                client.operation_result(op)
        with patch.object(client, "get", return_value=other):
            self.assertEqual(client.operation_result(op), other)

    def test_stale_restore_does_not_end_new_quarantine(self):
        self.remove()
        first = self.removal_id()
        self.rotation.restore_due(self.client, self.accounts, 161)
        self.rotation.handle_error(self.client, dict(self.error, id=2), self.accounts, 170)
        second = self.removal_id()
        self.assertNotEqual(first, second)
        with self.assertRaises(app.RotationConflict):
            self.rotation.restore_one(self.client, self.accounts, "1:10", 171, first)
        self.assertNotIn(10, self.client.groups[1])
        self.assertEqual(len(self.rotation.entries["1:10"]["errors"]), 2)
        self.assertTrue(self.rotation.restore_one(self.client, self.accounts, "1:10", 172, second))

    def test_repeated_operator_state_requests_are_idempotent(self):
        with patch.object(app, "Client", return_value=self.client):
            self.rotation.set_enabled(True)
            started = self.rotation.started_at
            self.rotation.set_enabled(True)
            self.assertEqual(self.rotation.started_at, started)
            self.rotation.set_enabled(False)
            events = list(self.rotation.events)
            self.assertFalse(self.rotation.set_enabled(False))
            self.assertEqual(self.rotation.events, events)
        self.assertFalse(app.RotationStore().enabled)

    def test_settings_conflict_survives_reload_and_does_not_replace_new_scope(self):
        revision = self.rotation.settings_revision
        strategies = [dict(self.rotation.strategies[0], group_ids=[22])]
        self.rotation.set_settings(strategies, True, self.rotation.probe_model, revision)
        recovered = app.RotationStore()
        new_revision = recovered.settings_revision
        self.assertNotEqual(new_revision, revision)
        with self.assertRaises(app.RotationConflict):
            recovered.set_settings([], False, self.rotation.probe_model, revision)
        self.assertEqual(recovered.strategies[0]["group_ids"], [22])
        self.assertTrue(recovered.probe_enabled)
        self.assertEqual(app.RotationStore().settings_revision, new_revision)

    def test_overdue_probe_failure_alarms_and_clears_after_recovery(self):
        self.remove()
        self.rotation.probe_enabled = True
        store = app.Store()
        store.rotation = self.rotation
        store.last_poll_completed = time.monotonic()
        store.value["connected"] = True
        with patch.object(self.client, "probe_account", side_effect=app.APIError("模型暂不可用")):
            self.rotation.run(self.client, [], self.accounts, 161)
        for stamp, ok in ((161, True), (1100, False)):
            with patch.object(app.time, "time", return_value=stamp):
                store.update_rotation_readiness()
            health = store.health()
            self.assertEqual(health["ok"], ok)
            self.assertEqual(health["rotation"]["overdue_count"], 1)
            self.assertEqual(health["rotation"]["oldest_overdue_seconds"], stamp - 160)
            self.assertIn("模型暂不可用", health["rotation"]["last_restore_error"])
        self.assertNotIn(10, self.client.groups[1])
        self.rotation.run(self.client, [], self.accounts, 1101)
        store.update_rotation_readiness()
        self.assertTrue(store.health()["ok"])
        self.assertEqual(store.health()["rotation"]["overdue_count"], 0)
        self.assertEqual(store.health()["rotation"]["last_restore_error"], "")

    def test_nested_credentials_removed_before_storage_and_display(self):
        marker = "fictional test value"
        body = {"message": "overloaded", "errors": [{"refresh_token": marker, "detail": "busy"},
                {"internal": json.dumps({"clientSecret": marker})}, {"Authorization": marker}, {"X-Auth-Token": marker}]}
        for raw in (body, json.dumps(body), "error body: " + json.dumps(body), json.dumps(body)[:-5]):
            with self.subTest(raw_type=type(raw)):
                normalized = app.normalize_error(dict(self.error, message=raw), "upstream")
                self.assertNotIn(marker, normalized["message"])
                log = app.normalize_log({"error": raw})
                self.assertNotIn(marker, log["message"])
        normalized = app.normalize_error(dict(self.error, message=body), "upstream")
        self.assertIn("busy", normalized["message"])
        self.rotation.handle_error(self.client, normalized, self.accounts, 100)
        self.assertEqual(self.rotation.entries["1:10"]["status"], "quarantined")
        self.assertNotIn(marker, app.AUTO_ROTATION_STATE_FILE.read_text())
        self.assertNotIn(marker, json.dumps(app.RotationStore().snapshot()))

    def test_checkpoint_failure_after_write_retries_without_repeating_remote_write(self):
        self.rotation.enabled = True
        self.rotation.started_at = 0
        self.rotation.baseline_complete = True
        real_replace = Path.replace
        def replace(path, target):
            if self.client.writes:
                raise OSError("disk full")
            return real_replace(path, target)
        with patch.object(Path, "replace", replace), self.assertRaises(app.RotationStorageError):
            self.rotation.run(self.client, [dict(self.error, created_at="1970-01-01T00:01:40Z")], self.accounts, 100)
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(app.RotationStore().entries["1:10"]["status"], "quarantine_pending")
        self.rotation.run(self.client, [], self.accounts, 101)
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(app.RotationStore().entries["1:10"]["status"], "quarantined")

    def test_poll_health_recovers_after_storage_failure_and_detects_staleness(self):
        store = app.Store()
        store.history_done = store.usage_history_done = True
        self.assertFalse(store.health()["ok"])
        with patch.object(app, "Client", return_value=self.client):
            with patch.object(Path, "replace", side_effect=OSError("disk full")):
                store.poll()
                store.poll()
            self.assertTrue(store.value["connected"])
            self.assertTrue(store.value["request_logs"])
            self.assertFalse(store.health()["ok"])
            store.poll()
        self.assertTrue(store.health()["ok"])
        self.assertTrue(store.health()["last_persisted_at"])
        store.last_poll_completed -= 3 * app.POLL_SECONDS + 2 * app.TIMEOUT + 10
        self.assertFalse(store.health()["ok"])

    def test_poll_continues_after_upstream_exception_and_failed_network_pause(self):
        store = app.Store()
        store.rotation.enabled = True
        with patch.object(store, "_poll", side_effect=ValueError("upstream data")), \
             patch.object(Path, "replace", side_effect=PermissionError()):
            store.poll()
        self.assertFalse(store.health()["ok"])
        self.assertEqual(store.value["last_error"], "upstream data")
        store.history_done = store.usage_history_done = True
        with patch.object(app, "Client", return_value=self.client):
            store.poll()
        self.assertTrue(store.health()["ok"])

    def test_remote_admin_key_requires_https_and_local_http_bypasses_proxies(self):
        for url in ("http://upstream.example", "http://10.0.0.1", "http://localhost.example"):
            with self.subTest(url=url), self.assertRaisesRegex(app.APIError, "HTTPS"):
                app.Client(url, "test-only")
        self.assertFalse(app.Client("https://upstream.example", "test-only").keyed_http)
        self.assertFalse(app.Client("http://upstream.example", "").keyed_http)
        for url in ("http://localhost:8080", "http://127.0.0.1", "http://[::1]"):
            client = app.Client(url, "test-only")
            with patch.object(app.urllib.request, "build_opener") as build:
                client._urlopen(app.urllib.request.Request(url))
            self.assertTrue(any(isinstance(h, app.urllib.request.ProxyHandler) and h.proxies == {}
                                for h in build.call_args.args))

    def test_admin_removal_during_unknown_result_is_never_claimed(self):
        def timeout_without_commit():
            self.client.groups[1].remove(10)
            raise app.APIError("timeout")
        self.client.before_change_group = timeout_without_commit
        with self.assertRaises(app.APIError):
            self.remove()
        fresh = app.RotationStore()
        original = fresh.entries["1:10"]["remove_command"]
        for t in (150, 200, 500):
            fresh.run(self.client, [], self.accounts, t)
        self.assertEqual(fresh.snapshot()["pending"][0]["remove_command"], original)
        self.assertFalse(self.client.writes)
        self.assertNotIn(10, self.client.groups[1])
        with self.assertRaises(ValueError):
            fresh.acknowledge_review("1:10", "not terminal", "operator", "stale")

    def test_human_changes_same_membership_invalidate_restore(self):
        self.remove()
        self.client.groups[1].add(10)
        self.client.groups[1].remove(10)
        self.client.versions[1, 10] = ("administrator", "new-version")
        self.rotation.restore_due(self.client, self.accounts, 161)
        self.assertEqual(len(self.client.writes), 1)
        self.assertTrue(self.rotation.snapshot()["pending"][0]["review_reason"])
        with self.assertRaisesRegex(ValueError, "已变化"):
            self.rotation.acknowledge_review("1:10", "核对旧记录", "operator-a", "stale")
        self.rotation.acknowledge_review("1:10", "管理员确认保留离组状态", "operator-a",
                                         self.rotation.snapshot()["pending"][0]["review_id"])
        self.assertNotIn(10, self.client.groups[1])
        self.assertEqual(app.RotationStore().events[-1]["actor"], "operator-a")

    def test_operation_scoped_restore_after_loss_of_detail_access(self):
        self.client.groups[1] = {10}
        self.remove()
        self.client.unreadable = True
        self.rotation.restore_due(self.client, {}, 161)
        self.assertEqual(self.client.groups[1], {10})
        self.assertEqual(self.rotation.entries["1:10"]["status"], "ready")

    def test_legacy_quarantine_never_restored_by_new_monitor(self):
        self.remove()
        path = app.AUTO_ROTATION_STATE_FILE
        old = json.loads(path.read_text())
        old["entries"]["1:10"].pop("remove_command")
        old["entries"]["1:10"].pop("membership_version")
        path.write_text(json.dumps(old))
        fresh = app.RotationStore()
        fresh.run(self.client, [], self.accounts, 161)
        with self.assertRaisesRegex(app.APIError, "人工核对"):
            fresh.restore_one(self.client, self.accounts, "1:10", 162, "old")
        self.assertTrue(fresh.snapshot()["pending"][0]["review_reason"])
        self.assertEqual(len(self.client.writes), 1)

    def test_forbidden_is_not_retried_on_overlap_or_restart(self):
        self.rotation.enabled = True
        self.rotation.started_at = 0
        event = dict(self.error, created_at="1970-01-01T00:01:40Z")
        with patch.object(self.client, "change_group", side_effect=app.RejectedWrite("权限不足", 403)) as post:
            for t in (100, 110, 120):
                self.rotation.run(self.client, [event], self.accounts, t)
                self.rotation = app.RotationStore()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.rotation.snapshot()["pending"][0]["rejection_status"], 403)

    def test_rate_limited_restore_reuses_one_id_after_backoff(self):
        self.remove()
        with patch.object(self.client, "change_group", side_effect=app.RejectedWrite("限流", 429, 90)) as submit:
            self.rotation.run(self.client, [], self.accounts, 161)
            cmd = self.rotation.entries["1:10"]["restore_command"]
            self.rotation = app.RotationStore()
            self.rotation.run(self.client, [], self.accounts, 220)
            self.assertEqual(submit.call_count, 1)
        self.rotation.run(self.client, [], self.accounts, 251)
        self.assertIn(cmd["operation_id"], self.client.receipts)
        self.assertEqual(self.rotation.entries["1:10"]["status"], "ready")

    def test_recorded_rate_limit_rejection_does_not_replay_restore(self):
        self.remove()
        with patch.object(self.client, "change_group", side_effect=app.RejectedWrite("限流", 429, 90)):
            self.rotation.run(self.client, [], self.accounts, 161)
        command = self.rotation.entries["1:10"]["restore_command"]
        self.client.receipts[command["operation_id"]] = dict(command, account_id=1, status="rejected", http_status=429)
        with patch.object(self.client, "change_group", wraps=self.client.change_group) as submit:
            self.rotation.run(self.client, [], self.accounts, 251)
            self.rotation.run(self.client, [], self.accounts, 400)
            submit.assert_not_called()
        self.assertEqual(self.rotation.snapshot()["pending"][0]["rejection_status"], 429)

    def test_unrelated_healthy_group_cannot_hide_overloaded_backups(self):
        self.rotation.enabled = True
        self.rotation.started_at = 90
        self.accounts["3"] = dict(self.accounts["2"], id=3, group_ids=[20])
        first = dict(self.error, request_id="shared", created_at="1970-01-01T00:01:40Z")
        second = dict(first, account_id=2, id=2)
        self.rotation.run(self.client, [first, second], self.accounts, 100)
        self.assertFalse(self.client.writes)
        self.assertIn(app.error_dedup_id(first), self.rotation.seen_error_ids)
        self.assertIn(app.error_dedup_id(second), self.rotation.seen_error_ids)
        reloaded = app.RotationStore()
        reloaded.run(self.client, [dict(first, request_id="later")], self.accounts, 115)
        self.assertFalse(self.client.writes)

    def test_first_activation_survives_failed_first_poll_and_restart(self):
        self.rotation.started_at = 200
        self.rotation.enabled = True
        self.rotation.pause_for_network("offline")
        fresh = app.RotationStore()
        fresh.resume_network(202)
        old = dict(self.error, created_at="1970-01-01T00:03:19Z")
        new = dict(self.error, id=2, created_at="1970-01-01T00:03:21Z")
        fresh.run(self.client, [old, new], self.accounts, 202)
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(fresh.events[-1]["error_id"], "2")

    def test_usage_does_not_block_rotation_poll(self):
        from threading import Event, Thread
        entered, release = Event(), Event()
        def slow_usage(*args):
            entered.set()
            release.wait(3)
        store = app.Store()
        store.history_done = store.usage_history_done = True
        with patch.object(app, "Client", return_value=self.client), patch.object(self.client, "usage_window", slow_usage):
            try:
                first = Thread(target=store.poll)
                first.start()
                self.assertTrue(entered.wait(1))
                first.join(1)
                self.assertFalse(first.is_alive())
                second = Thread(target=store.poll)
                second.start()
                second.join(1)
                self.assertFalse(second.is_alive())
            finally:
                release.set()
                first.join()
                store.usage_history_thread.join()

    def test_removal_permission_loss_still_allows_owned_recovery(self):
        self.remove()
        def support(probe, action):
            if action == "remove":
                raise app.APIError("移出权限已撤销")
        with patch.object(self.client, "check_rotation_support", side_effect=support):
            self.rotation.run(self.client, [], self.accounts, 161)
        self.assertFalse(self.rotation.restore_error)
        self.assertTrue(self.rotation.capability_error)
        self.assertEqual(self.client.groups[1], {10, 20, 30})

    def test_missing_upstream_contract_reports_write_readiness_and_keeps_monitoring(self):
        store = app.Store()
        store.rotation.enabled = True
        store.history_done = store.usage_history_done = True
        with patch.object(app, "Client", return_value=self.client), patch.object(app, "GROUP_MUTATION_PATH", ""):
            store.poll()
            store.usage_history_thread.join(2)
        self.assertTrue(store.value["connected"])
        self.assertFalse(store.health()["ok"])
        self.assertFalse(store.health()["rotation"]["restore_ready"])
        self.assertFalse(self.client.writes)

    def test_audit_identity_requires_verified_proxy_when_configured(self):
        handler = object.__new__(app.Handler)
        handler.headers = {"X-Ops-Operator": "operator-a"}
        with patch.object(app, "AUDIT_PROXY_SECRET", "x" * 32):
            with self.assertRaises(ValueError):
                handler.operator()
            handler.headers["X-Ops-Proxy-Secret"] = "x" * 32
            self.assertEqual(handler.operator(), "operator-a")

    def test_quality_fields_preserve_usage_tps_inputs(self):
        log = app.normalize_usage({
            "id": 7, "account_id": 1, "model": "model-a", "success": True,
            "stream": False, "output_tokens": 13, "duration_ms": 14478,
            "first_token_ms": None, "service_tier": "standard",
            "reasoning_effort": "medium", "created_at": app.now(),
        })
        self.assertEqual(log["output_tokens"], 13)
        self.assertEqual(log["duration_ms"], 14478)
        self.assertAlmostEqual(app.quality.measured_tps(log), 13 * 1000 / 14478)

    def test_usage_window_pages_and_filters_exact_times(self):
        client = object.__new__(app.Client)
        calls = []
        start = app.datetime(2026, 11, 30, 12, 0, tzinfo=app.timezone.utc)
        end = start + app.timedelta(minutes=10)
        def fake_get(path, query):
            calls.append((path, query))
            page = int(query["page"])
            first = {"id": 1, "created_at": "2026-11-30T11:59:59+00:00"}
            second = {"id": 2, "created_at": "2026-11-30T12:01:00+00:00"}
            third = {"id": 3, "created_at": "2026-11-30T12:10:00+00:00"}
            return {"data": {"items": [first, second] if page == 1 else [third],
                             "page": page, "page_size": 2, "pages": 2, "total": 3}}
        client.get = fake_get
        found = []
        client.usage_window(start, end, found.extend)
        self.assertEqual([row["id"] for row in found], [2])
        self.assertEqual(calls[0][1]["exact_total"], "false")
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(path == "/api/v1/admin/usage" for path, _ in calls))

    def test_quality_snapshot_uses_usage_success_and_ops_errors(self):
        store = app.Store()
        usage = app.normalize_usage({"id": 1, "request_id": "private-request-id",
                                     "account_id": 7, "model": "model-a",
                                     "stream": False, "output_tokens": 13, "duration_ms": 14478,
                                     "created_at": app.now()})
        error = app.normalize_log({"id": 2, "account_id": 7, "model": "model-a",
                                   "stream": False, "status_code": 503, "created_at": app.now()})
        with store.lock:
            store.value["usage_logs"] = [usage]
            store.value["request_logs"] = [error]
            store.value["sources"]["usage"] = {"state": "ok"}
            store.value["usage_history"] = {"state": "ok"}
        result = store.quality_snapshot()
        metrics = result["rows"][0]["metrics"]
        self.assertTrue(result["assessment_ready"])
        self.assertEqual(metrics["successes"], 1)
        self.assertEqual(metrics["errors"]["上游错误"], 1)
        self.assertEqual(metrics["speed_samples"], 1)
        self.assertEqual(result["coverage"]["output_tokens"], 1)
        _, status = store.snapshot(None, None)
        self.assertNotIn("usage_logs", status)
        self.assertNotIn("private-request-id", json.dumps(result))

    def test_usage_failure_blocks_quality_but_not_rotation_connection(self):
        store = app.Store()
        store.history_done = True
        store.usage_history_done = True
        self.client.failed_source = "usage"
        with patch.object(app, "Client", return_value=self.client):
            store.poll()
            store.usage_history_thread.join(2)
        _, status = store.snapshot(None, None)
        quality_result = store.quality_snapshot()
        self.assertTrue(status["connected"])
        self.assertEqual(status["sources"]["usage"]["state"], "error")
        self.assertFalse(quality_result["assessment_ready"])

    def test_strategy_requires_matching_status_and_text_on_same_error(self):
        self.assertIsNotNone(self.rotation.match_strategy(self.error))
        self.assertIsNone(self.rotation.match_strategy(dict(self.error, status_code=502)))
        self.assertIsNone(self.rotation.match_strategy(dict(self.error, message="unrelated failure")))
        self.assertIsNone(self.rotation.match_strategy(dict(self.error, message="unrelated failure", request_path="/overloaded")))
        self.assertIsNone(self.rotation.match_strategy(dict(self.error, status_code="")))
        self.rotation.handle_error(self.client, dict(self.error, message="unrelated failure"), self.accounts, 100)
        self.assertFalse(self.client.writes)
        self.assertFalse(self.rotation.entries)

    def test_strategy_restricts_platform_and_group(self):
        self.assertIsNone(self.rotation.match_strategy(dict(self.error, platform="anthropic")))
        self.assertIsNone(self.rotation.match_strategy(dict(self.error, group_id=20)))

    def test_rate_limited_backup_does_not_allow_last_usable_account_removal(self):
        self.client.detail_overrides[2] = {"rate_limit_reset_at": "2099-01-01T00:00:00+00:00"}
        self.remove()
        self.assertFalse(self.client.writes)
        self.assertEqual(self.rotation.events[-1]["guard"], "目标分组可用容量不足")
        self.assertIn("模型 gpt-6-sol 可确认的备用账号 0 个，至少需要 1 个", self.rotation.events[-1]["reason"])

    def test_stock_rotation_accepts_actual_account_expiry_format(self):
        for account_id in range(1, 52):
            self.accounts[str(account_id)] = dict(self.accounts["2"], id=account_id)
            self.client.groups[account_id] = {10}
            self.client.detail_overrides[account_id] = {
                "auto_pause_on_expired": True, "expires_at": 1_900_000_000,
            }
        with patch.object(app, "STOCK_ROTATION", True):
            self.rotation.handle_error(self.client, self.error, self.accounts, 1_800_000_000)
        self.assertEqual(self.client.writes, [(1, set())])

    def test_stock_matches_each_source_before_deduplicating_a_request(self):
        raw = dict(self.error, request_id="one-request", created_at="1970-01-01T00:01:39Z")
        overloaded = app.normalize_error(raw, "upstream")
        gateway = app.normalize_error(dict(raw, id=2, status_code=502, message="gateway failure"), "request")
        wrong_code = app.normalize_error(dict(raw, id=3, status_code=502), "upstream")
        wrong_text = app.normalize_error(dict(raw, id=4, message="gateway failure"), "request")
        for events, removes in (([overloaded, gateway], True), ([gateway, overloaded], True),
                                ([wrong_code, wrong_text], False)):
            with (self.subTest(events=events), tempfile.TemporaryDirectory() as directory,
                  patch.object(app, "AUTO_ROTATION_STATE_FILE", Path(directory) / "state.json"),
                  patch.object(app, "STOCK_ROTATION", True)):
                rotation, client = app.RotationStore(), FakeClient()
                rotation.enabled, rotation.started_at, rotation.probe_enabled = True, 0, False
                rotation.strategies = self.rotation.strategies
                rotation.run(client, events, self.accounts.copy(), 100)
                rotation.run(client, events, self.accounts.copy(), 101)
                self.assertEqual(client.writes, [(1, {20, 30})] if removes else [])

    def test_stock_retry_keeps_matching_source_when_only_an_unrelated_duplicate_arrives(self):
        raw = dict(self.error, request_id="retry", created_at="1970-01-01T00:01:39Z")
        upstream = app.normalize_error(raw, "upstream")
        request = app.normalize_error(dict(raw, status_code=502, message="gateway failure"), "request")
        self.rotation.enabled, self.rotation.started_at = True, 0
        with patch.object(app, "STOCK_ROTATION", True):
            self.client.detail_overrides[2] = {"schedulable": False}
            self.rotation.run(self.client, [upstream], self.accounts, 100)
            self.assertIn(app.error_dedup_id(upstream), self.rotation.stock_retry_errors)
            self.client.detail_overrides[2] = {}
            self.rotation.run(self.client, [request], self.accounts, 101)
            self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_stock_detail_failure_retries_all_matched_groups_for_that_account(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        self.rotation.strategies[0]["group_ids"] = [10, 20]
        self.client.groups[2].add(20)
        self.accounts["2"]["group_ids"] = [10, 20]
        first = dict(self.error, created_at="1970-01-01T00:01:39Z")
        second = dict(first, id=2, group_id=20)
        with patch.object(app, "STOCK_ROTATION", True):
            self.client.unreadable_account_ids.add(1)
            self.rotation.run(self.client, [first, second], self.accounts, 100)
            self.assertEqual(set(self.rotation.stock_retry_errors), {app.error_dedup_id(first), app.error_dedup_id(second)})
            self.client.unreadable_account_ids.clear()
            self.rotation.run(self.client, [], self.accounts, 190)
            self.assertEqual(self.client.groups[1], {30})

    def test_stock_poll_removes_only_failing_group_without_model_or_usage(self):
        store = app.Store()
        store.rotation.enabled, store.rotation.started_at = True, 0
        get = self.client.get
        def response(path, *args, **kwargs):
            if path.endswith("/accounts"):
                return {"items": list(self.accounts.values())}
            return get(path, *args, **kwargs)

        event = dict(self.error, created_at=app.now(), model="")
        with (patch.object(app, "Client", return_value=self.client), patch.object(app, "STOCK_ROTATION", True),
              patch.object(self.client, "get", side_effect=response),
              patch.object(self.client, "head", side_effect=lambda path:
                           [event] if path in (app.ENDPOINTS["upstream"], app.ENDPOINTS["request"]) else []),
              patch.object(store, "_ensure_history"), patch.object(store, "_ensure_usage_history")):
            store.poll()
            store.poll()
            self.assertTrue(store.value["connected"], store.value["last_error"])
            self.assertEqual(self.client.writes, [(1, {20, 30})])
            store.rotation.restore_due(self.client, self.accounts, time.time() + 62)
            self.assertEqual(self.client.writes[-1], (1, {10, 20, 30}))

    def test_stock_group_name_api_optional_only_for_denial_with_visible_membership(self):
        for stock, status, visible, rotates in ((True, 403, True, True), (True, 404, True, True),
                (True, 503, True, False), (True, 403, False, False), (False, 403, True, False)):
            with (self.subTest(stock=stock, status=status, visible=visible), tempfile.TemporaryDirectory() as directory,
                  patch.object(app, "AUTO_ROTATION_STATE_FILE", Path(directory) / "state.json"),
                  patch.object(app, "STOCK_ROTATION", stock)):
                store, client = app.Store(), FakeClient()
                store.rotation.strategies = self.rotation.strategies
                store.rotation.enabled, store.rotation.started_at, store.rotation.probe_enabled = True, 0, False
                get = client.get
                def read(path, *args, **kwargs):
                    if path.endswith("/groups"):
                        raise app.APIError(f"HTTP {status} /api/v1/admin/groups: unavailable")
                    if path.endswith("/accounts"):
                        return {"items": [dict(row, group_ids=row["group_ids"] if visible else [])
                                          for row in self.accounts.values()]}
                    return get(path, *args, **kwargs)
                with (patch.object(app, "Client", return_value=client), patch.object(client, "get", side_effect=read),
                      patch.object(client, "head", side_effect=lambda path:
                          [dict(self.error, created_at=app.now())] if path == app.ENDPOINTS["upstream"] else []),
                      patch.object(store, "_ensure_history"), patch.object(store, "_ensure_usage_history")):
                    store.poll()
                self.assertEqual(bool(client.writes), rotates)
                self.assertEqual(store.value["connected"], rotates)
                self.assertEqual(store.rotation.resume_after_network, not rotates)
                self.assertEqual(store.value["sources"]["groups"]["state"], "unavailable" if stock and status in (403, 404) else "error")

    def test_stock_template_and_saved_status_codes(self):
        with patch.object(app, "STOCK_ROTATION", True):
            self.assertEqual(app.default_strategies()[0]["status_codes"], [503])
            self.rotation.strategies[0]["status_codes"] = [502]
            self.rotation.save()
            reloaded = app.RotationStore()
            reloaded.handle_error(self.client, self.error, self.accounts, 100)
            self.assertFalse(self.client.writes)
            reloaded.handle_error(self.client, dict(self.error, status_code=502), self.accounts, 101)
            self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_capacity_expiry_handles_no_deadline_and_rejects_unverifiable_dates(self):
        member = dict(self.accounts["2"], auto_pause_on_expired=True)
        for expiry, eligible in [(None, True), (100, False), (99, False), (101, True), ("bad", False), (10**20, False),
                                 ("1970-01-01T00:01:41Z", True), ("1970-01-01T00:01:40Z", False)]:
            with self.subTest(expiry=expiry):
                self.assertEqual(app.candidate_available(dict(member, expires_at=expiry), "model", 100), eligible)
        self.assertFalse(app.candidate_available(member, "model", 100))
        self.assertFalse(app.candidate_available(dict(member, expires_at=None, extra=[]), "model", 100))
        restricted = self.accounts["2"]
        for expiry, eligible in [(None, True), (99, False), (101, True), ("1970-01-01T00:01:41Z", True)]:
            with self.subTest(restricted_expiry=expiry):
                self.assertEqual(app.candidate_available(dict(restricted, expires_at=expiry), "model", 100), eligible)
        self.assertTrue(app.candidate_available(restricted, "model", 100))
        self.assertTrue(app.candidate_available(dict(restricted, auto_pause_on_expired=False, expires_at=99), "model", 100))

    def test_stock_eighty_percent_limit_applies_even_with_a_healthy_spare(self):
        # With six original members, going from 3/6 to 4/6 is allowed;
        # 5/6 would exceed 80% even though account 6 could still serve.
        self.accounts.clear()
        for aid in range(1, 7):
            self.client.groups[aid] = set() if aid <= 3 else {10}
            self.accounts[str(aid)] = {"id": aid, "platform": "openai", "group_ids": sorted(self.client.groups[aid])}
            if aid <= 3:
                self.rotation.entries[f"{aid}:10"] = {"account_id": aid, "group_id": 10,
                    "status": "quarantined", "stock_removed": True, "restore_at": 999, "errors": []}
        with patch.object(app, "STOCK_ROTATION", True):
            self.rotation.handle_error(self.client, dict(self.error, id=4, account_id=4), self.accounts, 100)
            self.assertEqual(self.client.writes, [(4, set())])
            self.rotation.handle_error(self.client, dict(self.error, id=5, account_id=5), self.accounts, 100)
            self.assertEqual(self.client.writes, [(4, set())])
            self.assertEqual(self.rotation.events[-1]["guard"], "80% 静置上限")
            # With five original members, three rests may become exactly four.
            self.accounts.pop("3")
            self.rotation.entries.pop("3:10")
            self.rotation.handle_error(self.client, dict(self.error, id=6, account_id=5), self.accounts, 100)
            self.assertEqual(self.client.writes, [(4, set()), (5, set())])

    def test_stock_template_requires_503_keyword_and_keeps_last_schedulable_account(self):
        with patch.object(app, "STOCK_ROTATION", True):
            rule = app.default_strategies()[0]
            rule["group_ids"] = [10]
            self.rotation.strategies = [rule]
            for event in (dict(self.error, id=1, message=""), dict(self.error, id=2, message="unrelated"),
                          dict(self.error, id=3, status_code=502)):
                self.rotation.handle_error(self.client, event, self.accounts, 100)
            self.assertFalse(self.client.writes)
            self.assertFalse(self.rotation.entries)
            self.client.detail_overrides[2] = {"schedulable": False}
            self.rotation.handle_error(self.client, dict(self.error, id=4), self.accounts, 101)
            self.assertFalse(self.client.writes)
            self.assertIn("健康备用账号 0 个，至少需要 1 个", self.rotation.events[-1]["reason"])
            self.accounts.pop("2")
            self.rotation.handle_error(self.client, dict(self.error, id=5), self.accounts, 102)
            self.assertEqual(self.rotation.events[-1]["guard"], "保留分组最后一个账号")
            self.assertFalse(self.client.writes)

    def test_stock_reports_an_impossible_read_budget(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        with (patch.object(app, "STOCK_ROTATION", True), patch.object(app, "MIN_GROUP_CAPACITY", 2),
              patch.object(app, "STOCK_SCAN_MAX_READS", 2)):
            self.rotation.run(self.client, [dict(self.error, created_at="1970-01-01T00:01:39Z")], self.accounts, 100)
            self.assertFalse(self.client.writes)
            self.assertFalse(self.rotation.stock_retry_errors)
            self.assertIn("至少需读取 3 次", self.rotation.events[-1]["reason"])

    def test_stock_group_capacity_requires_live_health_and_model_coverage(self):
        event = dict(self.error, model="")
        with patch.object(app, "STOCK_ROTATION", True), patch.object(app, "MIN_GROUP_CAPACITY", 2):
            for i, override in enumerate(({"schedulable": False}, {"status": "error"},
                        {"rate_limit_reset_at": "2099-01-01T00:00:00Z"}, {"overload_until": "2099-01-01T00:00:00Z"},
                        {"temp_unschedulable_until": "2099-01-01T00:00:00Z"}, {"expires_at": 50},
                        {"platform": "other"}, {"group_ids": [20]})):
                self.accounts["3"] = dict(self.accounts["2"], id=3)
                self.client.groups[3] = {10}
                self.client.detail_overrides[3] = override
                self.rotation.handle_error(self.client, dict(event, id=i+1), self.accounts, 100)
                self.assertFalse(self.client.writes, override)
                self.assertIn("健康备用账号 1 个，至少需要 2 个", self.rotation.events[-1]["reason"])
            self.accounts["3"] = dict(self.accounts["2"], id=3)
            self.client.detail_overrides[3] = {}
            self.rotation.handle_error(self.client, dict(event, id=20), self.accounts, 100)
            self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_stock_keeps_last_account_that_covers_the_model(self):
        self.client.detail_overrides[2] = {"credentials": {"model_mapping": {"only-other": "other"}}}
        with patch.object(app, "STOCK_ROTATION", True):
            self.remove()
        self.assertFalse(self.client.writes)
        self.assertEqual(self.rotation.events[-1]["action"], "guard_blocked")

    def test_stock_failures_are_scoped_to_group_and_triggering_conditions(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        self.rotation.strategies[0]["group_ids"] = [10, 20]
        target = dict(self.error, id=5, created_at="1970-01-01T00:01:39Z")
        standby = dict(target, id=1, account_id=2, model="other", created_at="1970-01-01T00:01:37Z")
        with patch.object(app, "STOCK_ROTATION", True):
            self.rotation.run(self.client, [dict(standby, group_id=20), dict(standby, id=2, message="unrelated"),
                              dict(standby, id=3, status_code=429), target], self.accounts, 100)
            self.assertEqual(self.client.writes, [(1, {20, 30})])
            self.assertEqual([e["account_id"] for e in self.rotation.events if e["action"] == "removed"], ["1"])
            # Restoration clears the earlier group failure even during feed overlap.
            self.rotation.restore_due(self.client, self.accounts, 162)
            self.rotation.run(self.client, [target, dict(standby, id=6, created_at="1970-01-01T00:02:43Z")],
                              self.accounts, 164)
            self.assertEqual(self.client.writes[-1], (2, set()))

    def test_stock_overloaded_accounts_cannot_be_one_anothers_backups(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        target = dict(self.error, created_at="1970-01-01T00:01:39Z")
        other = dict(target, id=2, account_id=2, model="different")
        with patch.object(app, "STOCK_ROTATION", True):
            self.rotation.run(self.client, [target, other], self.accounts, 100)
            self.assertFalse(self.client.writes)
            self.assertEqual(self.rotation.events[-1]["guard"], "全账号异常")
            self.accounts.pop("2")
            self.rotation.run(self.client, [dict(target, id=3)], self.accounts, 101)
            self.assertFalse(self.client.writes)

    def test_stock_legacy_model_scoped_failures_protect_the_group(self):
        self.rotation.recent_failures = {json.dumps(["openai", "10", "unrelated"]): {"2": 99}}
        self.rotation.save()
        with patch.object(app, "STOCK_ROTATION", True):
            reloaded = app.RotationStore()
            reloaded.enabled, reloaded.started_at = True, 0
            reloaded.run(self.client, [dict(self.error, created_at="1970-01-01T00:01:39Z")], self.accounts, 100)
            self.assertFalse(self.client.writes)

    def test_stock_two_rests_for_same_account_restore_independently_after_restart(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        self.rotation.strategies[0]["group_ids"] = [10, 20]
        self.client.groups[2].add(20)
        self.accounts["2"]["group_ids"] = [10, 20]
        event = dict(self.error, created_at="1970-01-01T00:01:39Z")
        with patch.object(app, "STOCK_ROTATION", True):
            self.rotation.run(self.client, [event], self.accounts, 100)
            self.rotation.run(self.client, [dict(event, group_id=20, id=2, created_at="1970-01-01T00:01:49Z")],
                              self.accounts, 110)
            reloaded = app.RotationStore()
            reloaded.restore_due(self.client, {}, 161)
            self.assertEqual(self.client.groups[1], {10, 30})
            reloaded.restore_due(self.client, {}, 171)
            self.assertEqual(self.client.writes, [(1, {20, 30}), (1, {30}), (1, {10, 30}), (1, {10, 20, 30})])

    def test_stock_other_owned_rest_does_not_adopt_external_group_changes(self):
        self.rotation.strategies[0]["group_ids"] = [10, 20]
        self.client.groups[2].add(20)
        self.accounts["2"]["group_ids"] = [10, 20]
        with patch.object(app, "STOCK_ROTATION", True):
            self.remove()
            self.client.groups[1].add(40)
            self.rotation.handle_error(self.client, dict(self.error, id=2, group_id=20), self.accounts, 110)
            self.rotation.restore_due(self.client, self.accounts, 161)
            self.assertIn("其他分组发生变化", self.rotation.entries["1:10"]["review_reason"])
            self.assertEqual(self.client.groups[1], {30, 40})

    def test_capacity_budget_retries_next_poll_and_skips_already_read_bad_backups(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        self.client.detail_overrides[2] = {"schedulable": False}
        self.client.groups[3] = {10}
        self.accounts["3"] = dict(self.accounts["2"], id=3)
        event = dict(self.error, created_at="1970-01-01T00:01:39Z")
        with patch.object(app, "STOCK_ROTATION", True), patch.object(app, "STOCK_SCAN_MAX_READS", 2):
            self.rotation.run(self.client, [event], self.accounts, 100)
            self.assertFalse(self.client.writes)
            self.assertIn("下轮重新核对", self.rotation.events[-1]["reason"])
            self.assertNotIn(app.error_dedup_id(event), self.rotation.seen_error_ids)
            self.rotation.run(self.client, [], self.accounts, 101)
        self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_stock_finds_two_spares_across_polls_and_rechecks_both_before_removal(self):
        event = dict(self.error, created_at="1970-01-01T00:01:39Z")
        for stale in (False, True):
            with (self.subTest(stale=stale), tempfile.TemporaryDirectory() as directory,
                  patch.object(app, "AUTO_ROTATION_STATE_FILE", Path(directory) / "state.json"),
                  patch.object(app, "STOCK_ROTATION", True), patch.object(app, "MIN_GROUP_CAPACITY", 2),
                  patch.object(app, "STOCK_SCAN_MAX_READS", 3)):
                rotation, client = app.RotationStore(), FakeClient()
                rotation.enabled, rotation.started_at, rotation.probe_enabled = True, 0, False
                rotation.strategies = self.rotation.strategies
                accounts = self.accounts.copy()
                for account_id in range(2, 6):
                    accounts[str(account_id)] = dict(self.accounts["2"], id=account_id)
                    client.groups[account_id] = {10}
                    client.detail_overrides[account_id] = {"schedulable": account_id in (2, 4)}
                rotation.run(client, [event], accounts, 100)
                self.assertFalse(client.writes)
                if stale:
                    client.detail_overrides[2] = {"schedulable": False}
                with patch.object(client, "get", wraps=client.get) as read:
                    rotation.run(client, [], accounts, 101)
                    self.assertIn("/api/v1/admin/accounts/2", [call.args[0] for call in read.call_args_list])
                if stale:
                    rotation.run(client, [], accounts, 102)
                    self.assertFalse(client.writes)
                else:
                    self.assertEqual(client.writes, [(1, {20, 30})])

    def test_pending_capacity_survives_unavailable_sources_and_rechecks_account_health_after_resume(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        event = dict(self.error, created_at="1970-01-01T00:01:39Z")
        self.client.detail_overrides[2] = {"schedulable": False}
        pending = app.error_dedup_id(event)
        with patch.object(app, "STOCK_ROTATION", True):
            self.rotation.run(self.client, [event], self.accounts, 100)
            self.assertIn(pending, self.rotation.stock_retry_errors)
            self.rotation.pause_for_network("未同步")
            self.rotation.run(self.client, [], self.accounts, 101, allow_new_rotations=False)
            self.assertIn(pending, self.rotation.stock_retry_errors)
            self.rotation.resume_network(102)
            with patch.object(self.rotation, "check_support", side_effect=app.APIError("上游不可用")):
                self.rotation.run(self.client, [], self.accounts, 103)
            self.assertIn(pending, self.rotation.stock_retry_errors)
            self.rotation.run(self.client, [], self.accounts, 104)
            self.assertFalse(self.client.writes)
            self.assertIn(pending, self.rotation.stock_retry_errors)
            self.client.detail_overrides[2] = {}
            self.rotation.run(self.client, [], self.accounts, 105)
        self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_old_accounts_cannot_starve_a_new_group_of_capacity_reads(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        self.rotation.strategies[0]["group_ids"] = [10, 20]
        errors = []
        self.client.detail_overrides[5] = {"schedulable": False}
        for i in range(1, 8):
            group = 10 if i <= 5 else 20
            self.client.groups[i] = {group}
            self.accounts[str(i)] = dict(self.accounts["2"], id=i, group_ids=[group])
            if i <= 4 or i == 6:
                errors.append(dict(self.error, id=i, account_id=i, group_id=group, created_at=f"1970-01-01T00:01:{30+i}Z"))
        with patch.object(app, "STOCK_ROTATION", True), patch.object(app, "STOCK_SCAN_MAX_READS", 2):
            self.rotation.run(self.client, errors[:-1], self.accounts, 100)
            self.rotation.run(self.client, [errors[-1]], self.accounts, 101)
            # A 2-read budget verifies one target and its spare per poll.
            for current in range(102, 105):
                self.rotation.run(self.client, [], self.accounts, current)
        self.assertEqual(self.client.writes, [(6, set())])

    def test_capacity_round_robin_preserves_order_within_each_account_group(self):
        events = [{"account_id": a, "group_id": g, "id": i} for i, (a, g) in enumerate(
            [(1, 10), (1, 10), (2, 20), (1, 20), (2, 20)])]
        result = app.StockCapacityScan.order(events, ("2", "20"))
        self.assertEqual([e["id"] for e in result], [2, 3, 0, 4, 1])

    def test_state_changes_while_waiting_for_capacity_cancel_the_decision(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        waiting, resumed = threading.Event(), threading.Event()
        get = self.client.get
        def delayed(path, *args, **kwargs):
            if path.endswith("/accounts/2"):
                waiting.set()
                if not resumed.wait(2):
                    raise AssertionError("capacity scan held the rotation lock")
            return get(path, *args, **kwargs)

        event = dict(self.error, created_at="1970-01-01T00:01:39Z")
        with patch.object(app, "STOCK_ROTATION", True), patch.object(self.client, "get", side_effect=delayed):
            worker = threading.Thread(target=self.rotation.run, args=(self.client, [event], self.accounts, 100))
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                self.assertTrue(self.rotation.lock.acquire(timeout=1))
                try:
                    self.rotation.set_enabled(False)
                    saved = json.loads(app.AUTO_ROTATION_STATE_FILE.read_text())
                    self.assertNotIn(app.error_dedup_id(event), saved["seen_error_ids"])
                finally:
                    self.rotation.lock.release()
            finally:
                resumed.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.client.writes)
        self.assertIn("轮换状态有变", self.rotation.events[-1]["reason"])

    def test_capacity_wait_expires_while_upstream_request_is_still_running(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        release, finished = threading.Event(), threading.Event()
        get = self.client.get
        def slow_read(path, *args, **kwargs):
            release.wait(3)
            finished.set()
            return get(path, *args, **kwargs)

        event = dict(self.error, created_at="1970-01-01T00:01:39Z")
        with (patch.object(app, "STOCK_ROTATION", True), patch.object(app, "STOCK_SCAN_SECONDS", 0.1),
              patch.object(self.client, "get", side_effect=slow_read) as read):
            try:
                start = time.monotonic()
                self.rotation.run(self.client, [event], self.accounts, 100)
                self.assertLess(time.monotonic() - start, 1.0)
                self.rotation.run(self.client, [], self.accounts, 101)
                self.assertFalse(finished.is_set())
                self.assertEqual(read.call_count, 1)
                self.assertFalse(self.client.writes)
            finally:
                release.set()
                self.assertTrue(finished.wait(1))

    def test_slow_target_does_not_block_an_unrelated_group_or_spawn_duplicate_reads(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        self.rotation.strategies[0]["group_ids"] = [10, 20]
        for account_id in (3, 4):
            self.client.groups[account_id] = {20}
            self.accounts[str(account_id)] = dict(self.accounts["2"], id=account_id, group_ids=[20])
        release, finished = threading.Event(), threading.Event()
        get = self.client.get
        def delayed(path, *args, **kwargs):
            if path.endswith("/accounts/1"):
                release.wait(3)
                finished.set()
            return get(path, *args, **kwargs)

        blocked = dict(self.error, created_at="1970-01-01T00:01:39Z")
        other = dict(blocked, id=2, group_id=20, account_id=3)
        with (patch.object(app, "STOCK_ROTATION", True), patch.object(app, "STOCK_SCAN_SECONDS", 0.1),
              patch.object(self.client, "get", side_effect=delayed) as read):
            try:
                self.rotation.run(self.client, [blocked], self.accounts, 100)
                self.rotation.run(self.client, [other], self.accounts, 101)
                self.assertFalse(finished.is_set())
                self.assertEqual(self.client.writes, [(3, set())])
                paths = [call.args[0] for call in read.call_args_list]
                self.assertEqual(paths.count("/api/v1/admin/accounts/1"), 1)
            finally:
                release.set()
                self.assertTrue(finished.wait(1))

    def test_stock_limits_unfinished_lookups_across_polls(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        release = threading.Event()
        get = self.client.get
        def delayed(path, *args, **kwargs):
            release.wait(3)
            return get(path, *args, **kwargs)
        with (patch.object(app, "STOCK_ROTATION", True), patch.object(app, "STOCK_SCAN_SECONDS", 0.05),
              patch.object(app, "STOCK_MAX_PENDING_READS", 2), patch.object(self.client, "get", side_effect=delayed) as read):
            try:
                for i in range(1, 5):
                    self.client.groups[i] = {10}
                    self.accounts[str(i)] = dict(self.accounts["2"], id=i)
                    event = dict(self.error, account_id=i, id=i, created_at="1970-01-01T00:01:39Z")
                    self.rotation.run(self.client, [event], self.accounts, 100 + i)
                self.assertEqual(read.call_count, 2)
                self.assertFalse(self.client.writes)
            finally:
                release.set()
                for worker in self.rotation.pending_capacity_reads.values():
                    worker.join(1)

    def test_stock_detail_body_stops_on_deadline_even_while_bytes_arrive(self):
        clock = [0]
        class SlowBody(io.BytesIO):
            def read1(self, size):
                clock[0] += 1
                return super().read(1)
        client = app.Client("https://example.test", "")
        body = SlowBody(b'{"id": 1, "group_ids": []}')
        with (patch.object(client, "_urlopen", return_value=body),
              patch.object(app.time, "monotonic", side_effect=lambda: clock[0])):
            with self.assertRaises(app.CapacityDeferred):
                client.get("/api/v1/admin/accounts/1", deadline=2)
        self.assertTrue(body.closed)
        self.assertEqual(clock[0], 2)

    def test_due_account_restores_during_another_capacity_read(self):
        self.rotation.enabled, self.rotation.started_at = True, 0
        self.client.groups[3] = set()
        self.rotation.entries["3:20"] = {"account_id": 3, "group_id": 20, "errors": [],
            "status": "quarantined", "stock_removed": True, "stock_remaining_groups": [], "restore_at": 99}
        self.rotation.save()
        get = self.client.get
        waiting, resume = threading.Event(), threading.Event()
        def slow_candidate(path, *args, **kwargs):
            if path.endswith("/accounts/2"):
                waiting.set()
                assert resume.wait(2)
            return get(path, *args, **kwargs)
        event = dict(self.error, created_at="1970-01-01T00:01:39Z")
        with (patch.object(app, "STOCK_ROTATION", True), patch.object(self.client, "get", side_effect=slow_candidate)):
            worker = threading.Thread(target=self.rotation.run, args=(self.client, [event], self.accounts, 100),
                                      kwargs={"recover": False})
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                self.assertTrue(self.rotation.lock.acquire(timeout=1))
                try:
                    self.rotation.recover(self.client, {}, 100)
                    self.rotation.save()
                finally:
                    self.rotation.lock.release()
            finally:
                resume.set()
                worker.join(2)
        self.assertEqual(self.client.writes, [(3, {20})])
        self.assertEqual(self.rotation.entries["3:20"]["status"], "ready")
        self.assertIn(app.error_dedup_id(event), self.rotation.stock_retry_errors)

    def test_quarantine_cap_is_scoped_to_target_group(self):
        # Five of seven accounts in group 10 are already quarantined. A large
        # unrelated group must not raise group 10's 80% removal threshold.
        accounts = {}
        for account_id in range(1, 8):
            accounts[str(account_id)] = {
                "id": account_id, "group_ids": [10], "platform": "openai",
                "status": "active", "schedulable": True,
            }
            self.client.groups[account_id] = {10}
        for account_id in range(8, 21):
            accounts[str(account_id)] = {
                "id": account_id, "group_ids": [20], "platform": "openai",
                "status": "active", "schedulable": True,
            }
            self.client.groups[account_id] = {20}
        for account_id in range(1, 6):
            self.rotation.entries[f"{account_id}:10"] = {
                "account_id": account_id, "group_id": 10,
                "status": "quarantined", "errors": [], "restore_at": 1000,
                "remove_command": {"operation_id": f"{account_id:032x}", "group_id": 10, "member": False},
            }
        event = dict(self.error, id=6, account_id=6)
        self.rotation.handle_error(self.client, event, accounts, 100)
        self.assertFalse(self.client.writes)
        self.assertEqual(self.rotation.events[-1]["guard"], "80% 静置上限")

    def test_atomic_membership_contract_preserves_concurrent_admin_group(self):
        self.client.before_change_group = lambda: self.client.groups[1].add(40)
        self.remove()
        self.assertEqual(self.client.groups[1], {20, 30, 40})

    def test_missing_atomic_endpoint_blocks_mutation(self):
        with patch.object(app, "GROUP_MUTATION_PATH", ""):
            self.remove()
        self.assertFalse(self.client.writes)
        self.assertFalse(self.client.probes)
        self.assertEqual(self.rotation.events[-1]["guard"], "缺少原子分组接口")

    def test_missing_atomic_endpoint_does_not_probe_existing_quarantine(self):
        self.remove()
        with patch.object(app, "GROUP_MUTATION_PATH", ""):
            self.rotation.restore_due(self.client, self.accounts, 160)
        self.assertFalse(self.client.probes)
        self.assertEqual(self.rotation.entries["1:10"]["status"], "quarantined")
        self.assertEqual(self.rotation.entries["1:10"]["restore_retry_at"], 460)

    def test_atomic_client_request_carries_final_capacity_guard(self):
        client = app.Client("https://example.test", "unused")
        command = {"operation_id": "1" * 32, "group_id": 10, "member": False,
                   "model": "gpt-6-sol", "platform": "openai", "minimum_remaining": app.MIN_GROUP_MODEL_CAPACITY}
        with patch.object(client, "get", return_value={}), patch.object(client, "post") as post:
            with self.assertRaises(app.APIError):
                client.change_group("7", command)
            post.assert_not_called()
        client.rotation_caps = dict(protocol=app.ROTATION_PROTOCOL, lookup=True, remove=True,
                                    conditional_restore=True, capacity_guard=True)
        with patch.object(client, "post", return_value={}) as post:
            client.change_group("7", command)
            post.assert_called_once_with("/api/v1/admin/accounts/7/group-memberships", command)
        with patch.object(app, "GROUP_MUTATION_PATH", "/api/v1/admin/accounts/{account_id}"):
            with self.assertRaises(app.APIError):
                client.change_group("7", command)

    def test_capability_probe_retries_after_transient_failure(self):
        client = app.Client("https://example.test", "unused")
        capabilities = {"protocol": app.ROTATION_PROTOCOL, "lookup": True,
                        "remove": True, "conditional_restore": True,
                        "capacity_guard": True}
        with (patch.object(client, "get", side_effect=[app.APIError("连接超时"), capabilities]) as get,
              patch.object(app.time, "monotonic", side_effect=[100, 110, 131])):
            with self.assertRaisesRegex(app.APIError, "连接超时"):
                client.check_rotation_support(False)
            with self.assertRaisesRegex(app.APIError, "连接超时"):
                client.check_rotation_support(False)
            client.check_rotation_support(False)
        self.assertEqual(get.call_count, 2)

    def test_shared_capability_cache_survives_new_poll_client(self):
        capabilities = {"protocol": app.ROTATION_PROTOCOL, "lookup": True,
                        "remove": True, "conditional_restore": True,
                        "capacity_guard": True}
        key = ("https://cache.example", app.hashlib.sha256(b"unused").hexdigest())
        app.Client._capability_cache.pop(key, None)
        first = app.Client("https://cache.example", "unused", shared_cache=True)
        second = app.Client("https://cache.example", "unused", shared_cache=True)
        with patch.object(first, "get", return_value=capabilities) as first_get, \
             patch.object(second, "get", return_value=capabilities) as second_get:
            first.check_rotation_support(False)
            second.check_rotation_support(False)
        self.assertEqual(first_get.call_count, 1)
        self.assertEqual(second_get.call_count, 0)
        app.Client._capability_cache.pop(key, None)

    def test_json_write_error_returns_bad_request(self):
        handler = object.__new__(app.Handler)
        handler.handle_post = lambda: handler.read_write_payload()
        handler.send_json = lambda code, body: (code, body)
        handler.headers = {"Content-Length": "8"}
        handler.rfile = io.BytesIO(b"{broken}")
        self.assertEqual(handler.do_POST()[0], 400)

    def test_failed_restore_does_not_block_another_due_account(self):
        self.remove()
        self.rotation.entries["2:10"] = {"account_id": 2, "group_id": 10, "status": "quarantined",
                                         "restore_at": 150, "errors": [], "cooldown_seconds": 60}
        self.rotation.entries["2:10"].update(remove_command={"operation_id": "2"*32}, membership_version="v2")
        self.client.versions[2, 10] = ("2"*32, "v2")
        self.client.groups[2].discard(10)
        self.client.unreadable_account_ids.add("1")
        self.rotation.restore_due(self.client, self.accounts, 160)
        self.assertEqual(self.rotation.entries["1:10"]["status"], "quarantined")
        self.assertEqual(self.rotation.entries["2:10"]["status"], "ready")

    def test_due_restore_reads_account_missing_from_current_list(self):
        self.remove()
        self.accounts.pop("1")
        self.rotation.restore_due(self.client, self.accounts, 161)
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertEqual(self.rotation.entries["1:10"]["status"], "ready")

    def test_failed_account_feed_still_restores_due_membership(self):
        store = app.Store()
        store.history_done = True
        store.usage_history_done = True
        store.rotation.enabled = True
        store.rotation.probe_enabled = False
        store.rotation.entries["1:10"] = {
            "account_id": 1, "group_id": 10, "status": "quarantined",
            "restore_at": time.time() - 10, "errors": [], "cooldown_seconds": 60,
        }
        store.rotation.entries["1:10"].update(remove_command={"operation_id": "1"*32, "group_id": 10, "member": False,
                                                             "expires_at": 1000}, membership_version="v1")
        self.client.versions[1, 10] = ("1"*32, "v1")
        self.client.groups[1].discard(10)
        self.client.failed_source = "accounts"
        with patch.object(app, "Client", return_value=self.client):
            store.recover_rotation()
            store.poll()
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertEqual(store.rotation.entries["1:10"]["status"], "ready")
        self.assertFalse(store.rotation.enabled)
        self.assertTrue(store.rotation.resume_after_network)
        self.client.failed_source = ""
        with patch.object(app, "Client", return_value=self.client):
            store.poll()
        self.assertTrue(store.rotation.enabled)
        self.assertFalse(store.rotation.resume_after_network)

    def test_recovery_completes_while_account_list_is_blocked(self):
        self.remove()
        store = app.Store()
        store.history_done = True
        entered = threading.Event()
        release = threading.Event()
        get = self.client.get

        def blocked_list(path, query=None):
            if path == "/api/v1/admin/accounts":
                entered.set()
                if not release.wait(2):
                    raise app.APIError("账号列表读取超时")
            return get(path, query)

        with patch.object(app, "Client", return_value=self.client), patch.object(self.client, "get", blocked_list):
            poll = threading.Thread(target=store.poll)
            poll.start()
            try:
                self.assertTrue(entered.wait(2))
                store.recover_rotation()
                self.assertIn(10, self.client.groups[1])
                self.assertTrue(poll.is_alive())
            finally:
                release.set()
                poll.join(2)
                if store.usage_history_thread:
                    store.usage_history_thread.join(2)

    def test_deployment_pause_blocks_persisted_and_manual_enable_but_allows_restore(self):
        self.remove()
        self.rotation.enabled = True
        self.rotation.resume_after_network = True
        self.rotation.save()
        with patch.object(app, "ROTATION_REMOVALS_BLOCKED", True):
            loaded = app.RotationStore()
            self.assertFalse(loaded.enabled)
            self.assertFalse(loaded.resume_after_network)
            with self.assertRaisesRegex(app.APIError, "AUTO_ROTATION_ENABLED=false"):
                loaded.set_enabled(True)
            loaded.run(self.client, [], self.accounts, 161)
            self.assertIn(10, self.client.groups[1])

    def test_overload_from_other_group_does_not_block_healthy_target_group(self):
        self.rotation.enabled = True
        self.rotation.started_at = 0
        strategies = [dict(self.rotation.strategies[0], group_ids=[10, 20])]
        self.rotation.set_settings(strategies, False, self.rotation.probe_model, self.rotation.settings_revision)
        self.client.groups[2].add(20)
        self.accounts["2"]["group_ids"] = [10, 20]
        first = dict(self.error, account_id=2, group_id=20, id=2, created_at="1970-01-01T00:01:38Z")
        second = dict(self.error, created_at="1970-01-01T00:01:39Z")
        self.rotation.run(self.client, [first, second], self.accounts, 100)
        self.assertNotIn(10, self.client.groups[1])

    def test_manual_disable_cancels_network_auto_resume(self):
        self.rotation.enabled = True
        self.rotation.pause_for_network("上游超时")
        self.assertFalse(self.rotation.enabled)
        self.assertTrue(self.rotation.resume_after_network)
        self.rotation.set_enabled(False)
        self.rotation.resume_network(time.time())
        self.assertFalse(self.rotation.enabled)

    def test_network_pause_survives_restart_and_skips_outage_errors(self):
        self.rotation.enabled = True
        self.rotation.pause_for_network("上游超时")
        reloaded = app.RotationStore()
        self.assertTrue(reloaded.resume_after_network)
        self.assertFalse(reloaded.enabled)
        reloaded.baseline_complete = True
        before_resume = time.time()
        reloaded.resume_network(before_resume)
        self.assertTrue(reloaded.enabled)
        self.assertGreaterEqual(reloaded.started_at, before_resume)
        reloaded.baseline_complete = True
        old_error = dict(self.error, source="upstream", created_at=app.utc_iso(
            app.datetime.fromtimestamp(before_resume - 60, app.timezone.utc)))
        reloaded.run(self.client, [old_error], self.accounts, before_resume + 1)
        self.assertFalse(self.client.writes)

    def test_restore_probes_the_model_that_triggered_quarantine(self):
        self.error["model"] = "gpt-5.6-terra"
        self.rotation.probe_enabled = True
        self.rotation.probe_model = "gpt-6-sol"
        self.remove()
        self.rotation.restore_due(self.client, self.accounts, 161)
        self.assertEqual(self.client.probes, [("1", "gpt-5.6-terra")])
        self.assertEqual(self.rotation.entries["1:10"]["status"], "ready")

    def test_refreshed_backup_platform_must_match_error_platform(self):
        self.client.detail_overrides[2] = {"platform": "anthropic"}
        self.remove()
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertFalse(self.client.writes)

    def test_incomplete_sources_do_not_start_new_quarantine(self):
        self.rotation.enabled = True
        self.rotation.started_at = 0
        event = dict(self.error, source="upstream", created_at=app.now())
        self.rotation.run(self.client, [event], self.accounts, time.time(), allow_new_rotations=False)
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertFalse(self.client.writes)

    def test_write_payload_rejects_oversized_body_without_reading(self):
        handler = object.__new__(app.Handler)
        handler.headers = {"Content-Length": "65537"}
        handler.rfile = io.BytesIO(b"")
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            handler.read_write_payload()
        self.assertEqual(handler.rfile.tell(), 0)

    def test_admin_key_redacted_and_cross_origin_redirect_rejected(self):
        self.assertNotIn("adm_sc_example123", app.redact_text("adm_sc_example123"))
        request = app.urllib.request.Request("https://source.example/api", headers={"x-api-key": "adm_sc_example123"})
        with self.assertRaises(app.urllib.error.HTTPError):
            app.SameOriginRedirect().redirect_request(request, None, 302, "Found", {}, "https://other.example/api")
        redirected = app.SameOriginRedirect().redirect_request(request, None, 302, "Found", {}, "https://source.example/next")
        self.assertEqual(redirected.full_url, "https://source.example/next")

    def test_account_probe_accepts_only_confirmed_sse_success(self):
        class Response(io.BytesIO):
            headers = {"Content-Type": "text/event-stream"}

        client = app.Client("https://example.test", "unused")
        success = b'data: {"type":"test_start"}\n\ndata: {"type":"content","text":"ok"}\n\ndata: {"type":"test_complete","success":true}\n\n'
        with patch.object(client, "_urlopen", return_value=Response(success)):
            client.probe_account("2", "gpt-6-sol")
        empty_success = b'data: {"type":"test_start"}\n\ndata: {"type":"test_complete","success":true}\n\n'
        with patch.object(client, "_urlopen", return_value=Response(empty_success)):
            with self.assertRaisesRegex(app.APIError, "没有返回有效内容"):
                client.probe_account("2", "gpt-6-sol")
        failure = b'data: {"type":"test_complete","success":false,"message":"limited"}\n\n'
        with patch.object(client, "_urlopen", return_value=Response(failure)):
            with self.assertRaises(app.APIError):
                client.probe_account("2", "gpt-6-sol")
        with patch.object(client, "_urlopen", return_value=Response(b'data: {"type":"test_start"}\n\n')):
            with self.assertRaisesRegex(app.APIError, "缺少成功结束事件"):
                client.probe_account("2", "gpt-6-sol")
        compatible = b'data: {"type":"content_block_delta","delta":{"text":"ok"}}\n\ndata: {"type":"done"}\n\n'
        with patch.object(client, "_urlopen", return_value=Response(compatible)):
            client.probe_account("2", "gpt-6-sol")

        response = Response(b'{"success":true,"content":"ok"}')
        response.headers = {"Content-Type": "application/json"}
        with patch.object(client, "_urlopen", return_value=response):
            client.probe_account("2", "gpt-6-sol")

    def test_reenable_does_not_process_errors_from_disabled_period(self):
        self.rotation.started_at = 100
        self.rotation.baseline_complete = True
        with patch.object(app.time, "time", return_value=200), patch.object(app, "Client", return_value=self.client):
            self.assertTrue(self.rotation.set_enabled(True))
        self.assertEqual(self.rotation.started_at, 200)
        old_error = dict(self.error, created_at="1970-01-01T00:02:30+00:00")
        self.rotation.run(self.client, [old_error], self.accounts, 201)
        self.assertFalse(self.client.writes)
        new_error = dict(self.error, id=2, created_at="1970-01-01T00:03:30+00:00")
        self.rotation.run(self.client, [old_error, new_error], self.accounts, 211)
        self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_error_without_valid_time_cannot_trigger_rotation(self):
        self.rotation.enabled = True
        self.rotation.baseline_complete = True
        self.rotation.run(self.client, [dict(self.error, created_at="invalid")], self.accounts, 200)
        self.assertFalse(self.client.writes)

    def test_transient_account_read_failure_retries_same_error(self):
        self.rotation.enabled = True
        self.rotation.started_at = 0
        self.rotation.baseline_complete = True
        event = dict(self.error, source="upstream", created_at=app.now())
        self.client.unreadable_account_ids.add(1)
        self.rotation.run(self.client, [event], self.accounts, time.time())
        self.assertNotIn(app.error_dedup_id(event), self.rotation.seen_error_ids)
        self.client.unreadable_account_ids.clear()
        self.rotation.run(self.client, [event], self.accounts, time.time())
        self.assertEqual(self.client.groups[1], {20, 30})

    def test_rejected_write_does_not_claim_admin_removal(self):
        def admin_removes_and_server_rejects():
            self.client.groups[1].discard(10)
            raise app.RejectedWrite("HTTP 409 分组已被管理员调整")

        self.client.before_change_group = admin_removes_and_server_rejects
        with self.assertRaises(app.RejectedWrite):
            self.remove()
        self.assertEqual(self.rotation.entries["1:10"]["status"], "ready")
        self.assertNotIn("pending_groups", self.rotation.entries["1:10"])
        self.rotation.reconcile_pending(self.client, self.accounts)
        self.rotation.restore_due(self.client, self.accounts, 161)
        self.assertEqual(self.client.groups[1], {20, 30})
        self.assertFalse(self.client.writes)

    def test_http_4xx_write_is_definite_rejection(self):
        client = app.Client("https://example.test", "unused")
        rejected = urllib.error.HTTPError("https://example.test/path", 409, "Conflict", {}, io.BytesIO(b"conflict"))
        with patch.object(client, "_urlopen", side_effect=rejected):
            with self.assertRaises(app.RejectedWrite):
                client.post("/path", {})

    def test_idless_errors_have_distinct_dedup_keys(self):
        first = dict(self.error, id="", request_id="", source="upstream", created_at=app.now())
        second = dict(first, model="gpt-5.6-terra")
        self.assertNotEqual(app.error_dedup_id(first), app.error_dedup_id(second))

    def test_normal_write_preserves_fresh_unrelated_groups_and_logs_decision(self):
        self.remove()
        self.assertEqual(self.client.writes, [(1, {20, 30})])
        event = self.rotation.events[-1]
        self.assertEqual((event["action"], event["strategy_name"], event["error_count"], event["cooldown_level"],
                          event["duration_seconds"], event["restore_at"]), ("removed", "过载", 1, 1, 60, 160))
        self.rotation.restore_due(self.client, self.accounts, 160)
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertNotIn("清零", self.rotation.events[-1]["reason"])
        self.assertEqual(len(self.rotation.entries["1:10"]["errors"]), 1)

    def test_timeout_applied_confirms_without_second_put(self):
        self.client.mode = "timeout_applied"
        self.remove()
        self.assertEqual(self.client.writes, [(1, {20, 30})])
        self.assertEqual(self.rotation.events[-1]["action"], "removed")

    def test_timeout_no_effect_keeps_failure_and_reconciles(self):
        self.client.mode = "timeout_no_apply"
        with self.assertRaises(app.RejectedWrite):
            self.remove()
        self.assertEqual(self.rotation.events[-1]["action"], "verification_failed")
        self.rotation.run(self.client, [], self.accounts, 120)
        self.assertEqual(self.rotation.entries["1:10"]["status"], "ready")
        self.assertFalse(self.rotation.entries["1:10"]["errors"])
        self.assertEqual(len(self.client.writes), 1)

    def test_unreadable_after_remove_survives_reload_and_reconciles_while_paused(self):
        self.client.mode = "timeout_then_unreadable"
        with self.assertRaisesRegex(app.APIError, "待核对"):
            self.remove()
        fresh = app.RotationStore()
        self.assertEqual(fresh.entries["1:10"]["status"], "quarantine_pending")
        self.client.unreadable = False
        fresh.run(self.client, [], self.accounts, 120)
        self.assertEqual(fresh.entries["1:10"]["status"], "quarantined")
        self.assertEqual(fresh.events[-1]["action"], "removed")
        self.assertEqual(len(self.client.writes), 1)

    def test_unreadable_after_restore_reconciles_without_replaying_write(self):
        self.remove()
        self.client.mode = "timeout_then_unreadable"
        with self.assertRaisesRegex(app.APIError, "待核对"):
            self.rotation.restore_one(self.client, self.accounts, "1:10", 110, self.removal_id())
        self.assertEqual(self.rotation.entries["1:10"]["status"], "quarantined")
        self.client.unreadable = False
        app.RotationStore().run(self.client, [], self.accounts, 120)
        fresh = app.RotationStore()
        self.assertEqual(fresh.entries["1:10"]["status"], "ready")
        self.assertEqual(fresh.events[-1]["action"], "manual_restored")
        self.assertFalse(fresh.entries["1:10"]["errors"])
        self.assertEqual(len(self.client.writes), 2)

    def test_failed_restore_does_not_mark_recovered(self):
        self.remove()
        self.client.mode = "mismatch"
        self.rotation.restore_due(self.client, self.accounts, 160)
        self.assertEqual(self.rotation.entries["1:10"]["status"], "quarantined")
        self.assertEqual(self.rotation.events[-1]["action"], "verification_failed")

    def test_already_absent_never_schedules_unowned_restore(self):
        self.client.groups[1].discard(10)
        self.remove()
        self.assertFalse(self.client.writes)
        self.assertFalse(self.rotation.snapshot()["active"])

    def test_removing_last_group_accepts_real_empty_detail_shape(self):
        self.client.groups[1] = {10}
        self.remove()
        self.assertEqual(self.client.writes, [(1, set())])
        self.assertEqual(self.rotation.events[-1]["action"], "removed")
        self.rotation.restore_due(self.client, self.accounts, 160)
        self.assertEqual(self.client.groups[1], {10})

    def test_malformed_detail_is_not_treated_as_empty_membership(self):
        with patch.object(self.client, "get", return_value={"data": {"id": 1}}):
            with self.assertRaisesRegex(app.APIError, "缺少完整分组"):
                self.remove()
        self.assertFalse(self.client.writes)

    def test_guard_logs_policy_without_using_error_tier(self):
        self.rotation.handle_error(self.client, self.error, self.accounts, 100, {"1", "2"})
        self.assertFalse(self.client.writes)
        self.assertEqual(self.rotation.events[-1]["guard"], "全账号异常")
        self.assertEqual(self.rotation.entries["1:10"]["errors"], [])

    def test_http_client_does_not_retry_put_before_readback(self):
        client = app.Client("https://example.test", "")
        with patch.object(app.urllib.request.OpenerDirector, "open", side_effect=urllib.error.URLError("timeout")) as request:
            with self.assertRaises(app.APIError):
                client.put("/api/v1/admin/accounts/1", {"group_ids": []})
        self.assertEqual(request.call_count, 1)

    def test_http_client_does_not_retry_post(self):
        client = app.Client("https://example.test", "")
        with patch.object(app.urllib.request.OpenerDirector, "open", side_effect=urllib.error.URLError("timeout")) as request:
            with self.assertRaises(app.APIError):
                client.post("/api/v1/admin/accounts/1/group-memberships", {"group_id": 10, "member": False})
        self.assertEqual(request.call_count, 1)

    def test_incremental_fetch_reads_every_page(self):
        client = app.Client("https://example.test", "")
        point = app.datetime.now(app.timezone.utc)
        pages = [([{"id": number}], {"page": number, "pages": 3, "page_size": 1, "total": 3}) for number in (1, 2, 3)]
        with patch.object(client, "page", side_effect=pages) as fetch:
            result = client.since("/ops/test", point, point)
        self.assertEqual([row["id"] for row in result], [1, 2, 3])
        self.assertEqual([call.args[3] for call in fetch.call_args_list], [1, 2, 3])

    def test_invalid_probe_model_does_not_partially_save_settings(self):
        store = app.Store()
        before = store.rotation.snapshot()
        payload = json.dumps({"cooldowns_hours": [2], "probe_model": "invalid"}).encode()
        handler = object.__new__(app.Handler)
        handler.path = "/api/rotation/settings"
        handler.headers = {"Content-Length": str(len(payload))}
        handler.rfile = io.BytesIO(payload)
        handler.allowed_write = lambda: True
        handler.send_json = lambda code, body: (code, body)
        with patch.object(app, "store", store):
            code, _ = handler.do_POST()
        self.assertEqual(code, 400)
        self.assertEqual(store.rotation.snapshot()["cooldowns"], before["cooldowns"])

    def test_legacy_strategies_can_be_saved_and_stay_inactive_without_scope(self):
        store = app.Store()
        legacy = {"id": "legacy", "name": "旧策略", "status_codes": [502, 503],
                  "keywords": ["overloaded"], "cooldowns": [60, 120]}
        store.rotation.set_settings([legacy], False, store.rotation.probe_model,
                                    store.rotation.settings_revision)
        store = app.Store()

        payload = {"settings_revision": store.rotation.settings_revision, "cooldowns_hours": [0.5],
                   "probe_enabled": False, "strategies": [
                       dict(legacy, platforms=[], group_ids=[], cooldowns_hours=[0.5, 1]),
                       dict(legacy, id="scoped", platforms=["openai"], group_ids=[10], cooldowns_hours=[1]),
                   ]}
        handler = object.__new__(app.Handler)
        handler.path = "/api/rotation/settings"
        handler.allowed_write = lambda: True
        handler.send_json = lambda code, body: (code, body)

        def submit():
            body = json.dumps(payload).encode()
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            with patch.object(app, "store", store):
                return handler.do_POST()

        payload["strategies"][0]["group_ids"] = ["502, 503"]
        code, result = submit()
        self.assertEqual(code, 400)
        self.assertIn("策略“旧策略”的分组 ID", result["error"])
        self.assertEqual(store.rotation.strategies, [legacy])

        payload["strategies"][0]["group_ids"] = []
        code, result = submit()
        self.assertEqual(code, 200)
        self.assertEqual(result["rotation"]["strategies"][0]["cooldowns"], [1800, 3600])
        reloaded = app.RotationStore()
        self.assertEqual(reloaded.strategies[0]["group_ids"], [])
        self.assertEqual(reloaded.match_strategy(self.error)["id"], "scoped")
        self.assertIsNone(reloaded.match_strategy(dict(self.error, group_id=20)))
        self.assertEqual(self.client.writes, [])

    def test_saved_strategy_runs_through_quarantine_and_restore(self):
        store = app.Store()
        payload = json.dumps({"settings_revision": store.rotation.settings_revision, "cooldowns_hours": [1 / 60], "probe_enabled": False,
                              "probe_model": "gpt-6-sol", "strategies": [{
                                  "id": "safe", "name": "过载", "platforms": ["openai"],
                                  "group_ids": [10], "status_codes": [503],
                                  "keywords": ["overloaded"], "cooldowns_hours": [1 / 60],
                              }]}).encode()
        handler = object.__new__(app.Handler)
        handler.path = "/api/rotation/settings"
        handler.headers = {"Content-Length": str(len(payload))}
        handler.rfile = io.BytesIO(payload)
        handler.allowed_write = lambda: True
        handler.send_json = lambda code, body: (code, body)
        with patch.object(app, "store", store):
            status, result = handler.do_POST()
            handler.rfile = io.BytesIO(payload)
            stale_status, _ = handler.do_POST()
        self.assertEqual(status, 200)
        self.assertEqual(stale_status, 409)
        self.assertEqual(result["rotation"]["strategies"][0]["group_ids"], [10])
        current = time.time()
        store.rotation.enabled = True
        store.rotation.started_at = current - 5
        store.rotation.baseline_complete = True
        event = dict(self.error, id=99, created_at=app.now(), source="upstream")
        store.rotation.run(self.client, [event], self.accounts, current)
        self.assertEqual(self.client.groups[1], {20, 30})
        self.assertEqual(store.rotation.entries["1:10"]["status"], "quarantined")
        store.rotation.restore_due(self.client, self.accounts, current + 61)
        self.assertEqual(self.client.groups[1], {10, 20, 30})
        self.assertEqual(store.rotation.entries["1:10"]["status"], "ready")

    def test_sync_keeps_previous_accounts_and_separately_reports_log_failure(self):
        store = app.Store()
        store.history_done = True
        with patch.object(app, "Client", return_value=self.client):
            store.poll()
            _, first = store.snapshot(None, None)
            self.client.failed_source = "accounts"
            store.poll()
            _, later = store.snapshot(None, None)
            self.assertEqual(later["group_stats"], first["group_stats"])
            self.assertEqual(later["sources"]["accounts"]["state"], "error")
            self.assertEqual(later["sources"]["logs"]["state"], "ok")
            self.client.failed_source = "logs"
            store.poll()
        _, degraded = store.snapshot(None, None)
        self.assertEqual(degraded["sources"]["accounts"]["state"], "ok")
        self.assertEqual(degraded["sources"]["logs"]["state"], "error")
        self.assertEqual(len(degraded["request_logs"]), 1)
        self.assertTrue(self.client.since_calls)

    def test_missing_log_endpoint_reports_partial_history(self):
        store = app.Store()
        self.client.failed_source = "logs_missing"
        with patch.object(app, "Client", return_value=self.client):
            store._load_history()
        self.assertTrue(store.history_done)
        self.assertEqual(store.value["history"]["state"], "partial")
        self.assertFalse(store.value["request_logs"])
        self.assertGreaterEqual(len(self.client.history_starts), app.HISTORY_DAYS * 2)

    def test_http_status_and_manual_restore_flow(self):
        store = app.Store()
        store.rotation = self.rotation
        self.remove()
        store.value["group_stats"]["account_ids_by_group"] = {"20": ["1"], "30": ["1"]}
        fake_server = type("FakeServer", (), {"server_name": "localhost", "server_port": 8095})()

        def request(method, path, payload=None, token=True, host="localhost:8095", origin=None):
            body = json.dumps(payload).encode() if payload is not None else b""
            incoming, outgoing = socket.socketpair()
            with incoming, outgoing:
                headers = (f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
                           f"Connection: close\r\nContent-Length: {len(body)}\r\n")
                if token:
                    headers += f"X-Ops-Token: {app.WRITE_TOKEN}\r\n"
                if origin:
                    headers += f"Origin: {origin}\r\n"
                headers += "\r\n"
                outgoing.sendall(headers.encode() + body)
                outgoing.shutdown(socket.SHUT_WR)
                app.Handler(incoming, ("localhost", 0), fake_server)
                incoming.shutdown(socket.SHUT_WR)
                with outgoing.makefile("rb") as stream:
                    headers, _, content = stream.read().partition(b"\r\n\r\n")
            return headers.split()[1], json.loads(content)

        with patch.object(app, "store", store), patch.object(app, "Client", return_value=self.client):
            code, status = request("GET", "/api/status")
            self.assertEqual(code, b"200")
            self.assertEqual(status["sources"]["accounts"]["state"], "waiting")
            for missing_or_invalid in ({}, {"enabled": "false"}):
                code, _ = request("POST", "/api/rotation/toggle", missing_or_invalid)
                self.assertEqual(code, b"400")
                self.assertFalse(store.rotation.enabled)
            for options in ({"token": False}, {"host": "example.test"}, {"origin": "https://example.test"}):
                code, _ = request("POST", "/api/rotation/toggle", **options)
                self.assertEqual(code, b"403")
                self.assertFalse(store.rotation.enabled)
            for operation in ("old-operation", None):
                code, _ = request("POST", "/api/rotation/restore", {"key": "1:10", "operation_id": operation})
                self.assertEqual(code, b"409")
            code, result = request("POST", "/api/rotation/restore", {"key": "1:10", "operation_id": self.removal_id()})
            self.assertEqual(code, b"200")
            self.assertFalse(result["rotation"]["active"])
            code, status = request("GET", "/api/status")
            self.assertEqual(status["group_stats"]["account_ids_by_group"]["10"], ["1"])

    def test_remote_bind_requires_verified_operator_identity(self):
        handler = object.__new__(app.Handler)
        handler.headers = {}
        with patch.object(app, "REMOTE_BIND_REQUIRES_OPERATOR", True), \
             patch.object(app, "AUDIT_PROXY_SECRET", ""):
            with self.assertRaisesRegex(ValueError, "远程监听必须配置"):
                handler.operator()

    def test_remote_reads_require_verified_proxy_but_local_healthcheck_works(self):
        handler = object.__new__(app.Handler)
        handler.headers = {"Host": "localhost:8095"}
        handler.client_address = ("127.0.0.1", 12345)
        with patch.object(app, "REMOTE_BIND_REQUIRES_OPERATOR", True), \
             patch.object(app, "AUDIT_PROXY_SECRET", "x" * 32), \
             patch.object(handler, "send_json", side_effect=lambda status, *args: status), \
             patch.object(handler, "send_status", return_value=200):
            handler.path = "/api/status"
            self.assertEqual(handler.do_GET(), 403)
            handler.path = "/health"
            self.assertEqual(handler.do_GET(), 503)
            handler.path = "/api/status"
            handler.headers.update({"X-Ops-Operator": "operator-a", "X-Ops-Proxy-Secret": "x" * 32})
            self.assertEqual(handler.do_GET(), 200)


if __name__ == "__main__":
    unittest.main()
