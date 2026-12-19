"""Offline boundary regressions. Run python3 -I -B verify_boundaries.py /trusted/monitor."""
import os,sys,tempfile,json,time,io
from pathlib import Path
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from unittest.mock import patch,Mock
if not (sys.flags.isolated and sys.dont_write_bytecode and len(sys.argv)==2):
    raise SystemExit(__doc__)
root=Path(sys.argv[1]).resolve(strict=True)
assert all((root/f).is_file() for f in ("app.py","test_ops_monitor.py","test_quality_review.py"))
os.environ.clear()
def offline(event,args):
    if event in {"socket.bind","socket.connect","socket.getaddrinfo","subprocess.Popen"}:
        raise AssertionError("offline only")
sys.addaudithook(offline)
temporary=tempfile.TemporaryDirectory(prefix="monitor-third-audit-")
tmp=temporary.name
here=os.getcwd()
os.chdir(tmp)
os.environ.update(HOME=tmp, SUB2API_BASE_URL="http://127.0.0.1:1", AUTO_ROTATION_STATE_FILE=tmp+"/test.json",
                  SUB2API_ROTATION_MODE="stock", AUTO_ROTATION_ENABLED="false", ROTATION_PROBE_ENABLED="false")
sys.path.insert(0,str(root))
import app, account_tuning as at, account_monitor as am, quality, quality_sampler as qs, usage
from test_account_tuning import TuningTests, HEALTHY
from test_functional_regressions import account
from test_ops_monitor import FakeClient
from test_quality_review import ClosedWindowTests, RecommendationTests, SCOPE, END, NOW, stable, ReviewIntegrationTests
results=[]
def check(name, actual, expected):
    results.append(actual==expected)
    print("PASS" if results[-1] else "FAIL",name, "observed",actual, "expected",expected)
def entry(a,g,remaining):
    return dict(account_id=a,group_id=g,stock_removed=True,stock_remaining_groups=remaining,
                errors=[],restore_at=100,status="quarantined")
def pause(kind, *, directory_change=None, omit=None):
    t=TuningTests()
    t.setUp()
    try:
        now=[1800000000]
        row,spare,other=account(21), account(22), account(24)
        other["credentials"]={"model_mapping":{"model-b":"upstream-b"}}
        r=app.RotationStore()
        pilot=kind in ("timely","late","late_without_other")
        if pilot:
            spare["expires_at"]=now[0]+1
        history="022" if kind=="zero" else 23
        r.entries={str(history)+":19":entry(history,19,[])}
        app.RotationStore.validate_state(dict(entries=r.entries))
        readers={k:Mock() for k in ("main","limited","full","writer")}
        listed=[]
        def read(key,path,*args,**kw):
            if path.endswith("/accounts"):
                listed.append(key)
                if key=="main" and kind.startswith("late"):
                    now[0]+=2
                data=[row] if kind=="none" else [row,spare]
                if kind in ("late","timely"):
                    data.append(other)
                data=deepcopy(data)
                if key=="main" and directory_change:
                    data[1].update(directory_change)
                if key=="limited" and omit:
                    data[1].pop(omit,None)
                return dict(code=403 if kind=="denied" else 0,
                            data=dict(items=data,page=1,pages=1,total=len(data),page_size=100))
            return dict(code=0,data=deepcopy(spare if path.endswith("/22") else row))
        for k,c in readers.items():
            c.get.side_effect=lambda *a,_key=k,**kw: read(_key,*a,**kw)
        def post(path,payload):
            assert path.endswith("/21/schedulable") and payload=={"schedulable":False}
            row.update(payload)
            return {"code":0}
        readers["writer"].post.side_effect=post
        with (patch.multiple(app,Client=lambda base,key:readers[key],API_KEY="main",
                             TUNING_ENABLED=pilot,TUNING_READY=pilot,TUNING_API_KEY="limited",
                             TUNING_MEMBERSHIP_KEY="full", SCHEDULING_API_KEY="writer",
                             TUNING_GROUPS={19},TUNING_ACCOUNTS={21},
                             schedule_journal=am.ScheduleJournal(t.ledger),account_tuner=t.tuner),
              patch.object(app.store,"rotation",r),patch.object(app.time,"time",lambda:now[0]),
              redirect_stdout(io.StringIO())):
            code,res=app.account_schedule(21,"fixture",expected=True,desired=False)
        for k,c in readers.items():
            c.put.assert_not_called()
            if k!="writer": c.post.assert_not_called()
        print("  dir",listed,"status",code,res["outcome"])
        return readers["writer"].post.call_count
    finally:
        t.doCleanups()
for k,n in [("timely",1),("late_without_other",0),("late",0),("none",0),("denied",0),("zero",0)]:
    check("S1.pause."+k,pause(k),n)

for field in ("priority","type","concurrency","credentials","status"):
    check("S1.sparse."+field,pause("timely",omit=field),1)
for change in ({"schedulable":False},{"group_ids":[20]},{"credentials":{"model_mapping":{"model-b":"other"}}}):
    check("S1.changed."+next(iter(change)),pause("timely",directory_change=change),0)

def restore(kind):
    with patch.object(app,"AUTO_ROTATION_STATE_FILE",Path(tmp)/(kind+".json")):
        group="19" if kind=="string" else 19
        file=dict(entries={"1:19":entry(1,group,[20]),"2:19":entry(2,19,[20])})
        app.RotationStore.validate_state(file)
        app.AUTO_ROTATION_STATE_FILE.write_text(json.dumps(file))
        s=app.Store()
        c=FakeClient()
        c.groups={1:{20},2:{20}}
        read=c.get
        def get(path,*args,**kw):
            response=read(path,*args,**kw)
            if path.endswith("/1") and (kind=="conflict" or (kind=="bad_readback" and c.writes)):
                a=response["data"]
                a["group_ids"]=sorted(c.groups[1])
                a["groups"].append({"id":40})
            return response
        with patch.object(app,"Client",return_value=c),patch.object(c,"get",get):
            s.recover_rotation()
        print("  restore",s.rotation.restore_error,"writes",c.writes)
        return (sum(a==1 for a,_ in c.writes),s.rotation.entries["1:19"]["status"],s.rotation.entries["2:19"]["status"])
for k,expected in [("control",(1,"ready","ready")),("string",(1,"ready","ready")),
                   ("conflict",(0,"quarantined","ready")),("bad_readback",(1,"quarantined","ready"))]:
    check("S2.restore."+k,restore(k),expected)

def trial(kind):
    t=TuningTests()
    t.setUp()
    try:
        state=account(21)
        main,full=Mock(),Mock()
        main.get.side_effect=lambda *a,**kw:dict(data=deepcopy(state))
        full.get.side_effect=lambda *a,**kw:dict(data=deepcopy(state))
        def put(path,values):
            state.update(values)
            return {"code":0}
        main.put.side_effect=put
        base=dict(requests=150, failures=0,p95=200,queue_p95=50)
        b=t.backend=app.TuningBackend(main,{"19":base},membership_reader=full)
        b.now=lambda:t.clock
        journal=Mock(pending=Mock(return_value=None),pending_pauses=Mock(return_value=set()))
        with patch.object(app,"schedule_journal",journal):
            t.trial(HEALTHY)
            assert t.tuner.read()["trial"]["phase"]=="observing" and state["concurrency"]==6
            main.put.reset_mock()
            full.get.reset_mock()
            if kind!="unchanged":
                full.get.side_effect=lambda *a,**kw:dict(data=dict(state,group_ids=[19,33]))
            if kind=="visible":
                state["group_ids"]=[19,33]
            if kind=="rollback":
                b.metrics["19"]=dict(base,failures=12)
                main.get.side_effect=lambda path,*a,**kw:(
                    {"items":[state,account(22)],"pages":1} if path.endswith("/accounts") else
                    {"data":account(22) if path.endswith("/22") else deepcopy(state)})
                full.get.side_effect=lambda path,*a,**kw:{"data":account(22) if path.endswith("/22") else dict(state,group_ids=[19,33])}
            t.clock+=2*at.WINDOW
            t.tuner.step(b,t.end+2*at.WINDOW,(),{21},{19})
        final=t.tuner.read()
        print("  complete reads",full.get.call_count,"holds",final["holds"],final["accounts"]["21"]["reason"])
        return (not final["trial"] and not final["holds"],main.put.call_count)
    finally:
        t.doCleanups()
for k in ("unchanged","visible","hidden","rollback"):
    check("T1.trial."+k,trial(k),(k=="unchanged",0))

def end_result(mapped, independent_ids=False):
    t=ReviewIntegrationTests()
    t.setUp()
    try:
        a=dict(account_id=1,group_id=19,model="model-a",request_id="request-a",api_key_id=7,
               created_at=at.utc(int(time.time())-600).isoformat(),kind="error",error_id=9,status_code=503)
        b=dict(account_id=2,group_id=19,model="internal" if mapped else "model-a",
               requested_model="model-a",request_id="request-a",api_key_id=7,
               created_at=at.utc(int(time.time())-595).isoformat(),kind="success",duration_ms=900)
        if independent_ids:
            a["id"],b["id"]=1,2
        s=t.store
        for rows in ([a,b],[b,a]):
            s.value["request_logs"]=s._merge_records(s.value["request_logs"],list(map(app.normalize_log,rows)),0)
        s.value["usage_logs"]=[app.normalize_usage(dict(b,id=8,output_tokens=36))]
        before=deepcopy(s.value["usage_logs"])
        report=s.quality_snapshot(review=True)
        assert before==s.value["usage_logs"]
        return (report["client_requests"]["successes"],report["client_requests"]["failures"],
                sum(x["daily"]["total"] for x in report["review"]["rows"]))
    finally:
        t.doCleanups()
for mapped in (False,True):
    check("Q1.mapped_retry."+str(mapped),end_result(mapped),(1,0,2))

check("Q1.mapped_retry.distinct_ids",end_result(True,True),(1,0,2))

def outcome_rows(kind):
    t=ClosedWindowTests()
    t.setUp()
    t.base["api_key_id"]=7
    t.logs[0].update(api_key_id=7)
    b=dict(t.base,account_id=1 if kind=="projection" else 2,kind="success",
           created_at=at.utc(t.stamp+5).isoformat(),api_key_id=8 if kind=="separate" else 7)
    b.pop("id")
    t.logs[0].pop("id")
    t.logs.append(b)
    cell=t.collect().cells["1",SCOPE]
    print("  failed/recovered/impacted/unknown",cell.failed,cell.recovered,cell.impacted,cell.unknown)
    return cell.recovered
for kind in ("retry","separate","projection"):
    check("Q2.recovered."+kind,outcome_rows(kind),int(kind=="retry"))

def trial_from(group_sample,base):
    t=TuningTests()
    t.setUp()
    try:
        t.backend.group_metrics.return_value={"19":base}
        t.trial(HEALTHY)
        assert t.settings["concurrency"]==6
        t.backend.write.reset_mock()
        t.verify_trial(group_sample)
        print("  decision",t.tuner.read()["accounts"]["21"]["reason"],"concurrency",t.settings["concurrency"],
              "mock rollback writes",t.backend.write.call_count)
        return t.settings["concurrency"]
    finally:
        t.doCleanups()

def group(kind):
    logs=[dict(api_key_id=7,group_id=19,account_id=21,model="model-a",
               request_id="test-"+str(i),created_at=at.utc(END-100).isoformat(),
               kind="success",duration_ms=200) for i in range(100)]
    if kind!="baseline":
        for i in range(3):
            logs.append(dict(logs[i],api_key_id=8 if kind in ("separate","distinct") else 7,
                             request_id=("unique-"+str(i) if kind=="distinct" else logs[i]["request_id"]),
                             created_at=at.utc(END-105).isoformat(),kind="error",
                             status_code=503,error_id=100+i))
    def read(path,q):
        offset=(q["page"]-1)*100
        return dict(items=logs[offset:offset+100],page=q["page"],page_size=100,
                    pages=(len(logs)+99)//100,total=len(logs))
    sample=app.tuning_group_sample(END,19,read)
    bills=[app.normalize_usage(dict(x,id=i)) for i,x in enumerate(logs[:100],1)]
    customer=quality.request_outcomes(bills,list(map(app.normalize_log,logs)),0)
    base=dict(requests=100,failures=0,p95=200,queue_p95=None)
    print("  customers",customer["requests"],customer["failures"],"group",sample)
    return (sample["requests"],sample["failures"],at.group_regression(base,sample),trial_from(sample,base))
check("T2.baseline",group("baseline"),(100,0,False,6))
check("T2.distinct_ids",group("distinct"),(103,3,True,4))
check("T2.different_callers",group("separate"),(103,3,True,4))
check("T2.same_account_projection",group("projection"),(100,3,True,4))

def grading(split):
    t=RecommendationTests()
    t.setUp()
    t.row["limit"]=4
    attempts=[]
    for w in t.windows:
        for stream in ([True,False] if split else [True]):
            n=2 if split else 1
            w.cells["1",("19","model-a",stream,"","")]=qs.Counts(
                success=360//n,failed=60//n,overloaded=60//n,finals=420//n,impacted=60//n)
        w.cells["1",("20",*SCOPE[1:])]=stable(10000)
        for (aid,scope),cell in w.cells.items():
            if aid!="1": continue
            base=dict(ts=w.end-1200,account_id=1,group_id=int(scope[0]),model=scope[1],stream=scope[2])
            attempts.extend([dict(base,status="success",duration_ms=500,output_tokens=60)]*cell.success)
            attempts.extend([dict(base,status="error",status_code=503)]*cell.failed)
    for sample in t.loads["1"]["windows"]:
        sample.update(peak=4,full=60)
    t.args["attempts"]=attempts
    t.speed=quality.evaluate(attempts,now_ts=NOW)["rows"]
    r=t.result()
    print("  group19",r["groups"][0]["level"],"total/failed",r["daily"]["total"],
          r["daily"]["failed"],r["action"],r["target"])
    return r["target"]
check("Q3.group_unsplit",grading(False),None)
check("Q3.group_split",grading(True),None)

def bad_membership(expanded):
    row=dict(id=1,group_ids=[19],groups=[dict(id=19)],account_groups=[dict(account_id=2,group_id=19)])
    return qs.directory({"1":row},{},complete=not expanded,stock_projection=expanded,
                        now=NOW,available=app.candidate_available,groups=app.group_ids_for,
                        models=app.explicit_models)["1"]["complete"]
for mode in (True,False):
    check("Q4.conflicting_owner.expanded_"+str(mode),bad_membership(mode),False)

def usage_row(i):
    return dict(id=i,account_id=i,group_id=19,created_at=at.utc(time.time()-10*i).isoformat(),
                model="model-a",actual_cost=i,total_cost=i,input_tokens=2,output_tokens=2,
                cache_creation_tokens=0,cache_read_tokens=0)
def sync(short):
    s=app.Store()
    s.usage_history_before=at.utc(time.time()-90000)
    s.usage_history_done=True
    calls=[]
    records=list(map(usage_row,[1,2,3]))
    def read(path,q):
        page=int(q["page"])
        calls.append(page)
        items=records[:1 if short else 2] if page==1 else records[2:]
        return dict(items=items,page_size=2,total=3,pages=2,page=page)
    with patch.object(app.Client,"get",side_effect=read):
        s._sync_usage()
    print("  pages",calls,"state",s.value["sources"]["usage"]["state"],"cursor advanced","usage" in s.source_cursors)
    try:
        report=usage.report({"range":["24h"]},s,None)
    except usage.Unavailable:
        return "incomplete"
    summary=report["summary"]
    return summary["requests"],summary["actual_cost"]
check("U1.normal",sync(False),(3,6))
check("U1.short_nonfinal",sync(True),"incomplete")
def directory_error():
    s=app.Store()
    s.value["usage_logs"]=[app.normalize_usage(usage_row(i)) for i in (1,2)]
    s.usage_history_before=at.utc(time.time()-90000)
    s.source_cursors["usage"]=time.time()
    s.value["sources"]["usage"].update(state="ok",updated_at=app.now())
    c=FakeClient()
    def get(path,*args,**kwargs):
        if path.endswith("/accounts"):
            rows=[account(i) for i in visible]
            return {"code":code,"data":{"items":rows,"page":1,"pages":1,"total":len(rows)}}
        return {"items":[{"id":19,"name":"test"}]}
    c.get=get
    with (patch.object(app,"Client",return_value=c),patch.object(s,"_ensure_history"),patch.object(s,"_ensure_usage_history")):
        for code,visible in ((0,[1,2]),(403,[1]),(403,[])):
            s._poll()
            print("  poll",s.value["connected"],s.value["sources"]["accounts"]["state"])
            try:
                r=usage.report({"range":["24h"]},s,None,scoped=True)["summary"]
                value=(r["requests"],r["actual_cost"])
            except usage.Unavailable:
                value="incomplete"
            check("U2.directory_"+str(code)+"_count_"+str(len(visible)),value,(2,3) if code==0 else "incomplete")
directory_error()

def check_cache(mixed):
    end=at.utc(END)
    log={i:(end-timedelta(hours=i)).isoformat() for i in range(1,9)}
    reads=[]
    def read(path,params=None):
        if params is not None:
            ids=[i for i,stamp in log.items() if params["start_time"]<=stamp<params["end_time"]]
            return dict(items=[{"id":i} for i in ids],pages=1,total=len(ids))
        num=int(path.split("/")[-1])
        reads.append(num)
        return dict(id=num,account_id=1,created_at=log[num],upstream_status_code=503,
                    upstream_error_message="server_is_overloaded")
    with patch.object(am,"_attempt_detail_cache",am._AttemptDetailCache()):
        def sample(upper,hours):
            return am._overload_failures(None,"fixture","",upper,read=read,hours=hours)
        first=sample(end,24)
        assert first["1"]["failed"]==8
        if mixed:
            sample(end-timedelta(hours=3),3)
            sample(end,3)
        reads.clear()
        result=sample(end+timedelta(hours=1),24)
        assert result==first
        print("  duplicate detail reads",sorted(reads))
        return len(reads)
check("B1.cache_24h",check_cache(False),0)
check("B1.cache_24h_3h_3h_24h",check_cache(True),0)

def right_boundary():
    t=ClosedWindowTests()
    t.setUp()
    t.base["created_at"]=t.logs[0]["created_at"]=at.utc(END).isoformat()
    t.events[0]["at_unix_ms"]=END*1000
    w=t.collect()
    return (sum(c.total for c in w.cells.values()),sorted(w.issues))
check("Q5.at_end",right_boundary(),(0,[]))

os.chdir(here)
temporary.cleanup()
print("TOTAL",len(results),"PASS",sum(results),"FAIL",results.count(False))
sys.exit(0 if all(results) else 1)
