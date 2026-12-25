"""Model and channel totals use the local, authenticated request-log snapshot."""
import json
import time
import unittest
from unittest.mock import patch

import app
import quality


def sample(n, **changes):
    return dict(dict(ts=n, account_id=7, group_id=19, model="alpha", platform="openai",
                     request_id=f"request-{n}", status="success", explicit_outcome=True,
                     stream=True, duration_ms=1000, first_token_ms=300), **changes)


class ModelStatsTests(unittest.TestCase):
    def test_requested_model_channels_and_half_open_range(self):
        items = [app.normalize_log(dict(model="internal", requested_model="alpha", kind="success",
                                        created_at="1970-01-01T00:00:01Z", channel_name="codex",
                                        group_name="production", request_id="r")),
                 sample(2, channel="codex", status="error"), sample(3, group_name="production"),
                 sample(4, group_id="19", group_name="19"), sample(5, platform="", model=""),
                 sample(6, model="outside"), sample(0), sample(3, ts=None), sample(4, status="recorded")]
        report = quality.model_stats(items, 1, 6)
        self.assertEqual(report["requests"], 5)
        self.assertEqual([(r["model"], r["channel"], r["successes"], r["failures"]) for r in report["rows"]],
                         [("alpha", "codex", 1, 1), ("alpha", "openai", 1, 0),
                          ("alpha", "production", 1, 0), ("未知模型", "未知渠道", 1, 0)])

    def test_final_outcome_wins_over_late_backfill_overlaps_and_http_inference(self):
        failure = sample(4, status="error")
        inferred = sample(5, request_id="request-4", explicit_outcome=False)
        earlier = sample(3, request_id="request-4")
        tie = sample(4)
        for order in ([earlier, inferred, tie, failure], [failure, tie, inferred, earlier]):
            merged = app.Store._merge_records(order, order, 0)
            for records in (merged, [dict(row, id=i) for i, row in enumerate(order, 1)]):
                row, = quality.model_stats(records, 0, 10)["rows"]
                self.assertEqual((row["requests"], row["failures"], row["successes"]), (1, 1, 0))
                self.assertIsNone(row["avg_duration_ms"])
                self.assertIsNone(row["avg_first_ms"])
        anonymous = [sample(i, id=i, request_id="") for i in range(1, 3)]
        self.assertEqual(quality.model_stats(app.Store._merge_records(anonymous, anonymous, 0), 0, 10)["requests"], 2)

    def test_unlinked_channels_and_error_ids_stay_distinct_across_overlapping_pages(self):
        inputs = [dict(channel_name="alpha", kind="success"), dict(channel_name="beta", kind="success"),
                  dict(channel_name="beta", kind="error", error_id=8),
                  dict(channel_name="beta", kind="error", error_id=9)]
        logs = [app.normalize_log(dict(item, created_at="1970-01-01T00:00:01Z", model="m")) for item in inputs]
        merged = app.Store._merge_records(logs, logs, 0)
        self.assertEqual(len(merged), 4)
        result = quality.model_stats(merged, 0, 2)
        self.assertEqual([(r["channel"], r["requests"], r["failures"]) for r in result["rows"]],
                         [("alpha", 1, 0), ("beta", 3, 2)])

    def test_success_only_means_have_independent_valid_sample_counts(self):
        values = [None, "", -1, True, "bad", 0, 10**500, float("nan"), float("inf"), []]
        items = [sample(i, duration_ms=v, first_token_ms=v) for i, v in enumerate(values)]
        items.extend([sample(20), sample(21, stream=False, duration_ms="3000"),
                      sample(22, first_token_ms=2001, duration_ms=2000),
                      sample(23, first_token_ms="500", duration_ms=None), sample(24, status="error")])
        row, = quality.model_stats(items, 0, 30)["rows"]
        self.assertEqual((row["first_samples"], row["avg_first_ms"]), (2, 400))
        self.assertEqual((row["duration_samples"], row["avg_duration_ms"]), (3, 2000))
        self.assertEqual(row["successes"], len(values) + 4)
        json.dumps(row, allow_nan=False)

    def test_excess_combinations_are_bounded_and_counted(self):
        with patch.object(quality, "MODEL_BUCKET_LIMIT", 2):
            result = quality.model_stats([sample(i, model=str(i)) for i in range(100)], 0, 100)
        self.assertTrue(result["combined"])
        self.assertEqual([r["requests"] for r in result["rows"]], [1, 1, 98])
        self.assertEqual(result["requests"], 100)

    def setUp(self):
        self.store = app.Store()
        self.now = time.time()
        for source in ("accounts", "groups", "logs"):
            self.store.value["sources"][source] = dict(state="ok", updated_at=app.now())
        self.store.group_names = {"19": "current"}
        self.store.quality_sampler.accounts = {"7": dict(groups={"19": "current"})}
        self.store.value["request_logs"] = [sample(self.now - 10, group_name="previous"),
                                            sample(self.now - 20, model="hidden-group", group_id=8),
                                            sample(self.now - 30, model="hidden-account", account_id=9)]

    @patch.object(app, "API_KEY", "adm_sc_fixture")
    def test_scoped_visibility_redaction_and_no_upstream_calls(self):
        self.store.value["request_logs"].append(sample(self.now - 15, model="private@example.test",
                                                     channel="adm_sc_hidden", message="private", user_id=22))
        with patch.object(app, "Client", side_effect=AssertionError("unexpected upstream read")):
            result = self.store.model_snapshot(self.now - 60, self.now)
        self.assertEqual(result["requests"], 2)
        self.assertEqual(result["rows"][0]["channel"], "current")
        self.assertNotRegex(json.dumps(result), "request-|private|previous|hidden|user_id|account_id|message")
        self.store.value["sources"]["accounts"]["state"] = "error"
        self.assertNotIn("rows", self.store.model_snapshot(self.now - 60, self.now))

    @patch.object(app, "API_KEY", "adm_sc_fixture")
    def test_visibility_change_during_read_invalidates_result_without_holding_poll_lock(self):
        def changed(*args):
            self.assertFalse(self.store.lock.locked())
            self.store.value["sources"]["accounts"] = {"state": "error"}
            return {"rows": [{"model": "old"}]}

        with patch.object(quality, "model_stats", side_effect=changed):
            self.assertNotIn("rows", self.store.model_snapshot(self.now - 60, self.now))

    def test_incomplete_history_retention_stale_and_missing_source(self):
        self.store.value["history"]["state"] = "partial"
        cutoff = self.now - app.DATA_RETENTION_HOURS * 3600
        self.store.value["request_logs"].append(sample(cutoff - 10, model="too-old"))
        report = self.store.model_snapshot(cutoff - 20, self.now)
        self.assertGreaterEqual(report["retained_after"], cutoff)
        self.assertEqual(report["history"], "partial")
        self.assertNotIn("too-old", json.dumps(report))
        for start, end in ((0, cutoff - 1), (None, self.now), (self.now, self.now), (0, float("nan"))):
            self.assertNotIn("rows", self.store.model_snapshot(start, end))
        for state in ("unavailable", "error", "ok"):
            self.store.value["sources"]["logs"] = dict(state=state, updated_at="2000-01-01T00:00:00Z")
            self.assertNotIn("rows", self.store.model_snapshot(self.now - 60, self.now))
