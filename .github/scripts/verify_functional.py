"""Synthetic regression checks for the Monitor v0.1.16 handoff. No deployment or network."""
import sys
import os
import json
import io
import base64
import subprocess
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch
from zipfile import ZipFile
from xml.etree import ElementTree as ET

if not sys.flags.isolated or not sys.dont_write_bytecode or len(sys.argv) != 2:
    raise SystemExit("python3 -I -B verify_monitor.py /path/to/trusted/monitor")
root = Path(sys.argv[1]).resolve(strict=True)
if not all((root / f).is_file() for f in ("app.py", "usage.js", "test_quality_review.py")):
    raise SystemExit("Choose the Monitor source root")
sandbox = tempfile.TemporaryDirectory(prefix="monitor-v016-check-")
os.chdir(sandbox.name)
path = os.environ.get("PATH", os.defpath)
os.environ.clear()
os.environ.update(PATH=path, HOME=sandbox.name, SUB2API_BASE_URL="http://127.0.0.1:1",
                  AUTO_ROTATION_STATE_FILE=os.path.join(sandbox.name, "rotation.json"),
                  ROTATION_PROBE_ENABLED="false", AUTO_ROTATION_ENABLED="false")
def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.bind"):
        raise RuntimeError("no network allowed in synthetic checks")
sys.addaudithook(offline)
sys.path.insert(0, str(root))
import app
import quality
import quality_review as review
import usage
from test_quality_review import fixture, END, NOW

results = []
def check(name, value, expected):
    ok = value == expected
    print("PASS" if ok else "FAIL", name, "observed", value, "expected", expected)
    results.append(ok)

def account(i, enabled=True, groups=(19,)):
    return dict(id=i, type="oauth", platform="openai", group_ids=list(groups),
                schedulable=enabled, status="active", concurrency=4, priority=2,
                credentials={"model_mapping":{"model-a":"upstream-a"}})

def capacity(rows, overrides=None, resting=None):
    target = rows[0]
    candidates = {r["id"]: r for r in rows}
    complete = {**candidates, **(overrides or {})}
    writer, reader = Mock(), Mock()
    def read(data, path, *args, **kwargs):
        if path.endswith("/accounts"):
            return dict(items=rows, page=1, pages=1, total=len(rows), page_size=100)
        return {"data":data[int(path.split("/")[-1])]}
    writer.get.side_effect = lambda *a, **kw: read(candidates, *a, **kw)
    reader.get.side_effect = lambda *a, **kw: read(complete, *a, **kw)
    for client in (writer, reader):
        for method in ("put", "post", "delete", "patch"):
            getattr(client,method).side_effect = AssertionError("Unexpected write")
    journal = Mock(pending=Mock(return_value=None), pending_pauses=Mock(return_value=set()))
    x = app.TuningBackend(writer, {}, membership_reader=reader)
    with patch.object(app,"schedule_journal",journal), patch.object(app.store.rotation,"entries",resting or {}), \
            patch.object(app.store.rotation,"recent_failures",{}), patch.object(app,"STOCK_SCAN_MAX_READS",16), \
            patch.object(app,"MIN_GROUP_MODEL_CAPACITY",1):
        allowed = x.safe_change(21,target,dict(concurrency=2,priority=3),set(target["group_ids"]))
    if type(allowed) is not bool:
        raise AssertionError("safe_change must return a boolean")
    return allowed

a,b = account(21),account(22)
blocked = dict(b, extra={"model_rate_limits":{"upstream-a":{"rate_limit_reset_at":"2099-01-01T00:00:00Z"}}})
check("C1.healthy",capacity([a,b]),True)
check("C1.visible-limit",capacity([a,blocked]),False)
check("C1.hidden-limit",capacity([a,b],{22:blocked}),False)
expired = dict(b,extra={"model_rate_limits":{"upstream-a":{"rate_limit_reset_at":"2020-01-01T00:00:00Z"}}})
check("C1.expired",capacity([a,b],{22:expired}),True)
check("C1.wrong-model",capacity([a,b],{22:dict(b,credentials={"model_mapping":{"model-b":"upstream-b"}})}),False)
check("C1.no-spare",capacity([a]),False)
for gid in (19,"19"):
    records = {"22:19":dict(account_id=22, group_id=gid, status="quarantined", restore_at=4070908800, errors=[])}
    app.RotationStore.validate_state({"entries":records})
    check("C1.rest-"+type(gid).__name__,capacity([a,b],resting=records),False)
off = [account(i,False) for i in range(30,46)]
check("C2.healthy-first",capacity([a,b,*off]),True)
check("C2.healthy-last",capacity([a,*off,b]),True)
solo = [account(i) for i in range(30,45)]
both = account(21,groups=(19,20))
other = account(51,groups=(20,))
check("C2.two-groups-last",capacity([both,*solo,other]),True)
check("C2.two-groups-first",capacity([both,other,*solo]),True)

def daily(attempts, timed_windows=False):
    accounts,loads,windows = fixture()
    if timed_windows:
        for window in windows:
            window.cells["1",("19","model-a",True,"","")].failed = 1000
    rows = review.review(accounts,loads,windows if timed_windows else [],[],attempts,NOW,set(),{},2)["rows"]
    return next(r for r in rows if r["id"] == "1")

base = dict(request_id="synthetic",account_id=1,group_id=19,model="model-a",api_key_id=3,
            created_at=datetime.fromtimestamp(END-30,timezone.utc).isoformat(),stream=True)
def billed(raw,i):
    return app.normalize_usage(dict(raw,id=i,duration_ms=2000,first_token_ms=500,output_tokens=90))

# Native Sub2API list shape: two rows without a generic id or attempt_id.
success = app.normalize_log(dict(base,kind="success"))
failed = app.normalize_log(dict(base,kind="error",error_id=91,status_code=502))
for label, observed in [("SF",[success,failed]),("FS",[failed,success])]:
    merged = app.Store._merge_records([],observed,0)
    merged = app.Store._merge_records(merged,observed,0)
    check("Q1.merge-"+label,sorted(r["status"] for r in merged),["error","success"])
    outcomes = quality.request_outcomes([billed(base,1)],merged,0)
    check("Q1.final-"+label,(outcomes["requests"],outcomes["failures"]),(1,1))
    aa = quality.account_attempts([billed(base,1)],merged,[])
    check("Q1.one-"+label,[r["status"] for r in aa],["error"])

# Explicit attempt IDs exercise the Monitor compatibility branch.
bills, errors = [], []
for i in range(20):
    x = dict(base,request_id=f"r{i}",attempt_id=f"a{i}")
    bills.append(billed(x, i+1))
    if i < 4:
        errors.append(app.normalize_log(dict(x,id=i+51,kind="stream",status="failed",status_code=200)))
for label, records in [("unbilled",bills[4:]),("billed",bills)]:
    attempts = quality.account_attempts(records,errors,[])
    d = daily(attempts)
    s = quality.summarize(attempts)
    check("Q1."+label,(d["daily"]["total"], d["daily"]["failed"], s["speed_samples"], s["ttft_samples"],
                       s["failure_rate_percent"],bool(d["unstable"])),(20,4,16,16,20.0,True))

retry = app.normalize_error(dict(base,id=92,status_code=200,attempt_id="first"),"upstream")
last = billed(dict(base,attempt_id="second"), 12)
check("Q1.retry-preserved", sorted(r["status"] for r in quality.account_attempts([last],[success],[retry])),
      ["error","success"])
other_account = billed(dict(base,account_id=2), 3)
check("Q1.cross-account",sorted((str(r["account_id"]),r["status"]) for r in
      quality.account_attempts([other_account],[failed],[])),[("1","error"),("2","success")])
evidence = app.normalize_error(dict(base,id=91,status_code=502),"upstream")
check("Q1.shared-error",len(quality.account_attempts([], [failed], [evidence])),1)
two = [app.normalize_log(dict(base,kind="error",status_code=502,error_id=i,attempt_id=str(i))) for i in [91,92]]
check("Q1.distinct-errors",len(quality.account_attempts([],two,[evidence])),2)
check("Q1.newer-explicit-success",quality.request_outcomes([billed(base,1)],
      [failed,dict(failed,status="success",ts=END-25)],0)["successes"],1)
for n,failed_n,expect in [(1,1,False),(19,4,False),(20,3,False),(20,4,True)]:
    aa = bills[failed_n:n]+errors[:failed_n]
    check(f"Q2.{failed_n}/{n}",(bool(quality.summarize(aa)["high_failure_rate"]),bool(daily(aa)["unstable"])),
          (expect,expect))
check("Q2.daily-not-window",bool(daily(bills,True)["unstable"]),False)

# Exercise the actual workbook byte stream. The browser DOM and download target are synthetic.
browser = r"""
const fs=require("node:fs"),vm=require("node:vm");
const payload=JSON.parse(fs.readFileSync(0,"utf8"));
const code=fs.readFileSync(process.argv[1],"utf8").replace(/init\(\);\s*$/, "");
const out=[];
(async ()=>{
for (const {report,unit} of payload) {
  let blob;
  const document={
    getElementById: id=>({value:id==="unit"?unit:id==="basis"?"actual_cost":"",
      selectedOptions:[{textContent:"cost"}],querySelectorAll:()=>[{value:""}]}),
    createElement:()=>({click(){}})
  };
  const ctx={document,report,unit,Blob,TextEncoder,setTimeout:()=>{},URL:{createObjectURL:b=>{blob=b;return "local";}}};
  const rows=vm.runInNewContext(code+"\ncurrent=report;exportReport();trendRows(report,unit);",ctx,{timeout:2000});
  out.push({n:rows.length,count:rows.reduce((v,r)=>v+r.requests,0),
            xlsx:Buffer.from(await blob.arrayBuffer()).toString("base64")});
}
console.log(JSON.stringify(out));
})().catch(e=>{console.error(e);process.exitCode=1});
"""
def export_sample(hour,us,unit):
    t = datetime(2026,12,19,hour,0,0,us,tzinfo=usage.BEIJING)
    st = app.Store()
    st.source_cursors["usage"] = t.timestamp()
    st.usage_history_before = t - timedelta(hours=25)
    st.account_names = {"1":"fixture"}
    for source in ("usage","accounts","groups"):
        st.value["sources"][source].update(state="ok",updated_at=t.isoformat())
    start = t-timedelta(days=1)
    tick = timedelta(microseconds=1)
    stamps = [t,t-tick,start,start-tick]
    st.value["usage_logs"] = [app.normalize_usage(dict(id=i,created_at=stamp.isoformat(),account_id=1,
         group_id=19,model="model-a",input_tokens=3,output_tokens=1,cache_read_tokens=0,cache_creation_tokens=0,
         duration_ms=100,total_cost=2,actual_cost=1)) for i,stamp in enumerate(stamps,1)]
    def deny(*args,**kwargs):
        raise AssertionError("Unexpected lookup")
    with patch.object(usage.time,"time",return_value=t.timestamp()+1):
        return usage.report({"range":["24h"],"granularity":[unit],"account_id":["1"]},st,deny)

cases = [(hour,us,unit) for hour,unit in [(11,"hour"),(0,"day")] for us in (0,1,850000)]
reports = [dict(report=export_sample(h,u,g),unit=g) for h,u,g in cases]
books = json.loads(subprocess.check_output(["node","-e",browser,str(root/"usage.js")],
                                           text=True,input=json.dumps(reports),timeout=15))
if len(books)!=len(cases):
    raise AssertionError("Missing XLSX outputs")
for (h,us,unit),data,book in zip(cases,reports,books):
    with ZipFile(io.BytesIO(base64.b64decode(book["xlsx"]))) as archive:
        def sheet(index):
            xml = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
            return [[c.findtext("{*}v") for c in row] for row in xml.findall(".//{*}row")]
        summary, detail = sheet(1)[3],sheet(2)[1:]
    get = lambda row: tuple(float(row[i]) for i in (1,6,8))
    summed = tuple(map(sum,zip(*(get(row) for row in detail))))
    slots = (24 if unit=="hour" else 1)+int(us>0)
    check(f"U1.{unit}+{us}us",(data["report"]["summary"]["requests"],book["n"],book["count"],
                              len(detail),get(summary),summed),
          (2,slots,2,slots,(2,8,2),(2,8,2)))
os.chdir(root)
sandbox.cleanup()
print(f"TOTAL {len(results)}  PASS {sum(results)}  FAIL {results.count(False)}")
raise SystemExit(0 if all(results) else 1)
