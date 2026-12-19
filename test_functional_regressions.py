"""Offline regressions for backup capacity and observation identity."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch
import app
import quality
import quality_review
from test_quality_review import fixture, NOW


def account(i, groups=(19,)):
    return dict(id=i, platform="openai", type="oauth", group_ids=list(groups),
                status="active", schedulable=True, concurrency=4, priority=2,
                credentials={"model_mapping":{"model-a":"upstream-a"}})


class CapacityRegressions(unittest.TestCase):
    def setUp(self):
        self.target, self.spare = account(21), account(22)
        self.scoped, self.full = Mock(), Mock()
        self.listing = [self.target, self.spare]
        self.directory = {21:self.target,22:self.spare}
        self.extra = {}
        self.scoped.get.side_effect = lambda path,*a,**kw: (
            dict(items=self.listing,page=1,pages=1,total=len(self.listing),page_size=100)
            if path.endswith("/accounts") else dict(data=self.directory[int(path.split("/")[-1])]))
        self.full.get.side_effect = lambda path,*a,**kw: dict(data=self.extra.get(int(path.split("/")[-1]),
                                                                               self.directory[int(path.split("/")[-1])]))
        self.backend = app.TuningBackend(self.scoped,{},membership_reader=self.full)
        self.enterContext(patch.object(app.store.rotation,"entries",{}))
        self.enterContext(patch.object(app.store.rotation,"recent_failures",{}))
        self.journal = Mock(pending=Mock(return_value=None),pending_pauses=Mock(return_value=set()))
        self.enterContext(patch.object(app,"schedule_journal",self.journal))
        self.enterContext(patch.object(app,"MIN_GROUP_MODEL_CAPACITY",1))

    def allowed(self):
        allowed = self.backend.safe_change(21,self.target,dict(concurrency=2,priority=3),{19})
        for client in (self.scoped,self.full):
            client.put.assert_not_called()
            client.post.assert_not_called()
        return allowed

    def test_authoritative_failure_blocks(self):
        self.full.get.side_effect = app.APIError("HTTP 403")
        self.assertFalse(self.backend.backups(21,self.target))
        self.assertIn("403",self.backend.capacity_reason)

    def test_deadline_and_read_budget_block_without_writes(self):
        for opts in (dict(STOCK_SCAN_MAX_READS=2),dict(STOCK_SCAN_SECONDS=0)):
            with self.subTest(opts=opts),patch.multiple(app,**opts):
                self.assertFalse(self.allowed())
                self.assertIn("预算",self.backend.capacity_reason)

    def test_read_budget_counts_both_identities(self):
        self.assertTrue(self.backend.backups(21,self.target))
        self.assertEqual(self.scoped.get.call_count+self.full.get.call_count,3)
        self.full.get.assert_called_once()
        self.full.put.assert_not_called()

    def test_pending_and_recent_and_resting_do_not_count(self):
        self.journal.pending_pauses.return_value={"22"}
        self.assertFalse(self.allowed())
        self.journal.pending_pauses.return_value=set()
        for group in (19,"19"):
            app.store.rotation.entries={"22:19":dict(account_id=22,group_id=group,status="quarantined")}
            self.assertFalse(self.allowed())
        app.store.rotation.entries={}
        app.store.rotation.recent_failures={json.dumps(["openai","19","model-a"]):{"22":time.time()}}
        self.assertFalse(self.allowed())

    def test_unrelated_model_limit_does_not_block(self):
        self.extra[22]=dict(self.spare,extra={"model_rate_limits":{"other":{"rate_limit_reset_at":"2099-01-01T00:00:00Z"}}})
        self.assertTrue(self.allowed())

    def test_target_mapping_value_change_blocks(self):
        previous=copy.deepcopy(self.target)
        self.target["credentials"]["model_mapping"]["model-a"]="changed"
        self.assertFalse(self.backend.safe_change(21,previous,dict(concurrency=2,priority=3),{19}))
        self.scoped.put.assert_not_called()

    def test_duplicate_pages_cannot_satisfy_two_backups(self):
        self.listing += [self.spare,self.spare]
        with patch.object(app,"MIN_GROUP_MODEL_CAPACITY",2):
            self.assertFalse(self.allowed())

    def test_other_full_groups_do_not_authorize_capacity(self):
        self.extra[22]=dict(self.spare,group_ids=[20])
        self.assertFalse(self.allowed())


class ObservationRegressions(unittest.TestCase):
    def row(self,**extra):
        return dict(request_id="same",account_id=1,group_id=19,model="m",created_at="2026-12-19T00:00:00Z",
                    api_key_id=3,**extra)

    def test_callers_and_request_prefixes_do_not_merge(self):
        billed=app.normalize_usage(self.row(id=1,attempt_id="a"))
        for extra in (dict(api_key_id=4),dict(request_id="client:same"),dict(group_id=20)):
            raw=self.row()
            raw.update(extra,attempt_id="a",kind="error",error_id=7,status_code=502)
            failed=app.normalize_log(raw)
            self.assertEqual(len(quality.account_attempts([billed],[failed],[])),2)
        outcome=quality.request_outcomes([billed],[app.normalize_log({**self.row(),"api_key_id":4,"kind":"error"})],0)
        self.assertEqual(outcome["requests"],2)

    def test_no_mutation_and_internal_fields_not_serialized(self):
        billed=app.normalize_usage(self.row(id=1,attempt_id="a",output_tokens=100,duration_ms=2000))
        failed=app.normalize_log(self.row(kind="error",attempt_id="a"))
        before=copy.deepcopy((billed,failed))
        result=quality.account_attempts([billed],[failed],[])
        self.assertEqual((billed,failed),before)
        self.assertEqual(quality.summarize(result)["speed_samples"],0)
        text=json.dumps(app.sanitize(dict(logs=[billed,failed])))
        for field in ("_quality_scope","_observation","_billing_projection"):
            self.assertNotIn(field,text)

    def test_duplicate_source_observations_and_replay_are_stable(self):
        raw=self.row()
        rows=[app.normalize_log(dict(raw,kind="success")),app.normalize_log(dict(raw,kind="error",error_id=7))]
        merged=app.Store._merge_records([],rows,0)
        self.assertEqual(len(app.Store._merge_records(merged,list(reversed(rows)),0)),2)
        upstream=app.normalize_error(dict(raw,id=7,status_code=502),"upstream")
        self.assertEqual(len(quality.account_attempts([],rows,[upstream,upstream])),1)

    def test_explicit_recovered_attempt_retains_success(self):
        bill=app.normalize_usage(self.row(id=1,attempt_id="second"))
        err=app.normalize_log(self.row(kind="error",attempt_id="first"))
        self.assertEqual(sorted(x["status"] for x in quality.account_attempts([bill],[err],[])),["error","success"])

    def test_low_sample_display_does_not_relax_increase_guard(self):
        from test_quality_review import RecommendationTests
        case=RecommendationTests()
        case.setUp()
        case.single(2,lambda: __import__("test_quality_review").stable())
        case.speed=[dict(account_id="1",state="正常")]
        case.loads["1"]["windows"]=[dict(samples=180,full=180,peak=2) for _ in range(2)]
        case.args["attempts"]=[dict(account_id=1,ts=NOW-300,status="error")]
        row=case.result()
        self.assertFalse(row["unstable"])
        self.assertEqual(row["action"],"排查异常")


class HandoffRegression(unittest.TestCase):
    def test_all_36_handoff_assertions(self):
        root=Path(__file__).resolve().parent
        p=subprocess.run([sys.executable,"-I","-B",str(root/".github/scripts/verify_functional.py"),str(root)],
                         capture_output=True,text=True,timeout=30)
        self.assertEqual(p.returncode,0,p.stdout+p.stderr)
        self.assertIn("TOTAL 36  PASS 36  FAIL 0",p.stdout)

class CapacityResponseRegressions(CapacityRegressions):
    def test_business_rejection_never_becomes_healthy(self):
        self.full.get.side_effect=None
        self.full.get.return_value={"code":403,"data":self.spare}
        self.assertFalse(self.allowed())

    def test_conflicting_full_memberships_never_count(self):
        self.extra[22]=dict(self.spare,groups=[{"id":20}])
        self.assertFalse(self.allowed())

    def test_slow_read_cannot_pass_after_deadline(self):
        original=self.full.get.side_effect
        def delayed(*a,**kw):
            result=original(*a,**kw)
            time.sleep(.015)
            return result
        self.full.get.side_effect=delayed
        with patch.object(app,"STOCK_SCAN_SECONDS",.005):
            self.assertFalse(self.allowed())

    def test_multi_page_duplicates_and_missing_groups(self):
        self.spare["group_ids"]=[20]
        def pages(path,query=None,**kw):
            if path.endswith("/accounts"):
                page=int(query["page"])
                return dict(items=[self.target] if page==1 else [self.target,self.directory[22]],
                            page=page,pages=2,page_size=2)
            return dict(data=self.directory[int(path.split("/")[-1])])
        self.scoped.get.side_effect=pages
        self.assertFalse(self.allowed())


class IndependentReviewRegression(unittest.TestCase):
    def test_boundary_scenarios(self):
        root = Path(__file__).resolve().parent
        check = root / ".github/scripts/verify_boundaries.py"
        result = subprocess.run([sys.executable, "-I", "-B", str(check), str(root)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TOTAL 44 PASS 44 FAIL 0", result.stdout)

    def test_projection_order_does_not_change_window_result(self):
        for aid, expected in ((1, "error"), (2, "success")):
            failure = dict(kind="error", account_id=1, created_at="2026-12-19T09:00:00Z")
            billing = dict(kind="success", account_id=aid, created_at="2026-12-19T09:00:05Z")
            explicit = dict(billing, success=True)
            for rows, outcome in (([failure, billing], expected), ([failure, explicit], "success")):
                for ordered in (rows, rows[::-1]):
                    results = quality.WindowOutcomes()
                    for item in ordered:
                        results.add("key", app.normalize_log(item), item["kind"])
                    self.assertEqual(results.resolve()["key"][1], outcome)

    def test_business_error_on_second_account_page(self):
        client = app.Client("http://127.0.0.1:1", "")
        meta = dict(total=2, page_size=1, pages=2)
        with patch.object(client, "get", return_value=dict(code=403, data=dict(meta, items=[dict(id=2)]))):
            with self.assertRaises(app.APIError):
                client.account_index(dict(meta,items=[dict(id=1)]))

    def test_review_22_cases(self):
        root = Path(__file__).resolve().parent
        result = subprocess.run([sys.executable, "-I", "-B", str(root/".github/scripts/verify_review.py"), str(root)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TOTAL 22 PASS 22 FAIL 0", result.stdout)

    def test_group_order_preserves_observation_but_priority_change_resets(self):
        import quality_sampler
        row = dict(account(21), groups=[dict(id=19), dict(id=20)], group_ids=[19,20],
                   account_groups=[dict(account_id=21,group_id=19,priority=2),
                                   dict(account_id=21,group_id=20,priority=3)])
        def project():
            return quality_sampler.directory({"21":row}, {}, complete=True, available=app.candidate_available,
                                             models=app.explicit_models, groups=app.group_ids_for, now=time.time())
        history = quality_sampler.LoadHistory()
        initial = project()
        history.observe(100, initial)
        row["account_groups"].reverse()
        reordered = project()
        history.observe(130, reordered)
        self.assertEqual(initial["21"]["signature"], reordered["21"]["signature"])
        self.assertEqual(history.config["21"]["since"], 100)
        row["account_groups"][0]["priority"] = 4
        history.observe(160, project())
        self.assertEqual(history.config["21"]["since"], 160)

class FinalDecisionRegressions(unittest.TestCase):
    def capacity_case(self):
        case = CapacityRegressions()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def test_expiry_during_target_reread_blocks(self):
        case = self.capacity_case()
        clock = [time.time()]
        case.extra[22] = dict(case.spare, expires_at=int(clock[0])+1)
        original = case.scoped.get.side_effect
        reads = []
        def get(path, *args, **kw):
            if path.endswith("/21"):
                reads.append(path)
                if len(reads) == 2:
                    clock[0] += 3
            return original(path, *args, **kw)
        case.scoped.get.side_effect = get
        with patch.object(app.time, "time", lambda:clock[0]):
            self.assertFalse(case.allowed())

    def test_scoped_unavailable_never_reads_complete_spare(self):
        case = self.capacity_case()
        case.directory[22] = dict(case.spare, schedulable=False)
        self.assertFalse(case.backend.backups(21, case.target))
        case.full.get.assert_not_called()

    def test_target_conflicting_memberships_blocks(self):
        case = self.capacity_case()
        case.target["groups"] = [{"id":20}]
        self.assertFalse(case.allowed())

    def test_both_identity_parameters_must_match(self):
        case = self.capacity_case()
        for field, value in (("priority",5), ("concurrency",1), ("schedulable",False), ("platform","anthropic")):
            case.extra[21] = {**case.target, field:value}
            with self.subTest(field=field):
                self.assertFalse(case.allowed())

    def test_scope_fallback_distinguishes_user_from_key(self):
        a = app.normalize_log(dict(request_id="r", user_id=3, kind="success"))
        b = app.normalize_log(dict(request_id="r", api_key_id=3, kind="success"))
        self.assertNotEqual(a["_quality_scope"], b["_quality_scope"])
        self.assertNotIn("_quality_scope", app.sanitize(a))


    def test_null_attempt_fields_do_not_make_projection_explicit(self):
        for name in ("attempt_id", "upstream_attempt_id"):
            row = app.normalize_log(dict(kind="success", request_id="r", **{name:None}))
            self.assertTrue(row["_billing_projection"])
