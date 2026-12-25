"""Read-only account snapshots for the authenticated operations dashboard."""

from __future__ import annotations

from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import fcntl
import gzip
import hashlib
from http.client import HTTPException
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import secrets
import sqlite3
import ssl
import threading
import time
import zlib
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPSHandler, HTTPRedirectHandler

SNAPSHOT_TTL_SECONDS = 60 * 60
BEIJING = timezone(timedelta(hours=8))
STALE_TTL_SECONDS = 24 * 60 * 60
REFRESH_COOLDOWN = 60
DIRECTORY_TIMEOUT = 35
CACHE_STATS_TIMEOUT = 40
OVERLOAD_STATS_TIMEOUT = 15 * 60
RESPONSE_LIMIT = 8 * 1024 * 1024
DAILY_LOG_LIMIT = 16_384
DAILY_ATTEMPT_CACHE_LIMIT = 32_768
# Stock Sub2API v0.2.27 limits an Admin Key to 240 general panel requests/min.
# The optional statistics yield above this local watermark. Other readers do
# not wait on this gate; some capacity is reserved for their bursts.
OVERLOAD_SHARED_WINDOW_SECONDS = 60
OVERLOAD_SHARED_REQUEST_BUDGET = 180
OVERLOAD_MARKERS = ('server_is_overloaded', 'our servers are currently overloaded')
_condition = threading.Condition()
_refreshing = False
_retry_after = 0.0
_last_error = ''
_snapshot = None
_daily_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='monitor-overload')
_daily_future = None
_daily_scope = None
_daily_started = 0.0
_reset_card_slots = threading.BoundedSemaphore(4)
CARD_STORE_ERRORS = (sqlite3.Error, OSError)
RESET_CARD_WRITE_KEY = os.getenv('OPS_ACCOUNT_RESET_CARDS_API_KEY', '').strip()


def _limited_admin_key(key):
    full = (os.getenv('OPS_ADMIN_FULL_ACCESS', 'false').strip().lower() == 'true'
            and key == os.getenv('SUB2API_ADMIN_API_KEY', '').strip())
    return key.startswith('adm_sc_') and not full


def reset_card_writer_error():
    if RESET_CARD_WRITE_KEY and not RESET_CARD_WRITE_KEY.startswith('adm_sc_'):
        return '用卡写入密钥需要使用主站受限管理密钥'
    return ''


class _AdminReadMeter:
    """Count the same process' requests without retaining identities or payloads."""

    def __init__(self):
        self.recent = deque(maxlen=OVERLOAD_SHARED_REQUEST_BUDGET)
        self.lock = threading.Lock()

    def note(self):
        with self.lock:
            self.recent.append(time.monotonic())

    def reserve_background(self):
        with self.lock:
            now = time.monotonic()
            while self.recent and self.recent[0] <= now - OVERLOAD_SHARED_WINDOW_SECONDS:
                self.recent.popleft()
            if len(self.recent) >= self.recent.maxlen:
                return self.recent[0] + OVERLOAD_SHARED_WINDOW_SECONDS
            self.recent.append(now)
            return None


_admin_read_meter = _AdminReadMeter()


def reserve_admin_read():
    """Reserve one optional read or return the monotonic time to retry."""
    return _admin_read_meter.reserve_background()


def note_admin_request():
    """Register a normal read or write without delaying it."""
    _admin_read_meter.note()


class SnapshotUnavailable(RuntimeError):
    """An operator-facing error which contains no upstream response body."""


def _config():
    base = os.getenv('SUB2API_BASE_URL', '').strip().rstrip('/')
    key = os.getenv('SUB2API_ADMIN_API_KEY', '').strip()
    if not key:
        raise SnapshotUnavailable('未配置 Sub2API 管理密钥')
    try:
        parsed = urlsplit(base)
        host = parsed.hostname
        parsed.port
    except ValueError:
        raise SnapshotUnavailable('Sub2API 地址格式无效') from None
    if (parsed.scheme not in ('http', 'https') or not host or parsed.username is not None
            or parsed.query or parsed.fragment):
        raise SnapshotUnavailable('Sub2API 地址格式无效')
    if parsed.scheme == 'http':
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = host.lower().rstrip('.') == 'localhost'
        if not local:
            raise SnapshotUnavailable('远程 Sub2API 管理接口需要 HTTPS')
    return base, key


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener():
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return build_opener(ProxyHandler({}), HTTPSHandler(context=context), _NoRedirect())


def _get(opener, base, key, path, params=None, *, timeout=25):
    url = base + path + ('?' + urlencode(params) if params else '')
    request = Request(url, headers={'Accept': 'application/json', 'Accept-Encoding': 'gzip', 'x-api-key': key})
    return _request_json(opener, request, timeout)


def _request_json(opener, request, timeout):
    with opener.open(request, timeout=timeout) as response:
        if response.headers.get('Content-Encoding', '').lower() == 'gzip':
            with gzip.GzipFile(fileobj=response) as decoded:
                raw = decoded.read(RESPONSE_LIMIT + 1)
        else:
            raw = response.read(RESPONSE_LIMIT + 1)
    if len(raw) > RESPONSE_LIMIT:
        raise ValueError('Sub2API 响应超过大小限制')
    value = json.loads(raw)
    if isinstance(value, dict) and value.get('code') not in (None, 0, 200):
        raise RuntimeError('Sub2API 管理接口返回错误')
    return value.get('data', value) if isinstance(value, dict) else value


def _timestamp(value):
    if value in (None, '', 0):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            number = float(value)
            if number > 10**12:
                number /= 1000
            return datetime.fromtimestamp(number, timezone.utc).isoformat()
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def _account_state(account, availability):
    status = str(account.get('status') or 'unknown').lower()
    if status != 'active':
        state = '账号关闭' if status in {'disabled', 'inactive', 'paused', 'closed'} else '异常'
        category = 'error'
    elif account.get('schedulable') is False:
        state, category = '调度停止', 'stopped'
    elif availability.get('is_rate_limited'):
        state, category = '429 / 限流', 'limited'
    elif availability.get('is_overloaded'):
        state, category = '上游拥载', 'error'
    elif availability.get('has_error'):
        state, category = '异常', 'error'
    elif availability.get('is_available') is False:
        state, category = '不可用', 'error'
    elif availability.get('is_available') is True:
        state, category = '正常', 'normal'
    else:
        state, category = '状态待确认', 'error'
    return {'status': state, 'status_category': category, 'healthy': category == 'normal',
            'schedulable': account.get('schedulable') if type(account.get('schedulable')) is bool else None}


def _reset_card_count(cards, *, live, checked_at):
    if cards is None:
        return None
    if not isinstance(cards, dict):
        raise ValueError
    count = cards.get('available_count')
    if count is not None and (type(count) is not int or not 0 <= count < 2**53):
        raise ValueError
    if live or not count:
        return count
    # The upstream display snapshot can outlive the cards it counted.
    details = cards.get('credits')
    if not isinstance(details, list) or len(details) < count:
        return None
    available = 0
    for card in details:
        value = card.get('expires_at') if isinstance(card, dict) else None
        expiry = _timestamp(value) if type(value) in (int, str) else None
        if not expiry:
            return None
        if datetime.fromisoformat(expiry) > checked_at:
            available += 1
    return min(count, available) or None


def query_reset_cards(account_id, *, for_use=False, identity_only=False, quota_sample_only=False, timeout=25):
    """Read one account's reset-credit count without activating Sub2API's automatic reset worker."""
    if type(account_id) is not int or not 0 < account_id < 2**63:
        return 400, {'error': '无效账号 ID'}
    try:
        base, key = _config()
    except SnapshotUnavailable as exc:
        return 503, {'error': str(exc)}
    if not _reset_card_slots.acquire(blocking=False):
        return 429, {'error': '重置卡查询繁忙，请稍后重试'}
    # Sub2API's scoped quota handler is read-only. The unrestricted handler
    # wakes its auto-reset worker, so for those keys only read the stored snapshot.
    source = 'live' if key.startswith('adm_sc_') else 'cached'
    detail_path = f'/api/v1/admin/accounts/{account_id}'
    permission = '账号读取权限'
    try:
        opener = _opener()
        if for_use or identity_only or quota_sample_only or source == 'cached':
            note_admin_request()
            account = _get(opener, base, key, detail_path, timeout=timeout)
            if not isinstance(account, dict) or type(account.get('id')) is not int or account['id'] != account_id:
                return 502, {'error': '上游未返回所查询的账号'}
            if (for_use or not identity_only) and not _supports_reset_cards(account):
                return 400, {'error': '仅 OpenAI OAuth 账号支持重置卡查询'}
            if for_use and _reset_card_shadow(account, scoped=_limited_admin_key(key)) is True:
                return 409, {'error': '影子账号共享母账号额度，请选择母账号用卡'}
            if quota_sample_only:
                normalized = normalize(account, scoped=_limited_admin_key(key))
                return 200, {k: normalized[k] for k in ('used_7d_percent', 'quota_7d_sampled_at', 'quota_7d_resets_at')}
            if identity_only:
                # Preserve just the public schedule fields from this authorized
                # detail read. Credentials in the upstream row stay on the server.
                return 200, _account_state(account, {})
        if source == 'live':
            permission = 'openai.quota.read 权限'
            note_admin_request()
            try:
                usage = _get(opener, base, key, f'/api/v1/admin/openai/accounts/{account_id}/quota')
            except HTTPError as denied:
                # Scoped Sub2API may hide a resource outside this permission's
                # scope with a 404. Preparation already verified the account ID.
                if denied.code not in (403, 404) or not for_use:
                    raise
                denied.close()
                source = 'unavailable'
    except HTTPError as exc:
        exc.close()
        if exc.code in (401, 403):
            return 403, {'error': f'上游拒绝查询，请检查该账号的{permission}'}
        if exc.code == 404:
            return 404, {'error': '账号不可见或上游未提供重置卡查询接口'}
        if exc.code == 429:
            return 429, {'error': '上游查询限流，请稍后重试'}
        if exc.code == 400:
            return 400, {'error': '上游无法查询该账号，请检查账号类型和授权状态'}
        return 502, {'error': f'重置卡查询失败（上游 HTTP {exc.code}）'}
    except (OSError, EOFError, HTTPException, ValueError, RuntimeError, zlib.error):
        return 502, {'error': '无法读取上游重置卡数据，请稍后重试'}
    finally:
        _reset_card_slots.release()

    if source == 'live':
        if not isinstance(usage, dict):
            return 502, {'error': '上游重置卡数据格式无效'}
        cards = usage.get('rate_limit_reset_credits')
        sampled_at = usage.get('fetched_at')
    else:
        extra = account.get('extra') if source == 'cached' else None
        cards = extra.get('codex_reset_credit_snapshot') if isinstance(extra, dict) else None
        sampled_at = cards.get('fetched_at') if isinstance(cards, dict) else None
    checked_at = datetime.now(timezone.utc)
    try:
        count = _reset_card_count(cards, live=source == 'live', checked_at=checked_at)
    except ValueError:
        return 502, {'error': '上游重置卡数据格式无效'}
    result = {'available_count': count, 'source': source,
              'sampled_at': _timestamp(sampled_at) if type(sampled_at) in (str, int) else None,
              'checked_at': checked_at.isoformat(timespec='seconds')}
    if for_use:
        result['shadow_unknown'] = _reset_card_shadow(account, scoped=_limited_admin_key(key)) is None
    return 200, result


def spendable_cards(result):
    count = result.get('available_count')
    return result.get('source') == 'live' and type(count) is int and count > 0


def _supports_reset_cards(account):
    return account.get('platform') == 'openai' and account.get('type') == 'oauth'


def _reset_card_shadow(account, *, scoped):
    if account.get('parent_account_id') is not None:
        return True
    if type(account.get('is_shadow')) is bool:
        return account['is_shadow']
    # Older scoped account projections omit both fields even for shadow accounts.
    return None if scoped and 'parent_account_id' not in account else False


def _consume_reset_card(account_id):
    if error := reset_card_writer_error():
        return 503, {'outcome': 'rejected', 'error': error}
    try:
        base, key = _config()
    except SnapshotUnavailable as exc:
        return 503, {'outcome': 'rejected', 'error': str(exc)}
    request = Request(f'{base}/api/v1/admin/openai/accounts/{account_id}/reset-quota', data=b'{}',
                      method='POST', headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                                              'x-api-key': RESET_CARD_WRITE_KEY or key})
    unknown = {'outcome': 'unknown', 'error': '用卡结果待确认，请先核对上游记录，避免重复扣卡'}
    try:
        note_admin_request()
        # The upstream creates a different redemption ID for each POST.
        # Use a single request, no redirects or retries, even for transport errors.
        result = _request_json(_opener(), request, 45)
    except HTTPError as exc:
        exc.close()
        if exc.code == 409:
            return 409, {'outcome': 'rejected', 'error': '主站拒绝用卡（HTTP 409）；若为影子账号，请改选母账号，否则请核对可用卡数'}
        if exc.code in (400, 401, 403, 404, 422, 429):
            message = ('上游拒绝用卡，请检查该账号的 openai.quota.reset 权限' if exc.code in (401, 403)
                       else f'上游拒绝用卡（HTTP {exc.code}），请核对账号和卡数')
            return (403 if exc.code == 401 else exc.code), {'outcome': 'rejected', 'error': message}
        return 502, unknown
    except (OSError, EOFError, HTTPException, ValueError, RuntimeError, zlib.error):
        return 502, unknown

    code = result.get('code') if isinstance(result, dict) else None
    if code == 'no_credit':
        return 409, {'outcome': 'rejected', 'error': '上游确认当前没有可用重置卡'}
    if code not in ('ok', 'success'):
        return 502, unknown
    warnings = {'reset_credit_cache_refresh_failed': '额度缓存刷新失败',
                'account_state_recovery_failed': '账号状态恢复失败',
                'account_state_refresh_failed': '账号状态刷新失败'}
    warning_code = result.get('warning_code')
    warning = (warnings.get(warning_code, '上游报告后续处理异常')
               if isinstance(warning_code, str) and warning_code else None)
    if not warning and (result.get('cache_refreshed') is False or result.get('account_state_recovered') is False):
        warning = '上游尚未完成额度缓存或账号状态更新'
    quota = result.get('quota')
    cards = quota.get('rate_limit_reset_credits') if isinstance(quota, dict) else None
    try:
        count = _reset_card_count(cards, live=True, checked_at=datetime.now(timezone.utc))
    except ValueError:
        count = None  # A malformed post-use sample cannot undo a confirmed redemption.
    return 200, {'outcome': 'confirmed', 'available_count': count, 'warning': warning}


# Receipt reads are optional when serving a cached directory. Keep both
# concurrent upstream requests and the time spent waiting bounded across clients.
RECEIPT_ACCESS_LIMIT = 4
RECEIPT_ACCESS_SECONDS = 2
_receipt_access_pool = ThreadPoolExecutor(max_workers=RECEIPT_ACCESS_LIMIT, thread_name_prefix='receipt-access')
_receipt_access_slots = threading.BoundedSemaphore(RECEIPT_ACCESS_LIMIT)


def _directory_access(ids):
    """A complete administrator can verify any number of receipts with one fresh directory read."""
    base, key = _config()
    opener, deadline = _opener(), time.monotonic() + 2 * RECEIPT_ACCESS_SECONDS

    def fetch(path, params):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('账号目录核验超时')
        note_admin_request()
        return _get(opener, base, key, path, params, timeout=remaining)

    rows = {row['id']: row for row in _directory(fetch, '/api/v1/admin/accounts', 'accounts')}
    visible = [account_id for account_id in ids if type(rows.get(account_id, {}).get('schedulable')) is bool]
    # Absence from a list is not an authorization decision. Leave it for an explicit check.
    access = {account_id: 'visible' if account_id in rows else 'deferred' for account_id in ids}
    access.update({account_id: 'unavailable' for account_id in ids if account_id in rows and account_id not in visible})
    return access, {account_id: _account_state(rows[account_id], {}) for account_id in visible}


def receipt_access(account_ids):
    """Verify only accounts with a local receipt, using fresh account-detail authorization."""
    ids = list(dict.fromkeys(account_ids))
    if len(ids) > RECEIPT_ACCESS_LIMIT and os.getenv('OPS_ADMIN_FULL_ACCESS', '').strip().lower() == 'true':
        try:
            return _directory_access(ids)
        except (OSError, EOFError, HTTPException, ValueError, KeyError, TypeError, RuntimeError, zlib.error):
            pass  # Fall back to the bounded per-account checks below.
    futures = {}
    result = {}
    def check(account_id):
        try:
            status, state = query_reset_cards(account_id, identity_only=True, timeout=RECEIPT_ACCESS_SECONDS)
            if status == 200:
                return 'visible', state
            return ('denied' if status in (403, 404) else 'unavailable'), None
        finally:
            _receipt_access_slots.release()
    for account_id in ids[:RECEIPT_ACCESS_LIMIT]:
        if not _receipt_access_slots.acquire(blocking=False):
            break
        futures[_receipt_access_pool.submit(check, account_id)] = account_id
    if futures:
        done, _ = wait(futures, timeout=RECEIPT_ACCESS_SECONDS)
        for task, account_id in futures.items():
            result[account_id] = task.result() if task in done else ('unavailable', None)
    access = {account_id: result[account_id][0] if account_id in result else 'deferred' for account_id in ids}
    states = {account_id: state for account_id, (status, state) in result.items() if status == 'visible'}
    return access, states


class ScheduleJournal:
    """Share the volume and site identity with the card ledger, with independent records."""

    def __init__(self, store):
        self.store = store

    def lock(self, account_id):
        return self.store._account_lock(f'schedule-{account_id}', wait=True)

    @contextmanager
    def _db(self):
        with self.store._db() as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                db.execute('BEGIN IMMEDIATE')
                version = db.execute('PRAGMA user_version').fetchone()[0]
                if version == 0:
                    db.execute("""CREATE TABLE schedule_operations (
                        seq INTEGER PRIMARY KEY, site TEXT NOT NULL, account_id INTEGER NOT NULL,
                        id TEXT NOT NULL, desired INTEGER, pending INTEGER NOT NULL, state TEXT,
                        verified_at REAL, UNIQUE(site, account_id, id))""")
                    db.execute("CREATE INDEX schedule_by_account ON schedule_operations(site,account_id,seq)")
                    db.execute('PRAGMA user_version=1')
                    version = 1
            if version != 1:
                raise sqlite3.DatabaseError('unsupported schedule ledger version')
            db.execute("SELECT seq FROM schedule_operations LIMIT 0")
            yield db

    def begin(self, account_id, operation_id, desired):
        # Called under the account's process-shared lock. NULL desired is a
        # cancellation for a browser request which never reached the Monitor.
        with self._db() as db:
            row = db.execute("""INSERT OR IGNORE INTO schedule_operations
                (site,account_id,id,desired,pending) VALUES(?,?,?,?,?)""",
                             (self.store.site, account_id, operation_id, desired, int(desired is not None)))
            return row.lastrowid if row.rowcount == 1 else None

    def pending_pauses(self):
        # A stock-only installation can run without an account write ledger.
        database = self.store.database
        try:
            database.stat()
        except FileNotFoundError:
            try:
                database.with_name(database.name + '.initialized').stat()
            except FileNotFoundError:
                return set()
        with self._db() as db:
            rows = db.execute("""SELECT account_id FROM schedule_operations
                WHERE site=? AND pending=1 AND desired=0""", (self.store.site,))
            return {str(row['account_id']) for row in rows}

    def pending(self, account_id):
        with self._db() as db:
            row = db.execute("""SELECT id, desired, seq FROM schedule_operations
                WHERE site=? AND account_id=? AND pending=1""", (self.store.site, account_id)).fetchone()
            return dict(row) if row else None

    def outstanding(self):
        # An account can disappear from the directory while its last write is in flight.
        with self._db() as db:
            return [dict(row) for row in db.execute(
                "SELECT account_id, id, desired, seq FROM schedule_operations WHERE site=? AND pending=1 ORDER BY seq",
                (self.store.site,))]

    def finish(self, account_id, operation_id, state, *, on_verified=None):
        with self._db() as db:
            cursor = db.execute("""UPDATE schedule_operations SET pending=0,state=?,verified_at=?
                WHERE site=? AND account_id=? AND id=? AND pending=1""",
                                (json.dumps(state), time.time(), self.store.site, account_id, operation_id))
            if cursor.rowcount != 1:
                raise sqlite3.DatabaseError('missing schedule intent')
            # A crash must leave either both changes committed or the receipt pending.
            if on_verified is not None:
                return on_verified(db)

    def observe(self, account_id, state):
        # Record an authoritative detail read even when the upstream changed
        # outside this Monitor. The account lock excludes an unfinished intent.
        with self._db() as db:
            values = (json.dumps(state), time.time(), self.store.site, account_id)
            row = db.execute("""SELECT MAX(seq) FROM schedule_operations WHERE site=? AND account_id=?
                AND desired IS NOT NULL AND pending=0""", (self.store.site, account_id)).fetchone()
            if row[0] is not None:
                db.execute("UPDATE schedule_operations SET state=?,verified_at=? WHERE seq=?", (*values[:2], row[0]))
                return row[0]
            cursor = db.execute("""INSERT INTO schedule_operations(state,verified_at,site,account_id,id,desired,pending)
                VALUES(?,?,?,?,'observation',?,0)""", (*values, state['schedulable']))
            return cursor.lastrowid

    def changes(self, snapshot):
        # Only overlay a settled receipt on a directory read begun before it.
        started = snapshot.get('directory_started_at', 0)
        ids = [row['id'] for row in snapshot['accounts']]
        changes = {}
        with self._db() as db:
            for offset in range(0, len(ids), 400):
                batch = ids[offset:offset + 400]
                marks = ','.join('?' for _ in batch)
                records = db.execute(f"""SELECT * FROM schedule_operations WHERE seq IN (
                    SELECT MAX(seq) FROM schedule_operations WHERE site=? AND account_id IN ({marks})
                    AND desired IS NOT NULL GROUP BY account_id)""", (self.store.site, *batch))
                for receipt in records:
                    account_id = receipt['account_id']
                    if receipt['pending']:
                        changes[account_id] = {**unknown_schedule(account_id), 'schedule_operation_id': receipt['id'],
                                               'schedule_revision': 2 * receipt['seq']}
                    elif receipt['verified_at'] >= started:
                        observed = json.loads(receipt['state'])
                        if observed.get("account_deleted") is not True:
                            changes[account_id] = {**observed, 'schedule_revision': 2 * receipt['seq'] + 1}
        return changes


class ResetCardActions:
    """Persist the intent before dispatch. Never redispatch a previously recorded operation."""

    def __init__(self, database=None, site=None):
        rotation = Path(os.getenv('AUTO_ROTATION_STATE_FILE', './data/auto-rotation.json'))
        self.database = Path(database) if database else rotation.with_name(rotation.name + '.reset-cards.sqlite3')
        upstream = os.getenv('SUB2API_BASE_URL', '').strip().rstrip('/') if site is None else site
        try:
            parsed = urlsplit(upstream)
            port = parsed.port or {'http': 80, 'https': 443}.get(parsed.scheme)
            identity = (parsed.scheme.lower(), (parsed.hostname or '').lower(), port, parsed.path.rstrip('/'))
        except ValueError:
            identity = (upstream,)  # The upstream reader reports invalid configuration before any write.
        self.site = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        self.lock = threading.Lock()
        self.tickets = OrderedDict()

    @contextmanager
    def _db(self):
        self.database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A missing database after initialization must never look like an
        # empty history. Serialize first-time setup across processes as well.
        marker = self.database.with_name(self.database.name + '.initialized')
        with marker.open('a+b') as initialized:
            fcntl.flock(initialized, fcntl.LOCK_EX)
            initialized.seek(0)
            marked = bool(initialized.read(1))
            new = not self.database.exists()
            if new and marked:
                raise sqlite3.DatabaseError('previous ledger missing')
            if new:
                os.close(os.open(self.database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            uri = self.database.absolute().as_uri() + '?mode=rw'
            db = sqlite3.connect(uri, uri=True, timeout=3)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous=FULL")
                # The first process may have exited after creating the file but
                # before committing its schema. A marked ledger must never reset.
                if not marked and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("""CREATE TABLE operations (
                            seq INTEGER PRIMARY KEY, site TEXT NOT NULL, account_id INTEGER NOT NULL,
                            id TEXT NOT NULL UNIQUE, outcome TEXT NOT NULL CHECK(outcome IN
                            ('pending','unknown','confirmed','rejected','acknowledged')), message TEXT,
                            updated_at TEXT NOT NULL, operator TEXT NOT NULL, reviewed_by TEXT, submitted_at TEXT)""")
                        db.execute("CREATE INDEX account_operations ON operations(site, account_id, seq)")
                columns = db.execute("SELECT * FROM operations LIMIT 0").description
                if "submitted_at" not in {column[0] for column in columns}:
                    db.execute("ALTER TABLE operations ADD COLUMN submitted_at TEXT")
                # Tickets are short-lived. Use requires a matching reservation,
                # so even loss of this table cannot authorize a delayed spend.
                db.execute("""CREATE TABLE IF NOT EXISTS card_confirmations (
                    site TEXT NOT NULL, account_id INTEGER NOT NULL, operator TEXT NOT NULL,
                    id TEXT NOT NULL, expires REAL NOT NULL, PRIMARY KEY(site, account_id, operator))""")
                if not marked:
                    initialized.write(b'1')
                    initialized.flush()
                    os.fsync(initialized.fileno())
            except BaseException:
                db.close()
                raise
        with closing(db):
            with db:
                yield db

    @contextmanager
    def _account_lock(self, account_id, *, wait=False):
        # The OS releases this lock on process exit. It separates a live POST
        # from an orphaned intent even when workers on the same volume overlap.
        directory = self.database.with_name(self.database.name + '.locks')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / f'{self.site}-{account_id}.lock'
        with path.open('ab') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def _latest(self, db, account_id):
        return db.execute("SELECT * FROM operations WHERE site=? AND account_id=? ORDER BY seq DESC LIMIT 1",
                          (self.site, account_id)).fetchone()

    @staticmethod
    def _operation(row, outcome=None):
        if row['outcome'] not in ('pending', 'unknown', 'confirmed', 'rejected', 'acknowledged'):
            raise sqlite3.DatabaseError('invalid stored outcome')
        # Historical receipts keep the action outcome independent of later
        # changes to the upstream key's permission to read quota balances.
        result = {'id': row['id'], 'seq': row['seq'], 'outcome': outcome or row['outcome'],
                  'updated_at': row['updated_at']}
        if row['submitted_at']:
            result['submitted_at'] = row['submitted_at']
        if row['message']:
            result['warning' if result['outcome'] == 'confirmed' else 'error'] = row['message']
        return result

    def _read_operation(self, db, row):
        if row['outcome'] != 'pending':
            return self._operation(row)
        try:
            with self._account_lock(row['account_id']):
                # The live owner might have committed just after the first SELECT.
                row = db.execute("SELECT * FROM operations WHERE id=?", (row['id'],)).fetchone()
                return self._operation(row, 'unknown' if row['outcome'] == 'pending' else row['outcome'])
        except BlockingIOError:
            return self._operation(row)

    @staticmethod
    def _unavailable():
        return 503, {'outcome': 'rejected', 'error': '用卡记录不可读取或写入，暂时无法使用重置卡'}

    def unresolved_count(self):
        # A missing account is not evidence that a reset card was or was not spent.
        # Match the release check, including receipts outside the live directory.
        with self._db() as db:
            return db.execute("""SELECT COUNT(*) FROM operations
                WHERE site=? AND outcome IN ('pending','unknown')""", (self.site,)).fetchone()[0]

    def latest_for(self, account_ids):
        result = {}
        ids = list(account_ids)
        with self._db() as db:
            for start in range(0, len(ids), 400):
                batch = ids[start:start + 400]
                marks = ','.join('?' for _ in batch)
                rows = db.execute(f"""SELECT * FROM operations WHERE seq IN (
                    SELECT MAX(seq) FROM operations WHERE site=? AND account_id IN ({marks}) GROUP BY account_id)""",
                                  (self.site, *batch)).fetchall()
                for row in rows:
                    result[str(row['account_id'])] = self._read_operation(db, row)
        return result

    def find(self, account_id, operation_id):
        awaiting = 409, {'receipt_status': 'awaiting_submission',
                         'error': '原用卡请求仍可能送达，请稍后再次查询，暂勿重新提交'}
        try:
            with self._db() as db:
                row = db.execute("SELECT * FROM operations WHERE site=? AND account_id=? AND id=?",
                                 (self.site, account_id, operation_id)).fetchone()
                if row:
                    return 200, {'operation': self._read_operation(db, row)}
            # Recheck under the dispatch lock. A request that claimed its ticket
            # just before expiration may still be committing its durable intent.
            with self._account_lock(account_id), self._db() as db:
                row = db.execute("SELECT * FROM operations WHERE site=? AND account_id=? AND id=?",
                                 (self.site, account_id, operation_id)).fetchone()
                if row:
                    return 200, {'operation': self._operation(row, 'unknown' if row['outcome'] == 'pending' else row['outcome'])}
                identity = self.site, account_id, operation_id
                issued = db.execute("""SELECT expires FROM card_confirmations
                    WHERE site=? AND account_id=? AND id=?""", identity).fetchone()
                if issued:
                    if issued['expires'] > time.time():
                        return awaiting
                    # Once we report absence, a clock correction must not
                    # revive this expired, previously eligible confirmation.
                    db.execute("DELETE FROM card_confirmations WHERE site=? AND account_id=? AND id=?", identity)
        except BlockingIOError:
            return awaiting
        except (sqlite3.Error, OSError):
            return self._unavailable()
        return 404, {'receipt_status': 'not_received', 'error': '未收到本次用卡提交'}

    def prepare(self, account_id, actor, *, seen=None):
        if error := reset_card_writer_error():
            return 503, {'error': error}
        status, result = query_reset_cards(account_id, for_use=True)
        if status != 200:
            return status, result
        try:
            last = self.latest_for([account_id]).get(str(account_id))
        except (sqlite3.Error, OSError):
            return self._unavailable()
        if last and last['outcome'] in ('pending', 'unknown'):
            return 409, {'error': '上一次用卡尚未确认，请核对主站记录', 'operation': last}
        if seen is not None and seen != (last['id'] if last else 'none'):
            return 409, {'error': '此账号的用卡记录已变化，请先查看最新回执，再决定是否另用一张', 'operation': last}
        if not spendable_cards(result):
            return status, result
        token, operation_id = secrets.token_urlsafe(32), secrets.token_hex(16)
        with self.lock:
            owner = account_id, actor
            try:
                with self._db() as db:
                    current = time.time()
                    db.execute("DELETE FROM card_confirmations WHERE expires<=?", (current,))
                    db.execute("""INSERT OR REPLACE INTO card_confirmations(site,account_id,operator,id,expires)
                                  VALUES(?,?,?,?,?)""", (self.site, account_id, actor, operation_id, current + 300))
            except CARD_STORE_ERRORS:
                return self._unavailable()
            self.tickets[owner] = (token, operation_id, last['id'] if last else None, time.monotonic() + 300)
            self.tickets.move_to_end(owner)
            if len(self.tickets) > 10_000:
                self.tickets.popitem(last=False)
        return 200, {**result, 'use_token': token, 'operation_id': operation_id}

    def use(self, account_id, actor, token):
        invalid = 409, {'outcome': 'rejected', 'error': '本次用卡确认已失效或已提交，请先核对卡数和用卡记录'}
        with self.lock:
            owner = account_id, actor
            ticket = self.tickets.get(owner)
            if (not ticket or time.monotonic() >= ticket[3]
                    or not secrets.compare_digest(ticket[0].encode(), token.encode())):
                return invalid
            del self.tickets[owner]
        _, operation_id, previous, _ = ticket
        try:
            with self._account_lock(account_id):
                # Permission or the parent account may have changed since confirmation.
                # Recheck the live balance before committing a spend intent.
                status, detail = query_reset_cards(account_id, for_use=True)
                if status != 200:
                    return status, {'outcome': 'rejected', 'error': detail['error']}
                if not spendable_cards(detail):
                    return 409, {'outcome': 'rejected', 'error': '未确认实时可用重置卡，请重新查询'}
                with self._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    last = self._latest(db, account_id)
                    if (last['id'] if last else None) != previous or (
                            last and last['outcome'] not in ('confirmed', 'rejected', 'acknowledged')):
                        return invalid
                    claimed = db.execute("""DELETE FROM card_confirmations
                        WHERE site=? AND account_id=? AND operator=? AND id=? AND expires>?""",
                                         (self.site, account_id, actor, operation_id, time.time())).rowcount
                    if claimed != 1:
                        return invalid
                    submitted_at = datetime.now(timezone.utc).isoformat()
                    seq = db.execute("""INSERT INTO operations(site, account_id, id, outcome, updated_at, operator, submitted_at)
                                        VALUES(?, ?, ?, 'pending', ?, ?, ?)""",
                                     (self.site, account_id, operation_id, submitted_at, actor, submitted_at)).lastrowid
                try:
                    status, result = _consume_reset_card(account_id)
                except Exception:
                    # Once the intent is durable, an unexpected local failure
                    # cannot establish whether the request reached Sub2API.
                    status, result = 502, {'outcome': 'unknown', 'error': '用卡结果待确认，请核对主站记录'}
                stamp = datetime.now(timezone.utc).isoformat()
                try:
                    with self._db() as db:
                        changed = db.execute("""UPDATE operations SET outcome=?, message=?, updated_at=?
                                               WHERE id=? AND outcome='pending'""",
                                             (result['outcome'], result.get('warning') or result.get('error'),
                                              stamp, operation_id)).rowcount
                        if changed != 1:
                            raise sqlite3.DatabaseError('missing operation')
                except (sqlite3.Error, OSError):
                    return 502, {'outcome': 'unknown', 'error': '用卡结果未能保存，请核对主站记录',
                                 'operation': {'id': operation_id, 'seq': seq, 'outcome': 'unknown', 'updated_at': stamp}}
                operation = {'id': operation_id, 'seq': seq, 'outcome': result['outcome'],
                             'submitted_at': submitted_at, 'updated_at': stamp}
                for field in ('warning', 'error'):
                    if result.get(field):
                        operation[field] = result[field]
                return status, {**result, 'operation': operation}
        except BlockingIOError:
            return invalid
        except (sqlite3.Error, OSError):
            return self._unavailable()

    def acknowledge(self, account_id, actor, operation_id):
        conflict = 409, {'outcome': 'rejected', 'error': '核对记录已变化或操作仍在执行，请刷新后核对'}
        try:
            with self._account_lock(account_id), self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                last = self._latest(db, account_id)
                if not last or last['id'] != operation_id or last['outcome'] not in ('pending', 'unknown'):
                    return conflict
                stamp = datetime.now(timezone.utc).isoformat()
                db.execute("""UPDATE operations SET outcome='acknowledged', updated_at=?, reviewed_by=?, message=NULL
                              WHERE id=?""", (stamp, actor, operation_id))
                return 200, {'outcome': 'acknowledged', 'operation': {
                    'id': operation_id, 'seq': last['seq'], 'outcome': 'acknowledged', 'updated_at': stamp}}
        except BlockingIOError:
            return conflict
        except (sqlite3.Error, OSError):
            return self._unavailable()


def normalize(account, availability=None, proxy_record=None, *, scoped=False):
    availability = availability if isinstance(availability, dict) else {}
    credentials = account.get('credentials') if isinstance(account.get('credentials'), dict) else {}
    extra = account.get('extra') if isinstance(account.get('extra'), dict) else {}
    proxy = proxy_record if isinstance(proxy_record, dict) else {}
    raw_groups = account.get('groups') if isinstance(account.get('groups'), list) else []
    groups = [name for g in raw_groups if isinstance(g, dict)
              if (name := _label(g.get('name')) or _label(g.get('id')))]
    if not groups and isinstance(account.get('group_ids'), list):
        # Stock Sub2API scoped Admin Keys return only IDs filtered by account.read.
        group_ids = dict.fromkeys(g for g in account['group_ids'] if type(g) is int and g > 0)
        groups = [f'#{g}' for g in group_ids]
    groups_scope = ('full' if isinstance(account.get('groups'), list) else
                    'visible' if isinstance(account.get('group_ids'), list) else 'unknown')
    if (groups_scope == 'unknown' and not scoped and 'account_groups' not in account
            and os.getenv('OPS_ADMIN_FULL_ACCESS', '').strip().lower() == 'true'):
        # Sub2API omits every membership field for an ungrouped account. A complete administrator sees them all.
        groups_scope = 'full'
    proxy_state = ('visible' if _label(proxy.get('name')) else
                   'not_configured' if 'proxy_id' in account and account['proxy_id'] is None else 'unknown')
    used = extra.get('codex_7d_used_percent', extra.get('used_7d_percent'))
    try:
        used = round(float(used), 1) if used is not None else None
        if used is not None and not math.isfinite(used):
            used = None
    except (ValueError, TypeError):
        used = None
    quota_sampled_at = _timestamp(extra.get('codex_usage_updated_at'))
    quota_resets_at = _timestamp(extra.get('codex_7d_reset_at'))
    if quota_resets_at is None and quota_sampled_at:
        try:
            seconds = int(extra.get('codex_7d_reset_after_seconds', 0))
            if seconds > 0:
                quota_resets_at = (datetime.fromisoformat(quota_sampled_at) + timedelta(seconds=seconds)).isoformat()
        except (ValueError, TypeError, OverflowError):
            pass
    expiry = (
        _timestamp(credentials.get('subscription_expires_at'))
        or _timestamp(account.get('subscription_expires_at'))
        or _timestamp(extra.get('subscription_expires_at'))
        or _timestamp(account.get('expires_at'))
    )
    return {
        'id': account.get('id'),
        'name': _label(account.get('name')) or '未命名账号',
        'email': _label(extra.get('email')) or _label(credentials.get('email')),
        **_account_state(account, availability),
        'groups': groups,
        'groups_scope': groups_scope,
        'proxy_name': _label(proxy.get('name')),
        'proxy_state': proxy_state,
        'proxy_expires_at': _timestamp(proxy.get('expires_at')),
        'used_7d_percent': used,
        'quota_7d_sampled_at': quota_sampled_at,
        'quota_7d_resets_at': quota_resets_at,
        'concurrency': account.get('concurrency') if type(account.get('concurrency')) is int else None,
        'priority': account.get('priority') if type(account.get('priority')) is int else None,
        'reset_cards_supported': _supports_reset_cards(account),
        'reset_card_shadow': _reset_card_shadow(account, scoped=scoped),
        'expires_at': expiry,
    }


def _label(value):
    return str(value)[:512] if type(value) in (int, str) else ''


class _DailyOverloadReader:
    """Pace the success and failure collectors against the same upstream quota."""

    def __init__(self, opener, base, key, *, cancel=None, checkpoint=None):
        self.opener, self.base, self.key = opener, base, key
        self.cancel = cancel
        self.checkpoint = checkpoint
        self.deadline = time.monotonic() + OVERLOAD_STATS_TIMEOUT
        self.next_request = 0.0
        self.lock = threading.Lock()

    def _wait_for_slot(self):
        while True:
            if self.cancel is not None and self.cancel.is_set():
                raise InterruptedError('调参开关已变化，停止采样')
            until_checkpoint = self.checkpoint() if self.checkpoint is not None else float('inf')
            with self.lock:
                now = time.monotonic()
                if max(now, self.next_request) >= self.deadline:
                    raise TimeoutError('上游尝试统计采样超时')
                delay = self.next_request - now
                if delay <= 0:
                    resume = _admin_read_meter.reserve_background()
                    if resume is None:
                        self.next_request = now + 0.6
                        # The socket timeout bounds a blocked I/O, not the whole HTTP exchange.
                        return min(25, self.deadline - now)
                    if resume >= self.deadline:
                        raise TimeoutError('管理接口共享读取预算已用完')
                    delay = resume - now
            delay = min(delay, until_checkpoint)
            if self.cancel is None:
                time.sleep(delay)
            else:
                self.cancel.wait(delay)

    @staticmethod
    def _retry_after(headers):
        value = (headers.get('Retry-After', '') if headers else '').strip()
        if value.isdecimal():
            return float(value)
        if value:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                return max(0, date.timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
        return 60

    def get(self, path, params=None):
        retries = 0
        while True:
            timeout = self._wait_for_slot()
            try:
                return _get(self.opener, self.base, self.key, path, params, timeout=timeout)
            except (OSError, HTTPException, EOFError) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                    if exc.code == 429:
                        resume = time.monotonic() + self._retry_after(exc.headers) + 1
                        with self.lock:
                            self.next_request = max(self.next_request, resume)
                        continue
                    if exc.code not in (408, 500, 502, 503, 504):
                        raise
                if retries == 2:
                    raise
                with self.lock:
                    self.next_request = max(self.next_request, time.monotonic() + 2 ** retries)
                retries += 1


def _window_start(end, hours=None):
    # Only the tuning policy requests a rolling window.
    if hours is not None:
        return end - timedelta(hours=hours)
    return end.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)


def _overload_successes(opener, base, key, end, account_ids, *, read=None, hours=None):
    """Count usage log rows in the same window as failed upstream attempts."""
    if read is None:
        read = _DailyOverloadReader(opener, base, key).get
    params = {'start_time': _window_start(end, hours).isoformat(), 'end_time': end.isoformat(),
              'kind': 'success', 'page_size': 1, 'page': 1}

    def count(account_id):
        data = read('/api/v1/admin/ops/requests', {**params, 'account_id': account_id})
        total = data.get('total')
        if type(total) is not int or total < 0:
            raise ValueError('账号成功尝试总数无效')
        return str(account_id), total

    pool = ThreadPoolExecutor(max_workers=4)
    try:
        return dict(pool.map(count, dict.fromkeys(account_ids)))
    finally:
        pool.shutdown(cancel_futures=True)


def _cache_stats(opener, base, key, end):
    start = _window_start(end)
    today = start.date().isoformat()
    params = {
        'start_date': today, 'end_date': today, 'timezone': 'Asia/Shanghai',
        'sort_by': 'created_at', 'sort_order': 'desc', 'page_size': 1000, 'exact_total': 'false',
    }
    deadline = time.monotonic() + CACHE_STATS_TIMEOUT
    totals = defaultdict(lambda: {'requests': 0, 'input_tokens': 0, 'cache_read_tokens': 0})
    seen = set()
    last_created = None
    for page in range(1, 101):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('缓存命中率采样超时')
        note_admin_request()
        data = _get(opener, base, key, '/api/v1/admin/usage', {**params, 'page': page}, timeout=remaining)
        items = data['items']
        if not isinstance(items, list):
            raise ValueError('用量日志格式无效')
        if (data.get('page', page) != page or
                (not items and (page > 1 or page < data['pages']))):
            raise ValueError('用量日志分页不完整')
        reached_start = False
        before_seen = len(seen)
        for item in items:
            created = datetime.fromisoformat(item['created_at'].replace('Z', '+00:00'))
            if created.tzinfo is None:
                raise ValueError('用量日志分页次序无效')
            if item['id'] in seen:
                continue
            if last_created is not None and created > last_created:
                raise ValueError('用量日志分页次序无效')
            last_created = created
            seen.add(item['id'])
            if created < start:
                reached_start = True
                continue
            if created >= end:
                continue
            tokens = (item['input_tokens'], item['cache_creation_tokens'], item['cache_read_tokens'])
            if any(type(value) is not int or value < 0 for value in tokens):
                raise ValueError('用量日志 token 数量无效')
            cached = tokens[2]
            prompt = sum(tokens)
            sample = totals[str(item['account_id'])]
            sample['requests'] += 1
            sample['input_tokens'] += prompt
            sample['cache_read_tokens'] += cached
        if items and len(seen) == before_seen and not reached_start:
            raise ValueError('用量日志分页没有新记录')
        if reached_start or not items or page >= data['pages']:
            return totals
    raise RuntimeError('用量日志分页超过上限')


BREAKER_MESSAGE = 'Our servers are currently overloaded. Please try again later.'


def _breaker_message(value):
    """Match only the complete upstream message, never unrelated JSON fields or codes."""
    if isinstance(value, str):
        value = value.strip()
        if value == BREAKER_MESSAGE:
            return True
        if not value.startswith('{'):
            return False
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return False
    if not isinstance(value, dict):
        return False
    error = value.get('error')
    message = error.get('message') if isinstance(error, dict) else value.get('message')
    return isinstance(message, str) and message.strip() == BREAKER_MESSAGE


class TruncatedAttempts(ValueError):
    """An earlier attempt may have belonged to any account in the sampled scope."""


def _failed_attempts(detail, start, end, *, for_breaker=False):
    """Extract only attributable attempts; gateway status is not the upstream status."""
    events = detail.get('upstream_errors')
    if isinstance(events, str) and events:
        events = json.loads(events)
    if events is not None and events != '' and not isinstance(events, list):
        raise ValueError('上游尝试日志格式无效')
    if events and len(events) > 128:
        raise ValueError('单条日志归属尝试过多')
    if not events:
        if not detail.get('upstream_status_code'):
            return []
        events = [{'account_id': detail.get('account_id'),
                   'upstream_status_code': detail['upstream_status_code'],
                   'message': detail.get('upstream_error_message'), 'detail': detail.get('upstream_error_detail')}]
    created = datetime.fromisoformat(detail['created_at'].replace('Z', '+00:00'))
    if created.tzinfo is None:
        raise ValueError('上游尝试日志缺少时区')
    observed = created.timestamp()
    request = detail.get('request_id') or detail.get('client_request_id')
    attempts = []
    for position, event in enumerate(events):
        if not isinstance(event, dict):
            raise ValueError('上游尝试日志格式无效')
        if for_breaker:
            # Never coerce booleans or fractional IDs/status codes into account actions.
            for field in ('account_id', 'upstream_status_code', 'at_unix_ms'):
                raw = event.get(field)
                if raw is not None and raw != '' and not (type(raw) is int or
                        (isinstance(raw, str) and raw.isascii() and raw.isdigit())):
                    raise ValueError('上游尝试字段无效')
        event_ms = int(event.get('at_unix_ms') or 0)
        stamp = event_ms / 1000 if event_ms else observed
        if event.get('dropped_earlier_attempts') and stamp >= start:
            raise TruncatedAttempts('上游尝试详情已截断')
        account = int(event.get('account_id') or 0)
        status = int(event.get('upstream_status_code') or 0)
        if account <= 0 or not start <= stamp < end:
            continue
        if status < 400 and (status or not event.get('kind')):
            continue
        identity = event.get('upstream_request_id') or request
        # Without an attempt timestamp or request ID, keep separate retries in the same log.
        if not identity or not event_ms:
            identity = (int(detail['id']), position)
        event_key = (str(account), stamp, status, identity)
        overload = False
        if status == 503:
            fields = (event.get(key) for key in ('message', 'detail', 'upstream_response_body'))
            if for_breaker:
                overload = any(_breaker_message(value) for value in fields)
            else:
                # Keep the broader daily reference metric separate from account writes.
                overload = any(marker in value.lower() for value in fields if isinstance(value, str)
                               for marker in OVERLOAD_MARKERS)
        attempts.append((event_key, overload))
    return attempts


class _AttemptDetailCache:
    """Bound parsed metadata by both row count and attempt count; retain no raw details."""

    def __init__(self):
        self.entries = OrderedDict()
        self.attempts = 0
        self.lock = threading.Lock()

    def _discard(self, key):
        _, entries = self.entries.pop(key)
        self.attempts -= len(entries)

    def partition(self, site, ids, start):
        hits, missing = [], []
        with self.lock:
            for key in list(self.entries):
                if key[0] == site and key[1] not in ids:
                    self._discard(key)
            for log_id in sorted(ids, reverse=True):
                key = (site, log_id)
                cached = self.entries.get(key)
                if cached is not None and cached[0] <= start:
                    self.entries.move_to_end(key)
                    hits.append(cached[1])
                else:
                    missing.append(log_id)
        return hits, missing

    def remember(self, site, log_id, start, attempts):
        key = (site, log_id)
        with self.lock:
            if key in self.entries:
                self._discard(key)
            self.entries[key] = (start, attempts)
            self.attempts += len(attempts)
            while len(self.entries) > DAILY_LOG_LIMIT or self.attempts > DAILY_ATTEMPT_CACHE_LIMIT:
                self._discard(next(iter(self.entries)))


_attempt_detail_cache = _AttemptDetailCache()


def _overload_failures(opener, base, key, end, *, read=None, hours=None):
    if read is None:
        read = _DailyOverloadReader(opener, base, key).get
    path = '/api/v1/admin/ops/upstream-errors'
    start = _window_start(end, hours)
    params = {'start_time': start.isoformat(), 'end_time': end.isoformat(), 'view': 'all', 'page_size': 500}
    start_ts, end_ts = start.timestamp(), end.timestamp()
    site = hashlib.sha256((base + '\0' + key).encode()).digest()

    def read_attempts(log_id):
        detail = read(f'{path}/{log_id}')
        entries = []
        for (account, stamp, status, request), overloaded in _failed_attempts(detail, start_ts, math.inf):
            if isinstance(request, str):
                request = hashlib.blake2s(request.encode(), digest_size=16).digest()
            entries.append(((account, stamp, status, request), overloaded))
        _attempt_detail_cache.remember(site, log_id, start_ts, entries)
        return entries

    ids = set()
    page = 1
    while True:
        data = read(path, {**params, 'page': page})
        if not isinstance(data['items'], list) or not 0 <= data['total'] <= DAILY_LOG_LIMIT or page > 100:
            raise ValueError('上游日志分页超过上限')
        ids.update(int(row['id']) for row in data['items'])
        if len(ids) > DAILY_LOG_LIMIT:
            raise ValueError('上游日志数量超过上限')
        if page >= data['pages']:
            if len(ids) != data['total']:
                raise ValueError('上游日志分页不完整')
            break
        page += 1

    hits, missing = _attempt_detail_cache.partition(site, ids, start_ts)
    attempts = {}

    def collect(batch):
        for identity, overloaded in batch:
            if start_ts <= identity[1] < end_ts:
                attempts[identity] = overloaded or attempts.get(identity, False)
        if len(attempts) > 100_000:
            raise ValueError('上游尝试记录超过上限')

    for batch in hits:
        collect(batch)
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        for batch in pool.map(read_attempts, missing):
            collect(batch)
    finally:
        pool.shutdown(cancel_futures=True)

    totals = defaultdict(lambda: {'failed': 0, 'overloaded': 0})
    for (account, *_), overloaded in attempts.items():
        totals[account]['failed'] += 1
        totals[account]['overloaded'] += int(overloaded)
    return totals


def _sample_result(read, metric, source, warnings):
    try:
        return read()
    except (OSError, EOFError, HTTPException, ValueError, KeyError, TypeError, AttributeError, OverflowError, RuntimeError) as exc:
        if isinstance(exc, TimeoutError) or (isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)):
            reason = source+'采样超时'
        elif isinstance(exc, HTTPError):
            reason = f'{source}接口返回 HTTP {exc.code}'
            exc.close()
        elif isinstance(exc, (OSError, HTTPException, EOFError)):
            reason = source+'读取失败'
        else:
            reason = source+'未能完整采集'
        warnings.append(f'{metric}暂不可用（{reason}）')
        logging.warning('Monitor: %s (%s)', reason, type(exc).__name__)
        return None


def _daily_overload(opener, base, key, end, account_ids):
    read = _DailyOverloadReader(opener, base, key).get
    with ThreadPoolExecutor(max_workers=1) as pool:
        success_job = pool.submit(_overload_successes, opener, base, key, end, account_ids, read=read)
        failures = _overload_failures(opener, base, key, end, read=read)
        successes = success_job.result()
    by_account = {}
    for account_id in account_ids:
        counts = failures.get(str(account_id), {'failed': 0, 'overloaded': 0})
        attempts = successes[str(account_id)] + counts['failed']
        by_account[account_id] = {'requests': attempts, 'overloaded': counts['overloaded']}
    return end.isoformat(), by_account


def tuning_attempts(end, account_ids, *, cancel=None):
    """Use the 503 monitor's attribution and API budget for a closed three-hour window."""
    base, key = _config()
    opener = _opener()
    read = _DailyOverloadReader(opener, base, key, cancel=cancel).get
    successes = _overload_successes(opener, base, key, end, account_ids, read=read, hours=3)
    failures = _overload_failures(opener, base, key, end, read=read, hours=3)
    return {
        int(account_id): dict(failures.get(account_id, {'failed': 0, 'overloaded': 0}), success=count)
        for account_id, count in successes.items()
    }


def _start_daily_overload(opener, base, key, end, rows):
    # Called under the snapshot lock. Refreshes can reuse an in-flight scan.
    global _daily_future, _daily_scope, _daily_started
    ids = frozenset(row['id'] for row in rows)
    scope = (base, hashlib.sha256(key.encode()).digest(), ids, _window_start(end))
    if _daily_future is not None:
        if scope == _daily_scope and (not _daily_future.done() or time.monotonic() - _daily_started < SNAPSHOT_TTL_SECONDS):
            return
        _daily_future.cancel()
    _daily_scope = scope
    _daily_started = time.monotonic()
    _daily_future = _daily_pool.submit(_daily_overload, opener, base, key, end, ids)


def _finish_daily_overload(snapshot):
    if not snapshot.get('overload_503_pending') or not _daily_future.done():
        return snapshot
    # Replace the snapshot so an in-progress HTTP response keeps its original rows.
    result = {**snapshot, 'overload_503_pending': False}
    warnings = [snapshot['warning']] if snapshot.get('warning') else []
    sample = _sample_result(_daily_future.result, '今日 503 过载率', '上游尝试统计', warnings)
    if sample is None:
        result['warning'] = '；'.join(warnings)
        return result
    result['overload_503_sampled_at'], counts = sample
    rows = []
    for row in snapshot['accounts']:
        value = counts[row['id']]
        rate = round(100 * value['overloaded'] / value['requests'], 1) if value['requests'] else None
        rows.append({**row, 'overload_503_sample_today': value, 'overload_503_rate_today': rate})
    result['accounts'] = rows
    return result


def _directory(fetch, path, field):
    seen = set()
    for page in range(1, 101):
        body = fetch(path, {'page': page, 'page_size': 100})
        if isinstance(body, dict):
            batch = body.get('items', body.get(field))
            total, pages = body.get('total'), body.get('pages')
        else:
            batch, total, pages = body, None, None
        if not isinstance(batch, list):
            raise ValueError('管理接口列表格式无效')
        for item in batch:
            if not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] <= 0:
                raise ValueError('管理接口记录格式无效')
            if item['id'] in seen:
                raise ValueError('管理接口分页包含重复记录')
            seen.add(item['id'])
            if len(seen) > 10_000:
                raise ValueError('管理接口记录超过数量上限')
            yield item
        if (not batch or pages is not None and page >= pages
                or total is not None and len(seen) >= total
                or total is None and pages is None and len(batch) < 100):
            if total is not None and len(seen) != total:
                raise ValueError('管理接口分页不完整')
            return
    raise ValueError('管理接口分页超过数量上限')


def _collect():
    base, key = _config()
    opener = _opener()
    deadline = time.monotonic() + DIRECTORY_TIMEOUT

    def fetch(path, params=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('账号目录采集超时')
        note_admin_request()
        return _get(opener, base, key, path, params, timeout=min(15, remaining))

    def availability():
        states = fetch('/api/v1/admin/ops/account-availability')['account']
        if not isinstance(states, dict):
            raise ValueError('可用性数据格式无效')
        return states

    def proxy_directory():
        return {str(p['id']): {'name': _label(p.get('name')), 'expires_at': _timestamp(p.get('expires_at'))}
                for p in _directory(fetch, '/api/v1/admin/proxies', 'proxies')}

    def group_directory():
        return {f"#{g['id']}": _label(g.get('name'))
                for g in _directory(fetch, '/api/v1/admin/groups', 'groups')}

    # Get the required directory before optional lookups spend the shared time budget.
    # Only retain the normalized row, status and proxy reference from each raw account.
    directory_started = time.time()
    directory = [(normalize(a, scoped=_limited_admin_key(key)), _label(a.get('status')), _label(a.get('proxy_id')),
                  bool(not a.get('groups') and a.get('group_ids')))
                 for a in _directory(fetch, '/api/v1/admin/accounts', 'accounts')]
    warnings = []
    sampled = datetime.now(timezone.utc)
    overload_enabled = os.getenv('OPS_ACCOUNT_OVERLOAD_ENABLED', 'true').strip().lower() == 'true'
    if not directory:
        return {'updated_at': sampled.isoformat(timespec='milliseconds'), 'accounts': [], 'total': 0,
                'directory_started_at': directory_started, 'overload_503_enabled': overload_enabled, 'overload_503_pending': False}
    states = _sample_result(availability, '账号可用性', '可用性', warnings) or {}
    names = (_sample_result(group_directory, '分组名称', '分组目录', warnings) or {}
             if any(needs_names for _, _, _, needs_names in directory) else {})
    proxies = (_sample_result(proxy_directory, '代理信息', '代理', warnings) or {}
               if any(proxy_id for _, _, proxy_id, _ in directory) else {})
    rows = []
    for row, status, proxy_id, needs_names in directory:
        state = states.get(str(row['id']))
        row.update(_account_state({'status': status, 'schedulable': row['schedulable']},
                                  state if isinstance(state, dict) else {}))
        if needs_names:
            row['groups'] = [names.get(g) or g for g in row['groups']]
        proxy = proxies.get(proxy_id)
        if proxy and proxy['name']:
            row.update(proxy_name=proxy['name'], proxy_expires_at=proxy['expires_at'], proxy_state='visible')
        rows.append(row)
    result = {'updated_at': sampled.isoformat(timespec='milliseconds'), 'accounts': rows, 'total': len(rows),
              'directory_started_at': directory_started, 'overload_503_enabled': overload_enabled, 'overload_503_pending': overload_enabled}
    samples = _sample_result(lambda: _cache_stats(opener, base, key, sampled), '缓存命中率', '用量日志', warnings)
    if warnings:
        result['warning'] = '；'.join(warnings)
    if samples is not None:
        result['cache_sampled_at'] = sampled.isoformat()
    for row in rows:
        sample = None if samples is None else samples[str(row['id'])]
        row['cache_sample_today'] = sample
        row['cache_hit_rate_today'] = (round(100 * sample['cache_read_tokens'] / sample['input_tokens'], 1)
                                   if sample and sample['input_tokens'] else None)
        row['overload_503_sample_today'] = row['overload_503_rate_today'] = None
    if overload_enabled:
        _start_daily_overload(opener, base, key, sampled, rows)
    return result


def _safe_failure(exc):
    if isinstance(exc, SnapshotUnavailable):
        return str(exc)
    if isinstance(exc, HTTPError):
        exc.close()
        return f'账号采集失败（HTTP {exc.code}）'
    if isinstance(exc, TimeoutError):
        return '账号采集超时'
    return '账号采集失败，请检查上游连接和管理员读取权限'


def _snapshot_age(snapshot):
    now = time.time()
    sampled = datetime.fromisoformat(snapshot['updated_at'])
    today = datetime.fromtimestamp(now, BEIJING).date()
    return now - sampled.timestamp(), sampled.astimezone(BEIJING).date() != today


def _last_result():
    if _snapshot is None:
        raise SnapshotUnavailable(_last_error or '账号数据采集中，请稍后重试')
    age, crossed_midnight = _snapshot_age(_snapshot)
    if age >= STALE_TTL_SECONDS or age < 0:
        raise SnapshotUnavailable((_last_error or '正在同步账号') + '，上次快照已过期')
    if crossed_midnight:
        # Keep the directory usable during retries without relabelling yesterday's samples.
        rows = [dict(row, cache_sample_today=None, cache_hit_rate_today=None,
                     overload_503_sample_today=None, overload_503_rate_today=None)
                for row in _snapshot['accounts']]
        return dict(_snapshot, accounts=rows, stale=True, overload_503_pending=False,
                    cache_sampled_at=None, overload_503_sampled_at=None,
                    warning=(_last_error or '正在同步账号') + '，显示上次账号目录，北京时间今日统计待更新')
    if _last_error or age >= SNAPSHOT_TTL_SECONDS:
        message = (_last_error or '正在同步账号') + '，显示上次成功数据'
        return {**_snapshot, 'stale': True,
                'warning': '；'.join(filter(None, (_snapshot.get('warning'), message)))}
    return _snapshot


def snapshot(force=False):
    """Serve one process-wide hourly snapshot. Concurrent callers share collection and failures."""
    global _snapshot, _refreshing, _retry_after, _last_error
    with _condition:
        if _refreshing:
            if _snapshot is None:
                _condition.wait_for(lambda: not _refreshing, timeout=DIRECTORY_TIMEOUT + CACHE_STATS_TIMEOUT + 5)
            return _last_result()
        crossed_midnight = False
        if _snapshot is not None:
            _snapshot = _finish_daily_overload(_snapshot)
            age, crossed_midnight = _snapshot_age(_snapshot)
            if not force and not crossed_midnight and 0 <= age < SNAPSHOT_TTL_SECONDS and not _last_error:
                return _snapshot
        if time.monotonic() < _retry_after and (not crossed_midnight or _last_error):
            return _last_result()
        _refreshing = True
        _changes_during_refresh.clear()
    try:
        collected = _collect()
    except Exception as exc:
        error = _safe_failure(exc)
        logging.warning('Account monitor: %s (%s)', error, type(exc).__name__)
        with _condition:
            _last_error = error
            _refreshing = False
            _retry_after = time.monotonic() + REFRESH_COOLDOWN
            _condition.notify_all()
            return _last_result()
    with _condition:
        try:
            if _changes_during_refresh:
                collected = _merge_changes(collected, _changes_during_refresh)
            _snapshot = _finish_daily_overload(collected)
            _last_error = ''
            return _last_result()
        finally:
            _refreshing = False
            _retry_after = time.monotonic() + REFRESH_COOLDOWN
            _condition.notify_all()


_changes_during_refresh = {}


def _merge_changes(snapshot, changes):
    return {**snapshot, 'accounts': [{**row, **changes[row['id']]} if row['id'] in changes else row
                                      for row in snapshot['accounts']]}


def update_account(raw_account, availability=None, *, publish=True):
    """Patch only verified state. Samples fetched before a mutation cannot revert it."""
    account_id = raw_account.get('id')
    if type(account_id) is not int or account_id <= 0 or type(raw_account.get('schedulable')) is not bool:
        raise ValueError('账号调度确认数据无效')
    known_availability = isinstance(availability, dict) and bool(availability)
    change = {'id': account_id, **_account_state(raw_account, availability if known_availability else {})}
    with _condition:
        if _snapshot is not None:
            previous = next((row for row in _snapshot['accounts'] if row['id'] == account_id), None)
            if (not known_availability and previous and previous.get('schedulable') is True and change['schedulable']
                    and change['status'] == '状态待确认'):
                for field in ('status', 'status_category', 'healthy'):
                    change[field] = previous[field]
        return _record_change(change) if publish else change


def update_config(account_id, *, priority, concurrency, groups):
    """Show a verified manual edit now instead of waiting for the next directory read."""
    with _condition:
        return _record_change({'id': account_id, 'priority': priority, 'concurrency': concurrency,
                               'groups': groups, 'groups_scope': 'full'})


def unknown_schedule(account_id):
    return {'id': account_id, 'schedulable': None, 'status': '状态待确认',
            'status_category': 'error', 'healthy': False}


def mark_schedule_unknown(account_id):
    """A write without a verified readback must not present the old schedule as known."""
    if type(account_id) is not int or account_id <= 0:
        raise ValueError('账号 ID 无效')
    with _condition:
        return _record_change(unknown_schedule(account_id))


def _record_change(change):
    global _snapshot
    if _snapshot is not None:
        _snapshot = _merge_changes(_snapshot, {change['id']: change})
    if _refreshing:
        _changes_during_refresh[change['id']] = {**_changes_during_refresh.get(change['id'], {}), **change}
    return change
