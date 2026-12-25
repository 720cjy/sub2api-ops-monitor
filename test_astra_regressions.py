"""Astra review regressions using only synthetic account and log data."""
import unittest, json, time
from unittest.mock import patch
from contextlib import contextmanager
from datetime import datetime, timezone
import app, account_monitor, account_tuning, account_policy as policy, quality_sampler
import test_account_policy as fixtures
from test_account_policy import MESSAGE

@contextmanager
def fixture():
    t=fixtures.Integration()
    try:
        t.setUp()
        yield t
    finally:
        t.doCleanups()

def shared_503(failed_lookup=False,new_signal=False):
    # Use the actual directory pagination, error attribution and scheduling code.
    real_directory = app.group_candidates
    with fixture() as t:
        t.start_group(3)
        base_client = app.Client.side_effect

        def client(url, key):
            stub = base_client(url, key)
            read = stub.get

            def get(path, *args, **kw):
                r = read(path, *args, **kw)
                if path.endswith("/accounts"):
                    data = r["data"]
                    data.update(page=1, page_size=100, total=3, pages=1)
                    if key == app.TUNING_API_KEY:
                        data["items"] = [dict(v, group_ids=[19]) for v in data["items"]]
                return r

            stub.get = get
            return stub

        t.enterContext(patch.object(app, "group_candidates", real_directory))
        t.enterContext(patch.object(app, "Client", side_effect=client))
        t.enterContext(patch.object(policy, "collect", t.collect))
        row = dict(id=42, group_id=19, account_id=1, message="Recovered upstream error 503: " + MESSAGE,
                   created_at=datetime.fromtimestamp(t.tm + 7, timezone.utc).isoformat())
        attempt = dict(account_id=1, at_unix_ms=(t.tm + 1) * 1000, upstream_status_code=503, message=MESSAGE)
        starts = []

        def logs(path, params=None):
            if path.endswith("/42"):
                return dict(row, upstream_errors=[attempt])
            lo = datetime.fromisoformat(params["start_time"]).timestamp()
            hi = datetime.fromisoformat(params["end_time"]).timestamp()
            starts.append(int(lo))
            items = [row] if lo <= datetime.fromisoformat(row["created_at"]).timestamp() < hi else []
            return dict(items=items, pages=1, total=len(items))

        t.enterContext(patch.object(account_monitor._DailyOverloadReader, "get", side_effect=logs))
        t.rows[1]["group_ids"] = [19, 20]
        missing=[]
        def reconcile():
            orig=app.read_account
            def read_account(cl,aid,**kwargs):
                if failed_lookup and str(aid)=="3":
                    raise app.APIError("temporary directory failure",status=503)
                return orig(cl,aid,**kwargs)
            class OneIteration(BaseException):pass
            wake=app.tuning_context.get().roster_wakeup
            with patch.object(app,"read_account",side_effect=read_account),patch.object(wake,"wait",side_effect=OneIteration):
                try:app.roster_loop()
                except OneIteration:pass
            if app.tuning_context.get().roster_status.get("error"):missing.append("directory read failed")
        reconcile()
        members = app.tuning_controls("operator")["members"]
        cursors = []
        for _ in range(2):
            t.cycle(wait=60)
            assert not t.writes
            nodes = t.tuner.read()["event_policy"]
            cursors.append([nodes.get(str(aid),{}).get("cursor") for aid in (1, 2)])
            reconcile()
        t.rows[1]["group_ids"] = [19]
        app.sync_roster()
        if new_signal:
            row["created_at"]=datetime.fromtimestamp(t.tm+7,timezone.utc).isoformat()
            attempt["at_unix_ms"]=(t.tm+1)*1000
        t.cycle(wait=10)
        seconds = t.node().get("rest", {}).get("seconds")
        return dict(failed_reads=missing,members_while_shared=members, cursors_1_2=cursors, query_starts=starts,
                    new_errors_after_return=int(new_signal), writes=t.writes, rest_seconds=seconds)

class AstraRegression(unittest.TestCase):
    def test_shared_event_is_not_replayed_after_another_account_read_fails(self):
        result=shared_503(True)
        self.assertFalse(result['writes'],result)
        self.assertNotIn(1,result['members_while_shared'])

    def test_shared_event_normal_and_real_new_event(self):
        self.assertFalse(shared_503(False)['writes'])
        self.assertEqual(shared_503(False,True)['writes'],[{'group_ids':[]}])

    def test_unknown_membership_blocks_new_actions_and_renewal_is_durable(self):
        with fixture() as t:
            t.start_group(3)
            read=app.read_account
            def fault(client,aid,**kw):
                if str(aid)=='1':raise app.APIError('temporary',status=503)
                return read(client,aid,**kw)
            with patch.object(app,'read_account',side_effect=fault):app.sync_roster()
            self.assertIn(1,t.tuner.read()['roster_recheck'])
            t.tm+=120
            app.sync_roster()
            state=t.tuner.read()
            self.assertNotIn(1,state['roster_recheck'])
            self.assertEqual(state['event_policy']['1']['cursor'],t.tm)

    def test_malformed_and_missing_tail_do_not_publish_partial_window(self):
        stamp=app.datetime.now(app.timezone.utc)
        row={'id':1,'created_at':stamp.isoformat()}
        sequences=[ [{'code':0,'data':{'items':None}}],
                    [{'items':[row],'page':1,'pages':2,'page_size':1}, {'items':[],'page':2,'pages':2,'page_size':1}],
                    [{'items':[],'total':'2','page':1,'pages':1}],
                    [{'items':[row],'total':1,'page':1,'pages':2,'page_size':1},{'items':[],'page':2,'pages':2,'page_size':1}]]
        for responses in sequences:
            with self.subTest(responses=responses):
                c=app.Client('https://fixture.invalid','synthetic');found=[]
                with patch.object(c,'get',side_effect=responses),self.assertRaises(app.APIError):
                    c.window('/logs',stamp,stamp,found.extend)
                self.assertFalse(found)

    def test_empty_log_window_is_valid(self):
        c=app.Client('https://fixture.invalid','synthetic');found=[]
        now=app.datetime.now(app.timezone.utc)
        with patch.object(c,'get',return_value={'items':[],'page':1,'pages':1,'total':0}):
            c.window('/logs',now,now,found.extend)
        self.assertFalse(found)

    def test_hold_reference_binds_old_writer_context_and_survives_read(self):
        with fixture() as t:
            t.start_group(3);t.tuner.hold(1)
            first=account_tuning.hold_reference(t.tuner.read(),1)
            state=t.tuner.read()
            state['holds'].remove(1)
            state['accounts'].setdefault('1',{}).update(pending=False,verified_at=t.tm,reason='old resume')
            t.tuner.save(state)
            state=t.tuner.read();state['holds'].append(1);t.tuner.save(state)
            new=account_tuning.hold_reference(t.tuner.read(),1)
            self.assertNotEqual(new,first)
            self.assertEqual(new,account_tuning.hold_reference(t.tuner.read(),1))

    def test_extra_group_pending_and_latest_change_are_included(self):
        with fixture() as t:
            t.extra_group_schedule()
            tuner=app.extra_tuning_runtimes[20].tuner
            state=tuner.read();state.update(trial={'id':1},accounts={'2':{'pending':True},'3':{'changed_at':t.tm}})
            tuner.save(state)
            main=t.tuner.read();main['accounts']['3']={'changed_at':t.tm-60};t.tuner.save(main)
            blocked,changes=quality_sampler.ledger_status(t.tuner.ledger)
            self.assertTrue({'1','2'}<=blocked)
            self.assertEqual(changes['3'],t.tm)

    def test_cache_progress_counts_rows_outside_the_window(self):
        end=app.datetime.now(app.timezone.utc)
        row=dict(id=1,account_id=1,input_tokens=1,cache_creation_tokens=0,cache_read_tokens=0)
        pages=[{'items':[dict(row,created_at=(end+app.timedelta(seconds=1)).isoformat())],'page':1,'pages':2},
               {'items':[dict(row,id=2,created_at=(end-app.timedelta(seconds=1)).isoformat())],'page':2,'pages':2}]
        with patch.object(account_monitor,'_get',side_effect=pages):
            result=account_monitor._cache_stats(None,None,None,end)
        self.assertEqual(result['1']['requests'],1)

    def test_cache_out_of_order_is_not_reported_as_complete(self):
        end=app.datetime.now(app.timezone.utc)
        row=dict(id=1,account_id=1,input_tokens=1,cache_creation_tokens=0,cache_read_tokens=0)
        items=[dict(row,created_at=(end-app.timedelta(days=2)).isoformat()),dict(row,id=2,created_at=(end-app.timedelta(seconds=1)).isoformat())]
        with patch.object(account_monitor,'_get',return_value={'items':items,'page':1,'pages':1}),self.assertRaises(ValueError):
            account_monitor._cache_stats(None,None,None,end)

    def test_cache_valid_page_overlap_is_counted_once(self):
        end=app.datetime.now(app.timezone.utc)
        row=dict(account_id=1,input_tokens=1,cache_creation_tokens=0,cache_read_tokens=0)
        entries=[dict(row,id=i,created_at=(end-app.timedelta(seconds=i)).isoformat()) for i in (1,2,3)]
        pages=[dict(items=entries[:2],page=1,pages=2),dict(items=entries,page=2,pages=2)]
        with patch.object(account_monitor,'_get',side_effect=pages):
            data=account_monitor._cache_stats(None,None,None,end)
        self.assertEqual(data['1']['requests'],3)

    def test_manual_rest_endpoint_retains_deadline(self):
        with fixture() as t:
            t.extra_group_schedule()
            root=t.tuner.read()
            root['manual_rests']={'1':{'id':'a'*32,'phase':'resting','until':t.tm+60}}
            t.tuner.save(root)
            with patch.object(app,'can_close_missing_account',return_value=True):
                records=app.management_pending_operations('operator')
            row=next(r for r in records if r['kind']=='rest')
            self.assertEqual(row['until'],t.tm+60)

if __name__=='__main__':unittest.main()
