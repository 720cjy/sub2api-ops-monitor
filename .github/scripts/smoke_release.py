"""Smoke check the packaged Monitor with synthetic data and loopback only."""
import copy
import json
import threading
import time
import urllib.error
import urllib.request

import app


class Accounts:
    def __init__(self):
        model_mapping = {"gpt-5.2": "gpt-5.2"}
        self.rows = {
            "10": {"id": 10, "platform": "openai", "type": "oauth", "status": "active",
                   "schedulable": True, "group_ids": [19, 20], "credentials": {"model_mapping": model_mapping}},
            "11": {"id": 11, "platform": "openai", "type": "oauth", "status": "active",
                   "schedulable": True, "group_ids": [19], "credentials": {"model_mapping": model_mapping}},
        }
        self.writes = []

    def get(self, path):
        return {"data": copy.deepcopy(self.rows[path.rsplit("/", 1)[-1]])}

    def put(self, path, body):
        account = path.rsplit("/", 1)[-1]
        self.writes.append((account, body["group_ids"].copy()))
        self.rows[account]["group_ids"] = body["group_ids"].copy()


def check_rotation():
    assert app.STOCK_ROTATION and not app.PROBE_ENABLED
    clock = time.time()
    fixture = Accounts()
    store = app.RotationStore()
    assert not store.enabled and not store.storage_error
    event = {"created_at": app.now(), "account_id": "10", "group_id": "19",
             "platform": "openai", "status_code": 503, "message": "overloaded"}
    store.observe_overloads([event], clock)
    assert store.recent_failures[json.dumps(["openai", "19", ""])]["10"]
    assert not store.entries and not fixture.writes
    current = {"concurrency": 6, "priority": 2}
    busy = {"success": 1440, "failed": 180, "overloaded": 180}
    assert app.account_tuning.proposal(busy, busy, current) == {"concurrency": 2, "priority": 2}

    fixture.rows["11"]["group_ids"] = []
    deadline = clock - 1
    legacy = {"enabled": True, "probe_enabled": False,
              "entries": {"11:19": {"account_id": 11, "group_id": 19, "status": "quarantined",
                                    "restore_at": deadline, "errors": []}},
              "events": [{"action": "removed", "account_id": "11", "group_id": "19",
                          "restore_at": deadline}]}
    app.AUTO_ROTATION_STATE_FILE.write_text(json.dumps(legacy), encoding="utf-8")
    recovered = app.RotationStore()
    assert not recovered.enabled and not recovered.storage_error
    recovered.recover(fixture, {}, clock)
    assert fixture.writes == [("11", [19])]
    print("PASS: parameter-only policy and timed restoration of a legacy record")


def check_http():
    legacy = {"id": "legacy", "name": "旧策略", "status_codes": [502, 503],
              "keywords": ["overloaded"], "cooldowns": [600]}
    app.AUTO_ROTATION_STATE_FILE.write_text(json.dumps(
        {"enabled": False, "probe_enabled": False, "entries": {}, "strategies": [legacy]}), encoding="utf-8")
    app.store = app.Store()
    sample_time = time.time()
    app.store.value["usage_logs"] = [
        {"id": i, "status": "success", "first_token_ms": 1000, "duration_ms": 5000,
         "output_tokens": 64, "account_id": "10", "model": "gpt-5.2", "stream": True, "ts": sample_time}
        for i in range(1, 21)
    ]
    with app.Server(("127.0.0.1", 0), app.Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            host = next(iter(app.ALLOWED_HOSTS))
            try:
                urllib.request.urlopen(urllib.request.Request(endpoint + "/api/status", headers={"Host": host}), timeout=3)
            except urllib.error.HTTPError as error:
                assert error.code == 403
                error.close()
            else:
                raise AssertionError("Expected missing operator identity to be rejected")
            headers = {"Host": host, "X-Ops-Proxy-Secret": app.AUDIT_PROXY_SECRET, "X-Ops-Operator": "local-test"}
            rotation = None
            for path in ("/", "/accounts", "/accounts.js", "/schedule.js", "/quality.js", "/usage", "/usage.js", "/monitor-shell.css", "/monitor-shell.js", "/api/status", "/api/quality"):
                with urllib.request.urlopen(urllib.request.Request(endpoint + path, headers=headers), timeout=3) as resp:
                    assert resp.status == 200
                    if path == "/api/status":
                        rotation = json.load(resp)["rotation"]
                    if path == "/api/quality":
                        assert '"tps_by_length": {"32": ' in json.dumps(json.load(resp))
            assert not rotation["enabled"]

            def post(path, payload):
                action_headers = {**headers, "X-Ops-Token": app.WRITE_TOKEN, "Content-Type": "application/json"}
                request = urllib.request.Request(endpoint + path, json.dumps(payload).encode(), action_headers)
                with urllib.request.urlopen(request, timeout=3) as response:
                    return json.load(response)["rotation"]

            for path, payload in (("/api/rotation/settings", {"strategies": [legacy]}),
                                  ("/api/rotation/toggle", {"enabled": True})):
                try:
                    post(path, payload)
                except urllib.error.HTTPError as error:
                    assert error.code == 410
                    error.close()
                else:
                    raise AssertionError("Expected retired operation to be rejected")
        finally:
            server.shutdown()
            thread.join(3)
    print("PASS: authentication, homepage, quality, retired controls rejected")


check_rotation()
check_http()
