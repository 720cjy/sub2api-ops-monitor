import json
import io
import os
import socket
import tempfile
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

    def get(self, path, query=None):
        if path.endswith("/accounts"):
            if self.failed_source == "accounts":
                raise app.APIError("账号分页不可用")
            return {"items": [{"id": n, "group_ids": sorted(g)} for n, g in self.groups.items()]}
        if path.endswith("/groups"):
            return {"items": [{"id": 10, "name": "生产"}]}
        if self.unreadable:
            raise app.APIError("回读超时")
        account_id = int(path.rsplit("/", 1)[1])
        account = {"id": account_id, "platform": "openai", "type": "oauth"}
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
        self.client = FakeClient()
        self.rotation = app.RotationStore()
        self.rotation.enabled = False
        self.rotation.probe_enabled = False
        self.rotation.set_strategies([
            {"id": "one", "name": "过载", "status_codes": [503], "keywords": ["overloaded"], "cooldowns": [60, 120]},
        ])
        self.accounts = {"1": {"id": 1, "group_ids": [10, 20]}, "2": {"id": 2, "group_ids": [10]}}
        self.error = {"id": 1, "account_id": 1, "group_id": 10, "status_code": 503, "message": "overloaded"}

    def remove(self):
        self.rotation.handle_error(self.client, self.error, self.accounts, 100)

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

    def test_reenable_does_not_process_errors_from_disabled_period(self):
        self.rotation.started_at = 100
        self.rotation.seen_error_ids.add("seed")
        with patch.object(app.time, "time", return_value=200):
            self.assertTrue(self.rotation.toggle())
        self.assertEqual(self.rotation.started_at, 200)
        old_error = dict(self.error, created_at="1970-01-01T00:02:30+00:00")
        self.rotation.run(self.client, [old_error], self.accounts, 201)
        self.assertFalse(self.client.writes)
        new_error = dict(self.error, id=2, created_at="1970-01-01T00:03:30+00:00")
        self.rotation.run(self.client, [old_error, new_error], self.accounts, 211)
        self.assertEqual(self.client.writes, [(1, {20, 30})])

    def test_error_without_valid_time_cannot_trigger_rotation(self):
        self.rotation.enabled = True
        self.rotation.seen_error_ids.add("seed")
        self.rotation.run(self.client, [dict(self.error, created_at="invalid")], self.accounts, 200)
        self.assertFalse(self.client.writes)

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
        with self.assertRaisesRegex(app.APIError, "回读与目标不一致"):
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
            self.rotation.restore_one(self.client, self.accounts, "1:10", 110)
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
        with self.assertRaises(app.APIError):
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
        with patch.object(app.urllib.request, "urlopen", side_effect=urllib.error.URLError("timeout")) as request:
            with self.assertRaises(app.APIError):
                client.put("/api/v1/admin/accounts/1", {"group_ids": []})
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
            for options in ({"token": False}, {"host": "example.test"}, {"origin": "https://example.test"}):
                code, _ = request("POST", "/api/rotation/toggle", **options)
                self.assertEqual(code, b"403")
                self.assertFalse(store.rotation.enabled)
            code, result = request("POST", "/api/rotation/restore", {"key": "1:10"})
            self.assertEqual(code, b"200")
            self.assertFalse(result["rotation"]["active"])
            code, status = request("GET", "/api/status")
            self.assertEqual(status["group_stats"]["account_ids_by_group"]["10"], ["1"])


if __name__ == "__main__":
    unittest.main()
