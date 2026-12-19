"""Offline review for Monitor v0.1.16 + round 1/2. Run with python3 -I -B recheck.py /trusted/worktree."""
import sys, os, tempfile
from pathlib import Path
from copy import deepcopy
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import Mock, patch

if len(sys.argv) != 2 or not (sys.flags.isolated and sys.dont_write_bytecode):
    raise SystemExit(__doc__)
root = Path(sys.argv[1]).resolve(strict=True)
if not all((root/f).is_file() for f in ("app.py", "test_account_tuning.py", "test_quality_review.py")):
    raise SystemExit("Expected a trusted Monitor worktree")
os.environ.clear()
def offline(event, _args):
    if event in {"socket.bind", "socket.connect", "socket.getaddrinfo", "subprocess.Popen"}:
        raise AssertionError("Offline tests only")
sys.addaudithook(offline)
results = []
def check(name, actual, expected):
    ok = actual == expected
    results.append(ok)
    print("PASS" if ok else "FAIL", name, "observed", actual, "expected", expected)

def account(n):
    return dict(id=n, platform="openai", type="oauth", group_ids=[19], schedulable=True,
                status="active", concurrency=4, priority=2,
                credentials={"model_mapping":{"model-a":"upstream-a"}})

with tempfile.TemporaryDirectory(prefix="monitor-review-") as tmp, ExitStack() as ctx:
    here = Path.cwd()
    ctx.callback(os.chdir, here)
    os.chdir(tmp)
    os.environ.update(HOME=tmp, SUB2API_BASE_URL="http://127.0.0.1:1",
                      AUTO_ROTATION_STATE_FILE=tmp+"/rotation.json", AUTO_ROTATION_ENABLED="0",
                      SUB2API_ROTATION_MODE="stock", ROTATION_PROBE_ENABLED="false")
    sys.path.insert(0,str(root))
    import app, account_tuning, quality
    from test_account_tuning import TuningTests, OVERLOADED, HEALTHY_GROUP
    from test_quality_review import ReviewIntegrationTests
    ctx.enter_context(patch.object(app,"schedule_journal",Mock(pending=Mock(return_value=None),
                                                               pending_pauses=Mock(return_value=set()))))

    def exercise(kind):
        case = TuningTests()
        case.setUp()
        try:
            target, spare = account(21), account(22)
            data = {21:target,22:spare}
            authority = deepcopy(data)
            if kind == "target_changed":
                authority[21].update(schedulable=False, concurrency=1, priority=5)
            if kind == "spare_wrong_parent":
                authority[22].update(account_groups=[dict(account_id=999, group_id=19)])
            if kind in ("limited", "control_expired"):
                date = "2099" if kind == "limited" else "2000"
                authority[22].update(extra={"model_rate_limits":{"upstream-a":{"rate_limit_reset_at":date+"-01-01T00:00:00Z"}}})
            if kind == "resting":
                item=dict(account_id="022", group_id="19", status="quarantined",restore_at=4070908800, errors=[])
                entries={"022:19":item}
                app.RotationStore.validate_state(dict(entries=entries))
            else:
                entries={}
            clock=[int(app.time.time())]
            if kind == "expires_during_check":
                data[22]["expires_at"]=clock[0]+1
                data[23]=account(23)
                authority=deepcopy(data)
            if kind == "overloaded_then_good":
                for n in range(22,30):
                    data[n]=dict(account(n),overload_until="2099-01-01T00:00:00Z")
                data[40]=account(40)
                authority=deepcopy(data)
            calls=[]
            def read(full,path,*args,**kw):
                if path.endswith("/accounts"):
                    calls.append("list")
                    items=deepcopy(list(data.values()))
                    if kind=="sparse_directory":
                        items[-1].pop("credentials")
                    return dict(code=0,data=dict(items=items,page=1,pages=1,total=len(items),page_size=100))
                n=int(path.split("/")[-1])
                if n!=21:
                    calls.append(("full" if full else "scoped")+str(n))
                if kind=="expires_during_check" and n==23:
                    clock[0]+=2
                code=403 if full and n==21 and kind=="target_business_error" else 0
                if n==21 and kind=="readback_denied" and writes:
                    code=403
                return dict(code=code,data=deepcopy((authority if full else data)[n]))
            writes=[]
            def write(path,payload):
                assert path.endswith("/21") and set(payload)<= {"concurrency","priority"}
                writes.append(dict(payload))
                target.update(payload)
                return dict(code=0)
            scoped, complete=Mock(), Mock()
            scoped.get.side_effect=lambda *a,**kw:read(False,*a,**kw)
            complete.get.side_effect=lambda *a,**kw:read(True,*a,**kw)
            scoped.put.side_effect=write
            case.backend=app.TuningBackend(scoped,{"19":HEALTHY_GROUP},membership_reader=complete)
            case.backend.now=lambda:case.clock
            with (patch.object(app.store.rotation,"entries",entries),
                  patch.object(app.time,"time",lambda:clock[0]),
                  patch.object(app,"MIN_GROUP_MODEL_CAPACITY",2 if kind=="expires_during_check" else 1)):
                try:
                    case.trial(OVERLOADED)
                except (app.APIError,app.CapacityDeferred):
                    if kind not in ("target_business_error","readback_denied"): raise
            for client in (scoped,complete):
                client.post.assert_not_called()
            complete.put.assert_not_called()
            print("  ",kind,"scan reads",len(calls),"last",calls[-1:] or "-", "synthetic changes",writes)
            if kind=="readback_denied":
                trial=case.tuner.read()["trial"]
                return (len(writes),trial and trial["phase"]=="observing")
            return len(writes)
        finally:
            case.doCleanups()
    for kind,n in [("healthy",1),("limited",0),("control_expired",1),("target_business_error",0),
                   ("target_changed",0),("spare_wrong_parent",0),("resting",0),
                   ("expires_during_check",0),("readback_denied",(1,False)),
                   ("overloaded_then_good",1),("sparse_directory",1)]:
        check("C."+kind,exercise(kind),n)

    def manual(kind):
        from contextlib import redirect_stdout
        from io import StringIO
        from account_monitor import ScheduleJournal
        t=TuningTests()
        t.setUp()
        try:
            row=account(21)
            spare=account(22)
            if kind=="limited":
                spare.update(extra={"model_rate_limits":{"upstream-a":{"rate_limit_reset_at":"2099-01-01T00:00:00Z"}}})
            paused=False
            checked=False
            def read(key,path,*args,**kw):
                nonlocal checked
                if path.endswith("/accounts"):
                    return dict(data=dict(items=[row,spare],page=1,pages=1,total=2))
                if path.endswith("/22"):
                    checked=True
                    return {"data":spare}
                data=dict(row,schedulable=not paused)
                code=0
                if key=="authority":
                    if kind=="target_changed": data["schedulable"]=False
                    if kind=="target_business_error": code=403
                if kind=="changed_groups" and checked:
                    data.update(group_ids=[19,20])
                return dict(code=code,data=data)
            clients={}
            for key in ("authority", "scoped", "main", "writer"):
                clients[key]=Mock()
                clients[key].get.side_effect=lambda *a,_k=key,**kw:read(_k,*a,**kw)
            def pause(path,payload):
                nonlocal paused
                assert payload=={"schedulable":False}
                paused=True
                return {"code":0}
            clients["writer"].post.side_effect=pause
            with patch.multiple(app, Client=lambda base,key:clients[key], API_KEY="main",
                                TUNING_ENABLED=True, TUNING_READY=True, TUNING_API_KEY="scoped",
                                TUNING_MEMBERSHIP_KEY="authority", SCHEDULING_API_KEY="writer",
                                TUNING_GROUPS={19}, TUNING_ACCOUNTS={21},
                                schedule_journal=ScheduleJournal(t.ledger), account_tuner=t.tuner), redirect_stdout(StringIO()):
                status,result=app.account_schedule(21,"fixture",expected=True,desired=False)
            for key,c in clients.items():
                c.put.assert_not_called()
                if key!="writer": c.post.assert_not_called()
            print("  ",kind,"manual status",status,"outcome",result["outcome"])
            return clients["writer"].post.call_count
        finally:
            t.doCleanups()
    for kind,n in [("healthy",1),("limited",0),("target_business_error",0),
                   ("target_changed",0),("changed_groups",0)]:
        check("C.manual."+kind,manual(kind),n)

    def snapshot(mode):
        t=ReviewIntegrationTests()
        t.setUp()
        try:
            s=t.store
            stamp=int(app.time.time())-300
            iso=lambda i:datetime.fromtimestamp(stamp+i,timezone.utc).isoformat()
            raw=dict(account_id=1,group_id=19,created_at=iso(0),api_key_id=7,request_id="r",
                     model="model-a",stream=True)
            bill=dict(id=1,output_tokens=32,duration_ms=1800,first_token_ms=500)
            logs,upstream,bills=[],[],[]
            if mode in ("unmapped","mapped"):
                for i in range(20):
                    common=dict(raw,request_id="r"+str(i),created_at=iso(i))
                    b=dict(common,**bill,requested_model="model-a")
                    b.update(id=i+1,model="internal" if mode=="mapped" else "model-a")
                    bills.append(b)
                    logs.append(dict(common,kind="success",model=b["model"]))
                    if i<4:
                        logs.append(dict(common,kind="error",error_id=i+1,status_code=502))
                        upstream.append(dict(common,id=i+1,status_code=502))
            elif mode=="user_id_only":
                raw.pop("api_key_id")
                for user in (3,4):
                    logs.append(dict(raw,user_id=user,kind="success"))
            else:
                keys={} if mode=="cross_account" else {mode:"first"}
                logs.append(dict(raw,kind="error",status_code=502,error_id=91,**keys))
                success=dict(raw,created_at=iso(50))
                if mode=="cross_account":
                    success["account_id"]=2
                else:
                    success[mode]="second"
                logs.append(dict(success,kind="success"))
                bills.append(dict(success,**bill))
            for sign in (1,-1):
                u,_,l=s._normalize(upstream[::sign],[],logs[::sign])
                for key,fresh in (("upstream_errors",u),("request_logs",l),
                                  ("usage_logs",[app.normalize_usage(b) for b in bills[::sign]])):
                    s.value[key]=s._merge_records(s.value[key],fresh,0)
            before=deepcopy(s.value["usage_logs"])
            obj=s.quality_snapshot(review=True)
            assert before==s.value["usage_logs"]
            c=obj["client_requests"]
            if mode in ("unmapped","mapped"):
                row=next(x for x in obj["review"]["rows"] if x["id"]=="1")
                return (c["requests"],c["failures"],row["daily"]["total"],row["daily"]["failed"],
                        sum(x["metrics"]["speed_samples"] for x in obj["rows"]),row["unstable"])
            if mode=="user_id_only":
                return (len(s.value["request_logs"]),c["requests"])
            return (c["successes"], c["failures"], sum(x["daily"]["total"] for x in obj["review"]["rows"]))
        finally:
            t.doCleanups()
    for kind in ("unmapped","mapped"):
        check("Q."+kind,snapshot(kind),(20,4,20,4,16,True))
    for kind in ("attempt_id","upstream_attempt_id","cross_account"):
        check("Q."+kind,snapshot(kind),(1,0,2))
    check("Q.user_id_only",snapshot("user_id_only"),(2,2))
print("TOTAL",len(results),"PASS",sum(results),"FAIL",results.count(False))
sys.exit(0 if all(results) else 1)
