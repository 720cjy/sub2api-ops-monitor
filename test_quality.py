import unittest

from app import normalize_log
import quality


class QualityTests(unittest.TestCase):
    def log(self, account, when, *, model="same-model", speed=100, ttft=1000,
            status="success"):
        row = {
            "account_id": account, "model": model, "stream": True,
            "service_tier": "standard", "reasoning_effort": "medium",
            "ts": when, "status": status, "first_token_ms": ttft,
            "output_tokens": 200, "duration_ms": 200000 / speed,
        }
        return row

    def test_short_outputs_cannot_be_marked_slow_by_longer_peers(self):
        logs = [dict(self.log(account, 1000 + n), output_tokens=tokens, first_token_ms=2000,
                     duration_ms=2000 + tokens / 50 * 1000)
                for account, tokens in (("short", 20), ("long1", 400), ("long2", 400)) for n in range(25)]
        row = next(r for r in quality.evaluate(logs, now_ts=2000)["rows"] if r["account_id"] == "short")
        self.assertIsNone(row["speed_ratio"])
        self.assertEqual(row["state"], "正常")

    def test_customer_request_and_failed_account_attempt_are_counted_separately(self):
        success = dict(self.log("b", 1003), request_id="r")
        failed = dict(self.log("a", 1000, status="error"), request_id="r", status_code=503)
        outcomes = quality.request_outcomes([success], [failed], 0)
        self.assertEqual((outcomes["requests"], outcomes["successes"]), (1, 1))
        attempts = quality.account_attempts([success], [failed], [failed])
        self.assertEqual([r["status"] for r in attempts], ["success", "error"])

    def test_final_stream_failure_beats_http_and_usage_regardless_of_arrival_order(self):
        failed = normalize_log({"created_at": "1970-01-01T00:01:40Z", "request_id": "r",
                                "kind": "stream", "status": "failed", "status_code": 200})
        self.assertEqual(failed["status"], "error")
        billed = dict(self.log("a", 300), request_id="r")
        for stamp in (90, 100, 300):
            with self.subTest(stamp=stamp):
                outcome = quality.request_outcomes([dict(billed, ts=stamp)], [failed], 0)
                self.assertEqual((outcome["requests"], outcome["failures"]), (1, 1))
        later_success = dict(failed, ts=150, status="success")
        for logs in ([later_success, failed], [failed, later_success]):
            self.assertEqual(quality.request_outcomes([billed], logs, 0)["successes"], 1)
        self.assertEqual(normalize_log({"success": False, "status_code": 200})["status"], "error")
        self.assertEqual(quality.request_outcomes([dict(billed, ts=80)],
                         [dict(failed, explicit_outcome=False)], 0)["failures"], 1)

    def test_usage_tps_needs_tokens_and_total_duration(self):
        row = self.log("1", 100)
        self.assertAlmostEqual(quality.measured_tps(row), 100)
        self.assertEqual(quality.summarize([row])["output_token_samples"], 1)
        self.assertEqual(quality.summarize([row])["speed_samples"], 1)
        self.assertIsNone(quality.measured_tps(dict(row, duration_ms=None)))
        self.assertIsNone(quality.measured_tps(dict(row, output_tokens=0)))

    def test_usage_tps_matches_sub2api_display_and_includes_nonstreaming(self):
        row = self.log("1", 100)
        self.assertAlmostEqual(quality.measured_tps(row), 100)
        self.assertAlmostEqual(quality.measured_tps(dict(row, output_tokens=13, duration_ms=14478,
                                                        stream=False, first_token_ms=None)), 13 * 1000 / 14478)
        self.assertIsNone(quality.measured_tps(dict(row, output_tokens=9)))
        self.assertIsNone(quality.measured_tps(dict(row, duration_ms=0)))

    def test_two_windows_identify_slow_account_without_mixing_models(self):
        now = 1000000
        logs = []
        for offset in (1000, quality.WINDOW_SECONDS + 1000):
            for account in ("slow", "a", "b", "c"):
                for number in range(quality.MIN_SAMPLES):
                    speed = 30 if account == "slow" else 100
                    logs.append(self.log(account, now - offset - number, speed=speed))
        for number in range(100):
            logs.append(self.log("other-model", now - 1000 - number,
                                 model="other-model", speed=30))
        result = quality.evaluate(logs, now_ts=now)
        slow = next(row for row in result["rows"] if row["account_id"] == "slow")
        self.assertEqual(slow["state"], "疑似低质量")
        self.assertAlmostEqual(slow["speed_ratio"], .3)
        self.assertTrue(slow["previous_window_degraded"])
        self.assertEqual(result["mode"], "只观察")
        self.assertEqual(result["states"]["疑似低质量"], 1)

    def test_one_window_moderate_degradation_waits_for_more_evidence(self):
        now = 1000000
        logs = [self.log(account, now - 1000 - number,
                         speed=70 if account == "slow" else 100)
                for account in ("slow", "a", "b", "c")
                for number in range(quality.MIN_SAMPLES)]
        result = quality.evaluate(logs, now_ts=now)
        slow = next(row for row in result["rows"] if row["account_id"] == "slow")
        self.assertEqual(slow["state"], "待观察")

    def test_one_window_severe_degradation_is_suspected_immediately(self):
        now = 1000000
        logs = [self.log(account, now - 1000 - number,
                         speed=30 if account == "slow" else 100)
                for account in ("slow", "a", "b", "c")
                for number in range(quality.MIN_SAMPLES)]
        result = quality.evaluate(logs, now_ts=now)
        slow = next(row for row in result["rows"] if row["account_id"] == "slow")
        self.assertEqual(slow["state"], "疑似低质量")
        self.assertFalse(slow["previous_window_degraded"])

    def test_two_peer_accounts_are_enough_but_one_is_not(self):
        now = 1000000
        logs = [self.log(account, now - 1000 - number,
                         speed=30 if account == "slow" else 100)
                for account in ("slow", "a", "b")
                for number in range(quality.MIN_SAMPLES)]
        result = quality.evaluate(logs, now_ts=now)
        slow = next(row for row in result["rows"] if row["account_id"] == "slow")
        self.assertEqual(slow["state"], "疑似低质量")
        result = quality.evaluate([row for row in logs if row["account_id"] != "b"], now_ts=now)
        slow = next(row for row in result["rows"] if row["account_id"] == "slow")
        self.assertIsNone(slow["speed_ratio"])
        self.assertEqual(slow["state"], "正常")

    def test_fixed_floor_flags_all_accounts_when_everyone_is_slow(self):
        now = 1000000
        logs = [dict(self.log(account, now - 1000 - number, speed=.9), output_tokens=13,
                     duration_ms=13000 / .9, first_token_ms=None)
                for account in ("a", "b", "c")
                for number in range(quality.MIN_ABSOLUTE_SAMPLES)]
        result = quality.evaluate(logs, now_ts=now)
        self.assertEqual(result["states"]["疑似低质量"], 3)
        self.assertTrue(all(row["absolute_tps_checked"] for row in result["rows"]))
        self.assertTrue(all(row["speed_ratio"] is None for row in result["rows"]))
        self.assertTrue(all("固定底线" in row["reasons"][0] for row in result["rows"]))

    def test_fixed_floor_uses_output_length_buckets_and_minimum_samples(self):
        now = 1000000
        short = [dict(self.log("short", now - 1000 - number, speed=1.5), output_tokens=13,
                      duration_ms=13000 / 1.5, first_token_ms=None)
                 for number in range(quality.MIN_ABSOLUTE_SAMPLES)]
        result = quality.evaluate(short, now_ts=now)
        self.assertEqual(result["rows"][0]["state"], "待观察")
        result = quality.evaluate(short[:-1], now_ts=now)
        self.assertEqual(result["rows"][0]["state"], "数据不足")

    def test_two_windows_moderate_degradation_becomes_suspected(self):
        now = 1000000
        logs = [self.log(account, now - offset - number,
                         speed=70 if account == "slow" else 100)
                for offset in (1000, quality.WINDOW_SECONDS + 1000)
                for account in ("slow", "a", "b", "c")
                for number in range(quality.MIN_SAMPLES)]
        result = quality.evaluate(logs, now_ts=now)
        slow = next(row for row in result["rows"] if row["account_id"] == "slow")
        self.assertEqual(slow["state"], "疑似低质量")
        self.assertTrue(slow["previous_window_degraded"])
        self.assertIn("连续两个 72 小时", slow["reasons"][-1])
        for hours in (24, 72, 143, 144, 168):
            with self.subTest(hours=hours):
                result = quality.evaluate(logs, now_ts=now, coverage_hours=hours)
                slow = next(row for row in result["rows"] if row["account_id"] == "slow")
                self.assertEqual(slow["persistent"], hours >= 144)
                self.assertEqual(slow["window"], f"{min(hours, 72)}h")
                self.assertEqual(slow["week_requests"], quality.MIN_SAMPLES * (1 if hours <= 72 else 2))

    def test_short_and_incomplete_coverage_do_not_claim_a_week(self):
        for ready in (True, False):
            result = quality.evaluate([], {"1": "empty"}, coverage_hours=24, assessment_ready=ready)
            self.assertEqual(result["coverage_hours"], 24 if ready else None)
            row = result["rows"][0]
            self.assertEqual(row["window"], "24h" if ready else "partial")
            self.assertIn("24 小时" if ready else "未完整同步", row["reasons"][0])

    def test_accounts_without_logs_remain_visible(self):
        result = quality.evaluate([], {"42": "empty account"}, now_ts=200000)
        self.assertEqual(result["rows"][0]["state"], "数据不足")
        self.assertEqual(result["rows"][0]["account_name"], "empty account")

    def test_seven_day_display_and_coverage_exclude_older_logs(self):
        now = quality.WEEK_SECONDS + 1000000
        old = self.log("old", now - quality.WEEK_SECONDS - 1)
        recent = self.log("recent", now - quality.WEEK_SECONDS + 1)
        result = quality.evaluate([old, recent], now_ts=now)
        self.assertEqual(result["coverage"]["request_logs"], 1)
        self.assertEqual([row["account_id"] for row in result["rows"]], ["recent"])

    def test_unknown_stream_is_not_compared_with_nonstreaming(self):
        now = 1000000
        logs = [dict(self.log("unknown", now - 1000 - n, ttft=3000), stream=None)
                for n in range(quality.MIN_SAMPLES)]
        logs += [dict(self.log(account, now - 1000 - n), stream=False)
                 for account in ("unknown", "a", "b", "c") for n in range(quality.MIN_SAMPLES)]
        result = quality.evaluate(logs, now_ts=now)
        unknown = next(row for row in result["rows"] if row["account_id"] == "unknown" and row["stream"] is None)
        self.assertIsNone(unknown["stream"])
        self.assertIsNone(unknown["speed_ratio"])
        self.assertEqual(unknown["state"], "正常")

    def test_incomplete_history_suppresses_quality_verdict(self):
        now = 1000000
        logs = [self.log(account, now - 1000 - n,
                         speed=30 if account == "slow" else 100)
                for account in ("slow", "a", "b", "c")
                for n in range(quality.MIN_SAMPLES)]
        result = quality.evaluate(logs, now_ts=now, assessment_ready=False)
        self.assertFalse(result["assessment_ready"])
        self.assertTrue(all(row["state"] == "数据不足" for row in result["rows"]))
        self.assertIn("尚未完整同步", result["rows"][0]["reasons"][0])

    def test_failure_rate_uses_completed_requests_and_keeps_causes(self):
        success = self.log("1", 100)
        limited = dict(success, status="error", status_code=429)
        server_error = dict(success, status="error", status_code=503)
        unknown = dict(success, status="recorded")
        result = quality.summarize([success, limited, server_error, unknown])
        self.assertEqual(result["failure_rate_percent"], 66.67)
        self.assertEqual(result["errors"], {"限流": 1, "上游错误": 1})
        self.assertEqual(result["attempts_with_outcome"], 3)
        self.assertFalse(result["high_failure_rate"])

    def test_high_failure_rate_is_flagged_independently_of_speed(self):
        success = self.log("1", 100)
        failed = dict(success, status="error", status_code=503)
        result = quality.evaluate([success] * 20 + [failed] * 80, now_ts=200)["rows"][0]
        self.assertEqual(result["state"], "正常")
        self.assertTrue(result["metrics"]["high_failure_rate"])
        self.assertEqual(result["metrics"]["failure_rate_percent"], 80)

    def test_duplicate_feed_reports_do_not_hide_distinct_attempts(self):
        row = dict(self.log("a", 100, status="error"), request_id="r", group_id=10, attempt_id="a")
        later = dict(row, attempt_id="b")
        other_group = dict(row, group_id=20)
        attempts = quality.account_attempts([], [row, later, other_group], [row, row])
        self.assertEqual([(r["group_id"], r["attempt_id"]) for r in attempts], [(10, "a"), (10, "b"), (20, "a")])


if __name__ == "__main__":
    unittest.main()
