"""Synthetic-only, including retries and the two full post-change windows."""
from datetime import datetime, timezone
from pathlib import Path
import json
import tempfile
import time
import unittest
from unittest.mock import patch

import account_monitor
import app
import quality
import quality_review as qr
import quality_sampler as qs
from account_tuning import WINDOW, closed_window


END = 2000 * WINDOW
NOW = END + 121
SCOPE = ("19", "model-a", True, "", "")


def stable(n=600):
    return qs.Counts(success=n, finals=n)


def severe():
    return qs.Counts(success=528, failed=72, overloaded=66, finals=550, impacted=14)


def fixture():
    raw = {str(i): dict(id=i, name=f"示例账号 {i}", group_ids=[19, 20] if i == 1 else [19],
                        concurrency=2 if i == 1 else 6, priority=1, status="active", schedulable=True,
                        proxy_id=i, platform="openai", credentials={"model_mapping": {"model-a": "model-a"}})
           for i in range(1, 5)}
    accounts = qs.directory(raw, {"19": "标准组", "20": "长文本组"}, complete=True, now=NOW,
                            available=app.candidate_available, groups=app.group_ids_for, models=app.explicit_models)
    loads = {aid: dict(since=END-3*WINDOW, windows=[dict(peak=2, samples=180, full=0) for _ in range(2)])
             for aid in accounts}
    windows = [qs.Window(END-WINDOW), qs.Window(END)]
    for w in windows:
        for aid in accounts:
            w.cells[aid, SCOPE] = severe() if aid == "1" else stable()
        w.cells["1", ("20", *SCOPE[1:])] = stable(1200)
    return accounts, loads, windows


class RecommendationTests(unittest.TestCase):
    def setUp(self):
        self.accounts, self.loads, self.windows = fixture()
        self.speed = [dict(account_id="1", state="正常")]
        self.row = self.accounts["1"]
        self.args = dict(now=NOW, blocked=set(), changes={}, minimum=2, attempts=[])

    def result(self):
        info = qr.review(self.accounts, self.loads, self.windows, self.speed, **self.args)
        return next(r for r in info["rows"] if r["id"] == "1")

    def single(self, limit, sample):
        self.row.update(limit=limit, groups={"19":"标准组"})
        for w in self.windows:
            w.cells.pop(("1", ("20", *SCOPE[1:])), None)
            w.cells["1", SCOPE] = sample()

    def test_custom_key_needs_consistent_stock_relations_per_account(self):
        full = dict(id=1, group_ids=[19, 20], groups=[{"id":20},{"id":19}],
                    account_groups=[{"group_id":19,"account_id":1},{"group_id":20,"account_id":1}])
        def check(row, stock=True):
            data = qs.directory({"1":row, "2":{"id":2,"group_ids":[19]}}, {}, complete=False,
                                stock_projection=stock, now=NOW, available=app.candidate_available,
                                groups=app.group_ids_for, models=app.explicit_models)
            self.assertFalse(data["2"]["complete"])
            return data["1"]["complete"]
        self.assertTrue(check(full))
        self.assertFalse(check(full, False))
        for field in ("group_ids", "account_groups", "groups"):
            self.assertFalse(check({k:v for k,v in full.items() if k!=field}))
        for bad in (dict(group_ids=[19,19]), dict(groups=[{"id":20}]),
                    dict(account_groups=[{"group_id":19},{"group_id":20,"account_id":2}]),
                    dict(groups=None), dict(group_ids=[])):
            self.assertFalse(check({**full, **bad}))

    def test_only_bad_group_after_two_windows(self):
        r = self.result()
        self.assertEqual(r["action"], "复核移组")
        self.assertEqual([g["id"] for g in r["groups"] if g["review"]], ["19"])
        self.assertIsNone(r["target"])
        self.assertEqual(r["groups"][0]["capacity"]["backups"], 3)
        self.assertEqual(r["impacted"], 28)

    def test_quota_warning_and_invisible_group(self):
        self.row["exhausted"] = True
        self.assertEqual(self.result()["action"], "排查异常")
        self.row["exhausted"] = False
        for w in self.windows:
            w.cells["1", ("99", "hidden-model", True, "", "")] = stable(900)
        r = self.result()
        self.assertEqual(r["action"], "继续采样")
        self.assertEqual([w["total"] for w in r["windows"]], [1800, 1800])
        self.assertNotIn("hidden-model", json.dumps(r))

    def test_last_group_and_unverified_route(self):
        self.row["route_known"] = False
        self.assertIn("代理", self.result()["reason"])
        self.single(2, severe)
        self.assertIn("一个分组", self.result()["reason"])

    def test_recent_change_paused_trial_or_scope_blocks_actions(self):
        for patch_args in [dict(changes={"1": END-WINDOW}),dict(blocked={"1"}),dict(warning="缺页")]:
            original = self.args.copy()
            self.args.update(patch_args)
            self.assertNotEqual(self.result()["action"],"复核移组")
            self.args = original
        for attr in ("enabled","active","complete"):
            self.row[attr] = False
            self.assertNotEqual(self.result()["action"],"复核移组")
            self.row[attr] = True
        self.loads["1"]["since"] = END-WINDOW
        self.assertEqual(self.result()["action"],"继续采样")

    def test_one_bad_group_does_not_lower_all(self):
        self.row["limit"] = 6
        self.assertIsNone(self.result()["target"])

    def test_impact_and_peer_evidence_both_required(self):
        cell = self.windows[0].cells["1", SCOPE]
        cell.impacted = 10
        self.assertNotEqual(self.result()["action"],"复核移组")
        cell.impacted = 11
        self.assertEqual(self.result()["action"],"复核移组")
        for key in ("3","4"):
            self.windows[1].cells[key, SCOPE] = stable(299)
        self.assertNotEqual(self.result()["action"],"复核移组")

    def test_shared_capacity_cannot_be_counted_twice(self):
        for key in ("2","3","4"):
            self.accounts[key]["models"].append("model-b")
            self.accounts[key]["available_models"].append("model-b")
            for sample in self.loads[key]["windows"]:
                sample["peak"] = 5
        self.row["models"].append("model-b")
        self.loads["1"]["windows"][0]["peak"] = 3
        self.assertEqual(self.result()["action"], "先补容量")
        cap = self.result()["groups"][0]["capacity"]
        self.assertEqual((cap["spare"],cap["required"]), (3,4))

    def test_need_two_backups_and_live_coverage(self):
        self.args["blocked"] = {"2","3"}
        self.assertEqual(self.result()["action"],"先补容量")
        self.args["blocked"] = set()
        self.loads["1"]["windows"][0]["samples"] = qs.MIN_SLOTS-1
        self.assertNotEqual(self.result()["action"],"复核移组")

    def test_unverified_or_recently_changed_backups_do_not_count(self):
        for key in ("2", "3"):
            self.accounts[key]["route_known"] = False
        self.assertEqual(self.result()["action"], "先补容量")
        for key in ("2", "3"):
            self.accounts[key]["route_known"] = True
        self.args["changes"] = {"2": END-1, "4": END-2}
        self.assertEqual(self.result()["groups"][0]["capacity"]["backups"], 1)
        self.assertEqual(self.result()["action"], "先补容量")

    def test_unknown_model_or_route_blocks_concurrency_reduction(self):
        self.single(6, severe)
        self.row["route_known"] = False
        self.assertIsNone(self.result()["target"])
        self.row["route_known"] = True
        for w in self.windows:
            w.cells["1", ("19", "unmapped", *SCOPE[2:])] = severe()
        self.assertIsNone(self.result()["target"])
        self.assertIn("映射", self.result()["reason"])

    def test_overload_thresholds_no_reverse_increase(self):
        self.single(6,lambda:qs.Counts(success=1496,failed=204,overloaded=204))
        self.assertEqual(self.result()["target"],2)
        self.single(6,lambda:qs.Counts(success=480,failed=20,overloaded=15))
        self.assertEqual(self.result()["target"],4)
        self.row["limit"] = 1
        self.assertIsNone(self.result()["target"])
        self.single(6,lambda:qs.Counts(success=480,failed=20,overloaded=9))
        self.assertIsNone(self.result()["target"])

    def test_increase_needs_full_queue_and_speed_in_both_windows(self):
        self.single(4,lambda:stable(300))
        self.assertIsNone(self.result()["target"])
        for sample in self.loads["1"]["windows"]:
            sample["full"] = 18
        self.assertEqual(self.result()["target"],6)
        self.loads["1"]["windows"][0]["full"] = 17
        self.assertIsNone(self.result()["target"])
        self.loads["1"]["windows"][0]["full"] = 18
        self.speed[0]["state"]="疑似低质量"
        self.assertIsNone(self.result()["target"])
        self.speed[0]["state"]="正常"
        self.windows[0].cells["1",SCOPE] = stable(451)
        self.assertIsNone(self.result()["target"])

    def test_shared_proxy_or_common_problem(self):
        self.single(6,severe)
        self.accounts["2"]["proxy"] = "1"
        self.windows[0].cells["2",SCOPE] = severe()
        self.assertEqual(self.result()["action"],"排查共性")
        self.accounts["2"]["proxy"] = "2"
        self.windows[0].cells["3",SCOPE] = severe()
        self.assertEqual(self.result()["action"],"排查共性")

    def test_healthy_account_totals_cannot_mask_group_when_increasing(self):
        self.row["limit"] = 4
        for window in self.windows:
            window.cells["1", ("20", *SCOPE[1:])] = stable(10_000)
        for sample in self.loads["1"]["windows"]:
            sample["full"] = 60
        self.assertIsNone(self.result()["target"])
        self.assertIn("暂停增加", self.result()["reason"])

    def test_mixed_models_missing_windows_and_unattributed_failures(self):
        self.windows[0].issues.add("1")
        self.assertIsNone(self.result()["target"])
        self.windows[0].issues.clear()
        for w in self.windows:
            w.cells["1", ("19", "other", True, "", "")] = stable(300)
        self.assertNotEqual(self.result()["action"],"复核移组")
        self.windows.pop()
        self.assertEqual(self.result()["action"],"继续采样")

    def test_failure_not_masked_by_speed_or_other_conditions(self):
        for success in (80,20,0):
            base = dict(account_id=1,ts=NOW-300,model="model-a",group_id=19)
            good = dict(base,status="success",stream=True,output_tokens=200,duration_ms=2000)
            failed = dict(base,status="error",status_code=503)
            self.args["attempts"]=[good]*success+[failed]*(100-success)
            self.speed=quality.evaluate(self.args["attempts"],now_ts=NOW)["rows"]
            r=self.result()
            self.assertEqual((r["daily"]["failed"],r["daily"]["total"]),(100-success,100))
            self.assertTrue(r["unstable"])


class ClosedWindowTests(unittest.TestCase):
    def setUp(self):
        self.stamp = END-100
        self.base = dict(id=7,account_id=1,group_id=19,model="model-a",stream=True,request_id="sensitive-id",
                         created_at=datetime.fromtimestamp(self.stamp,timezone.utc).isoformat())
        self.event = dict(account_id=1,upstream_status_code=503,at_unix_ms=self.stamp*1000,
                          upstream_request_id="private",message="server_is_overloaded")
        self.events = [self.event]
        self.logs = [dict(self.base,kind="error",status_code=503,error_id=7)]
        self.calls = []

    def read(self,path,query=None):
        self.calls.append((path,query))
        if path.endswith("/7"):
            return dict(self.base,upstream_errors=json.dumps(self.events))
        rows = [{"id":7}] if path.endswith("upstream-errors") else self.logs
        return dict(items=rows,total=len(rows),page=1,pages=1)

    def collect(self):
        return qs.collect_window(END,self.read,app.normalize_log)

    def test_recovered_retry_is_not_final_failure(self):
        self.logs.append(dict(self.base,account_id=2,kind="success",
                              created_at=datetime.fromtimestamp(self.stamp+1,timezone.utc).isoformat()))
        view = self.collect()
        a = view.cells["1",SCOPE]
        self.assertEqual((a.failed,a.overloaded,a.recovered,a.impacted),(1,1,1,0))
        self.assertEqual(view.cells["2",SCOPE].success,1)
        self.assertNotIn("sensitive-id",repr(view))
        self.assertNotIn("server_is_overloaded",repr(view))

    def test_success_must_be_attributable_and_after_the_failed_attempt(self):
        for shift, actor in ((-1, 2), (0, 2), (1, None)):
            self.logs = [dict(self.base, kind="success", account_id=actor, created_at=
                              datetime.fromtimestamp(self.stamp+shift, timezone.utc).isoformat())]
            view = self.collect()
            self.assertEqual(view.cells["1", SCOPE].recovered, 0)
            self.assertEqual(view.cells["1", SCOPE].unknown, 1)
            self.assertIn("1", view.issues)
            if actor:
                self.assertIn(str(actor), view.issues)

    def test_read_errors_hide_sensitive_details_and_back_off(self):
        sampler = qs.Sampler()
        sampler.update(fixture()[0], NOW)
        for status in (403, 429):
            exception = qs.HTTPError("https://example.invalid/hidden", status, "secret", {}, None)
            with patch.object(qs, "reader", side_effect=exception):
                sampler._collect(END, app.normalize_log)
                sampler.next_load = 0
                sampler.sample_load()
            for message in (sampler.message, sampler.load_message):
                self.assertIn(str(status), message)
                self.assertNotIn("secret", message)
                self.assertNotIn("hidden", message)
            self.assertGreater(sampler.retry, time.time())

    def test_dedup_and_final_attribution(self):
        self.events += [self.event,dict(self.event,upstream_request_id="other",at_unix_ms=self.stamp*1000-1)]
        a = self.collect().cells["1",SCOPE]
        self.assertEqual((a.failed,a.overloaded,a.finals,a.impacted),(2,2,1,1))

    def test_tied_retries_and_conflicts_never_infer_last(self):
        self.events.append(dict(self.event,account_id=2))
        w = self.collect()
        self.assertEqual(w.cells["1",SCOPE].impacted,0)
        self.assertIn("1",w.issues)
        self.events.pop()
        self.logs[0].update(group_id=20)
        self.assertIn("1",self.collect().issues)

    def test_plain_503_is_not_overload(self):
        self.events[0]["message"]="gateway unavailable"
        self.assertEqual(self.collect().cells["1",SCOPE].overloaded,0)

    def test_inclusive_end_belongs_to_the_next_window(self):
        self.logs.append(dict(self.base, account_id=2, kind="success", request_id="next",
                              created_at=datetime.fromtimestamp(END, timezone.utc).isoformat()))
        self.assertEqual(self.collect().cells["2", SCOPE].success, 0)

    def test_unknown_attempt_order_and_unassigned_requests(self):
        self.logs.append(dict(self.base, id=99, account_id=None, kind="error", request_id=None))
        self.assertFalse(self.collect().issues)
        for field in ("at_unix_ms", "upstream_request_id"):
            self.events = [dict(self.event)]
            del self.events[0][field]
            window = self.collect()
            self.assertIn("1", window.issues)
            self.assertEqual(window.cells["1", SCOPE].impacted, 0)

    def test_full_50000_requests_per_group(self):
        pages = []
        def read(path, params):
            if path.endswith("/upstream-errors"):
                return dict(items=[], total=0)
            page = params["page"]
            pages.append(page)
            start = 100 * (page-1)
            items = [dict(self.base, kind="success", id=i, request_id=f"r{i}") for i in range(start, start+100)]
            return dict(items=items, total=50_000, page_size=100, page=page, pages=500)

        result = qs.collect_window(END, read, app.normalize_log)
        self.assertEqual(pages, list(range(1, 501)))
        self.assertEqual(result.cells["1", SCOPE].success, 50_000)

    def test_unlinked_and_truncated(self):
        self.logs[0].pop("request_id")
        self.assertIn("1",self.collect().issues)
        self.events[0]["dropped_earlier_attempts"]=1
        with self.assertRaises(ValueError):
            self.collect()

    def test_window_cache_and_rollover(self):
        sampler=qs.Sampler()
        with patch.object(qs,"reader",return_value=self.read),patch.object(qs,"collect_window",side_effect=qs.Window) as get:
            sampler._collect(END,app.normalize_log)
            self.assertEqual(get.call_count,2)
            sampler.snapshot(NOW,app.normalize_log,True)
            sampler._collect(END+WINDOW,app.normalize_log)
            sampler.snapshot(NOW+WINDOW,app.normalize_log,True)
            self.assertEqual(get.call_count,3)
            self.assertEqual(set(sampler.windows),{END,END+WINDOW})

    def test_limit_gaps_and_duplicates(self):
        self.logs.append(dict(self.logs[0]))
        with self.assertRaises(qs.Incomplete):
            self.collect()
        self.logs[1]["id"] = 33
        with patch.object(qs,"GROUP_LIMIT",1),self.assertRaises(qs.Incomplete):
            self.collect()
        def missing(path,query):
            return dict(total=100,page_size=100,pages=1,items=[])
        with self.assertRaises(qs.Incomplete):
            list(qs.paged(missing,"x",0,END))

    def test_live_samples_ignore_display_group_and_duplicates(self):
        accounts,_,_=fixture()
        h=qs.LoadHistory()
        h.observe(END-WINDOW,accounts)
        stats = dict(enabled=True,timestamp=END-30,account={"1":dict(account_id=1,group_id=99,
                     current_in_use=2,max_capacity=2,waiting_in_queue=3)})
        h.add(END-30,accounts,stats)
        h.add(END-29,accounts,stats)
        item=h.snapshot(END,accounts)["1"]["windows"][1]
        self.assertEqual(item,dict(full=1,samples=1,peak=5))
        h.observe(END,accounts)
        self.assertEqual(h.snapshot(END,accounts)["1"]["since"],END)

    def test_readonly_ledger(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/"ledger"
            ledger=account_monitor.ResetCardActions(p,"http://localhost")
            self.assertEqual(qs.ledger_status(ledger),(set(),{}))
            self.assertFalse(p.exists())
            journal=account_monitor.ScheduleJournal(ledger)
            journal.begin(1,"test",False)
            before=p.read_bytes()
            self.assertEqual(qs.ledger_status(ledger)[0],{"1"})
            self.assertEqual(before,p.read_bytes())

    def test_unknown_card_receipt_or_corrupt_ledger_blocks_advice(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)/"ledger"
            ledger = account_monitor.ResetCardActions(p, "http://localhost")
            with ledger._db() as db:
                db.execute("INSERT INTO operations (site,account_id,id,outcome,updated_at,operator) "
                           "VALUES (?,?,?,?,?,?)", (ledger.site, 1, "test", "unknown", "0", "sample"))
            self.assertEqual(qs.ledger_status(ledger)[0], {"1"})
            p.write_bytes(b"")
            with self.assertRaises(qs.Incomplete):
                qs.ledger_status(ledger)


class ReviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(app, "AUTO_ROTATION_STATE_FILE", self.root/"state.json"))
        ledger = account_monitor.ResetCardActions(self.root/"ledger", "http://localhost")
        self.enterContext(patch.object(app, "reset_card_actions", ledger))
        for obj, key in ((app.Client, "post"), (app.Client, "put"), (app.account_tuner, "step")):
            self.enterContext(patch.object(obj, key, side_effect=AssertionError("unexpected mutation")))
        self.store = app.Store()
        self.accounts, loads, windows = fixture()
        end = closed_window(time.time())
        windows[0].end, windows[1].end = end-WINDOW, end
        self.enterContext(patch.object(self.store.quality_sampler, "snapshot",
                                       return_value=(self.accounts, loads, windows, "", "")))
        self.store.value.update(connected=True, history={"state":"ok"}, usage_history={"state":"ok"})
        for source in self.store.value["sources"].values():
            source.update(state="ok", updated_at=app.now())

    def test_scope_and_read_only(self):
        self.store.value["usage_logs"] = [
            dict(account_id=aid, group_id=gid, ts=time.time()-10, status="success",
                 model=model, request_id="private-id", message="private-text", stream=True)
            for aid, gid, model in (("99", "19", "hidden-account"), ("1", "99", "hidden-group"),
                                    ("1", "19", "hidden@example.invalid"))]
        snapshot = self.store.quality_snapshot(review=True)
        self.assertEqual(snapshot["client_requests"]["requests"], 1)
        result = snapshot["review"]["rows"][0]
        self.assertEqual(result["action"], "复核移组")
        self.assertEqual([g["id"] for g in result["groups"] if g["review"]], ["19"])
        legacy = self.store.quality_snapshot()
        self.assertFalse(self.store.quality_sampler.snapshot.call_args.args[2])
        for hidden in ("hidden", "private-id", "private-text", "@example.invalid"):
            self.assertNotIn(hidden, json.dumps(snapshot))
            self.assertNotIn(hidden, json.dumps(legacy))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_sync_failure_invalidates_advice(self):
        self.store.value["sources"]["logs"]["state"] = "error"
        review = self.store.quality_snapshot(review=True)["review"]
        self.assertFalse(review["daily_ready"])
        for row in review["rows"]:
            self.assertIsNone(row["target"])
            self.assertFalse(any(g["review"] for g in row["groups"]))
            self.assertEqual(row["action"], "继续采样")
        self.store.value["sources"]["accounts"]["state"] = "error"
        self.assertEqual(set(self.store.quality_snapshot(review=True)), {"error"})

    def test_expired_directory_hidden_and_stale_upstream_blocked(self):
        stale = datetime.fromtimestamp(time.time()-86400, timezone.utc).isoformat()
        self.store.value["sources"]["upstream"]["updated_at"] = stale
        result = self.store.quality_snapshot(review=True)["review"]
        self.assertFalse(result["daily_ready"])
        self.assertTrue(all(row["action"] == "继续采样" for row in result["rows"]))
        self.store.value["sources"]["accounts"]["updated_at"] = stale
        self.assertEqual(set(self.store.quality_snapshot(review=True)), {"error"})
        self.assertEqual(set(self.store.quality_snapshot()), {"error"})


class SpeedTests(unittest.TestCase):
    def test_request_model_is_consistent_with_error_and_group(self):
        self.assertEqual(quality.key_for({"account_id": 1, "group_id": 19, "requested_model": "public",
                                          "model": "internal"}),
                         quality.key_for({"account_id": 1, "group_id": 19, "model": "public"}))

    def test_mixed_signals_not_persistent_and_correct_bucket(self):
        data=[]
        for key in ("1","2","3"):
            for i in range(20):
                base=dict(account_id=key,model="model-a",status="success",stream=True,output_tokens=200)
                data.append(dict(base,ts=NOW-1000-i,duration_ms=5000 if key=="1" else 4000,first_token_ms=500))
                data.append(dict(base,ts=NOW-300000-i,duration_ms=4000,first_token_ms=700 if key=="1" else 500))
        for item in data:
            if item["account_id"]=="1" and item["ts"]>NOW-200000:
                item["duration_ms"]=10000
        data.extend([dict(data[0],output_tokens=800,duration_ms=10000)]*80)
        row=quality.evaluate(data,now_ts=NOW)["rows"][0]
        self.assertEqual((row["speed_bucket_median_tps"],row["speed_ratio"],row["metrics"]["speed_median_tps"]),(20,.4,80))
        self.assertFalse(row["persistent"])
        for item in data:
            if item["duration_ms"]==10000 and item["output_tokens"]==200:
                item["duration_ms"]=5300
        self.assertEqual(quality.evaluate(data,now_ts=NOW)["rows"][0]["state"],"待观察")

    def test_72h_floor_uses_same_window(self):
        slow=dict(account_id=1,model="model-a",status="success",ts=NOW-60,output_tokens=200,duration_ms=20000)
        fast=dict(slow,ts=NOW-300000,duration_ms=4000)
        row=quality.evaluate([slow]*10+[fast]*100,now_ts=NOW)["rows"][0]
        self.assertEqual((row["window"],row["metrics"]["speed_median_tps"],row["week_requests"]),("72h",10,110))
