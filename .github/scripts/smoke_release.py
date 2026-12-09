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
        self.rows = {
            "10": {"id": 10, "platform": "openai", "type": "oauth", "status": "active",
                   "schedulable": True, "group_ids": [19, 20], "credentials": {"model_mapping": {}}},
            "11": {"id": 11, "platform": "openai", "type": "oauth", "status": "active",
                   "auto_pause_on_expired": True, "expires_at": int(time.time()) + 86400,
                   "schedulable": True, "group_ids": [19]},
        }
        self.model_reads = []
        self.writes = []

    def get(self, path, *, deadline=None):
        if path.endswith("/models"):
            assert path in {"/api/v1/admin/accounts/10/models", "/api/v1/admin/accounts/11/models"}
            self.model_reads.append(path)
            return {"code": 0, "data": [{"id": "gpt-5.2"}, {"id": "gpt-5.6-sol"}]}
        return {"data": copy.deepcopy(self.rows[path.rsplit("/", 1)[-1]])}

    def put(self, path, body):
        account = path.rsplit("/", 1)[-1]
        self.writes.append((account, body["group_ids"].copy()))
        self.rows[account]["group_ids"] = body["group_ids"].copy()


def check_rotation():
    assert app.STOCK_ROTATION and not app.PROBE_ENABLED
    fixture = Accounts()
    store = app.RotationStore()
    assert not store.enabled and not store.storage_error
    assert store.set_enabled(True, "local-test")
    store.strategies = [{"id": "test", "name": "synthetic", "status_codes": [503],
                         "keywords": ["overloaded"], "platforms": ["openai"],
                         "group_ids": [19], "cooldowns": [60]}]
    clock = int(time.time()) + 1
    event = {"id": "fixture", "request_id": "fixture", "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock)),
             "account_id": "10", "group_id": "19", "platform": "openai",
             "model": "gpt-5.2", "status_code": 503, "message": "overloaded"}
    groups = [{"id": 19, "model_allowlist": {"enabled": True, "models": ["gpt-5.2", "gpt-5.6-sol"]}}]
    usage = [app.normalize_usage({"account_id": 11, "group_id": 19, "model": name, "created_at": event["created_at"]})
             for name in groups[0]["model_allowlist"]["models"]]
    store.run(fixture, [event], copy.deepcopy(fixture.rows), clock,
              group_models=app.stock_group_models(groups), successes=app.stock_successes(usage, clock))
    assert not fixture.model_reads
    assert fixture.writes == [("10", [20])]
    restarted = app.RotationStore()
    restarted.recover(fixture, {}, clock + 59)
    assert len(fixture.writes) == 1
    restarted.recover(fixture, {}, clock + 61)
    assert fixture.writes == [("10", [20]), ("10", [20, 19])]

    fixture.rows["11"]["group_ids"] = []
    deadline = clock - 1
    legacy = {"enabled": False, "probe_enabled": False,
              "entries": {"11:19": {"account_id": 11, "group_id": 19, "status": "quarantined",
                                    "restore_at": deadline, "errors": []}},
              "events": [{"action": "removed", "account_id": "11", "group_id": "19",
                          "restore_at": deadline}]}
    app.AUTO_ROTATION_STATE_FILE.write_text(json.dumps(legacy), encoding="utf-8")
    recovered = app.RotationStore()
    assert not recovered.enabled and not recovered.storage_error
    recovered.recover(fixture, {}, clock)
    assert fixture.writes[-1] == ("11", [19])
    print("PASS: stock removal, timed restoration and legacy handoff")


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
            for path in ("/", "/accounts", "/accounts.js", "/monitor-shell.css", "/monitor-shell.js", "/api/status", "/api/quality"):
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

            saved = post("/api/rotation/settings", {
                "settings_revision": rotation["settings_revision"], "probe_enabled": False,
                "cooldowns_hours": [0.5],
                "strategies": [dict(legacy, cooldowns_hours=[0.5])],
            })
            assert saved["strategies"][0]["cooldowns"] == [1800]
            assert saved["strategies"][0]["group_ids"] == []
            assert app.RotationStore().strategies == saved["strategies"]
            assert post("/api/rotation/toggle", {"enabled": True})["enabled"]
            assert not post("/api/rotation/toggle", {"enabled": False})["enabled"]
        finally:
            server.shutdown()
            thread.join(3)
    print("PASS: authentication, homepage, quality, legacy settings save and manual rotation toggle")


check_rotation()
check_http()
