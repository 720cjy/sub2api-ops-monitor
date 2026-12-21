import copy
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


def ev(t, kind="503", ref=None):
    return (t, ref or kind+str(t), kind)


class Rules(unittest.TestCase):
    def run_policy(self, p, records, end, prev=None):
        return policy.advance(prev or policy.fresh(0), p, records, end)

    def test_503_exact_day_boundary_and_dedup(self):
        node, p, _ = self.run_policy(1, [ev(1), ev(1)], 2)
        self.assertEqual((p, node["strike"]), (4, D+1))
        same, p, _ = self.run_policy(p, [ev(1)], 3, node)
        self.assertNotIn("rest", same)
        due, _, _ = self.run_policy(p, [ev(D)], D+1, node)
        self.assertEqual(due["rest"]["seconds"], 72*H)
        new, p, _ = self.run_policy(1, [ev(D+1)], D+2, node)
        self.assertEqual(p, 4)
        self.assertNotIn("rest", new)
        self.assertEqual(new["strike"], 2*D+1)

    def test_after_reinstatement_new_watch_not_previous_deadline(self):
        node, _, _ = self.run_policy(1, [ev(1), ev(10)], 11)
        watch = policy.restored(node, 4*D)
        self.assertEqual(watch["strike"], 0)
        rest, _, _ = self.run_policy(1, [ev(5*D-1)], 5*D, watch)
        self.assertEqual(rest["rest"]["seconds"], 3*D)
        again = policy.restored(rest, 8*D)
        past, p, _ = self.run_policy(1, [ev(9*D)], 9*D+1, again)
        self.assertNotIn("rest", past)
        self.assertEqual((p,past["strike"]), (4,10*D))

    def test_rolling_hour_and_next_distinct_slow(self):
        slow = [ev(t, "slow") for t in (10, 11, H+9)]
        n, p, _ = self.run_policy(1, slow, H+10)
        self.assertEqual((p,n["slow"]), (2,[]))
        n, p, _ = self.run_policy(3, [ev(2,"slow"),ev(1,"slow"),ev(3,"slow")], 4)
        self.assertEqual(p,4)
        self.assertNotIn("rest",n)
        n, p, _ = self.run_policy(p, [ev(3,"slow"),ev(5,"slow")],6,n)
        self.assertEqual(n["rest"]["seconds"], H)
        n, p, _ = self.run_policy(1,[ev(i,"slow") for i in [1,2,H+1]],H+2)
        self.assertEqual((n["slow"],p),([H+1],1))

    def test_recovery_one_level_per_hour_with_floor(self):
        n, p, _ = self.run_policy(4, [], H-1)
        self.assertEqual(p,4)
        n, p, _ = self.run_policy(4, [], H, n)
        self.assertEqual(p,3)
        n, p, _ = self.run_policy(p, [ev(H+1,"slow"),ev(H+2,"slow")], 2*H, n)
        self.assertEqual(p,2)
        self.assertEqual(self.run_policy(p,[],5*H,n)[1],1)

    def test_short_rest_does_not_reset_overload(self):
        n, _, _ = self.run_policy(1,[ev(10),ev(11,"slow")],12)
        self.assertEqual(n["rest"]["seconds"],H)
        n = policy.restored(n,H+12)
        n, _, _ = self.run_policy(4,[ev(H+13)],H+14,n)
        self.assertEqual(n["rest"]["seconds"],72*H)

    def test_503_wins_over_tps(self):
        n, _, _ = self.run_policy(4,[ev(10,"slow"),ev(11),ev(12)],13)
        self.assertEqual(n["rest"]["seconds"],72*H)


class Collector(unittest.TestCase):
    def setUp(self):
        self.ts = datetime(2026,1,1,tzinfo=timezone.utc)
        self.at = self.ts.timestamp()
        row = dict(id=1, group_id=19, account_id=8, created_at=self.ts.isoformat())
        self.detail = dict(row, upstream_errors=[
            dict(account_id=7, at_unix_ms=int(1000*self.at), upstream_status_code=503,
                 message="Our servers are currently overloaded"),
            dict(account_id=7, at_unix_ms=int(1000*self.at)+2, upstream_status_code=503,
                 message="server_is_overloaded"),
            dict(account_id=8, upstream_status_code=503, message="bad gateway"),
            dict(account_id=8, upstream_status_code=502, message="server_is_overloaded")])
        self.data = {policy.ERRORS:[row],policy.USAGE:[dict(row,id=i+1,output_tokens=n,duration_ms=1000)
                                                      for i,n in enumerate([0,19,20,21])]}
    def read(self,path,params=None):
        if path.endswith('/1'):
            return self.detail
        return dict(items=self.data[path],total=len(self.data[path]),pages=1)

    def sample(self):
        return policy.collect(self.read,self.at,self.at+60,{7:self.at,8:self.at},{19})

    def test_count_parent_once_and_use_attempt_account_and_strict_tps(self):
        sample = self.sample()
        self.assertEqual([x[2] for x in sample[7]],["503"])
        self.assertEqual([x[2] for x in sample[8]],["slow","ok","ok"])
        self.assertFalse(policy.collect(self.read,self.at,self.at+60,{8:self.at},{20}))

    def test_stalled_account_does_not_replay_other_accounts_old_logs(self):
        cursor = self.at + policy.OVERLAP + 1
        sample = policy.collect(self.read, self.at, cursor+1, {7:cursor, 8:self.at}, {19})
        self.assertNotIn(7, sample)
        self.assertEqual(len(sample[8]), 3)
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
            list(policy.pages(lambda *_:dict(items=[],total=1,pages=1),policy.USAGE,{},0))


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
            SCHEDULING_API_KEY="",AUDIT_PROXY_SECRET="synthetic",
            MIN_GROUP_CAPACITY=1,MIN_GROUP_MODEL_CAPACITY=1))
        self.enterContext(patch.object(app.store.rotation,"ensure_storage"))
        self.enterContext(patch.object(app.store.rotation,"recent_failures",{}))
        self.enterContext(patch.object(app.store.rotation,"entries",{}))
        self.enterContext(patch.object(app.EventBackend,"now",side_effect=lambda:self.tm))
        self.enterContext(patch.object(account_monitor,"_config",return_value=("https://invalid.example","key")))
        self.enterContext(patch.object(app,"Client",side_effect=self.client))
        self.enterContext(patch.object(policy,"collect",side_effect=lambda *_:self.samples))
        self.enterContext(patch.object(app, "tuning_wakeup", app.threading.Event()))
        self.enterContext(patch.object(app, "tuning_status", dict(app.tuning_status)))
        state=self.tuner.read()
        state.update(pilot=dict(id=1,group=19,writer=app.writer_ref(),verified_at=self.tm-1,checking=False),
                     paused=False,control_version=0,event_policy={"1":policy.fresh(self.tm)})
        self.tuner.save(state)
        self.assertIn("等待首个",app.tuning_cycle(self.tm))

    def client(self,url,key):
        fixture = self
        class Client:
            def get(self,path,*args,**kwargs):
                if path.endswith('/accounts'):
                    return dict(data=dict(items=list(fixture.rows.values()),pages=1))
                row = copy.deepcopy(fixture.rows[int(path.split('/')[-1])])
                if key.startswith("adm_sc_"):
                    row.pop("credentials",None)
                return dict(data=row)
            def put(self,path,body):
                fixture.assertEqual(key,"adm_sc_"+"a"*24+"_"+"c"*64)
                aid=int(path.split("/")[-1])
                fixture.assertIn(aid,getattr(fixture,"permitted",{1}))
                fixture.assertEqual(path,"/api/v1/admin/accounts/"+str(aid))
                fixture.assertIn("intent",fixture.tuner.read()["event_policy"][str(aid)])
                fixture.assertFalse(set(body)-{"priority","group_ids"})
                fixture.writes.append(body)
                fixture.rows[aid].update(body)
                return dict(code=0)
        return Client()

    def node(self):
        return self.tuner.read()["event_policy"]["1"]

    def cycle(self,*records,wait=70):
        self.samples={1:list(records)}
        self.tm += wait
        return app.tuning_cycle(self.tm)

    def test_remove_restore_restart_recurrence_and_no_concurrency_writes(self):
        self.cycle(ev(self.tm+1))
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes,[{"priority":4},{"group_ids":[]}])
        self.assertEqual(self.node()["rest"]["until"],self.tm+3*D)
        self.cycle(wait=3*D-1)
        self.assertEqual(len(self.writes),2)
        with patch.object(app,"account_tuner",account_tuning.Tuning(account_monitor.ResetCardActions(self.path,"test"))):
            self.cycle(wait=1)
        self.assertEqual(self.writes[-1],{"group_ids":[19]})
        self.cycle(ev(self.tm+1))
        self.assertEqual(self.writes[-1],{"group_ids":[]})
        self.assertEqual(len(self.writes),4)
        self.assertTrue(all(x["verified_at"] for x in self.tuner.journal(1)["rows"]))

    def test_tps_remove_restore_then_hourly_upgrade(self):
        self.rows[1]["priority"]=3
        self.cycle(*(ev(self.tm+n,"slow") for n in [1,2,3]))
        self.cycle(ev(self.tm+1,"slow"))
        self.assertEqual(self.node()["rest"]["until"],self.tm+H)
        self.cycle(wait=H)
        self.cycle(wait=H+policy.LAG)
        self.assertEqual(self.writes,[{"priority":4},{"group_ids":[]},{"group_ids":[19]},{"priority":3}])

    def test_operator_must_be_able_to_pause_policy(self):
        for settings in ({"ACCOUNT_SCHEDULING_ENABLED":False}, {"SCHEDULING_OPERATORS":set()},
                         {"SCHEDULING_OPERATORS":{"@local"}}, {"SCHEDULING_API_KEY":"wrong-key-type"}):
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
            self.assertTrue(self.cycle())
            write.assert_called_once()
        self.rows[1].update(group_ids=[],priority=4)
        self.cycle()
        self.assertIn("rest",self.node())
        self.assertNotIn("intent",self.node())
        self.assertFalse(self.writes)

    def test_ambiguous_removal_cannot_be_settled_outside_original_scope(self):
        with patch.object(app.EventBackend,"apply",side_effect=app.APIError("unknown")):
            self.cycle(ev(self.tm+1),ev(self.tm+2))
        tid = self.node()["intent"]["id"]
        self.rows[1].update(group_ids=[],priority=4)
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

    def test_rest_limit_includes_unknown_intents_and_rechecks(self):
        state=self.tuner.read()
        state["event_policy"]["2"]=dict(policy.fresh(self.tm),intent={"action":"remove"})
        self.tuner.save(state)
        self.assertIn("名额",self.cycle(ev(self.tm+1),ev(self.tm+2)))
        self.assertEqual(self.writes,[{"priority":4}])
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
        self.rows[1]["schedulable"]=False
        self.assertTrue(self.cycle(wait=3*D))
        self.assertEqual(len(self.writes),1)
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
            self.assertEqual(self.writes[-1],{"priority":4})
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

    def test_rollout_version_scope_and_batch_limits(self):
        self.setup_rollout()
        for members in ([1,2,3,4],[2,3],[1,1],[True,2],[1,5],[],[3,1]):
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

    def test_shared_sample_only_targets_enrolled_members_with_single_rest(self):
        self.setup_rollout()
        self.permitted={1,2,3}
        self.assertFalse(app.rollout(1,19,1,"operator",[1,2,3])[0])
        self.assertFalse(app.change_tuning(True,2,"operator",1,[1,2,3]))
        self.samples={i:[ev(self.tm+1),ev(self.tm+2)] for i in (1,2,4)}
        self.tm+=80
        with patch.object(policy,"collect",return_value=self.samples) as collect:
            self.assertIn("名额",app.tuning_cycle(self.tm))
            collect.assert_called_once()
            self.assertEqual(set(collect.call_args.args[3]),{1,2,3})
        self.assertEqual(self.rows[1]["group_ids"],[])
        self.assertEqual(self.rows[2]["group_ids"],[19])
        self.assertEqual(self.rows[2]["priority"],4)
        self.assertEqual(self.rows[4]["priority"],1)
        self.assertTrue(app.rollout(1,19,3,"operator",[1])[0])
        self.assertTrue(all("concurrency" not in w for w in self.writes))
        with patch.object(policy,"collect",side_effect=ValueError("logs fail")), self.assertRaises(ValueError):
            self.cycle(wait=3*D)
        self.assertEqual(self.rows[1]["group_ids"],[19])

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
