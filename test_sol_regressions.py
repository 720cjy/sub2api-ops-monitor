"""Regression checks for existing management and sampling behavior; synthetic only."""
import unittest
from unittest.mock import patch,Mock
import time,json,tempfile
from pathlib import Path
import app,account_tuning,quality_sampler
import test_account_policy as fixtures

from contextlib import contextmanager
@contextmanager
def sample_fixture():
    t=fixtures.Integration()
    try:
        t.setUp()
        yield t
    finally:t.doCleanups()

SHORT_REST='def short_manual_rest():\n    with fixture() as t:\n        t.extra_group_schedule()\n        base_client = app.Client.side_effect\n        events = []\n        reads = []\n\n        def client(*args, **kw):\n            stub = base_client(*args, **kw)\n            read, post = stub.get, stub.post\n\n            def delayed(*args, **kwargs):\n                phase = t.tuner.read().get("manual_rests", {}).get("1", {}).get("phase")\n                if phase == "pausing" and not events:\n                    # Simulated time only, no sleep. Each individual read takes 3 s.\n                    reads.append(t.tm)\n                    t.tm += 3\n                return read(*args, **kwargs)\n\n            def stamp(path, body):\n                events.append((t.tm, body["schedulable"]))\n                return post(path, body)\n\n            stub.get, stub.post = delayed, stamp\n            return stub\n\n        with patch.object(app, "Client", side_effect=client):\n            status, result = t.change_site_account(app.manual_rest)\n            assert (status, result["outcome"]) == (200, "resting")\n            t.tm = result["until"]\n            app.manual_rest_cycle(t.tm)\n        elapsed = events[1][0] - events[0][0]\n        assert elapsed >= 60\n        return dict(requested_seconds=60, simulated_reads=len(reads), delay_per_read_seconds=3,\n                    deadline=result["until"], scheduling_changes=events, paused_seconds=elapsed)'

class ManagementRegression(unittest.TestCase):
    def fixture(self):
        t=fixtures.Integration();t.setUp();self.addCleanup(t.doCleanups);return t

    def test_manual_rest_counts_from_confirmed_pause(self):
        import io
        from contextlib import contextmanager
        space=dict(fixtures=fixtures,contextmanager=contextmanager,fixture=sample_fixture,app=app,patch=patch)
        exec(SHORT_REST,space)
        with __import__("contextlib").redirect_stdout(io.StringIO()):
            result=space["short_manual_rest"]()
        self.assertGreaterEqual(result["paused_seconds"],60)

    def test_stale_page_cannot_resume_a_new_hold(self):
        from types import SimpleNamespace
        t=self.fixture();t.extra_group_schedule()
        tuner=app.extra_tuning_runtimes[20].tuner
        tuner.hold(1)
        old=account_tuning.hold_reference(tuner.read(),1)
        state=tuner.read();state["holds"].remove(1);tuner.save(state);tuner.hold(1)
        current=account_tuning.hold_reference(tuner.read(),1)
        def request(ref):
            req=SimpleNamespace(path="/api/accounts/1/tuning/resume?tuning_group=20",
                allowed_write=lambda:True,operator=lambda:"operator",
                read_write_payload=lambda:{"hold_ref":ref},send_json=lambda code,data:(code,data))
            return app.Handler.scoped_tuning_request(req,lambda:app.Handler.handle_post(req),write=True)
        self.assertEqual(request(old)[0],409)
        self.assertIn(1,tuner.read()["holds"])
        self.assertEqual(request(current),(200,{"resumed":True}))
        self.assertNotIn(1,tuner.read()["holds"])
        self.assertFalse(t.writes)

    def test_shared_account_returns_with_fresh_window(self):
        t=self.fixture();t.start_group(3)
        t.rows[1]["group_ids"]=[19,20]
        app.sync_roster()
        self.assertNotIn(1,app.tuning_controls("operator")["members"])
        self.assertNotIn("1",t.tuner.read()["event_policy"])
        t.tm+=300
        t.rows[1]["group_ids"]=[19]
        app.sync_roster()
        self.assertIn(1,app.tuning_controls("operator")["members"])
        self.assertEqual(t.tuner.read()["event_policy"]["1"]["cursor"],t.tm)
        self.assertFalse(t.writes)

    def test_hold_reference_changes_on_aba_and_survives_save(self):
        t=self.fixture();t.start_group(3)
        t.tuner.hold(1)
        a=account_tuning.hold_reference(t.tuner.read(),1)
        self.assertEqual(a,account_tuning.hold_reference(t.tuner.read(),1))
        state=t.tuner.read();state["holds"].remove(1);t.tuner.save(state)
        t.tuner.hold(1)
        b=account_tuning.hold_reference(t.tuner.read(),1)
        self.assertNotEqual(a,b)
        self.assertIsNone(account_tuning.hold_reference(t.tuner.read(),2))

    def test_log_pages_reject_empty_duplicate_and_business_error(self):
        row=dict(id=1,created_at=app.now())
        for tail in (dict(items=[],page=2,pages=2,total=2,page_size=1),
                     dict(items=[row],page=1,pages=2,total=2,page_size=1),
                     dict(code=400)):
            c=app.Client("https://fixture.invalid","synthetic")
            staged=[]
            with patch.object(c,"get",side_effect=[dict(items=[row],page=1,pages=2,total=2,page_size=1),tail]):
                with self.assertRaises(app.APIError):
                    c.window("/api/v1/admin/ops/request-logs",app.datetime.now(app.timezone.utc),app.datetime.now(app.timezone.utc),staged.extend)
            self.assertFalse(staged)

    def test_first_page_business_error_never_counts_as_empty(self):
        client=app.Client("https://fixture.invalid","synthetic")
        with patch.object(client,"get",return_value={"code":403,"message":"denied"}):
            with self.assertRaises(app.APIError):
                client.page("/logs",app.datetime.now(app.timezone.utc),app.datetime.now(app.timezone.utc),1)

    def test_usage_time_is_actual_data_bound(self):
        store=app.Store();then=app.datetime.now(app.timezone.utc)-app.timedelta(minutes=6)
        store.value["sources"]["usage"]=dict(state="ok",updated_at=then.isoformat())
        store.value["usage_history"]=dict(state="ok")
        self.assertFalse(store.quality_snapshot()["assessment_ready"])

    def test_quality_blocks_all_profiles_and_manual_operations(self):
        t=self.fixture();t.start_group(3)
        state=t.tuner.read()
        state.update(group_tuning={"20":dict(holds=[9])},manual_rests={"8":dict(phase="pending")})
        state["event_policy"]["1"]["intent"]={"action":"remove"}
        t.tuner.save(state)
        blocked,_=quality_sampler.ledger_status(t.tuner.ledger)
        self.assertTrue({"1","8","9"} <= blocked)

if __name__=="__main__":unittest.main()
