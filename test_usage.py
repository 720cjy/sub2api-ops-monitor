from datetime import date, datetime, timedelta, timezone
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

    def test_reject_bad_pages_before_accepting_partial_or_empty_data(self):
        now = datetime.now(usage.BEIJING)
        client = app.Client("https://example.invalid", "")
        for page in ({"code": 403, "data": {"items": []}}, {"items": "bad"}, {"items": [None]},
                     {"items": [{"created_at": "bad"}]}, {"items": [], "page": 2}):
            with self.subTest(page=page), patch.object(client, "get", return_value=page), self.assertRaises(app.APIError):
                client.usage_window(now - timedelta(hours=1), now, self.fail)

    def test_incomplete_usage_pages_keep_the_last_sync_and_recover(self):
        end = datetime.now(timezone.utc)
        for invalid, pages in (([[1], [2, 3]], [1, 1]), ([[], [2, 3]], [1, 1]),
                               ([[1, 2], [2]], [1, 2, 1, 2]), ([[1, 2], []], [1, 2, 1, 2])):
            with self.subTest(invalid=invalid):
                store = app.Store()
                store.usage_history_done = True
                store.usage_history_before = end - timedelta(hours=25)
                store.value["usage_history"]["state"] = "ok"
                cursor = (end - timedelta(seconds=60)).timestamp()
                store.source_cursors["usage"] = cursor
                store.value["sources"]["usage"] = {"state": "ok", "updated_at": end.isoformat()}

                def row(aid):
                    return dict(id=aid, created_at=(end - timedelta(seconds=aid)).isoformat(),
                                model="fixture", total_cost=1, actual_cost=1, **dict.fromkeys(usage.TOKENS, 0))

                previous = [app.normalize_usage(row(1))]
                store.value["usage_logs"] = previous
                calls = []
                batches = invalid

                def read(path, query):
                    number = int(query["page"])
                    calls.append(number)
                    # The fixture honors the requested direction within each bad page.
                    ids = sorted(batches[number - 1], reverse=query["sort_order"] == "asc")
                    return dict(page=number, pages=2, page_size=2, total=3,
                                items=[row(aid) for aid in ids])

                with (patch.object(app, "BASE_URL", "https://example.invalid"),
                      patch.object(app.Client, "get", side_effect=read)):
                    store._sync_usage()
                    self.assertEqual(calls, pages)
                    self.assertIs(store.value["usage_logs"], previous)
                    self.assertEqual(store.source_cursors["usage"], cursor)
                    self.assertEqual(store.value["sources"]["usage"]["updated_at"], end.isoformat())
                    self.assertEqual(store.value["sources"]["usage"]["state"], "error")
                    with self.assertRaises(usage.Unavailable):
                        usage.report({"range": ["24h"]}, store, self.fail)
                    with patch.object(app, "store", store), patch.object(app.account_policy, "assess") as assess:
                        self.assertEqual(app.policy_scores({"1": {"since": cursor - 3600}}, 4, end.timestamp()), {})
                        assess.assert_not_called()
                    batches = [[1, 2], [3]]
                    store._sync_usage()
                self.assertGreater(store.source_cursors["usage"], cursor)
                summary = usage.report({"range": ["24h"]}, store, self.fail)["summary"]
                self.assertEqual((summary["requests"], summary["actual_cost"]), (3, 3))

    def test_usage_retry_restarts_the_window_without_leaking_staged_rows(self):
        end = datetime.now(timezone.utc)
        self.store.usage_history_done = True
        self.store.usage_history_before = end - timedelta(hours=25)
        batches = [[8, 9], [9], [3, 2], [1]]
        calls = []

        def read(path, query):
            calls.append(query)
            return dict(page=int(query["page"]), pages=2, page_size=2,
                        items=[dict(id=aid, created_at=(end - timedelta(seconds=aid)).isoformat())
                               for aid in batches.pop(0)])

        with (patch.object(app, "BASE_URL", "https://example.invalid"),
              patch.object(app.Client, "get", side_effect=read)):
            self.store._sync_usage()
        self.assertEqual([q["sort_order"] for q in calls], ["desc", "desc", "asc", "asc"])
        fixed_queries = [{k: v for k, v in query.items() if k != "sort_order"} for query in calls]
        self.assertEqual(fixed_queries[:2], fixed_queries[2:])
        self.assertEqual(self.store.value["sources"]["usage"]["state"], "ok")
        self.assertEqual([record["id"] for record in self.store.value["usage_logs"]], [1, 2, 3])

    def test_usage_recovers_when_new_records_shift_descending_offsets_on_every_request(self):
        end = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
        self.store.usage_history_done = True
        self.store.usage_history_before = end - timedelta(hours=25)
        # One row outside each edge, two rows at the inclusive lower edge.
        times = (-601, -600, -600, -300, -50, -1, 0)
        rows = [dict(id=i, created_at=(end + timedelta(seconds=seconds)).isoformat())
                for i, seconds in enumerate(times, 1)]
        calls = []

        def read(path, query):
            self.assertEqual(path, "/api/v1/admin/usage")
            self.assertEqual((query["start_date"], query["end_date"]), ("2026-12-24", "2026-12-24"))
            number, order = int(query["page"]), query["sort_order"]
            calls.append((order, number))
            rows.append(dict(id=100 + len(calls), created_at=(end + timedelta(seconds=len(calls))).isoformat()))
            current = sorted(rows, key=lambda row: (row["created_at"], row["id"]), reverse=order == "desc")
            offset = (number - 1) * 2
            return dict(page=number, page_size=2, pages=number+1 if offset+2<len(current) else number,
                        items=current[offset:offset+2])

        with (patch.object(app, "datetime", wraps=datetime) as clock,
              patch.object(app, "BASE_URL", "https://example.invalid"),
              patch.object(app.Client, "get", side_effect=read)):
            clock.now.return_value = end
            self.store._sync_usage()
        self.assertEqual(self.store.value["sources"]["usage"]["state"], "ok")
        self.assertEqual({row["id"] for row in self.store.value["usage_logs"]}, {2, 3, 4, 5, 6})
        self.assertEqual(len(self.store.value["usage_logs"]), 5)
        self.assertEqual(self.store.source_cursors["usage"], end.timestamp())
        self.assertEqual(calls, [("desc", 1), ("desc", 2)] + [("asc", i) for i in range(1, 5)])

    def test_ascending_usage_fallback_rejects_a_second_offset_shift_and_keeps_progress(self):
        end = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
        old_cursor = (end - timedelta(seconds=30)).timestamp()
        self.store.source_cursors["usage"] = old_cursor
        self.store.usage_history_done = True
        saved = [app.normalize_usage(dict(id=9, created_at=(end-timedelta(minutes=1)).isoformat()))]
        self.store.value["usage_logs"] = saved
        # The repeated ID spans a page boundary in both directions. An insertion
        # into the older prefix can move the ascending offset too.
        batches = [[1, 2], [2, 3], [6, 5], [5, 4]]
        orders = []

        def read(_path, query):
            orders.append(query["sort_order"])
            return dict(page=int(query["page"]), pages=3, page_size=2,
                        items=[dict(id=aid, created_at=(end-timedelta(seconds=aid)).isoformat())
                               for aid in batches.pop(0)])

        with (patch.object(app, "datetime", wraps=datetime) as clock,
              patch.object(app, "BASE_URL", "https://example.invalid"),
              patch.object(app.Client, "get", side_effect=read)):
            clock.now.return_value = end
            self.store._sync_usage()
        self.assertEqual(orders, ["desc", "desc", "asc", "asc"])
        self.assertEqual(self.store.value["sources"]["usage"]["state"], "error")
        self.assertIs(self.store.value["usage_logs"], saved)
        self.assertEqual(self.store.source_cursors["usage"], old_cursor)

    def test_history_becomes_ready_while_upstream_keeps_writing(self):
        end = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
        self.store.usage_history_before = end - timedelta(minutes=10)
        points = (-21601, -21600, -12000, -7200, -601, -600, -50)
        records = [dict(id=i, created_at=(end + timedelta(seconds=offset)).isoformat())
                   for i, offset in enumerate(points, 1)]
        orders = []

        def read(_path, query):
            number, order = int(query["page"]), query["sort_order"]
            orders.append(order)
            if len(orders) == 1:
                return dict(page=1, page_size=2, pages=1, items=[records[-1]])
            records.append(dict(id=len(records)+1, created_at=(end+timedelta(seconds=len(orders))).isoformat()))
            ordered = sorted(records, key=lambda row: row["created_at"], reverse=order == "desc")
            offset = (number - 1) * 2
            return dict(page=number, page_size=2, pages=number+1 if offset+2<len(ordered) else number,
                        items=ordered[offset:offset+2])

        with (patch.object(app, "datetime", wraps=datetime) as clock,
              patch.object(app, "DATA_RETENTION_HOURS", 6),
              patch.object(app, "BASE_URL", "https://example.invalid"),
              patch.object(app.Client, "get", side_effect=read)):
            clock.now.return_value = end
            self.store._sync_usage()
        self.assertTrue(self.store.usage_history_done)
        self.assertEqual(self.store.value["usage_history"]["state"], "ok")
        self.assertEqual(self.store.value["sources"]["usage"]["state"], "ok")
        self.assertEqual(self.store.usage_history_before, end - timedelta(hours=6))
        self.assertEqual([row["id"] for row in self.store.value["usage_logs"]], [7, 5, 4, 3, 2])
        self.assertIn("asc", orders)

    def test_incomplete_usage_backfill_keeps_its_boundary(self):
        before = datetime.now(timezone.utc) - timedelta(hours=2)
        self.store.usage_history_before = before
        good = dict(page=1, pages=1, page_size=2, items=[])
        bad = dict(page=1, pages=2, page_size=2, items=[])
        with (patch.object(app, "BASE_URL", "https://example.invalid"),
              patch.object(app.Client, "get", side_effect=[good, bad, bad])):
            self.store._sync_usage()
        self.assertEqual(self.store.usage_history_before, before)
        self.assertEqual(self.store.value["usage_history"]["state"], "error")
        self.assertEqual(self.store.value["sources"]["usage"]["state"], "ok")
        self.assertEqual(self.store.value["usage_logs"], [])
        with self.assertRaises(usage.Unavailable):
            usage.report({"range": ["24h"]}, self.store, self.fail)
        with (patch.object(app, "BASE_URL", "https://example.invalid"),
              patch.object(app.Client, "get", side_effect=[good, good])):
            self.store._sync_usage()
        self.assertEqual(self.store.usage_history_before, before - timedelta(hours=6))

    def test_approximate_usage_pages_include_all_ties_at_the_lower_bound(self):
        start = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
        end = start + timedelta(hours=1)
        rows = [{"id": aid, "created_at": (start + timedelta(seconds=seconds)).isoformat()}
                for aid, seconds in enumerate((3600, 1800, 0, 0, -1, -2), 1)]
        pages = [dict(page=number, pages=number + 1, page_size=2, total=total, items=batch)
                 for number, total, batch in ((1, 3, rows[:2]), (2, 5, rows[2:4]), (3, 9, rows[4:]))]
        client = app.Client("https://example.invalid", "")
        found = []
        with patch.object(client, "get", side_effect=pages) as read:
            client.usage_window(start, end, found.extend)
        self.assertEqual([row["id"] for row in found], [2, 3, 4])
        self.assertEqual(read.call_count, 3)
        # The estimate may differ from the number of returned rows even on the terminal page.
        for items in ([], [rows[1]]):
            final = dict(page=1, pages=1, page_size=2, total=2, items=items)
            found.clear()
            with patch.object(client, "get", return_value=final) as read:
                client.usage_window(start, end, found.extend)
            self.assertEqual(found, items)
            self.assertEqual(read.call_count, 1)

    def test_usage_pagination_rejects_order_changes_and_respects_the_page_limit(self):
        end = datetime.now(timezone.utc)
        rows = [dict(id=aid, created_at=(end - timedelta(seconds=aid)).isoformat()) for aid in (1, 2)]
        client = app.Client("https://example.invalid", "")
        start = end - timedelta(hours=1)
        with patch.object(client, "get", return_value={"items": rows[::-1]}):
            with self.assertRaises(app.UsagePaginationError):
                client.usage_window(start, end, self.fail)
        with (patch.object(app, "MAX_API_PAGES", 1),
              patch.object(client, "get", return_value={"items": rows, "page_size": 2, "pages": 2}) as read):
            with self.assertRaises(app.HistoryPageLimit):
                client.usage_window(start, end, lambda page: None)
            self.assertEqual(read.call_count, 1)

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
