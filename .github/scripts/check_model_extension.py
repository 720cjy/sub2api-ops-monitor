"""Drive the isolated Go/PostgreSQL fixture with two synthetic overloads."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlsplit

target = sys.argv[1]
if urlsplit(target).hostname != "127.0.0.1":
    raise SystemExit("expected the local Go test server")
account = json.load(sys.stdin)
group, = account["group_ids"]
aid = account["id"]
model = "gpt-6.1-sol"
window = json.loads(account["extra"]["model_rate_limits"][model]["reason"])
trigger = window["triggered_at_unix"]

with tempfile.TemporaryDirectory() as td:
    os.environ.update(AUTO_ROTATION_STATE_FILE=str(Path(td) / "state.json"),
                      OPS_MODEL_COOLDOWN_GROUP_ID=str(group), OPS_MODEL_COOLDOWN_ENFORCE="true",
                      AUTO_ROTATION_ENABLED="false", SUB2API_BASE_URL=target, SUB2API_ADMIN_API_KEY="")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import app

    client = app.Client(target, "")
    app.check_model_policy_support(client)
    strategy = app.default_strategies()[0]
    strategy["keywords"] = ["server_is_overloaded"]
    observer = app.model_cooldown.Observer(group, 2, True)
    observer.started = trigger - 1000
    spares = [aid + 1, aid + 2]
    accounts = {i: {"id": i, "status": "active", "schedulable": True} for i in spares}
    accounts[aid] = account
    usage = [dict(id=i, account_id=i, group_id=group, model=model, ts=trigger-1) for i in spares]
    errors = [dict(id=i, group_id=group, model=model, ts=at, request_id=str(i))
              for i, at in enumerate((trigger-915, trigger), 1)]
    writes = []

    def detail(_):
        return {"upstream_errors": [{"account_id": aid, "upstream_status_code": 503,
                                     "message": "server_is_overloaded"}]}

    def extend(account_id, request):
        writes.append(request)
        return app.unwrap(client.post(f"/api/v1/admin/accounts/{account_id}/model-cooldown/extend", request))

    previous = window | {"triggered_at_unix": trigger-915, "until_unix": trigger-15}
    accounts[aid] = account | {"extra": {"model_rate_limits": {model: {"reason": previous}}}}
    observer.refresh(errors[:1], [], accounts, trigger-910, detail, extend, strategies=[strategy])
    assert not writes
    accounts[aid] = account
    for _ in range(2):
        observer.refresh(errors, usage, accounts, time.time(), detail, extend, strategies=[strategy])
        result = observer.decisions[0]
        assert result["applied"] and result["applied_until"] == trigger + 1800, result
    assert len(writes) == 1
