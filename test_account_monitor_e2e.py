"""Exercise the deployed HTTP entry point against a synthetic loopback Sub2API."""
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
TEST_KEY = "synthetic-management-key"
PRIVATE_FIELD = "fixture-secret-must-remain-upstream"
IDENTITY = {"X-Ops-Operator": "fixture-operator", "X-Ops-Proxy-Secret": "integration-only-proxy-secret-at-least-32"}
PUBLIC_HTTP = build_opener(ProxyHandler({}))


def fetch(url, *, headers=None, data=None):
    request = Request(url, data=None if data is None else json.dumps(data).encode(),
                      headers={"Content-Type": "application/json", **(headers or {})})
    try:
        response = PUBLIC_HTTP.open(request, timeout=5)
    except HTTPError as error:
        response = error
    with response:
        body = response.read().decode()
        return response.status, response.headers, body


def account_write_headers(base):
    html = fetch(base + "/accounts", headers=IDENTITY)[2]
    token = re.search(r'<meta name="ops-write-token" content="([^"]+)"', html).group(1)
    return {**IDENTITY, "Origin": base, "X-Ops-Token": token}


class SyntheticAPI(ThreadingHTTPServer):
    def __init__(self, key=TEST_KEY):
        super().__init__(("127.0.0.1", 0), FixtureHandler)
        self.key = key
        self.lock = threading.Lock()
        self.calls = Counter()
        self.daily_windows = []
        self.write_log = []
        self.directory_scans = 0
        self.schedulable = {21: True, 22: False}
        self.drop_write = False
        self.schedule_response_status = 200
        self.schedule_denied = False
        self.fail_readback = False
        self.fail_next_detail = False
        self.detail_status = {}
        self.accounts_down = False
        self.groups_denied = False
        self.reset_card_count = 0
        self.reset_result = (200, {"code": "success", "cache_refreshed": True, "account_state_recovered": True,
                                    "quota": {"rate_limit_reset_credits": {"available_count": 0}},
                                    "account": {"credentials": {"access_token": PRIVATE_FIELD}}})

    def accounts(self):
        return [{"id": i, "name": name, "status": "active", "platform": "openai", "type": "oauth",
                 "schedulable": self.schedulable[i], "priority": i - 21,
                 "group_ids": [4], "extra": {"codex_7d_used_percent": 43},
                 "credentials": {"email": f"fixture{i}@example.invalid", "refresh_token": PRIVATE_FIELD}}
                for i, name in ((21, "Fixture active"), (22, "Fixture paused"))]


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, data, code=200):
        reason = {"reason": data["reason"]} if code == 404 and "reason" in data else {}
        raw = json.dumps({"code": 0 if code == 200 else code, "data": data, **reason}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path.removeprefix("/api/v1/admin/")
        q = parse_qs(parsed.query)
        tuning_read = (getattr(self.server, "allow_tuning_reads", False)
                       and path.startswith("accounts")
                       and self.headers.get("x-api-key") == "adm_sc_"+"a"*24+"_"+"c"*64)
        priority_read = (hasattr(self.server, "site_priority_values") and path.startswith("accounts")
                         and self.headers.get("x-api-key") == getattr(self.server, "schedule_key", None))
        if self.headers.get("x-api-key") != self.server.key and not (tuning_read or priority_read):
            return self.respond({}, 401)
        with self.server.lock:
            self.server.calls[path] += 1
            code, value = self.result(path, q)
        if tuning_read and path.startswith("accounts/"):
            # A scoped tuning identity can see group IDs but not model mappings.
            value.pop("credentials", None)
        if priority_read and hasattr(self.server, "group_links") and not self.server.writer_full_access:
            value.pop("account_groups", None)
        self.respond(value, code)

    def result(self, path, q):
        server = self.server
        stamp = datetime.now(timezone.utc)
        midnight = stamp.astimezone(timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0)
        def page(items):
            return {"items": items, "page": 1, "pages": 1, "total": len(items)}

        if path == "accounts":
            # The ops poll uses its own page size and can run concurrently with this test.
            if q.get("page_size") == ["100"]:
                server.directory_scans += 1
            return (503, {}) if server.accounts_down else (200, page(server.accounts()))
        if path in {"accounts/21", "accounts/22"}:
            if path in server.detail_status:
                failure = server.detail_status[path]
                return failure if isinstance(failure, tuple) else (failure, {})
            if server.fail_next_detail:
                server.fail_next_detail = False
                return 503, {}
            row = next(a for a in server.accounts() if a["id"] == int(path.split("/")[1]))
            if row["id"] == 21:
                row["extra"]["codex_reset_credit_snapshot"] = {
                    "available_count": 2, "credits": [
                        {"expires_at": (stamp - timedelta(days=1)).isoformat(), "id": PRIVATE_FIELD},
                        {"expires_at": (stamp + timedelta(days=1)).isoformat(), "id": PRIVATE_FIELD},
                    ],
                }
            return 200, row
        if path == "openai/accounts/21/quota":
            return 200, {"rate_limit_reset_credits": {"available_count": server.reset_card_count}, "fetched_at": 1735689600,
                         "email": PRIVATE_FIELD, "credits": {"balance": PRIVATE_FIELD}}
        if path == "openai/accounts/22/quota":
            return 403, {"error": PRIVATE_FIELD}
        if path == "groups":
            if server.groups_denied:
                return 403, {}
            return 200, page([{"id": 4, "name": "Fixture group"}])
        if path == "proxies":
            return 200, page([{"id": 3, "name": "Fixture proxy", "password": PRIVATE_FIELD}])
        if path == "ops/account-availability":
            return 200, {"account": {"21": {"is_available": True}, "22": {"is_available": False}}}
        if path == "usage/stats":
            if q.get("timezone") != ["Asia/Shanghai"] or q.get("start_date") != q.get("end_date"):
                return 400, {}
            return 200, dict(total_requests=1, total_input_tokens=1, total_output_tokens=2,
                             total_cache_creation_tokens=3, total_cache_read_tokens=4, total_cost=2,
                             total_actual_cost=1, total_account_cost=1.5, average_duration_ms=700,
                             credentials=PRIVATE_FIELD)
        if path == "dashboard/snapshot-v2":
            return 403, {"error": PRIVATE_FIELD}
        if path == "usage":
            sample = {"account_id": 21, "input_tokens": 2, "cache_read_tokens": 8, "cache_creation_tokens": 0}
            return 200, page([{**sample, "id": 200, "created_at": midnight.isoformat()},
                              {**sample, "id": 199, "created_at": (midnight - timedelta(seconds=1)).isoformat(),
                               "input_tokens": 100, "cache_read_tokens": 0}])
        if path == "ops/requests" and q.get("page_size") == ["20"] and "account_id" in q:
            server.log_filters = {key:q[key] for key in ("account_id", "kind") if key in q}
            return 200, page([{"account_id":21,"status":"success","model":"fixture"}])
        if path == "ops/requests" and "account_id" in q:
            start, end = [datetime.fromisoformat(q[k][0]) for k in ("start_time", "end_time")]
            server.daily_windows.append((start, end))
            if q.get("kind") != ["success"]:
                return 400, {}
            return 200, {**page([]), "total": 3 if q["account_id"] == ["21"] else 0}
        if path == "ops/upstream-errors" and q.get("view") == ["all"]:
            if getattr(server, "allow_tuning_reads", False):
                return 200, page([])
            return 200, page([{"id": 99}])
        if path == "ops/upstream-errors/99":
            return 200, {"id": 99, "created_at": midnight.isoformat(),
                         "account_id": 21, "upstream_status_code": 503,
                         "upstream_error_message": "server_is_overloaded",
                         "upstream_request_body": PRIVATE_FIELD}
        if path == "ops/requests" and getattr(server, "large_logs", False) and q.get("page_size") == ["20"]:
            number = int(q["page"][0])
            return 200, {"page": number, "page_size": 20, "total": 5_000_005, "items": [
                {"kind": "success", "model": str((number-1)*20+n+1), "request_id": PRIVATE_FIELD,
                 "credentials": {"access_token": PRIVATE_FIELD}} for n in range(20)]}
        if path == "ops/requests" and hasattr(server, "model_logs"):
            return 200, page(server.model_logs)
        if path in {"ops/upstream-errors", "ops/request-errors", "ops/requests"}:
            return 200, page([])
        return 404, {}

    def do_PUT(self):
        if hasattr(self.server, "group_links"):
            aid = int(self.path.rsplit("/", 1)[1])
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("x-api-key") != self.server.schedule_key or set(body) != {"group_ids"}:
                return self.respond({}, 403)
            with self.server.lock:
                self.server.write_log.append((self.path, body))
                if not self.server.drop_write:
                    prior = self.server.group_links[aid]
                    self.server.group_links[aid] = {group: prior.get(group, {
                        "group_id":group, "priority":index+1, "created_at":datetime.now(timezone.utc).isoformat()})
                        for index, group in enumerate(body["group_ids"])}
                return self.respond({}, self.server.schedule_response_status)
        if hasattr(self.server, "site_priority_values"):
            aid = int(self.path.rsplit("/", 1)[1])
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("x-api-key") != self.server.schedule_key or set(body) != {"priority"}:
                return self.respond({}, 403)
            if self.server.schedule_denied:
                return self.respond({"detail": PRIVATE_FIELD}, 403)
            with self.server.lock:
                self.server.write_log.append((self.path, body))
                if not self.server.drop_write:
                    self.server.site_priority_values[aid] = body["priority"]
                self.server.fail_next_detail = self.server.fail_readback
            return self.respond({}, self.server.schedule_response_status)
        if (not hasattr(self.server, "rest_groups") or self.path != "/api/v1/admin/accounts/21"
                or self.headers.get("x-api-key") != "adm_sc_"+"a"*24+"_"+"c"*64):
            return self.respond({}, 403)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            self.server.write_log.append((self.path, body))
            if hasattr(self.server, "manual_level") and set(body) == {"priority"}:
                self.server.manual_level = body["priority"]
                return self.respond({"code":0}, 200)
            if body != {"group_ids":[19]} or self.server.rest_groups:
                return self.respond({}, 409)
            self.server.rest_groups = [19]
        return self.respond({"code":0}, 200)

    def do_POST(self):
        path = self.path
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        expected_key = (getattr(self.server, "schedule_key", self.server.key) if path.endswith("/schedulable")
                        else getattr(self.server, "reset_key", self.server.key))
        if self.headers.get("x-api-key") != expected_key:
            return self.respond({}, 401)
        with self.server.lock:
            self.server.write_log.append((path, body))
            if path == "/api/v1/admin/openai/accounts/21/reset-quota" and body == {}:
                status, result = self.server.reset_result
                return self.respond(result, status)
            if path == "/api/v1/admin/openai/accounts/22/reset-quota" and body == {}:
                return self.respond({"detail": PRIVATE_FIELD}, 403)
            if path != "/api/v1/admin/accounts/21/schedulable" or set(body) != {"schedulable"} or type(body["schedulable"]) is not bool:
                return self.respond({}, 400)
            if self.server.schedule_denied:
                return self.respond({"detail": PRIVATE_FIELD}, 403)
            if not self.server.drop_write:
                self.server.schedulable[21] = body["schedulable"]
                if hasattr(self.server, "schedule_updated"):
                    self.server.schedule_updated = datetime.now(timezone.utc).isoformat()
            self.server.fail_next_detail = self.server.fail_readback
            value = self.server.accounts()[0]
        self.respond(value, self.server.schedule_response_status)


@contextmanager
def running_upstream(key=TEST_KEY):
    with SyntheticAPI(key) as upstream:
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            yield upstream
        finally:
            upstream.shutdown()
            thread.join(3)


@contextmanager
def running_monitor(*, feature=True, scheduling=None, reset_cards=None, scheduling_operators=None,
                    reset_card_operators=None, overload=True, key=TEST_KEY, upstream=None, state_dir=None,
                    proxy_secret=IDENTITY["X-Ops-Proxy-Secret"], tuning_accounts=None, schedule_key=None, reset_key=None,
                    enable_tuning=False, control_url=None, expected_health=200, retention=168, manual_priority=False,
                    manual_rest_enabled=False, manual_group_rest=False, extra_tuning_groups=None, full_admin=False):
    service = nullcontext(upstream) if upstream is not None else running_upstream(key)
    storage = nullcontext(state_dir) if state_dir is not None else tempfile.TemporaryDirectory()
    with service as upstream, storage as temp:
        with socket.socket() as reserver:
            reserver.bind(("127.0.0.1", 0))
            port = reserver.getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}"
        config = {
            "OPS_MONITOR_PORT": str(port), "OPS_MONITOR_BIND_HOST": "127.0.0.1",
            "SUB2API_BASE_URL": f"http://127.0.0.1:{upstream.server_port}", "SUB2API_ADMIN_API_KEY": upstream.key,
            "OPS_AUDIT_PROXY_SECRET": proxy_secret, "OPS_ACCOUNT_MONITOR_ENABLED": str(feature),
            "AUTO_ROTATION_STATE_FILE": str(Path(temp) / "rotation.json"), "AUTO_ROTATION_ENABLED": "false",
            "POLL_INTERVAL_SECONDS": "5", "OPS_DATA_RETENTION_HOURS": str(retention),
        }
        if overload is not None:
            config["OPS_ACCOUNT_OVERLOAD_ENABLED"] = str(overload)
        if schedule_key:
            upstream.schedule_key = schedule_key
            config["OPS_ACCOUNT_SCHEDULING_API_KEY"] = schedule_key
        if manual_priority:
            config["OPS_ACCOUNT_MANUAL_PRIORITY_ENABLED"] = "true"
        if manual_rest_enabled:
            config["OPS_ACCOUNT_MANUAL_REST_ENABLED"] = "true"
        if manual_group_rest:
            config["OPS_ACCOUNT_MANUAL_GROUP_REST_ENABLED"] = "true"
        if extra_tuning_groups is not None:
            config["OPS_ACCOUNT_TUNING_EXTRA_GROUP_IDS"] = extra_tuning_groups
            config["OPS_ACCOUNT_TUNING_GROUP_WRITE_KEYS"] = json.dumps({
                "19": "adm_sc_"+"d"*24+"_"+"e"*64, "20": "adm_sc_"+"f"*24+"_"+"e"*64})
        if reset_key:
            upstream.reset_key = reset_key
            config["OPS_ACCOUNT_RESET_CARDS_API_KEY"] = reset_key
        if enable_tuning:
            config["OPS_ACCOUNT_TUNING_ENABLED"] = "true"
        if control_url:
            config["OPS_ACCOUNT_TUNING_CONTROL_URL"] = control_url
        if tuning_accounts is not None:
            config.update(OPS_ACCOUNT_TUNING_ENABLED="true", OPS_ACCOUNT_TUNING_ACCOUNT_IDS=tuning_accounts,
                          OPS_ACCOUNT_TUNING_GROUP_IDS="19", OPS_ACCOUNT_TUNING_API_KEY="adm_sc_"+"a"*24+"_"+"c"*64)
        if scheduling is not None:
            config["OPS_ACCOUNT_SCHEDULING_ENABLED"] = str(scheduling)
        if reset_cards is not None:
            config["OPS_ACCOUNT_RESET_CARDS_ENABLED"] = str(reset_cards)
        if scheduling_operators is not None:
            config["OPS_ACCOUNT_SCHEDULING_OPERATORS"] = scheduling_operators
        if reset_card_operators is not None:
            config["OPS_ACCOUNT_RESET_CARDS_OPERATORS"] = reset_card_operators
        if full_admin:
            config["OPS_ADMIN_FULL_ACCESS"] = "true"
            for field in ("OPS_ACCOUNT_SCHEDULING_API_KEY", "OPS_ACCOUNT_RESET_CARDS_API_KEY",
                          "OPS_ACCOUNT_TUNING_API_KEY", "OPS_ACCOUNT_TUNING_MEMBERSHIP_API_KEY"):
                config[field] = upstream.key
        with subprocess.Popen([sys.executable, "-B", str(ROOT / "app.py")], env={**config, "PATH": os.defpath},
                              cwd=temp, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 10
                while True:
                    if proc.poll() is not None:
                        raise RuntimeError(proc.stderr.read().decode())
                    try:
                        code, _, health = fetch(endpoint + "/health")
                        if code == expected_health and (code == 200 or json.loads(health).get("last_success_at")):
                            break
                    except URLError:
                        pass
                    if time.monotonic() > deadline:
                        raise RuntimeError("Fixture Monitor did not become healthy")
                    time.sleep(.1)
                yield endpoint, upstream
            finally:
                proc.terminate()
                try:
                    proc.wait(3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


class IntegratedAccountMonitorTests(unittest.TestCase):
    def test_scoped_account_refresh_review_and_resume_stay_in_the_same_group(self):
        import hashlib
        from account_monitor import ResetCardActions
        from account_tuning import Tuning
        from account_policy import fresh

        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            upstream.allow_tuning_reads = True
            original = upstream.accounts
            upstream.accounts = lambda: [dict(row, group_ids=[20], priority=2, concurrency=5,
                schedulable=True, credentials={"model_mapping":{"m":"m"}}) for row in original()]
            ledger = ResetCardActions(Path(directory)/"rotation.json.reset-cards.sqlite3",
                                      f"http://127.0.0.1:{upstream.server_port}")
            extra = Tuning(ledger, 20)
            stamp = time.time()
            event = dict(kind="policy", action="adjust", at=stamp, account_id="21", reason="test",
                         previous=dict(priority=2, concurrency=5), target=dict(priority=3, concurrency=5))
            ref = "b"*32
            intent = dict(id=ref, action="adjust", event=event, before=dict(event["previous"], groups=[20]),
                          expected=dict(event["target"], groups=[20]), next=fresh(stamp))
            state = extra.read()
            state.update(pilot=dict(id=21, members=[21], group=20, auto_enroll=True,
                                    writer=hashlib.sha256(("a"*24).encode()).hexdigest()[:12],
                                    approved_by=IDENTITY["X-Ops-Operator"], confirmed_at=stamp),
                         event_policy={"21":dict(fresh(stamp), intent=intent)})
            extra.save(state, event=(ref, event))
            with running_monitor(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                                 tuning_accounts="all", extra_tuning_groups="20",
                                 scheduling_operators=IDENTITY["X-Ops-Operator"]) as (base, _):
                actor = account_write_headers(base)
                visitor = {**actor, "X-Ops-Operator":"viewer"}
                path = base+"/api/accounts"
                primary = json.loads(fetch(path, headers=actor)[2])
                self.assertEqual(primary["tuning_group_id"], 19)
                self.assertIsNone(primary["tuning_review"])
                suffix = "?tuning_group=20"
                for url, data in ((path, None), (path+"/refresh", {})):
                    self.assertEqual(fetch(url+suffix, headers=visitor, data=data)[0], 403)
                    status, _, raw = fetch(url+suffix, headers=actor, data=data)
                    self.assertEqual(status, 200, raw[:100])
                    page = json.loads(raw)
                    self.assertEqual(page["tuning_group_id"], 20)
                    self.assertEqual([g["id"] for g in page["tuning_group_options"]], [19,20])
                    self.assertEqual(page["tuning_review"]["operation_id"], ref)
                close = base+"/api/tuning/close-review"
                op = dict(account_id=21, operation_id=ref)
                self.assertEqual(fetch(close, headers=actor, data=op)[0], 409)
                self.assertEqual(fetch(close+suffix, headers=actor, data=op)[0], 200)
                self.assertEqual(extra.read()["holds"], [21])
                resume = path+"/21/tuning/resume"
                self.assertEqual(fetch(resume, headers=actor, data={})[0], 403)
                self.assertEqual(fetch(resume+suffix, headers=actor, data={"hold_ref": __import__("account_tuning").hold_reference(extra.read(),21)})[0], 200)
                self.assertEqual(extra.read()["holds"], [])
                self.assertEqual(Tuning(ledger).read()["holds"], [])
                self.assertEqual(upstream.write_log, [])

    def test_lost_schedule_receipt_with_deleted_account_survives_restart_and_closes_once(self):
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            config = dict(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                          schedule_key="adm_sc_fixture_writer", scheduling_operators=IDENTITY["X-Ops-Operator"])
            with running_monitor(**config) as (base, _):
                upstream.fail_readback = True
                headers = account_write_headers(base)
                action = base+"/api/accounts/21/schedulable"
                change = dict(expected=True, schedulable=False, operation_id="c"*32)
                self.assertEqual(fetch(action, headers=headers, data=change)[0], 502)
            upstream.detail_status["accounts/21"] = (404, {"reason":"ACCOUNT_NOT_FOUND"})
            original = upstream.accounts
            upstream.accounts = lambda: original()[1:]
            with running_monitor(**config) as (base, _):
                headers = account_write_headers(base)
                listing = base+"/api/management/pending-operations"
                row, = json.loads(fetch(listing, headers=headers)[2])["operations"]
                self.assertEqual((row["account_id"], row["kind"]), ("21", "schedule"))
                close = base+"/api/management/close-missing-account"
                body = dict(account_id=21, operation_id=row["operation_id"])
                self.assertEqual(fetch(close, headers=headers, data=body)[0], 200)
                self.assertEqual(fetch(close, headers=headers, data=body)[0], 409)
                self.assertEqual(json.loads(fetch(listing, headers=headers)[2])["operations"], [])
                self.assertEqual(len(upstream.write_log), 1)

    def test_shared_group_rest_rejects_before_writing_even_with_legacy_flag(self):
        with running_upstream() as upstream:
            upstream.site_priority_values = {}
            upstream.schedule_updated = datetime.now(timezone.utc).isoformat()
            original = upstream.accounts
            upstream.accounts = lambda: [
                dict(row, concurrency=5, updated_at=upstream.schedule_updated, group_ids=[19, 20])
                for row in original()]
            with running_monitor(upstream=upstream, overload=False, scheduling=True,
                                 scheduling_operators=IDENTITY["X-Ops-Operator"], schedule_key="adm_sc_group_editor",
                                 manual_rest_enabled=True, manual_group_rest=True) as (base, _):
                headers = account_write_headers(base)
                path = base+"/api/accounts/21/manual-rest"
                inspect = json.loads(fetch(path, headers=headers, data={"action":"inspect"})[2])
                change = {"action":"start", "ref":inspect["ref"], "minutes":1, "reason":"planned", "group_id":19}
                self.assertFalse(inspect["group_rest_enabled"])
                self.assertEqual(fetch(path, headers=headers, data=change)[0], 409)
                self.assertFalse(upstream.write_log)
                self.assertEqual(upstream.accounts()[0]["group_ids"], [19, 20])

    def test_close_deleted_account_requires_authoritative_reason_and_settles_operation(self):
        for unconfirmed in (False, True):
            with self.subTest(unconfirmed=unconfirmed):
                self.check_close_deleted_account(unconfirmed)

    def check_close_deleted_account(self, unconfirmed):
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            upstream.site_priority_values = {}
            upstream.schedule_updated = datetime.now(timezone.utc).isoformat()
            original = upstream.accounts
            upstream.accounts = lambda: [
                dict(row, concurrency=6, group_ids=[], updated_at=upstream.schedule_updated)
                for row in original()]
            with running_monitor(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                                 scheduling_operators=IDENTITY["X-Ops-Operator"], schedule_key="adm_sc_fixture_writer",
                                 manual_rest_enabled=True) as (base, _):
                headers = account_write_headers(base)
                rest = base+"/api/accounts/21/manual-rest"
                snapshot = json.loads(fetch(rest, headers=headers, data={"action":"inspect"})[2])
                upstream.fail_readback = unconfirmed
                status, _, body = fetch(rest, headers=headers, data=dict(
                    action="start", ref=snapshot["ref"], minutes=1, reason="synthetic maintenance"))
                self.assertEqual(status, 502 if unconfirmed else 200, body)
                listing = base+"/api/management/pending-operations"
                close = base+"/api/management/close-missing-account"
                pending = json.loads(fetch(listing, headers=headers)[2])
                self.assertEqual(len(pending["operations"]), 1, pending)
                operation = pending["operations"][0]
                change = dict(account_id=21, operation_id=operation["operation_id"])
                self.assertEqual(fetch(close, headers={**headers, "X-Ops-Operator":"viewer"}, data=change)[0], 403)
                self.assertEqual(fetch(close, headers=headers, data=change)[0], 409)
                for failure in (404, (404, {"reason":"SCOPED_ACCOUNT_NOT_FOUND"}), 503):
                    upstream.detail_status["accounts/21"] = failure
                    self.assertEqual(fetch(close, headers=headers, data=change)[0], 503)
                    self.assertEqual(json.loads(fetch(listing, headers=headers)[2]), pending)
                upstream.detail_status["accounts/21"] = (404, {"reason":"ACCOUNT_NOT_FOUND"})
                status, _, body = fetch(close, headers=headers, data=change)
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(fetch(listing, headers=headers)[2])["operations"], [])
                self.assertEqual(fetch(close, headers=headers, data=change)[0], 409)
                self.assertEqual(len(upstream.write_log), 1)
                if not unconfirmed:
                    self.check_close_deleted_tuning_record(base, upstream, headers, directory)
            with closing(sqlite3.connect(Path(directory)/"rotation.json.reset-cards.sqlite3")) as db:
                receipt, outstanding = db.execute("SELECT state,pending FROM schedule_operations").fetchone()
                self.assertEqual(outstanding, 0)
                if unconfirmed:
                    self.assertEqual(json.loads(receipt), {"account_deleted": True})
                event, = db.execute("SELECT record FROM tuning_reviews ORDER BY reviewed_at DESC LIMIT 1").fetchone()
                self.assertEqual(json.loads(event)["kind"], "missing_account")
                # v0.2.4 reads every tuning_journal row without recognizing either audit shape.
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='tuning_journal'").fetchone()
                if exists:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM tuning_journal").fetchone(), (0,))

    def check_close_deleted_tuning_record(self, base, upstream, headers, directory):
        with closing(sqlite3.connect(Path(directory)/"rotation.json.reset-cards.sqlite3")) as db, db:
            raw, = db.execute("SELECT state FROM account_tuning_state").fetchone()
            root = json.loads(raw)
            root.update(paused=True, pilot=dict(id=22, group=19, verified_at=time.time(), writer="a"*12),
                        event_policy={"22":dict(rest=dict(kind="503_exact_overload", groups=[19],
                                                         until=time.time()+1800))})
            db.execute("UPDATE account_tuning_state SET state=?", (json.dumps(root),))
        listing = base+"/api/management/pending-operations"
        row, = json.loads(fetch(listing, headers=headers)[2])["operations"]
        self.assertEqual(row["kind"], "tuning")
        self.assertEqual(row["group_id"], 19)
        close = base+"/api/management/close-missing-account"
        change = dict(account_id=22, operation_id=row["operation_id"], tuning_group=row["tuning_group"])
        self.assertEqual(fetch(close, headers=headers, data=change)[0], 409)
        upstream.detail_status["accounts/22"] = (404, {"reason":"ACCOUNT_NOT_FOUND"})
        self.assertEqual(fetch(close, headers=headers, data=change)[0], 200)
        self.assertEqual(json.loads(fetch(listing, headers=headers)[2])["operations"], [])
        self.assertEqual(len(upstream.write_log), 1)

    def test_timed_rest_recovers_after_restart_only_if_primary_state_matches(self):
        for externally_changed in (False, True):
            with self.subTest(externally_changed=externally_changed), running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
                upstream.site_priority_values = {}
                upstream.schedule_updated = datetime.now(timezone.utc).isoformat()
                groups = [4, 19]
                original = upstream.accounts
                upstream.accounts = lambda: [
                    dict(row, concurrency=6, group_ids=groups, updated_at=upstream.schedule_updated) for row in original()]
                config = dict(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                              scheduling_operators=IDENTITY["X-Ops-Operator"],
                              schedule_key="adm_sc_fixture_site_writer", manual_rest_enabled=True)
                with running_monitor(**config) as (base, _):
                    headers = account_write_headers(base)
                    url = base+"/api/accounts/21/manual-rest"
                    viewer = {**headers, "X-Ops-Operator": "viewer"}
                    self.assertEqual(fetch(url, headers=viewer, data={"action":"inspect"})[0], 403)
                    snapshot = json.loads(fetch(url, headers=headers, data={"action":"inspect"})[2])
                    change = {"action":"start", "ref":snapshot["ref"], "minutes":1, "reason":"synthetic maintenance"}
                    self.assertEqual(snapshot["groups"], groups)
                    self.assertEqual(fetch(url, headers=headers, data=change)[0], 409)
                    self.assertFalse(upstream.write_log)
                    groups = []
                    snapshot = json.loads(fetch(url, headers=headers, data={"action":"inspect"})[2])
                    change["ref"] = snapshot["ref"]
                    status, _, body = fetch(url, headers=headers, data=change)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(json.loads(body)["outcome"], "resting")
                    self.assertFalse(upstream.schedulable[21])
                    self.assertEqual(fetch(base+"/api/accounts/21/schedulable", headers=headers, data={
                        "expected":False, "schedulable":True, "operation_id":"a"*32})[0], 409)
                database = Path(directory)/"rotation.json.reset-cards.sqlite3"
                with closing(sqlite3.connect(database)) as db, db:
                    state, = db.execute("SELECT state FROM account_tuning_state").fetchone()
                    state = json.loads(state)
                    state["manual_rests"]["21"]["until"] = time.time()-1
                    db.execute("UPDATE account_tuning_state SET state=?", (json.dumps(state),))
                if externally_changed:
                    upstream.schedule_updated = datetime.now(timezone.utc).isoformat()
                with running_monitor(**config) as (base, _):
                    headers = account_write_headers(base)
                    url = base+"/api/accounts/21/manual-rest"
                    # Service readiness and the manual-rest worker start independently.
                    # Allow one polling interval plus startup jitter for the persisted rest to settle.
                    deadline = time.monotonic() + 8
                    while True:
                        status, _, body = fetch(url, headers=headers, data={"action":"inspect"})
                        if status == 409 and json.loads(body).get("error") == "账号操作正在核验，请稍后重新读取主站":
                            # The recovery worker can hold the same operation lock.
                            self.assertLess(time.monotonic(), deadline, body)
                        else:
                            self.assertEqual(status, 200, body)
                            snapshot = json.loads(body)
                            rest = snapshot["rest"]
                            if (rest is None or rest["phase"] == "review"
                                    or time.monotonic() >= deadline):
                                break
                        time.sleep(.1)
                    if externally_changed:
                        self.assertFalse(upstream.schedulable[21])
                        self.assertEqual(snapshot["rest"]["phase"], "review")
                        self.assertEqual(fetch(url, headers=headers, data={"action":"close", "ref":snapshot["ref"]})[0], 200)
                    else:
                        self.assertTrue(upstream.schedulable[21])
                        self.assertIsNone(snapshot["rest"])
                self.assertEqual([body for _, body in upstream.write_log],
                                 [{"schedulable":False}] if externally_changed else
                                 [{"schedulable":False}, {"schedulable":True}])

    def test_site_priority_outside_tuning_and_receipt_after_restart(self):
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            upstream.site_priority_values = {21: 0, 22: 1}
            original = upstream.accounts
            upstream.accounts = lambda: [
                dict(row, priority=upstream.site_priority_values[row["id"]], concurrency=6,
                     group_ids=[] if row["id"] == 22 else [4, 19]) for row in original()]
            config = dict(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                          scheduling_operators=IDENTITY["X-Ops-Operator"],
                          schedule_key="adm_sc_fixture_site_writer", manual_priority=True)
            with running_monitor(**config) as (base, _):
                headers = account_write_headers(base)
                viewer = {**headers, "X-Ops-Operator": "viewer"}
                self.assertFalse(json.loads(fetch(base+"/api/accounts", headers=viewer)[2])["manual_priority_enabled"])
                self.assertTrue(json.loads(fetch(base+"/api/accounts", headers=headers)[2])["manual_priority_enabled"])
                url = base+"/api/accounts/22/site-priority"
                self.assertEqual(fetch(url, headers=viewer, data={"action":"inspect"})[0], 403)
                snapshot = json.loads(fetch(url, headers=headers, data={"action":"inspect"})[2])
                self.assertEqual(snapshot["groups"], [])
                change = {"action":"change", "ref":snapshot["ref"], "priority":0}
                upstream.site_priority_values[22] = 2
                self.assertEqual(fetch(url, headers=headers, data=change)[0], 409)
                self.assertFalse(upstream.write_log)
                snapshot = json.loads(fetch(url, headers=headers, data={"action":"inspect"})[2])
                change["ref"] = snapshot["ref"]
                upstream.schedule_denied = True
                code, _, body = fetch(url, headers=headers, data=change)
                self.assertEqual(code, 403)
                self.assertIn("accounts.schedule", body)
                self.assertNotIn(PRIVATE_FIELD, body)
                upstream.schedule_denied = False
                upstream.fail_readback = True
                code, _, body = fetch(url, headers=headers, data=change)
                self.assertEqual(code, 502)
                signal = json.loads(body)["operation_id"]
                self.assertEqual(upstream.site_priority_values[22], 0)
                self.assertEqual(fetch(url, headers=headers, data=change)[0], 409)
                multi = base+"/api/accounts/21/site-priority"
                snapshot = json.loads(fetch(multi, headers=headers, data={"action":"inspect"})[2])
                self.assertEqual(snapshot["groups"], [4, 19])
                self.assertEqual(fetch(multi, headers=headers, data={
                    "action":"change", "ref":snapshot["ref"], "priority":1})[0], 409)
            with running_monitor(**config) as (base, _):
                headers = account_write_headers(base)
                url = base+"/api/accounts/22/site-priority"
                pending = json.loads(fetch(url, headers=headers, data={"action":"inspect"})[2])
                self.assertEqual(pending["operation_id"], signal)
                status, _, body = fetch(url, headers=headers, data={"action":"verify", "operation_id":signal})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["outcome"], "confirmed")
                self.assertEqual(upstream.write_log, [("/api/v1/admin/accounts/22", {"priority":0})])

    def test_tps_schedule_uses_account_permissions_and_live_verification(self):
        with running_monitor(overload=False, scheduling=True,
                             scheduling_operators=IDENTITY["X-Ops-Operator"]) as (base, upstream):
            headers = account_write_headers(base)
            viewer = {**headers, "X-Ops-Operator": "viewer"}
            for path, script in (("/", "quality.js"), ("/accounts", "accounts.js")):
                page = fetch(base + path, headers=IDENTITY)[2]
                self.assertLess(page.index('src="/schedule.js"'), page.index('src="/'+script+'"'))
            url = base + "/api/quality?view=recent-tps"
            action = base + "/api/accounts/21/schedulable"
            operation = dict(expected=True, schedulable=False, operation_id="a"*32)

            def view(identity=headers):
                for _ in range(25):
                    status, _, raw = fetch(url, headers=identity)
                    if status == 200:
                        break
                    time.sleep(.1)
                self.assertEqual(status, 200, raw[:100])
                for hidden in (PRIVATE_FIELD, "operation_id", operation["operation_id"], "b"*32, "credentials", "schedule_revision"):
                    self.assertNotIn(hidden, raw)
                data = json.loads(raw)
                self.assertGreater(data["directory_updated_at"], 0)
                return data, {r["id"]:r for r in data["rows"]}

            readonly, rows = view(viewer)
            self.assertFalse(readonly["scheduling_enabled"])
            self.assertTrue(readonly["scheduling_readonly_reason"])
            self.assertTrue(rows["21"]["schedulable"])
            self.assertEqual(rows["21"]["priority"], 0)
            self.assertFalse(rows["22"]["schedulable"])
            self.assertEqual(rows["22"]["priority"], 1)
            self.assertEqual(fetch(action, headers=viewer, data=operation)[0], 403)
            self.assertEqual(fetch(action, headers=IDENTITY, data=operation)[0], 403)
            self.assertTrue(view()[0]["scheduling_enabled"])
            self.assertFalse(upstream.write_log)
            self.assertEqual(fetch(action, headers=headers, data=operation)[0], 200)
            self.assertFalse(view()[1]["21"]["schedulable"])
            self.assertEqual(fetch(action, headers=headers, data=operation)[0], 409)
            self.assertEqual(len(upstream.write_log), 1)
            upstream.drop_write = True
            reverse = dict(expected=False, schedulable=True, operation_id="b"*32)
            self.assertEqual(fetch(action, headers=headers, data=reverse)[0], 502)
            self.assertIsNone(view()[1]["21"]["schedulable"])
            upstream.detail_status["accounts/21"] = 403
            self.assertNotIn("21", view()[1])
            upstream.detail_status.clear()
            upstream.schedulable[21] = True
            self.assertTrue(json.loads(fetch(action, headers=headers)[2])["schedulable"])
            self.assertTrue(view()[1]["21"]["schedulable"])
            self.assertEqual(upstream.write_log, [("/api/v1/admin/accounts/21/schedulable", {"schedulable": x})
                                                  for x in (False, True)])

    def test_tuned_schedule_pause_checks_models_with_membership_reader(self):
        with running_upstream() as upstream:
            upstream.allow_tuning_reads = True
            original = upstream.accounts
            models = {21: "m", 22: "other"}
            upstream.accounts = lambda: [dict(row, group_ids=[19], priority=1, concurrency=6, expires_at=None,
                credentials={"model_mapping":{models[row["id"]]:"m"}}) for row in original()]
            with running_monitor(upstream=upstream, overload=False, scheduling=True, tuning_accounts="21",
                                 scheduling_operators=IDENTITY["X-Ops-Operator"],
                                 schedule_key="adm_sc_schedule_only") as (base, _):
                headers = account_write_headers(base)
                url = base + "/api/accounts/21/schedulable"
                pause = dict(expected=True, schedulable=False, operation_id="a"*32)
                upstream.schedulable[22] = True
                self.assertEqual(fetch(url, headers=headers, data=pause)[0], 409)
                models[22] = "m"
                upstream.schedulable[22] = False
                self.assertEqual(fetch(url, headers=headers, data=pause)[0], 409)
                self.assertFalse(upstream.write_log)
                upstream.schedulable[22] = True
                code, _, raw = fetch(url, headers=headers, data=pause)
                self.assertEqual(code, 200, raw)
                self.assertTrue(json.loads(raw)["tuning_hold"])
                self.assertTrue(json.loads(raw)["tuning_schedule_hold"])
                self.assertNotIn("credentials", raw)
                enable = dict(expected=False, schedulable=True, operation_id="b"*32)
                upstream.fail_readback = True
                code, _, raw = fetch(url, headers=headers, data=enable)
                self.assertEqual(code, 502, raw)
                self.assertTrue(json.loads(raw)["tuning_hold"])
                upstream.fail_readback = False
                code, _, raw = fetch(url, headers=headers)
                self.assertEqual(code, 200, raw)
                self.assertTrue(json.loads(raw)["tuning_resumed"])
                self.assertFalse(json.loads(raw)["tuning_hold"])
                accounts = json.loads(fetch(base+"/api/accounts", headers=headers)[2])["accounts"]
                self.assertFalse(next(a for a in accounts if a["id"] == 21)["tuning"]["hold"])
                self.assertEqual(upstream.write_log, [("/api/v1/admin/accounts/21/schedulable",
                                                       {"schedulable":flag}) for flag in (False, True)])

    def test_control_link_is_navigation_only_on_read_only_replica(self):
        with running_monitor(overload=False, control_url="https://ops.example.org/",
                             scheduling=True, scheduling_operators=IDENTITY["X-Ops-Operator"]) as (base, upstream):
            headers = account_write_headers(base)
            view = json.loads(fetch(base+"/api/status",headers=headers)[2])["tuning"]
            self.assertFalse(view["enabled"] or view["master_on"] or view["can_control"])
            self.assertEqual(view["control_url"], "https://ops.example.org/#tuning")
            for action in ("control","rules","all/start","all/preview"):
                self.assertEqual(fetch(base+"/api/tuning/"+action,headers=headers,
                                       data={"running": True, "version": 0})[0],403)
            self.assertFalse(upstream.write_log)

    def test_all_group_activation_switches_and_restart_use_no_probe_writes(self):
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            upstream.allow_tuning_reads = True
            original = upstream.accounts
            upstream.accounts = lambda: [dict(row, group_ids=[19], priority=1, concurrency=6,
                schedulable=True, expires_at=None, credentials={"model_mapping":{"m":"m"}}) for row in original()]
            for ids in ("all", ",".join(map(str,range(1,50)))):
                with self.subTest(account_config=ids), tempfile.TemporaryDirectory(dir=directory) as volume:
                    config = dict(upstream=upstream, state_dir=volume, overload=False, scheduling=True,
                                  scheduling_operators=IDENTITY["X-Ops-Operator"], tuning_accounts=ids)
                    with running_monitor(**config) as (base, _):
                        operator = account_write_headers(base)
                        url = base + "/api/tuning/"
                        status = json.loads(fetch(base+"/api/status",headers=operator)[2])["tuning"]
                        self.assertFalse(status["master_on"])
                        if ids != "all":
                            self.assertEqual(status["registered"],49)
                            continue
                        self.assertTrue(status["all_group"])
                        preview = dict(version=0, group_id=19, key_ref=status["key_ref"])
                        rules = dict(ttft=True, breaker=True, tps=True)
                        start = dict(preview, members=[21,22], rules=rules, auto_enroll=True)
                        viewer = {**operator, "X-Ops-Operator":"viewer"}
                        for path, body in (("all/preview",preview),("all/start",start),("rules",start)):
                            for denied in (IDENTITY,viewer):
                                self.assertEqual(fetch(url+path, headers=denied, data=body)[0],403)
                        def post(path, body, code=200):
                            result = fetch(url+path,headers=operator,data=body)
                            self.assertEqual(result[0],code,result[2])
                            return json.loads(result[2])
                        self.assertEqual(post("all/preview", preview), dict(eligible=[21,22],excluded=[]))
                        self.assertTrue(status["can_follow"])
                        post("all/start",dict(preview,members=[21,22],rules=rules),400)
                        post("all/start",dict(start,auto_enroll=1),400)
                        post("all/start",dict(start,members=[21]),409)
                        post("all/start",dict(start,rules=dict(ttft=1,breaker=True)),400)
                        post("all/start",dict(start,rules=dict(rules,tps=1)),400)
                        post("all/start",dict(start,rules=dict(rules,seconds=1)),400)
                        post("all/start",dict(start,group_id=20),409)
                        post("all/start",dict(start,account_id=21),400)
                        upstream.detail_status["accounts/22"] = 503
                        failed = post("all/start",start,503)
                        self.assertIn("#22", failed["error"])
                        self.assertIn("HTTP 503", failed["error"])
                        self.assertNotIn(PRIVATE_FIELD, failed["error"])
                        upstream.detail_status.clear()
                        started = post("all/start", start)
                        self.assertTrue(started["master_on"])
                        self.assertTrue(started["active"] and started["auto_enroll"])
                        self.assertEqual(started["rules"],rules)
                        post("all/start",start,409)
                        change = dict(preview,members=[21,22],version=1,rules=dict(ttft=False,breaker=True))
                        post("rules",change,409)  # Old clients cannot silently disable TPS.
                        change["rules"]["tps"] = False
                        post("rules",dict(change,members=[21]),409)
                        self.assertEqual(post("rules", change)["rules"], change["rules"])
                        post("rules",change,409)
                        paused = post("control",dict(version=2,running=False))
                        self.assertFalse(paused["running"] or paused["master_on"])
                        self.assertEqual(paused["rules"],change["rules"])
                        post("control",dict(version=3,running=True,members=[21]),409)
                        post("control",dict(version=2,running=True,members=[21,22]),409)
                        resumed = post("control",dict(version=3,running=True,members=[21,22]))
                        self.assertTrue(resumed["active"] and resumed["master_on"])
                        self.assertEqual(resumed["rules"],change["rules"])
                        rows = json.loads(fetch(url+"logs",headers=viewer)[2])["rows"]
                        self.assertTrue(all("actor" not in r and "members" not in r for r in rows))
                    with running_monitor(**config) as (base, _):
                        status = json.loads(fetch(base+"/api/status",headers=IDENTITY)[2])["tuning"]
                        self.assertTrue(status["active"])
                        self.assertTrue(status["master_on"])
                        self.assertEqual(status["members"],[21,22])
                        self.assertEqual(status["rules"],change["rules"])
                        self.assertEqual(status["version"],4)
                        self.assertTrue(status["auto_enroll"])
                    # The real background worker must discover changes even across restarts.
                    previous_accounts = upstream.accounts
                    for online in (False,True):
                        upstream.accounts = lambda: [dict(r,schedulable=online or r["id"]==21)
                                                     for r in previous_accounts()]
                        with running_monitor(**config) as (base, _):
                            deadline = time.monotonic()+5
                            expected = [21,22] if online else [21]
                            while True:
                                status = json.loads(fetch(base+"/api/status",headers=IDENTITY)[2])["tuning"]
                                if status["members"] == expected or time.monotonic() >= deadline:
                                    break
                                time.sleep(.05)
                            self.assertEqual(status["members"],expected)
                            self.assertEqual(status["rules"],change["rules"])
                            self.assertEqual(status["version"],6 if online else 5)
                            rows=json.loads(fetch(base+"/api/tuning/logs",headers=viewer)[2])["rows"]
                            self.assertEqual(rows[0]["action"],"sync")
                            self.assertFalse(set(rows[0]) & {"actor","added","removed","members"})
                    upstream.accounts = previous_accounts
            self.assertFalse(upstream.write_log)

    def test_removed_trial_can_be_closed_by_an_authorized_operator_without_writing_upstream(self):
        from account_monitor import ResetCardActions
        from account_tuning import Tuning

        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            ledger = ResetCardActions(Path(directory) / "rotation.json.reset-cards.sqlite3",
                                      f"http://127.0.0.1:{upstream.server_port}")
            tuner = Tuning(ledger)
            state = tuner.read()
            # Existing receipts without operation IDs must also remain recoverable.
            state["trial"] = {"id": 99, "phase": "unknown", "before": {"concurrency": 4, "priority": 2},
                              "after": {"concurrency": 2, "priority": 2}}
            tuner.save(state)
            with running_monitor(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                                 scheduling_operators=IDENTITY["X-Ops-Operator"], tuning_accounts="21") as (base, _):
                operator = account_write_headers(base)
                viewer = {**operator, "X-Ops-Operator": "viewer"}
                listing = base + "/api/accounts"
                close = base + "/api/tuning/close-review"
                page = json.loads(fetch(listing, headers=operator)[2])
                self.assertNotIn(99, [row["id"] for row in page["accounts"]])
                self.assertIsNone(json.loads(fetch(listing, headers=viewer)[2])["tuning_review"])
                ticket = page["tuning_review"]
                body = {"account_id": 99, "operation_id": ticket["operation_id"]}
                self.assertEqual(fetch(close, headers=viewer, data=body)[0], 403)
                self.assertEqual(fetch(close, headers=operator, data=body)[0], 200)
                self.assertEqual(fetch(close, headers=operator, data=body)[0], 409)
                self.assertIsNone(json.loads(fetch(listing, headers=operator)[2])["tuning_review"])
            self.assertIn(99, tuner.read()["holds"])
            self.assertFalse(upstream.write_log)

    def test_legacy_deployments_require_both_a_write_switch_and_named_operators(self):
        actor = IDENTITY["X-Ops-Operator"]
        for config in ({}, {"scheduling_operators": actor, "reset_card_operators": actor},
                       {"scheduling": True, "reset_cards": True},
                       {"scheduling": False, "scheduling_operators": actor}):
            with self.subTest(config=config), running_monitor(overload=False, **config) as (base, upstream):
                headers = account_write_headers(base)
                view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
                self.assertFalse(view["scheduling_enabled"])
                self.assertFalse(view["reset_cards_enabled"])
                schedule = {"expected": True, "schedulable": False}
                self.assertEqual(fetch(base + "/api/accounts/21/schedulable", headers=headers, data=schedule)[0], 403)
                cards = base + "/api/accounts/21/reset-cards"
                self.assertEqual(fetch(cards + "?prepare=1", headers=headers)[0], 403)
                self.assertEqual(fetch(cards + "/use", headers=headers, data={"use_token": "a" * 43})[0], 403)
                self.assertEqual(fetch(cards, headers=headers)[0], 200)
                self.assertFalse(upstream.write_log)

    def test_container_flags_without_scope_or_operators_stay_read_only(self):
        with running_monitor(scheduling=True, reset_cards=True, enable_tuning=True,
                             overload=False, key="adm_sc_reader") as (base, upstream):
            headers = account_write_headers(base)
            self.assertEqual(fetch(base + "/health")[0], 200)
            tuning = json.loads(fetch(base + "/api/status", headers=headers)[2])["tuning"]
            self.assertTrue(tuning["enabled"])
            self.assertFalse(tuning["can_control"])
            self.assertIn("未配置试点", tuning["waiting"])
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
            self.assertFalse(view["scheduling_enabled"])
            self.assertFalse(view["reset_cards_enabled"])
            self.assertEqual(fetch(base + "/api/tuning/control", headers=headers,
                                   data={"running": True, "version": 0})[0], 403)
            self.assertFalse(upstream.write_log)

    def test_proxy_identity_controls_each_action_on_the_server(self):
        with running_monitor(overload=False, key="adm_sc_reader", scheduling=True, reset_cards=True,
                             scheduling_operators="team-schedule", reset_card_operators=" team-card, @local ") as (base, upstream):
            headers = account_write_headers(base)
            cards = base + "/api/accounts/21/reset-cards"
            schedule = {"expected": True, "schedulable": False}
            for name in ("team-view", "team-schedule", "team-card", "@local", "TEAM-CARD"):
                with self.subTest(operator=name):
                    auth = {**headers, "X-Ops-Operator": name}
                    account_view = json.loads(fetch(base + "/api/accounts", headers=auth)[2])
                    self.assertEqual(account_view["scheduling_enabled"], name == "team-schedule")
                    self.assertEqual(account_view["scheduling_readonly_reason"], "" if name == "team-schedule"
                                     else "当前登录身份未获调度授权")
                    self.assertEqual(account_view["reset_cards_enabled"], name == "team-card")
                    self.assertEqual(account_view["current_operator"], name)
                    self.assertEqual(account_view["reset_cards_readonly_reason"],
                                     "" if name == "team-card" else "当前登录身份未获用卡授权")
                    self.assertEqual(fetch(cards, headers=auth)[0], 200)
                    if name != "team-card":
                        self.assertEqual(fetch(cards + "?prepare=1", headers=auth)[0], 403)
                        self.assertEqual(fetch(cards + "/use", headers=auth, data={"use_token": "a" * 43})[0], 403)
                        self.assertEqual(fetch(cards + "/use", headers=auth,
                                               data={"acknowledge_operation_id": "a" * 32})[0], 403)
                    if name != "team-schedule":
                        self.assertEqual(fetch(base + "/api/accounts/21/schedulable", headers=auth, data=schedule)[0], 403)
            self.assertFalse(upstream.write_log)

    def test_local_only_permission_requires_explicit_local_operator(self):
        with running_monitor(overload=False, scheduling=True, reset_cards=True, proxy_secret="", key="adm_sc_synthetic",
                             scheduling_operators=IDENTITY["X-Ops-Operator"], reset_card_operators="@local") as (base, upstream):
            auth = account_write_headers(base)
            view = json.loads(fetch(base + "/api/accounts", headers=auth)[2])
            self.assertFalse(view["scheduling_enabled"])  # Direct clients cannot choose a named proxy identity.
            self.assertTrue(view["reset_cards_enabled"])
            self.assertEqual(fetch(base + "/api/accounts/21/schedulable", headers=auth,
                                   data={"schedulable": False, "expected": True})[0], 403)
            upstream.reset_card_count = 1
            prepared = fetch(base + "/api/accounts/21/reset-cards?prepare=1", headers=auth)
            self.assertEqual(prepared[0], 200, prepared[2])
            self.assertIn("use_token", json.loads(prepared[2]))
            self.assertFalse(upstream.write_log)

    def test_loopback_schedule_permission_cannot_stand_in_for_a_named_tuning_operator(self):
        with running_monitor(overload=False, scheduling=True, proxy_secret="", tuning_accounts="21",
                             scheduling_operators="@local,fixture-operator", expected_health=503) as (base, upstream):
            headers = account_write_headers(base)
            self.assertIn("授权操作员", json.loads(fetch(base+"/health")[2])["error"])
            tuning = json.loads(fetch(base+"/api/status", headers=headers)[2])["tuning"]
            self.assertFalse(tuning["can_control"])
            self.assertNotIn("key_ref", tuning)
            self.assertTrue(json.loads(fetch(base+"/api/accounts", headers=headers)[2])["scheduling_enabled"])
            for path in ("tuning/control", "tuning/all/preview", "tuning/all/start", "tuning/rules",
                         "tuning/close-review", "accounts/21/tuning/resume", "tuning/return"):
                self.assertEqual(fetch(base+"/api/"+path, headers=headers, data={})[0], 403, path)
            self.assertFalse(upstream.write_log)

    def test_global_scheduler_legacy_form_preserves_pause_and_audit_without_account_writes(self):
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            config = dict(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                          scheduling_operators=IDENTITY["X-Ops-Operator"], tuning_accounts="21")
            with running_monitor(**config) as (base, _):
                operator = account_write_headers(base)
                viewer = {**operator, "X-Ops-Operator":"viewer"}
                status = json.loads(fetch(base + "/api/status", headers=operator)[2])["tuning"]
                self.assertTrue(status["running"])
                self.assertFalse(status["active"])
                url = base + "/api/tuning/control"
                for version, enabled in enumerate([False, True, False]):
                    body = {"running":enabled, "version":version}
                    self.assertEqual(fetch(url,headers=viewer,data=body)[0],403)
                    response = fetch(url,headers=operator,data=body)
                    self.assertEqual(response[0],200)
                    reply = json.loads(response[2])
                    self.assertEqual(reply["running"],enabled)
                    self.assertFalse(reply["active"])
                    self.assertFalse(reply["master_on"])
                    self.assertEqual(reply["version"],version+1)
                    self.assertEqual(fetch(url,headers=operator,data=body)[0],409)
                rows = json.loads(fetch(base+"/api/tuning/logs",headers=operator)[2])["rows"]
                self.assertEqual([r["kind"] for r in rows],["pause","start","pause"])
            with running_monitor(**config) as (base,_):
                status = json.loads(fetch(base + "/api/status", headers=IDENTITY)[2])["tuning"]
                self.assertFalse(status["running"])
                self.assertFalse(status["active"])
                self.assertEqual(status["version"],3)
            self.assertFalse(upstream.write_log)

    def test_tuning_button_requires_operator_csrf_and_current_version_and_survives_restart(self):
        from account_monitor import ResetCardActions
        from account_tuning import Tuning

        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            ledger = ResetCardActions(Path(directory) / "rotation.json.reset-cards.sqlite3",
                                      f"http://127.0.0.1:{upstream.server_port}")
            tuner = Tuning(ledger)
            tuner.set_running(False, 0, "initial")
            config = dict(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                          scheduling_operators=IDENTITY["X-Ops-Operator"], tuning_accounts="21")
            with running_monitor(**config) as (base, _):
                operator = account_write_headers(base)
                viewer = {**operator, "X-Ops-Operator": "viewer"}
                logs = base + "/api/tuning/logs"
                switch = base + "/api/tuning/control"
                status = base + "/api/status"
                self.assertEqual(fetch(logs)[0], 403)
                self.assertEqual(fetch(logs + "?page=-2", headers=operator)[0], 400)
                _, headers, raw = fetch(status, headers=operator)
                self.assertTrue(json.loads(raw)["tuning"]["can_control"])
                view = fetch(status, headers={**viewer, "If-None-Match": headers["ETag"]})
                self.assertFalse(json.loads(view[2])["tuning"]["can_control"])
                start = {"version": 1, "running": True, "account_id":21}
                probe = base + "/api/tuning/verify"
                verify = {"version":1, "account_id":21, "group_id":19}
                self.assertNotIn("key_ref", json.loads(view[2])["tuning"])
                self.assertEqual(fetch(probe, headers=viewer, data=verify)[0], 403)
                scope = base + "/api/tuning/rollout"
                for denied in (IDENTITY,viewer):
                    self.assertEqual(fetch(scope, headers=denied, data={**verify,"members":[21]})[0],403)
                self.assertEqual(fetch(scope, headers=operator, data={**verify,"members":None})[0],400)
                self.assertEqual(fetch(scope, headers=operator, data={**verify,"members":[21]})[0],409)
                self.assertEqual(fetch(base + "/api/tuning/preview",headers=operator,data=verify)[0],409)
                self.assertEqual(fetch(probe, headers=operator, data={**verify, "concurrency":3})[0], 400)
                self.assertEqual(fetch(probe, headers=operator, data={**verify, "account_id":22})[0], 409)
                self.assertEqual(fetch(switch, headers=operator, data=start)[0], 409)
                import hashlib
                import account_policy
                state = tuner.read()
                writer = hashlib.sha256(("a"*24).encode()).hexdigest()[:12]
                node = account_policy.fresh(time.time())
                node["rest"] = dict(kind="tps", groups=[19], until=time.time()+3600)
                state.update(pilot=dict(id=21,group=19,verified_at=time.time(),writer=writer,checking=False),
                             event_policy={"21":node})
                tuner.save(state)
                for denied in (IDENTITY, viewer, {**operator, "Origin": "https://example.invalid"}):
                    self.assertEqual(fetch(switch, headers=denied, data=start)[0], 403)
                for bad in ({"running": 1, "version": 1}, {"running": True, "version": True}, {**start, "actor":"x"}):
                    self.assertEqual(fetch(switch, headers=operator, data=bad)[0], 400)
                self.assertEqual(fetch(switch, headers=operator, data={"running":True,"version":1})[0],409)
                self.assertEqual(fetch(switch, headers=operator, data=start)[0], 200)
                self.assertEqual(fetch(switch, headers=operator, data=start)[0], 409)
                self.assertEqual(fetch(switch, headers=operator, data={"running":False, "version":2, "account_id":21})[0], 200)
                self.assertEqual(fetch(switch, headers=operator, data=start)[0], 409)
                self.assertNotIn("actor", fetch(logs, headers=viewer)[2])
                entries = json.loads(fetch(logs, headers=operator)[2])["rows"]
                self.assertEqual([row["kind"] for row in entries], ["pause", "start", "pause"])
                self.assertEqual(entries[0]["actor"], IDENTITY["X-Ops-Operator"])
            with running_monitor(**config) as (base, _):
                control = json.loads(fetch(base + "/api/status", headers=IDENTITY)[2])["tuning"]
                self.assertFalse(control["running"])
                self.assertEqual(control["version"], 3)
            self.assertFalse(upstream.write_log)

    def test_tps_priority_requires_operator_scope_and_csrf_then_confirms_by_readback(self):
        import hashlib
        import account_policy
        from account_monitor import ResetCardActions
        from account_tuning import Tuning
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            upstream.allow_tuning_reads = True
            upstream.rest_groups = [19]
            upstream.manual_level = 4
            original = upstream.accounts
            upstream.accounts = lambda: [dict(row, group_ids=[19], priority=upstream.manual_level,
                                               concurrency=6) for row in original()]
            tuner = Tuning(ResetCardActions(Path(directory) / "rotation.json.reset-cards.sqlite3",
                                           f"http://127.0.0.1:{upstream.server_port}"))
            now = time.time()
            state = tuner.read()
            state.update(paused=True, control_version=3, event_policy={"21":account_policy.fresh(now)},
                         pilot=dict(id=21, members=[21], group=19, confirmed_at=now,
                                    writer=hashlib.sha256(("a"*24).encode()).hexdigest()[:12]))
            tuner.save(state)
            with running_monitor(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                                 scheduling_operators=IDENTITY["X-Ops-Operator"], tuning_accounts="21") as (base, _):
                operator = account_write_headers(base)
                viewer = {**operator, "X-Ops-Operator":"viewer"}
                tps = base + "/api/quality?view=recent-tps"
                url = base + "/api/accounts/21/priority"
                self.assertNotIn("priority_ref", fetch(tps, headers=viewer)[2])
                rows = {r["id"]:r for r in json.loads(fetch(tps, headers=operator)[2])["rows"]}
                self.assertNotIn("priority_ref", rows["22"])
                body = dict(expected=4, priority=1, priority_ref=rows["21"]["priority_ref"])
                for denied in (IDENTITY, viewer, {**operator, "Origin":"https://example.invalid"}):
                    self.assertEqual(fetch(url, headers=denied, data=body)[0], 403)
                for bad in (dict(body, concurrency=1), dict(body, expected=True), dict(body, priority=0)):
                    self.assertEqual(fetch(url, headers=operator, data=bad)[0], 400)
                self.assertEqual(fetch(url.replace("/21/", "/22/"), headers=operator, data=body)[0], 409)
                self.assertFalse(upstream.write_log)
                status, _, raw = fetch(url, headers=operator, data=body)
                self.assertEqual(status, 200, raw)
                self.assertEqual(json.loads(raw)["priority"], 1)
                self.assertEqual(fetch(url, headers=operator, data=body)[0], 409)
                rows = {r["id"]:r for r in json.loads(fetch(tps, headers=operator)[2])["rows"]}
                self.assertEqual(rows["21"]["priority"], 1)
                self.assertEqual(upstream.write_log, [("/api/v1/admin/accounts/21", {"priority":1})])
                self.assertTrue(tuner.read()["paused"])

    def test_return_only_for_authorized_current_confirmed_rest(self):
        import hashlib
        import account_policy
        from account_monitor import ResetCardActions
        from account_tuning import Tuning
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            upstream.allow_tuning_reads = True
            upstream.rest_groups = []
            original = upstream.accounts
            upstream.accounts = lambda: [dict(row, group_ids=upstream.rest_groups, priority=1,
                                               schedulable=True, concurrency=6) for row in original()]
            tuner = Tuning(ResetCardActions(Path(directory) / "rotation.json.reset-cards.sqlite3",
                                           f"http://127.0.0.1:{upstream.server_port}"))
            now = time.time()
            node = account_policy.fresh(now)
            node["rest"] = dict(kind=account_policy.BREAKER_HIT, groups=[19], at=now, started_at=now, until=now+72*3600)
            state = tuner.read()
            state.update(paused=True, control_version=3, accounts={"21":{}}, event_policy={"21":node},
                         pilot=dict(id=21, members=[21], group=19, confirmed_at=now,
                                    writer=hashlib.sha256(("a"*24).encode()).hexdigest()[:12]))
            tuner.save(state)
            with running_monitor(upstream=upstream, state_dir=directory, overload=False, scheduling=True,
                                 scheduling_operators=IDENTITY["X-Ops-Operator"], tuning_accounts="21") as (base, _):
                operator = account_write_headers(base)
                viewer = {**operator, "X-Ops-Operator":"viewer"}
                logs = base + "/api/tuning/logs?kind=membership"
                url = base + "/api/tuning/return"
                self.assertNotIn("return_ref", fetch(logs, headers=viewer)[2])
                result = json.loads(fetch(logs, headers=operator)[2])
                self.assertEqual(result["total"],0)
                self.assertTrue(result["paused"])
                row, = result["rests"]
                self.assertEqual(row["until"],node["rest"]["until"])
                body = dict(account_id=row["account_id"], return_ref=row["return_ref"])
                for denied in (IDENTITY, viewer, {**operator,"Origin":"https://example.invalid"}):
                    self.assertEqual(fetch(url, headers=denied, data=body)[0],403)
                self.assertEqual(fetch(url, headers=operator, data=dict(body,group_ids=[20]))[0],400)
                self.assertEqual(fetch(url, headers=operator, data=dict(body,account_id="22"))[0],409)
                self.assertFalse(upstream.write_log)
                status, _, raw = fetch(url, headers=operator, data=body)
                self.assertEqual(status,200,raw)
                self.assertTrue(json.loads(raw)["restored"])
                self.assertEqual(fetch(url, headers=operator, data=body)[0],409)
                after = json.loads(fetch(logs, headers=operator)[2])
                self.assertEqual(after["rests"],[])
                self.assertEqual(after["rows"][0]["actor"], IDENTITY["X-Ops-Operator"])
                self.assertNotIn("actor",fetch(logs, headers=viewer)[2])
                history = base + "/api/tuning/logs?kind=rest"
                result = json.loads(fetch(history, headers=operator)[2])
                self.assertEqual(result["rests"], [])
                self.assertEqual(result["total"], 1)
                restored, = result["rows"]
                self.assertEqual(restored["rest_started_at"], now)
                self.assertEqual(restored["scheduled_return"], now+72*3600)
                self.assertTrue(restored["manual"])
                self.assertGreaterEqual(restored["verified_at"], now)
                public = fetch(history, headers=viewer)[2]
                for private in ("actor", "return_ref", "original_group"):
                    self.assertNotIn(private, public)
                self.assertEqual(upstream.write_log,[("/api/v1/admin/accounts/21",{"group_ids":[19]})])

    def test_journal_hides_accounts_outside_the_current_successful_directory(self):
        from account_monitor import ResetCardActions
        from account_tuning import Tuning

        with running_upstream() as upstream, tempfile.TemporaryDirectory() as directory:
            ledger = ResetCardActions(Path(directory) / "rotation.json.reset-cards.sqlite3",
                                      f"http://127.0.0.1:{upstream.server_port}")
            tuner = Tuning(ledger)
            for account in ("99", "21"):
                tuner.save(tuner.read(), event=(account, {
                    "kind": "adjust", "at": 1, "account_id": account,
                    "previous": {"priority": 6, "concurrency": 6}, "target": {"priority": 2, "concurrency": 6},
                    "reviewer": PRIVATE_FIELD}))
            with running_monitor(upstream=upstream, state_dir=directory, overload=False) as (base, _):
                auth = account_write_headers(base)
                logs = base + "/api/tuning/logs"
                raw = fetch(logs, headers=auth)[2]
                self.assertNotIn(PRIVATE_FIELD, raw)
                recent, hidden = json.loads(raw)["rows"]
                self.assertEqual(recent["account_name"], "Fixture active")
                self.assertEqual(hidden, {"kind": "hidden", "at": 1})
                upstream.accounts_down = True
                refresh = json.loads(fetch(base + "/api/refresh", headers=auth, data={})[2])
                self.assertEqual(refresh["sources"]["accounts"]["state"], "error")
                self.assertEqual(json.loads(fetch(logs, headers=auth)[2])["rows"], [hidden, hidden])

    def test_modes_and_cached_metrics(self):
        with running_monitor(scheduling=False, overload=None) as (base, upstream):
            for path in ("/", "/accounts", "/api/status", "/api/accounts", "/usage", "/usage.js",
                         "/api/usage", "/api/usage/catalog"):
                self.assertEqual(fetch(base + path)[0], 403, path)
            self.assertEqual(upstream.calls["ops/account-availability"], 0)
            for path in ("/", "/accounts", "/usage", "/usage/"):
                status, headers, html = fetch(base + path, headers=IDENTITY)
                self.assertEqual(status, 200)
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertIn("账号 Monitor", html)
                self.assertIn('href="/usage"', html)
                if path.startswith("/usage"):
                    self.assertIn('href="/usage" aria-current="page"', html)
                    self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
            status, _, ops = fetch(base + "/api/status", headers=IDENTITY)
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(ops)["connected"])
            stats = json.loads(ops)["account_stats"]
            self.assertEqual((stats["scheduling_on"], stats["total"]), (1, 2))
            self.assertEqual(stats["priorities"], [{"priority": 0, "count": 1}])
            self.assertFalse(json.loads(ops)["tuning"]["can_control"])
            for path in ("/api/usage", "/api/usage/catalog"):
                status, _, raw = fetch(base + path, headers=IDENTITY)
                self.assertEqual(status, 200, raw)
                self.assertNotIn(TEST_KEY, raw)
                self.assertNotIn(PRIVATE_FIELD, raw)
                if path == "/api/usage":
                    self.assertEqual(json.loads(raw)["summary"]["total_tokens"], 10)
                    self.assertIn("warning", json.loads(raw))
            self.assertEqual(fetch(base + "/api/usage?account_id=999", headers=IDENTITY)[0], 400)
            for path in ("/dispatch/", "/import/", "/api/reset-cards", "/api/use-reset-card"):
                self.assertEqual(fetch(base + path, headers=IDENTITY)[0], 404, path)
            self.assertEqual(fetch(base + "/api/accounts/refresh", headers=IDENTITY, data={})[0], 403)
            deadline = time.monotonic() + 15
            while True:
                status, headers, raw = fetch(base + "/api/accounts", headers=IDENTITY)
                self.assertEqual(status, 200, raw)
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertNotIn(PRIVATE_FIELD, raw)
                self.assertNotIn(TEST_KEY, raw)
                value = json.loads(raw)
                if not value.get("overload_503_pending"):
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.1)
            self.assertFalse(value["scheduling_enabled"])
            self.assertTrue(value["overload_503_enabled"])
            auth = account_write_headers(base)
            self.assertEqual(fetch(base + "/api/accounts/21/schedulable", headers=auth,
                                   data={"schedulable": False, "expected": True})[0], 403)
            rows = {row["id"]: row for row in value["accounts"]}
            self.assertEqual(rows[21]["status"], "正常")
            self.assertEqual(rows[21]["groups"], ["Fixture group"])
            self.assertEqual(rows[21]["groups_scope"], "visible")
            self.assertEqual(rows[21]["proxy_state"], "unknown")
            self.assertEqual(upstream.calls["proxies"], 0)
            self.assertEqual(rows[22]["status"], "调度停止")
            self.assertEqual(rows[21]["cache_hit_rate_today"], 80)
            self.assertEqual(rows[21]["overload_503_rate_today"], 25)
            self.assertEqual(rows[21]["overload_503_sample_today"], {"requests": 4, "overloaded": 1})
            self.assertIsNone(rows[22]["overload_503_rate_today"])
            self.assertIsNone(rows[22]["cache_hit_rate_today"])
            for _ in range(3):
                self.assertEqual(fetch(base + "/accounts", headers=IDENTITY)[0], 200)
                again = json.loads(fetch(base + "/api/accounts", headers=IDENTITY)[2])
                self.assertEqual(again["updated_at"], value["updated_at"])
            self.assertEqual(len(upstream.daily_windows), 2)
            for start, end in upstream.daily_windows:
                self.assertEqual(start, end.astimezone(timezone(timedelta(hours=8))).replace(
                    hour=0, minute=0, second=0, microsecond=0))
            self.assertEqual(upstream.calls["ops/account-availability"], 1)
            self.assertFalse(upstream.write_log)

    def test_feature_off_keeps_ops_and_skips_account_scan(self):
        with running_monitor(feature=False) as (base, upstream):
            self.assertEqual(fetch(base + "/api/status", headers=IDENTITY)[0], 200)
            page = fetch(base + "/usage", headers=IDENTITY)[2]
            self.assertIn('href="/accounts" hidden', page)
            for path in ("/accounts", "/api/accounts", "/api/accounts/21/reset-cards"):
                self.assertEqual(fetch(base + path, headers=IDENTITY)[0], 404)
            self.assertEqual(upstream.calls["ops/account-availability"], 0)
            self.assertFalse(upstream.write_log)

    def test_reset_card_lookup_uses_only_the_scoped_quota_read(self):
        with running_monitor(key="adm_sc_synthetic", overload=False) as (base, upstream):
            path = base + "/api/accounts/21/reset-cards"
            self.assertEqual(fetch(path)[0], 403)
            self.assertEqual(fetch(base + "/api/accounts/9223372036854775808/reset-cards", headers=IDENTITY)[0], 400)
            self.assertEqual(upstream.calls["openai/accounts/21/quota"], 0)
            status, _, body = fetch(path, headers=IDENTITY)
            self.assertEqual(status, 200, body)
            result = json.loads(body)
            self.assertEqual(set(result), {"source", "available_count", "sampled_at", "checked_at"})
            self.assertEqual(result["source"], "live")
            self.assertEqual(result["available_count"], 0)
            self.assertEqual(result["sampled_at"], "2025-01-01T00:00:00+00:00")
            self.assertNotIn(PRIVATE_FIELD, body)
            status, _, denied = fetch(base + "/api/accounts/22/reset-cards", headers=IDENTITY)
            self.assertEqual(status, 403)
            self.assertNotIn(PRIVATE_FIELD, denied)
            self.assertEqual(upstream.calls["openai/accounts/21/quota"], 1)
            self.assertEqual(upstream.calls["accounts/21"], 0)
            self.assertEqual(upstream.directory_scans, 0)
            self.assertFalse(upstream.write_log)

    def test_reset_card_lookup_with_full_key_reads_only_cached_account_details(self):
        with running_monitor(overload=False) as (base, upstream):
            for account_id, expected in ((21, 1), (22, None)):
                code, _, raw = fetch(base + f"/api/accounts/{account_id}/reset-cards", headers=IDENTITY)
                self.assertEqual(code, 200, raw)
                result = json.loads(raw)
                self.assertEqual(result["source"], "cached")
                self.assertEqual(result["available_count"], expected)
                self.assertIsNone(result["sampled_at"])
                self.assertNotIn(PRIVATE_FIELD, raw)
                self.assertEqual(upstream.calls[f"accounts/{account_id}"], 1)
                self.assertEqual(upstream.calls[f"openai/accounts/{account_id}/quota"], 0)
            self.assertEqual(upstream.directory_scans, 0)
            self.assertFalse(upstream.write_log)

    def test_cached_card_inventory_does_not_advertise_spending_access(self):
        with running_monitor(overload=False, reset_cards=True, reset_card_operators="fixture-operator") as (base, upstream):
            headers = account_write_headers(base)
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
            self.assertFalse(view["reset_cards_enabled"])
            self.assertTrue(view["reset_card_receipts_enabled"])
            self.assertIn("缓存", view["reset_cards_readonly_reason"])
            code, _, raw = fetch(base + "/api/accounts/21/reset-cards?prepare=1", headers=headers)
            self.assertEqual(code, 200)
            self.assertNotIn("use_token", raw)
            self.assertFalse(upstream.write_log)

    def test_reset_card_disabled_retains_lookup_and_rejects_consumption(self):
        with running_monitor(overload=False, reset_cards=False) as (base, upstream):
            path = base + "/api/accounts/21/reset-cards"
            headers = account_write_headers(base)
            status, _, raw = fetch(path, headers=IDENTITY)
            self.assertEqual(status, 200, raw)
            self.assertEqual(json.loads(raw)["available_count"], 1)
            self.assertNotIn("use_token", raw)
            prepared = fetch(path + "?prepare=1", headers=headers)
            self.assertNotIn("use_token", prepared[2])
            self.assertEqual(fetch(path + "/use", headers=headers, data={"use_token": "synthetic"})[0], 403)
            self.assertFalse(upstream.write_log)

    def test_invalid_card_writer_blocks_spending_but_preserves_card_lookup(self):
        with running_monitor(overload=False, reset_cards=True, reset_card_operators="fixture-operator",
                             key="adm_sc_synthetic", reset_key="invalid-fixture") as (base, upstream):
            headers = account_write_headers(base)
            view = json.loads(fetch(base + "/api/accounts", headers=headers)[2])
            self.assertIn("受限管理密钥", view["reset_cards_readonly_reason"])
            self.assertFalse(view["reset_cards_enabled"])
            self.assertTrue(view["reset_card_receipts_enabled"])
            self.assertNotIn("invalid-fixture", json.dumps(view))
            path = base + "/api/accounts/21/reset-cards"
            upstream.reset_card_count = 1
            self.assertEqual(json.loads(fetch(path, headers=headers)[2])["available_count"], 1)
            code, _, raw = fetch(path + "?prepare=1", headers=headers)
            self.assertEqual(code, 503)
            self.assertNotIn("use_token", raw)
            self.assertFalse(upstream.write_log)

    def test_authorized_reset_card_use_validates_operator_and_consumes_once(self):
        with running_monitor(overload=False, key="adm_sc_synthetic", reset_key="adm_sc_fixture_card_writer", reset_cards=True,
                             reset_card_operators="fixture-operator,second-operator") as (base, upstream):
            path = base + "/api/accounts/21/reset-cards"
            headers = account_write_headers(base)
            self.assertNotIn("use_token", fetch(path + "?prepare=1", headers=headers)[2])  # Live count is zero.
            upstream.reset_card_count = 1
            self.assertEqual(fetch(path + "?prepare=1", headers=IDENTITY)[0], 403)
            self.assertNotIn("use_token", fetch(path, headers=headers)[2])
            status, _, raw = fetch(path + "?prepare=1", headers=headers)
            self.assertEqual(status, 200, raw)
            ticket = {"use_token": json.loads(raw)["use_token"]}
            unauthorized = ({}, IDENTITY, {**headers, "Origin": "https://other.example.invalid"},
                            {**headers, "X-Ops-Proxy-Secret": "wrong-secret"})
            for invalid_headers in unauthorized:
                self.assertEqual(fetch(path + "/use", headers=invalid_headers, data=ticket)[0], 403)
            self.assertEqual(fetch(path + "/use", headers={**headers, "X-Ops-Operator": "second-operator"},
                                   data=ticket)[0], 409)
            self.assertEqual(fetch(base + "/api/accounts/22/reset-cards/use", headers=headers, data=ticket)[0], 409)
            self.assertFalse(upstream.write_log)
            # Two overlapping clicks using a single confirmation can produce only one upstream POST.
            with ThreadPoolExecutor(max_workers=2) as workers:
                requests = [workers.submit(fetch, path + "/use", headers=headers, data=ticket) for _ in range(2)]
                results = [request.result() for request in requests]
            self.assertEqual(sorted(row[0] for row in results), [200, 409])
            raw = next(row[2] for row in results if row[0] == 200)
            self.assertNotIn(PRIVATE_FIELD, raw)
            result = json.loads(raw)
            self.assertEqual(result["outcome"], "confirmed")
            self.assertEqual(result["available_count"], 0)
            self.assertEqual(upstream.write_log, [("/api/v1/admin/openai/accounts/21/reset-quota", {})])

            other_path = base + "/api/accounts/22/reset-cards"
            code, _, raw = fetch(other_path + "?prepare=1", headers=headers)
            self.assertEqual(code, 200, raw)
            other = json.loads(raw)
            self.assertEqual(other["source"], "unavailable")
            self.assertIsNone(other["available_count"])
            self.assertNotIn("use_token", other)
            self.assertEqual(len(upstream.write_log), 1)

    def test_delayed_card_post_requires_observing_receipt_before_another_spend(self):
        route = "/api/accounts/21/reset-cards"
        with running_upstream("adm_sc_synthetic") as upstream, tempfile.TemporaryDirectory() as storage:
            upstream.reset_card_count = 2
            config = dict(overload=False, reset_cards=True, reset_card_operators="fixture-operator,other",
                          upstream=upstream, state_dir=storage)
            with running_monitor(**config) as (base, _):
                headers = account_write_headers(base)
                other = {**headers, "X-Ops-Operator": "other", "X-Ops-Seen-Card-Operation": "none"}
                original = json.loads(fetch(base + route + "?prepare=1", headers=headers)[2])
                body = json.dumps({"use_token": original["use_token"]}).encode()
                # Start the real HTTP POST, keeping its body in transit while
                # the other tab checks the receipt and loads its account list.
                connection = HTTPConnection("127.0.0.1", urlsplit(base).port, timeout=10)
                try:
                    connection.putrequest("POST", route + "/use")
                    for name, value in headers.items():
                        connection.putheader(name, value)
                    connection.putheader("Content-Type", "application/json")
                    connection.putheader("Content-Length", str(len(body)))
                    connection.endheaders()
                    code, _, raw = fetch(base + route + "/operations/" + original["operation_id"], headers=other)
                    self.assertEqual((code, json.loads(raw)["receipt_status"]), (409, "awaiting_submission"))
                    self.assertEqual(json.loads(fetch(base + "/api/accounts", headers=other)[2])["reset_card_operations"], {})
                    self.assertEqual(upstream.write_log, [])
                    connection.send(body)
                    response = connection.getresponse()
                    self.assertEqual((response.status, json.load(response)["outcome"]), (200, "confirmed"))
                finally:
                    connection.close()
                stale = fetch(base + route + "?prepare=1", headers=other)
                self.assertEqual(stale[0], 409)
                self.assertNotIn("use_token", json.loads(stale[2]))
                self.assertEqual(json.loads(stale[2])["operation"]["id"], original["operation_id"])
                observed = {**other, "X-Ops-Seen-Card-Operation": original["operation_id"]}
                unused = json.loads(fetch(base + route + "?prepare=1", headers=observed)[2])
                self.assertIn("use_token", unused)
            with running_monitor(**config) as (base, _):
                other = {**account_write_headers(base), "X-Ops-Operator": "other"}
                stale = fetch(base + route + "?prepare=1", headers={**other, "X-Ops-Seen-Card-Operation": "none"})
                self.assertEqual((stale[0], json.loads(stale[2])["operation"]["outcome"]), (409, "confirmed"))
                old = fetch(base + route + "/use", headers=other, data={"use_token": unused["use_token"]})
                self.assertEqual(old[0], 409)
                self.assertEqual(fetch(base + route + "?prepare=1", headers={**other, "X-Ops-Seen-Card-Operation": "bad"})[0], 400)
                self.assertEqual(upstream.write_log, [("/api/v1/admin/openai/accounts/21/reset-quota", {})])

    def test_reset_card_partial_success_and_unknown_outcomes_are_not_replayed(self):
        with running_monitor(overload=False, reset_cards=True, key="adm_sc_synthetic",
                             reset_card_operators=IDENTITY["X-Ops-Operator"]) as (base, upstream):
            headers = account_write_headers(base)
            path = base + "/api/accounts/21/reset-cards"
            upstream.reset_card_count = 2
            cases = [
                ((200, {"code": "success", "warning_code": "reset_credit_cache_refresh_failed",
                        "cache_refreshed": False, "account_state_recovered": True}), "confirmed"),
                ((200, {"code": "no_credit"}), "rejected"),
                ((503, {"detail": PRIVATE_FIELD}), "unknown"),
                ((200, {"code": PRIVATE_FIELD}), "unknown"),
            ]
            for idx, (response, outcome) in enumerate(cases, start=1):
                with self.subTest(outcome=outcome):
                    upstream.reset_result = response
                    prepared = json.loads(fetch(path + "?prepare=1", headers=headers)[2])
                    ticket = {"use_token": prepared["use_token"]}
                    code, _, raw = fetch(path + "/use", headers=headers, data=ticket)
                    self.assertNotIn(PRIVATE_FIELD, raw)
                    result = json.loads(raw)
                    self.assertEqual(result["outcome"], outcome, raw)
                    if outcome == "confirmed":
                        self.assertEqual(code, 200)
                        self.assertTrue(result["warning"])
                    elif outcome == "unknown":
                        self.assertEqual(code, 502)
                    else:
                        self.assertGreaterEqual(code, 400)
                    self.assertEqual(fetch(path + "/use", headers=headers, data=ticket)[0], 409)
                    if outcome == "unknown":
                        operation = result["operation"]
                        self.assertEqual(operation["id"], prepared["operation_id"])
                        self.assertEqual(fetch(path + "?prepare=1", headers=headers)[0], 409)
                        self.assertEqual(fetch(path + "/use", headers=headers,
                                               data={"acknowledge_operation_id": operation["id"]})[0], 200)
                    self.assertEqual(len(upstream.write_log), idx)

    def test_management_counts_unresolved_card_after_account_leaves_directory(self):
        cards = "/api/accounts/21/reset-cards"
        actor = IDENTITY["X-Ops-Operator"]
        with running_upstream("adm_sc_synthetic") as upstream, tempfile.TemporaryDirectory() as state_dir:
            config = dict(upstream=upstream, state_dir=state_dir, overload=False, reset_cards=True,
                          reset_card_operators=actor, scheduling=True, scheduling_operators=actor+",other")
            upstream.reset_card_count = 2
            upstream.reset_result = 503, {"detail": PRIVATE_FIELD}
            with running_monitor(**config) as (base, _):
                first = account_write_headers(base)
                ticket = json.loads(fetch(base+cards+"?prepare=1", headers=first)[2])
                self.assertEqual(fetch(base+cards+"/use", headers=first,
                                       data={"use_token":ticket["use_token"]})[0], 502)
            original = upstream.accounts
            upstream.accounts = lambda: [r for r in original() if r["id"] != 21]
            upstream.detail_status["accounts/21"] = 404
            with running_monitor(**config) as (base, _):
                overview = base + "/api/management/overview"
                status, _, raw = fetch(overview, headers=IDENTITY)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["accounts"], 1)
                self.assertEqual(json.loads(raw)["pending_cards"], 1)
                self.assertNotIn(ticket["operation_id"], raw)
                other = {**IDENTITY, "X-Ops-Operator":"other"}
                self.assertIsNone(json.loads(fetch(overview, headers=other)[2])["pending_cards"])
                self.assertEqual(fetch(base+cards+"/use", headers=account_write_headers(base),
                    data={"acknowledge_operation_id":ticket["operation_id"]})[0],404)
                self.assertEqual(json.loads(fetch(overview, headers=IDENTITY)[2])["pending_cards"], 1)
                self.assertEqual(len(upstream.write_log),1)

    def test_reset_receipt_survives_restart_and_operators_share_the_account_hold(self):
        cards = "/api/accounts/21/reset-cards"
        with running_upstream("adm_sc_synthetic") as upstream, tempfile.TemporaryDirectory() as state_dir:
            config = dict(upstream=upstream, state_dir=state_dir, overload=False, reset_cards=True,
                          reset_card_operators="fixture-operator,another-writer")
            upstream.reset_card_count = 2
            upstream.reset_result = 503, {"detail": PRIVATE_FIELD}
            with running_monitor(**config) as (base, _):
                first = account_write_headers(base)
                second = {**first, "X-Ops-Operator": "another-writer"}
                ticket = json.loads(fetch(base + cards + "?prepare=1", headers=first)[2])
                old_ticket = json.loads(fetch(base + cards + "?prepare=1", headers=second)[2])
                operation_id = ticket["operation_id"]
                # The client discards the POST body. Its operation ID was known before submission.
                self.assertEqual(fetch(base + cards + "/use", headers=first,
                                       data={"use_token": ticket["use_token"]})[0], 502)
                self.assertEqual(fetch(base + cards + "/use", headers=second,
                                       data={"use_token": old_ticket["use_token"]})[0], 409)
            with running_monitor(**config) as (base, _):
                writer = {**account_write_headers(base), "X-Ops-Operator": "another-writer"}
                reader = {**writer, "X-Ops-Operator": "viewer"}
                path = base + cards
                ack = {"acknowledge_operation_id": operation_id}
                lookup = path + "/operations/" + operation_id
                receipt = json.loads(fetch(lookup, headers=writer)[2])["operation"]
                self.assertEqual((receipt["id"], receipt["outcome"]), (operation_id, "unknown"))
                snapshot = json.loads(fetch(base + "/api/accounts", headers=writer)[2])
                self.assertEqual(snapshot["reset_card_operations"]["21"], receipt)
                self.assertNotIn(operation_id, fetch(base + "/api/accounts", headers=reader)[2])
                self.assertEqual(fetch(lookup, headers=reader)[0], 403)
                self.assertEqual(fetch(path + "/use", headers=reader, data=ack)[0], 403)
                self.assertEqual(fetch(base + "/api/accounts/22/reset-cards/operations/" + operation_id,
                                       headers=writer)[0], 404)
                self.assertEqual(fetch(path + "?prepare=1", headers=writer)[0], 409)
                self.assertEqual(fetch(path, headers=writer)[0], 200)
                self.assertEqual(fetch(path + "/use", headers=writer,
                                       data={"acknowledge_operation_id": "0" * 32})[0], 409)
                self.assertEqual(fetch(path + "/use", headers=writer, data=ack)[0], 200)
                self.assertEqual(len(upstream.write_log), 1)
                upstream.reset_result = 200, {"code": "success", "cache_refreshed": False}
                fresh = json.loads(fetch(path + "?prepare=1", headers=writer)[2])
                self.assertEqual(fetch(path + "/use", headers=writer, data={"use_token": fresh["use_token"]})[0], 200)
                self.assertEqual(fetch(path + "/use", headers=writer, data=ack)[0], 409)
            with running_monitor(**config) as (base, _):
                receipt_url = base + cards + "/operations/" + fresh["operation_id"]
                status, _, raw = fetch(receipt_url, headers=account_write_headers(base))
                self.assertEqual(status, 200, raw)
                saved = json.loads(raw)["operation"]
                self.assertEqual(saved["outcome"], "confirmed")
                self.assertTrue(saved["warning"])
                self.assertEqual(len(upstream.write_log), 2)

    def test_overload_off_keeps_daily_cache_without_collecting_overload(self):
        with running_monitor(overload=False) as (base, upstream):
            status, _, raw = fetch(base + "/api/accounts", headers=IDENTITY)
            self.assertEqual(status, 200, raw)
            snap = json.loads(raw)
            row = next(r for r in snap["accounts"] if r["id"] == 21)
            self.assertEqual(row["cache_hit_rate_today"], 80)
            self.assertIsNone(row["overload_503_rate_today"])
            self.assertFalse(snap["overload_503_enabled"])
            self.assertFalse(snap["overload_503_pending"])
            self.assertEqual(upstream.daily_windows, [])
            self.assertEqual(upstream.calls["ops/upstream-errors/99"], 0)

    def test_group_names_denied_uses_visible_ids(self):
        with running_monitor(overload=False) as (base, upstream):
            upstream.groups_denied = True
            status, _, raw = fetch(base + "/api/accounts", headers=IDENTITY)
            self.assertEqual(status, 200, raw)
            snap = json.loads(raw)
            self.assertEqual(snap["accounts"][0]["groups"], ["#4"])
            self.assertEqual(snap["accounts"][0]["groups_scope"], "visible")
            self.assertIn("HTTP 403", snap["warning"])

    def test_opt_in_schedule_and_upstream_readback(self):
        with running_monitor(scheduling=True, scheduling_operators=IDENTITY["X-Ops-Operator"]) as (base, upstream):
            headers = account_write_headers(base)
            path = "/api/accounts/21/schedulable"
            stop = {"schedulable": False, "expected": True}
            self.assertEqual(fetch(base + path, headers=IDENTITY, data=stop)[0], 403)
            result = fetch(base + path, headers=headers, data=stop)
            self.assertEqual(result[0], 200, result[2])
            self.assertIs(json.loads(result[2])["schedulable"], False)
            self.assertEqual(fetch(base + path, headers=headers, data=stop)[0], 409)
            self.assertEqual(upstream.write_log, [("/api/v1/admin/accounts/21/schedulable", {"schedulable": False})])
            self.assertGreaterEqual(upstream.calls["accounts/21"], 3)
            upstream.drop_write = True
            result = fetch(base + path, headers=headers, data={"schedulable": True, "expected": False})
            self.assertEqual(result[0], 502, result[2])
            self.assertFalse(upstream.schedulable[21])
            self.assertNotIn(PRIVATE_FIELD, result[2])

            pending = json.loads(result[2])
            self.assertEqual(pending["outcome"], "pending")
            self.assertIsNone(pending["schedulable"])
            self.assertFalse(pending["observed_schedulable"])
            self.assertEqual(fetch(base + path, headers=headers, data={"schedulable": True, "expected": False})[0], 409)
            self.assertEqual(fetch(base + path, headers=headers, data={"acknowledge_operation_id": "f"*32})[0], 409)
            code, _, raw = fetch(base + path, headers=headers, data={"acknowledge_operation_id": pending["operation_id"]})
            self.assertEqual(code, 200, raw)
            self.assertFalse(json.loads(raw)["schedulable"])
            self.assertEqual(len(upstream.write_log), 2)

            upstream.drop_write = False
            fetch(base + "/api/accounts", headers=IDENTITY)
            upstream.fail_readback = True
            result = fetch(base + path, headers=headers, data={"schedulable": True, "expected": False})
            self.assertEqual(result[0], 502, result[2])
            self.assertTrue(upstream.schedulable[21])
            cached = json.loads(fetch(base + "/api/accounts", headers=IDENTITY)[2])
            account = next(row for row in cached["accounts"] if row["id"] == 21)
            self.assertIsNone(account["schedulable"])
            self.assertNotEqual(account["status"], "正常")
            self.assertEqual(len(upstream.write_log), 3)

    def test_action_receipts_use_current_detail_permissions_even_with_a_warm_visible_directory(self):
        actor = IDENTITY["X-Ops-Operator"]
        with running_monitor(overload=False, scheduling=True, key="adm_sc_synthetic", scheduling_operators=actor,
                             reset_cards=True, reset_card_operators=actor) as (base, upstream):
            upstream.reset_card_count = 2
            headers = account_write_headers(base)
            listing = base + "/api/accounts"
            schedule = base + "/api/accounts/21/schedulable"
            cards = base + "/api/accounts/21/reset-cards"
            self.assertEqual(fetch(listing, headers=headers)[0], 200)
            writes = {"expected": True, "schedulable": False, "operation_id": "a"*32}
            upstream.drop_write = True
            self.assertEqual(fetch(schedule, headers=headers, data=writes)[0], 502)
            token = json.loads(fetch(cards + "?prepare=1", headers=headers)[2])
            card = json.loads(fetch(cards + "/use", headers=headers, data={"use_token":token["use_token"]})[2])["operation"]
            before = upstream.calls["accounts/22"]
            allowed = fetch(listing, headers=headers)[2]
            self.assertIn(card["id"], allowed)
            self.assertIn(writes["operation_id"], allowed)
            self.assertEqual(json.loads(fetch(cards+"/operations/latest", headers=headers)[2])["operation"], card)
            upstream.detail_status["accounts/21"] = 503
            temporary = json.loads(fetch(listing, headers=headers)[2])
            row = next(row for row in temporary["accounts"] if row["id"] == 21)
            self.assertTrue(temporary["private_access_partial"])
            self.assertEqual(temporary["schedule_review_accounts"], [21])
            self.assertEqual(temporary["reset_card_operations"], {})
            self.assertNotIn("schedule_operation_id", row)
            self.assertIs(row["schedulable"], True)  # Original directory, without a local intent overlay.
            for status in (403, 404):
                upstream.detail_status["accounts/21"] = status
                raw = fetch(listing, headers=headers)[2]
                self.assertEqual([row["id"] for row in json.loads(raw)["accounts"]], [22])
                self.assertNotIn(card["id"], raw)
                self.assertNotIn(writes["operation_id"], raw)
                self.assertEqual(fetch(cards+"/operations/latest", headers=headers)[0], 404)
            self.assertEqual(upstream.calls["accounts/22"], before)
            self.assertEqual(len(upstream.write_log), 2)

    def test_pending_schedule_survives_restart_and_late_commit_without_replaying(self):
        with running_upstream() as upstream, tempfile.TemporaryDirectory() as storage:
            config = dict(overload=False, scheduling=True, scheduling_operators="fixture-operator,other",
                          upstream=upstream, state_dir=storage)
            path = "/api/accounts/21/schedulable"
            op = "b" * 32
            upstream.drop_write = True
            upstream.schedule_response_status = 503
            with running_monitor(**config) as (base, _):
                headers = account_write_headers(base)
                code, _, raw = fetch(base + path, headers=headers, data={
                    "schedulable": False, "expected": True, "operation_id": op})
                self.assertEqual(code, 502, raw)
                self.assertEqual(json.loads(raw)["operation_id"], op)
            with running_monitor(**config) as (base, _):
                headers = {**account_write_headers(base), "X-Ops-Operator": "other"}
                def row(viewer):
                    result = json.loads(fetch(base + "/api/accounts", headers=viewer)[2])
                    return next(item for item in result["accounts"] if item["id"] == 21)
                self.assertIsNone(row(headers)["schedulable"])
                self.assertEqual(row(headers)["schedule_operation_id"], op)
                pending_revision = row(headers)["schedule_revision"]
                viewer = {**headers, "X-Ops-Operator": "reader"}
                self.assertNotIn("schedule_operation_id", row(viewer))
                self.assertEqual(fetch(base + path, headers=viewer)[0], 403)
                self.assertEqual(fetch(base + path, headers={k:v for k,v in headers.items() if k != "X-Ops-Token"})[0], 403)
                self.assertEqual(fetch(base + path, headers={**headers, "Origin": "https://other.invalid"})[0], 403)
                upstream.fail_next_detail = True
                code, _, raw = fetch(base + path, headers=headers)
                self.assertEqual((code, json.loads(raw)["outcome"]), (502, "unavailable"))
                self.assertNotIn(op, raw)
                premature = json.loads(fetch(base + path, headers=headers)[2])
                self.assertEqual(premature["outcome"], "pending")
                self.assertIs(premature["observed_schedulable"], True)
                late_ids = ["c" * 32, "d" * 32]
                self.assertEqual(json.loads(fetch(base + path + "?operation_id="+late_ids[0], headers=headers)[2])["outcome"], "pending")
                upstream.schedulable[21] = False
                confirmed = json.loads(fetch(base + path + "?operation_id="+late_ids[1], headers=headers)[2])
                self.assertEqual((confirmed["outcome"], confirmed["schedulable"]), ("verified", False))
                self.assertGreater(confirmed["schedule_revision"], pending_revision)
                self.assertFalse(row(headers)["schedulable"])
                # Even a delayed POST whose expectation now matches is cancelled.
                for operation_id in late_ids:
                    code, _, raw = fetch(base + path, headers=headers, data={
                        "schedulable": True, "expected": False, "operation_id": operation_id})
                    self.assertEqual((code, json.loads(raw)["outcome"]), (409, "rejected"))
                self.assertEqual(len(upstream.write_log), 1)

    def test_newer_detail_read_beats_old_receipt_and_cached_lists_across_clients(self):
        with running_monitor(overload=False, scheduling=True,
                             scheduling_operators="fixture-operator,other") as (base, upstream):
            first = account_write_headers(base)
            second = {**first, "X-Ops-Operator": "other"}
            def cached(headers):
                rows = json.loads(fetch(base + "/api/accounts", headers=headers)[2])["accounts"]
                return next(row["schedulable"] for row in rows if row["id"] == 21)
            self.assertTrue(cached(first))
            url = base + "/api/accounts/21/schedulable"
            self.assertEqual(fetch(url, headers=first, data={"expected": True, "schedulable": False})[0], 200)
            self.assertFalse(cached(second))
            upstream.schedulable[21] = True  # Changed directly in Sub2API.
            before = upstream.calls["accounts/21"]
            self.assertTrue(cached(second))
            self.assertEqual(upstream.calls["accounts/21"] - before, 1)
            status, _, raw = fetch(url, headers=second, data={"expected": False, "schedulable": True})
            self.assertEqual((status, json.loads(raw)["schedulable"]), (409, True))
            self.assertTrue(cached(first))
            upstream.schedulable[21] = False
            self.assertFalse(json.loads(fetch(url, headers=first)[2])["schedulable"])
            self.assertFalse(cached(second))
            self.assertEqual(len(upstream.write_log), 1)

    def test_schedule_lost_before_delivery_and_explicit_rejection_can_recover(self):
        with running_monitor(overload=False, scheduling=True, scheduling_operators="fixture-operator") as (base, upstream):
            headers = account_write_headers(base)
            url = base + "/api/accounts/21/schedulable"
            op = "a" * 32
            value = {"expected": True, "schedulable": False, "operation_id": op}
            upstream.fail_next_detail = True
            code, _, raw = fetch(url, headers=headers, data=value)
            self.assertEqual((code, json.loads(raw)["outcome"]), (502, "not_sent"))
            self.assertFalse(upstream.write_log)
            self.assertEqual(json.loads(fetch(url + "?operation_id="+op, headers=headers)[2])["outcome"], "verified")
            self.assertEqual(fetch(url, headers=headers, data=value)[0], 409)
            self.assertFalse(upstream.write_log)
            upstream.schedule_denied = True
            code, _, raw = fetch(url, headers=headers, data={**value, "operation_id": "c"*32})
            self.assertEqual((code, json.loads(raw)["outcome"]), (403, "rejected"))
            upstream.schedule_denied = False
            self.assertEqual(fetch(url, headers=headers, data={**value, "operation_id": "d"*32})[0], 200)
            self.assertEqual(len(upstream.write_log), 2)

    def test_model_totals_use_selected_timeline_even_on_incremental_status_reads(self):
        with running_upstream() as upstream:
            stamp = datetime.now(timezone.utc)
            upstream.model_logs = [
                dict(created_at=(stamp - timedelta(minutes=45, seconds=i)).isoformat(),
                     request_id=PRIVATE_FIELD+str(i), model="synthetic", platform="example",
                     channel_name="codex", kind="error" if i == 0 else "success",
                     stream=True, first_token_ms=300, duration_ms=800) for i in range(26)]
            with running_monitor(upstream=upstream, overload=False) as (base, _):
                end = int(stamp.timestamp() * 1000)
                url = f"{base}/api/status?logs=paged&start={end-1800000}&end={end}"
                self.assertEqual(fetch(url)[0], 403)
                code, headers, raw = fetch(url, headers=IDENTITY)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(raw)["model_stats"]["requests"], 0)
                wide = url + f"&model_start={end-3600000}&model_end={end}"
                code, _, raw = fetch(wide, headers={**IDENTITY, "If-None-Match": headers["ETag"]})
                self.assertEqual(code, 200)
                self.assertNotIn(PRIVATE_FIELD, raw)
                result = json.loads(raw)
                self.assertNotIn("request_logs", result)
                row, = result["model_stats"]["rows"]
                self.assertEqual((row["requests"], row["successes"], row["failures"]), (26, 25, 1))
                self.assertEqual((row["channel"], row["avg_first_ms"], row["avg_duration_ms"]), ("codex", 300, 800))
                self.assertFalse(upstream.write_log)

    def test_log_browser_last_page_caps_at_five_million_and_redacts(self):
        with running_monitor(overload=False) as (base, upstream):
            upstream.large_logs = True
            end = int(time.time() * 1000)
            url = f"{base}/api/request-logs?start={end-60000}&end={end}&page="
            status, _, raw = fetch(url+"250000", headers=IDENTITY)
            self.assertEqual(status, 200, raw)
            result = json.loads(raw)
            self.assertEqual((result["total"], result["truncated"]), (5_000_000, True))
            self.assertEqual(len(result["rows"]), 20)
            self.assertEqual(result["rows"][-1]["model"], "5000000")
            self.assertNotIn(PRIVATE_FIELD, raw)
            self.assertEqual(fetch(url+"250001", headers=IDENTITY)[0], 400)
            self.assertEqual(fetch(url+"1")[0], 403)

    def test_wide_log_selection_is_clipped_to_retention_and_reports_effective_bounds(self):
        with running_monitor(overload=False, retention=24) as (base, upstream):
            end = int(time.time() * 1000)
            url = f"{base}/api/request-logs?start={end-7*86400000}&end={end}&page=1"
            self.assertEqual(fetch(url, headers=IDENTITY)[0], 400)
            code, _, raw = fetch(url+"&coverage=retained&account_id=21&kind=success", headers=IDENTITY)
            self.assertEqual(code, 200, raw)
            window = json.loads(raw)["window"]
            self.assertTrue(window["limited"])
            self.assertEqual(window["end"], end)
            self.assertGreaterEqual(window["start"], end-86400000)
            self.assertEqual(upstream.log_filters, {"account_id":["21"], "kind":["success"]})
            self.assertEqual(fetch(url+"&coverage=retained&account_id=-1", headers=IDENTITY)[0], 400)
            older = f"{base}/api/request-logs?start={end-3*86400000}&end={end-2*86400000}&page=1&coverage=retained"
            code, _, raw = fetch(older, headers=IDENTITY)
            self.assertEqual(code, 200, raw)
            self.assertIsNone(json.loads(raw)["window"])

    def test_management_console_uses_the_verified_main_origin_and_named_identity(self):
        actor = IDENTITY["X-Ops-Operator"]
        with running_monitor(overload=False, scheduling=True, scheduling_operators=actor) as (base, upstream):
            status, _, raw = fetch(base+"/manage", headers=IDENTITY)
            self.assertEqual(status, 200, raw)
            self.assertIn(f'http://127.0.0.1:{upstream.server_port}/admin/accounts', raw)
            self.assertIn('/admin/orders', raw)
            self.assertIn('/admin/settings', raw)
            self.assertNotIn(TEST_KEY, raw)
            status, _, raw = fetch(base+"/api/management/overview", headers=IDENTITY)
            self.assertEqual(status, 200, raw)
            result = json.loads(raw)
            self.assertEqual(result["accounts"], 2)
            self.assertEqual(result["groups"], [{"id":"4","name":"Fixture group","total":2,
                                                 "healthy":1,"disabled":1}])
            self.assertEqual(result["pending_schedule"], 0)
            self.assertIsNone(result["pending_cards"])
            self.assertNotIn(PRIVATE_FIELD, raw)
            for headers in ({}, {**IDENTITY,"X-Ops-Operator":"observer"}):
                self.assertEqual(fetch(base+"/manage", headers=headers)[0], 403)
                self.assertEqual(fetch(base+"/api/management/overview", headers=headers)[0], 403)

    def test_authorized_schedule_switch_round_trip_from_account_page(self):
        with running_monitor(overload=False, scheduling=True, schedule_key="adm_sc_synthetic_writer",
                             scheduling_operators=IDENTITY["X-Ops-Operator"]) as (base, upstream):
            headers = account_write_headers(base)
            initial = json.loads(fetch(base + "/api/accounts", headers=IDENTITY)[2])
            self.assertTrue(initial["scheduling_enabled"])
            for desired, label in ((False, "调度停止"), (True, "正常")):
                code, _, raw = fetch(base + "/api/accounts/21/schedulable", headers=headers,
                                     data={"schedulable": desired, "expected": not desired})
                self.assertEqual(code, 200, raw)
                confirmed = json.loads(raw)
                self.assertIs(confirmed["schedulable"], desired)
                self.assertEqual(confirmed["status"], label)
                rows = json.loads(fetch(base + "/api/accounts", headers=IDENTITY)[2])["accounts"]
                by_id = {row["id"]: row for row in rows}
                self.assertIs(by_id[21]["schedulable"], desired)
                self.assertIs(by_id[22]["schedulable"], False)
            self.assertEqual(upstream.write_log, [
                ("/api/v1/admin/accounts/21/schedulable", {"schedulable": False}),
                ("/api/v1/admin/accounts/21/schedulable", {"schedulable": True}),
            ])
            upstream.schedule_denied = True
            status, _, body = fetch(base + "/api/accounts/21/schedulable", headers=headers,
                                    data={"schedulable": False, "expected": True})
            self.assertEqual(status, 403)
            self.assertIn("accounts.status", body)
            self.assertNotIn(PRIVATE_FIELD, body)
            self.assertTrue(upstream.schedulable[21])

    def test_cold_directory_failure_is_bounded(self):
        with running_monitor() as (base, upstream):
            upstream.accounts_down = True
            before = upstream.directory_scans
            for _ in range(3):
                status, _, payload = fetch(base + "/api/accounts", headers=IDENTITY)
                self.assertEqual(status, 503)
                self.assertNotIn(TEST_KEY, payload)
                self.assertNotIn(PRIVATE_FIELD, payload)
            self.assertEqual(upstream.directory_scans, before + 1)
            self.assertFalse(upstream.write_log)
