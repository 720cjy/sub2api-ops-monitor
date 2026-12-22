from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import account_monitor
from account_monitor import _DailyOverloadReader, _daily_overload, _overload_successes


class OverloadSuccessTests(unittest.TestCase):
    def test_counts_since_beijing_midnight_once_per_account(self):
        end = datetime(2026, 12, 7, 0, 30, 5, 123000, tzinfo=timezone.utc)

        def get(opener, base, key, path, params, *, timeout):
            self.assertEqual(path, '/api/v1/admin/ops/requests')
            self.assertEqual(params['start_time'], '2026-12-07T00:00:00+08:00')
            self.assertEqual(params['end_time'], end.isoformat())
            self.assertEqual(params['kind'], 'success')
            self.assertEqual((params['page_size'], params['page']), (1, 1))
            return {'total': {42: 7051, 43: 0}[params['account_id']]}

        with patch('account_monitor._get', side_effect=get) as fetch:
            counts = _overload_successes(None, 'https://example.test', '', end, [42, 43, 42])
        self.assertEqual(counts, {'42': 7051, '43': 0})
        self.assertEqual(fetch.call_count, 2)

    def test_policy_still_uses_three_hours_across_beijing_midnight(self):
        end = datetime.fromisoformat('2026-12-31T16:01:00+00:00')
        def read(path, params):
            self.assertEqual(params['start_time'], (end - timedelta(hours=3)).isoformat())
            return {'total': 0, 'page': 1, 'page_size': params['page_size'], 'pages': 1, 'items': []}
        self.assertEqual(_overload_successes(None, '', '', end, [1], read=read, hours=3), {'1': 0})
        self.assertEqual(account_monitor._overload_failures(None, '', '', end, read=read, hours=3), {})

    def test_missing_total_is_not_zero_requests(self):
        with patch('account_monitor._get', return_value={'items': []}), self.assertRaises(ValueError):
            _overload_successes(None, 'https://example.test', '', datetime.now(timezone.utc), [42])


class DailyOverloadReaderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(account_monitor, '_admin_read_meter', account_monitor._AdminReadMeter()))

    def test_background_yields_to_ordinary_requests_at_shared_watermark(self):
        now = 100.
        starts = []

        def advance(seconds):
            nonlocal now
            now += seconds

        def get(*args, **kwargs):
            starts.append(now)
            return {}

        with patch('account_monitor.time.monotonic', side_effect=lambda: now), \
             patch('account_monitor.time.sleep', side_effect=advance), patch('account_monitor._get', side_effect=get):
            for _ in range(account_monitor.OVERLOAD_SHARED_REQUEST_BUDGET):
                account_monitor.note_admin_request()
            reader = _DailyOverloadReader(None, 'https://example.test', '')
            reader.get('/failures')
            reader.get('/success')
        self.assertEqual(starts, [160., 160.6])

    def test_foreground_remains_immediate_and_sliding_budget_keeps_recent_burst(self):
        with patch.object(account_monitor, 'OVERLOAD_SHARED_REQUEST_BUDGET', 3), \
             patch('account_monitor.time.monotonic', return_value=5) as clock:
            meter = account_monitor._AdminReadMeter()
            for _ in range(3):
                meter.note()
            clock.return_value = 10
            meter.note()
            self.assertEqual(clock.return_value, 10)
            self.assertEqual(meter.reserve_background(), 65)
            clock.return_value = 65
            self.assertIsNone(meter.reserve_background())
            self.assertIsNone(meter.reserve_background())
            self.assertEqual(meter.reserve_background(), 70)

    def test_both_daily_collections_use_one_gate(self):
        with patch('account_monitor._overload_successes', return_value={'42': 1}) as successes, \
             patch('account_monitor._overload_failures', return_value={}) as failures:
            _daily_overload(None, 'https://example.test', '', datetime.now(timezone.utc), [42])
        self.assertIs(successes.call_args.kwargs['read'], failures.call_args.kwargs['read'])

    def test_429_and_later_requests_observe_cooldown_and_spacing(self):
        now = 100.
        starts = []

        def advance(seconds):
            nonlocal now
            now += seconds

        def get(*args, **kwargs):
            starts.append(now)
            if len(starts) == 1:
                raise HTTPError('https://example.test', 429, 'limited', {'Retry-After': '7'}, None)
            return {}

        with patch('account_monitor.time.monotonic', side_effect=lambda: now), \
             patch('account_monitor.time.sleep', side_effect=advance), patch('account_monitor._get', side_effect=get):
            reader = _DailyOverloadReader(None, 'https://example.test', '')
            reader.get('/failures')
            reader.get('/success')
        self.assertEqual(starts[:2], [100, 108])
        self.assertAlmostEqual(starts[2], 108.6)

    def test_retry_after_http_date_and_fallback(self):
        now = datetime(2026, 12, 7, 5, tzinfo=timezone.utc)
        with patch('account_monitor.time.time', return_value=now.timestamp()):
            after = format_datetime(now + timedelta(seconds=27), usegmt=True)
            self.assertEqual(_DailyOverloadReader._retry_after({'Retry-After': after}), 27)
            self.assertEqual(_DailyOverloadReader._retry_after(None), 60)
            self.assertEqual(_DailyOverloadReader._retry_after({'Retry-After': 'invalid'}), 60)

    def test_all_workers_respect_retry_after_beyond_the_collection_deadline(self):
        limited = HTTPError('https://example.test', 429, 'limited', {'Retry-After': '3600'}, None)
        with patch('account_monitor._get', side_effect=limited) as get:
            reader = _DailyOverloadReader(None, 'https://example.test', '')
            with self.assertRaises(TimeoutError):
                reader.get('/failures')
            with self.assertRaises(TimeoutError):
                reader.get('/success')
        get.assert_called_once()
