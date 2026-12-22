from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import gzip
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import account_monitor
from account_monitor import _cache_stats, _get, normalize, snapshot


class AccountMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.card_db = Path(self.temp.name) / 'cards.sqlite3'
        self.account = {
            'id': 7, 'name': 'Test', 'platform': 'openai', 'type': 'oauth',
            'status': 'active', 'groups': [{'name': 'A'}],
            'proxy': {'host': '127.0.0.2', 'name': 'Local', 'expires_at': 2000000000, 'password': 'secret'},
            'extra': {'email': 'test@example.test', 'codex_7d_used_percent': 47.2},
            'credentials': {'subscription_expires_at': 2000000000, 'access_token': 'secret'},
        }

    def test_allowlisted_fields_and_usage(self):
        row = normalize(self.account, {'is_available': True}, self.account['proxy'])
        self.assertTrue(row['healthy'])
        self.assertEqual(row['used_7d_percent'], 47.2)
        self.assertEqual(row['groups'], ['A'])
        self.assertEqual(row['proxy_name'], 'Local')
        self.assertIsNotNone(row['proxy_expires_at'])
        self.assertIsNotNone(row['expires_at'])
        self.assertNotIn('secret', str(row))

    def test_limited_and_disabled_are_abnormal(self):
        limited = normalize(self.account, {'is_rate_limited': True})
        self.assertEqual(limited['status'], '429 / 限流')
        self.assertEqual(limited['status_category'], 'limited')
        self.assertFalse(limited['healthy'])
        disabled = normalize({**self.account, 'status': 'disabled'}, {'is_available': True})
        self.assertEqual(disabled['status'], '账号关闭')
        self.assertEqual(disabled['status_category'], 'error')
        self.assertFalse(disabled['healthy'])

    def test_reset_card_support_and_missing_or_invalid_counts(self):
        self.assertTrue(normalize(self.account)['reset_cards_supported'])
        for changed in ({'platform': 'anthropic'}, {'type': 'apikey'}, {'type': 'setup-token'}):
            self.assertFalse(normalize({**self.account, **changed})['reset_cards_supported'])
        with patch('account_monitor._config', return_value=('https://example.invalid', 'adm_sc_synthetic')), \
             patch('account_monitor._opener'), patch('account_monitor._get') as read:
            for cards in (None, {}, {'available_count': None}):
                read.return_value = {'rate_limit_reset_credits': cards, 'credits': {'balance': '50'}}
                status, result = account_monitor.query_reset_cards(7)
                self.assertEqual(status, 200)
                self.assertIsNone(result['available_count'])
            for invalid in (False, -1, 1.2, 2**53, 'secret'):
                read.return_value = {'rate_limit_reset_credits': {'available_count': invalid}}
                status, result = account_monitor.query_reset_cards(7)
                self.assertEqual(status, 502)
                self.assertNotIn('secret', str(result))

    def test_reset_card_snapshot_requires_matching_account_and_usable_expiries(self):
        with patch('account_monitor._config', return_value=('https://example.invalid', 'synthetic-full')), \
             patch('account_monitor._opener'), patch('account_monitor._get') as read:
            read.return_value = {**self.account, 'id': 8}
            self.assertEqual(account_monitor.query_reset_cards(7)[0], 502)
            for details in ([], [{'expires_at': 'invalid'}], [{'expires_at': '2000-01-01T00:00:00Z'}]):
                read.return_value = {**self.account, 'extra': {'codex_reset_credit_snapshot': {
                    'available_count': 1, 'credits': details, 'fetched_at': 1735689600,
                }}}
                status, result = account_monitor.query_reset_cards(7)
                self.assertEqual(status, 200)
                self.assertIsNone(result['available_count'])
                self.assertEqual(result['sampled_at'], '2025-01-01T00:00:00+00:00')
            self.assertTrue(all(call.args[-1] == '/api/v1/admin/accounts/7' for call in read.call_args_list))

    def test_prepare_declines_spend_when_quota_read_is_denied(self):
        account = {**self.account, 'extra': {'codex_reset_credit_snapshot': {'available_count': 42}}}
        with patch('account_monitor._config', return_value=('https://example.invalid', 'adm_sc_synthetic')), \
             patch('account_monitor._opener'), patch('account_monitor._get') as read:
            for denied_status in (403, 404):
                read.reset_mock()
                read.side_effect = [account, HTTPError('local', denied_status, 'denied', {}, None)]
                code, result = account_monitor.ResetCardActions(self.card_db).prepare(7, 'Alice')
                self.assertEqual(code, 200)
                self.assertEqual(result['source'], 'unavailable')
                self.assertIsNone(result['available_count'])
                self.assertNotIn('use_token', result)
                self.assertEqual([call.args[-1] for call in read.call_args_list],
                                 ['/api/v1/admin/accounts/7', '/api/v1/admin/openai/accounts/7/quota'])

    def test_scoped_shadow_allows_only_quota_lookup(self):
        shadow = {**self.account, 'parent_account_id': 12}
        self.assertTrue(normalize(shadow)['reset_card_shadow'])
        self.assertTrue(normalize(shadow)['reset_cards_supported'])
        self.assertFalse(normalize(self.account)['reset_card_shadow'])
        with patch('account_monitor._config', return_value=('https://example.invalid', 'adm_sc_synthetic')), \
             patch('account_monitor._opener'), patch('account_monitor._get') as read:
            read.return_value = {'rate_limit_reset_credits': {'available_count': 2}}
            self.assertEqual(account_monitor.query_reset_cards(7)[1]['available_count'], 2)
            read.reset_mock()
            read.return_value = shadow
            code, result = account_monitor.ResetCardActions(self.card_db).prepare(7, 'Alice')
            self.assertEqual(code, 409)
            self.assertNotIn('use_token', result)
            self.assertEqual([call.args[-1] for call in read.call_args_list], ['/api/v1/admin/accounts/7'])

    def test_use_rechecks_account_access_and_eligibility_after_confirmation(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        detail_path = '/api/v1/admin/accounts/7'
        quota_path = '/api/v1/admin/openai/accounts/7/quota'
        cases = [
            (HTTPError('local', 403, 'denied', {}, None), 403),
            (HTTPError('local', 404, 'hidden', {}, None), 404),
            (HTTPError('local', 503, 'unavailable', {}, None), 502),
            ({**self.account, 'id': 8}, 502),
            ({**self.account, 'type': 'apikey'}, 400),
            ({**self.account, 'parent_account_id': 12}, 409),
        ]
        with patch('account_monitor._config', return_value=('https://example.invalid', 'adm_sc_synthetic')), \
             patch('account_monitor._opener'), patch('account_monitor._get') as read, \
             patch('account_monitor._consume_reset_card', return_value=(200, {'outcome': 'confirmed'})) as consume:
            for changed, expected_status in cases:
                with self.subTest(changed=changed):
                    read.reset_mock()
                    read.side_effect = [self.account, {'rate_limit_reset_credits': {'available_count': 1}}, changed]
                    prepared = actions.prepare(7, 'Alice')[1]
                    status, reply = actions.use(7, 'Alice', prepared['use_token'])
                    self.assertEqual((status, reply['outcome']), (expected_status, 'rejected'))
                    self.assertNotIn('operation', reply)
                    self.assertEqual(actions.latest_for([7]), {})
                    self.assertEqual(actions.use(7, 'Alice', prepared['use_token'])[0], 409)
                    self.assertEqual([call.args[-1] for call in read.call_args_list], [detail_path, quota_path, detail_path])
                    consume.assert_not_called()
            read.reset_mock()
            read.side_effect = [self.account, {'rate_limit_reset_credits': {'available_count': 1}}, self.account, {'rate_limit_reset_credits': {'available_count': 1}}]
            prepared = actions.prepare(7, 'Alice')[1]
            self.assertEqual(actions.use(7, 'Alice', prepared['use_token'])[0], 200)
            self.assertEqual([call.args[-1] for call in read.call_args_list], [detail_path, quota_path, detail_path, quota_path])
            consume.assert_called_once_with(7)

    def test_spending_requires_positive_live_balance_at_prepare_and_submit(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        live = {'source': 'live', 'available_count': 1}
        with patch('account_monitor.query_reset_cards') as query, patch('account_monitor._consume_reset_card') as send:
            for unavailable in ({'source': 'cached', 'available_count': 2}, {'source': 'cached', 'available_count': None},
                                {'source': 'live', 'available_count': 0},
                                {'source': 'unavailable', 'available_count': None}):
                query.side_effect = [(200, unavailable), (200, live), (200, unavailable)]
                self.assertNotIn('use_token', actions.prepare(7, 'Alice')[1])
                prepared = actions.prepare(7, 'Alice')[1]
                self.assertEqual(actions.use(7, 'Alice', prepared['use_token'])[0], 409)
            send.assert_not_called()

    def test_use_ticket_bound_to_query_actor_account_and_deadline(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 1})), \
             patch('account_monitor._consume_reset_card', return_value=(502, {'outcome': 'unknown'})) as consume, \
             patch('account_monitor.time.monotonic', return_value=1) as clock:
            old = actions.prepare(7, 'Alice')[1]['use_token']
            token = actions.prepare(7, 'Alice')[1]['use_token']
            for account_id, actor, value in ((8, 'Alice', token), (7, 'Bob', token), (7, 'Alice', old)):
                self.assertEqual(actions.use(account_id, actor, value)[0], 409)
            clock.return_value = 301
            self.assertEqual(actions.use(7, 'Alice', token)[0], 409)
            consume.assert_not_called()
            token = actions.prepare(7, 'Alice')[1]['use_token']
            code, result = actions.use(7, 'Alice', token)
            self.assertEqual((code, result['outcome']), (502, 'unknown'))
            self.assertEqual(actions.use(7, 'Alice', token)[0], 409)
            consume.assert_called_once_with(7)

    def test_receipt_missing_only_after_reservation_cannot_dispatch(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        observer = account_monitor.ResetCardActions(self.card_db)
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 1})), \
             patch('account_monitor._consume_reset_card', return_value=(200, {'outcome': 'confirmed'})) as send, \
             patch('account_monitor.time.time', return_value=1000) as wall:
            ticket = actions.prepare(7, 'Alice', seen='none')[1]
            self.assertEqual(observer.find(7, ticket['operation_id'])[1]['receipt_status'], 'awaiting_submission')
            self.assertEqual(observer.find(8, ticket['operation_id'])[0], 404)
            self.assertEqual(observer.latest_for([7]), {})
            wall.return_value = 1301  # The issuing worker's monotonic timer may still be valid.
            self.assertEqual(observer.find(7, ticket['operation_id'])[0], 404)
            wall.return_value = 1100  # A clock correction must not revive it after the 404.
            self.assertEqual(actions.use(7, 'Alice', ticket['use_token'])[0], 409)
            send.assert_not_called()
            old = actions.prepare(7, 'Alice')[1]
            observer.prepare(7, 'Alice')
            self.assertEqual(observer.find(7, old['operation_id'])[0], 404)
            self.assertEqual(actions.use(7, 'Alice', old['use_token'])[0], 409)
            send.assert_not_called()

    def test_first_boot_crash_before_schema_commit_recovers(self):
        child = """
import os, sqlite3, sys, account_monitor as m
sqlite3.connect = lambda *args, **kwargs: os._exit(36)
m.ResetCardActions(sys.argv[1]).latest_for([7])
"""
        interrupted = subprocess.run([sys.executable, '-B', '-c', child, str(self.card_db)],
                                     cwd=Path(account_monitor.__file__).parent, timeout=5)
        self.assertEqual(interrupted.returncode, 36)
        self.assertEqual(self.card_db.stat().st_size, 0)
        restarted = account_monitor.ResetCardActions(self.card_db)
        self.assertEqual(restarted.latest_for([7]), {})
        self.assertTrue(account_monitor.ScheduleJournal(restarted).begin(7, 'a' * 32, True))

    def test_shadow_status_from_scoped_account_projection(self):
        self.assertIsNone(normalize(self.account, scoped=True)['reset_card_shadow'])
        for changes, shadow in (({'is_shadow': True}, True), ({'is_shadow': False}, False),
                                ({'parent_account_id': 3}, True)):
            self.assertIs(normalize({**self.account, **changes}, scoped=True)['reset_card_shadow'], shadow)
        with patch('account_monitor._config', return_value=('https://fixture.invalid', 'adm_sc_synthetic')), \
             patch('account_monitor._get') as read, patch('account_monitor._opener'):
            read.side_effect = [self.account, {'rate_limit_reset_credits': {'available_count': 2}}]
            self.assertTrue(account_monitor.query_reset_cards(7, for_use=True)[1]['shadow_unknown'])
            read.side_effect = [{**self.account, 'is_shadow': True}]
            self.assertEqual(account_monitor.query_reset_cards(7, for_use=True, identity_only=True)[0], 409)
            with patch('account_monitor._request_json', side_effect=HTTPError('local', 409, 'conflict', {}, None)):
                status, result = account_monitor._consume_reset_card(7)
                self.assertEqual((status, result['outcome']), (409, 'rejected'))
                self.assertIn('若为影子账号', result['error'])

    def test_preparation_and_replay_cannot_race_an_inflight_redemption(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        started, release = Event(), Event()
        def consume(_):
            started.set()
            self.assertTrue(release.wait(3))
            return 200, {'outcome': 'confirmed'}
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 2})), \
             patch('account_monitor._consume_reset_card', side_effect=consume) as send, ThreadPoolExecutor(1) as pool:
            prepared = actions.prepare(7, 'Alice')[1]
            token = prepared['use_token']
            pending = pool.submit(actions.use, 7, 'Alice', token)
            try:
                self.assertTrue(started.wait(2))
                other = account_monitor.ResetCardActions(self.card_db)
                self.assertEqual(other.find(7, prepared['operation_id'])[1]['operation']['outcome'], 'pending')
                self.assertEqual(other.acknowledge(7, 'Bob', prepared['operation_id'])[0], 409)
                self.assertEqual(actions.use(7, 'Alice', token)[0], 409)
                self.assertEqual(actions.prepare(7, 'Bob')[0], 409)
                self.assertEqual(actions.prepare(8, 'Bob')[0], 200)
            finally:
                release.set()
            self.assertEqual(pending.result()[0], 200)
            send.assert_called_once_with(7)

    def test_unknown_restarts_block_other_operators_until_exact_acknowledgement(self):
        first = account_monitor.ResetCardActions(self.card_db, 'https://EXAMPLE.invalid/')
        second = account_monitor.ResetCardActions(self.card_db, 'https://example.invalid:443')
        other_site = account_monitor.ResetCardActions(self.card_db, 'https://example.invalid/another')
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 2})), \
             patch('account_monitor._consume_reset_card', return_value=(502, {'outcome': 'unknown'})) as send:
            a = first.prepare(7, 'Alice')[1]
            b = second.prepare(7, 'Bob')[1]
            first.use(7, 'Alice', a['use_token'])
            op = a['operation_id']
            self.assertEqual(second.prepare(7, 'Bob')[1]['operation']['outcome'], 'unknown')
            self.assertEqual(second.use(7, 'Bob', b['use_token'])[0], 409)
            self.assertEqual(second.acknowledge(7, 'Bob', b['operation_id'])[0], 409)
            self.assertEqual(second.acknowledge(8, 'Bob', op)[0], 409)
            self.assertEqual(other_site.find(7, op)[0], 404)
            self.assertEqual(second.latest_for([8]), {})
            self.assertEqual(second.acknowledge(7, 'Bob', op)[0], 200)
            self.assertEqual(first.acknowledge(7, 'Alice', op)[0], 409)
            self.assertEqual(first.prepare(7, 'Alice')[0], 200)
            send.assert_called_once()

    def test_old_card_ledger_keeps_receipts_without_submission_timestamp(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        with closing(sqlite3.connect(self.card_db)) as db, db:
            db.execute("""CREATE TABLE operations (seq INTEGER PRIMARY KEY, site TEXT, account_id INTEGER,
                        id TEXT UNIQUE, outcome TEXT, message TEXT, updated_at TEXT, operator TEXT, reviewed_by TEXT)""")
            db.execute("INSERT INTO operations VALUES (1,?,7,?,'confirmed',NULL,?,'Alice',NULL)",
                       (actions.site, 'a' * 32, '2026-12-10T02:01:00Z'))
        operation = actions.latest_for([7])['7']
        self.assertEqual(operation['outcome'], 'confirmed')
        self.assertNotIn('submitted_at', operation)
        with actions._db() as db:
            self.assertIn('submitted_at', [row['name'] for row in db.execute('PRAGMA table_info(operations)')])

    def test_confirmed_receipt_can_be_recovered_after_more_operations_without_revealing_card_counts(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 2})), \
             patch('account_monitor._consume_reset_card', return_value=(200, {
                 'outcome': 'confirmed', 'available_count': 1, 'warning': '缓存刷新失败'})):
            first = actions.prepare(7, 'Alice')[1]
            _, immediate = actions.use(7, 'Alice', first['use_token'])
            second = actions.prepare(7, 'Bob')[1]
            actions.use(7, 'Bob', second['use_token'])
            restarted = account_monitor.ResetCardActions(self.card_db)
            code, old = restarted.find(7, first['operation_id'])
            self.assertEqual(code, 200)
            self.assertEqual(old['operation'], immediate['operation'])
            self.assertEqual(old['operation']['warning'], '缓存刷新失败')
            self.assertEqual(old['operation']['outcome'], 'confirmed')
            self.assertNotIn('available_count', old['operation'])
            latest = restarted.latest_for([7])['7']
            self.assertEqual(latest['id'], second['operation_id'])
            self.assertGreater(latest['seq'], old['operation']['seq'])

    def test_rejected_receipt_preserves_the_original_reason(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 2})), \
             patch('account_monitor._consume_reset_card', return_value=(409, {'outcome': 'rejected', 'error': '没有可用卡'})):
            prepared = actions.prepare(7, 'Alice')[1]
            code, result = actions.use(7, 'Alice', prepared['use_token'])
            self.assertEqual(code, 409)
            self.assertEqual(result['operation']['error'], result['error'])
            self.assertEqual(actions.find(7, prepared['operation_id'])[1]['operation'], result['operation'])

    def test_process_exit_after_durable_intent_leaves_manual_review(self):
        child = """
import os, sys, account_monitor as m
m.query_reset_cards = lambda *args, **kw: (200, {'source': 'live', 'available_count': 1})
m._consume_reset_card = lambda _: os._exit(26)
a = m.ResetCardActions(sys.argv[1])
receipt = a.prepare(7, 'Alice')[1]
a.use(7, 'Alice', receipt['use_token'])
"""
        crashed = subprocess.run([sys.executable, '-B', '-c', child, str(self.card_db)],
                                 cwd=Path(account_monitor.__file__).parent, timeout=10)
        self.assertEqual(crashed.returncode, 26)
        restarted = account_monitor.ResetCardActions(self.card_db)
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 2})):
            code, result = restarted.prepare(7, 'Bob')
            self.assertEqual(code, 409)
            self.assertEqual(result['operation']['outcome'], 'unknown')
            self.assertEqual(restarted.acknowledge(7, 'Bob', result['operation']['id'])[0], 200)

    def test_missing_store_prevents_post_and_finalization_failure_never_allows_replay(self):
        actions = account_monitor.ResetCardActions(self.card_db)
        with patch('account_monitor.query_reset_cards', return_value=(200, {'source': 'live', 'available_count': 2})), \
             patch('account_monitor._consume_reset_card', return_value=(200, {'outcome': 'confirmed'})) as send:
            before = actions.prepare(7, 'Alice')[1]
            backup = self.card_db.with_suffix('.backup')
            self.card_db.rename(backup)
            self.assertEqual(actions.use(7, 'Alice', before['use_token'])[0], 503)
            self.assertFalse(self.card_db.exists())
            send.assert_not_called()
            backup.rename(self.card_db)
            with closing(sqlite3.connect(self.card_db)) as db:
                db.execute("""CREATE TRIGGER full_disk BEFORE UPDATE ON operations
                              BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END""")
            after = actions.prepare(7, 'Alice')[1]
            status, result = actions.use(7, 'Alice', after['use_token'])
            self.assertEqual((status, result['outcome']), (502, 'unknown'))
            self.assertEqual(actions.latest_for([7])['7']['outcome'], 'unknown')
            self.assertEqual(actions.prepare(7, 'Bob')[0], 409)
            self.assertEqual(actions.acknowledge(7, 'Bob', after['operation_id'])[0], 503)
            send.assert_called_once()

    def test_consumption_decodes_business_receipt_and_preserves_partial_success(self):
        cases = [
            ({'code': 'ok', 'quota': {'rate_limit_reset_credits': {'available_count': 0}}}, 'confirmed', 200),
            ({'code': 'success', 'warning_code': 'account_state_recovery_failed'}, 'confirmed', 200),
            ({'code': 'no_credit'}, 'rejected', 409),
            ({'code': 'unrecognized'}, 'unknown', 502),
            ({}, 'unknown', 502),
        ]
        with patch('account_monitor._config', return_value=('https://example.invalid', 'synthetic')), \
             patch('account_monitor._opener'), patch('account_monitor._request_json') as send:
            for receipt, outcome, status in cases:
                send.return_value = {**receipt, 'account': {'credentials': 'private-canary'}}
                code, result = account_monitor._consume_reset_card(7)
                self.assertEqual((code, result['outcome']), (status, outcome))
                self.assertNotIn('private-canary', str(result))
                if 'warning_code' in receipt:
                    self.assertEqual(result['warning'], '账号状态恢复失败')
                if 'quota' in receipt:
                    self.assertEqual(result['available_count'], 0)
                request = send.call_args.args[1]
                self.assertEqual(request.full_url, 'https://example.invalid/api/v1/admin/openai/accounts/7/reset-quota')
                self.assertEqual((request.method, request.data), ('POST', b'{}'))
            send.reset_mock()
            send.side_effect = TimeoutError('private-canary')
            code, result = account_monitor._consume_reset_card(7)
            self.assertEqual((code, result['outcome']), (502, 'unknown'))
            self.assertNotIn('private-canary', str(result))
            send.assert_called_once()

    def test_quota_reset_uses_absolute_timestamp_or_sample_plus_countdown(self):
        extra = {
            'codex_7d_used_percent': 12,
            'codex_usage_updated_at': '2026-12-01T05:29:30Z',
            'codex_7d_reset_after_seconds': 3600,
        }
        row = normalize({**self.account, 'extra': extra})
        self.assertEqual(row['quota_7d_sampled_at'], '2026-12-01T05:29:30+00:00')
        self.assertEqual(row['quota_7d_resets_at'], '2026-12-01T06:29:30+00:00')
        extra['codex_7d_reset_at'] = '2026-12-02T00:00:00Z'
        row = normalize({**self.account, 'extra': extra})
        self.assertEqual(row['quota_7d_resets_at'], '2026-12-02T00:00:00+00:00')

    def test_scheduling_stopped_is_distinct_from_limit_and_error(self):
        account = {**self.account, 'schedulable': False}
        for availability in ({'is_available': False}, {'is_rate_limited': True}, {'has_error': True}):
            row = normalize(account, availability)
            self.assertEqual(row['status'], '调度停止')
            self.assertEqual(row['status_category'], 'stopped')
            self.assertFalse(row['healthy'])
        self.assertEqual(normalize(self.account, {'has_error': True})['status_category'], 'error')

    def test_token_expiry_is_not_subscription_expiry(self):
        row = normalize({**self.account, 'credentials': {'expires_at': 1000000000}})
        self.assertIsNone(row['expires_at'])
        self.assertEqual(row['status'], '状态待确认')

    def test_monitor_prefers_subscription_expiry_over_token_and_scheduling_expiry(self):
        row = normalize({**self.account, 'expires_at': 2000000000, 'credentials': {
            'expires_at': 1000000000, 'subscription_expires_at': '2026-12-31T23:59:00+08:00',
        }})
        self.assertEqual(row['expires_at'], '2026-12-31T15:59:00+00:00')
        row = normalize({'subscription_expires_at': '2026-12-31T23:59:00+08:00',
                         'credentials': {'subscription_expires_at': 'invalid'}})
        self.assertEqual(row['expires_at'], '2026-12-31T15:59:00+00:00')

    def test_only_current_listed_proxy_is_displayed(self):
        self.assertEqual(normalize(self.account)['proxy_name'], '')
        row = normalize(self.account, {}, {'name': 'Current IP', 'expires_at': 2000000000})
        self.assertEqual(row['proxy_name'], 'Current IP')

    def test_scoped_directory_preserves_visible_ids_and_unknown_proxy(self):
        row = normalize({'id': 1, 'group_ids': [3, 3, 6, -1, True]})
        self.assertEqual(row['groups'], ['#3', '#6'])
        self.assertEqual(row['groups_scope'], 'visible')
        self.assertEqual(row['proxy_state'], 'unknown')
        row = normalize({'id': 1, 'group_ids': []})
        self.assertEqual(row['groups_scope'], 'visible')
        self.assertEqual(row['groups'], [])
        row = normalize({'id': 1, 'groups': [], 'proxy_id': None})
        self.assertEqual(row['groups_scope'], 'full')
        self.assertEqual(row['proxy_state'], 'not_configured')
        self.assertNotIn('127.0.0.2', str(row))

    def test_cache_since_beijing_midnight_weights_tokens_across_utc_dates(self):
        def log(id, account, time, uncached, written, cached):
            return {'id': id, 'account_id': account, 'created_at': time, 'input_tokens': uncached,
                    'cache_creation_tokens': written, 'cache_read_tokens': cached}

        repeated = log(7, 7, '2026-12-02T00:10:00Z', 10, 10, 80)
        pages = [
            {'pages': 4, 'items': [
                log(8, 7, '2026-12-02T00:30:00Z', 0, 0, 1000), repeated,
            ]},
            {'pages': 4, 'items': [
                repeated, log(6, 8, '2026-12-01T23:45:00Z', 100, 0, 0),
                log(5, 7, '2026-12-01T16:00:00Z', 200, 0, 100),
                log(4, 9, '2026-12-01T16:00:00Z', 0, 0, 0),
                log(3, 7, '2026-12-01T15:59:59Z', 0, 0, 1000),
            ]},
        ]
        end = datetime(2026, 12, 2, 0, 30, tzinfo=timezone.utc)
        with patch('account_monitor._get', side_effect=pages) as get:
            samples = _cache_stats(None, 'https://example.test', 'unused', end)
        self.assertEqual(samples['7'], {'requests': 2, 'input_tokens': 400, 'cache_read_tokens': 180})
        self.assertEqual(samples['8'], {'requests': 1, 'input_tokens': 100, 'cache_read_tokens': 0})
        self.assertEqual(samples['9'], {'requests': 1, 'input_tokens': 0, 'cache_read_tokens': 0})
        self.assertEqual(get.call_count, 2)
        params = get.call_args.args[4]
        self.assertEqual((params['start_date'], params['end_date'], params['timezone']),
                         ('2026-12-02', '2026-12-02', 'Asia/Shanghai'))
        self.assertEqual(params['page_size'], 1000)
        self.assertEqual(params['exact_total'], 'false')

    def test_usage_response_with_or_without_gzip(self):
        body = b'{"code":0,"data":{"items":[]}}'
        for headers, payload in [({}, body), ({'Content-Encoding': 'gzip'}, gzip.compress(body))]:
            with self.subTest(headers=headers):
                response = BytesIO(payload)
                response.headers = headers
                opener = Mock()
                opener.open.return_value = response
                self.assertEqual(_get(opener, 'https://example.test', 'unused', '/usage'), {'items': []})
                request = opener.open.call_args.args[0]
                self.assertEqual(request.get_header('Accept-encoding'), 'gzip')


class ScheduleJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = account_monitor.ResetCardActions(Path(self.temp.name) / 'ledger.sqlite3', site='https://test.invalid')
        self.journal = account_monitor.ScheduleJournal(self.store)

    def test_legacy_migration_pending_and_old_directory_is_overlaid(self):
        with self.store._db() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 0)
        self.assertIsNone(self.journal.pending(17))
        self.journal.begin(17, 'a'*32, False)
        stale = {'accounts': [{'id': 17, 'schedulable': True, 'used_7d_percent': 30}], 'directory_started_at': 1.0}
        self.assertIsNone(self.journal.changes(stale)[17]['schedulable'])
        self.assertEqual(self.journal.changes(stale)[17]['schedule_operation_id'], 'a'*32)
        state = {'id': 17, 'schedulable': False, 'status': '调度停止', 'status_category': 'stopped', 'healthy': False}
        with patch.object(account_monitor.time, 'time', return_value=2.0):
            self.journal.finish(17, 'a'*32, state)
        self.assertEqual(self.journal.changes(stale), {17: {**state, 'schedule_revision': 3}})
        self.assertTrue(stale['accounts'][0]['schedulable'])
        self.assertEqual(self.journal.changes({**stale, 'directory_started_at': 3.0}), {})

    def test_isolated_reader_consumes_external_observation_over_previous_receipt(self):
        reader = account_monitor.ScheduleJournal(account_monitor.ResetCardActions(
            self.store.database, site='https://test.invalid'))
        old = {'id': 17, 'schedulable': False, 'status': '调度停止', 'status_category': 'stopped', 'healthy': False}
        new = {'id': 17, 'schedulable': True, 'status': '正常', 'status_category': 'normal', 'healthy': True}
        snapshot = {'accounts': [new.copy()], 'directory_started_at': 1.0}
        self.journal.begin(17, 'a'*32, False)
        self.journal.finish(17, 'a'*32, old)
        self.assertEqual(reader.changes(snapshot), {17: {**old, 'schedule_revision': 3}})
        reader.observe(17, new)
        self.assertEqual(self.journal.changes(snapshot), {17: {**new, 'schedule_revision': 3}})

    def test_receipt_visibility_checks_only_budgeted_candidates_once(self):
        def access(account_id, **options):
            self.assertTrue(options['identity_only'])
            return {1:200, 2:403, 3:404, 4:503}[account_id], {}
        with patch.object(account_monitor, 'query_reset_cards', side_effect=access) as check:
            self.assertEqual(account_monitor.receipt_access([]), ({}, {}))
            self.assertEqual(account_monitor.receipt_access([1,1,2,3,4,5,6]), ({
                1:'visible', 2:'denied', 3:'denied', 4:'unavailable', 5:'deferred', 6:'deferred'}, {1: {}}))
        self.assertEqual(check.call_count, 4)

    def test_truncated_or_missing_schedule_schema_fails_closed(self):
        self.journal.begin(17, 'a'*32, False)
        with self.store._db() as db:
            db.execute('DROP TABLE schedule_operations')
        with self.assertRaises(sqlite3.DatabaseError):
            self.journal.begin(17, 'b'*32, True)
        self.store.database.write_bytes(b'')
        with self.assertRaises(sqlite3.DatabaseError):
            self.journal.pending(17)


class OverloadRateTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(account_monitor, '_attempt_detail_cache', account_monitor._AttemptDetailCache()))
        self.enterContext(patch.dict(os.environ, {'OPS_ACCOUNT_OVERLOAD_ENABLED': 'true'}))
        self.enterContext(patch.object(account_monitor, '_daily_future', None))
        self.enterContext(patch.object(account_monitor, '_daily_scope', None))
        self.enterContext(patch.object(account_monitor, '_snapshot', None))
        self.enterContext(patch.object(account_monitor, '_retry_after', 0))
        self.enterContext(patch.object(account_monitor, '_last_error', ''))

    def test_recovered_retries_use_attempt_account_time_and_error_message(self):
        end = datetime(2026, 12, 2, 0, 30, tzinfo=timezone.utc)
        start = datetime.fromisoformat('2026-12-02T00:00:00+08:00')

        def attempt(account, when, status, request, **fields):
            return {'account_id': account, 'at_unix_ms': int(when.timestamp() * 1000),
                    'upstream_status_code': status, 'upstream_request_id': request,
                    'kind': 'http_error', **fields}

        recovered = attempt(7, start, 503, 'a', upstream_response_body='{"code":"server_is_overloaded"}')
        attempts = [
            recovered, attempt(7, start + timedelta(seconds=1), 503, 'b', message='Scheduled maintenance'),
            attempt(8, start + timedelta(seconds=2), 503, 'c', detail='Our servers are currently overloaded'),
            attempt(8, start + timedelta(seconds=3), 429, 'd', message='server_is_overloaded'),
            attempt(9, start - timedelta(milliseconds=1), 503, 'early', message='server_is_overloaded'),
            attempt(9, end, 503, 'late', message='server_is_overloaded'),
        ]
        rows = [{'id': log_id, 'created_at': (end - timedelta(seconds=1)).isoformat(),
                 'request_id': 'one-logical-request', 'account_id': 99, 'status_code': 502}
                for log_id in (101, 102)]
        details = {101: dict(rows[0], upstream_errors=json.dumps(attempts)),
                   102: dict(rows[1], upstream_errors=json.dumps([recovered]))}
        endpoint = '/api/v1/admin/ops/upstream-errors'

        window_end = end
        detail_reads = []
        def get(opener, base, key, path, params=None, **kwargs):
            if path == endpoint:
                self.assertEqual((params['start_time'], params['end_time']),
                                 (start.isoformat(), window_end.isoformat()))
                self.assertEqual(params['view'], 'all')
                self.assertNotIn('status_codes', params)
                return {'items': rows, 'pages': 1, 'total': 2, 'page': 1, 'page_size': params['page_size']}
            self.assertTrue(path.startswith(endpoint + '/'))
            detail_reads.append(path)
            return details[int(path.rsplit('/', 1)[1])]

        with patch('account_monitor._get', side_effect=get):
            failures = account_monitor._overload_failures(None, 'https://example.test', 'unused', end)
            self.assertEqual(failures, {'7': {'failed': 2, 'overloaded': 1}, '8': {'failed': 2, 'overloaded': 1}})
            window_end += timedelta(hours=1)
            later = account_monitor._overload_failures(None, 'https://example.test', 'unused', window_end)
            self.assertEqual(later, {**failures, '9': {'failed': 1, 'overloaded': 1}})
            self.assertEqual(len(detail_reads), 2)

    def test_partial_cold_scan_retains_more_than_old_cache_and_only_reads_remaining(self):
        import threading

        end = datetime(2026, 12, 7, 10, tzinfo=timezone.utc)
        stamp = (end - timedelta(minutes=30)).isoformat()
        listing = [{'id': i} for i in range(1, 1601)]
        detail_ids = set()
        budget = 1300
        lock = threading.Lock()

        def read(path, params=None):
            if params:
                start = (params['page'] - 1) * 500
                return {'items': listing[start:start+500], 'total': len(listing), 'pages': 4}
            i = int(path.rsplit('/', 1)[-1])
            with lock:
                if len(detail_ids) >= budget:
                    raise TimeoutError('simulated collection budget')
                self.assertNotIn(i, detail_ids)
                detail_ids.add(i)
            return {'id': i, 'created_at': stamp, 'account_id': 1,
                    'upstream_status_code': 503, 'upstream_error_message': 'server_is_overloaded'}

        with self.assertRaises(TimeoutError):
            account_monitor._overload_failures(None, 'https://example.test', 'unused', end, read=read)
        first = detail_ids.copy()
        self.assertEqual(len(first), 1300)
        detail_ids.clear()
        budget = 300
        result = account_monitor._overload_failures(
            None, 'https://example.test', 'unused', end + timedelta(hours=1), read=read)
        self.assertFalse(first & detail_ids)
        self.assertEqual(len(detail_ids), 300)
        self.assertEqual(result['1'], {'failed': 1600, 'overloaded': 1600})

    def test_detail_cache_bounds_both_attempt_count_and_rows(self):
        cache = account_monitor._AttemptDetailCache()
        with patch.object(account_monitor, 'DAILY_LOG_LIMIT', 2), patch.object(account_monitor, 'DAILY_ATTEMPT_CACHE_LIMIT', 3):
            cache.remember(b'site', 1, 0, [None, None])
            cache.remember(b'site', 2, 0, [None, None])
            self.assertEqual(cache.partition(b'site', {1, 2}, 0)[1], [1])
            cache.remember(b'site', 3, 0, [])
            cache.remember(b'site', 4, 0, [])
            self.assertEqual(cache.partition(b'site', {2, 3, 4}, 0)[1], [2])
            self.assertEqual(cache.attempts, 0)

    def test_detail_fallback_requires_an_explicit_upstream_status(self):
        end = datetime(2026, 12, 2, 0, 30, tzinfo=timezone.utc)
        start = (end - timedelta(hours=24)).timestamp()
        row = {'id': 4, 'created_at': (end - timedelta(minutes=1)).isoformat(), 'account_id': 7,
               'status_code': 503, 'upstream_error_message': 'server_is_overloaded'}
        self.assertEqual(account_monitor._failed_attempts(row, start, end.timestamp()), [])
        attempts = account_monitor._failed_attempts(dict(row, upstream_status_code=503), start, end.timestamp())
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0][1])
        with self.assertRaisesRegex(ValueError, '时区'):
            account_monitor._failed_attempts(dict(row, upstream_status_code=503, created_at='2026-12-02T00:15:00'),
                                             start, end.timestamp())

    def mock_samples(self, *, failures=None, success_error=None, cache_error=None, pending=None):
        accounts = [{'id': id, 'status': 'active'} for id in (1, 2, 3, 4)]
        directory = {'/api/v1/admin/accounts': {'total': len(accounts), 'items': accounts},
                     '/api/v1/admin/proxies': {'items': [], 'total': 0},
                     '/api/v1/admin/ops/account-availability': {'account': {}}}
        cache = {str(id): {'requests': 1, 'input_tokens': 100, 'cache_read_tokens': 25} for id in (1, 2, 3, 4)}
        successes = {'1': 18, '2': 0, '3': 0, '4': 1}
        if failures is None:
            failures = {'1': {'failed': 2, 'overloaded': 1}, '2': {'failed': 2, 'overloaded': 2}}
        self.enterContext(patch('account_monitor._config', return_value=('https://example.test', 'unused')))
        self.enterContext(patch('account_monitor._opener'))
        self.enterContext(patch('account_monitor._get', side_effect=lambda op, base, key, path, *args, **kwargs: directory[path]))
        self.enterContext(patch('account_monitor._cache_stats', return_value=cache, side_effect=cache_error))
        self.enterContext(patch('account_monitor._overload_successes', return_value=successes, side_effect=success_error))
        if isinstance(failures, Exception):
            self.enterContext(patch('account_monitor._overload_failures', side_effect=failures))
        else:
            self.enterContext(patch('account_monitor._overload_failures', return_value=failures))

        def submit(fn, *args):
            if pending is not None:
                return pending
            future = Future()
            try:
                future.set_result(fn(*args))
            except Exception as exc:
                future.set_exception(exc)
            return future

        return self.enterContext(patch.object(account_monitor._daily_pool, 'submit', side_effect=submit))

    def test_daily_denominator_combines_daily_successes_and_failures(self):
        self.mock_samples()
        data = snapshot()
        self.assertFalse(data['overload_503_pending'])
        self.assertIn('overload_503_sampled_at', data)
        rows = {row['id']: row for row in data['accounts']}
        for account, total, overloaded, rate in [(1, 20, 1, 5.0), (2, 2, 2, 100.0),
                                                 (3, 0, 0, None), (4, 1, 0, 0.0)]:
            with self.subTest(account=account):
                self.assertEqual(rows[account]['overload_503_sample_today'], {'requests': total, 'overloaded': overloaded})
                self.assertEqual(rows[account]['overload_503_rate_today'], rate)
                self.assertEqual(rows[account]['cache_hit_rate_today'], 25.0)

    def test_pending_poll_reuses_job_then_atomically_publishes_completed_rows(self):
        future = Future()
        submit = self.mock_samples(pending=future)
        first = snapshot()
        self.assertTrue(first['overload_503_pending'])
        self.assertIs(snapshot(), first)
        refreshed = snapshot(force=True)
        self.assertTrue(refreshed['overload_503_pending'])
        submit.assert_called_once()
        _, *args = submit.call_args.args
        future.set_result(account_monitor._daily_overload(*args))
        completed = snapshot()
        self.assertFalse(completed['overload_503_pending'])
        self.assertEqual(completed['updated_at'], refreshed['updated_at'])
        self.assertEqual(completed['accounts'][0]['overload_503_rate_today'], 5.0)
        self.assertEqual(completed['accounts'][0]['cache_hit_rate_today'], 25.0)
        self.assertTrue(refreshed['overload_503_pending'])
        self.assertIsNone(refreshed['accounts'][0]['overload_503_rate_today'])
        self.assertIs(snapshot(), completed)
        submit.assert_called_once()

    def test_running_overload_scan_does_not_carry_over_at_beijing_midnight(self):
        old, new = Future(), Future()
        old.set_running_or_notify_cancel()
        end = datetime.fromisoformat('2026-12-31T15:59:59+00:00')
        with patch.object(account_monitor._daily_pool, 'submit', side_effect=[old, new]) as submit:
            for offset in (0, 1, 2):
                account_monitor._start_daily_overload(None, 'https://example.test', 'unused',
                                                      end + timedelta(seconds=offset), [{'id': 7}])
        self.assertEqual(submit.call_count, 2)
        old.set_result((end.isoformat(), {7: {'requests': 1, 'overloaded': 1}}))
        self.assertIs(account_monitor._daily_future, new)
        self.assertTrue(account_monitor._finish_daily_overload({'overload_503_pending': True})['overload_503_pending'])

    def test_error_sampling_failure_keeps_account_usage_without_inventing_zero(self):
        self.mock_samples(failures=TimeoutError('mock upstream timeout'))
        with self.assertLogs(level='WARNING'):
            data = snapshot()
        self.assertTrue(data['warning'])
        self.assertFalse(data['overload_503_pending'])
        for row in data['accounts']:
            self.assertEqual(row['cache_hit_rate_today'], 25.0)
            self.assertIsNone(row['overload_503_sample_today'])
            self.assertIsNone(row['overload_503_rate_today'])

    def test_missing_daily_successes_do_not_turn_failures_into_a_hundred_percent_rate(self):
        self.mock_samples(success_error=TimeoutError('mock day total timeout'))
        with self.assertLogs(level='WARNING'):
            data = snapshot()
        for row in data['accounts']:
            self.assertEqual(row['cache_hit_rate_today'], 25.0)
            self.assertIsNone(row['overload_503_sample_today'])
            self.assertIsNone(row['overload_503_rate_today'])

    def test_failing_daily_cache_sample_preserves_daily_overload_statistics(self):
        self.mock_samples(cache_error=TimeoutError('mock cache timeout'))
        with self.assertLogs(level='WARNING'):
            data = snapshot()
        self.assertTrue(data['warning'])
        self.assertIsNone(data['accounts'][0]['cache_sample_today'])
        self.assertIsNone(data['accounts'][0]['cache_hit_rate_today'])
        self.assertEqual(data['accounts'][0]['overload_503_rate_today'], 5.0)


class AccountSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('account_monitor._snapshot', None))
        self.enterContext(patch('account_monitor._last_error', ''))
        self.enterContext(patch('account_monitor._retry_after', 0))
        self.enterContext(patch('account_monitor._changes_during_refresh', {}))
        self.row = {'id': 3, 'status': '正常', 'status_category': 'normal', 'healthy': True, 'schedulable': True}
        self.result = {'accounts': [self.row], 'total': 1, 'updated_at': '2026-12-02T02:00:00+00:00'}
        self.clock = self.enterContext(patch('account_monitor.time.monotonic', return_value=1000))
        self.wall = self.enterContext(patch('account_monitor.time.time',
                                             return_value=datetime.fromisoformat(self.result['updated_at']).timestamp()))
        self.collect = self.enterContext(patch('account_monitor._collect', return_value=self.result))

    def test_hourly_cache_and_manual_force_share_cooldown(self):
        self.assertIs(snapshot(), snapshot(force=True))
        self.clock.return_value += 60
        snapshot(force=True)
        self.assertEqual(self.collect.call_count, 2)
        self.clock.return_value += 3599
        self.wall.return_value += 3599
        snapshot()
        self.assertEqual(self.collect.call_count, 2)
        self.clock.return_value += 1
        self.wall.return_value += 1
        snapshot()
        self.assertEqual(self.collect.call_count, 3)

    def test_midnight_invalidates_even_recent_snapshot_and_masks_both_metrics_during_retries(self):
        stamp = '2026-12-31T15:59:59+00:00'
        self.result.update(updated_at=stamp, cache_sampled_at=stamp, overload_503_sampled_at=stamp)
        self.row.update(cache_sample_today={'requests': 3}, cache_hit_rate_today=75,
                        overload_503_sample_today={'requests': 3}, overload_503_rate_today=0)
        self.wall.return_value = datetime.fromisoformat(stamp).timestamp()
        first = snapshot()
        self.wall.return_value += 1
        self.collect.side_effect = TimeoutError()
        with self.assertLogs(level='WARNING'):
            stale = snapshot()
        self.assertTrue(stale['stale'])
        self.assertIn('北京时间', stale['warning'])
        self.assertEqual(stale['accounts'][0]['id'], 3)
        self.assertIsNone(stale['cache_sampled_at'])
        self.assertIsNone(stale['overload_503_sampled_at'])
        for field in ('cache_hit_rate_today', 'cache_sample_today', 'overload_503_rate_today', 'overload_503_sample_today'):
            self.assertIsNone(stale['accounts'][0][field])
        self.assertEqual(first['accounts'][0]['cache_hit_rate_today'], 75)
        self.assertEqual(snapshot(force=True), stale)
        self.assertEqual(self.collect.call_count, 2)
        self.clock.return_value += 60
        self.collect.side_effect = None
        self.collect.return_value = dict(self.result, updated_at='2026-12-31T16:00:00+00:00', accounts=[])
        self.assertEqual(snapshot()['accounts'], [])

    def test_collection_started_yesterday_cannot_publish_old_rates(self):
        self.row.update(cache_hit_rate_today=87, overload_503_rate_today=6)
        self.result['updated_at'] = '2026-12-01T15:59:59+00:00'
        stale = snapshot()
        self.assertIsNone(stale['accounts'][0]['cache_hit_rate_today'])
        self.assertIsNone(stale['accounts'][0]['overload_503_rate_today'])
        self.assertTrue(stale['stale'])

    def test_concurrent_refresh_preserves_confirmed_account_change_and_metrics(self):
        started, release = Event(), Event()
        self.row['cache_hit_rate_today'] = 75.0
        snapshot()
        self.clock.return_value += 61

        def delayed():
            started.set()
            if not release.wait(3):
                raise AssertionError('refresh did not complete')
            return self.result

        self.collect.side_effect = delayed
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(snapshot, force=True)
            self.assertTrue(started.wait(2))
            try:
                state = account_monitor.update_account({'id': 3, 'schedulable': False, 'status': 'active',
                                                        'credentials': {'access_token': 'canary'}})
                self.assertEqual(state['status'], '调度停止')
                self.assertNotIn('canary', str(state))
                self.assertFalse(snapshot()['accounts'][0]['schedulable'])
            finally:
                release.set()
            updated = pending.result(timeout=2)['accounts'][0]
        self.assertFalse(updated['schedulable'])
        self.assertEqual(updated['cache_hit_rate_today'], 75.0)
        self.assertIsNotNone(snapshot()['accounts'][0]['schedulable'])
        self.assertEqual(self.collect.call_count, 2)
        enabled = account_monitor.update_account({'id': 3, 'schedulable': True, 'status': 'active'})
        self.assertEqual(enabled['status'], '状态待确认')

    def test_bad_upstream_preserves_stale_data_with_sanitized_error_and_backoff(self):
        snapshot()
        self.clock.return_value += 61
        self.collect.side_effect = HTTPError('https://hidden.test', 403, 'private canary', {}, None)
        with self.assertLogs(level='WARNING') as captured:
            stale = snapshot(force=True)
        self.assertTrue(stale['stale'])
        self.assertEqual(stale['accounts'], [self.row])
        self.assertIn('HTTP 403', stale['warning'])
        self.assertNotIn('canary', str(stale) + str(captured.output))
        self.assertTrue(snapshot()['stale'])
        self.assertEqual(self.collect.call_count, 2)
        self.wall.return_value += 24 * 3600
        with self.assertRaisesRegex(account_monitor.SnapshotUnavailable, '上次快照已过期'):
            snapshot()

    def test_cold_failure_is_safe_and_backed_off(self):
        self.collect.side_effect = RuntimeError('private canary')
        with self.assertLogs(level='WARNING'), self.assertRaises(account_monitor.SnapshotUnavailable) as raised:
            snapshot()
        self.assertNotIn('canary', str(raised.exception))
        with self.assertRaises(account_monitor.SnapshotUnavailable):
            snapshot(force=True)
        self.collect.assert_called_once()

    def test_unknown_readback_deactivates_cached_control_until_verified(self):
        self.row['cache_hit_rate_today'] = 72.0
        snapshot()
        self.assertIsNone(account_monitor.mark_schedule_unknown(3)['schedulable'])
        row = snapshot()['accounts'][0]
        self.assertIsNone(row['schedulable'])
        self.assertFalse(row['healthy'])
        self.assertEqual(row['cache_hit_rate_today'], 72.0)
        raw = {'id': 3, 'schedulable': True, 'status': 'active'}
        self.assertEqual(account_monitor.update_account(raw, {'is_rate_limited': True})['status'], '429 / 限流')
        self.assertEqual(account_monitor.update_account(raw, {'is_available': True})['status'], '正常')
        self.assertEqual(snapshot()['accounts'][0]['status'], '正常')
        self.collect.assert_called_once()
        for invalid_id in (True, 0, '3'):
            with self.subTest(invalid_id=invalid_id), self.assertRaises(ValueError):
                account_monitor.update_account({**raw, 'id': invalid_id})
            with self.assertRaises(ValueError):
                account_monitor.mark_schedule_unknown(invalid_id)

    def test_concurrent_cold_requests_share_one_collection(self):
        started, another_waiter, release = Event(), Event(), Event()

        def delayed():
            started.set()
            if not release.wait(3):
                raise AssertionError('refresh did not complete')
            return self.result

        def enter_again():
            another_waiter.set()
            return snapshot(force=True)

        self.collect.side_effect = delayed
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(snapshot)
            self.assertTrue(started.wait(2))
            second = pool.submit(enter_again)
            try:
                self.assertTrue(another_waiter.wait(2))
            finally:
                release.set()
            self.assertIs(first.result(timeout=2), second.result(timeout=2))
        self.collect.assert_called_once()

    def test_requires_https_or_loopback_and_disables_redirects(self):
        with patch.dict(os.environ, {'SUB2API_ADMIN_API_KEY': 'unused', 'SUB2API_BASE_URL': 'http://remote.test'}):
            with self.assertRaises(account_monitor.SnapshotUnavailable):
                account_monitor._config()
            os.environ['SUB2API_BASE_URL'] = 'http://127.0.0.1:8080'
            self.assertEqual(account_monitor._config()[0], 'http://127.0.0.1:8080')
        self.assertIsNone(account_monitor._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://other.test'))

    def test_response_size_limit_applies_after_decompression(self):
        response = BytesIO(gzip.compress(b' ' * 1024))
        response.headers = {'Content-Encoding': 'gzip'}
        opener = Mock()
        opener.open.return_value = response
        with patch('account_monitor.RESPONSE_LIMIT', 32), self.assertRaises(ValueError):
            _get(opener, 'https://test.example', 'unused', '/account')

    def test_partial_account_pages_and_duplicate_ids_fail_closed(self):
        for data in ({'items': [{'id': 1}], 'total': 2, 'pages': 1},
                     {'items': [{'id': 1}, {'id': 1}], 'total': 2, 'pages': 1}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                list(account_monitor._directory(lambda *args: data, '/accounts', 'accounts'))
        with patch('account_monitor._get', return_value={'items': [], 'pages': 2}), self.assertRaises(ValueError):
            _cache_stats(None, 'https://test.example', 'unused', datetime.now(timezone.utc))

    def test_unknown_and_non_scalar_values_are_not_projected(self):
        row = normalize({'id': 7, 'status': 'active', 'name': {'access_token': 'private canary'},
                         'schedulable': 'false', 'credentials': {'email': {'value': 'private canary'}}},
                        {'account_id': 7})
        self.assertNotIn('private canary', str(row))
        self.assertNotIn('platform', row)
        self.assertNotIn('type', row)
        self.assertEqual(row['status'], '状态待确认')
        self.assertIsNone(row['schedulable'])


if __name__ == '__main__':
    unittest.main()
