from datetime import date, datetime, timedelta
import json
import unittest
from unittest.mock import Mock, patch

import app
import usage


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2028, 3, 1)
        self.store = app.Store()
        self.store.account_names = {"1": "Alpha", "2": "private@example.invalid"}
        self.store.group_names = {"4": "Shared"}
        self.store.value["sources"]["accounts"].update(state="ok", updated_at=app.now())
        self.store.value["sources"]["groups"]["state"] = "ok"
        self.store.value["group_stats"]["account_ids_by_group"] = {"4": ["1", "2"]}
        self.stats = dict(total_requests=2, total_input_tokens=7, total_output_tokens=3,
                          total_cache_creation_tokens=4, total_cache_read_tokens=6, total_cache_tokens=10,
                          total_cost=5.5, total_account_cost=4, total_actual_cost=6, average_duration_ms=750,
                          endpoints=[{"endpoint": "private"}])

    def test_calendar_ranges_and_default(self):
        self.assertEqual(usage.parse_query({}, self.day)[:4], ("today", self.day, self.day, "hour"))
        for preset, count in (("7d", 7), ("14d", 14), ("30d", 30), ("month", 1)):
            _, start, end, *_ = usage.parse_query({"range": [preset]}, self.day)
            self.assertEqual(end, self.day)
            self.assertEqual((end - start).days + 1, count)
        for preset, first in (("yesterday", 29), ("last_month", 1)):
            _, start, end, *_ = usage.parse_query({"range": [preset]}, self.day)
            self.assertEqual((start, end), (date(2028, 2, first), date(2028, 2, 29)))
        self.assertEqual(usage.parse_query({"range": ["last_month"]}, date(2027, 1, 1))[1:3],
                         (date(2026, 12, 1), date(2026, 12, 31)))

    def test_custom_dates_and_bad_queries(self):
        query = {"range": ["custom"], "start": ["2028-02-28"], "end": ["2028-02-29"]}
        self.assertEqual(usage.parse_query(query, self.day)[1:3], (date(2028, 2, 28), date(2028, 2, 29)))
        for bad in ({"range": ["unknown"]}, {"range": ["today", "yesterday"]}, {"url": ["untrusted"]},
                    {"granularity": ["month"]}, {"range": ["custom"]}, {"account_id": ["0"]},
                    {"account_id": ["1,2"]}, {**query, "start": ["2028-03-01"]},
                    {**query, "end": ["2028-03-02"]}, {**query, "start": ["2027-01-01"]}):
            with self.subTest(query=bad), self.assertRaises(usage.InvalidQuery):
                usage.parse_query(bad, self.day)

    def test_summary_does_not_double_count_cache_and_does_not_leak_extras(self):
        def read(path, params):
            self.assertEqual(params["timezone"], "Asia/Shanghai")
            self.assertEqual(params["start_date"], params["end_date"])
            if path == usage.STATS:
                return self.stats
            self.assertEqual(path, usage.SNAPSHOT)
            self.assertEqual(params["include_users_trend"], "false")
            row = dict(total_tokens=20, requests=2, actual_cost=6, cost=5.5, user_id="private")
            trend = dict(row, date=params["start_date"] + " 00:00", input_tokens=7, output_tokens=3,
                         cache_creation_tokens=4, cache_read_tokens=6)
            return dict(params, models=[dict(row, model="test")], groups=[dict(row, group_id=4, group_name="Group")],
                        trend=[trend], api_key="private")

        data = usage.report({}, self.store, read)
        self.assertEqual(data["summary"]["total_tokens"], 20)
        self.assertEqual(data["summary"]["actual_cost"], 6)
        self.assertEqual(data["summary"]["average_duration_ms"], 750)
        self.assertEqual(data["models"][0]["name"], "test")
        self.assertEqual(data["groups"][0]["name"], "Group")
        self.assertNotIn("private", json.dumps(data))

    def test_incomplete_data(self):
        with self.assertRaises(usage.Unavailable):
            usage.stats(dict(self.stats, total_input_tokens=None))
        with self.assertRaises(usage.Unavailable):
            usage.stats(dict(self.stats, total_cost=float("nan")))
        self.assertIsNone(usage.stats(dict(self.stats, total_account_cost=None))["account_cost"])
        read = Mock(side_effect=[self.stats, usage.Unavailable("private")])
        result = usage.report({"account_id": ["1"]}, self.store, read)
        self.assertEqual(result["summary"]["requests"], 2)
        self.assertNotIn("private", result["warning"])
        self.assertNotIn("trend", result)
        for call in read.call_args_list:
            self.assertEqual(call.args[1]["account_id"], "1")

    def test_catalog_and_visibility(self):
        data = usage.catalog(self.store)
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(data["groups"][0]["members"], ["1", "2"])
        with self.assertRaises(usage.InvalidQuery):
            usage.report({"account_id": ["3"]}, self.store, self.fail)
        self.store.value["sources"]["accounts"]["state"] = "error"
        with self.assertRaises(usage.Unavailable):
            usage.catalog(self.store)
        with self.assertRaises(usage.Unavailable):
            usage.report({"account_id": ["1"]}, self.store, self.fail)

    def test_rolling_window_uses_exact_cutoff_and_includes_zero_usage_accounts(self):
        now = datetime.now(usage.BEIJING)
        self.store.value["sources"]["usage"]["state"] = "ok"
        self.store.source_cursors["usage"] = now.timestamp()
        query = {"range": ["24h"]}
        with self.assertRaises(usage.Unavailable):
            usage.report(query, self.store, self.fail)
        self.store.usage_history_before = now - timedelta(hours=25)

        def event(seconds, **kwargs):
            raw = dict(id=seconds, created_at=(now - timedelta(seconds=seconds)).isoformat(),
                       account_id=1, group_id=4, model="example", duration_ms=500, request_id="private",
                       total_cost=1, actual_cost=1.25, account_rate_multiplier=2, input_tokens=1, output_tokens=2,
                       cache_creation_tokens=3, cache_read_tokens=4, cache_creation_5m_tokens=3)
            return app.normalize_usage(dict(raw, **kwargs))

        self.store.value["usage_logs"] = [event(0), event(1, duration_ms=1500, account_stats_cost=0.25),
                                          event(86400), event(86401)]
        result = usage.report(query, self.store, self.fail)
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["summary"]["requests"], 2)
        self.assertEqual(result["summary"]["total_tokens"], 20)
        self.assertEqual(result["summary"]["average_duration_ms"], 1000)
        self.assertEqual(result["summary"]["account_cost"], 2.5)
        self.assertEqual(result["groups"][0]["name"], "Shared")
        self.assertEqual(sum(r["total_tokens"] for r in result["trend"]), 20)
        filtered = usage.report(dict(query, account_id=["1,2,1"]), self.store, self.fail)
        self.assertEqual([a["requests"] for a in filtered["accounts"]], [2, 0])
        with patch("usage.time.time", return_value=now.timestamp() + 3600), self.assertRaises(usage.Unavailable):
            usage.report(query, self.store, self.fail)

    def test_expired_or_changed_directory_blocks_selected_reports(self):
        self.store.value["sources"]["accounts"]["updated_at"] = "2000-01-01T00:00:00+00:00"
        with self.assertRaises(usage.Unavailable):
            usage.catalog(self.store)
        self.store.value["sources"]["accounts"]["updated_at"] = app.now()

        def revoke(path, params):
            self.store.account_names = {}
            return self.stats

        with self.assertRaises(usage.Unavailable):
            usage.report({"account_id": ["1"]}, self.store, revoke)

    def test_scoped_rolling_view_excludes_revoked_groups_and_accounts(self):
        now = datetime.now(usage.BEIJING)
        self.store.value["sources"]["usage"]["state"] = "ok"
        self.store.source_cursors["usage"] = now.timestamp()
        self.store.usage_history_before = now - timedelta(hours=25)
        self.store.value["usage_logs"] = [
            app.normalize_usage(dict(id=i, created_at=(now-timedelta(seconds=i)).isoformat(),
                                model=model, account_id=aid, group_id=gid, input_tokens=1,
                                output_tokens=2, cache_creation_tokens=0, cache_read_tokens=0,
                                total_cost=1, actual_cost=1))
            for i, (aid, gid, model) in enumerate([(1, 4, "allowed"), (1, 7, "private"), (3, 4, "private")], 1)
        ]
        result = usage.report({"range": ["24h"]}, self.store, self.fail, scoped=True)
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["summary"]["requests"], 1)
        self.assertEqual(result["summary"]["total_tokens"], 3)
        self.assertIsNone(result["summary"]["average_duration_ms"])
        self.store.value["sources"]["accounts"]["state"] = "error"
        with self.assertRaises(usage.Unavailable):
            usage.report({"range": ["24h"]}, self.store, self.fail, scoped=True)

    def test_moved_account_needs_exact_fresh_stock_usage_and_current_directory(self):
        now = datetime.now(usage.BEIJING)
        self.store.source_cursors["usage"] = now.timestamp()
        self.store.usage_history_before = now - timedelta(hours=25)
        self.store.value["sources"]["usage"]["state"] = "ok"
        self.store.group_names["7"] = "Previous"
        old = dict(id=12, account_id=1, group_id=7, account={"id":1, "name":"sensitive"}, group={"id":7},
                   created_at=(now-timedelta(seconds=2)).isoformat(), input_tokens=1, output_tokens=2,
                   cache_creation_tokens=0, cache_read_tokens=0, actual_cost=2, total_cost=2, model="before")
        current = dict(old, id=13, group_id=4, group={"id":4}, actual_cost=1, model="current",
                       created_at=(now-timedelta(seconds=1)).isoformat())
        def report(**extra):
            return usage.report({"range":["24h"], **extra}, self.store, self.fail, scoped=True,
                                confirm_history=app.confirm_usage_history)
        def load(first):
            self.store.value["usage_logs"] = list(map(app.normalize_usage, [current, first]))
        with patch.object(app, "BASE_URL", "https://example.invalid"), \
                patch.object(app.Client, "get") as get:
            for hidden in (dict(old, group=None), dict(old, account=None), dict(old, group={"id":4})):
                load(hidden)
                self.assertEqual(report()["summary"]["actual_cost"], 1)
            get.assert_not_called()
            load(old)
            get.return_value = {"items":[current, old]}
            result = report()
            self.assertEqual(result["summary"]["requests"], 2)
            self.assertEqual(result["summary"]["actual_cost"], 3)
            self.assertEqual(sum(r["actual_cost"] for r in result["groups"]), 3)
            self.assertEqual(sum(r["actual_cost"] for r in result["trend"]), 3)
            self.assertNotIn("sensitive", json.dumps(result))
            self.assertEqual(report(account_id=["1"])["accounts"][0]["actual_cost"], 3)
            for fresh in ([], [dict(old, account=None)], [dict(old, actual_cost=42)], [dict(old,id=10)]):
                get.return_value = {"items":fresh}
                with self.assertRaises(usage.Unavailable):
                    report()
            def revoke(*a, **kw):
                self.store.value["group_stats"]["account_ids_by_group"] = {}
                return {"items":[old]}
            get.side_effect = revoke
            with self.assertRaises(usage.Unavailable):
                report()

    def test_reject_bad_pages_before_accepting_partial_or_empty_data(self):
        now = datetime.now(usage.BEIJING)
        client = app.Client("https://example.invalid", "")
        for page in ({"code": 403, "data": {"items": []}}, {"items": "bad"}, {"items": [None]},
                     {"items": [{"created_at": "bad"}]}, {"items": [], "page": 2}):
            with self.subTest(page=page), patch.object(client, "get", return_value=page), self.assertRaises(app.APIError):
                client.usage_window(now - timedelta(hours=1), now, self.fail)

    def test_unavailable_and_duplicate_trends_keep_cards_without_false_zeros(self):
        point = dict(date="2028-03-01", total_tokens=20, cost=5.5, requests=2, actual_cost=6,
                     input_tokens=7, output_tokens=3, cache_read_tokens=6, cache_creation_tokens=4)
        for rows in ([], [point, point]):
            response = dict(start_date=str(self.day), end_date=str(self.day), granularity="day", trend=rows)
            result = usage.calendar_report(Mock(side_effect=[self.stats, response]), self.day, self.day, "day", None)
            self.assertIn("warning", result)
            self.assertNotIn("trend", result)
            self.assertEqual(result["summary"]["total_tokens"], 20)
        self.assertEqual(usage.display_name({"key": "private"}, "hidden"), "hidden")

    def test_limit_concurrency_and_yield_to_monitor_polling(self):
        with usage.REPORT_SLOTS, usage.REPORT_SLOTS, self.assertRaises(usage.Busy):
            usage.report({}, self.store, self.fail)
        with patch.object(app, "BASE_URL", "https://example.invalid"), patch.object(app, "API_KEY", "fixture"), \
             patch.object(app.account_monitor, "reserve_admin_read", return_value=app.time.monotonic()+10), \
             patch.object(app.urllib.request, "build_opener") as opener:
            with self.assertRaises(usage.Busy):
                app.Client(app.BASE_URL, app.API_KEY).get(usage.STATS)
            opener.return_value.open.assert_not_called()
