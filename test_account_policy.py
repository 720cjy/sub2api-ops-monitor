import copy
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import account_monitor
import account_policy as policy
import account_tuning
import app

H, D = policy.HOUR, policy.DAY
MESSAGE = "Our servers are currently overloaded. Please try again later."


def ev(t, kind=policy.BREAKER_HIT, ref=None):
    return (t, ref or kind+str(t), kind)


class Rules(unittest.TestCase):
    def test_read_only_navigation_never_embeds_secrets_or_non_https_locations(self):
        for origin in ("", "http://ops.example.org", "//ops.example.org", "https://ops.example.org:99999",
                       "https://user:pass@ops.example.org", "https://ops.example.org/?token=secret",
                       "https://ops.example.org/api", "https://ops.example.org#fragment", "javascript:alert(1)"):
            with patch.dict(app.os.environ,OPS_ACCOUNT_TUNING_CONTROL_URL=origin):
                self.assertIsNone(app.tuning_control_url())
        with patch.dict(app.os.environ,OPS_ACCOUNT_TUNING_CONTROL_URL="https://ops.example.org:9443/"):
            self.assertEqual(app.tuning_control_url(),"https://ops.example.org:9443/#tuning")

    def test_first_503_only_group_changes_and_watch_is_not_needed(self):
        n, p, _ = policy.advance(policy.fresh(0), 2, [ev(1),ev(1)], 2)
        self.assertEqual((p, n["rest"]["seconds"]), (2, 72*H))
        same, _, _ = policy.advance(n, 2, [ev(10)], 11)
        self.assertEqual(n, same)
        restored = policy.fresh(3*D + 2)
        old, p, _ = policy.advance(restored, 2, [ev(1)], 4*D)
        self.assertNotIn("rest", old)
        new, p, _ = policy.advance(old, p, [ev(5*D)], 5*D+1)
        self.assertEqual((p, new["rest"]["seconds"]), (2, 72*H))

    def test_idle_or_old_speed_flags_cannot_change_priority(self):
        for p in range(1,5):
            n, priority, _ = policy.advance(policy.fresh(0), p, [ev(1,"slow")]*5, 2*H)
            self.assertEqual(priority, p)
            self.assertNotIn("rest", n)
        old = dict(policy.fresh(0), deferred=dict(kind="tps", at=10))
        self.assertNotIn("rest", policy.advance(old,4,[],20)[0])

    def test_status_only_event_is_not_a_breaker_hit(self):
        node, priority, _ = policy.advance(policy.fresh(0), 2, [ev(1, "503")], 2)
        self.assertNotIn("rest", node)
        self.assertEqual(priority, 2)

    def test_503_wins_even_if_the_same_poll_would_change_priority(self):
        n, p, _ = policy.advance(policy.fresh(0), 1, [ev(4)], 5, dict(behind=2))
        self.assertEqual((p, n["rest"]["seconds"]), (1, 72*H))
        self.assertNotIn("score", n)


def usage(aid, i, *, model="model-a", tt=5000, **fields):
    return dict(dict(id=aid*1000+i, request_id=f"{aid}/{model}/{i}", account_id=aid, ts=100+i,
                     model=model, group_id=19, stream=True, status="success", first_token_ms=tt,
                     output_tokens=150, duration_ms=10000, service_tier="default",
                     reasoning_effort="high"), **fields)


def history(slow, *, models=("m","n"), peers=3, other_slow=0, count=10):
    rows = []
    for m in models:
        for aid in range(1,peers+2):
            cutoff = slow if aid==1 else other_slow
            rows.extend(usage(aid,i,model=m,tt=5001 if i<cutoff else 5000) for i in range(count))
    return sorted(rows, key=lambda x:x["ts"], reverse=True)


class Assessment(unittest.TestCase):
    def score(self, rows, *, changed=0):
        return policy.assess(rows, {1:dict(policy.fresh(0),changed=changed)}, 19, 200)[1]

    def test_exact_5_and_7_and_no_demotion_past_3(self):
        for slow, expected in [(4,[1,2,3]),(5,[2,2,3]),(6,[2,2,3]),(7,[2,3,3])]:
            s=self.score(history(slow))
            self.assertEqual([policy.priority_step(p,s)[0] for p in (1,2,3)], expected)
        self.assertEqual(self.score(history(0))["worst"],0)

    def test_solo_model_and_insufficient_peers_only_observe(self):
        for rows in [history(9,models=("m",)),history(8,peers=2),history(9,count=9),
                     history(8,other_slow=7),history(10,other_slow=10)]:
            self.assertEqual(policy.priority_step(1,self.score(rows))[0],1)
        rows=history(6)
        for row in rows:
            if row["account_id"]!=1:
                row["reasoning_effort"]="medium"
        self.assertEqual(self.score(rows)["behind"],0)

    def test_peer_boundary_and_new_samples(self):
        rows=history(5,peers=4)
        for r in rows:
            if r["account_id"]!=1 and r["ts"]<103+(r["account_id"]%2):
                r["first_token_ms"]=6000
        self.assertEqual(self.score(rows)["behind"],2)  # 50% vs 35%
        self.assertEqual(self.score(rows,changed=105)["behind"],0)
        self.assertEqual(self.score(rows,changed=104)["behind"],2)
        rows[1]["first_token_ms"]=6000
        self.assertEqual(self.score(rows)["behind"],1)

    def test_recovery_is_one_step_and_requires_traffic(self):
        for p in (1,2,3,4):
            self.assertEqual(policy.priority_step(p,self.score(history(2,other_slow=1)))[0],max(1,p-1))
        self.assertEqual(policy.priority_step(2,self.score(history(2,other_slow=0)))[0],2)
        self.assertEqual(policy.priority_step(2,self.score(history(0),changed=108))[0],2)
        self.assertEqual(policy.priority_step(2,self.score(history(3)))[0],2)
        self.assertEqual(policy.priority_step(3,self.score([]))[0],3)

    def test_filter_before_window_and_dedup(self):
        records=history(8)
        for field,value in (("status","error"),("stream",False),("group_id",20),
                            ("first_token_ms",None),("first_token_ms",True),
                            ("first_token_ms",10001),("duration_ms",0),("ts",201)):
            damaged=[dict(r,**{field:value}) if r["account_id"]==1 and r["ts"]==109 else r for r in records]
            self.assertEqual(self.score(damaged)["full"],0)
        dup=history(8,count=9)
        self.assertEqual(self.score(dup+dup)["full"],0)
        self.assertEqual(policy.assess(records,{1:policy.fresh(0)},19,H+120)[1]["full"],0)
        self.assertEqual(self.score(history(2,count=12))["worst"],0)

    def test_tps_warning_min_length_strict_threshold_and_legacy_mode(self):
        rows=[usage(1,i,output_tokens=149 if i<3 else 150) for i in range(10)]
        self.assertFalse(self.score(rows[1:])["warning"])
        s=self.score(rows)
        self.assertEqual((s["low_tps"],s["warning"]),(3,True))
        self.assertEqual(policy.priority_step(4,s)[0],4)
        rows[0]["output_tokens"]=127
        self.assertFalse(self.score(rows)["warning"])
        rows[0]["output_tokens"]=128
        self.assertTrue(self.score(rows)["warning"])
        rows[1]["output_tokens"]=150
        self.assertFalse(self.score(rows)["warning"])

    def test_tps_only_counts_distinct_valid_successes_and_gates_on_latest_batch(self):
        rows = [usage(1,i,output_tokens=128) for i in reversed(range(10))]
        for field,value in (("duration_ms",0),("output_tokens",127),("group_id",20),
                            ("status","error"),("account_id",2),("ts",200)):
            s = self.score([dict(rows[0], **{field:value})]+rows[1:]*2)
            self.assertEqual(s["tps_new"],9)
            self.assertEqual(policy.advance(policy.fresh(0),3,[],210,s,tps=True)[1],3)
        self.assertEqual(self.score(rows,changed=100)["tps_new"],9)
        self.assertEqual(policy.assess(rows,{1:policy.fresh(0)},19,H+110)[1]["tps_new"],0)
        s = self.score(rows)
        self.assertEqual(policy.advance(policy.fresh(0),3,[],210,s,tps=True)[1],4)
        node, p, _ = policy.advance(policy.fresh(0),4,[ev(150)],210,s,tps=True)
        self.assertEqual((p,node["rest"]["kind"],node["rest"]["seconds"]),(4,policy.BREAKER_HIT,72*H))

    def test_conflicting_signals_never_double_step_or_promote_over_bad_ttft_or_tps(self):
        def decide(p, slow, tokens, changed=0):
            rows = [dict(r,output_tokens=tokens) for r in history(slow)]
            s = self.score(rows,changed=changed)
            return policy.advance(policy.fresh(0),p,[],210,s,tps=True)[1]
        self.assertEqual(decide(1,8,128),2)
        self.assertEqual(decide(2,0,128),3)
        self.assertEqual(decide(2,8,150),3)
        self.assertEqual(decide(4,8,150),4)
        self.assertEqual(decide(4,0,150),3)
        self.assertEqual(decide(3,0,127),3)


class Collector(unittest.TestCase):
    def setUp(self):
        self.ts = datetime(2026,1,1,tzinfo=timezone.utc)
        self.at = self.ts.timestamp()
        row = dict(id=1, group_id=19, account_id=8, created_at=self.ts.isoformat())
        self.detail = dict(row, upstream_errors=[
            dict(account_id=7, at_unix_ms=int(1000*self.at), upstream_status_code=503,
                 message=MESSAGE),
            dict(account_id=7, at_unix_ms=int(1000*self.at)+2, upstream_status_code=503,
                 message=MESSAGE),
            dict(account_id=8, upstream_status_code=503, message=MESSAGE),
            dict(account_id=8, upstream_status_code=502, message="server_is_overloaded")])
        self.data = {policy.ERRORS:[row]}
    def read(self,path,params=None):
        if path.endswith('/1'):
            return self.detail
        return dict(items=self.data[path],total=len(self.data[path]),pages=1)

    def sample(self):
        return policy.collect(self.read,self.at,self.at+60,{7:self.at,8:self.at},{19})

    def test_count_parent_once_per_matching_attempt_account_without_usage(self):
        sample = self.sample()
        self.assertEqual([x[2] for x in sample[7]],[policy.BREAKER_HIT])
        self.assertEqual([x[2] for x in sample[8]],[policy.BREAKER_HIT])
        self.assertFalse(policy.collect(self.read,self.at,self.at+60,{8:self.at},{20}))

    def test_status_and_exact_text_must_belong_to_the_same_attempt(self):
        self.detail.update(status_code=503, upstream_status_code=503, upstream_error_message=MESSAGE,
                           upstream_errors=[
                               dict(account_id=7, upstream_status_code=503, message="unavailable"),
                               dict(account_id=7, upstream_status_code=502, message=MESSAGE),
                               dict(account_id=8, upstream_status_code=429, message=MESSAGE),
                               dict(account_id=8, status_code=503, message=MESSAGE)])
        self.assertFalse(self.sample())
        self.detail["upstream_errors"].append(dict(account_id=8, upstream_status_code=503, message=MESSAGE))
        self.assertEqual(list(self.sample()), [8])

    def test_plain_503_code_marker_or_partial_message_is_not_enough(self):
        for text in (None, "", "server_is_overloaded", "Our servers are currently overloaded",
                     MESSAGE[:-1], MESSAGE.lower(), "not " + MESSAGE, MESSAGE + " extra",
                     json.dumps({"metadata":{"message":MESSAGE}}), '{"error":', 503):
            with self.subTest(text=text):
                self.detail["upstream_errors"] = [dict(account_id=7, upstream_status_code=503, message=text)]
                self.assertFalse(self.sample())

    def test_structured_error_and_outer_whitespace(self):
        for field, value in [("message","  " + MESSAGE + "\n"), ("detail",MESSAGE),
                             ("upstream_response_body",json.dumps({"error":{"message":MESSAGE}})),
                             ("detail",json.dumps({"message":MESSAGE})),
                             ("upstream_response_body",{"error":{"message":MESSAGE}})]:
            with self.subTest(field=field):
                event = dict(account_id=7, upstream_status_code="503", **{field:value})
                self.detail["upstream_errors"] = json.dumps([event])
                self.assertEqual(list(self.sample()), [7])

    def test_gateway_status_or_message_cannot_replace_upstream_fields(self):
        self.detail.update(upstream_errors=[], status_code=503, message=MESSAGE, upstream_error_message=MESSAGE)
        self.assertFalse(self.sample())
        self.detail.update(upstream_status_code=503, upstream_error_message="bad gateway")
        self.assertFalse(self.sample())
        self.detail.update(upstream_error_message=MESSAGE)
        self.assertEqual(list(self.sample()), [8])

    def test_historical_overload_rate_still_uses_its_existing_markers(self):
        self.detail["upstream_errors"] = [dict(account_id=7,upstream_status_code=503,message="server_is_overloaded")]
        self.assertTrue(account_monitor._failed_attempts(self.detail, 0, self.at+1)[0][1])
        self.assertFalse(self.sample())

    def test_invalid_detail_cannot_be_coerced_to_a_write(self):
        for changes in (dict(account_id=True), dict(account_id=7.9),
                        dict(upstream_status_code=503.5), dict(at_unix_ms=False)):
            self.detail["upstream_errors"] = [dict(dict(account_id=7, upstream_status_code=503), **changes)]
            with self.assertRaises(ValueError):
                self.sample()

    def test_stalled_account_does_not_replay_other_accounts_old_logs(self):
        cursor = self.at + policy.OVERLAP + 1
        sample = policy.collect(self.read, self.at, cursor+1, {7:cursor, 8:self.at}, {19})
        self.assertNotIn(7, sample)
        self.assertEqual(len(sample[8]), 1)
        sample = policy.collect(self.read, self.at, cursor+1, {8:cursor, 7:self.at}, {19})
        self.assertNotIn(8, sample)
        self.assertEqual(len(sample[7]), 1)

    def test_reject_wrong_id_truncation_and_incomplete_paging(self):
        self.detail["id"]=2
        with self.assertRaises(ValueError):
            self.sample()
        self.detail["id"]=1
        self.detail["upstream_errors"][0]["dropped_earlier_attempts"]=2
        with self.assertRaises(ValueError):
            self.sample()
        with self.assertRaises(ValueError):
            list(policy.pages(lambda *_:dict(items=[],total=1,pages=1),policy.ERRORS,{}))


class Integration(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory)/"ops.sqlite"
        self.tuner = account_tuning.Tuning(account_monitor.ResetCardActions(self.path,"test"))
        self.tm = 1000000
        self.original = dict(platform="openai", type="oauth", schedulable=True, status="active",
                             group_ids=[19], credentials={"model_mapping":{"m":"m"}},
                             priority=1, concurrency=2, expires_at=None)
        self.rows = {aid:dict(self.original,id=aid) for aid in [1,2,3]}
        self.writes=[]
        self.samples={}
        self.enterContext(patch.multiple(app, account_tuner=self.tuner,
            schedule_journal=account_monitor.ScheduleJournal(self.tuner.ledger),
            TUNING_API_KEY="adm_sc_"+"a"*24+"_"+"c"*64,membership_key="full-read-only",
            TUNING_GROUPS={19},TUNING_ACCOUNTS={1},TUNING_READY=True,TUNING_ENABLED=True,
            ACCOUNT_SCHEDULING_ENABLED=True,SCHEDULING_OPERATORS={"operator"},
            SCHEDULING_API_KEY="",AUDIT_PROXY_SECRET="synthetic-proxy-secret-for-tests-only",
            MIN_GROUP_CAPACITY=1,MIN_GROUP_MODEL_CAPACITY=1))
        self.enterContext(patch.object(app.store.rotation,"ensure_storage"))
        self.enterContext(patch.object(app.store.rotation,"recent_failures",{}))
        self.enterContext(patch.object(app.store.rotation,"entries",{}))
        self.enterContext(patch.object(app.EventBackend,"now",side_effect=lambda:self.tm))
        self.enterContext(patch.object(account_monitor,"_config",return_value=("https://invalid.example","key")))
        self.enterContext(patch.object(app,"Client",side_effect=self.client))
        self.collect = policy.collect
        self.enterContext(patch.object(policy,"collect",side_effect=lambda *_:self.samples))
        self.enterContext(patch.object(app.primary_tuning_runtime, "wakeup", app.threading.Event()))
        self.enterContext(patch.object(app.primary_tuning_runtime, "status", dict(app.primary_tuning_runtime.status)))
        state=self.tuner.read()
        state.update(pilot=dict(id=1,group=19,writer=app.writer_ref(),verified_at=self.tm-1,checking=False),
                     paused=False,control_version=0,event_policy={"1":policy.fresh(self.tm)})
        self.tuner.save(state)
        self.assertIn("等待首个",app.tuning_cycle(self.tm))

    def client(self,url,key):
        fixture = self
        class Client:
            def get(self,path,*args,**kwargs):
                if path.endswith('/ops/account-availability'):
                    return {}
                if path.endswith('/accounts'):
                    return dict(data=dict(items=list(fixture.rows.values()),pages=1))
                row = copy.deepcopy(fixture.rows[int(path.split('/')[-1])])
                if key.startswith("adm_sc_"):
                    row.pop("credentials",None)
                return dict(data=row)
            def post(self, path, body):
                fixture.assertEqual(path, "/api/v1/admin/accounts/1/schedulable")
                fixture.assertEqual(set(body), {"schedulable"})
                fixture.rows[1].update(body)
                return dict(code=0)
            def put(self,path,body):
                group = app.active_tuner().read()["pilot"]["group"] if "group_ids" in body else None
                scoped = app.TUNING_GROUP_WRITE_KEYS.get(group)
                fixture.assertEqual(key, scoped or ("adm_sc_"+"a"*24+"_"+"c"*64))
                aid=int(path.split("/")[-1])
                fixture.assertIn(aid,getattr(fixture,"permitted",{1}))
                fixture.assertEqual(path,"/api/v1/admin/accounts/"+str(aid))
                fixture.assertIn("intent", app.active_tuner().read()["event_policy"][str(aid)])
                fixture.assertFalse(set(body)-{"priority","group_ids"})
                fixture.writes.append(body)
                if scoped:
                    if new_group := getattr(fixture, "attach_before_group_write", None):
                        fixture.rows[aid]["group_ids"].append(new_group)
                    other = set(fixture.rows[aid]["group_ids"]) - {group}
                    fixture.rows[aid]["group_ids"] = sorted(other.union(body["group_ids"]))
                else:
                    fixture.rows[aid].update(body)
                return dict(code=0)
        return Client()

    def node(self):
        return self.tuner.read()["event_policy"]["1"]

    def test_manual_priority_restarts_performance_samples_but_keeps_breaker_cursor(self):
        original = self.node()
        ref = app.priority_reference(self.tuner.read(), 1, 1)
        self.tm += 13
        status, result = app.manual_priority(1, 1, 4, ref, "operator")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["priority"], 4)
        self.assertEqual(self.writes, [{"priority": 4}])
        self.assertEqual(self.node()["cursor"], original["cursor"])
        for key in ("changed", "ttft_since", "tps_since"):
            self.assertEqual(self.node()[key], self.tm)
        self.assertEqual(app.manual_priority(1, 1, 4, ref, "operator")[0], 409)
        self.assertEqual(app.manual_priority(1, 4, 1, result["priority_ref"], "operator")[0], 200)
        self.assertEqual(app.manual_priority(1, 1, 4, ref, "operator")[0], 409)
        self.assertEqual(self.writes, [{"priority": 4}, {"priority": 1}])
        self.cycle(ev(original["cursor"]+1))
        self.assertEqual(self.writes[-1], {"group_ids":[]})
        self.assertIsNone(app.priority_reference(self.tuner.read(), 1, 1))

    def test_manual_priority_denies_changed_scope_capacity_and_stale_values(self):
        state = self.tuner.read()
        ref = app.priority_reference(state, 1, 1)
        self.assertEqual(app.manual_priority(1, 1, 3, ref, "viewer")[0], 403)
        for invalid in (0, 1, 5, True, "2", 2.0):
            self.assertEqual(app.manual_priority(1, 1, invalid, ref, "operator")[0], 400)
        self.rows[1]["priority"] = 2
        status, result = app.manual_priority(1, 1, 3, ref, "operator")
        self.assertEqual((status, result["priority"]), (409, 2))
        self.rows[1].update(priority=1, group_ids=[19,20])
        self.assertEqual(app.manual_priority(1, 1, 3, ref, "operator")[0], 409)
        self.rows[1]["group_ids"] = [19]
        self.rows[2]["schedulable"] = False
        self.assertEqual(app.manual_priority(1, 1, 3, ref, "operator")[0], 409)
        for field in ("intent", "rest", "deferred"):
            altered = copy.deepcopy(state)
            altered["event_policy"]["1"][field] = {"kind":policy.BREAKER_HIT}
            self.assertIsNone(app.priority_reference(altered, 1, 1))
        self.tuner.hold(1)
        self.assertEqual(app.manual_priority(1, 1, 3, ref, "operator")[0], 409)
        self.assertFalse(self.writes)

    def test_manual_priority_lost_reply_only_reconciles_never_resends(self):
        ref = app.priority_reference(self.tuner.read(), 1, 1)
        with patch.object(app.EventBackend, "matches", side_effect=[True, False]):
            self.assertEqual(app.manual_priority(1, 1, 3, ref, "operator")[0], 502)
        self.assertIn("intent", self.node())
        self.assertEqual(app.manual_priority(1, 1, 3, ref, "operator")[0], 409)
        self.cycle()
        self.assertEqual(self.writes, [{"priority":3}])
        self.assertNotIn("intent", self.node())
        entry, = self.tuner.journal(1, priority_only=True)["rows"]
        self.assertTrue(entry["manual"])
        self.assertEqual(entry["actor"], "operator")
        self.assertIn("verified_at", entry)

    def cycle(self,*records,wait=70):
        self.samples={1:list(records)}
        self.tm += wait
        return app.tuning_cycle(self.tm)

    def test_remove_restore_restart_recurrence_and_no_concurrency_writes(self):
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes,[{"group_ids":[]}])
        self.assertEqual(self.node()["rest"]["until"],self.tm+3*D)
        self.cycle(wait=3*D-1)
        self.assertEqual(len(self.writes),1)
        with patch.object(app,"account_tuner",account_tuning.Tuning(account_monitor.ResetCardActions(self.path,"test"))):
            self.cycle(wait=1)
        self.assertEqual(self.writes[-1],{"group_ids":[19]})
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes[-1],{"group_ids":[]})
        self.assertEqual(len(self.writes),3)
        self.assertTrue(all(x["verified_at"] for x in self.tuner.journal(1)["rows"]))

    def test_manual_return_is_single_use_audited_and_does_not_resume_a_paused_policy(self):
        self.cycle(ev(self.tm+1))
        self.assertEqual(app.tuning_controls("operator")["resting_count"],1)
        self.assertFalse(app.tuning_controls("operator")["unconfirmed"])
        self.assertNotIn("resting_count",app.tuning_controls("viewer"))
        before = self.tuner.read()
        rest = app.breaker_status(before, {}, True)[0]
        self.assertEqual((rest["phase"], rest["started_at"], rest["until"]), ("resting", self.tm, self.tm+3*D))
        self.assertEqual(app.breaker_status(before, {}, False), [])
        self.assertNotIn("return_ref", app.breaker_status(before, {"1":"A"}, False)[0])
        self.assertFalse(app.change_tuning(False,0,"operator",1))
        self.assertTrue(app.manual_return(1, rest["return_ref"], "operator"))
        ref = app.return_reference(self.tuner.read(), 1)
        self.assertTrue(app.manual_return(1, ref, "viewer"))
        with patch.multiple(app, AUDIT_PROXY_SECRET="", SCHEDULING_OPERATORS={"operator","@local"},
                            REMOTE_BIND_REQUIRES_OPERATOR=False):
            self.assertTrue(app.manual_return(1, ref, "本机操作（未识别个人）"))
        self.assertTrue(app.manual_return(2, ref, "operator"))
        self.assertFalse(app.manual_return(1, ref, "operator"))
        self.assertTrue(app.manual_return(1, ref, "operator"))
        self.assertEqual(self.writes, [{"group_ids":[]}, {"group_ids":[19]}])
        self.assertTrue(self.tuner.read()["paused"])
        self.assertEqual(app.breaker_status(self.tuner.read(), {}, True), [])
        rows = self.tuner.journal(1, membership_only=True)["rows"]
        self.assertEqual([r["action"] for r in rows], ["return","remove"])
        self.assertTrue(rows[0]["manual"])
        self.assertEqual(rows[0]["actor"], "operator")
        self.assertEqual(rows[0]["scheduled_return"], rows[1]["rest_until"])
        self.assertEqual(rows[1]["original_group"],19)
        self.assertEqual(rows[0]["verified_at"],self.tm)
        self.assertEqual(self.tuner.journal(1, priority_only=True)["total"],0)

    def test_manual_return_rechecks_scope_membership_pause_and_acknowledgement(self):
        self.cycle(ev(self.tm+1))
        ref = app.return_reference(self.tuner.read(), 1)
        self.rows[1]["group_ids"] = [20]
        self.assertTrue(app.manual_return(1, ref, "operator"))
        self.rows[1]["group_ids"] = []
        with patch.object(app,"TUNING_GROUPS",{20}):
            self.assertTrue(app.manual_return(1, ref, "operator"))
        with patch.object(app,"TUNING_ACCOUNTS",{2}):
            self.assertTrue(app.manual_return(1, ref, "operator"))
        with patch.object(app.EventBackend,"apply",side_effect=app.APIError("lost")) as write:
            with self.assertRaises(app.APIError):
                app.manual_return(1, ref, "operator")
            self.assertTrue(app.manual_return(1, ref, "operator"))
            self.cycle()
            write.assert_called_once()
        entry = app.breaker_status(self.tuner.read(),{"1":"A"},True)[0]
        self.assertEqual(entry["phase"],"returning")
        self.assertNotIn("return_ref",entry)
        self.rows[1]["group_ids"] = [19]
        self.cycle()
        self.assertNotIn("rest",self.node())
        self.cycle(ev(self.tm+1))
        self.assertTrue(app.manual_return(1, ref, "operator"))
        self.assertEqual(self.writes, [{"group_ids":[]},{"group_ids":[]}])

    def test_manual_return_not_offered_for_deferred_removal_or_unconfirmed_write(self):
        self.rows[3]["group_ids"]=[20]
        self.cycle(ev(self.tm+1))
        waiting=app.breaker_status(self.tuner.read(), {}, True)[0]
        self.assertEqual(waiting["phase"], "waiting")
        self.assertIsNone(waiting["until"])
        self.assertNotIn("return_ref",waiting)
        old = self.tuner.read()
        old["event_policy"]["1"]["deferred"]["kind"] = "upstream503"
        self.assertEqual(app.breaker_status(old, {}, True), [])
        self.rows[3]["group_ids"]=[19]
        with patch.object(app.EventBackend,"apply",side_effect=app.APIError("lost")):
            self.cycle()
        self.assertEqual(app.breaker_status(self.tuner.read(), {}, True)[0]["phase"],"removing")
        self.assertIsNone(app.return_reference(self.tuner.read(),1))
        self.assertFalse(self.writes)

    def test_synced_usage_adjusts_only_priority_and_never_reuses_an_old_window(self):
        snapshot = dict(sources={"usage": {"state":"ok"}}, usage_history={"state":"ok"}, usage_logs=[])
        cursors = {"usage":0}
        self.enterContext(patch.multiple(app.store, value=snapshot, source_cursors=cursors))

        def batch(slow):
            snapshot["usage_logs"] = [dict(r,ts=self.tm+r["ts"]-99,request_id=f"{self.tm}/{r['request_id']}")
                                      for r in history(slow)] + snapshot["usage_logs"]
            cursors["usage"] = self.tm + 180

        batch(5)
        snapshot["usage_history"]["state"]="loading"
        self.cycle(wait=180)
        self.assertFalse(self.writes)
        snapshot["usage_history"]["state"]="ok"
        self.cycle(wait=10)
        self.assertEqual(self.writes,[{"priority":2}])
        self.assertNotIn("request_id",str(self.node()))
        self.assertNotIn("reasoning_effort",str(self.node()))
        cursors["usage"]=self.tm+180
        self.cycle(wait=180)
        self.assertEqual(len(self.writes),1)
        batch(7)
        self.cycle(wait=180)
        batch(0)
        self.cycle(wait=180)
        self.assertEqual(self.writes,[{"priority":2},{"priority":3},{"priority":2}])
        snapshot["sources"]["usage"]["state"]="error"
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes[-1],{"group_ids":[]})

    def test_upgraded_rest_recovers_but_does_not_activate_a_new_policy(self):
        self.cycle(ev(self.tm+1))
        state=self.tuner.read()
        state["event_policy"]["1"].pop("policy")
        self.tuner.save(state)
        self.cycle(wait=3*D)
        self.assertEqual(self.rows[1]["group_ids"],[19])
        self.assertIn("策略已变更",self.cycle(ev(self.tm+1)))
        self.assertFalse(app.tuning_controls("operator")["active"])
        self.assertEqual(len(self.writes),2)
        with patch.object(app.time,"time",side_effect=lambda:self.tm):
            self.assertFalse(app.change_tuning(False,0,"operator",1))
            self.assertFalse(app.change_tuning(True,1,"operator",1))
        self.assertTrue(app.tuning_controls("operator")["active"])
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes[-1],{"group_ids":[]})

    def test_legacy_tps_warning_never_removes_even_at_priority_four(self):
        self.rows[1]["priority"]=4
        score=policy.assess([usage(1,i,output_tokens=130) for i in range(10)],{1:policy.fresh(0)},19,200)
        with patch.object(app, "policy_scores", return_value=score):
            self.cycle()
        self.assertTrue(self.tuner.read()["accounts"]["1"]["score"]["warning"])
        self.cycle(wait=2*H)
        self.assertFalse(self.writes)

    def tps_feed(self, *, ttft=False, breaker=False):
        self.enterContext(patch.object(app.time, "time", side_effect=lambda:self.tm))
        self.snapshot = dict(sources={"usage":{"state":"ok"}}, usage_history={"state":"ok"}, usage_logs=[])
        self.enterContext(patch.multiple(app.store, value=self.snapshot, source_cursors={"usage":self.tm+D}))
        self.tps_switch(True, ttft=ttft, breaker=breaker)

    def tps_switch(self, on, *, ttft=False, breaker=False):
        s = self.tuner.read()
        self.assertFalse(app.change_rules(19,s["control_version"],"operator",app.writer_ref(),
                                         list(app.selected_accounts(s["pilot"])),dict(ttft=ttft,breaker=breaker,tps=on)))

    def tps_rows(self, slow, *, aid=1, count=10):
        self.snapshot["usage_logs"][:0] = [
            usage(aid, self.tm+i, ts=self.tm+i+1, output_tokens=128 if i<slow else 150)
            for i in reversed(range(count))]

    def test_tps_steps_down_rests_exactly_ten_minutes_then_recovers_on_new_traffic(self):
        self.tps_feed()
        with patch.object(app, "policy_logs", side_effect=AssertionError("503 disabled")):
            for rank in (2,3,4):
                self.tps_rows(3)
                self.assertFalse(self.cycle(wait=180))
                self.assertEqual(self.writes[-1],{"priority":rank})
                self.cycle(wait=180)
                self.assertEqual(len(self.writes),rank-1)
            self.tps_rows(3,count=9)
            self.cycle(wait=180)
            self.assertEqual(self.node()["score"]["tps_new"],9)
            self.assertEqual(len(self.writes),3)
            self.tps_rows(0,count=1)
            self.cycle(wait=180)
        self.assertEqual(self.writes[-1],{"group_ids":[]})
        rest=app.breaker_status(self.tuner.read(),{},True)[0]
        self.assertEqual((rest["rest_kind"],rest["started_at"],rest["until"]),(policy.TPS_REST,self.tm,self.tm+600))
        self.tps_switch(False)
        with patch.object(app,"account_tuner",account_tuning.Tuning(self.tuner.ledger)):
            self.cycle(wait=599)
            self.assertEqual(self.rows[1]["group_ids"],[])
            self.cycle(wait=1)
        self.assertEqual(self.writes[-1],{"group_ids":[19]})
        self.assertEqual(self.rows[1]["priority"],4)
        self.tps_switch(True)
        self.cycle(wait=180)
        self.assertEqual(self.node()["score"]["tps_new"],0)
        self.tps_rows(2)
        self.cycle(wait=180)
        self.assertEqual(len(self.writes),5)
        for rank in (3,2,1,1):
            self.tps_rows(1)
            self.cycle(wait=180)
            self.assertEqual(self.rows[1]["priority"],rank)
        self.assertEqual(self.writes,[{"priority":2},{"priority":3},{"priority":4},{"group_ids":[]},
                                      {"group_ids":[19]},{"priority":3},{"priority":2},{"priority":1}])
        journal = self.tuner.journal(1,priority_only=True)["rows"]
        self.assertEqual(len(journal),6)
        self.assertTrue(all(r["rule"]=="tps" and r["verified_at"] and "/10" in r["reason"] for r in journal))
        self.assertEqual([r["low_tps"] for r in journal],[1,1,1,3,3,3])
        self.assertTrue(all(r["sample_at"] < r["verified_at"] for r in journal))
        self.assertNotIn("request_id",str(self.node()))
        membership = self.tuner.journal(1,membership_only=True)["rows"]
        self.assertEqual([r["rest_kind"] for r in membership],[policy.TPS_REST]*2)
        self.assertEqual(membership[0]["verified_at"],membership[1]["rest_until"])

    def test_tps_neutral_batch_is_consumed_and_toggle_never_replays_old_samples(self):
        self.tps_feed(ttft=True)
        self.rows[1]["priority"]=3
        self.tps_rows(2)
        self.cycle(wait=180)
        self.tps_rows(2,count=2)
        self.cycle(wait=180)
        self.assertEqual(self.node()["score"]["tps_new"],2)
        self.tps_switch(False)
        self.tps_rows(10)
        self.cycle(wait=180)
        self.assertTrue(self.node()["score"]["warning"])
        self.tps_switch(True)
        self.cycle(wait=180)
        self.assertFalse(self.writes)
        self.tps_rows(3)
        self.snapshot["usage_history"]["state"]="loading"
        self.cycle(wait=180)
        self.assertFalse(self.writes)
        self.snapshot["usage_history"]["state"]="ok"
        self.cycle()
        self.assertEqual(self.writes,[{"priority":4}])

    def test_tps_lost_receipt_starts_timer_at_readback_and_allows_single_manual_return(self):
        self.tps_feed()
        self.rows[1]["priority"]=4
        self.tps_rows(10)
        original = app.EventBackend.apply
        def lost(backend,*args):
            original(backend,*args)
            raise app.APIError("lost")
        with patch.object(app.EventBackend,"apply",lost):
            self.assertTrue(self.cycle(wait=180))
        self.assertIsNone(app.return_reference(self.tuner.read(),1))
        self.tps_switch(False)
        self.cycle(wait=90)
        self.assertEqual(self.node()["rest"]["until"],self.tm+600)
        ref = app.return_reference(self.tuner.read(),1)
        self.assertTrue(app.manual_return(1,ref,"viewer"))
        self.assertFalse(app.manual_return(1,ref,"operator"))
        self.assertTrue(app.manual_return(1,ref,"operator"))
        self.assertEqual(self.writes,[{"group_ids":[]},{"group_ids":[19]}])

    def test_tps_and_503_on_same_account_only_trigger_long_rest(self):
        self.tps_feed(ttft=True,breaker=True)
        self.rows[1]["priority"]=4
        self.tps_rows(10)
        self.cycle(ev(self.tm+1),wait=180)
        self.assertEqual(self.writes,[{"group_ids":[]}])
        self.assertEqual(self.node()["rest"]["until"],self.tm+72*H)

    def test_same_cycle_tps_and_503_failures_cannot_back_each_other_up(self):
        self.enroll_all(3)
        self.tps_feed(breaker=True)
        self.rows[2]["priority"]=4
        self.tps_rows(10,aid=2)
        self.assertIn("备用容量不足",self.cycle(ev(self.tm+1),wait=180))
        self.assertFalse(self.writes)
        nodes = self.tuner.read()["event_policy"]
        self.assertTrue(policy.pending_overload(nodes["1"]))
        self.assertNotIn("deferred",nodes["2"])
        self.assertIn("备用容量不足",self.cycle(wait=10))
        self.assertIn("备用容量不足",self.cycle(wait=180))
        self.assertFalse(self.writes)
        self.rows[4]=dict(self.original,id=4)
        self.cycle(wait=180)
        self.assertEqual(self.writes,[{"group_ids":[]}])
        self.assertEqual(self.rows[2]["group_ids"],[19])

    def test_blocked_tps_demotion_needs_new_samples_and_does_not_stall_503_forever(self):
        self.enroll_all(3)
        self.tps_feed(breaker=True)
        self.tps_rows(3,aid=2)
        self.assertIn("备用容量不足",self.cycle(ev(self.tm+1),wait=180))
        self.assertFalse(self.writes)
        self.cycle(wait=10)
        self.assertFalse(self.writes)
        self.tps_rows(2,aid=2)
        self.cycle(wait=180)
        self.assertEqual(self.writes,[{"group_ids":[]}])
        self.assertEqual(self.rows[2]["priority"],1)
        self.assertFalse(policy.slow_backup({"tps_slow_at":self.tm-H},None,self.tm))

    def test_sampling_error_does_not_delay_confirmed_breaker(self):
        self.tps_feed(ttft=True,breaker=True)
        with patch.object(app,"policy_scores",side_effect=ValueError("malformed")):
            self.assertIn("采样异常",self.cycle(ev(self.tm+1)))
        self.assertEqual(self.writes,[{"group_ids":[]}])
        self.assertEqual(self.node()["rest"]["until"],self.tm+72*H)

    def test_new_production_member_can_tune_and_return_without_roster_loss(self):
        self.start_group(4)
        self.tps_feed()
        self.tps_rows(10,aid=5)
        self.tm+=180
        self.rows[5]=dict(self.original,id=5,priority=3)
        app.sync_roster()
        self.cycle(wait=180)
        self.assertFalse(self.writes)
        for _ in range(2):
            self.tps_rows(4,aid=5)
            self.cycle(wait=180)
        self.assertEqual(self.writes,[{"priority":4},{"group_ids":[]}])
        app.sync_roster()
        self.assertIn(5,self.tuner.read()["pilot"]["members"])
        self.cycle(wait=600)
        self.assertEqual(self.rows[5]["group_ids"],[19])

    def test_manual_pause_does_not_count_an_unhealthy_or_unsettled_backup(self):
        self.enroll_all(2)
        state = self.tuner.read()
        state["rules"]["tps"] = True
        with patch.object(app, "API_KEY", "full-read-only"), \
                patch.object(app, "begin_schedule_change", return_value=None) as reserve:
            for evidence in (dict(tps_slow_at=self.tm-1), dict(deferred=dict(kind=policy.BREAKER_HIT, at=self.tm)),
                             dict(intent=dict(action="remove")), dict(rest=dict(groups=[19]))):
                with self.subTest(evidence=evidence):
                    state["event_policy"]["2"] = dict(policy.fresh(self.tm), **evidence)
                    self.tuner.save(state)
                    status, result = app.account_schedule(1, "operator", expected=True, desired=False)
                    self.assertEqual((status, result["outcome"]), (409, "not_sent"))
                    reserve.assert_not_called()
            state["event_policy"]["2"] = dict(policy.fresh(self.tm), tps_slow_at=self.tm-H)
            self.tuner.save(state)
            app.account_schedule(1, "operator", expected=True, desired=False)
            reserve.assert_called_once()

    def extra_group_schedule(self):
        self.clear_pilot()
        runtime = app.TuningRuntime(20)
        runtime.tuner = account_tuning.Tuning(self.tuner.ledger, 20)
        self.enterContext(patch.multiple(app, extra_tuning_runtimes={20: runtime}, TUNING_ALL=True,
                                         TUNING_ACCOUNTS=frozenset(), API_KEY="full-read-only",
                                         SCHEDULING_API_KEY="adm_sc_site_schedule",
                                         MANUAL_REST_ENABLED=True, MANUAL_PRIORITY_ENABLED=True))
        self.enterContext(patch.object(app.time, "time", side_effect=lambda: self.tm))
        for row in self.rows.values():
            row.update(group_ids=[20], updated_at="2026-12-20T01:00:00Z")
        state = runtime.tuner.read()
        state.update(paused=False, control_version=1, rules=dict(ttft=True, tps=True, breaker=True),
                     pilot=dict(id=1, members=[1, 2, 3], group=20, confirmed_at=self.tm, writer=app.writer_ref(),
                                auto_enroll=True, approved_by="operator"),
                     event_policy={str(i): policy.fresh(self.tm) for i in self.rows})
        runtime.tuner.save(state)

        def client(url, key):
            stub = self.client(url, key)
            read = stub.get

            def get(*args, **kwargs):
                result = read(*args, **kwargs)
                data = result.get("data", {})
                if key == app.TUNING_API_KEY and data.get("type", "oauth") != "oauth":
                    raise app.APIError("outside OAuth scope", status=403)
                limited = key == app.SCHEDULING_API_KEY and getattr(self, "limited_writer", False)
                if "group_ids" in data and (key == app.TUNING_API_KEY or limited):
                    data["group_ids"] = [i for i in data["group_ids"] if i == 20]
                return result

            def write(path, body):
                self.assertEqual(key, app.SCHEDULING_API_KEY)
                self.writes.append(body)
                self.rows[1].update(body, updated_at="2026-12-20T01:01:00Z")
                return {"code": 0}

            stub.get = get
            stub.post = stub.put = write
            return stub

        self.enterContext(patch.object(app, "Client", side_effect=client))
        return runtime.tuner

    def change_site_account(self, fn):
        code, inspected = fn(1, "operator", {"action": "inspect"})
        self.assertEqual(code, 200)
        change = (dict(action="change", priority=3) if fn == app.site_priority
                  else dict(action="start", minutes=1, reason="test"))
        return fn(1, "operator", dict(change, ref=inspected["ref"]))

    def test_extra_group_deferred_target_blocks_site_priority_and_timed_pause(self):
        extra = self.extra_group_schedule()
        state = extra.read()
        state["event_policy"]["1"]["deferred"] = dict(kind=policy.BREAKER_HIT, at=self.tm)
        extra.save(state)
        for fn in (app.site_priority, app.manual_rest):
            with self.subTest(fn=fn.__name__):
                self.assertEqual(self.change_site_account(fn)[0], 409)
                self.assertEqual(extra.read(), state)
                self.assertFalse(self.writes)

    def test_site_priority_excludes_extra_group_failures_from_capacity(self):
        extra = self.extra_group_schedule()
        state = extra.read()
        for issue in (dict(deferred=dict(kind=policy.BREAKER_HIT, at=self.tm)),
                      dict(tps_slow_at=self.tm), dict(intent={"action": "adjust"})):
            with self.subTest(issue=issue):
                state["event_policy"]["2"] = dict(policy.fresh(self.tm), **issue)
                extra.save(state)
                self.assertEqual(self.change_site_account(app.site_priority)[0], 409)
                self.assertFalse(self.writes)
        self.rows[4] = dict(self.rows[3], id=4)
        self.assertEqual(self.change_site_account(app.site_priority)[0], 200)
        self.assertEqual(self.writes, [{"priority": 3}])
        self.assertEqual(extra.read()["holds"], [1])
        self.assertFalse(self.tuner.read()["holds"])

    def test_shared_timed_and_plain_pause_use_complete_scheduling_scope(self):
        self.extra_group_schedule()
        for row in self.rows.values():
            row["group_ids"] = [20, 21]

        def pause():
            return app.account_schedule(1, "operator", expected=True, desired=False)

        with patch.object(app, "SCHEDULING_API_KEY", ""):
            self.assertEqual(pause()[0], 409)
        self.limited_writer = True
        self.assertEqual(pause()[0], 409)
        self.limited_writer = False
        self.rows[2]["group_ids"] = self.rows[3]["group_ids"] = [20]
        self.assertEqual(pause()[0], 409)
        self.assertEqual(self.change_site_account(app.manual_rest)[0], 409)
        self.assertFalse(self.writes)
        self.rows[3]["group_ids"] = [21]
        self.assertEqual(self.change_site_account(app.manual_rest)[1]["outcome"], "resting")
        self.tm += 61
        app.manual_rest_cycle(self.tm)
        self.assertEqual(pause()[0], 200)
        self.assertEqual(self.writes, [{"schedulable": False}, {"schedulable": True}, {"schedulable": False}])

    def test_pending_site_changes_are_not_automatic_backups(self):
        with patch.multiple(app, MANUAL_PRIORITY_ENABLED=True, MANUAL_REST_ENABLED=True):
            for field in ("manual_priorities", "manual_rests"):
                with self.subTest(field=field):
                    state = self.tuner.read()
                    state.pop("manual_priorities", None)
                    state[field] = {"2": {"id": "a" * 32}}
                    self.tuner.save(state)
                    self.assertIn("备用容量不足", self.cycle(ev(self.tm + 1)))
                    self.assertFalse(self.writes)
            self.rows[4] = dict(self.original, id=4)
            self.cycle()
            self.assertEqual(self.writes, [{"group_ids": []}])

    def test_site_pause_outside_oauth_scope_still_requires_healthy_backups(self):
        self.extra_group_schedule()
        for row in self.rows.values():
            row["type"] = "apikey"
        self.rows[2]["schedulable"] = self.rows[3]["schedulable"] = False
        self.assertEqual(self.change_site_account(app.manual_rest)[0], 409)
        self.assertFalse(self.writes)
        self.rows[3]["schedulable"] = True
        self.assertEqual(self.change_site_account(app.manual_rest)[1]["outcome"], "resting")
        self.assertEqual(self.writes, [{"schedulable": False}])

    def test_site_capacity_rechecks_model_destinations(self):
        self.extra_group_schedule()
        for fn in (app.site_priority, app.manual_rest):
            with self.subTest(fn=fn.__name__):
                self.rows[1]["credentials"] = {"model_mapping": {"m": "m"}}

                def changed(*args, **kwargs):
                    self.rows[1]["credentials"] = {"model_mapping": {"m": "new-destination"}}
                    return True

                with patch.object(app.TuningBackend, "backups", side_effect=changed):
                    self.assertEqual(self.change_site_account(fn)[0], 409)
                self.assertFalse(self.writes)

    def test_timed_pause_does_not_submit_after_late_admin_change(self):
        self.extra_group_schedule()
        read = app.read_schedule

        def changed(*args):
            self.rows[1].update(priority=9, updated_at="2026-12-20T02:00:00Z")
            return read(*args)

        with patch.object(app, "read_schedule", side_effect=changed):
            code, result = self.change_site_account(app.manual_rest)
        self.assertEqual((code, result.get("outcome")), (409, "not_sent"))
        self.assertFalse(self.writes)
        self.assertFalse(self.tuner.read().get("manual_rests"))
        self.assertIsNone(app.schedule_journal.pending(1))

    def test_timed_resume_rechecks_before_journaling_and_keeps_review(self):
        self.extra_group_schedule()
        self.assertEqual(self.change_site_account(app.manual_rest)[1]["outcome"], "resting")
        self.tm += 61
        begin = app.begin_schedule_change

        def changed(*args, **kwargs):
            self.rows[1].update(group_ids=[25], priority=9, updated_at="2026-12-20T02:00:00Z")
            return begin(*args, **kwargs)

        with patch.object(app, "begin_schedule_change", side_effect=changed):
            app.manual_rest_cycle(self.tm)
        app.manual_rest_cycle(self.tm + 60)
        self.assertEqual(self.writes, [{"schedulable": False}])
        self.assertFalse(self.rows[1]["schedulable"])
        self.assertEqual(self.tuner.read()["manual_rests"]["1"]["phase"], "review")
        self.assertIsNone(app.schedule_journal.pending(1))

    def test_operator_must_be_able_to_pause_policy(self):
        for settings in ({"ACCOUNT_SCHEDULING_ENABLED":False}, {"SCHEDULING_OPERATORS":set()},
                         {"SCHEDULING_OPERATORS":{"@local"}}, {"SCHEDULING_API_KEY":"wrong-key-type"},
                         {"AUDIT_PROXY_SECRET":"too-short"}, {"SCHEDULING_OPERATORS":{"x"*121}},
                         {"AUDIT_PROXY_SECRET":"", "SCHEDULING_OPERATORS":{"@local","operator"},
                          "REMOTE_BIND_REQUIRES_OPERATOR":False}):
            with patch.multiple(app, **settings):
                self.assertIn("授权操作员",self.cycle(ev(self.tm+1), ev(self.tm+2)))
                self.assertFalse(app.tuning_controls("operator")["can_control"])
        self.assertFalse(self.writes)

    def test_read_without_group_omitted_and_readd_when_permitted(self):
        self.cycle(ev(self.tm+1),ev(self.tm+2))
        del self.rows[1]["group_ids"]
        self.cycle(wait=3*D)
        self.assertEqual(self.writes[-1],{"group_ids":[19]})
        self.assertNotIn("rest",self.node())

    def test_never_write_to_an_out_of_range_priority_or_unverified_model(self):
        self.rows[1]["priority"]=0
        self.assertTrue(self.cycle(ev(self.tm+1)))
        self.rows[1].update(priority=1,credentials={"model_mapping":{"*":"*"}})
        self.assertTrue(self.cycle(ev(self.tm+1),ev(self.tm+2)))
        self.assertFalse(self.writes)

    def test_manual_drift_or_shrunk_scope_never_overwritten(self):
        self.cycle(ev(self.tm+1),ev(self.tm+2))
        with patch.object(app,"TUNING_GROUPS",{20}):
            controls = app.tuning_controls("operator")
            self.assertTrue(controls["master_on"])
            self.assertFalse(controls["active"])
            self.assertTrue(self.cycle(wait=3*D))
        self.rows[1]["group_ids"]=[20]
        self.assertTrue(self.cycle())
        self.assertEqual(len(self.writes),1)

    def test_capacity_and_pending_operator_block_write(self):
        self.rows[3]["group_ids"]=[20]
        self.assertTrue(self.cycle(ev(self.tm+1),ev(self.tm+2)))
        self.rows[3]["group_ids"]=[19]
        app.schedule_journal.begin(1,"pending",False)
        self.assertTrue(self.cycle(ev(self.tm+1)))
        self.assertFalse(self.writes)

    def test_unknown_outcome_is_checked_without_resend(self):
        with patch.object(app.EventBackend,"apply",side_effect=app.APIError("unknown")) as write:
            self.assertTrue(self.cycle(ev(self.tm+1),ev(self.tm+2)))
            self.assertTrue(app.tuning_controls("operator")["unconfirmed"])
            self.assertTrue(self.cycle())
            write.assert_called_once()
        self.rows[1].update(group_ids=[])
        self.cycle()
        self.assertIn("rest",self.node())
        self.assertNotIn("intent",self.node())
        self.assertFalse(self.writes)

    def test_ambiguous_removal_cannot_be_settled_outside_original_scope(self):
        with patch.object(app.EventBackend,"apply",side_effect=app.APIError("unknown")):
            self.cycle(ev(self.tm+1),ev(self.tm+2))
        tid = self.node()["intent"]["id"]
        self.rows[1].update(group_ids=[])
        with patch.object(app,"TUNING_GROUPS",{20}):
            self.assertTrue(self.cycle())
            self.assertFalse(policy.reconcile(self.tuner,app.EventBackend(),1,tid,"operator"))
            self.assertIn("intent",self.node())

    def test_confirm_unapplied_requires_matching_ref_and_holds_account(self):
        with patch.object(app.EventBackend,"apply",side_effect=app.APIError("unknown")):
            self.cycle(ev(self.tm+1))
        tid=policy.ticket(self.tuner.read(),{1})["operation_id"]
        self.assertFalse(policy.reconcile(self.tuner,app.EventBackend(),1,"stale","operator"))
        self.assertTrue(policy.reconcile(self.tuner,app.EventBackend(),1,tid,"operator"))
        self.assertEqual(self.tuner.read()["holds"],[1])
        self.cycle(ev(self.tm+1))
        self.assertFalse(self.writes)

    def test_pause_and_legacy_mode_exclusion(self):
        self.cycle(ev(self.tm+1),ev(self.tm+2))
        self.tuner.set_running(False,0,"user")
        self.assertIn("暂停",self.cycle(wait=3*D))
        self.tuner.set_running(True,1,"user")
        with patch.object(app,"TUNING_API_KEY","adm_sc_other"):
            self.assertIn("授权变化",self.cycle())
        self.assertEqual(len(self.writes),1)
        self.cycle()
        self.assertEqual(len(self.writes),2)

    def test_unverified_old_503_queue_cannot_remove_after_upgrade(self):
        state=self.tuner.read()
        state["event_policy"]["1"]["deferred"]=dict(kind="upstream503",at=self.tm,seconds=72*H,groups=[19])
        state["accounts"]["1"]=dict(waiting_503=True,reason="503 移组等待复核 · 备用容量不足")
        self.tuner.save(state)
        self.cycle()
        self.assertFalse(self.writes)
        self.assertNotIn("deferred",self.node())
        summary=self.tuner.read()["accounts"]["1"]
        self.assertFalse(summary["waiting_503"])
        self.assertNotIn("等待复核",summary.get("reason",""))
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes,[{"group_ids":[]}])

    def test_existing_503_rest_keeps_its_original_return_deadline(self):
        self.cycle(ev(self.tm+1))
        state=self.tuner.read()
        state["event_policy"]["1"]["rest"]["kind"]="upstream503"
        self.tuner.save(state)
        self.cycle(wait=72*H-1)
        self.assertEqual(self.writes,[{"group_ids":[]}])
        self.cycle(wait=1)
        self.assertEqual(self.writes[-1],{"group_ids":[19]})

    def test_external_return_to_original_group_is_verified_without_another_write(self):
        self.cycle(ev(self.tm+1))
        rest = self.node()["rest"].copy()
        self.rows[1]["group_ids"] = [19]
        self.cycle(wait=72*H-1)
        self.assertEqual(self.node()["rest"], rest)
        self.assertEqual(self.cycle(wait=1), "")
        self.assertNotIn("rest", self.node())
        self.cycle()
        self.assertEqual(self.writes, [{"group_ids":[]}])
        _, result = self.tuner.rest_history(1, policy.RETURNABLE_RESTS)
        row, = result["rows"]
        self.assertIs(row["external"], True)
        self.assertEqual((row["original_group"], row["scheduled_return"], row["rest_started_at"], row["verified_at"]),
                         (19, rest["until"], rest["started_at"], rest["until"]))

    def test_external_return_does_not_clear_rest_on_another_group_or_failed_readback(self):
        self.cycle(ev(self.tm+1))
        rest = self.node()["rest"].copy()
        for fields in (dict(group_ids=[19,20]), dict(group_ids=[19], schedulable=None),
                       dict(group_ids=[20], schedulable=True)):
            self.rows[1].update(fields)
            self.assertTrue(self.cycle(wait=72*H))
            self.assertEqual(self.node()["rest"], rest)
        self.assertEqual(self.writes, [{"group_ids":[]}])

    def test_unknown_removal_defers_and_rechecks(self):
        state=self.tuner.read()
        state["event_policy"]["2"]=dict(policy.fresh(self.tm),intent={"action":"remove"})
        self.tuner.save(state)
        self.assertIn("回执",self.cycle(ev(self.tm+1),ev(self.tm+2)))
        self.assertFalse(self.writes)
        self.assertIn("deferred",self.node())
        state=self.tuner.read()
        del state["event_policy"]["2"]
        self.tuner.save(state)
        self.cycle()
        self.assertEqual(self.writes[-1],{"group_ids":[]})

    def test_switch_during_sampling_cancels_writes(self):
        def changed(*_):
            self.tuner.set_running(False,0,"op")
            self.tuner.set_running(True,1,"op",reset_events=True)
            return {1:[ev(self.tm-65)]}
        with patch.object(policy,"collect",side_effect=changed):
            self.assertIn("变化",self.cycle())
        self.assertFalse(self.writes)

    def test_manual_pause_overdue_and_missing_strict_authority(self):
        self.cycle(ev(self.tm+1),ev(self.tm+2))
        self.tuner.hold(1)
        self.rows[1]["schedulable"]=False
        self.assertTrue(self.cycle(wait=3*D))
        self.assertEqual(len(self.writes),1)
        self.tuner.save(dict(self.tuner.read(), holds=[]))
        self.rows[1]["schedulable"]=True
        self.rows[1]["account_groups"]=[{"group_id":98}]
        self.assertTrue(self.cycle())
        self.assertEqual(len(self.writes),1)

    def test_recover_before_collecting_unavailable_metrics(self):
        self.cycle(ev(self.tm+1),ev(self.tm+2))
        with patch.object(app,"TUNING_ACCOUNTS",{1,2}):
            self.cycle()
            with patch.object(policy,"collect",side_effect=ValueError("no data")):
                self.assertFalse(self.cycle(wait=3*D))
        self.assertEqual(self.writes[-1],{"group_ids":[19]})

    def clear_pilot(self):
        self.tuner.save(dict(trial=None,window=None,accounts={},holds=[],paused=True))

    def test_separate_probe_start_and_immutable_binding(self):
        self.clear_pilot()
        self.assertTrue(app.change_tuning(True,0,"operator",1))
        self.assertTrue(app.verify_pilot(2,19,0,"operator"))
        self.assertTrue(app.verify_pilot(1,20,0,"operator"))
        self.assertTrue(app.verify_pilot(1,19,1,"operator"))
        self.assertFalse(self.writes)
        self.assertFalse(app.verify_pilot(1,19,0,"operator"))
        self.assertEqual(self.writes,[{"group_ids":[]},{"group_ids":[19]}])
        control=app.tuning_controls("operator")
        self.assertTrue(control["verified_at"])
        self.assertEqual(control["version"],2)
        self.assertFalse(control["running"])
        self.assertNotIn("key_ref",app.tuning_controls("viewer"))
        self.assertTrue(app.change_tuning(True,0,"operator",1))
        with patch.object(app,"TUNING_ACCOUNTS",{1,2}):
            self.assertTrue(app.verify_pilot(2,19,2,"operator"))
            self.assertTrue(app.verify_pilot(1,19,2,"operator"))
            self.assertTrue(app.change_tuning(True,2,"operator",2))
            with patch.object(app.time,"time",return_value=self.tm):
                self.assertFalse(app.change_tuning(True,2,"operator",1))
            self.samples={2:[ev(self.tm+1)],1:[ev(self.tm+1)]}
            self.assertFalse(app.tuning_cycle(self.tm+70))
            self.assertEqual(self.writes[-1],{"group_ids":[]})
            self.assertEqual(self.rows[2]["priority"],1)
        self.assertFalse(app.change_tuning(False,3,"operator",1))
        self.assertTrue(self.tuner.read()["paused"])

    def test_probe_recovers_after_lost_reply_while_still_paused(self):
        self.clear_pilot()
        original=app.EventBackend.apply
        def lost(backend,*args):
            original(backend,*args)
            raise app.APIError("after write")
        with patch.object(app.EventBackend,"apply",lost), self.assertRaises(app.APIError):
            app.verify_pilot(1,19,0,"operator")
        self.assertFalse(self.rows[1]["group_ids"])
        self.assertTrue(app.change_tuning(True,1,"operator",1))
        with patch.object(app,"account_tuner",account_tuning.Tuning(account_monitor.ResetCardActions(self.path,"test"))):
            self.assertIn("核验通过",self.cycle())
        self.assertEqual(self.writes,[{"group_ids":[]},{"group_ids":[19]}])
        self.assertTrue(self.tuner.read()["paused"])

    def test_probe_must_have_capacity_and_only_one_group(self):
        self.clear_pilot()
        self.rows[1]["group_ids"]=[19,20]
        self.assertTrue(app.verify_pilot(1,19,0,"operator"))
        self.rows[1]["group_ids"]=[19]
        self.rows[2]["schedulable"]=False
        self.assertTrue(app.verify_pilot(1,19,0,"operator"))
        self.assertFalse(self.writes)
        self.assertNotIn("pilot",self.tuner.read())

    def test_custom_membership_priority_blocks_probe_and_removal(self):
        self.rows[1]["account_groups"]=[{"group_id":19,"priority":7}]
        self.assertTrue(self.cycle(ev(self.tm+1),ev(self.tm+2)))
        self.clear_pilot()
        self.assertTrue(app.verify_pilot(1,19,0,"operator"))
        self.assertFalse(self.writes)

    def setup_rollout(self):
        self.enterContext(patch.object(app,"TUNING_ACCOUNTS",{1,2,3,4}))
        self.enterContext(patch.object(app.time,"time",side_effect=lambda:self.tm))
        self.rows.update({aid:dict(self.original,id=aid) for aid in [4,5,6]})
        self.assertFalse(app.change_tuning(False,0,"operator",1))

    def test_preview_excludes_drift_and_never_writes(self):
        self.setup_rollout()
        self.rows[3]["group_ids"]=[19,20]
        self.rows[4]["schedulable"]=False
        self.assertEqual(app.rollout(1,19,1,"operator"),("",[1,2]))
        self.assertTrue(app.rollout(1,19,1,"operator",[1,3])[0])
        self.assertTrue(app.rollout(1,20,1,"operator",[1,2])[0])
        self.assertTrue(app.rollout(2,19,1,"operator",[1,2])[0])
        self.assertFalse(self.writes)
        self.assertEqual(app.tuning_controls("operator")["members"],[1])

    def test_preview_excludes_departed_member_before_limited_read_and_does_not_leak_errors(self):
        self.setup_rollout()
        self.rows[3]["group_ids"]=[]
        original = app.EventBackend.detail
        def restricted(backend, aid):
            if aid==3:
                raise app.APIError("private upstream response", status=403)
            return original(backend,aid)
        with patch.object(app.EventBackend,"detail",restricted):
            args = (19,1,"operator",app.writer_ref())
            self.assertEqual(app.full_scope(*args)[1],dict(eligible=[1,2,4],excluded=[3]))
            self.rows[3]["group_ids"]=[19]
            with self.assertRaisesRegex(app.ScopeReadError, "#3.*调参身份.*403") as err:
                app.full_scope(*args)
            self.assertNotIn("private",str(err.exception))
        self.assertFalse(self.writes)

    def test_legacy_rollout_version_and_scope(self):
        self.setup_rollout()
        for members in ([2,3],[1,1],[True,2],[1,5],[],[3,1]):
            self.assertTrue(app.rollout(1,19,1,"operator",members)[0])
        self.assertEqual(app.rollout(1,19,1,"operator",[1,2,3]),("",[1,2,3]))
        self.assertTrue(app.rollout(1,19,1,"operator",[1,2,3,4])[0])
        self.assertTrue(app.rollout(1,19,2,"operator",[1,4])[0])
        self.assertEqual(app.rollout(1,19,2,"operator",[1,2,3,4]),("",[1,2,3,4]))
        self.assertEqual(app.tuning_controls("operator")["members"],[1,2,3,4])
        self.assertNotIn("members",app.tuning_controls("viewer"))
        self.assertTrue(self.tuner.read()["paused"])
        self.assertTrue(app.change_tuning(True,3,"operator",1))
        self.assertTrue(app.change_tuning(True,3,"operator",1,[1,2]))
        self.assertFalse(app.change_tuning(True,3,"operator",1,[1,2,3,4]))
        self.assertTrue(app.rollout(1,19,4,"operator",[1])[0])
        self.assertFalse(app.change_tuning(False,4,"operator",1))
        self.assertFalse(app.rollout(1,19,5,"operator",[1])[0])
        self.assertEqual(app.tuning_controls("operator")["members"],[1])
        self.assertFalse(self.writes)

    def enroll_all(self, count=46, *, ttft=True, breaker=True):
        self.clear_pilot()
        self.enterContext(patch.object(app.time, "time", side_effect=lambda: self.tm))
        self.permitted = set(range(1, count+1))
        self.enterContext(patch.object(app, "TUNING_ACCOUNTS", self.permitted))
        self.rows = {aid: dict(self.original, id=aid) for aid in self.permitted}
        roster = sorted(self.permitted)
        self.assertEqual(app.full_scope(19, 0, "operator", app.writer_ref()),
                         ("", {"eligible": roster, "excluded": []}))
        self.assertNotIn("pilot", self.tuner.read())
        self.assertEqual(app.full_scope(19, 0, "operator", app.writer_ref(), roster,
                                        dict(ttft=ttft, breaker=breaker)), ("", {}))
        self.assertFalse(self.writes)
        self.assertEqual(app.tuning_controls("operator")["members"], roster)
        self.assertTrue(app.tuning_controls("operator")["active"])
        self.assertIsNone(app.tuning_controls("operator")["verified_at"])
        self.assertFalse(app.tuning_controls("viewer")["can_control"])
        self.assertNotIn("members", app.tuning_controls("viewer"))

    def switches(self, ttft, breaker):
        self.assertFalse(app.change_rules(19, self.tuner.read()["control_version"], "operator",
                                          app.writer_ref(), sorted(self.permitted), dict(ttft=ttft, breaker=breaker)))

    def start_group(self, count=45):
        self.clear_pilot()
        self.enterContext(patch.object(app.time, "time", side_effect=lambda: self.tm))
        self.enterContext(patch.multiple(app, TUNING_ALL=True, TUNING_ACCOUNTS=frozenset()))
        self.enterContext(patch.multiple(app.primary_tuning_runtime, roster_status={}, roster_wakeup=app.threading.Event()))
        self.permitted = set(range(1, count+2))
        self.rows = {aid:dict(self.original,id=aid) for aid in range(1,count+1)}
        self.enterContext(patch.object(app, "group_candidates",
            side_effect=lambda client, group, **kw: sorted(i for i,r in self.rows.items()
                        if group in r["group_ids"] and r["schedulable"] and r["status"]=="active")))
        ids = sorted(self.rows)
        args = (19,0,"operator",app.writer_ref())
        self.assertEqual(app.full_scope(*args)[1]["eligible"],ids)
        self.assertEqual(app.full_scope(*args,ids,dict(ttft=True,breaker=True),auto_enroll=True),("",{}))
        self.assertFalse(self.writes)

    def model_limit(self):
        reset = datetime.fromtimestamp(self.tm + 900, timezone.utc).isoformat()
        return {"m": {"rate_limit_reset_at": reset}}

    def test_follow_group_exact_503_removes_throttled_member_on_first_poll(self):
        self.start_group(3)
        self.rows[1]["extra"] = {"model_rate_limits": self.model_limit()}
        row = dict(id=42, group_id=19, account_id=1, message="Recovered upstream error 503: " + MESSAGE,
                   created_at=datetime.fromtimestamp(self.tm + 7, timezone.utc).isoformat())
        attempt = dict(account_id=1, at_unix_ms=(self.tm + 1)*1000, upstream_status_code=503, message=MESSAGE)
        responses = [dict(items=[row], pages=1, total=1), dict(row, upstream_errors=[attempt])]
        with patch.object(policy, "collect", self.collect), \
                patch.object(account_monitor._DailyOverloadReader, "get", side_effect=responses):
            self.assertFalse(self.cycle(wait=policy.POLL))
        self.assertEqual(self.writes, [{"group_ids": []}])
        rest = self.node()["rest"]
        self.assertEqual(rest["at"], attempt["at_unix_ms"] / 1000)
        self.assertEqual((rest["kind"], rest["started_at"], rest["until"]),
                         (policy.BREAKER_HIT, self.tm, self.tm + 72*H))
        self.cycle(wait=72*H - 1)
        self.assertEqual(len(self.writes), 1)
        self.cycle(wait=1)
        self.assertEqual(self.writes, [{"group_ids": []}, {"group_ids": [19]}])

    def test_follow_group_503_still_requires_healthy_backups_during_throttle(self):
        self.start_group(3)
        self.rows[1]["model_rate_limits"] = self.model_limit()
        self.rows[2]["extra"] = {"model_rate_limits": self.model_limit()}
        self.assertIn("备用容量不足", self.cycle(ev(self.tm + 1), wait=policy.POLL))
        self.assertFalse(self.writes)
        self.assertTrue(policy.pending_overload(self.node()))
        del self.rows[2]["extra"]
        self.assertFalse(self.cycle(wait=policy.POLL))
        self.assertEqual(self.writes, [{"group_ids": []}])
        self.assertEqual(self.node()["rest"]["until"], self.tm + 72*H)

    def test_follow_group_503_keeps_account_and_malformed_limit_guards(self):
        self.start_group(3)
        limit = self.model_limit()
        reset = limit["m"]["rate_limit_reset_at"]
        original = dict(self.rows[1], extra={"model_rate_limits": limit})
        for changes in (dict(rate_limit_reset_at=reset), dict(overload_until=reset),
                        dict(temp_unschedulable_until=reset), dict(expires_at=self.tm - 1),
                        dict(group_ids=[19, 20]), dict(schedulable=False), dict(credentials={}),
                        dict(model_rate_limits={"m": "invalid"}), dict(extra={"model_rate_limits": []})):
            with self.subTest(changes=changes):
                self.rows[1] = dict(original, **changes)
                self.assertIn("状态变化", self.cycle(ev(self.tm + 1), wait=policy.POLL))
                self.assertFalse(self.writes)

    def test_follow_group_throttle_still_blocks_enrollment_and_tps_rest(self):
        self.start_group(3)
        self.tps_feed(breaker=True)
        self.rows[1].update(priority=4, model_rate_limits=self.model_limit())
        self.rows[4] = dict(self.rows[1], id=4)
        app.sync_roster()
        self.assertNotIn(4, app.tuning_controls("operator")["members"])
        self.tps_rows(3)
        self.assertIn("状态变化", self.cycle(wait=180))
        self.assertFalse(self.writes)
        del self.rows[1]["model_rate_limits"]
        self.assertFalse(self.cycle(wait=policy.POLL))
        self.assertEqual(self.node()["rest"]["kind"], policy.TPS_REST)

    def test_invalid_503_cannot_bypass_model_limit_for_priority_change(self):
        self.start_group(3)
        self.rows[1]["extra"] = {"model_rate_limits": self.model_limit()}
        for event in (ev(self.tm - 1), ev(self.tm + 1, "503")):
            result = policy.process(self.tuner, self.tuner.read(), app.EventBackend(), 1,
                                    [event], self.tm + 10, {19}, score=dict(behind=2))
            self.assertIn("状态变化", result)
            self.assertFalse(self.writes)

    def schedule(self, enabled):
        with patch.object(app, "API_KEY", "full-read-only"):
            status, result = app.account_schedule(1, "operator", expected=not enabled, desired=enabled)
        self.assertEqual(status, 200, result)
        return result

    def test_schedule_round_trip_restarts_samples_and_keeps_global_switches(self):
        self.start_group(4)
        original = self.tuner.read()
        self.assertTrue(self.schedule(False)["tuning_schedule_hold"])
        old_hit = ev(self.tm+1)
        self.cycle(old_hit)
        self.assertEqual(self.node()["cursor"], original["event_policy"]["1"]["cursor"])
        self.assertTrue(self.schedule(True)["tuning_resumed"])
        self.assertEqual(self.node()["since"], self.tm)
        self.assertEqual(self.node()["cursor"], self.tm)
        self.cycle(old_hit)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.tuner.read()["rules"], original["rules"])
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes, [{"group_ids":[]}])

    def test_schedule_rejoins_after_roster_removal_and_process_restart(self):
        self.start_group(4)
        self.assertTrue(self.schedule(False)["tuning_hold"])
        app.sync_roster()
        self.assertNotIn(1, self.tuner.read()["pilot"]["members"])
        app.primary_tuning_runtime.roster_wakeup.clear()
        self.tm += 120
        with patch.object(app, "account_tuner", account_tuning.Tuning(self.tuner.ledger)):
            result = self.schedule(True)
        self.assertTrue(result["tuning_resumed"])
        self.assertFalse(result["tuning_hold"])
        self.assertTrue(app.primary_tuning_runtime.roster_wakeup.is_set())
        self.assertNotIn(1, self.tuner.read()["pilot"]["members"])
        self.rows[1]["group_ids"] = [20]
        app.sync_roster()
        self.assertNotIn(1, self.tuner.read()["pilot"]["members"])
        self.rows[1]["group_ids"] = [19]
        app.sync_roster()
        self.assertIn(1, self.tuner.read()["pilot"]["members"])
        self.assertEqual(self.node()["since"], self.tm)
        self.assertFalse(self.writes)

    def test_schedule_recovery_requires_verified_enable_and_commits_with_receipt(self):
        self.start_group(4)
        self.schedule(False)
        with patch.object(app, "API_KEY", "full-read-only"):
            def verify():
                return app.account_schedule(1, "operator")
            # An external change or an observation alone cannot remove a hold.
            self.rows[1]["schedulable"] = True
            self.assertTrue(verify()[1]["tuning_hold"])
            self.rows[1]["schedulable"] = False
            app.schedule_journal.begin(1, "a"*32, True)
            self.assertEqual(verify()[1]["outcome"], "pending")
            self.assertIn(1, self.tuner.read()["holds"])
            self.rows[1]["schedulable"] = True
            with patch.object(self.tuner, "_save", side_effect=OSError("disk full")):
                self.assertEqual(verify()[0], 503)
            self.assertIsNotNone(app.schedule_journal.pending(1))
            self.assertIn(1, self.tuner.read()["holds"])
            self.assertTrue(verify()[1]["tuning_resumed"])
            self.assertIsNone(app.schedule_journal.pending(1))
            self.assertNotIn("tuning_resumed", verify()[1])

    def test_schedule_cannot_override_pending_review_or_end_a_rest(self):
        self.start_group(4)
        self.schedule(False)
        state = self.tuner.read()
        node = state["event_policy"]["1"]
        node["intent"] = {"action":"adjust"}
        self.tuner.save(state)
        self.assertTrue(self.schedule(True)["tuning_hold"])
        del node["intent"]
        node["rest"] = dict(kind=policy.TPS_REST, groups=[19], until=self.tm+600)
        self.tuner.save(state)
        self.rows[1]["schedulable"] = False
        self.assertTrue(self.schedule(True)["tuning_resumed"])
        self.assertEqual(self.node()["rest"], node["rest"])
        self.assertFalse(self.writes)

    def test_schedule_only_operator_cannot_resume_tuning(self):
        self.start_group(4)
        self.schedule(False)
        with patch.multiple(app, AUDIT_PROXY_SECRET="", SCHEDULING_OPERATORS={"@local"},
                            REMOTE_BIND_REQUIRES_OPERATOR=False, API_KEY="full-read-only"):
            self.assertTrue(app.can_schedule_accounts("@local"))
            status, result = app.account_schedule(1, "@local", expected=False, desired=True)
        self.assertEqual(status, 200)
        self.assertTrue(result["schedulable"])
        self.assertTrue(result["tuning_hold"])
        self.assertNotIn("tuning_resumed", result)

    def test_schedule_does_not_release_manual_holds_or_start_global_policy(self):
        self.start_group(4)
        state = self.tuner.read()
        state.update(paused=True, holds=[1])  # Legacy hold with no known source.
        self.tuner.save(state)
        self.assertFalse(self.schedule(False)["tuning_schedule_hold"])
        self.assertTrue(self.schedule(True)["tuning_hold"])
        self.assertTrue(self.tuner.resume(1, account_tuning.parameters(self.rows[1])))
        self.schedule(False)
        self.tuner.hold(1)  # Review after the switch takes precedence too.
        self.assertTrue(self.schedule(True)["tuning_hold"])
        self.assertTrue(self.tuner.resume(1, account_tuning.parameters(self.rows[1])))
        self.schedule(False)
        self.assertTrue(self.schedule(True)["tuning_resumed"])
        self.assertTrue(self.tuner.read()["paused"])
        self.assertFalse(self.writes)

    def test_follow_group_45_new_member_only_uses_new_samples_and_preserves_rules(self):
        self.start_group()
        ids = list(range(1,46))
        self.assertFalse(app.change_rules(19,1,"operator",app.writer_ref(),ids,dict(ttft=False,breaker=True)))
        self.tm += 60
        self.rows[46] = dict(self.original,id=46)
        app.sync_roster()
        app.sync_roster()
        status = app.tuning_controls("operator")
        self.assertEqual(status["members"],ids+[46])
        self.assertEqual(status["version"],3)
        self.assertEqual(status["rules"],dict(ttft=False,breaker=True))
        self.assertTrue(status["auto_enroll"])
        self.assertTrue(app.change_rules(19,2,"operator",app.writer_ref(),ids,dict(ttft=True,breaker=True)))
        self.assertEqual(self.tuner.journal(1)["rows"][0]["added"],[46])
        self.assertEqual(self.tuner.read()["event_policy"]["46"]["since"],self.tm)
        self.samples = {46:[ev(self.tm-1)]}
        self.tm += 10
        app.tuning_cycle(self.tm)
        self.assertFalse(self.writes)
        self.samples = {46:[ev(self.tm+1)]}
        self.tm += 10
        app.tuning_cycle(self.tm)
        self.assertEqual(self.rows[46]["group_ids"],[])
        app.sync_roster()
        self.assertEqual(app.tuning_controls("operator")["members"],ids+[46])
        self.assertFalse(app.change_rules(19,3,"operator",app.writer_ref(),ids+[46],dict(ttft=True,breaker=False)))
        self.rows[2]["schedulable"]=False
        app.sync_roster()
        self.assertNotIn(2,app.tuning_controls("operator")["members"])
        self.assertEqual(self.tuner.journal(1)["rows"][0]["removed"],[2])
        with patch.object(app,"account_tuner",account_tuning.Tuning(self.tuner.ledger)):
            self.cycle(ev(self.tm+1),wait=3*D)
        self.assertEqual(self.writes,[{"group_ids":[]},{"group_ids":[19]}])
        self.assertEqual(self.rows[46]["group_ids"],[19])

    def test_follow_group_keeps_pending_removal_until_readback_and_manual_return(self):
        self.start_group(4)
        with patch.object(app.EventBackend,"apply",side_effect=app.APIError("lost")):
            self.cycle(ev(self.tm+1))
        self.rows[1]["group_ids"]=[]
        self.rows[5]=dict(self.original,id=5)
        app.sync_roster()
        self.assertIn("intent",self.node())
        self.cycle()
        app.sync_roster()
        ref=app.return_reference(self.tuner.read(),1)
        self.assertTrue(ref)
        self.assertFalse(app.manual_return(1,ref,"operator"))
        self.assertEqual(self.writes,[{"group_ids":[19]}])

    def test_follow_group_checks_holds_eligibility_pause_and_identity(self):
        self.start_group(3)
        self.rows[4]=dict(self.original,id=4,group_ids=[19,20])
        self.rows[5]=dict(self.original,id=5,expires_at=self.tm-1)
        self.rows[6]=dict(self.original,id=6)
        state=self.tuner.read()
        state["holds"]=[6]
        self.tuner.save(state)
        app.sync_roster()
        self.assertEqual(app.primary_tuning_runtime.roster_status["excluded"],3)
        self.rows[7]=dict(self.original,id=7)
        with patch.object(app,"SCHEDULING_OPERATORS",{"changed"}):
            app.sync_roster()
        with patch.object(app,"TUNING_GROUPS",{20}):
            app.sync_roster()
        with patch.object(app,"TUNING_ALL",False):
            app.sync_roster()
        self.assertEqual(self.tuner.read()["control_version"],1)
        with patch.object(app,"eligible_subset",side_effect=lambda *a: (
                app.change_scheduler(False,1,"operator"),[7])[1]):
            app.sync_roster()
        app.sync_roster()
        self.assertEqual(app.tuning_controls("operator")["members"],[1,2,3])
        self.rows[1]["group_ids"]=[20]
        self.assertFalse(app.change_tuning(True,2,"operator",None,[1,2,3]))
        self.assertTrue(app.primary_tuning_runtime.roster_wakeup.is_set())
        self.assertIn("等待核对", self.cycle(ev(self.tm+1)))
        app.sync_roster()
        self.assertEqual(app.tuning_controls("operator")["members"],[2,3,7])
        self.assertFalse(self.writes)

    def test_follow_group_can_drain_to_zero_and_repopulate_without_forgetting_pause(self):
        self.start_group(3)
        for row in self.rows.values():
            row["schedulable"]=False
        app.sync_roster()
        self.assertEqual(app.tuning_controls("operator")["members"],[])
        self.assertTrue(app.tuning_controls("operator")["master_on"])
        self.assertIn("暂无投产",self.cycle())
        self.assertFalse(app.change_rules(19,2,"operator",app.writer_ref(),[],dict(ttft=False,breaker=False)))
        self.assertFalse(app.change_scheduler(False,3,"operator"))
        viewer = app.tuning_controls("viewer")
        self.assertTrue(viewer["master_paused"])
        self.assertNotIn("members", viewer)
        self.rows[1]["schedulable"]=True
        app.sync_roster()
        self.assertEqual(app.tuning_controls("operator")["members"],[])
        self.assertFalse(app.change_tuning(True,4,"operator",None,[]))
        app.sync_roster()
        self.assertEqual(app.tuning_controls("operator")["members"],[1])
        self.assertFalse(self.writes)

    def test_follow_group_does_not_expand_old_snapshot_or_partial_directory(self):
        self.enroll_all(16)
        with patch.object(app,"TUNING_ALL",True), patch.object(app,"group_candidates") as read:
            app.sync_roster()
            read.assert_not_called()
        self.start_group(4)
        self.rows[5]=dict(self.original,id=5)
        before=self.tuner.read()
        with patch.object(app,"group_candidates",side_effect=[[1,2,3,4],[1,2,3,4,5]]):
            with self.assertRaises(app.ScopeReadError):
                app.sync_roster()
        with patch.object(app.EventBackend,"detail",side_effect=app.APIError("fixture",status=403)):
            with self.assertRaises(app.ScopeReadError):
                app.sync_roster()
        after=self.tuner.read()
        self.assertEqual(before['pilot'],after['pilot'])
        self.assertEqual(before['holds'],after['holds'])
        self.assertEqual(set(before['event_policy']),set(after['event_policy']))
        self.assertNotIn(5,after['pilot']['members'])
        self.assertFalse(self.writes)

    def test_full_roster_shared_sampling_last_member_and_restart(self):
        self.enroll_all()
        with patch.object(self.tuner, "save", wraps=self.tuner.save) as save:
            self.assertFalse(self.cycle(wait=10))
            save.assert_called_once()
        self.assertEqual({n["cursor"] for n in self.tuner.read()["event_policy"].values()}, {self.tm})
        self.samples = {aid:[ev(self.tm+1)] for aid in (1, 46, 47)}
        self.tm += 60
        with patch.object(policy, "collect", return_value=self.samples) as collect:
            self.assertFalse(app.tuning_cycle(self.tm))
            collect.assert_called_once()
            self.assertEqual(set(collect.call_args.args[3]), self.permitted)
        self.assertEqual(self.writes, [{"group_ids":[]}, {"group_ids":[]}])
        self.assertEqual(self.rows[46]["group_ids"], [])
        self.switches(False, False)
        self.assertFalse(app.change_scheduler(False, 2, "operator"))
        # Confirmed rests no longer block a preview. They stay out of the eligible list.
        error, preview = app.full_scope(19, 3, "operator", app.writer_ref(), explain=True)
        self.assertEqual((error, preview["resting"]), ("", [1, 46]))
        self.assertFalse({1, 46} & set(preview["eligible"]))
        self.assertTrue(app.change_tuning(True, 3, "operator", None, [1]))
        self.assertFalse(app.change_tuning(True, 3, "operator", None, sorted(self.permitted)))
        with patch.object(app, "account_tuner", account_tuning.Tuning(self.tuner.ledger)), \
                patch.object(app, "policy_logs", side_effect=AssertionError("breaker off")):
            self.cycle(wait=3*D)
            self.assertEqual(app.tuning_controls("operator")["rules"], dict(ttft=False,breaker=False))
        self.assertEqual(self.writes[-2:], [{"group_ids":[19]}, {"group_ids":[19]}])
        self.assertEqual(self.rows[46]["group_ids"], [19])
        self.assertEqual(self.tuner.journal(1)["rows"][-1]["members"], sorted(self.permitted))

    def test_full_scope_ledger_compatibility_id_never_grants_legacy_access(self):
        self.enroll_all(16)
        members = sorted(self.permitted)
        pilot = self.tuner.read()["pilot"]
        self.assertIn(pilot["id"], members)
        self.assertIsNone(app.tuning_controls("operator")["pilot_id"])
        self.switches(False, True)
        row = self.tuner.journal(1)["rows"][0]
        self.assertEqual((row["kind"], row["action"], row["count"], row["members"]),
                         ("scope", "rules", 16, members))
        self.assertFalse(app.change_scheduler(False, 2, "operator"))
        self.assertTrue(app.verify_pilot(pilot["id"],19,3,"operator"))
        self.assertTrue(app.change_tuning(True,3,"operator",pilot["id"],members))
        self.assertFalse(app.change_tuning(True,3,"operator",None,members))
        self.assertFalse(self.writes)

    def test_independent_rules_and_no_replay(self):
        self.enroll_all(4, breaker=False)
        score = dict(behind=2, severe=2, healthy=0, full=2, at=self.tm)
        with patch.object(app, "policy_logs", side_effect=AssertionError("breaker off")), \
                patch.object(app, "policy_scores", return_value={1:score}):
            self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes, [{"priority":2}])
        self.switches(False, True)
        with patch.object(app, "policy_scores", return_value={1:score}):
            self.cycle(ev(self.tm-1))
            self.cycle()
        self.assertEqual(self.writes, [{"priority":2}])
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes[-1], {"group_ids":[]})
        self.switches(True, False)
        self.cycle(wait=3*D)
        self.assertEqual(self.writes, [{"priority":2},{"group_ids":[]},{"group_ids":[19]}])

    def test_disabling_breaker_discards_capacity_deferred_removal(self):
        self.enroll_all(3)
        self.rows[3]["schedulable"] = False
        self.assertIn("备用容量不足", self.cycle(ev(self.tm+1)))
        self.assertIn("deferred", self.node())
        self.switches(True, False)
        self.rows[3]["schedulable"] = True
        self.cycle()
        self.switches(True, True)
        self.cycle()
        self.assertFalse(self.writes)
        self.assertNotIn("deferred", self.node())

    def test_pending_receipt_settles_after_rule_change_and_other_hold(self):
        self.enroll_all(4)
        with patch.object(app.EventBackend, "apply", side_effect=app.APIError("unknown")) as write:
            self.assertTrue(self.cycle(ev(self.tm+1)))
            self.switches(False, False)
            self.rows[1]["group_ids"] = []
            self.cycle()
            write.assert_called_once()
        self.assertIn("rest", self.node())
        self.tuner.hold(2)
        self.assertFalse(app.change_scheduler(False, 2, "operator"))
        self.assertFalse(app.change_tuning(True, 3, "operator", None, [1,2,3,4]))
        self.cycle(wait=3*D)
        self.assertEqual(self.writes, [{"group_ids":[19]}])
        self.assertEqual(self.tuner.read()["holds"], [2])

    def test_rule_change_during_sampling_invalidates_batch_and_breaker(self):
        self.enroll_all(4)
        original = self.tuner.read()["event_policy"]
        def interrupt(*args):
            self.switches(True, False)
            return {4:[ev(self.tm-1)]}
        with patch.object(policy, "collect", side_effect=interrupt):
            self.assertIn("变化", self.cycle())
        self.assertFalse(self.writes)
        for aid, node in self.tuner.read()["event_policy"].items():
            self.assertEqual(node["cursor"], original[aid]["cursor"])
            self.assertEqual(node["breaker_since"], self.tm)

    def test_ttft_reenable_excludes_old_samples_but_keeps_tps_warning(self):
        rows = [dict(row, output_tokens=128, duration_ms=12000) for row in history(8)]
        node = dict(policy.fresh(0), ttft_since=110)
        score = policy.assess(rows, {1:node}, 19, 200)[1]
        self.assertEqual(score["full"], 0)
        self.assertTrue(score["warning"])

    def test_reject_partial_stale_or_drifted_activation(self):
        self.setup_rollout()
        self.rows[2]["group_ids"] = [19,20]
        self.rows[4]["priority"] = 0
        args = (19,1,"operator",app.writer_ref())
        rules = dict(ttft=True,breaker=True)
        self.assertEqual(app.full_scope(*args)[1],dict(eligible=[1,3],excluded=[2,4]))
        for invalid in ([1],[True,3],[1,3,5],[3,1],[1,3,3],[]):
            self.assertTrue(app.full_scope(*args,invalid,rules)[0])
        self.rows[4]["priority"] = 2
        self.assertTrue(app.full_scope(*args,[1,3],rules)[0])
        self.assertTrue(app.full_scope(19,1,"operator","stale")[0])
        self.assertTrue(app.full_scope(20,1,"operator",app.writer_ref())[0])
        self.assertFalse(app.full_scope(*args,[1,3,4],rules)[0])
        self.assertTrue(app.change_rules(*args,[1,3,4],dict(ttft=False,breaker=False)))
        self.assertEqual(self.tuner.read()["rules"], rules)
        self.assertFalse(self.writes)

    def test_group_directory_rejects_duplicate_or_truncated_pages(self):
        class Directory:
            def get(self, path, query):
                assert query["group"] == "19"
                return dict(items=[dict(id=int(query["page"]),group_ids=[19])],
                            page=int(query["page"]),pages=2,total=2)
        client = Directory()
        self.assertEqual(app.group_candidates(client,19), [1,2])
        for items in ([],[dict(id=1,group_ids=[19])],[dict(id=2,group_ids=[20])]):
            with patch.object(client,"get",side_effect=[client.get("",dict(group="19",page=1)),
                    dict(items=items,page=2,pages=2,total=2)]), self.assertRaises(app.APIError):
                app.group_candidates(client,19)

    def test_shared_sample_breaks_each_enrolled_member_with_capacity(self):
        self.setup_rollout()
        self.permitted={1,2,3}
        self.assertFalse(app.rollout(1,19,1,"operator",[1,2,3])[0])
        self.assertFalse(app.change_tuning(True,2,"operator",1,[1,2,3]))
        self.samples={i:[ev(self.tm+1),ev(self.tm+2)] for i in (1,2,4)}
        self.tm+=80
        with patch.object(policy,"collect",return_value=self.samples) as collect:
            self.assertFalse(app.tuning_cycle(self.tm))
            collect.assert_called_once()
            self.assertEqual(set(collect.call_args.args[3]),{1,2,3})
        self.assertEqual(self.rows[1]["group_ids"],[])
        self.assertEqual(self.rows[2]["group_ids"],[])
        self.assertEqual(self.rows[2]["priority"],1)
        self.assertEqual(self.rows[4]["priority"],1)
        self.assertTrue(app.rollout(1,19,3,"operator",[1])[0])
        self.assertTrue(all("concurrency" not in w for w in self.writes))
        with patch.object(policy,"collect",side_effect=ValueError("logs fail")), self.assertRaises(ValueError):
            self.cycle(wait=3*D)
        self.assertEqual(self.rows[1]["group_ids"],[19])

    def test_two_failing_members_are_not_each_others_backup(self):
        self.setup_rollout()
        self.permitted={1,2}
        self.assertFalse(app.rollout(1,19,1,"operator",[1,2])[0])
        self.assertFalse(app.change_tuning(True,2,"operator",1,[1,2]))
        self.rows={i:self.rows[i] for i in [1,2,3]}
        self.samples={i:[ev(self.tm+1)] for i in (1,2)}
        self.tm+=10
        self.assertIn("备用容量不足",app.tuning_cycle(self.tm))
        self.assertFalse(self.writes)
        self.assertTrue(all("deferred" in n for n in self.tuner.read()["event_policy"].values()))
        self.rows[4]=dict(self.original,id=4)
        self.cycle(wait=10)
        self.assertEqual(self.writes,[{"group_ids":[]},{"group_ids":[]}])
        self.rows[1]["group_ids"]=[20]
        self.assertIn("变化",self.cycle(wait=3*D))
        self.assertEqual(self.rows[1]["group_ids"],[20])
        self.assertEqual(self.rows[2]["group_ids"],[19])

    def test_recover_secondary_when_primary_leaves_registration(self):
        self.setup_rollout()
        self.permitted={1,2}
        self.assertFalse(app.rollout(1,19,1,"operator",[1,2])[0])
        self.assertFalse(app.change_tuning(True,2,"operator",1,[1,2]))
        self.samples={2:[ev(self.tm+1),ev(self.tm+2)]}
        self.tm+=80
        self.assertFalse(app.tuning_cycle(self.tm))
        self.assertEqual(self.rows[2]["group_ids"],[])
        with patch.object(app,"TUNING_ACCOUNTS",{2}):
            self.assertIn("登记范围变化",self.cycle(wait=3*D))
        self.assertEqual(self.rows[2]["group_ids"],[19])

    def test_global_switch_cannot_activate_or_expand_a_pilot(self):
        self.assertFalse(app.change_scheduler(False,0,"operator"))
        self.assertTrue(app.change_scheduler(True,1,"operator"))
        self.assertEqual(app.tuning_controls("operator")["members"],[1])
        self.assertFalse(app.tuning_controls("operator")["active"])
        self.clear_pilot()
        with patch.object(app,"TUNING_API_KEY","adm_sc_sample"):
            self.assertTrue(app.tuning_controls("operator")["can_control"])
            self.assertFalse(app.tuning_controls("operator")["can_verify"])
            self.assertFalse(app.change_scheduler(True,0,"operator"))
            self.assertIn("待命",self.cycle(ev(self.tm+1)))
            self.assertTrue(app.verify_pilot(1,19,1,"operator"))
            self.assertFalse(app.change_scheduler(False,1,"operator"))
        self.assertFalse(self.writes)
