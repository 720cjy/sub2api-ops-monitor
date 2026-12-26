#!/usr/bin/env python3
"""Sub2API operations dashboard with account group rotation."""

from __future__ import annotations

import json
from collections import Counter, deque
from itertools import chain
import fcntl
import ipaddress
import math
import tempfile
import os
import re
import gzip
import html
import hashlib
import hmac
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import account_monitor
import account_tuning
import account_policy
import quality
import quality_review
import quality_sampler
import usage

ROOT = Path(__file__).resolve().parent

# The shared local-service-hub env file also contains MONITOR_PORT=8088 for
# the account-pool monitor. Use a dedicated variable so the two services do
# not accidentally bind the same port.
PORT = int(os.getenv("OPS_MONITOR_PORT", "8095"))
BIND_HOST = os.getenv("OPS_MONITOR_BIND_HOST", "127.0.0.1")
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_HOSTS.update(host.strip() for host in os.getenv("OPS_MONITOR_ALLOWED_HOSTS", "").split(",") if host.strip())
WRITE_TOKEN = secrets.token_urlsafe(32)
ACCOUNT_MONITOR_ENABLED = os.getenv("OPS_ACCOUNT_MONITOR_ENABLED", "true").lower() == "true"
ACCOUNT_RESET_CARDS_ENABLED = os.getenv("OPS_ACCOUNT_RESET_CARDS_ENABLED", "false").strip().lower() == "true"
reset_card_actions = account_monitor.ResetCardActions()
ACCOUNT_SCHEDULING_ENABLED = os.getenv("OPS_ACCOUNT_SCHEDULING_ENABLED", "false").strip().lower() == "true"
MANUAL_PRIORITY_ENABLED = os.getenv("OPS_ACCOUNT_MANUAL_PRIORITY_ENABLED", "false").strip().lower() == "true"
MANUAL_REST_ENABLED = os.getenv("OPS_ACCOUNT_MANUAL_REST_ENABLED", "false").strip().lower() == "true"
RESET_CARD_OPERATORS = {name.strip() for name in os.getenv("OPS_ACCOUNT_RESET_CARDS_OPERATORS", "").split(",") if name.strip()}
SCHEDULING_API_KEY = os.getenv("OPS_ACCOUNT_SCHEDULING_API_KEY", "").strip()
SCHEDULING_OPERATORS = {name.strip() for name in os.getenv("OPS_ACCOUNT_SCHEDULING_OPERATORS", "").split(",") if name.strip()}
schedule_journal = account_monitor.ScheduleJournal(reset_card_actions)
account_tuner = account_tuning.Tuning(reset_card_actions)
tuning_write_lock = threading.Lock()
# "all" permits discovery in one registered group. A saved roster still gates every write.
TUNING_POLICY = account_policy.POLICY
TUNING_ENABLED = ACCOUNT_MONITOR_ENABLED and account_tuning.configured()
TUNING_ALL = TUNING_ENABLED and os.getenv("OPS_ACCOUNT_TUNING_ACCOUNT_IDS", "").strip() == "all"
TUNING_ACCOUNTS = (account_tuning.ids("OPS_ACCOUNT_TUNING_ACCOUNT_IDS")
                   if TUNING_ENABLED and not TUNING_ALL else frozenset())
TUNING_GROUPS = account_tuning.ids("OPS_ACCOUNT_TUNING_GROUP_IDS", 8) if TUNING_ENABLED else frozenset()
TUNING_API_KEY = os.getenv("OPS_ACCOUNT_TUNING_API_KEY", "").strip() if TUNING_ENABLED else ""
TUNING_MEMBERSHIP_KEY = os.getenv("OPS_ACCOUNT_TUNING_MEMBERSHIP_API_KEY", "").strip()

AUDIT_PROXY_SECRET = os.getenv("OPS_AUDIT_PROXY_SECRET", "")
BASE_URL = os.getenv("SUB2API_BASE_URL", "").rstrip("/")
API_KEY = os.getenv("SUB2API_ADMIN_API_KEY", "").strip()
FULL_ADMIN_ACCESS = os.getenv("OPS_ADMIN_FULL_ACCESS", "false").strip().lower() == "true"
TUNING_AUTHORIZATION_ID = os.getenv("OPS_ACCOUNT_TUNING_AUTHORIZATION_ID", "").strip()


def limited_admin_key(key):
    """A scoped-key transport can also carry a custodian-verified full administrator."""
    return key.startswith("adm_sc_") and not (FULL_ADMIN_ACCESS and API_KEY and key == API_KEY)


membership_key = TUNING_MEMBERSHIP_KEY or API_KEY
TUNING_READY = bool((TUNING_ACCOUNTS or TUNING_ALL) and TUNING_GROUPS and TUNING_API_KEY.startswith("adm_sc_")
                    and membership_key and not limited_admin_key(membership_key))
TUNING_EXTRA_GROUPS = account_tuning.ids("OPS_ACCOUNT_TUNING_EXTRA_GROUP_IDS", 7)
MULTI_TUNING_REQUESTED = bool(os.getenv("OPS_ACCOUNT_TUNING_EXTRA_GROUP_IDS", "").strip())


def configured_group_writers():
    raw = os.getenv("OPS_ACCOUNT_TUNING_GROUP_WRITE_KEYS", "").strip()
    if not raw:
        return {}
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(values, dict):
        return {}
    refs = set()
    writers = {}
    for group, key in values.items():
        ref = re.fullmatch(r"adm_sc_([a-f0-9]{24})_[a-f0-9]{64}", key) if isinstance(key, str) else None
        shared_admin = FULL_ADMIN_ACCESS and key == API_KEY
        if (not re.fullmatch(r"[1-9][0-9]{0,17}", group) or not ref
                or (not shared_admin and (ref[1] in refs
                    or key in (TUNING_API_KEY, SCHEDULING_API_KEY, API_KEY, membership_key)))):
            return {}
        refs.add(ref[1])
        writers[int(group)] = key
    return writers


TUNING_GROUP_WRITE_KEYS = configured_group_writers()
GROUP_WRITE_KEYS_REQUESTED = bool(os.getenv("OPS_ACCOUNT_TUNING_GROUP_WRITE_KEYS", "").strip())
TUNING_EXTRA_CONFIG_ERROR = (MULTI_TUNING_REQUESTED or GROUP_WRITE_KEYS_REQUESTED) and (
    not TUNING_READY or (MULTI_TUNING_REQUESTED and not TUNING_EXTRA_GROUPS) or len(TUNING_GROUPS) != 1
    or bool(TUNING_EXTRA_GROUPS & TUNING_GROUPS) or any(group >= 2**53 for group in TUNING_EXTRA_GROUPS)
    or (set(TUNING_GROUP_WRITE_KEYS) != set(TUNING_GROUPS | TUNING_EXTRA_GROUPS)
        and not (FULL_ADMIN_ACCESS and TUNING_API_KEY == API_KEY and not GROUP_WRITE_KEYS_REQUESTED)))


class TuningRuntime:
    def __init__(self, group=None):
        self.group = group
        self.tuner = account_tuning.Tuning(reset_card_actions, group) if group is not None else None
        self.status = {"last_evaluated_at": None, "error": "", "waiting": "等待完整采样"}
        self.recovery_failures = (None, None, {})
        self.breaker_retry = (None, None, {})
        self.roster_status = {}
        self.wakeup = threading.Event()
        self.roster_wakeup = threading.Event()

    def run(self, fn):
        token = tuning_context.set(self)
        try:
            return fn()
        finally:
            tuning_context.reset(token)


primary_tuning_runtime = TuningRuntime()
tuning_context = ContextVar("tuning_context", default=primary_tuning_runtime)
extra_tuning_runtimes = {group: TuningRuntime(group) for group in sorted(TUNING_EXTRA_GROUPS)
                         if not TUNING_EXTRA_CONFIG_ERROR}


def active_tuner():
    return tuning_context.get().tuner or account_tuner


def tuning_action_lock(*, wait=False):
    group = tuning_context.get().group
    key = "event-policy" if group is None else f"event-policy-{group}"
    return active_tuner().ledger._account_lock(key, wait=wait)


def tuning_groups():
    group = tuning_context.get().group
    return TUNING_GROUPS if group is None else frozenset({group})


def whole_group_tuning():
    return TUNING_ALL or tuning_context.get().group is not None


def site_policy_states(root):
    yield None, root
    for group, state in root.get("group_tuning", {}).items():
        yield int(group), state


def account_has_tuning_operation(root, aid, *, skip_current=False):
    current = tuning_context.get().group
    for group, state in site_policy_states(root):
        if skip_current and current == group:
            continue
        node = state.get("event_policy", {}).get(str(aid), {})
        trial = state.get("trial")
        if "intent" in node or "rest" in node or (trial and trial.get("id") == aid):
            return True
    return False


def has_tuning_membership(root, aid):
    return (aid in primary_tuning_runtime.run(lambda: registered_accounts(root))
            or any(aid in selected_accounts(state.get("pilot", {})) or aid in state["holds"]
                   for group, state in site_policy_states(root) if group is not None))


POLL_SECONDS = max(5, int(os.getenv("POLL_INTERVAL_SECONDS", "30")))
PAGE_SIZE = max(10, min(500, int(os.getenv("OPS_PAGE_SIZE", "500"))))
DATA_RETENTION_HOURS = max(24, int(os.getenv("OPS_DATA_RETENTION_HOURS", "168")))
MAX_API_PAGES = max(1, int(os.getenv("OPS_MAX_API_PAGES", "300")))
TIMEOUT = max(3, int(os.getenv("HTTP_TIMEOUT_SECONDS", "15")))
ROTATION_CAPABILITY_CACHE_SECONDS = max(5, int(os.getenv("ROTATION_CAPABILITY_CACHE_SECONDS", "60")))
ROTATION_CAPABILITY_RETRY_SECONDS = max(5, int(os.getenv("ROTATION_CAPABILITY_RETRY_SECONDS", "30")))
# Upper bound of rows sent to the browser per list for the selected time range.
MAX_WINDOW_ROWS = max(100, int(os.getenv("OPS_MAX_WINDOW_ROWS", "1000000")))
HISTORY_DAYS = max(1, DATA_RETENTION_HOURS // 24)
HISTORY_MIN_WINDOW = timedelta(hours=1)
EVENTS_LIMIT = 300
AUTO_ROTATION_STATE_FILE = Path(os.getenv("AUTO_ROTATION_STATE_FILE", "./data/auto-rotation.json"))
PROBE_ENABLED = os.getenv("ROTATION_PROBE_ENABLED", "true").lower() == "true"
PROBE_MODEL = os.getenv("ROTATION_PROBE_MODEL", "gpt-6-sol").strip() or "gpt-6-sol"
PROBE_MODELS = ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-6-sol", "gpt-6-astra")
QUIET_RESET_SECONDS = 24 * 60 * 60
COOLDOWN_SECONDS = (600, 3 * 60 * 60, 6 * 60 * 60, 24 * 60 * 60)
MIN_GROUP_MODEL_CAPACITY = max(1, int(os.getenv("MIN_GROUP_MODEL_CAPACITY", "1")))
MIN_GROUP_CAPACITY = max(1, int(os.getenv("MIN_GROUP_CAPACITY") or MIN_GROUP_MODEL_CAPACITY))
GROUP_MUTATION_PATH = os.getenv("SUB2API_ATOMIC_GROUP_PATH", "").strip()
STOCK_ROTATION = os.getenv("SUB2API_ROTATION_MODE", "receipts") == "stock"


def is_loopback_bind(host: str) -> bool:
    normalized = host.strip().lower().strip("[]")
    if normalized in {"localhost", "localhost."}:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


REMOTE_BIND_REQUIRES_OPERATOR = not is_loopback_bind(BIND_HOST)


def account_operator_allowed(actor: str, operators: set[str]) -> bool:
    # actor comes only from Handler.operator(), after authenticating the proxy.
    if AUDIT_PROXY_SECRET:
        return actor != "@local" and actor in operators
    return not REMOTE_BIND_REQUIRES_OPERATOR and "@local" in operators


def can_reset_cards(actor: str) -> bool:
    return ACCOUNT_RESET_CARDS_ENABLED and account_operator_allowed(actor, RESET_CARD_OPERATORS)


def can_schedule_accounts(actor: str) -> bool:
    return (ACCOUNT_SCHEDULING_ENABLED and (not SCHEDULING_API_KEY or SCHEDULING_API_KEY.startswith("adm_sc_"))
            and account_operator_allowed(actor, SCHEDULING_OPERATORS))


def schedule_readonly_reason(actor):
    if not ACCOUNT_MONITOR_ENABLED or not ACCOUNT_SCHEDULING_ENABLED:
        return "服务端未开启账号调度写入"
    if SCHEDULING_API_KEY and not SCHEDULING_API_KEY.startswith("adm_sc_"):
        return "调度写入密钥需要使用主站受限管理密钥"
    return "" if can_schedule_accounts(actor) else "当前登录身份未获调度授权"


def named_tuning_operator(actor):
    # Match Handler.operator even when checking a configured or saved name in a worker.
    # The loopback @local exception applies only to ordinary account operations.
    return (len(AUDIT_PROXY_SECRET) >= 32 and isinstance(actor, str) and 0 < len(actor) <= 120
            and actor.isprintable() and actor == actor.strip() and actor != "@local" and can_schedule_accounts(actor))


def policy_control_available():
    # A pilot able to remove memberships must also have an authorized stop control.
    return any(named_tuning_operator(actor) for actor in SCHEDULING_OPERATORS)


def can_control_site_schedule(actor):
    return (ACCOUNT_MONITOR_ENABLED and named_tuning_operator(actor)
            and SCHEDULING_API_KEY.startswith("adm_sc_") and bool(membership_key)
            and not limited_admin_key(membership_key))


def can_edit_site_priority(actor):
    return MANUAL_PRIORITY_ENABLED and can_control_site_schedule(actor)


def can_edit_site_config(actor):
    """Concurrency and memberships need the same complete administrator for reads and writes."""
    return can_edit_site_priority(actor) and FULL_ADMIN_ACCESS and SCHEDULING_API_KEY == API_KEY


def site_control_reason(actor, enabled, setting):
    """Say which prerequisite is missing instead of silently hiding a control."""
    if reason := schedule_readonly_reason(actor):
        return reason
    if not enabled:
        return f"服务端未开启（{setting}）"
    if not named_tuning_operator(actor):
        return "需要通过登录代理识别的具名操作员"
    if not SCHEDULING_API_KEY:
        return "服务端未配置调度写入密钥"
    if not can_control_site_schedule(actor):
        return "完整账号读取密钥权限不足，需要全权管理密钥"
    return ""


def site_config_reason(actor):
    return (site_control_reason(actor, MANUAL_PRIORITY_ENABLED, "OPS_ACCOUNT_MANUAL_PRIORITY_ENABLED")
            or ("" if can_edit_site_config(actor) else "并发和分组需要全权管理密钥（OPS_ADMIN_FULL_ACCESS）"))


operation_waiters = set()


@contextmanager
def site_operation_lock(seconds=15):
    """Wait briefly for a tuning cycle. An immediate refusal made the controls fail at random."""
    deadline = time.monotonic() + seconds
    waiter = object()
    try:
        while True:
            lock = active_tuner().ledger._account_lock("event-policy" if tuning_context.get().group is None
                                                      else f"event-policy-{tuning_context.get().group}")
            try:
                lock.__enter__()
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                operation_waiters.add(waiter)
                time.sleep(.1)
    finally:
        operation_waiters.discard(waiter)
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def can_control_manual_rest(actor):
    return MANUAL_REST_ENABLED and can_control_site_schedule(actor)


def priority_distribution(accounts):
    counts = Counter()
    for account in accounts:
        if account.get("schedulable") is not True:
            continue
        priority = account.get("priority")
        counts[priority if type(priority) is int and priority >= 0 else None] += 1
    return [{"priority": level, "count": counts[level]}
            for level in sorted(counts, key=lambda n: (n is None, n))]


def atomic_group_path_ready() -> bool:
    return GROUP_MUTATION_PATH == "/api/v1/admin/accounts/{account_id}/group-memberships"


ROTATION_API = "/api/v1/admin/rotation"
ROTATION_PROTOCOL = "membership-receipts-v1"
ERROR_LOOKBACK_SECONDS = 600
STOCK_SCAN_MAX_READS = max(2, int(os.getenv("STOCK_SCAN_MAX_READS", "16")))
STOCK_SCAN_SECONDS = max(1, int(os.getenv("STOCK_SCAN_SECONDS", "10")))
STOCK_MAX_PENDING_READS = 4


SENSITIVE_KEYS = {"api_key", "user_id", "user_email", "request_id", "trace_id"}
CREDENTIAL_FIELD = re.compile(
    r"(?:(?:x|admin|sub2api[-_ ]?admin)[-_ ]?)?api[-_ ]?key|"
    r"(?:x[-_ ]?)?(?:access|refresh|id|auth|ops|session|bearer)?[-_ ]?token|"
    r"(?:client[-_ ]?)?secret|(?:proxy[-_ ]?)?authorization|(?:set[-_ ]?)?cookie|"
    r"password|passwd|credentials?|private[-_ ]?key|(?:aws[-_ ]?)?secret[-_ ]?(?:access[-_ ]?)?key|"
    r"x[-_ ]?ops[-_ ]?proxy[-_ ]?secret", re.I)
CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(?<![\w])(?:["']?)(?:""" + CREDENTIAL_FIELD.pattern + r""")(?:\\?["'])?\s*[:=]\s*""", re.I)
STRUCTURED_BODY = re.compile(r"""\{\s*["'}]|\[\s*["'{\[]""")
ENDPOINTS = {
    "upstream": "/api/v1/admin/ops/upstream-errors",
    "request": "/api/v1/admin/ops/request-errors",
    "logs": "/api/v1/admin/ops/requests",
}
LIST_FIELDS = {"upstream": "upstream_errors", "request": "request_errors", "logs": "request_logs"}
META_FIELDS = (
    "ready", "connected", "updated_at", "last_success_at", "last_error",
    "account_stats", "group_stats", "summary", "history", "sources", "poll_interval_seconds", "retention_hours",
)


def redact_text(value: Any, depth: int = 0) -> str:
    """Scrub structured error bodies before serializing them or persisting their text."""
    if depth > 24:
        return "[REDACTED]"
    if isinstance(value, (dict, list)):
        return json.dumps(sanitize(value, depth=depth), ensure_ascii=False)
    text = str(value)
    parts = []
    offset = 0
    body = STRUCTURED_BODY.search(text) if "{" in text or "[" in text else None
    while body:
        prefix = text[offset:body.start()]
        parts.append(redact_plain_text(prefix))
        if CREDENTIAL_ASSIGNMENT.search(prefix):
            return "".join(parts)
        try:
            parsed, offset = json.JSONDecoder().raw_decode(text, body.start())
        except (ValueError, RecursionError):
            # A truncated body may end inside an arbitrarily long credential value.
            parts.append("[REDACTED]")
            return "".join(parts)
        parts.append(json.dumps(sanitize(parsed, depth + 1), ensure_ascii=False))
        body = STRUCTURED_BODY.search(text, offset)
    parts.append(redact_plain_text(text[offset:]))
    return "".join(parts)


def redact_plain_text(text: str) -> str:
    if not text:
        return text
    # A narrower key may be a prefix of another configured credential.
    credentials = (API_KEY, AUDIT_PROXY_SECRET, SCHEDULING_API_KEY, account_monitor.RESET_CARD_WRITE_KEY, TUNING_API_KEY,
                   TUNING_MEMBERSHIP_KEY, WRITE_TOKEN)
    for secret in sorted(credentials, key=len, reverse=True):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    match = CREDENTIAL_ASSIGNMENT.search(text)
    if match:
        # Free-form fields have no reliable end-of-value delimiter.
        text = text[:match.end()] + "[REDACTED]"
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b", "sk-[REDACTED]", text)
    text = re.sub(r"\bAKIA[0-9A-Z]{16}\b", "AKIA[REDACTED]", text)
    text = re.sub(r"\badm_sc_[A-Za-z0-9_-]+\b", "adm_sc_[REDACTED]", text)
    return text


def friendly_error(value: Any) -> str:
    """Keep transient transport details useful without exposing OpenSSL internals."""
    message = redact_text(str(value or "")).strip()
    lowered = message.lower()
    if "unexpected_eof" in lowered or "eof occurred" in lowered or "ssl eof" in lowered:
        return "上游连接异常（SSL EOF），已自动重试"
    if "timed out" in lowered or "timeout" in lowered:
        return "上游连接超时，已自动重试"
    if "connection reset" in lowered or "connection aborted" in lowered:
        return "上游连接被重置，已自动重试"
    return message


def sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 24:
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            name: sanitize(item, depth + 1)
            for name, item in value.items()
            if str(name).lower() not in SENSITIVE_KEYS and not CREDENTIAL_FIELD.fullmatch(str(name))
        }
    if isinstance(value, list):
        return [sanitize(item, depth + 1) for item in value]
    if isinstance(value, str):
        return redact_text(value, depth)
    return value


SSL_CONTEXT = ssl.create_default_context()
try:
    import certifi

    SSL_CONTEXT.load_verify_locations(certifi.where())
except (ImportError, OSError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def unwrap(value: Any) -> Any:
    return value["data"] if isinstance(value, dict) and "data" in value else value


def rows(value: Any) -> list[dict[str, Any]]:
    value = unwrap(value)
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("items", "results", "records", "data"):
            if isinstance(value.get(key), list):
                return [item for item in value[key] if isinstance(item, dict)]
    return []


def page_meta(value: Any) -> dict[str, int]:
    """Pagination metadata returned by the API (the server may cap page_size)."""
    value = unwrap(value)
    meta: dict[str, int] = {}
    if isinstance(value, dict):
        for key in ("total", "page", "page_size", "pages"):
            item = value.get(key)
            if isinstance(item, int) and not isinstance(item, bool):
                meta[key] = item
    return meta


class APIError(RuntimeError):
    def __init__(self, *args, status=None, reason=None):
        super().__init__(*args)
        self.status = status
        self.reason = reason


class ScopeReadError(RuntimeError):
    """Safe to show to a named operator. Never include the upstream error body."""

    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


class HistoryPageLimit(APIError):
    """A populated time window exceeded the configured background sampling budget."""


class UsagePaginationError(APIError):
    """The usage pages could not be combined into a complete window."""


class UsagePageOrderError(UsagePaginationError):
    """Offset pages overlap or disagree with the requested order."""


class CapacityDeferred(RuntimeError):
    """No writes were made; retry this decision with a fresh view next poll."""


def await_capacity_read(future, deadline):
    try:
        return future.result(timeout=max(0, deadline - time.monotonic()))
    except FutureTimeout:
        raise CapacityDeferred("本轮容量核对超时") from None


class OperationNotRecorded(APIError):
    """Lookup found no receipt. This alone cannot establish the outcome of a write."""


class RotationConflict(RuntimeError):
    """The submitted operation refers to an older version of the dashboard state."""


class RotationStorageError(RuntimeError):
    """Rotation decisions cannot currently be persisted safely."""


class RejectedWrite(APIError):
    """A terminal rejection, or an explicit server backoff for this operation."""

    def __init__(self, message: str, status: int = 409, retry_after: float = 0, *,
                 recorded: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.recorded = recorded


class AccountNotFound(APIError):
    pass


class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward a management key to a different origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        original = urllib.parse.urlsplit(req.full_url)
        if (target.scheme, target.netloc) != (original.scheme, original.netloc):
            raise urllib.error.HTTPError(req.full_url, code, "跨来源跳转已拒绝", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client:
    _capability_cache_lock = threading.Lock()
    _capability_cache: dict[tuple[str, str], dict[str, Any]] = {}

    def __init__(self, base_url: str, api_key: str, *, shared_cache: bool = False) -> None:
        if not base_url:
            raise APIError("未配置 SUB2API_BASE_URL")
        try:
            parsed = urllib.parse.urlsplit(base_url)
            host = parsed.hostname
            parsed.port  # Validate the port before opening any request.
        except ValueError:
            raise APIError("SUB2API_BASE_URL 格式无效") from None
        if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None or parsed.query or parsed.fragment:
            raise APIError("SUB2API_BASE_URL 必须是完整的 http(s) 服务地址")
        self.keyed_http = bool(api_key and parsed.scheme == "http")
        if self.keyed_http:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = host.lower() in {"localhost", "localhost."}
            if not loopback:
                raise APIError("携带管理密钥访问远程 Sub2API 必须使用 HTTPS")
        self.rotation_caps_error = ""
        self.rotation_caps = None
        self.rotation_caps_checked_at = 0.0
        self.rotation_caps_retry_at = 0.0
        self.shared_cache = shared_cache
        self.base_url, self.api_key = base_url, api_key

    def _capability_cache_key(self) -> tuple[str, str]:
        return self.base_url, hashlib.sha256(self.api_key.encode()).hexdigest()

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "User-Agent": "sub2api-ops-monitor/1.0", **({"x-api-key": self.api_key} if self.api_key else {})}

    def _urlopen(self, request: urllib.request.Request, *, deadline: float | None = None):
        # urllib otherwise copies x-api-key when following a redirect.
        handlers = [SameOriginRedirect, urllib.request.HTTPSHandler(context=SSL_CONTEXT)]
        if self.keyed_http:
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        last_error = None
        for attempt in range(2):
            try:
                if self.api_key and self.base_url == BASE_URL and self.api_key == API_KEY:
                    if urllib.parse.urlsplit(request.full_url).path in (usage.STATS, usage.SNAPSHOT):
                        resume = account_monitor.reserve_admin_read()
                        if resume is not None:
                            raise usage.Busy(max(1, math.ceil(resume - time.monotonic())))
                    else:
                        account_monitor.note_admin_request()
                timeout = TIMEOUT if deadline is None else min(TIMEOUT, deadline - time.monotonic())
                if timeout <= 0:
                    raise CapacityDeferred("容量核对超时")
                return opener.open(request, timeout=timeout)
            except urllib.error.HTTPError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                detail = str(getattr(exc, "reason", exc)).lower()
                transient = any(token in detail for token in ("ssl", "eof", "timeout", "timed out", "connection reset", "unexpected"))
                if deadline is None and attempt == 0 and transient and request.get_method() in {"GET", "HEAD"}:
                    time.sleep(0.25)
                    continue
                raise
        raise last_error or OSError("请求失败")

    @staticmethod
    def read_body(response, limit: int, deadline: float | None) -> bytes:
        if deadline is None:
            return response.read(limit)
        # read1 returns after at most one buffered raw read. A body trickling
        # bytes must not reset the entire operation's time allowance.
        body = bytearray()
        while len(body) < limit:
            if time.monotonic() >= deadline:
                raise CapacityDeferred("容量核对超时")
            chunk = response.read1(min(65536, limit - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        return bytes(body)

    def http_error_detail(self, response, deadline=None):
        with response:
            try:
                return self.read_body(response, 500, deadline).decode("utf-8", "replace")
            except (OSError, HTTPException, EOFError):
                return "错误响应体读取未完成"

    def get(self, path: str, extra_query: dict[str, str] | None = None, *, deadline: float | None = None) -> Any:
        query_values = {"page": "1", "page_size": str(PAGE_SIZE)}
        if extra_query:
            query_values.update(extra_query)
        request = urllib.request.Request(f"{self.base_url}{path}?{urllib.parse.urlencode(query_values)}", headers=self._headers(), method="GET")
        try:
            with (self._urlopen(request) if deadline is None else self._urlopen(request, deadline=deadline)) as response:
                body = self.read_body(response, 8 * 1024 * 1024, deadline)
        except urllib.error.HTTPError as exc:
            raw_error = self.http_error_detail(exc, deadline)
            if exc.code == 404 and path.startswith(f"{ROTATION_API}/operations/"):
                try:
                    result = unwrap(json.loads(raw_error))
                except json.JSONDecodeError:
                    result = None
                if (isinstance(result, dict) and result.get("status") == "not_received"
                        and result.get("operation_id") == path.rsplit("/", 1)[1]):
                    raise OperationNotRecorded("主站尚无此操作的回执") from None
            reason = None
            if exc.code == 404 and path.startswith("/api/v1/admin/accounts/"):
                try:
                    envelope = json.loads(raw_error)
                    if isinstance(envelope, dict) and envelope.get("reason") == "ACCOUNT_NOT_FOUND":
                        reason = "ACCOUNT_NOT_FOUND"
                except (ValueError, RecursionError):
                    pass
            detail = redact_text(raw_error)
            raise APIError(f"HTTP {exc.code} {path}: {detail}", status=exc.code, reason=reason) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise APIError(f"连接失败 {path}: {reason}") from None
        except (HTTPException, EOFError):
            raise APIError(f"读取失败 {path}：响应未完成") from None
        try:
            return json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise APIError(f"{path} 返回了无效 JSON: {exc}") from None

    def put(self, path: str, payload: dict[str, Any]) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "sub2api-ops-monitor/1.0", **({"x-api-key": self.api_key} if self.api_key else {})},
            method="PUT",
        )
        try:
            with self._urlopen(request) as response:
                body = response.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            detail = redact_text(self.http_error_detail(exc))
            raise APIError(f"HTTP {exc.code} {path}: {detail}", status=exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise APIError(f"写入失败 {path}: {reason}") from None
        except (HTTPException, EOFError):
            raise APIError(f"写入结果未确认 {path}：响应未完成") from None
        try:
            return json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise APIError(f"{path} 返回了无效 JSON: {exc}") from None

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "sub2api-ops-monitor/1.0", **({"x-api-key": self.api_key} if self.api_key else {})},
            method="POST",
        )
        try:
            with self._urlopen(request) as response:
                body = response.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            detail = redact_text(exc.read(500).decode("utf-8", "replace"))
            error = f"HTTP {exc.code} {path}: {detail}"
            if 400 <= exc.code < 500 and exc.code != 408:
                retry = str(exc.headers.get("Retry-After", ""))
                try:
                    delay = float(int(retry)) if retry.isascii() and retry.isdigit() else parsedate_to_datetime(retry).timestamp() - time.time()
                except (ValueError, TypeError, OverflowError):
                    delay = 60
                raise RejectedWrite(error, exc.code, delay) from None
            raise APIError(error) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise APIError(f"请求失败 {path}: {reason}") from None
        try:
            return json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise APIError(f"{path} 返回了无效 JSON: {exc}") from None

    def check_rotation_support(self, probe: bool, action: str = "restore") -> None:
        if not atomic_group_path_ready():
            raise APIError("缺少原子分组接口")
        checked_at = time.monotonic()
        cache_key = self._capability_cache_key()
        cached_value = None
        if self.shared_cache:
            with self._capability_cache_lock:
                cached_value = self._capability_cache.get(cache_key)
        if cached_value:
            self.rotation_caps = cached_value.get("caps")
            self.rotation_caps_checked_at = float(cached_value.get("checked_at", 0))
            self.rotation_caps_error = str(cached_value.get("error") or "")
            self.rotation_caps_retry_at = float(cached_value.get("retry_at", 0))
        if self.rotation_caps_error and checked_at < self.rotation_caps_retry_at:
            raise APIError(self.rotation_caps_error)
        cached = self.rotation_caps is not None and checked_at - self.rotation_caps_checked_at < ROTATION_CAPABILITY_CACHE_SECONDS
        if not cached:
            try:
                self.rotation_caps = unwrap(self.get(f"{ROTATION_API}/capabilities"))
            except APIError as exc:
                self.rotation_caps_error = friendly_error(exc)
                self.rotation_caps_retry_at = checked_at + ROTATION_CAPABILITY_RETRY_SECONDS
                if self.shared_cache:
                    with self._capability_cache_lock:
                        self._capability_cache[cache_key] = {"caps": None, "checked_at": 0, "error": self.rotation_caps_error, "retry_at": self.rotation_caps_retry_at}
                raise
            self.rotation_caps_checked_at = checked_at
            self.rotation_caps_error = ""
            self.rotation_caps_retry_at = 0
            if self.shared_cache:
                with self._capability_cache_lock:
                    self._capability_cache[cache_key] = {"caps": self.rotation_caps, "checked_at": checked_at, "error": "", "retry_at": 0}
        caps = self.rotation_caps
        required = ["lookup"]
        if action != "lookup":
            required.append("conditional_restore")
        if probe and action != "lookup":
            required.append("readonly_probe")
        if (not isinstance(caps, dict) or caps.get("protocol") != ROTATION_PROTOCOL
                or any(caps.get(field) is not True for field in required)):
            raise APIError("主站未确认当前密钥的轮换协议、权限或只读探活能力")

    def change_group(self, account_id: str, command: dict[str, Any]) -> Any:
        if command.get("member") is not True:
            raise APIError("分组写入仅支持恢复旧记录")
        self.check_rotation_support(False, "restore")
        return unwrap(self.post(GROUP_MUTATION_PATH.format(account_id=account_id), command))

    def operation_result(self, operation_id: str) -> Any:
        result = unwrap(self.get(f"{ROTATION_API}/operations/{operation_id}"))
        if isinstance(result, dict) and result.get("operation_id") == operation_id and result.get("status") == "not_received":
            raise OperationNotRecorded("主站尚无此操作的回执")
        return result

    def probe_account(self, operation_id: str, model: str) -> None:
        if not model:
            raise APIError("未选择探活模型")
        path = f"{ROTATION_API}/operations/{operation_id}/probe"
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=json.dumps({"model_id": model}).encode("utf-8"),
            headers={"Accept": "text/event-stream, application/json", "Content-Type": "application/json",
                     "User-Agent": "sub2api-ops-monitor/1.0", **({"x-api-key": self.api_key} if self.api_key else {})},
            method="POST",
        )
        try:
            with self._urlopen(request) as response:
                content_type = response.headers.get("Content-Type", "")
                raw = response.read(8 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            detail = redact_text(exc.read(500).decode("utf-8", "replace"))
            raise APIError(f"HTTP {exc.code} {path}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise APIError(f"探活连接失败 {path}: {friendly_error(getattr(exc, 'reason', exc))}") from None
        if len(raw) > 8 * 1024 * 1024:
            raise APIError("探活响应过大，未确认结果")
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise APIError("探活响应编码无效") from None
        if "text/event-stream" in content_type.lower() or body.lstrip().startswith(("data:", "event:")):
            event_type = ""
            saw_content = False
            for line in body.splitlines():
                if not line:
                    event_type = ""
                    continue
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("type") or event_type).lower()
                if kind == "error" or event.get("success") is False:
                    raise APIError(redact_text(str(event.get("error") or event.get("message") or "探活失败")))
                if kind in {"content", "content_block_delta", "message_delta", "text"}:
                    delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
                    content = event.get("text") or event.get("content") or delta.get("text") or delta.get("content")
                    if isinstance(content, str) and content.strip() not in {"", "(empty response)"}:
                        saw_content = True
                if kind in {"test_complete", "complete", "done", "message_stop"}:
                    if event.get("success") is True or ("success" not in event and saw_content):
                        if not saw_content:
                            raise APIError("探活没有返回有效内容")
                        return
                    raise APIError("探活未确认成功")
            raise APIError("探活响应缺少成功结束事件")
        try:
            result = unwrap(json.loads(body))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise APIError("探活返回了无效 JSON") from None
        if not isinstance(result, dict) or result.get("success") is not True:
            raise APIError(redact_text(str(result.get("error") or result.get("message") or "探活未确认成功"))
                           if isinstance(result, dict) else "探活未确认成功")
        content = result.get("text") or result.get("content")
        if not isinstance(content, str) or content.strip() in {"", "(empty response)"}:
            raise APIError("探活没有返回有效内容")

    def page(self, path: str, start: datetime, end: datetime, number: int) -> tuple[list[dict[str, Any]], dict[str, int]]:
        raw = self.get(path, {"page": str(number), "start_time": utc_iso(start), "end_time": utc_iso(end)})
        if isinstance(raw,dict) and raw.get("code") not in (None,0,200):
            raise APIError("日志接口返回业务错误")
        data = unwrap(raw)
        batch = data if isinstance(data, list) else next((data[k] for k in ("items", "results", "records", "data")
                if k in data), None) if isinstance(data, dict) else None
        if not isinstance(batch, list) or any(not isinstance(item, dict) for item in batch):
            raise APIError("日志分页列表格式无效")
        if isinstance(data, dict):
            for key in ("page", "pages", "page_size", "total"):
                if key in data and (type(data[key]) is not int or data[key] < (1 if key in ("page", "page_size") else 0)):
                    raise APIError("日志分页元数据无效")
        return batch, page_meta(raw)

    def account_index(self, first_page: Any) -> dict[str, dict[str, Any]]:
        """Load the same complete account list for rotation and the dashboard."""
        path = "/api/v1/admin/accounts"
        accounts: dict[str, dict[str, Any]] = {}
        raw = first_page
        for page in range(1, MAX_API_PAGES + 1):
            batch, meta = rows(raw), page_meta(raw)
            for account in batch:
                account_id = pick(account, "id")
                if account_id != "":
                    accounts[str(account_id)] = account
            size = meta.get("page_size") or PAGE_SIZE
            pages = meta.get("pages") or 0
            total = meta.get("total")
            if (pages and page >= pages) or (not pages and (
                (total is not None and page * size >= total)
                or (total is None and len(batch) < size)
            )):
                if total is not None and len(accounts) != total:
                    break
                return accounts
            if not batch or page == MAX_API_PAGES:
                break
            raw = self.get(path, {"page": str(page + 1)})
        raise APIError("账号分页未完整读取，暂停新静置")

    def head(self, path: str) -> list[dict[str, Any]]:
        """Fetch only the newest page of today's records during fast polling."""
        local_now = datetime.now().astimezone()
        start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return self.page(path, start, local_now, 1)[0]

    def since(self, path: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Fetch every page since the preceding successful poll, with overlap for late records."""
        collected: list[dict[str, Any]] = []
        self.window(path, start, end, collected.extend)
        return collected

    def window(self, path: str, start: datetime, end: datetime, on_page: Any) -> None:
        """Fetch every page of a time window. The API caps page_size, so trust the returned metadata."""
        seen = set()
        expected_total = None
        staged = []
        promised = False
        for number in range(1, MAX_API_PAGES + 1):
            batch, meta = self.page(path, start, end, number)
            if meta.get("page", number) != number:
                raise APIError("历史分页页码不一致")
            total = meta.get("total")
            if number == 1:
                expected_total = total
            if total != expected_total:
                raise APIError("历史分页总数发生变化")
            if promised and not batch:
                raise APIError("历史分页提前结束")
            for item in batch:
                key = record_key(item)
                if key in seen:
                    raise APIError("历史分页记录重复")
                seen.add(key)
            staged.extend(batch)
            size = meta.get("page_size") or PAGE_SIZE
            pages = meta.get("pages") or 0
            if pages and pages < number:
                raise APIError("历史分页页数不一致")
            done = (pages and number >= pages) or (not pages and (
                (total is not None and number * size >= total) or (total is None and len(batch) < size)))
            if done:
                if total is not None and len(seen) != total:
                    raise APIError("历史分页记录数量不完整")
                if staged:
                    on_page(staged)
                return
            if not batch:
                raise APIError("历史分页提前结束")
            promised = bool(pages > number or total is not None and number * size < total)
            if number == MAX_API_PAGES:
                on_page(staged)  # The caller marks this window partial; keep every verified row.
                raise HistoryPageLimit(f"{path} 达到后台历史采样页数上限")
        raise APIError(f"{path} 历史分页未读取完整")

    def usage_window(self, start: datetime, end: datetime, on_page: Any, *, ascending: bool = False) -> None:
        """Read paginated usage rows; the API filters by local dates, so trim times locally."""
        path = "/api/v1/admin/usage"
        lower, upper = start.timestamp(), end.timestamp()
        local_start = start.astimezone(timezone.utc)
        local_end = (end - timedelta(microseconds=1)).astimezone(timezone.utc)
        requested_size = 1000
        query = {
            "start_date": local_start.date().isoformat(),
            "end_date": local_end.date().isoformat(), "timezone": "UTC",
            "sort_by": "created_at", "sort_order": "asc" if ascending else "desc", "exact_total": "false",
            "page_size": str(requested_size),
        }
        size = requested_size
        seen = set()
        last = None
        expected_page = False
        for number in range(1, MAX_API_PAGES + 1):
            raw = self.get(path, dict(query, page=str(number)))
            data = unwrap(raw)
            batch = data
            if isinstance(data, dict):
                batch = next((data[key] for key in ("items", "results", "records", "data")
                              if isinstance(data.get(key), list)), None)
            meta = page_meta(raw)
            returned_size = meta.get("page_size", size)
            if ((isinstance(raw, dict) and raw.get("code") not in (None, 0, 200))
                    or not isinstance(batch, list) or meta.get("page", number) != number
                    or not 0 < returned_size <= requested_size or len(batch) > returned_size):
                raise UsagePaginationError("用量分页响应无效")
            if number > 1 and returned_size != size:
                raise UsagePaginationError("用量分页页长变化，窗口未完整同步")
            size = returned_size
            # With exact_total=false the total is a hint that the server saw
            # another page. It may legitimately change as the scan progresses.
            pages = meta.get("pages")
            more = pages > number if pages is not None else meta.get("total", 0) > number * size
            if (more and len(batch) < size) or (expected_page and not batch):
                raise UsagePaginationError("用量分页提前结束，窗口未完整同步")
            selected = []
            for item in batch:
                ts = parse_time(item.get("created_at")) if isinstance(item, dict) else None
                if ts is None:
                    raise UsagePaginationError("用量记录时间无效")
                key = record_key(item)
                out_of_order = last is not None and (ts < last if ascending else ts > last)
                if key in seen or out_of_order:
                    raise UsagePageOrderError("用量分页出现重复或乱序，窗口未完整同步")
                seen.add(key)
                last = ts
                if lower <= ts < upper:
                    selected.append(item)
            if selected:
                on_page(selected)
            if not more and (len(batch) < size or pages == number):
                return
            # The lower bound is inclusive. The upper bound and all its ties are excluded.
            if last is not None and (last >= upper if ascending else last < lower):
                return
            expected_page = more
        raise HistoryPageLimit(f"{path} 达到后台历史采样页数上限")


def pick(item: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if item.get(key) not in (None, ""):
            return item[key]
    return ""


def normalize_error(item: dict[str, Any], source: str) -> dict[str, Any]:
    created = pick(item, "created_at", "occurred_at", "timestamp", "time")
    message = pick(item, "message", "error", "detail", "response_body") or ""
    return {"id": pick(item, "id", "error_id"), "created_at": created, "ts": parse_time(created), "source": source, "attempt_id": pick(item, "attempt_id", "upstream_attempt_id"), "phase": pick(item, "phase"), "type": pick(item, "type", "error_type"), "severity": pick(item, "severity"), "status_code": pick(item, "status_code", "code", "http_status"), "platform": pick(item, "platform"), "model": pick(item, "requested_model", "model"), "upstream_model": pick(item, "upstream_model"), "message": redact_text(message), "account_id": pick(item, "account_id"), "account_name": pick(item, "account_name", "account"), "api_key_name": pick(item, "api_key_name", "api_key_label", "key_name", "api_key_id", "key_id"), "group_id": pick(item, "group_id"), "group_name": pick(item, "group_name", "group"), "request_path": pick(item, "request_path", "path", "endpoint"), "request_id": pick(item, "request_id", "trace_id"), "user_email": pick(item, "user_email", "email"), "resolved": item.get("resolved") is True, "resolved_at": pick(item, "resolved_at")}


def error_dedup_id(error: dict[str, Any]) -> str:
    request_id = str(error.get("request_id") or "")
    if request_id:
        attempt = error.get("attempt_id") or ""
        return json.dumps(["request", request_id, str(error.get("account_id") or ""),
                           str(error.get("group_id") or ""), str(attempt)], separators=(",", ":"))
    error_id = str(error.get("id") or "")
    if error_id:
        return f"{error.get('source', 'error')}:{error_id}"
    fields = ("source", "created_at", "account_id", "group_id", "model", "status_code", "message")
    fingerprint = hashlib.sha256(json.dumps([error.get(key) for key in fields], ensure_ascii=False,
                                           default=str).encode("utf-8")).hexdigest()
    return f"fingerprint:{fingerprint}"


def candidate_available(account: dict[str, Any], model: str | None, current: float, *,
                        breaker_removal: bool = False, strict_limits: bool = False) -> bool:
    """Conservative subset of Sub2API's account scheduling checks."""
    return account.get("schedulable") is True and account_available(
        account, model, current, breaker_removal=breaker_removal, strict_limits=strict_limits)


def account_available(account, model, current, *, breaker_removal=False, strict_limits=False):
    """Status, expiry and cooldown checks independent of the operator's traffic switch."""
    if str(account.get("status") or "").lower() != "active":
        return False
    for field in ("rate_limit_reset_at", "overload_until", "temp_unschedulable_until"):
        value = account.get(field)
        if value or (strict_limits and value not in (None, "")):
            parsed = parse_time(value)
            if parsed is None or parsed > current:
                return False
    raw_expiry = account.get("expires_at", "")
    # Sub2API returns Unix seconds, or explicit null for an account without expiry.
    # Restricted detail responses can expose the deadline but omit the pause policy.
    check_expiry = account.get("auto_pause_on_expired", "expires_at" in account)
    if check_expiry is not False and raw_expiry is not None:
        if type(raw_expiry) is int:
            try:
                expiry = datetime.fromtimestamp(raw_expiry, timezone.utc).timestamp()
            except (OverflowError, OSError, ValueError):
                return False
        else:
            expiry = parse_time(raw_expiry)
        if expiry is None or expiry <= current:
            return False
    if model is None:
        return True
    extra = account.get("extra")
    if extra is not None and not isinstance(extra, dict):
        return False
    credentials = account.get("credentials") or {}
    mapping = credentials.get("model_mapping") if isinstance(credentials, dict) else None
    mapped = mapping.get(model) if isinstance(mapping, dict) else None
    model_keys = {model, mapped} if isinstance(mapped, str) else {model}
    for limits in (account.get("model_rate_limits"), (extra or {}).get("model_rate_limits")):
        if limits is None:
            continue
        if not isinstance(limits, dict):
            return False
        names = limits if strict_limits else model_keys.intersection(limits)
        for name in names:
            value = limits[name]
            until = parse_time(value.get("rate_limit_reset_at") if isinstance(value, dict) else value)
            # Only the confirmed 503 target can leave during a valid model cooldown.
            # Malformed data and all account-wide restrictions still block the write.
            if until is None or (strict_limits and (not isinstance(name, str) or not name.strip())):
                return False
            if name in model_keys and until > current and not breaker_removal:
                return False
    return True


def normalize_log(item: dict[str, Any]) -> dict[str, Any]:
    raw_code = pick(item, "status_code", "code", "http_status")
    try:
        code = int(raw_code) if raw_code not in (None, "") else None
    except (TypeError, ValueError):
        code = raw_code
    success = item.get("success")
    kinds = {str(item.get(field) or "").strip().lower() for field in ("kind", "result", "status")}
    if success is False or kinds & {"error", "failed", "failure", "cancelled", "canceled", "interrupted"}:
        status = "error"
    elif success is True or kinds & {"success", "ok", "completed"}:
        status = "success"
    else:
        status = "recorded"
    explicit = status != "recorded"
    if not explicit and isinstance(code, int):
        if 200 <= code < 400:
            status = "success"
        elif code >= 400:
            status = "error"
    created = pick(item, "created_at", "started_at", "timestamp", "time")
    return {
        "id": pick(item, "id"),
        "error_id": pick(item, "error_id"),
        "created_at": created,
        "ts": parse_time(created),
        "status": status,
        "explicit_outcome": explicit,
        "status_code": code,
        "method": pick(item, "method", "http_method", "request_method"),
        "path": pick(item, "request_path", "path", "endpoint", "url"),
        "model": pick(item, "requested_model", "model"),
        "platform": pick(item, "platform"),
        "channel": usage.display_name(pick(item, "channel_name", "channel"), ""),
        "account_name": pick(item, "account_name", "account", "account_id"),
        "group_name": pick(item, "group_name", "group", "group_id"),
        "account_id": pick(item, "account_id"),
        "group_id": pick(item, "group_id"),
        "attempt_id": pick(item, "attempt_id", "upstream_attempt_id"),
        "request_id": pick(item, "request_id", "trace_id"),
        "user_id": pick(item, "user_id"),
        "duration_ms": pick(item, "duration_ms", "latency_ms", "response_time_ms"),
        "first_token_ms": pick(item, "first_token_ms", "ttft_ms", "first_byte_ms"),
        "completion_tokens": pick(item, "completion_tokens", "output_tokens", "completion_token_count"),
        "visible_output_tokens": pick(item, "visible_output_tokens"),
        "first_text_ms": pick(item, "first_text_ms"),
        "last_text_ms": pick(item, "last_text_ms"),
        "service_tier": pick(item, "service_tier"),
        "reasoning_effort": pick(item, "reasoning_effort"),
        "stream": item.get("stream"),
        "message": redact_text(pick(item, "message", "error", "detail", "error_message") or ""),
    }


def normalize_usage(item: dict[str, Any]) -> dict[str, Any]:
    """Keep only the metrics used by quality and rolling usage reports."""
    created = pick(item, "created_at")
    return {
        "id": pick(item, "id"), "request_id": pick(item, "request_id"),
        "created_at": created, "ts": parse_time(created), "status": "success",
        "account_id": pick(item, "account_id"), "group_id": pick(item, "group_id"),
        "requested_model": pick(item, "requested_model", "model"),
        "model": pick(item, "model"), "stream": item.get("stream"),
        "service_tier": pick(item, "service_tier"),
        "reasoning_effort": pick(item, "reasoning_effort"),
        "first_token_ms": pick(item, "first_token_ms"),
        **{key: item.get(key) for key in (*usage.TOKENS, "total_cost", "actual_cost",
                                          "account_stats_cost", "account_rate_multiplier")},
        "duration_ms": pick(item, "duration_ms"),
    }


def parse_time(value: Any) -> float | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def record_key(item: dict[str, Any]) -> str:
    """Stable identity of a record so incremental polls never duplicate rows."""
    record_id = str(item.get("id") or "")
    if record_id:
        return f"id:{record_id}"
    request_id = str(item.get("request_id") or "")
    if request_id:
        return f"rq:{request_id}"
    if "explicit_outcome" in item:
        if item.get("error_id"):
            return f"error:{item['error_id']}"
        # Request logs without IDs can share timestamps and timings across channels.
        fields = ("created_at", "account_id", "model", "platform", "channel", "status",
                  "status_code", "stream", "duration_ms", "first_token_ms")
        values = [item.get("group_id") or item.get("group_name"), *(item.get(k) for k in fields)]
        return "log:" + json.dumps(values, separators=(",", ":"))
    return "|".join(str(item.get(key) or "") for key in ("created_at", "account_id", "group_id", "model", "duration_ms", "first_token_ms"))


def in_window(item: dict[str, Any], start: float | None, end: float | None) -> bool:
    ts = item.get("ts")
    if ts is None:
        return True
    if start is not None and ts < start:
        return False
    return not (end is not None and ts > end)


class RotationStore:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.schedule_revision = 0
        self.pending_capacity_reads = {}
        self.started_at = time.time()
        self.enabled = False
        self.resume_after_network = False
        self.cooldowns = list(COOLDOWN_SECONDS)
        self.seen_error_ids: dict[str, float] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.probe_enabled = PROBE_ENABLED
        self.probe_model = PROBE_MODEL if PROBE_MODEL in PROBE_MODELS else PROBE_MODELS[0]
        self.strategies = []
        self.recent_failures = {}
        self.capability_error = "静置调度已停用"
        self.restore_error = "等待核验主站恢复能力"
        self.baseline_complete = False
        self.storage_error = ""
        self.last_persisted_at = ""
        self.reload_required = False
        self.file_signature = None
        self.load()

    def start_capacity_read(self, key, read):
        """Bound read-only workers even if an upstream resolver or HTTP header stalls."""
        with self.lock:
            self.pending_capacity_reads = {k: t for k, t in self.pending_capacity_reads.items() if t.is_alive()}
            if key in self.pending_capacity_reads:
                raise APIError("该账号上次容量读取尚未结束")
            if len(self.pending_capacity_reads) >= STOCK_MAX_PENDING_READS:
                raise CapacityDeferred("容量核对读取均在等待上游")
            result = Future()

            def lookup():
                try:
                    result.set_result(read())
                except Exception as exc:
                    result.set_exception(exc)

            worker = threading.Thread(target=lookup, daemon=True, name="stock-capacity-read")
            worker.start()
            self.pending_capacity_reads[key] = worker
            return result

    def load(self) -> None:
        try:
            with AUTO_ROTATION_STATE_FILE.open(encoding="utf-8") as source:
                raw = json.load(source)
                signature = self.signature(os.fstat(source.fileno()))
            self.validate_state(raw)
        except FileNotFoundError:
            if self.reload_required:
                self.storage_error = "轮换状态文件缺失，请恢复有效备份"
            return
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            self.reload_required = True
            self.storage_error = "轮换状态文件无法读取或格式无效，请检查权限并恢复有效文件"
            return
        seen = raw.get("seen_error_ids", {})
        self.seen_error_ids = seen if isinstance(seen, dict) else dict.fromkeys(map(str, seen), time.time())
        self.baseline_complete = raw.get("baseline_complete", bool(self.seen_error_ids))
        self.cooldowns = raw.get("cooldowns", list(COOLDOWN_SECONDS))
        self.started_at = raw.get("enabled_since", self.started_at)
        self.file_signature = signature
        self.recent_failures = raw.get("recent_failures", {})
        if STOCK_ROTATION:
            # Older stock states recorded triggered failures per model.
            grouped = {}
            for key, failures in self.recent_failures.items():
                try:
                    scope = json.loads(key)
                except ValueError:
                    continue
                if isinstance(scope, list) and len(scope) == 3:
                    members = grouped.setdefault(json.dumps([str(scope[0]).lower(), scope[1], ""]), {})
                    for member, stamp in failures.items():
                        members[member] = max(stamp, members.get(member, 0))
            self.recent_failures = grouped
        self.entries = raw["entries"]
        removed = {(str(e.get("account_id")), str(e.get("group_id")), e.get("restore_at"))
                   for e in raw.get("events", []) if e.get("action") == "removed"
                   and isinstance(e.get("restore_at"), (int, float))}
        for entry in self.entries.values():
            for field in ("last_error", "review_reason", "last_restore_error"):
                if field in entry:
                    entry[field] = redact_text(entry[field])
            if STOCK_ROTATION and entry["status"] != "ready" and entry.get("remove_command"):
                entry.setdefault("review_reason", "原子接口操作需要原协议核对，请人工确认")
            elif entry["status"] != "ready" and not entry.get("remove_command"):
                key = (str(entry["account_id"]), str(entry["group_id"]), entry["restore_at"])
                if STOCK_ROTATION and entry["status"] == "quarantined" and (
                    entry.get("stock_removed") is True or key in removed
                ):
                    # Keep prior uncertainty. An old successful remove event can adopt an
                    # in-flight entry from the single stopped writer's state file.
                    entry["stock_removed"] = True
                    if entry.get("restore_pending_groups") is not None:
                        entry.setdefault("review_reason", "存在未确认的旧恢复写入，请人工核对")
                else:
                    entry["review_reason"] = "缺少可核对的移出记录，请人工核对"
        self.events = sanitize(raw.get("events", [])[-EVENTS_LIMIT:])
        self.probe_enabled = raw.get("probe_enabled", PROBE_ENABLED)
        if raw.get("probe_model") in PROBE_MODELS:
            self.probe_model = raw["probe_model"]
        self.strategies = raw.get("strategies", [])  # Retain historical configuration for handoff.
        self.reload_required = False
        self.storage_error = ""

    @staticmethod
    def validate_state(raw: Any) -> None:
        def require(condition: bool) -> None:
            if not condition:
                raise ValueError("轮换状态格式无效")

        def tiers(values: Any) -> bool:
            return isinstance(values, list) and bool(values) and all(
                type(value) is int and value > 0 for value in values)

        require(isinstance(raw, dict) and isinstance(raw.get("entries"), dict))
        for field in ("enabled", "resume_after_network", "probe_enabled", "baseline_complete"):
            require(field not in raw or isinstance(raw[field], bool))
        require("enabled_since" not in raw or type(raw["enabled_since"]) in (int, float) and math.isfinite(raw["enabled_since"]))
        seen = raw.get("seen_error_ids", {})
        require(isinstance(seen, list) or isinstance(seen, dict) and all(type(v) in (float, int) and math.isfinite(v) for v in seen.values()))
        for field in ("events", "strategies"):
            require(field not in raw or isinstance(raw[field], list))
        require(isinstance(raw.get("recent_failures", {}), dict))
        for scope, failures in raw.get("recent_failures", {}).items():
            require(isinstance(scope, str) and isinstance(failures, dict))
            require(all(type(ts) in (int, float) and math.isfinite(ts) for ts in failures.values()))
        require(all(isinstance(event, dict) for event in raw.get("events", [])))
        require("cooldowns" not in raw or tiers(raw["cooldowns"]))
        for strategy in raw.get("strategies", []):
            require(isinstance(strategy, dict) and tiers(strategy["cooldowns"]))
            for field in ("platforms", "group_ids", "status_codes", "keywords"):
                require(isinstance(strategy.get(field, []), list))
        for key, entry in raw["entries"].items():
            require(isinstance(entry, dict) and key == f"{entry['account_id']}:{entry['group_id']}")
            require(int(entry["account_id"]) > 0 and int(entry["group_id"]) > 0)
            require(entry["status"] in ("ready", "quarantine_pending", "quarantined"))
            require(isinstance(entry.get("errors"), list))
            require(all(isinstance(e, dict) and math.isfinite(float(e["at"])) for e in entry["errors"]))
            if entry["status"] != "ready":
                require(math.isfinite(float(entry["restore_at"])))
            if "cooldown_levels" in entry:
                require(int(entry["cooldown_levels"]) > 0)
            for field in ("restored_at", "restore_retry_at", "remove_retry_at", "pending_since", "last_restore_failure_at"):
                require(field not in entry or math.isfinite(float(entry[field])))
            require("stock_removed" not in entry or isinstance(entry["stock_removed"], bool))
            for field in ("pending_groups", "restore_pending_groups", "stock_remaining_groups"):
                require(field not in entry or isinstance(entry[field], list) and all(
                    type(group) is int and group > 0 for group in entry[field]))
            for field, member in (("remove_command", False), ("restore_command", True)):
                if field not in entry:
                    continue
                command = entry[field]
                require(isinstance(command, dict) and command.get("member") is member and
                        command.get("group_id") == entry["group_id"] and isinstance(command.get("operation_id"), str)
                        and len(command["operation_id"]) == 32 and all(c in "0123456789abcdef" for c in command["operation_id"]))
                if member:
                    require(command.get("restore_of") == entry["remove_command"]["operation_id"] and
                            command.get("expected_membership_version") == entry.get("membership_version"))
                else:
                    require(math.isfinite(float(command["expires_at"])))
            if "retry_at" in entry:
                require(math.isfinite(float(entry["retry_at"])))
            if entry["status"] == "quarantine_pending":
                require(bool(entry["errors"]) and ("pending_groups" in entry or "remove_command" in entry) and isinstance(entry.get("decision"), dict))
                require(all(field in entry["decision"] for field in ("strategy_id", "strategy_name",
                            "cooldown_level", "cooldown_levels", "account_name", "group_name")))

    @staticmethod
    def signature(info: os.stat_result) -> tuple[int, int, int, int]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def verify_file(self) -> None:
        try:
            signature = self.signature(AUTO_ROTATION_STATE_FILE.stat())
        except FileNotFoundError:
            signature = None
        except OSError as exc:
            self.storage_error = "无法检查轮换状态文件，请检查数据目录权限"
            raise RotationStorageError(self.storage_error) from exc
        if signature != self.file_signature:
            self.reload_required = True
            self.storage_error = "检测到轮换状态文件被外部修改，请核对文件或恢复有效备份"
            raise RotationStorageError(self.storage_error)

    def ensure_storage(self) -> None:
        # Called under the rotation lock before every operation that can change membership.
        if self.reload_required:
            self.load()
            if self.reload_required:
                raise RotationStorageError(self.storage_error)
        self.verify_file()
        if self.storage_error:
            # Keep verified in-memory outcomes across a failed checkpoint.
            self.save()

    def save(self) -> None:
        if self.reload_required:
            raise RotationStorageError(self.storage_error)
        self.verify_file()
        self.events = self.events[-EVENTS_LIMIT:]
        state = {"recent_failures": self.recent_failures, "enabled_since": self.started_at, "enabled": self.enabled, "resume_after_network": self.resume_after_network,
                 "cooldowns": self.cooldowns, "baseline_complete": self.baseline_complete,
                 "seen_error_ids": self.seen_error_ids, "entries": self.entries,
                 "events": self.events, "probe_enabled": self.probe_enabled,
                 "probe_model": self.probe_model, "strategies": self.strategies}
        path = AUTO_ROTATION_STATE_FILE
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
                temporary = Path(out.name)
                json.dump(state, out, ensure_ascii=False, indent=2)
                out.write("\n")
                out.flush()
                os.fsync(out.fileno())
                signature = self.signature(os.fstat(out.fileno()))
            self.verify_file()
            temporary.replace(path)
            self.file_signature = signature
            try:
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                # A rename occurred, so callers must not continue with a rolled-back memory copy.
                self.reload_required = True
                raise
        except OSError as exc:
            self.storage_error = "轮换状态保存失败，请检查数据目录的权限和剩余空间"
            raise RotationStorageError(self.storage_error) from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.storage_error = ""
        self.last_persisted_at = now()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            active = [dict(value, key=key, stock_operation_id=self.review_id(value) if STOCK_ROTATION
                           and value.get("stock_removed") and not value.get("review_reason") else "")
                      for key, value in self.entries.items() if value.get("status") == "quarantined"]
            active.sort(key=lambda item: float(item.get("restore_at") or 0))
            pending = [dict(entry, key=key, review_id=self.review_id(entry)) for key, entry in self.entries.items()
                       if entry.get("review_reason") or entry.get("restore_command") or entry["status"] == "quarantine_pending"]
            return {"mode": "stock" if STOCK_ROTATION else "receipts",
                    "restore_error": self.restore_error, "capability_error": self.capability_error, "pending": pending, "storage_error": self.storage_error, "enabled": self.enabled, "network_paused": self.resume_after_network, "cooldowns": self.cooldowns, "active": active, "events": list(reversed(self.events[-EVENTS_LIMIT:])), "probe_enabled": self.probe_enabled, "probe_model": self.probe_model, "strategies": self.strategies, "atomic_group_path_configured": atomic_group_path_ready()}

    def check_support(self, client: Client, action: str = "restore") -> None:
        try:
            if STOCK_ROTATION:
                if self.probe_enabled:
                    raise APIError("兼容模式需要关闭探活，旧测试接口会改变账号状态")
            else:
                if not atomic_group_path_ready():
                    raise APIError("缺少原子分组接口")
                client.check_rotation_support(self.probe_enabled, action)
        except APIError as exc:
            if action == "restore":
                self.restore_error = friendly_error(exc)
            raise
        if action == "restore":
            self.restore_error = ""

    def probe_before_restore(self, client: Client, entry: dict[str, Any], current: float) -> None:
        if not self.probe_enabled:
            return
        probe_model = entry.get("model") or self.probe_model
        event = {"at": now(), "account_id": entry["account_id"], "group_id": entry["group_id"], "probe_model": probe_model}
        try:
            client.probe_account(entry["remove_command"]["operation_id"], probe_model)
        except APIError as exc:
            reason = f"探活失败（{probe_model}）：{friendly_error(exc)}"
            self.events.append(dict(event, action="probe_failed", reason=reason))
            entry.update(restore_retry_at=current + 600, last_restore_failure_at=current, last_restore_error=reason)
            self.save()
            raise APIError(reason) from exc
        self.events.append(dict(event, action="probe_succeeded", reason=f"探活成功（{probe_model}）"))

    def key(self, account_id: Any, group_id: Any) -> str:
        return f"{account_id}:{group_id}"

    def prune(self, entry: dict[str, Any], current: float) -> None:
        entry["errors"] = [item for item in entry.get("errors", []) if current - float(item.get("at", 0)) < QUIET_RESET_SECONDS]

    def observe_overloads(self, errors: list[dict[str, Any]], current: float) -> None:
        """Exclude recently overloaded peers from capacity checks without changing membership."""
        cutoff = current - ERROR_LOOKBACK_SECONDS
        with self.lock:
            self.ensure_storage()
            recent = {}
            for scope, members in self.recent_failures.items():
                fresh = {key: ts for key, ts in members.items() if cutoff <= ts <= current + 1}
                if fresh:
                    recent[scope] = fresh
            for event in errors:
                stamp = parse_time(event.get("created_at"))
                group, account = event.get("group_id"), event.get("account_id")
                if (str(event.get("platform")).lower() != "openai" or not group or not account
                        or stamp is None or not cutoff <= stamp <= current + 1 or not is_pilot_overload(event)):
                    continue
                members = recent.setdefault(json.dumps(["openai", str(group), ""]), {})
                members[str(account)] = max(stamp, members.get(str(account), 0))
            if recent != self.recent_failures:
                self.recent_failures = recent
                self.save()

    def recover(self, client: Client, accounts: dict[str, dict[str, Any]], current: float) -> None:
        self.ensure_storage()
        if STOCK_ROTATION:
            try:
                self.check_support(client, "restore")
            except APIError:
                return
            self.restore_due(client, accounts, current)
            return
        available = set()
        for action in ("lookup", "restore"):
            try:
                self.check_support(client, action)
                available.add(action)
            except APIError:
                continue
        if "lookup" in available:
            self.reconcile_pending(client, accounts, current, can_restore="restore" in available)
        if "restore" in available:
            self.restore_due(client, accounts, current)

    def enrich(self, account_names: dict[str, Any], group_names: dict[str, Any]) -> None:
        with self.lock:
            for entry in self.entries.values():
                entry["account_name"] = account_names.get(str(entry.get("account_id")), entry.get("account_name", ""))
                entry["group_name"] = group_names.get(str(entry.get("group_id")), entry.get("group_name", ""))
            for event in self.events:
                event["account_name"] = account_names.get(str(event.get("account_id")), event.get("account_name", ""))
                event["group_name"] = group_names.get(str(event.get("group_id")), event.get("group_name", ""))

    def save_pending(self, entry: dict[str, Any], **changes: Any) -> None:
        # Reconciliation may only claim a write for which an intent was successfully persisted.
        previous = entry.copy()
        entry.update(changes)
        try:
            self.save()
        except RotationStorageError:
            entry.clear()
            entry.update(previous)
            raise

    def restore_stock_membership(self, client: Client, accounts: dict[str, dict[str, Any]], entry: dict[str, Any],
                     current: float, *, before: dict[str, Any],
                     manual: bool = False, actor: str = "自动轮换") -> None:
        account_id, group_id = str(entry["account_id"]), entry["group_id"]
        groups = group_ids_for(before)
        expected = groups.copy()
        if group_id not in expected:
            expected.append(group_id)
        event = {"account_id": account_id, "group_id": group_id, "actor": actor}
        try:
            observed = read_account(client, account_id)
            if set(group_ids_for(observed)) != set(groups):
                raise APIError("写入前分组已变化")
            if groups != expected:
                client.put(f"/api/v1/admin/accounts/{account_id}", {"group_ids": expected})
                observed = read_account(client, account_id)
                if set(group_ids_for(observed)) != set(expected):
                    raise APIError("写入后分组与预期不一致")
        except APIError as exc:
            # Without an operation receipt, never retry a possibly applied write.
            entry["review_reason"] = friendly_error(exc)
            self.events.append(dict(event, at=now(), action="verification_failed", reason=entry["review_reason"]))
            self.save()
            raise
        accounts[account_id] = observed
        if groups != expected:
            # A verified membership change made by this instance also changes
            # the expected group list of its other active rests for this account.
            for sibling in self.entries.values():
                previous = sibling.get("stock_remaining_groups")
                if (sibling is not entry and str(sibling["account_id"]) == account_id
                        and sibling.get("stock_removed") and previous is not None
                        and set(previous) == set(groups)):
                    sibling["stock_remaining_groups"] = expected.copy()
        entry.pop("stock_removed", None)
        entry.pop("stock_remaining_groups", None)
        event.update(error_count=len(entry["errors"]), duration_seconds=entry.get("cooldown_seconds"))
        self.finish_restore(entry, event, current, manual)
        self.save()

    def process_command(self, client: Client, accounts: dict[str, dict[str, Any]], entry: dict[str, Any],
                        command: dict[str, Any], current: float, *, submit: bool) -> None:
        account_id = str(entry["account_id"])
        operation_id = command["operation_id"]
        member = command["member"]
        if submit and member is not True:
            raise APIError("旧静置操作仅支持回查")
        event = {"account_id": account_id, "group_id": entry["group_id"], "operation_id": operation_id,
                 "actor": entry.get("restore_actor", "自动轮换") if member else "自动轮换"}
        try:
            if submit:
                try:
                    receipt = client.change_group(account_id, command)
                except RejectedWrite:
                    raise
                except APIError:
                    receipt = client.operation_result(operation_id)
            else:
                receipt = client.operation_result(operation_id)
            if (not isinstance(receipt, dict) or receipt.get("operation_id") != operation_id
                    or str(receipt.get("account_id")) != account_id or receipt.get("member") is not member
                    or receipt.get("group_id") != entry["group_id"]):
                raise APIError("主站未返回与目标匹配的操作凭据")
            if receipt.get("status") == "rejected":
                http_status = receipt.get("http_status")
                if type(http_status) is not int or not 400 <= http_status < 500 or http_status == 408:
                    raise APIError("拒绝凭据缺少明确的结果码")
                raise RejectedWrite("主站已确认拒绝本次变更", http_status, recorded=True)
            if receipt.get("status") == "applied" and receipt.get("changed") is False:
                raise RejectedWrite("主站确认本操作未改变目标成员关系", 409)
            version = receipt.get("membership_version")
            if (receipt.get("status") != "applied" or receipt.get("changed") is not True
                    or not isinstance(version, str) or not version.strip()):
                raise APIError("主站尚未确认本操作已改变成员关系")
        except RejectedWrite as exc:
            reason = friendly_error(exc)
            if member:
                entry.update(last_restore_failure_at=current, last_restore_error=reason)
            if exc.status == 429 and member and not exc.recorded:
                entry["retry_at"] = current + max(1, exc.retry_after or 60)
            elif member or exc.status in (401, 403, 404):
                entry["review_reason"] = reason
                entry["rejection_status"] = exc.status
            else:
                entry.pop("remove_command", None)
                entry.pop("decision", None)
                entry["status"] = "ready"
                entry["errors"].pop()
                if exc.status == 429:
                    entry["remove_retry_at"] = current + max(1, exc.retry_after or 60)
            self.events.append(dict(event, at=now(), action="verification_failed", reason=reason))
            self.save()
            raise
        except OperationNotRecorded as exc:
            if member and submit:
                entry.update(last_restore_failure_at=current, last_restore_error=friendly_error(exc))
                self.events.append(dict(event, at=now(), action="verification_failed", reason="等待恢复回执"))
            raise
        except APIError as exc:
            if member:
                entry.update(last_restore_failure_at=current, last_restore_error=friendly_error(exc))
            self.events.append(dict(event, at=now(), action="verification_failed", reason=f"操作结果待核对：{friendly_error(exc)}"))
            raise APIError("操作结果待核对") from exc

        entry.pop("retry_at", None)
        entry.pop("pending_since", None)
        try:
            accounts[account_id] = read_account(client, account_id)
        except APIError:
            # No detail permission after removal: update only the known target.
            if account_id in accounts:
                account = accounts[account_id]
                groups = set(group_ids_for(account))
                if member:
                    groups.add(entry["group_id"])
                else:
                    groups.discard(entry["group_id"])
                accounts[account_id] = dict(account, group_ids=sorted(groups))
        if member:
            manual = entry.pop("restore_manual", False)
            entry.pop("restore_command", None)
            entry.pop("remove_command", None)
            entry.pop("membership_version", None)
            event.update(error_count=len(entry["errors"]), duration_seconds=entry.get("cooldown_seconds"))
            self.finish_restore(entry, event, current, manual)
        else:
            decision = entry.pop("decision")
            entry.update(status="quarantined", membership_version=version, **{
                key: decision[key] for key in ("strategy_id", "strategy_name", "cooldown_level",
                                               "cooldown_levels", "account_name", "group_name")})
            self.events.append(dict(decision, at=now(), action="removed", actor="自动轮换", operation_id=operation_id,
                                    reason=entry["last_error"], restore_at=entry["restore_at"]))
        self.save()

    def reconcile_pending(self, client: Client, accounts: dict[str, dict[str, Any]], current: float | None = None, *, can_restore: bool = True) -> None:
        if current is None:
            current = time.time()
        for entry in self.entries.values():
            command = entry.get("restore_command")
            if entry["status"] == "quarantine_pending":
                command = entry.get("remove_command")
            if not command or entry.get("review_reason"):
                continue
            retry_at = entry.get("retry_at") if command["member"] else None
            if retry_at is not None and float(retry_at) > current:
                continue
            try:
                try:
                    self.process_command(client, accounts, entry, command, current, submit=False)
                    continue
                except OperationNotRecorded:
                    # Only the original version-bound restoration may be resubmitted.
                    if not command["member"] or (retry_at is None and current < float(entry.get("restore_retry_at", 0))):
                        continue
                if not can_restore:
                    continue
                entry.pop("retry_at", None)
                self.probe_before_restore(client, entry, current)
                self.save_pending(entry, restore_retry_at=current + 60)
                self.process_command(client, accounts, entry, command, current, submit=True)
            except APIError:
                continue

    def restore_due(self, client: Client, accounts: dict[str, dict[str, Any]], current: float) -> None:
        for key, entry in list(self.entries.items()):
            if entry.get("status") == "ready":
                previous_count = len(entry.get("errors", []))
                self.prune(entry, current)
                if previous_count and not entry.get("errors"):
                    self.events.append({"at": now(), "action": "counter_cleared", "account_id": entry.get("account_id"), "group_id": entry.get("group_id"), "account_name": entry.get("account_name", ""), "group_name": entry.get("group_name", ""), "reason": "24 小时内没有新错误，错误计数已清零"})
                continue
            if entry.get("review_reason") or entry.get("restore_command"):
                continue
            if entry.get("status") != "quarantined" or max(float(entry.get("restore_at", 0)),
                                                             float(entry.get("restore_retry_at", 0))) > current:
                continue
            if not STOCK_ROTATION and not atomic_group_path_ready():
                entry["restore_retry_at"] = current + 300
                self.events.append({"at": now(), "action": "verification_failed", "account_id": entry["account_id"],
                                    "group_id": entry["group_id"], "reason": "未配置原子分组接口，无法自动恢复"})
                continue
            try:
                self.restore_group(client, accounts, entry, current, manual=False)
            except APIError as exc:
                # The failed account remains quarantined; later accounts still recover.
                if entry.get("last_restore_failure_at") != current:
                    entry.update(last_restore_failure_at=current, last_restore_error=friendly_error(exc))
                entry["restore_retry_at"] = max(current + 300, float(entry.get("restore_retry_at", 0)))
                continue

    def restore_group(self, client: Client, accounts: dict[str, dict[str, Any]], entry: dict[str, Any],
                      current: float, manual: bool, actor: str = "自动轮换") -> None:
        if STOCK_ROTATION:
            if (entry.get("review_reason") or not entry.get("stock_removed")
                    or entry.get("remove_command") or entry.get("restore_pending_groups") is not None):
                raise APIError("恢复归属无法核对，请人工确认")
            self.check_support(client, "restore")
            account = read_account(client, str(entry["account_id"]))
            # Persist an intent only when there is a write to make. A restart
            # between the PUT and its readback must never resubmit that intent.
            groups = set(group_ids_for(account))
            if entry["group_id"] not in groups:
                remaining_groups = entry.get("stock_remaining_groups")
                if remaining_groups is not None and groups != set(remaining_groups):
                    entry["review_reason"] = "静置后其他分组发生变化，请人工核对"
                    self.save()
                    raise APIError(entry["review_reason"])
                self.save_pending(entry, restore_pending_groups=sorted(groups | {entry["group_id"]}))
            self.restore_stock_membership(client, accounts, entry, current, before=account,
                                          manual=manual, actor=actor)
            return
        original = entry.get("remove_command")
        version = entry.get("membership_version")
        if entry.get("review_reason") or not original or not version:
            raise APIError("缺少可核对的移出凭据，需人工核对")
        if entry.get("restore_command"):
            raise APIError("恢复操作已提交，等待核对原操作结果")
        self.check_support(client, "restore")
        self.probe_before_restore(client, entry, current)
        command = {"operation_id": secrets.token_hex(16), "group_id": entry["group_id"], "member": True,
                   "restore_of": original["operation_id"], "expected_membership_version": version}
        self.save_pending(entry, restore_command=command, restore_manual=manual, restore_actor=actor, pending_since=current)
        self.process_command(client, accounts, entry, command, current, submit=True)

    def finish_restore(self, entry: dict[str, Any], event: dict[str, Any], current: float,
                       manual: bool) -> None:
        entry.pop("restore_pending_groups", None)
        entry.pop("restore_pending_manual", None)
        entry.pop("restore_retry_at", None)
        entry.pop("last_restore_error", None)
        entry.pop("last_restore_failure_at", None)
        cleared = manual or event["error_count"] >= int(entry.get("cooldown_levels") or len(self.cooldowns))
        if cleared:
            entry["errors"] = []
        entry.update(status="ready", restored_at=current)
        reason = "手动提前入组" if manual else "到期恢复"
        detail = f"{reason}，主站已确认" + ("，错误计数已清零" if cleared else "")
        action = "manual_restored" if manual else "restored"
        self.events.append(dict(event, at=now(), action=action,
                                recovered_at=now(), reason=detail))

    @staticmethod
    def review_id(entry: dict[str, Any]) -> str:
        command = entry.get("restore_command") or entry.get("remove_command") or {}
        identity = [entry["account_id"], entry["group_id"], command.get("operation_id"),
                    entry.get("restore_at"), entry.get("review_reason")]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def acknowledge_review(self, key: str, note: str, actor: str, expected: str) -> None:
        if not note.strip() or len(note) > 500:
            raise ValueError("请填写已核对的实际分组及处理结果（最多 500 字）")
        with self.lock:
            self.ensure_storage()
            entry = self.entries.get(key)
            if not entry or not entry.get("review_reason"):
                raise ValueError("只可结案旧记录或已明确拒绝的操作")
            if expected != self.review_id(entry):
                raise ValueError("核对记录已变化，请刷新后重新确认")
            previous_events = self.events
            self.events = [*self.events, {"at": now(), "action": "review_closed", "actor": actor,
                           "account_id": entry["account_id"], "group_id": entry["group_id"],
                           "reason": redact_text(note), "before": entry["review_reason"], "after": "已人工核对",
                           "operation_id": (entry.get("restore_command") or entry.get("remove_command") or {}).get("operation_id")}]
            del self.entries[key]
            try:
                self.save()
            except RotationStorageError:
                self.entries[key] = entry
                self.events = previous_events
                raise

    def restore_one(self, client: Client, accounts: dict[str, dict[str, Any]], key: str, current: float,
                    expected_operation_id: str, actor: str = "本机操作") -> bool:
        with self.lock:
            self.ensure_storage()
            entry = self.entries.get(key)
            if not entry or entry.get("status") != "quarantined":
                return False
            if STOCK_ROTATION:
                if expected_operation_id != self.review_id(entry):
                    raise RotationConflict("静置记录已变化，请刷新后核对本轮静置")
                self.restore_group(client, accounts, entry, current, manual=True, actor=actor)
                return True
            original = entry.get("remove_command")
            if not original:
                raise APIError("缺少可核对的移出凭据，需人工核对")
            if expected_operation_id != original["operation_id"]:
                raise RotationConflict("静置记录已变化，请刷新后核对本轮静置")
            if not atomic_group_path_ready():
                raise APIError("未配置原子分组接口，无法提前入组")
            self.restore_group(client, accounts, entry, current, manual=True, actor=actor)
            self.save()
            return True


def read_account(client: Client, account_id: str, *, deadline: float | None = None) -> dict[str, Any]:
    path = f"/api/v1/admin/accounts/{account_id}"
    account = unwrap(client.get(path) if deadline is None else client.get(path, deadline=deadline))
    if not isinstance(account, dict) or str(account.get("id")) != account_id:
        raise APIError("账号详情返回的 ID 不一致")
    groups = account.get("group_ids")
    if groups is None:
        groups = account.get("groups")
    # Sub2API omits all membership fields for accounts with zero groups.
    if not {"group_ids", "groups", "account_groups"} & account.keys() and account.get("platform") and account.get("type"):
        return account
    if not isinstance(groups, list) or len(group_ids_for(account)) != len(groups):
        raise APIError("账号详情缺少完整分组数据")
    return account


def group_ids_for(account: dict[str, Any]) -> list[int]:
    raw = account.get("group_ids")
    if raw is None:
        raw = account.get("groups")
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw:
        value = item.get("id") if isinstance(item, dict) else item
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            result.append(parsed)
    return result


def explicit_models(account):
    credentials = account.get("credentials")
    mapping = credentials.get("model_mapping") if isinstance(credentials, dict) else None
    if not isinstance(mapping, dict) or any(
        not isinstance(name, str) or not name.strip() or "*" in name
        for pair in mapping.items() for name in pair
    ):
        return set()
    return set(mapping)


def eligible_model_backup(account, model, current):
    return model in explicit_models(account) and candidate_available(account, model, current)


def automatic_action_models(full, scoped, current, breaker_removal):
    models = explicit_models(full)
    if not models:
        return None
    mapping = full["credentials"]["model_mapping"]
    credentials = scoped.get("credentials")
    if isinstance(credentials, dict) and "model_mapping" in credentials and credentials["model_mapping"] != mapping:
        return None
    # Restricted reads may omit mappings; use the verified full mapping to check aliases.
    restricted = {field: full[field] for field in ("status", "expires_at", "auto_pause_on_expired") if field in full}
    restricted.update(scoped, credentials={"model_mapping": mapping})
    if all(candidate_available(row, model, current, breaker_removal=breaker_removal, strict_limits=True)
           for row in (full, restricted) for model in models):
        return mapping
    return None


def update_memberships(memberships: dict[str, list[str]], account_id: str, account: dict[str, Any]) -> None:
    for ids in memberships.values():
        if account_id in ids:
            ids.remove(account_id)
    for group_id in group_ids_for(account):
        ids = memberships.setdefault(str(group_id), [])
        if account_id not in ids:
            ids.append(account_id)


class Store:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.poll_lock = threading.Lock()
        self.quality_sampler = quality_sampler.Sampler()
        self.quality_lock = threading.Lock()
        self.model_slots = threading.BoundedSemaphore(2)
        self.rotation = RotationStore()
        self.account_names: dict[str, Any] = {}
        self.group_names: dict[str, Any] = {}
        self.history_thread: threading.Thread | None = None
        self.history_done = False
        self.history_attempt = 0.0
        self.usage_history_thread: threading.Thread | None = None
        self.usage_history_done = False
        self.usage_history_before = None
        self.source_cursors: dict[str, float] = {}
        self.rotation_readiness = {"required": False, "error": "等待首次核验", "pending_count": 0,
                                   "overdue_count": 0, "oldest_overdue_seconds": 0, "last_restore_error": ""}
        self.last_poll_completed = None
        self.revision = 0
        self.value: dict[str, Any] = {
            "ready": False, "connected": False, "updated_at": "", "last_success_at": "", "last_error": "",
            "upstream_errors": [], "request_errors": [], "request_logs": [], "usage_logs": [],
            "account_stats": {"production": 0, "total": 0, "quarantined": 0},
            "group_stats": {"account_ids_by_group": None},
            "summary": {"upstream": 0, "request": 0, "logs": 0},
            "history": {"loading": False, "label": "", "state": "waiting"},
            "usage_history": {"loading": False, "label": "", "state": "waiting"},
            "sources": {name: {"state": "waiting"} for name in ("accounts", "groups", *ENDPOINTS, "usage")},
            "poll_interval_seconds": POLL_SECONDS, "retention_hours": DATA_RETENTION_HOURS,
        }

    # ---------- serving ----------
    def _tag(self, start: float | None, end: float | None) -> str:
        return f'W"{self.revision}|{start}|{end}"'

    def snapshot(self, start: float | None, end: float | None, *, include_logs: bool = True) -> tuple[str, dict[str, Any]]:
        """Rows of the requested time range only; the browser gets the newest MAX_WINDOW_ROWS per list."""
        with self.lock:
            out = {key: self.value[key] for key in META_FIELDS}
            for field in LIST_FIELDS.values():
                if field == "request_logs" and not include_logs:
                    continue
                items = self.value[field]
                selected = [item for item in items if in_window(item, start, end)]
                out[field] = selected[:MAX_WINDOW_ROWS]
                out[f"{field}_total"] = len(selected)
                out[f"{field}_truncated"] = len(selected) > MAX_WINDOW_ROWS
            tag = self._tag(start, end)
        out["window"] = {"start": start, "end": end, "retained_after": time.time() - DATA_RETENTION_HOURS * 3600}
        out["rotation"] = self.rotation.snapshot()
        out["tuning"] = {"enabled": TUNING_ENABLED, "policy": TUNING_POLICY,
                         **(tuning_context.get().status if TUNING_ENABLED else {})}
        return tag, sanitize(out)

    def model_snapshot(self, start, end):
        """Use immutable poll results. A large report must not hold up log ingestion or tuning."""
        stamp = time.time()
        if start is None or end is None or not 0 <= start < end <= stamp + 120:
            return {"error": "请选择有效的统计时间范围"}
        cutoff = stamp - DATA_RETENTION_HOURS * 3600
        if end <= cutoff:
            return {"error": "所选时间早于已保留的请求日志"}
        max_age = max(3 * POLL_SECONDS, 180)
        scoped = limited_admin_key(API_KEY)
        with self.lock:
            sources = self.value["sources"]
            checked = {name: sources[name] for name in (("logs", "accounts") if scoped else ("logs",))}
            for name, source in checked.items():
                if name == "logs" and source["state"] == "unavailable":
                    return {"error": "主站未提供完整请求日志，无法计算成功率"}
                updated = parse_time(source.get("updated_at")) or 0
                if source["state"] != "ok" or not 0 <= stamp - updated <= max_age:
                    label = "请求日志" if name == "logs" else "账号目录"
                    return {"error": label + "未同步或已过期，已隐藏旧统计"}
            accounts = None
            if scoped:
                with self.quality_sampler.lock:
                    accounts = self.quality_sampler.accounts
                if not accounts and self.account_names:
                    return {"error": "账号目录不完整，已隐藏旧统计"}
            logs = self.value["request_logs"]
            groups = self.group_names if sources["groups"]["state"] == "ok" else {}
            history = self.value["history"]["state"]
        if not self.model_slots.acquire(blocking=False):
            return {"error": "模型统计繁忙，请稍后刷新"}
        try:
            result = quality.model_stats(logs, max(start, cutoff), end, accounts, groups)
            result = sanitize(dict(result, history=history, retained_after=cutoff if start < cutoff else None))
        finally:
            self.model_slots.release()
        with self.lock:
            if any(self.value["sources"][name] is not source for name, source in checked.items()):
                return {"error": "请求日志正在更新，请稍后刷新"}
        return result

    def recent_tps_snapshot(self, actor=None):
        """Compute TPS locally. Verify recent scheduling receipts outside the snapshot locks."""
        with self.quality_lock:
            stamp = time.time()
            with self.lock:
                directory = self.value["sources"]["accounts"]
                usage_source = self.value["sources"]["usage"]
                history = self.value["usage_history"].get("state")
                usage_logs = self.value["usage_logs"]
                with self.quality_sampler.lock:
                    accounts = self.quality_sampler.accounts
                for source, label in ((directory, "账号目录"), (usage_source, "用量记录")):
                    updated = parse_time(source.get("updated_at")) or 0
                    if source.get("state") != "ok" or stamp - updated > max(3 * POLL_SECONDS, 180):
                        return {"error": label + "未同步或已过期，已隐藏旧数据"}
                if not accounts and self.account_names:
                    return {"error": "账号目录不完整，已隐藏旧数据"}
            rows = quality.recent_tps(usage_logs, accounts, stamp - DATA_RETENTION_HOURS * 3600, stamp)
            result = sanitize(dict(rows=rows, generated_at=stamp,
                                   directory_updated_at=parse_time(directory["updated_at"]),
                                   updated_at=parse_time(usage_source["updated_at"]),
                                   retention_hours=DATA_RETENTION_HOURS, complete=history == "ok"))
        if actor is not None:
            recent_tps_controls(result, actor)
        # Visibility may have changed during aggregation or the bounded detail reads.
        with self.lock:
            if (self.value["sources"]["accounts"] is not directory
                    or self.value["sources"]["usage"] is not usage_source):
                return {"error": "数据正在更新，请稍后刷新"}
        return result

    def quality_snapshot(self, *, review=False) -> dict[str, Any]:
        with self.quality_lock:
            return self._quality_snapshot(review)

    def _quality_snapshot(self, review):
        stamp = time.time()
        with self.lock:
            # Merges replace the lists atomically. Do not copy full history under the poll lock.
            usage_logs = self.value["usage_logs"]
            requests = self.value["request_logs"]
            upstream = self.value["upstream_errors"]
            directory_source = self.value["sources"]["accounts"]
            connected = self.value["connected"]
            upstream_source = self.value["sources"]["upstream"]
            upstream_ok = upstream_source["state"] == "ok"
            names = {key: quality_sampler.readable(value) or f"账号 #{key}" for key, value in self.account_names.items()}
            source = dict(self.value["sources"]["usage"])
            history = dict(self.value["usage_history"])
            ops_source = dict(self.value["sources"]["logs"])
            ops_history = dict(self.value["history"])
        # Share directory visibility with the legacy speed view after the first poll.
        # Only the account view starts additional background reads.
        if review or directory_source["state"] != "waiting":
            if (directory_source["state"] != "ok" or
                    stamp - (parse_time(directory_source.get("updated_at")) or 0) > max(3*POLL_SECONDS, 180)):
                return {"error": "账号目录未同步，已隐藏旧建议"}
            enabled = review and os.getenv("OPS_ACCOUNT_OVERLOAD_ENABLED", "true").strip().lower() == "true"
            accounts, loads, windows, message, load_note = self.quality_sampler.snapshot(stamp, normalize_log, enabled)
            names = {key: row["name"] for key, row in accounts.items()}
            if not accounts and self.account_names:
                return {"error": "账号字段不完整，暂停建议"}

            def visible(items):
                output = []
                for item in items:
                    aid = str(item.get("account_id"))
                    if aid not in accounts:
                        continue
                    group = str(item.get("group_id") or "")
                    if group and group not in accounts[aid]["groups"]:
                        continue
                    output.append(item)
                return output

            usage_logs, requests, upstream = map(visible, (usage_logs, requests, upstream))
        attempts = quality.account_attempts(usage_logs, requests, upstream)
        result = quality.evaluate(attempts, names, now_ts=stamp, assessment_ready=(
            source.get("state") == "ok" and history.get("state") == "ok"
            and 0 <= stamp - (parse_time(source.get("updated_at")) or 0) <= max(3*POLL_SECONDS, 180)))
        result["retention_hours"] = DATA_RETENTION_HOURS
        result["client_requests"] = quality.request_outcomes(usage_logs, requests, stamp - quality.WEEK_SECONDS)
        result["stability_complete"] = (result["assessment_ready"] and upstream_ok and
                                        ops_source.get("state") == "ok" and ops_history.get("state") == "ok"
                                        and DATA_RETENTION_HOURS >= 168)
        for row in result["rows"]:
            for field in ("model", "reasoning_effort", "service_tier"):
                row[field] = quality_sampler.readable(row.get(field)) or "—"
        with self.lock:
            if self.value["sources"]["accounts"] is not directory_source:
                return {"error": "账号目录正在刷新，请稍后重试"}
        if review:
            daily_ready = True
            if not connected or not upstream_ok or ops_source.get("state") != "ok" or ops_history.get("state") != "ok":
                message = "请求或上游日志未完整同步，暂停建议"
                if ops_history.get("state") == "partial":
                    message = "历史回填未完整覆盖，暂停建议，请核对日志接口和历史采样页数上限"
                daily_ready = False
            elif not result["assessment_ready"]:
                message = "用量数据未完整同步，暂停建议"
                daily_ready = False
            elif load_note:
                message = load_note
            if any(stamp - (parse_time(s.get("updated_at")) or 0) > max(3*POLL_SECONDS, 180)
                   for s in (directory_source, source, ops_source, upstream_source)):
                message = "采样已过期，已隐藏建议"
                daily_ready = False
            try:
                blocked, changes = quality_sampler.ledger_status(reset_card_actions)
                with self.rotation.lock:
                    blocked.update(str(e["account_id"]) for e in self.rotation.entries.values()
                                   if e["status"] != "ready")
                    if self.rotation.storage_error:
                        message = "操作状态待核实，暂停建议"
            except (*account_monitor.CARD_STORE_ERRORS, ValueError, TypeError, KeyError, AttributeError):
                blocked, changes, message = set(), {}, "操作记录不可核实，暂停建议"
            info = quality_review.review(accounts, loads, windows, result["rows"], attempts, stamp, blocked, changes,
                                         max(2, MIN_GROUP_MODEL_CAPACITY, MIN_GROUP_CAPACITY), message)
            info["daily_ready"] = daily_ready
            info["load_note"] = load_note if load_note != message else ""
            with self.lock:
                if self.value["sources"]["accounts"] is not directory_source:
                    return {"error": "账号目录正在刷新，请稍后重试"}
            return sanitize(dict(generated_at=stamp, review=info, rows=result["rows"],
                                 retention_hours=DATA_RETENTION_HOURS, client_requests=result["client_requests"]))
        result["source"] = source
        result["history"] = history
        result["ops_source"] = ops_source
        result["ops_history"] = ops_history
        return sanitize(result)

    # ---------- polling ----------
    def recover_rotation(self) -> None:
        # Receipts authorize recovery independently of current list visibility.
        with self.rotation.lock:
            try:
                self.rotation.ensure_storage()
                if not any(e["status"] in ("quarantined", "quarantine_pending") or e.get("restore_command")
                           for e in self.rotation.entries.values()):
                    return
                client = Client(BASE_URL, API_KEY, shared_cache=True)
                accounts: dict[str, dict[str, Any]] = {}
                previous_event = self.rotation.events[-1] if self.rotation.events else None
                self.rotation.recover(client, accounts, time.time())
                if self.rotation.events and self.rotation.events[-1] is not previous_event:
                    self.rotation.save()
                    with self.lock:
                        memberships = self.value["group_stats"]["account_ids_by_group"]
                        if memberships is not None and accounts:
                            updated = {group: ids.copy() for group, ids in memberships.items()}
                            for account_id, account in accounts.items():
                                update_memberships(updated, account_id, account)
                            self.value["group_stats"] = {"account_ids_by_group": updated}
                        self.revision += 1
            except RotationStorageError:
                pass
            except Exception as exc:
                self.rotation.restore_error = friendly_error(exc)
            finally:
                self.update_rotation_readiness()

    def poll(self) -> None:
        with self.poll_lock:
            try:
                with self.rotation.lock:
                    if self.rotation.file_signature is None and not self.rotation.reload_required:
                        try:
                            self.rotation.save()  # Initialize the recovery journal.
                        except RotationStorageError:
                            pass
                self._poll()
            except Exception as exc:  # Unexpected data or I/O must not terminate the scheduler.
                friendly = friendly_error(exc)
                with self.lock:
                    self.value.update(ready=True, connected=False, updated_at=now(), last_error=friendly)
                    self.revision += 1
            finally:
                self.update_rotation_readiness()
                with self.lock:
                    self.last_poll_completed = time.monotonic()

    def update_rotation_readiness(self) -> None:
        rotation = self.rotation.snapshot()
        current = time.time()
        grace = max(60, 2 * POLL_SECONDS)
        overdue = [e for e in rotation["active"] if float(e["restore_at"]) < current]
        longest = max((current - float(e["restore_at"]) for e in overdue), default=0)
        last_failure = max(overdue, key=lambda e: float(e.get("last_restore_failure_at", 0)), default={})
        required = bool(rotation["active"] or rotation["pending"])
        review = any(e.get("review_reason") for e in rotation["pending"])
        error = rotation["restore_error"] if required else ""
        if review and not error:
            error = "有静置记录需要人工核对"
        if not error and any(current - float(e.get("pending_since", current)) > grace
                             for e in rotation["pending"]):
            error = "有分组操作长时间等待主站确认"
        if not error and longest > grace:
            error = f"{len(overdue)} 个静置记录恢复逾期，最长 {int(longest)} 秒"
        with self.lock:
            self.rotation_readiness = {"required": required, "error": error, "pending_count": len(rotation["pending"]),
                                       "overdue_count": len(overdue), "oldest_overdue_seconds": int(longest),
                                       "last_restore_error": last_failure.get("last_restore_error", ""),
                                       "remove_ready": False, "restore_ready": not rotation["restore_error"]}

    def health(self) -> dict[str, Any]:
        tuning = primary_tuning_runtime.run(tuning_health) if TUNING_ENABLED else None
        additional = {str(group): runtime.run(tuning_health)
                      for group, runtime in extra_tuning_runtimes.items()}
        with self.lock:
            completed = self.last_poll_completed
            error = self.rotation.storage_error
            if not error:
                if completed is None:
                    error = "等待首次轮询完成"
                elif time.monotonic() - completed > max(3 * POLL_SECONDS, 2 * TIMEOUT + 5):
                    error = "轮询长时间未完成"
                elif not self.value["connected"]:
                    error = self.value["last_error"] or "上游数据源未就绪"
            readiness = self.rotation_readiness
            if not error and readiness["required"]:
                error = readiness["error"]
            if tuning and not error:
                error = tuning["error"] or tuning["recovery_error"]
            if TUNING_EXTRA_CONFIG_ERROR and not error:
                error = "调参分组与独立分组写入密钥配置不一致"
            for group, detail in additional.items():
                failure = detail["error"] or detail["recovery_error"]
                if failure and not error:
                    error = f"调参分组 #{group} {failure}"
            return {"tuning": tuning, "additional_tuning": additional,
                    "rotation": readiness, "ok": not error, "error": error, "last_success_at": self.value["last_success_at"],
                    "last_persisted_at": self.rotation.last_persisted_at}

    def _normalize(self, upstream_raw: list[dict[str, Any]], request_raw: list[dict[str, Any]], logs_raw: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        upstream = [normalize_error(x, "upstream") for x in upstream_raw]
        request = [normalize_error(x, "request") for x in request_raw]
        logs = [normalize_log(x) for x in logs_raw]
        for item in upstream + request + logs:
            item["account_name"] = self.account_names.get(str(item.get("account_id")), item.get("account_name", ""))
            item["group_name"] = self.group_names.get(str(item.get("group_id")), item.get("group_name", ""))
        return upstream, request, logs

    def _poll(self) -> None:
        sources: dict[str, dict[str, str]] = {}
        memberships = None
        account_map: dict[str, dict[str, Any]] = {}
        errors = []
        stamp = now()
        poll_started = datetime.now(timezone.utc)
        try:
            client = Client(BASE_URL, API_KEY, shared_cache=True)
            with ThreadPoolExecutor(max_workers=6) as executor:
                futures = {}
                for name, path in ENDPOINTS.items():
                    cursor = self.source_cursors.get(name)
                    if cursor is None and name in ("upstream", "request"):
                        cursor = poll_started.timestamp() - ERROR_LOOKBACK_SECONDS
                    if cursor is None:
                        futures[name] = executor.submit(client.head, path)
                    else:
                        start = datetime.fromtimestamp(cursor - 60, timezone.utc)
                        futures[name] = executor.submit(client.since, path, start, poll_started)
                for name in ("accounts", "groups"):
                    futures[name] = executor.submit(client.get, f"/api/v1/admin/{name}")

                data = {}
                for name, future in futures.items():
                    try:
                        data[name] = future.result()
                        if name in ENDPOINTS:
                            self.source_cursors[name] = poll_started.timestamp()
                        if name == "accounts":
                            account_map = client.account_index(data[name])
                            memberships = {}
                            for account_id, account in account_map.items():
                                update_memberships(memberships, account_id, account)
                        sources[name] = {"state": "ok", "updated_at": stamp}
                    except APIError as exc:
                        unavailable = name == "logs" and str(exc).startswith(f"HTTP 404 {ENDPOINTS['logs']}:")
                        if STOCK_ROTATION and name == "groups":
                            unavailable = str(exc).startswith(("HTTP 403 /api/v1/admin/groups:", "HTTP 404 /api/v1/admin/groups:"))
                        sources[name] = {"state": "unavailable" if unavailable else "error", "error": friendly_error(exc)}
                        if not unavailable and name != "usage":
                            errors.append(friendly_error(exc))

            if sources["accounts"]["state"] == "ok":
                self.account_names = {key: pick(row, "name", "email") for key, row in account_map.items()}
            if sources["groups"]["state"] == "ok":
                self.group_names = {str(pick(row, "id")): pick(row, "name") for row in rows(data["groups"])}
            elif sources["groups"]["state"] == "unavailable":
                self.group_names = {}
            upstream, request, logs = self._normalize(data.get("upstream", []), data.get("request", []), data.get("logs", []))

            # Group names may be unavailable to a scoped key even when account memberships are visible.
            if not memberships and sources["groups"]["state"] == "unavailable":
                errors.append(sources["groups"]["error"])
            try:
                self.rotation.observe_overloads(upstream + request, time.time())
            except RotationStorageError:
                pass  # Continue monitoring while /health reports the storage fault.

            self.rotation.enrich(self.account_names, self.group_names)
            rotation = self.rotation.snapshot()
            quarantined = {str(item["account_id"]) for item in rotation["active"]} & account_map.keys()
            priorities = priority_distribution(account_map.values())
            account_stats = {
                "scheduling_on": sum(level["count"] for level in priorities),
                "scheduling_unknown": sum(type(row.get("schedulable")) is not bool for row in account_map.values()),
                "priorities": priorities,
                "production": len(account_map) - len(quarantined),
                "total": len(account_map),
                "quarantined": len(quarantined),
            }
            cutoff = time.time() - DATA_RETENTION_HOURS * 3600
            try:
                directory = quality_sampler.directory(
                    account_map, self.group_names, complete=bool(API_KEY and not limited_admin_key(API_KEY)),
                    available=candidate_available, groups=group_ids_for, models=explicit_models, now=time.time())
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                directory = {}
            with self.lock:
                self.quality_sampler.update(directory, poll_started.timestamp())
                for name, source in sources.items():
                    last_success = self.value["sources"][name].get("updated_at")
                    if last_success:
                        source.setdefault("updated_at", last_success)
                upstream = self._merge_records(self.value["upstream_errors"], upstream, cutoff)
                request = self._merge_records(self.value["request_errors"], request, cutoff)
                logs = self._merge_records(self.value["request_logs"], logs, cutoff)
                sources["usage"] = self.value["sources"]["usage"]
                updated = dict(ready=True, connected=not errors, updated_at=stamp, last_error="；".join(dict.fromkeys(errors)),
                               upstream_errors=upstream, request_errors=request, request_logs=logs, sources=sources,
                               summary={"upstream": len(upstream), "request": len(request), "logs": len(logs)})
                if memberships is not None:
                    updated.update(account_stats=account_stats, group_stats={"account_ids_by_group": memberships})
                if not errors:
                    updated["last_success_at"] = stamp
                self.value.update(updated)
                self.revision += 1
        except APIError as exc:
            friendly = friendly_error(exc)
            with self.lock:
                sources = {name: dict(previous, state="error", error=friendly) for name, previous in self.value["sources"].items()}
                self.value.update(ready=True, connected=False, updated_at=stamp, last_error=friendly, sources=sources)
                self.revision += 1
        self._ensure_history()
        self._ensure_usage_history()

    @staticmethod
    def _merge_records(previous: list[dict[str, Any]], fresh: list[dict[str, Any]], cutoff: float) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for item in previous + fresh:
            ts = item.get("ts")
            if ts is not None and ts < cutoff:
                continue
            key = record_key(item)
            if ("explicit_outcome" in item and key in merged
                    and quality.outcome_rank(merged[key]) > quality.outcome_rank(item)):
                # Newest-first pages and late backfill must not overwrite a final request result.
                continue
            merged[key] = item
        return sorted(merged.values(), key=lambda item: (item.get("ts") is None, -(item.get("ts") or 0)))

    # ---------- history backfill (background, once) ----------
    def _ensure_history(self) -> None:
        if self.history_done:
            return
        with self.lock:
            if not all(self.value["sources"][name]["state"] in {"ok", "unavailable"} for name in ENDPOINTS):
                return
            if self.history_thread and self.history_thread.is_alive():
                return
            if time.monotonic() - self.history_attempt < 60:
                return
            self.history_attempt = time.monotonic()
            self.value["history"] = {"loading": True, "label": "准备中", "state": "loading"}
            self.revision += 1
            self.history_thread = threading.Thread(target=self._load_history, daemon=True, name="ops-history")
            self.history_thread.start()

    def _set_history(self, label: str, state: str = "loading") -> None:
        with self.lock:
            self.value["history"] = {"loading": state == "loading", "label": label, "state": state}
            self.revision += 1

    def _load_history(self) -> None:
        """Backfill the whole retention window day by day without blocking the 30s fast poll."""
        try:
            client = Client(BASE_URL, API_KEY, shared_cache=True)
            local_now = datetime.now().astimezone()
            midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
            cutoff = time.time() - DATA_RETENTION_HOURS * 3600
            logs_unavailable = False
            limited_sources = set()
            for offset in range(HISTORY_DAYS + 1):
                day = midnight - timedelta(days=offset)
                end = datetime.now().astimezone() if offset == 0 else day + timedelta(days=1)
                start = max(day, datetime.fromtimestamp(cutoff, tz=midnight.tzinfo))
                if start >= end:
                    continue
                label = "今天" if offset == 0 else start.strftime("%m-%d")
                collected: dict[str, list[dict[str, Any]]] = {name: [] for name in ENDPOINTS}
                pages = {name: 0 for name in ENDPOINTS}
                failures: dict[str, str] = {}

                def load(name: str) -> None:
                    def on_page(batch: list[dict[str, Any]], name: str = name) -> None:
                        collected[name].extend(batch)
                        pages[name] += 1
                        self._set_history(f"{label} · 已读 {sum(pages.values())} 段")

                    # Split only a window that really exceeds the page budget. Merging drops the overlap.
                    windows = [(start, end)]
                    while windows:
                        begin, stop = windows.pop()
                        for attempt in range(3):
                            try:
                                client.window(ENDPOINTS[name], begin, stop, on_page)
                                break
                            except HistoryPageLimit:
                                if stop - begin > HISTORY_MIN_WINDOW:
                                    middle = begin + (stop - begin) / 2
                                    windows += [(begin, middle), (middle, stop)]
                                else:
                                    limited_sources.add(name)
                                break
                            except APIError as exc:
                                if attempt == 2 or exc.status is not None:
                                    failures[name] = str(exc)
                                    return

                with ThreadPoolExecutor(max_workers=3) as executor:
                    list(executor.map(load, (name for name in ENDPOINTS if not (name == "logs" and logs_unavailable))))
                if failures.get("logs", "").startswith(f"HTTP 404 {ENDPOINTS['logs']}:"):
                    logs_unavailable = True
                    del failures["logs"]
                upstream, request, logs = self._normalize(collected["upstream"], collected["request"], collected["logs"])
                with self.lock:
                    self.value["upstream_errors"] = self._merge_records(self.value["upstream_errors"], upstream, cutoff)
                    self.value["request_errors"] = self._merge_records(self.value["request_errors"], request, cutoff)
                    self.value["request_logs"] = self._merge_records(self.value["request_logs"], logs, cutoff)
                    self.revision += 1
                if failures:
                    raise APIError("；".join(failures.values()))
            self.history_done = True
            notes = []
            if logs_unavailable:
                notes.append("请求日志接口不可用，已回填错误日志")
            if limited_sources:
                notes.append("部分历史数据达到后台采样上限")
            self._set_history(" · ".join(notes), "partial" if notes else "ok")
        except Exception as exc:  # noqa: BLE001 - keep the service alive; retried on a later poll
            self._set_history(f"历史数据加载失败，稍后自动重试：{friendly_error(exc)}", "error")

    def _ensure_usage_history(self) -> None:
        with self.lock:
            if self.usage_history_thread and self.usage_history_thread.is_alive():
                return
            self.usage_history_thread = threading.Thread(target=self._sync_usage, daemon=True, name="usage-sync")
            self.usage_history_thread.start()

    def _sync_usage(self) -> None:
        end = datetime.now(timezone.utc)
        cutoff = end - timedelta(hours=DATA_RETENTION_HOURS)
        cursor = self.source_cursors.get("usage", end.timestamp())
        start = max(cutoff, datetime.fromtimestamp(cursor - 600, timezone.utc))

        def fetch_window(client: Client, lower: datetime, upper: datetime) -> None:
            batch = []

            def stage(page):
                batch.extend(normalize_usage(row) for row in page)

            try:
                client.usage_window(lower, upper, stage)
            except UsagePaginationError as error:
                # New usage moves descending offsets. Read forward once so
                # newer records append past the fixed upper time bound.
                # Keep every validation and discard the failed scan's batch.
                batch.clear()
                client.usage_window(lower, upper, stage, ascending=isinstance(error, UsagePageOrderError))
            # This worker is the sole writer. Keep the large merge outside the monitor lock.
            with self.lock:
                previous = self.value["usage_logs"]
            merged = self._merge_records(previous, batch, cutoff.timestamp())
            with self.lock:
                self.value["usage_logs"] = merged

        try:
            client = Client(BASE_URL, API_KEY, shared_cache=True)
            fetch_window(client, start, end)
        except Exception as exc:
            with self.lock:
                previous = self.value["sources"]["usage"]
                self.value["sources"]["usage"] = dict(previous, state="error", error=friendly_error(exc))
                self.revision += 1
            return
        with self.lock:
            self.source_cursors["usage"] = end.timestamp()
            self.value["sources"]["usage"] = {"state": "ok", "updated_at": utc_iso(end)}
            self.revision += 1
        if self.usage_history_done:
            return
        before = self.usage_history_before or start
        lower = max(cutoff, before - timedelta(hours=6))
        try:
            if lower < before:
                fetch_window(client, lower, before)
            self.usage_history_before = lower
            self.usage_history_done = lower <= cutoff
            history = {"state": "ok" if self.usage_history_done else "loading", "loading": not self.usage_history_done,
                       "label": "" if self.usage_history_done else "分批回填用量"}
        except Exception as exc:
            history = {"state": "error", "loading": False, "label": friendly_error(exc)}
        with self.lock:
            self.value["usage_history"] = history
            self.revision += 1


store = Store()


def poll_loop() -> None:
    next_at = time.monotonic()
    while True:
        store.poll()
        next_at += POLL_SECONDS
        delay = next_at - time.monotonic()
        if delay < 2:
            next_at = time.monotonic() + POLL_SECONDS
            delay = POLL_SECONDS
        time.sleep(delay)


def quality_load_loop():
    while True:
        store.quality_sampler.sample_load()
        time.sleep(10)


def is_pilot_overload(error):
    return (str(error.get("status_code")) == "503" and
            any(marker in str(error.get("message") or "").lower()
                for marker in (*account_monitor.OVERLOAD_MARKERS, "overloaded")))


class TuningBackend:
    def __init__(self, client, metrics, membership_reader=None):
        self.client = client
        self.metrics = metrics
        self.membership_reader = membership_reader
        self.excluded_backups = set()

    def full_groups_match(self, account_id, scoped, *, full=None, allow_empty=False):
        reader = self.membership_reader
        if reader is None:
            key = TUNING_MEMBERSHIP_KEY or API_KEY
            # The stock restricted DTO omits hidden memberships, even on repeated reads.
            if not key or limited_admin_key(key):
                return False
            reader = Client(BASE_URL, key)
        if full is None:
            full = read_account(reader, str(account_id))
        members = set(group_ids_for(full))
        if (not allow_empty and not members) or members != set(group_ids_for(scoped)):
            return False
        # Stock full-detail responses may carry several membership representations.
        for field, id_field in (("group_ids", None), ("groups", "id"), ("account_groups", "group_id")):
            if field not in full or full[field] is None:
                continue
            if not isinstance(full[field], list):
                return False
            ids = [item.get(id_field) if isinstance(item, dict) else item for item in full[field]]
            if any(type(i) is not int or i <= 0 for i in ids) or set(ids) != members:
                return False
        return True

    now = staticmethod(time.time)
    groups = staticmethod(group_ids_for)

    def detail(self, account_id):
        return read_account(self.client, str(account_id))

    def in_scope(self, row, groups):
        memberships = set(group_ids_for(row))
        return (row.get("platform") == "openai" and row.get("type") == "oauth"
                and row.get("schedulable") is True and bool(memberships) and memberships <= groups)

    def group_metrics(self, _end, groups):
        return {str(group): self.metrics[str(group)] for group in groups}

    def safe_change(self, account_id, previous, desired, groups, *, restoring=False):
        if schedule_journal.pending(account_id):
            return False
        current = self.detail(account_id)
        if (not self.in_scope(current, groups) or (not restoring and not candidate_available(current, None, time.time()))
                or set(group_ids_for(current)) != set(group_ids_for(previous))
                or account_tuning.parameters(current) != account_tuning.parameters(previous)
                or explicit_models(current) != explicit_models(previous)):
            return False
        if any(str(entry["account_id"]) == str(account_id) and entry["status"] != "ready"
               for entry in store.rotation.entries.values()):
            return False
        original = account_tuning.parameters(current)
        if desired["concurrency"] >= original["concurrency"] and desired["priority"] <= original["priority"]:
            return self.full_groups_match(account_id, current)
        if not self.backups(account_id, current):
            return False
        fresh = self.detail(account_id)
        return (self.in_scope(fresh, groups) and (restoring or candidate_available(fresh, None, time.time()))
                and set(group_ids_for(current)) == set(group_ids_for(fresh))
                and explicit_models(current) == explicit_models(fresh)
                and account_tuning.parameters(fresh) == original and self.full_groups_match(account_id, fresh))

    def backups(self, account_id, target, *, minimum=None, group_minima=None, detail_reader=None):
        required = explicit_models(target)
        memberships = set(group_ids_for(target))
        if not required or not memberships:
            return False
        excluded = schedule_journal.pending_pauses() | {str(account_id)} | self.excluded_backups
        checks = {(group, model): 0 for group in memberships for model in required}
        group_minima = group_minima or {}
        healthy = dict.fromkeys(group_minima, 0)
        resting = {(str(entry["account_id"]), entry["group_id"]) for entry in store.rotation.entries.values()
                   if entry["status"] != "ready"}
        path = "/api/v1/admin/accounts"
        deadline = time.monotonic() + STOCK_SCAN_SECONDS
        read_budget = STOCK_SCAN_MAX_READS
        seen = set()
        for page in range(1, MAX_API_PAGES + 1):
            if read_budget <= 0:
                return False
            response = self.client.get(path, {"page": str(page)}, deadline=deadline)
            read_budget -= 1
            entries, meta = rows(response), page_meta(response)
            for entry in entries:
                key = str(entry.get("id"))
                if (not key.isascii() or not key.isdecimal() or key.startswith("0") or key in seen or key in excluded
                        or not memberships.intersection(group_ids_for(entry)) or entry.get("platform") != target.get("platform")
                        # A paused, failed or limited account cannot be a backup. Do not spend the read budget on it.
                        or entry.get("schedulable") is False or entry.get("status") not in (None, "active")
                        or any((parse_time(entry.get(field)) or 0) > time.time() for field in
                               ("rate_limit_reset_at", "overload_until", "temp_unschedulable_until"))):
                    continue
                if read_budget <= 0:
                    return False
                read_budget -= 1
                seen.add(key)
                backup = read_account(detail_reader or self.client, key, deadline=deadline)
                if backup.get("platform") != target.get("platform") or not account_tuning.parameters(backup):
                    continue
                stamp = time.time()
                models = {model for model in explicit_models(backup) if candidate_available(backup, model, stamp)}
                for group in memberships.intersection(group_ids_for(backup)):
                    if (key, group) in resting:
                        continue
                    recent = store.rotation.recent_failures
                    group_scope = json.dumps([target["platform"], str(group), ""])
                    if recent.get(group_scope, {}).get(key, 0) >= stamp - ERROR_LOOKBACK_SECONDS:
                        continue
                    countable = False
                    for model in models if group in healthy else models & required:
                        scope = json.dumps([target["platform"], str(group), model])
                        if recent.get(scope, {}).get(key, 0) >= stamp - ERROR_LOOKBACK_SECONDS:
                            continue
                        countable = True
                        if model in required:
                            checks[group, model] += 1
                    if group in healthy:
                        healthy[group] += countable
                if (min(checks.values()) >= (minimum or MIN_GROUP_MODEL_CAPACITY)
                        and all(healthy[group] >= minimum for group, minimum in group_minima.items())):
                    return True
            if not entries or (meta.get("pages") is not None and page >= meta["pages"]):
                break
        return False

    def write(self, account_id, desired):
        # Historic trial records are available for review only, never auto-rollback.
        raise APIError("双窗口调参已停用，不允许写入")


TUNING_GROUP_LOG_LIMIT = 50_000
TUNING_GROUP_PAGE_SIZE = 100  # Sub2API caps ops/requests at 100 rows per page.
MIN_GROUP_SAMPLE = account_tuning.MIN_GROUP_REQUESTS


class TuningSampleError(ValueError):
    """Operator-safe reason a group sample cannot be used."""


def _sample_latency(value):
    if type(value) in (float, int) and 0 <= value <= sys.float_info.max:
        return value
    return None


def tuning_group_samples(end, groups):
    base, key = account_monitor._config()
    result = {}
    for group in sorted(groups):
        # Each group has its own deadline; all readers share the process-wide request budget.
        reader = account_monitor._DailyOverloadReader(account_monitor._opener(), base, key, cancel=tuning_context.get().wakeup)
        result[str(group)] = tuning_group_sample(end, group, reader.get)
    return result


def tuning_group_sample(end, group, read):
    start = end - account_tuning.WINDOW
    query = {"page_size": TUNING_GROUP_PAGE_SIZE, "group_id": str(group),
             "start_time": account_tuning.utc(start).isoformat(), "end_time": account_tuning.utc(end).isoformat()}
    events = {}
    identities = set()
    pagination = None
    page = 1
    while True:
        data = read(ENDPOINTS["logs"], {**query, "page": page})
        total, size, pages = data["total"], data.get("page_size", TUNING_GROUP_PAGE_SIZE), data["pages"]
        if type(total) is not int or not 0 <= total <= TUNING_GROUP_LOG_LIMIT:
            raise TuningSampleError("试点分组请求日志总数无效或超过 50000 条")
        if type(size) is not int or not 1 <= size <= TUNING_GROUP_PAGE_SIZE:
            raise TuningSampleError("试点分组请求日志页长无效")
        expected_pages = max(1, (total + size - 1) // size)
        if (type(pages) is not int or (pages != expected_pages and not (total == 0 and pages == 0))
                or data.get("page", page) != page or pagination not in (None, (total, size))):
            raise TuningSampleError("试点分组请求日志分页不一致")
        pagination = total, size
        items = data["items"]
        if not isinstance(items, list) or len(items) != min(size, total - (page - 1) * size):
            raise TuningSampleError("试点分组请求日志分页不完整")
        for item in items:
            row = normalize_log(item)
            request_id, status, stamp = row["request_id"], row["status"], row["ts"]
            if (str(row["group_id"]) != str(group) or not isinstance(request_id, str)
                    or not request_id or status not in ("error", "success") or stamp is None):
                raise TuningSampleError("试点分组请求统计无法确认归属、时间或最终结果")
            # Retain bounded identifiers and metrics, without holding full log rows or request IDs.
            request_key = hashlib.sha256(request_id.encode()).digest()
            error_id = item.get("error_id")
            if error_id is not None and not (type(error_id) is int or isinstance(error_id, str) and len(error_id) <= 128):
                raise TuningSampleError("试点分组请求日志错误标识无效")
            identity = (request_key, stamp, status, error_id)
            if identity in identities:
                raise TuningSampleError("试点分组请求日志重复，分页不完整")
            identities.add(identity)
            if start <= stamp < end:
                previous = events.get(request_key)
                rank = (row["explicit_outcome"], stamp, status == "error")
                if previous is None or rank > previous[0]:
                    duration = _sample_latency(row["duration_ms"])
                    queue = _sample_latency(pick(item, "queue_duration_ms", "queue_wait_ms"))
                    events[request_key] = (rank, duration, queue)
        if page == expected_pages:
            break
        page += 1

    def tail(values):
        numbers = [value for value in values if value is not None]
        return quality.percentile(numbers, .95) if len(numbers) >= MIN_GROUP_SAMPLE else None

    return {"requests": len(events), "failures": sum(rank[2] for rank, _, _ in events.values()),
            "p95": tail(duration for _, duration, _ in events.values()),
            "queue_p95": tail(queue for _, _, queue in events.values())}


class EventBackend(TuningBackend):
    """Full reads verify ownership. Only the restricted pilot key may write."""

    def __init__(self):
        super().__init__(Client(BASE_URL, TUNING_API_KEY), {}, Client(BASE_URL, membership_key))
        self.backup_scores = {}
        self.return_block = ""

    @staticmethod
    def scope():
        return tuning_groups()

    @staticmethod
    def can_review(state, aid):
        return TUNING_READY and not state["trial"] and pilot_matches(state.get("pilot", {}), aid)

    def inspect(self, aid, groups, resting=None, *, ungrouped=False, candidate=False,
                automatic=False, breaker_removal=False, review=False, breaker_return=False):
        if (not whole_group_tuning() and aid not in TUNING_ACCOUNTS) or schedule_journal.pending(aid):
            return None
        if extra_tuning_runtimes or MANUAL_PRIORITY_ENABLED or MANUAL_REST_ENABLED:
            shared = account_tuner.read()
            if (str(aid) in shared.get("manual_priorities", {}) or str(aid) in shared.get("manual_rests", {})
                    or account_has_tuning_operation(shared, aid, skip_current=True)):
                return None
        with store.rotation.lock:
            if any(str(entry["account_id"]) == str(aid) and entry["status"] != "ready"
                   for entry in store.rotation.entries.values()):
                return None
        # A scoped writer may no longer see an account that left the group.
        # First establish ineligibility from the independent membership reader.
        source = "完整成员"
        try:
            full = read_account(self.membership_reader, str(aid))
            if (candidate or automatic) and (set(group_ids_for(full)) != groups or full.get("status") != "active"
                                             or full.get("schedulable") is not True):
                return None
            source = "调参身份"
            row = self.detail(aid)
        except APIError as exc:
            if not (candidate or automatic):
                raise
            code = f"（HTTP {exc.status}）" if type(exc.status) is int else ""
            raise ScopeReadError(f"账号 #{aid} 的{source}读取失败{code}，请检查读取权限、分组和主站连接",
                                 status=exc.status) from None
        # Only a 503 return may carry a disabled switch through the preflight and receipt.
        # Never infer False from absent fields or disagreement between the two readers.
        disabled = (breaker_return and full.get("schedulable") is False and row.get("schedulable") is False)
        if not disabled and (full.get("schedulable") is not True or row.get("schedulable") is not True):
            if breaker_return:
                self.return_block = "接单状态缺失或两次读取不一致，等待复核"
            return None
        if disabled and (full.get("status") != "active" or row.get("status") != "active"):
            self.return_block = "账号未激活或状态不一致，保留静置"
            return None
        if disabled and not self.full_groups_match(aid, full, full=row, allow_empty=True):
            self.return_block = "两路分组读取不一致，保留静置"
            return None
        params = account_tuning.parameters(full)
        if (not params or (not review and not 1 <= params["priority"] <= 4)
                or params != account_tuning.parameters(row)
                or any(r.get("platform") != "openai" or r.get("type") != "oauth" for r in (row, full))
                or not self.full_groups_match(aid, row, full=full, allow_empty=bool(resting) or ungrouped or review)):
            return None
        if disabled:
            # A snapshot field only. apply() sends group_ids alone. Keep enabled snapshots
            # byte-compatible with outstanding receipts written before this change.
            params["schedulable"] = False
        # Sub2API recreates group bindings with one-based ranks. Do not drop custom ranks.
        links = full.get("account_groups") or []
        if any(not isinstance(link, dict) or type(link.get("priority")) is not int
               or link["priority"] != 1 for link in links):
            return None
        members = sorted(group_ids_for(full))
        if review:
            if (len(members) > 1 or any(group not in groups for group in members)
                    or group_ids_for(row) != members or (members and full.get("status") != "active")
                    or not self.full_groups_match(aid, full, full=row, allow_empty=True)):
                return None
        elif ungrouped:
            if members:
                return None
        elif resting:
            original = resting["groups"]
            if (members or not original or not all(account_policy.positive(g) for g in original)
                    or not set(original) <= groups):
                self.return_block = "分组或授权已变化，未覆盖分组"
                return None
            if not account_available(full, None, self.now()):
                self.return_block = "账号状态、有效期或冷却限制阻止回组，等待复核"
                return None
        elif not members or not set(members) <= groups or full.get("status") != "active":
            return None
        if automatic:
            if len(members) != 1 or group_ids_for(row) != members:
                return None
            models = automatic_action_models(full, row, self.now(), breaker_removal)
            if not models:
                return None
            return dict(params, groups=members, models=models)
        if candidate:
            models = explicit_models(full)
            now = self.now()
            if (not models or not candidate_available(full, None, now)
                    or not all(candidate_available(full, m, now, breaker_removal=breaker_removal) for m in models)):
                return None
        return dict(params, groups=members)

    def matches(self, aid, expected):
        return self.inspect(aid, tuning_groups(), ungrouped=not expected["groups"],
                            breaker_return=expected.get("schedulable") is False) == expected

    @staticmethod
    def group_write_key(group):
        if FULL_ADMIN_ACCESS and TUNING_API_KEY == API_KEY and group in (TUNING_GROUPS | TUNING_EXTRA_GROUPS):
            return TUNING_API_KEY
        if MULTI_TUNING_REQUESTED or GROUP_WRITE_KEYS_REQUESTED or extra_tuning_runtimes or TUNING_GROUP_WRITE_KEYS:
            return TUNING_GROUP_WRITE_KEYS.get(group)
        return TUNING_API_KEY

    def allowed(self, aid, before, after, *, models=None, breaker_removal=False):
        if before["groups"] != after["groups"]:
            groups = before["groups"] or after["groups"]
            if len(groups) != 1 or not self.group_write_key(groups[0]):
                return False
        if before["groups"] and (not after["groups"] or after["priority"] > before["priority"]):
            target = read_account(self.membership_reader, str(aid))
            # A pending site-wide write can leave an apparently healthy directory row.
            # The account may also be visible in a second group's backup pool.
            self.excluded_backups = self.excluded_backups | pause_backup_exclusions(
                account_tuner.read(), self.now(), current_scores=self.backup_scores)
            if (sorted(group_ids_for(target)) != before["groups"]
                    or (models is not None and (not explicit_models(target)
                                                or target["credentials"]["model_mapping"] != models))
                    or not self.backups(aid, target, minimum=max(2, MIN_GROUP_CAPACITY, MIN_GROUP_MODEL_CAPACITY),
                                        detail_reader=self.membership_reader)):
                return False
        if not before["groups"]:
            return self.inspect(aid, tuning_groups(), {"groups": after["groups"]},
                                breaker_return=before.get("schedulable") is False) == before
        if models is not None:
            fresh = self.inspect(aid, tuning_groups(), automatic=True, breaker_removal=breaker_removal)
            return fresh == dict(before, models=models)
        return self.matches(aid, before)

    def apply(self, aid, before, after):
        state = active_tuner().read()
        pilot = state.get("pilot", {})
        pending = state.get("event_policy", {}).get(str(aid), {}).get("intent", {})
        # A pause stops automatic writes. Explicit, journaled operator actions remain available.
        manual_return = (pending.get("action") == "return" and pending.get("event", {}).get("manual") is True
                         and not before["groups"] and after["groups"] == [pilot.get("group")])
        event = pending.get("event", {})
        if "schedulable" in before or "schedulable" in after:
            rest = state["event_policy"][str(aid)].get("rest", {})
            if (pending.get("action") != "return" or rest.get("kind") not in account_policy.BREAKER_RESTS
                    or before.get("schedulable") is not False or after.get("schedulable") is not False
                    or before["groups"]
                    or rest.get("groups") != [pilot.get("group")] or after != dict(before, groups=rest["groups"])):
                raise APIError("停调账号仅允许恢复已确认的 503 原分组")
        manual_adjust = (pending.get("action") == "adjust" and event.get("manual") is True
                         and event.get("actor") and not pilot.get("checking") and not state["trial"]
                         and aid not in state["holds"] and before["groups"] == after["groups"]
                         and before["priority"] != after["priority"])
        if (not pilot_matches(pilot, aid) or not (pilot.get("checking") or
                (scope_confirmed(pilot) and (state.get("paused") is False or manual_return or manual_adjust)))
                or pending.get("expected") != after or pending.get("before") != before
                or before["concurrency"] != after["concurrency"]
                or (before["groups"] or after["groups"]) != [pilot["group"]]):
            raise APIError("写入未绑定授权名单或操作记录")
        if not pilot.get("checking") and not manual_adjust:
            flags = policy_flags(state)
            if before["groups"]:
                if not after["groups"]:
                    rule = {account_policy.BREAKER_HIT: "breaker",
                            account_policy.TPS_REST: "tps"}.get(event.get("rest_kind"))
                    if not rule or (rule == "tps" and before["priority"] != 4):
                        raise APIError("无效移组策略")
                else:
                    rule = event.get("rule")
                    if rule not in ("ttft", "tps") or abs(before["priority"] - after["priority"]) != 1:
                        raise APIError("无效调档策略")
                if flags.get(rule) is not True:
                    raise APIError("对应自动策略已关闭")
        if (not TUNING_API_KEY.startswith("adm_sc_")
                or not account_policy.positive(after["priority"]) or after["priority"] > 4):
            raise APIError("无效策略范围")
        body = {}
        writer = self.client
        if before["groups"] != after["groups"]:
            original = before["groups"] or after["groups"]
            if (bool(before["groups"]) == bool(after["groups"]) or not original
                    or not all(account_policy.positive(g) for g in original) or not set(original) <= tuning_groups()):
                raise APIError("禁止操作授权以外的分组")
            body["group_ids"] = after["groups"]
            key = self.group_write_key(original[0])
            if not key or not key.startswith("adm_sc_"):
                raise APIError("分组缺少独立受限写入密钥")
            if key != TUNING_API_KEY:
                writer = Client(BASE_URL, key)
        if before["priority"] != after["priority"]:
            body["priority"] = after["priority"]
        if len(body) != 1:
            raise APIError("每次只允许调整优先级或原分组之一")
        response = writer.put(account_tuning.ACCOUNT_PATH + str(aid), body)
        if isinstance(response, dict) and response.get("code") not in (None, 0, 200):
            raise APIError("主站拒绝策略写入")


def writer_ref():
    # Keep the approved recovery identity across a custodian-authorized credential rotation.
    # This is a public scope identifier, never a credential or a new account enrollment.
    if (FULL_ADMIN_ACCESS and TUNING_API_KEY == API_KEY
            and re.fullmatch(r"[a-f0-9]{12}", TUNING_AUTHORIZATION_ID)):
        return TUNING_AUTHORIZATION_ID
    # Only the opaque public record ID is used for the operator's scope check.
    match = re.fullmatch(r"adm_sc_([0-9a-f]{24})_[0-9a-f]{64}", TUNING_API_KEY)
    return hashlib.sha256(match[1].encode()).hexdigest()[:12] if match else ""


def selected_accounts(pilot):
    """An upgrade must never admit extra accounts from the configured allowlist."""
    primary = pilot.get("id")
    ids = pilot.get("members", [primary])
    if (not isinstance(ids, list) or not ids
            or not all(account_policy.positive(n) for n in ids)
            or (primary is not None and (not account_policy.positive(primary) or primary not in ids))
            or (primary is None and not pilot.get("confirmed_at")) or sorted(set(ids)) != ids):
        return ()
    return tuple(ids)


def registered_accounts(state=None):
    if not whole_group_tuning():
        return TUNING_ACCOUNTS
    if state is None:
        state = active_tuner().read()
    # A held member may be excluded by the next preview. Keep its manual resume control reachable.
    return frozenset(selected_accounts(state.get("pilot", {}))).union(state["holds"])


def scope_confirmed(pilot):
    return bool(pilot.get("verified_at") or pilot.get("confirmed_at"))


def pilot_matches(pilot, aid):
    return (account_policy.positive(aid) and (whole_group_tuning() or aid in TUNING_ACCOUNTS)
            and aid in selected_accounts(pilot)
            and tuning_groups() == {pilot.get("group")} and bool(writer_ref())
            and pilot.get("writer") == writer_ref()
            and (not pilot.get("checking") or aid == pilot["id"]))


def eligible_member(backend, aid, group):
    account = backend.inspect(aid, {group}, candidate=True)
    return bool(account and account["groups"] == [group])


def policy_flags(state):
    # Missing tps means warning-only. Never enable a new source of writes on upgrade.
    return state.get("rules", {"ttft": True, "breaker": True})


def return_reference(state, aid):
    """Bind a click to one confirmed rest, its authorized scope and the control revision."""
    pilot = state.get("pilot", {})
    node = state.get("event_policy", {}).get(str(aid), {})
    rest = node.get("rest", {})
    until = rest.get("until")
    if (not TUNING_ENABLED or not TUNING_READY or not scope_confirmed(pilot) or pilot.get("checking") or state.get("trial")
            or not pilot_matches(pilot, aid) or aid in state["holds"] or "intent" in node
            or rest.get("kind") not in account_policy.RETURNABLE_RESTS
            or rest.get("groups") != [pilot["group"]] or type(until) not in (int, float)
            or not math.isfinite(until) or until <= 0):
        return None
    binding = [aid, pilot["writer"], state.get("control_version", 0), rest]
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()[:24]


def breaker_status(state, names, authorized):
    # The bounded journal may already have rotated out the original removal.
    # Never infer which operations are still live from a page of historical events.
    rows = []
    owner, version, failures = tuning_context.get().recovery_failures
    for key, node in state.get("event_policy", {}).items():
        intent = node.get("intent", {})
        removing = intent.get("action") == "remove"
        if not removing and "rest" not in node and not account_policy.pending_overload(node):
            continue
        rest = intent["next"]["rest"] if removing else node.get("rest") or node.get("deferred") or {}
        if rest.get("kind") not in account_policy.RETURNABLE_RESTS:
            continue
        aid = int(key)
        # A removed account can disappear from a scoped directory. Only the operator
        # already authorized for that exact roster may still see its ID, never a cached name.
        if key not in names and not (authorized and pilot_matches(state.get("pilot", {}), aid)):
            continue
        held = aid in state["holds"] and not account_policy.schedule_only_rest(state, aid, node)
        phase = ("removing" if removing else "returning" if intent.get("action") == "return"
                 else "waiting" if "rest" not in node else "held" if held else "resting")
        row = dict(account_id=key, account_name=names.get(key), phase=phase, hit_at=rest.get("at"),
                   started_at=rest.get("started_at"), until=rest.get("until"), rest_kind=rest["kind"])
        if authorized:
            row["group"] = state.get("pilot", {}).get("group")
            if phase == "resting":
                row["return_ref"] = return_reference(state, aid)
                failure = failures.get(aid)
                if (owner is active_tuner() and version == state.get("control_version")
                        and failure and failure["until"] == row["until"] and not state.get("paused")):
                    row.update(blocked_reason=failure["reason"], checked_at=failure["checked_at"])
        rows.append(row)
    return sorted(rows, key=lambda row: (row["until"] or math.inf, row["account_id"]))


def can_control_tuning(actor):
    return TUNING_ENABLED and TUNING_READY and named_tuning_operator(actor)


def priority_reference(state, aid, expected):
    """Bind the displayed value to the current roster and last confirmed change."""
    pilot = state.get("pilot", {})
    node = state.get("event_policy", {}).get(str(aid), {})
    if (not TUNING_ENABLED or not TUNING_READY or not scope_confirmed(pilot) or pilot.get("checking")
            or not pilot_matches(pilot, aid) or (pilot.get("auto_enroll") and not follows_group(pilot))
            or state["trial"] or aid in state["holds"] or node.get("policy") != TUNING_POLICY
            or "intent" in node or "rest" in node or account_policy.pending_overload(node)
            or type(expected) is not int or not 1 <= expected <= 4):
        return None
    binding = [aid, expected, pilot["group"], pilot["writer"], state.get("control_version", 0),
               node["since"], node["changed"]]
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()[:24]


def manual_priority(aid, expected, target, ref, actor):
    if not can_control_tuning(actor):
        return 403, {"error": "当前操作员没有优先级写入权限"}
    if (type(aid) is not int or not 0 < aid < 2**53 or not ref or expected == target
            or any(type(n) is not int or not 1 <= n <= 4 for n in (expected, target))):
        return 400, {"error": "请为该账号选择不同的优先级（1 至 4）"}
    with tuning_action_lock(wait=True), tuning_write_lock, store.rotation.lock:
        state = active_tuner().read()
        if ref != priority_reference(state, aid, expected):
            return 409, {"error": "优先级或调参授权已变化，请刷新核对"}
        if str(aid) in state.get("manual_priorities", {}) or str(aid) in state.get("manual_rests", {}):
            return 409, {"error": "账号已有全站调档或定时停调操作，请先核对"}
        store.rotation.ensure_storage()
        backend = EventBackend()
        before = backend.inspect(aid, tuning_groups())
        if not before or before["groups"] != [state["pilot"]["group"]]:
            return 409, {"error": "无法核实账号分组或调度状态，未调档"}
        if before["priority"] != expected:
            return 409, {"error": "主站优先级已变化，未覆盖", "id": aid,
                         "outcome": "conflict", "priority": before["priority"]}
        after = dict(before, priority=target)
        backend.excluded_backups = {key for key, node in state["event_policy"].items()
                                    if "intent" in node or "rest" in node or account_policy.pending_overload(node)
                                    or account_policy.slow_backup(node, None, backend.now())}
        if not backend.allowed(aid, before, after):
            return 409, {"error": "备用容量不足或账号状态已变化，未调档"}
        node = state["event_policy"][str(aid)]
        record = dict(kind="policy", action="adjust", manual=True, actor=redact_text(actor),
                      at=backend.now(), account_id=str(aid), reason="手动调整优先级",
                      previous=account_tuning.parameters(before), target=account_tuning.parameters(after))
        error = account_policy.dispatch(active_tuner(), state, backend, aid, node, before, after, dict(node), record)
        if error == account_policy.THROTTLED:
            return 409, {"error": error, "id": aid, "outcome": "conflict", "priority": expected}
        if error:
            return 502, {"outcome": "pending", "error": error}
        return 200, {"id": aid, "priority": target, "outcome": "confirmed",
                     "priority_ref": priority_reference(state, aid, target)}


def manual_return(aid, ref, actor):
    if not can_control_tuning(actor):
        return "当前操作员无恢复权限"
    with site_operation_lock(), tuning_write_lock, store.rotation.lock:
        state = active_tuner().read()
        if not ref or return_reference(state, aid) != ref:
            return "静置记录、授权或开关已变化，请刷新后核对"
        store.rotation.ensure_storage()
        result = account_policy.process(active_tuner(), state, EventBackend(), aid, (), 0, tuning_groups(),
                                        restore_actor=redact_text(actor))
        tuning_context.get().wakeup.set()
        return result


def priority_context(writer, reader, aid):
    scoped = read_account(writer, str(aid))
    full = read_account(reader, str(aid))
    params = account_tuning.parameters(full)
    if (not params or account_tuning.parameters(scoped) != params
            or type(full.get("schedulable")) is not bool
            or not TuningBackend(writer, {}, reader).full_groups_match(aid, scoped, full=full, allow_empty=True)):
        raise APIError("主站未返回一致的优先级或完整分组")
    return full, dict(params, groups=sorted(group_ids_for(full)), schedulable=full["schedulable"],
                      updated_at=str(full.get("updated_at") or ""), activity=account_activity(full))


def account_activity(row):
    """Digest only the markers that Sub2API moves while serving traffic or refreshing quota."""
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    credentials = row.get("credentials") if isinstance(row.get("credentials"), dict) else {}
    # OAuth renewal also moves updated_at, including while an account is paused. So do limits
    # recorded by requests still in flight at the pause, and quota or card balance refreshes,
    # which always store a new credits snapshot.
    raw = json.dumps([row.get("last_used_at"), extra.get("codex_usage_updated_at"),
                      credentials.get("expires_at"), credentials.get("_token_version"),
                      *(row.get(field) for field in ("rate_limited_at", "rate_limit_reset_at", "overload_until",
                                                     "temp_unschedulable_until")),
                      extra.get("model_rate_limits"), extra.get("codex_credits_snapshot")],
                     sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def managed_state(current):
    # updated_at also moves on every served request, so it cannot identify an operator change.
    return {field: current.get(field) for field in ("priority", "concurrency", "groups", "schedulable")}


def unchanged_since_pause(paused, current):
    if not paused or managed_state(paused) != managed_state(current):
        return False
    if paused.get("updated_at") == current["updated_at"]:
        return True
    # A newer timestamp without any traffic or quota update is an outside edit.
    return bool(paused.get("activity")) and paused["activity"] != current["activity"]


def site_operation_conflict(state, aid):
    """Name the record blocking a manual operation, so it can be settled in the right place."""
    key = str(aid)
    if schedule_journal.pending(aid):
        return "该账号有调度开关回执待核对，请先在账号行核对调度"
    if key in state.get("manual_priorities", {}):
        return "该账号有人工调整待核对，请先在账号详情核对回执"
    if key in state.get("manual_rests", {}):
        return "该账号正在定时停调，请先恢复或结案"
    if state.get("trial") or state.get("pilot", {}).get("checking"):
        return "旧版调参试点仍待核对，请先在自动调参处结案"
    for _, policy in site_policy_states(state):
        node = policy.get("event_policy", {}).get(key, {})
        if "intent" in node:
            return "自动调参写入待核对，请先在自动调参处结案"
        if "rest" in node:
            return "该账号正在自动静置，请先解除静置或等待到期回组"
        # A hold already stops this removal, and resuming discards it, so waiting would never end.
        if account_policy.pending_overload(node) and aid not in policy.get("holds", ()):
            return "该账号的 503 移组等待复核，请稍后重试或先关闭 503 规则"
        if (policy.get("trial") or {}).get("id") == aid:
            return "旧版调参试点仍待核对，请先在自动调参处结案"
    if any(str(e["account_id"]) == key and e["status"] != "ready" for e in store.rotation.entries.values()):
        return "该账号有旧版静置记录待处理，请先在恢复记录中核对"
    return ""


def group_choices(reader, platform):
    """Active groups of the same platform. A clipped directory is an error, never a short list."""
    choices, number, total = {}, 1, None
    while number <= MAX_API_PAGES:
        response = reader.get("/api/v1/admin/groups", {"page": str(number), "page_size": "100"})
        batch, meta = rows(response), page_meta(response)
        total = meta.get("total") if total is None else total
        for row in batch:
            if type(row.get("id")) is not int or row["id"] <= 0:
                raise APIError("分组目录含无效 ID")
            choices[row["id"]] = row
        if number >= (meta.get("pages") or 1) or not batch:
            break
        number += 1
    if total is not None and len(choices) != total:
        raise APIError("分组目录未读取完整")
    return [{"id": gid, "name": redact_plain_text(str(row.get("name") or f"#{gid}"))}
            for gid, row in sorted(choices.items())
            if row.get("platform", platform) == platform and row.get("status", "active") == "active"]


def ordered_groups(full, target):
    """Keep the existing scheduling order. Sub2API ranks groups by their position in this list."""
    ranks = {link.get("group_id"): link.get("priority") for link in full.get("account_groups") or []
             if isinstance(link, dict) and type(link.get("priority")) is int}
    existing = sorted(dict.fromkeys(group_ids_for(full)), key=lambda gid: ranks.get(gid, math.inf))
    return [gid for gid in existing if gid in target] + sorted(set(target) - set(existing))


def reconcile_site_priority(state, aid, entry, current, actor, acknowledge):
    target = entry["target"]
    previous = entry["previous"]
    result = {"id": aid, **managed_state(current), "operation_id": entry["id"], "target_priority": target["priority"]}
    if managed_state(current) != managed_state(target) and not acknowledge:
        return 409, {**result, "outcome": "pending", "error": "主站读回与目标不一致，请先核对本次写入是否结束"}
    del state["manual_priorities"][str(aid)]
    field = entry.get("field", "priority")
    label = {"priority": "优先级", "concurrency": "并发", "groups": "分组"}[field]
    # Older builds and the release checker accept this event shape for every manual edit.
    event = dict(kind="policy", action="adjust", manual=True, actor=entry["actor"],
                 at=entry["at"], account_id=str(aid), reason="全站人工调整" + label,
                 previous=account_tuning.parameters(previous), target=account_tuning.parameters(target))
    if field == "groups":
        event.update(groups_before=previous["groups"], groups_after=target["groups"])
    if acknowledge:
        event.update(reviewed_at=time.time(), reviewer=redact_text(actor), actual=account_tuning.parameters(current))
    else:
        event["verified_at"] = time.time()
    # Preserve the deliberate adjustment in every policy that already knows the account.
    for group, policy in site_policy_states(state):
        registered = (aid in primary_tuning_runtime.run(lambda: registered_accounts(policy)) if group is None
                      else aid in selected_accounts(policy.get("pilot", {})) or aid in policy["holds"])
        if not registered:
            continue
        # Tuning never changes concurrency, and a following roster handles departures itself.
        if field == "priority" or (field == "groups" and not policy.get("pilot", {}).get("auto_enroll")):
            account_tuning.Tuning.mark_hold(policy, aid)
            reason = "人工调档已核对，自动调参暂挂" if field == "priority" else "人工调整分组已核对，自动调参暂挂"
        else:
            reason = f"人工调整{label}已核对"
        policy["accounts"].setdefault(str(aid), {}).update(
            current=account_tuning.parameters(current), verified_at=time.time(), reason=reason)
    account_tuner.save(state, event=(entry["id"], event))
    with store.lock:
        names = store.group_names.copy()
    account_monitor.update_config(aid, priority=current["priority"], concurrency=current["concurrency"],
                                  groups=[str(names.get(str(gid)) or f"#{gid}") for gid in current["groups"]])
    if field == "groups":
        for runtime in (primary_tuning_runtime, *extra_tuning_runtimes.values()):
            runtime.roster_wakeup.set()
    return 200, {**result, "outcome": "acknowledged" if acknowledge else "confirmed"}


def site_change(payload):
    """Exactly one field per operation keeps every receipt unambiguous."""
    fields = set(payload) - {"action", "ref"}
    if len(fields) != 1:
        return None
    field = fields.pop()
    value = payload[field]
    if field == "priority" and type(value) is int and 0 <= value < 2**31:
        return field, value
    if field == "concurrency" and type(value) is int and 1 <= value <= 1000:
        return field, value
    if (field == "group_ids" and isinstance(value, list) and len(value) <= 100
            and all(type(gid) is int and 0 < gid < 2**53 for gid in value) and len(set(value)) == len(value)):
        return "groups", sorted(value)
    return None


def site_priority(aid, actor, payload):
    """Edit priority, concurrency or memberships for any account, inside or outside a tuning roster."""
    if not can_edit_site_priority(actor):
        return 403, {"error": "当前身份未启用全站人工优先级写入"}
    action = payload.get("action")
    fields = {"inspect": {"action"}, "verify": {"action", "operation_id"},
              "acknowledge": {"action", "operation_id", "ref"}}
    change = site_change(payload) if action == "change" and "ref" in payload else None
    if (not isinstance(action, str) or (change is None if action == "change" else set(payload) != fields.get(action))
            or any(not isinstance(payload[k], str) or not re.fullmatch("[0-9a-f]{32}", payload[k])
                   for k in ("operation_id", "ref") if k in payload)):
        return 400, {"error": "请求格式不正确。优先级须为非负整数，并发为 1 至 1000，分组须为有效 ID"}
    if change and change[0] != "priority" and not can_edit_site_config(actor):
        return 403, {"error": site_config_reason(actor)}
    with site_operation_lock(), tuning_write_lock, store.rotation.lock, schedule_journal.lock(aid):
        state = account_tuner.read()
        entries = state.setdefault("manual_priorities", {})
        entry = entries.get(str(aid))
        writer = Client(BASE_URL, SCHEDULING_API_KEY)
        reader = Client(BASE_URL, membership_key)
        try:
            full, current = priority_context(writer, reader, aid)
        except APIError as exc:
            if exc.status in (401, 403):
                return 403, {"error": "主站拒绝读取此账号，请核对调度密钥的 accounts.read 及分组范围"}
            raise
        ref = hmac.digest(WRITE_TOKEN.encode(), json.dumps(
            [aid, managed_state(current), entry and entry["id"]], sort_keys=True).encode(), "sha256").hex()[:32]
        result = {"id": aid, **managed_state(current), "ref": ref}
        if action == "inspect":
            if entry:
                field = entry.get("field", "priority")
                result.update(outcome="pending", operation_id=entry["id"], target_priority=entry["target"]["priority"],
                              pending_field=field, pending_target=entry["target"][field])
            elif can_edit_site_config(actor):
                result["group_choices"] = group_choices(reader, full.get("platform"))
            return 200, result
        if action in ("verify", "acknowledge"):
            if not entry or payload["operation_id"] != entry["id"] or (action == "acknowledge" and payload["ref"] != ref):
                return 409, {"error": "操作回执或主站状态已变化，请刷新核对"}
            return reconcile_site_priority(state, aid, entry, current, actor, action == "acknowledge")
        if entry:
            return 409, {"outcome": "pending", "error": "该账号有待核对的人工调整，请先读回原操作"}
        if payload["ref"] != ref:
            return 409, {"error": "主站优先级、并发、分组或接单状态已变化，请重新读取"}
        field, target = change
        if target == current[field]:
            return 200, {**result, "outcome": "verified"}
        store.rotation.ensure_storage()
        if reason := site_operation_conflict(state, aid):
            return 409, {"error": reason}
        body = {field: target}
        affected = current["groups"]
        if field == "groups":
            allowed = {row["id"] for row in group_choices(reader, full.get("platform"))}
            if unknown := sorted(set(target) - set(current["groups"]) - allowed):
                return 409, {"error": "分组不存在、已停用或平台不同：#" + "、#".join(map(str, unknown))}
            affected = sorted(set(current["groups"]) - set(target))
            body = {"group_ids": ordered_groups(full, target)}
        reducing = bool(affected) and (field == "groups" or (field == "priority" and target > current["priority"]))
        if reducing and current["schedulable"] and candidate_available(full, None, time.time()):
            backend = TuningBackend(reader, {}, reader)
            backend.excluded_backups = pause_backup_exclusions(state, time.time(), include_inactive=True)
            minimum = max(2, MIN_GROUP_MODEL_CAPACITY) if field == "priority" else MIN_GROUP_MODEL_CAPACITY
            if not backend.backups(aid, dict(full, group_ids=affected), minimum=minimum,
                                   group_minima=dict.fromkeys(affected, MIN_GROUP_CAPACITY)):
                return 409, {"error": "无法确认受影响分组和模型有足够的健康备用账号，"
                             + ("未降低优先级" if field == "priority" else "未移出分组 #" + "、#".join(map(str, affected)))}
            fresh, observed = priority_context(writer, reader, aid)
            if (managed_state(observed) != managed_state(current) or not explicit_models(fresh)
                    or fresh["credentials"]["model_mapping"] != full["credentials"]["model_mapping"]):
                return 409, {"error": "容量核对期间账号状态或模型已变化，请重新核对"}
        entry = {"id": secrets.token_hex(16), "at": time.time(), "actor": redact_text(actor), "previous": current,
                 "target": dict(current, **{field: target}), "field": field}
        entries[str(aid)] = entry
        account_tuner.save(state)
        rejected = False
        try:
            writer.put(account_tuning.ACCOUNT_PATH + str(aid), body)
        except APIError as exc:
            if exc.status in (401, 403, 404):
                del entries[str(aid)]
                account_tuner.save(state)
                permission = "accounts.groups" if field == "groups" else "accounts.schedule"
                return 403, {"error": f"主站拒绝调整此账号，请核对 {permission} 及分组范围"}
            if exc.status == 429:
                # Sub2API applies its rate limit before the handler runs, so nothing was written.
                del entries[str(aid)]
                account_tuner.save(state)
                return 409, {"outcome": "rejected", "error": "主站限流，本次调整未执行，请稍后重试"}
            rejected = type(exc.status) is int and 400 <= exc.status < 500 and exc.status != 408
        try:
            _, actual = priority_context(writer, reader, aid)
        except (APIError, HTTPException, OSError):
            return 502, {"outcome": "pending", "operation_id": entry["id"], "error": "写入结果待核对，请查询回执"}
        if rejected and managed_state(actual) == managed_state(current):
            # A definitive refusal that changed nothing must not leave a receipt blocking the account.
            del entries[str(aid)]
            account_tuner.save(state)
            return 409, {"outcome": "rejected", "error": "主站拒绝了本次调整，账号未变化"}
        return reconcile_site_priority(state, aid, entry, actual, actor, False)


def hold_tuning(aid, actor, payload):
    """Leave the account serving traffic and only stop automatic changes to it."""
    if payload:
        return 400, {"error": "请求格式不正确"}
    if not named_tuning_operator(actor) or aid not in registered_accounts():
        return 403, {"error": "账号不在自动调参名单，或当前操作员未获授权"}
    with site_operation_lock(), tuning_write_lock:
        state = active_tuner().read()
        node = state.get("event_policy", {}).get(str(aid), {})
        if "intent" in node or "rest" in node or state.get("trial"):
            return 409, {"error": "该账号正在静置或有调参写入待核对，请先处理"}
        if aid in state["holds"] and aid not in state.get("schedule_holds", ()):
            return 200, {"held": True}
        account_tuning.Tuning.mark_hold(state, aid)
        state["accounts"].setdefault(str(aid), {}).update(reason="人工暂挂自动调参", verified_at=time.time())
        active_tuner().save(state)
    print(json.dumps({"action": "tuning_hold", "at": now(), "operator": redact_text(actor), "account_id": aid},
                     ensure_ascii=False), flush=True)
    return 200, {"held": True}


def save_manual_rest(state, aid, entry, *, completed=None, actor=None):
    rests = state.setdefault("manual_rests", {})
    if completed:
        del rests[str(aid)]
        event = {"kind": "manual_rest", "action": completed, "at": time.time(), "account_id": str(aid),
                 "actor": entry["actor"], "reviewer": redact_text(actor), "reason": entry["reason"],
                 "until": entry["until"], "groups": entry["groups"]}
        if "group_id" in entry:
            event["group_id"] = entry["group_id"]
        account_tuner.save(state, event=(entry["id"], event))
    else:
        rests[str(aid)] = entry
        account_tuner.save(state)


def revalidate_manual_rest(aid, row, snapshot, desired):
    # The schedule lock only serializes Monitor writes. Check the operator's
    # original snapshot again after capacity checks and before recording intent.
    previous, expected = snapshot
    fresh, current = priority_context(Client(BASE_URL, SCHEDULING_API_KEY), Client(BASE_URL, membership_key), aid)
    if (managed_state(current) != managed_state(expected)
            or any(k in row and row[k] != expected[k] for k in ("priority", "concurrency"))
            or (("groups" in row or "group_ids" in row) and sorted(group_ids_for(row)) != expected["groups"])
            or any(fresh.get(k) != previous.get(k) for k in ("platform", "type", "status"))):
        raise RotationConflict("定时停调核对期间账号状态已变化，未更改接单状态，请重新核对")
    if desired:
        if not candidate_available(dict(fresh, schedulable=True), None, time.time()):
            raise CapacityDeferred("账号暂不可接单，稍后重新核对")
    elif current["groups"] and (not explicit_models(fresh)
                                or fresh["credentials"]["model_mapping"] != previous["credentials"]["model_mapping"]):
        raise RotationConflict("定时停调核对期间账号模型已变化，本次未暂停")


def temporarily_limited(row, current):
    """Rate limits and cooldowns end by themselves. Expiry, errors and unreadable deadlines do not."""
    limits = {field: row.get(field) for field in ("rate_limit_reset_at", "overload_until", "temp_unschedulable_until")}
    return (not candidate_available(row, None, current)
            and all(not value or parse_time(value) is not None for value in limits.values())
            and candidate_available({**row, **dict.fromkeys(limits)}, None, current))


def confirm_manual_rest(state, aid, entry, current):
    """Start the timer only after reading back a pause that is known to have been applied."""
    before = entry.pop("before")
    if (not current["schedulable"] and current["updated_at"] != before["updated_at"]
            and parse_time(current["updated_at"]) is not None
            and all(current[k] == before[k] for k in ("groups", "priority", "concurrency"))):
        entry.update(phase="resting", paused=current)
    else:
        entry["phase"] = "review"
    save_manual_rest(state, aid, entry)
    return entry["phase"] == "resting"


def restore_manual_rest(state, aid, entry, full, current, actor):
    if "group_id" in entry:
        entry["phase"] = "review"
        save_manual_rest(state, aid, entry)
        return 409, {"error": "这笔旧单组记录请在 Sub2API 核对回组后结案"}
    if (unchanged_since_pause(entry.get("paused"), current)
            and temporarily_limited(dict(full, schedulable=True), time.time())):
        return 409, {"error": "账号仍在限流或冷却，未恢复接单。到期后会自动重试"}
    if (not unchanged_since_pause(entry.get("paused"), current) or full.get("status") != "active"
            or not candidate_available(dict(full, schedulable=True), None, time.time())):
        entry["phase"] = "review"
        save_manual_rest(state, aid, entry)
        return 409, {"error": "账号状态已变化或暂不可接单，请在主站核对后结束定时停调记录"}
    entry.update(phase="resuming", schedule_id=secrets.token_hex(16))
    save_manual_rest(state, aid, entry)
    code, result = _account_schedule(aid, actor, expected=False, desired=True,
                                     operation_id=entry["schedule_id"], rest_snapshot=(full, current))
    # "unavailable" means the schedule ledger failed before an intent was saved. Nothing was sent.
    if result.get("outcome") in ("not_sent", "unavailable", "conflict", "rejected"):
        # A failed read or an explicit backoff changed nothing. Keep the rest so the next cycle retries.
        retry = (result["outcome"] in ("not_sent", "unavailable") and code >= 500
                 or result["outcome"] == "rejected" and code == 429)
        entry["phase"] = "resting" if retry else "review"
        save_manual_rest(account_tuner.read(), aid, entry)
        return code, result
    if code == 200 and result.get("outcome") == "confirmed":
        save_manual_rest(account_tuner.read(), aid, entry, completed="restored", actor=actor)
        return 200, {"outcome": "restored"}
    return code if code != 200 else 409, {"error": "恢复结果待核对，请读取主站后结案；系统不会重复提交"}


def manual_rest(aid, actor, payload):
    if not can_control_manual_rest(actor):
        return 403, {"error": "当前身份未启用定时停调"}
    action = payload.get("action")
    fields = {"inspect": {"action"}, "start": {"action", "ref", "minutes", "reason"},
              "restore": {"action", "ref"}, "close": {"action", "ref"}}
    if action == "start" and "group_id" in payload:
        return 409, {"error": "当前主站无法安全执行共享账号单组退回，请使用账号定时停调或在主站处理"}
    if (not isinstance(action, str) or set(payload) != fields.get(action)
            or ("ref" in payload and (not isinstance(payload["ref"], str)
                                      or not re.fullmatch("[0-9a-f]{32}", payload["ref"])))
            or (action == "start" and (type(payload["minutes"]) is not int or not 1 <= payload["minutes"] <= 1440
                                       or not isinstance(payload["reason"], str)
                                       or not 1 <= len(payload["reason"].strip()) <= 120))):
        return 400, {"error": "请填写 1 至 1440 分钟和 1 至 120 字的停调原因"}
    with site_operation_lock(), tuning_write_lock, store.rotation.lock:
        state = account_tuner.read()
        entry = state.get("manual_rests", {}).get(str(aid))
        writer = Client(BASE_URL, SCHEDULING_API_KEY)
        reader = Client(BASE_URL, membership_key)
        full, current = priority_context(writer, reader, aid)
        ref = hmac.digest(WRITE_TOKEN.encode(), json.dumps(
            [aid, managed_state(current), entry], sort_keys=True).encode(),
            "sha256").hex()[:32]
        if action == "inspect":
            rest = {k: entry[k] for k in ("phase", "until", "reason", "groups")} if entry else None
            if rest and "group_id" in entry:
                rest["group_id"] = entry["group_id"]
            return 200, {"ref": ref, "rest": rest, "schedulable": current["schedulable"],
                         "groups": current["groups"], "group_rest_enabled": False}
        if payload["ref"] != ref:
            return 409, {"error": "主站状态或记录已变化，请重新读取"}
        if action == "restore":
            if not entry or entry["phase"] != "resting":
                return 409, {"error": "现有记录需人工核对，暂不能恢复接单"}
            return restore_manual_rest(state, aid, entry, full, current, actor)
        if action == "close":
            if not entry:
                return 409, {"error": "没有可结案的定时停调记录"}
            if pending := schedule_journal.pending(aid):
                if pending["id"] != entry.get("schedule_id"):
                    return 409, {"error": "存在其他待核对的调度回执，请先核对"}
                code, reply = _account_schedule(aid, actor, acknowledge=pending["id"], rest_snapshot=(full, current))
                if code != 200 or reply.get("outcome") != "verified":
                    return 409, {"error": "调度回执尚未确认，请重新核对"}
            save_manual_rest(account_tuner.read(), aid, entry, completed="closed", actor=actor)
            return 200, {"outcome": "closed"}
        store.rotation.ensure_storage()
        if entry:
            return 409, {"error": "账号已有定时停调记录，请先恢复或结案"}
        if not current["schedulable"]:
            return 409, {"error": "账号调度已经关闭，无需定时停调"}
        if parse_time(current["updated_at"]) is None:
            return 409, {"error": "主站未提供账号更新时间，无法确认停调结果"}
        if reason := site_operation_conflict(state, aid):
            return 409, {"error": reason}
        if current["groups"]:
            backend = TuningBackend(reader, {}, reader)
            backend.excluded_backups = pause_backup_exclusions(state, time.time())
            if not backend.backups(aid, full, group_minima=dict.fromkeys(current["groups"], MIN_GROUP_CAPACITY)):
                return 409, {"error": "无法确认全部受影响分组及模型的健康备用容量，本次未暂停"}
            fresh, observed = priority_context(writer, reader, aid)
            if (managed_state(observed) != managed_state(current) or not explicit_models(fresh)
                    or fresh["credentials"]["model_mapping"] != full["credentials"]["model_mapping"]):
                return 409, {"error": "容量核对期间账号状态或模型已变化，请重新核对"}
        nonce = secrets.token_hex(16)
        entry = {"id": nonce, "schedule_id": nonce, "phase": "pausing", "actor": redact_text(actor),
                 "reason": redact_text(payload["reason"].strip()), "until": time.time() + 60 * payload["minutes"], "duration_seconds": 60 * payload["minutes"],
                 "groups": current["groups"]}
        save_manual_rest(state, aid, entry)
        code, result = _account_schedule(aid, actor, expected=True, desired=False, operation_id=nonce,
                                         rest_snapshot=(full, current))
        if result.get("outcome") in ("not_sent", "unavailable", "conflict", "rejected"):
            save_manual_rest(account_tuner.read(), aid, entry, completed="rejected", actor=actor)
            return code, result
        if code == 200 and result.get("outcome") == "confirmed":
            # Persist the confirmed pause first. A failed readback is finished by the next cycle.
            entry.update(before=current, until=time.time() + entry["duration_seconds"])
            save_manual_rest(account_tuner.read(), aid, entry)
            try:
                _, paused = priority_context(writer, reader, aid)
            except (APIError, HTTPException, OSError):
                return 502, {"error": "账号已暂停接单，恢复计时还在核对，系统会自动重试，请稍后重新读取"}
            if confirm_manual_rest(account_tuner.read(), aid, entry, paused):
                return 200, {"outcome": "resting", "until": entry["until"]}
        return 502, {"error": "暂停结果待核对，定时恢复未启动，请确认写入结束后结案"}


def manual_rest_cycle(stamp):
    with tuning_write_lock:
        rests = account_tuner.read().get("manual_rests", {})
    for key, observed in rests.items():
        confirming = observed["phase"] == "pausing" and "before" in observed
        if not confirming and (observed["phase"] != "resting" or observed["until"] > stamp):
            continue
        try:
            with account_tuner.ledger._account_lock("event-policy"), tuning_write_lock, store.rotation.lock:
                state = account_tuner.read()
                entry = state.get("manual_rests", {}).get(key)
                if entry != observed or not can_control_manual_rest(entry["actor"]):
                    continue
                writer = Client(BASE_URL, SCHEDULING_API_KEY)
                reader = Client(BASE_URL, membership_key)
                full, current = priority_context(writer, reader, int(key))
                if confirming:
                    confirm_manual_rest(state, int(key), entry, current)
                    continue
                restore_manual_rest(state, int(key), entry, full, current, entry["actor"])
        except (APIError, HTTPException, *account_monitor.CARD_STORE_ERRORS):
            continue


def manual_rest_loop():
    while True:
        try:
            manual_rest_cycle(time.time())
        except (*account_monitor.CARD_STORE_ERRORS, ValueError):
            print("定时停调记录暂不可读，等待下轮核对", flush=True)
        time.sleep(POLL_SECONDS)


def group_candidates(client, group, *, operating=False):
    """Never use a clipped directory as a roster. Filter only after counting each ID."""
    seen = set()
    live = set()
    total = None
    for page in range(1, MAX_API_PAGES + 1):
        result = client.get("/api/v1/admin/accounts", {
            "group": str(group), "page": str(page), "page_size": "100", "platform": "openai", "type": "oauth"})
        meta = page_meta(result)
        items = unwrap(result).get("items")
        if total is None:
            total = meta.get("total")
        if (total is None or total < 0 or meta.get("total") != total or meta.get("page") != page
                or not isinstance(items, list) or (not items and total)):
            raise APIError("分组目录不完整")
        for item in items:
            aid = item.get("id") if isinstance(item, dict) else None
            if not account_policy.positive(aid) or aid in seen or group not in group_ids_for(item):
                raise APIError("分组目录发生变化")
            seen.add(aid)
            if operating:
                if not isinstance(item.get("status"), str) or type(item.get("schedulable")) is not bool:
                    raise ScopeReadError("分组目录缺少账号状态或调度标记，未变更名单")
                if item["status"] == "active" and item["schedulable"]:
                    live.add(aid)
        if len(seen) == total:
            if meta.get("pages", page) > page:
                raise APIError("分组目录页数不一致")
            return sorted(live if operating else seen)
        if len(seen) > total or page >= meta.get("pages", MAX_API_PAGES):
            break
    raise APIError("分组目录未读完")


scope_slots = threading.BoundedSemaphore(1)
ROSTER_INTERVAL = 60


def production_candidates(backend, group):
    """Compare IDs only. Never expose or enroll an account hidden from the restricted writer."""
    source = "调参身份"
    try:
        scoped = group_candidates(backend.client, group, operating=True)
        source = "完整成员"
        full = group_candidates(backend.membership_reader, group, operating=True)
    except APIError as exc:
        code = f"（HTTP {exc.status}）" if type(exc.status) is int else ""
        raise ScopeReadError(f"{source}分组目录读取失败{code}，未变更名单", status=exc.status) from None
    if scoped != full:
        raise ScopeReadError("调参身份与完整成员读取到的投产名单不一致，请核对权限或稍后重试")
    if any(i >= 2**53 for i in scoped):
        raise ScopeReadError("名单含浏览器无法准确表示的账号 ID，未变更名单")
    return scoped


def eligible_subset(backend, group, candidates, holds):
    runtime = tuning_context.get()

    def check(aid):
        return aid not in holds and runtime.run(lambda: eligible_member(backend, aid, group))

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [aid for aid, ok in zip(candidates, pool.map(check, candidates)) if ok]


def exclusion_reason(backend, aid, group, state):
    """Explain a decision already made by eligible_member. Never used to admit an account."""
    if aid in state["holds"]:
        return "人工暂挂，需先恢复自动调参"
    root = account_tuner.read()
    if schedule_journal.pending(aid):
        return "调度开关回执待核对"
    if str(aid) in root.get("manual_priorities", {}):
        return "人工调整待核对"
    if str(aid) in root.get("manual_rests", {}):
        return "定时停调中"
    if account_has_tuning_operation(root, aid, skip_current=True):
        return "其他调参分组正在处理"
    with store.rotation.lock:
        if any(str(e["account_id"]) == str(aid) and e["status"] != "ready" for e in store.rotation.entries.values()):
            return "旧版静置记录待处理"
    try:
        full = read_account(backend.membership_reader, str(aid))
    except APIError:
        return "账号详情暂不可读"
    groups, params, stamp = sorted(group_ids_for(full)), account_tuning.parameters(full), backend.now()
    if groups != [group]:
        return ("同时属于分组 #" + "、#".join(str(g) for g in groups if g != group)) if group in groups else "已离开本组"
    if full.get("status") != "active" or full.get("schedulable") is not True:
        return "主站状态异常或调度已关闭"
    if not params:
        return "并发或优先级缺失"
    if not 1 <= params["priority"] <= 4:
        return f"优先级 {params['priority']} 不在 1 至 4"
    if not explicit_models(full):
        return "未配置明确的模型映射"
    if any(isinstance(link, dict) and link.get("priority") != 1 for link in full.get("account_groups") or []):
        return "分组内排序不是 1"
    if not candidate_available(full, None, stamp):
        return "限流、过载冷却或已到期"
    if not all(candidate_available(full, model, stamp) for model in explicit_models(full)):
        return "部分模型正在限流"
    return "核对期间状态已变化，请重新核对"


def carried_rests(state, group):
    """Confirmed rests keep their owner and deadline. None means one cannot be carried safely."""
    pilot, carried = state.get("pilot", {}), {}
    for key, node in state.get("event_policy", {}).items():
        if "intent" in node:
            return None
        if "rest" not in node:
            continue
        aid = int(key)
        if (pilot.get("group") != group or pilot.get("writer") != writer_ref() or aid not in selected_accounts(pilot)
                or not (whole_group_tuning() or aid in TUNING_ACCOUNTS) or node["rest"].get("groups") != [group]):
            return None
        carried[aid] = node
    return carried


def full_scope(group, version, actor, key_ref, requested=None, rules=None, *, auto_enroll=False, explain=False):
    """Preview or atomically start the exact current eligible set. No account mutations."""
    if auto_enroll and (not whole_group_tuning() or not can_control_tuning(actor)):
        return "新增投产账号自动纳入需要整组授权及具名操作员", {}

    def ready(state):
        return (tuning_groups() == {group} and key_ref and key_ref == writer_ref()
                and state.get("control_version", 0) == version
                and (not state.get("pilot") or state.get("paused") is True)
                and not state.get("pilot", {}).get("checking")
                and not state["trial"] and carried_rests(state, group) is not None)

    with tuning_write_lock, store.rotation.lock:
        state = active_tuner().read()
        if not ready(state):
            return "请核对授权、暂停策略并结清待核对操作后刷新", {}
        store.rotation.ensure_storage()
        revision = store.rotation.schedule_revision, store.rotation.file_signature
    backend = EventBackend()
    candidates = production_candidates(backend, group) if whole_group_tuning() else sorted(TUNING_ACCOUNTS)
    if any(i >= 2**53 for i in candidates):
        return "名单含浏览器无法准确表示的账号 ID，未开启", {}

    # Fail the whole preview on a read failure. Never silently shrink a requested rollout.
    allowed = eligible_subset(backend, group, candidates, state["holds"])
    if requested is not None:
        if policy_flags(state).get("tps") and "tps" not in rules:
            return "请刷新页面并确认 TPS 开关", {}
        if (not allowed or requested != allowed or not all(account_policy.positive(i) for i in requested)):
            return "可用名单已变化或没有符合条件的账号，请重新核对全部账号", {}
        if rules["breaker"]:
            end = int(time.time()) - account_policy.LAG
            policy_logs(dict.fromkeys(allowed, end-60), end)

    with tuning_write_lock, store.rotation.lock:
        live = active_tuner().read()
        store.rotation.ensure_storage()
        if (not ready(live) or live.get("pilot") != state.get("pilot") or live["holds"] != state["holds"]
                or carried_rests(live, group) != carried_rests(state, group)
                or revision != (store.rotation.schedule_revision, store.rotation.file_signature)):
            return "核对期间调度、名单或授权已变化，请重新核对", {}
        carried = carried_rests(live, group)
        if requested is None:
            excluded = sorted(set(candidates) - set(allowed) - set(carried))
            result = {"eligible": allowed, "excluded": excluded}
        else:
            members = sorted(set(allowed) | set(carried))
            stamp = time.time()
            # RC6 requires id to be a member for ledger handoff. It is never probed or used as consent.
            live.update(paused=False, control_version=version+1, rules=rules,
                        roster_recheck=[],
                        pilot=dict(id=allowed[0], group=group, writer=key_ref, members=members, confirmed_at=stamp),
                        event_policy={**{str(i): account_policy.fresh(stamp) for i in allowed},
                                      **{str(i): dict(node, policy=TUNING_POLICY) for i, node in carried.items()}})
            for aid in allowed:
                summary = live["accounts"].get(str(aid), {})
                for field in ("reason", "waiting_503", "score", "rest_until", "slow_count", "watch_until"):
                    summary.pop(field, None)
            event = dict(kind="start", at=stamp, actor=redact_text(actor), group=group, members=members,
                         count=len(members), version=version+1, rules=rules)
            if auto_enroll:
                live["pilot"].update(auto_enroll=True, approved_by=actor)
                event["auto_enroll"] = True
            active_tuner().save(live, event=(secrets.token_hex(16), event))
            tuning_context.get().roster_status = {"checked": stamp, "operating": len(candidates), "excluded": len(candidates)-len(allowed)}
            tuning_context.get().status = {"last_evaluated_at": None, "error": "", "waiting": "等待完整采样"}
            tuning_context.get().wakeup.set()
            return "", {}
    if explain:
        result.update(resting=sorted(carried),
                      excluded_reasons={str(aid): exclusion_reason(backend, aid, group, state) for aid in excluded})
    return "", result


def follows_group(pilot):
    """A configuration change alone must never expand an old snapshot or a pilot."""
    return bool(pilot.get("auto_enroll") is True and whole_group_tuning() and pilot.get("confirmed_at")
                and not pilot.get("checking") and can_control_tuning(pilot.get("approved_by"))
                and tuning_groups() == {pilot.get("group")} and writer_ref() and pilot.get("writer") == writer_ref()
                and (selected_accounts(pilot) or (pilot.get("members") == [] and "id" not in pilot)))


def protected_members(state):
    # A removed account disappears from the directory until its return is confirmed.
    return {int(k) for k, node in state["event_policy"].items() if "rest" in node or "intent" in node}


def sync_roster():
    """Only the roster changes here. Do not serialize the recovery loop behind network I/O."""
    with tuning_write_lock, store.rotation.lock:
        state = active_tuner().read()
        pilot = state.get("pilot", {})
        if state.get("paused") is not False or state["trial"] or not follows_group(pilot):
            return
        version = state["control_version"]
        group = pilot["group"]
        previous = set(selected_accounts(pilot))
        protected = protected_members(state)
        if not protected <= previous:
            raise ScopeReadError("存在名单外的静置或回执，请人工核对")
        store.rotation.ensure_storage()
        revision = store.rotation.schedule_revision, store.rotation.file_signature

    backend = EventBackend()
    try:
        operating = set(production_candidates(backend, group))
    except (APIError, ScopeReadError, OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException):
        with tuning_write_lock:
            live = active_tuner().read()
            if live.get("control_version") == version and live.get("pilot") == pilot:
                unknown = sorted(previous - protected)
                if live.get("roster_recheck", []) != unknown:
                    live.update(roster_recheck=unknown, control_version=version+1)
                    active_tuner().save(live)
        raise
    # Shared accounts lose eligibility, but existing recovery duties keep their owner.
    retained, uncertain = set(), set()
    for aid in sorted(previous & operating):
        if aid in protected:
            retained.add(aid)
            continue
        try:
            if group_ids_for(read_account(backend.membership_reader, str(aid))) == [group]:
                retained.add(aid)
        except (APIError, ScopeReadError, OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException):
            retained.add(aid)
            uncertain.add(aid)
    added_error = None
    try:
        added = eligible_subset(backend, group, sorted(operating - previous), state["holds"])
    except (APIError, ScopeReadError, OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException) as exc:
        added = []  # Keep confirmed exclusions when a prospective member is unreadable.
        added_error = exc
    members = sorted(retained | protected | set(added))
    removed = sorted(previous - set(members))
    with tuning_write_lock, store.rotation.lock:
        live = active_tuner().read()
        store.rotation.ensure_storage()
        if (live.get("paused") is not False or live.get("control_version") != version or live["trial"]
                or live.get("pilot") != pilot or not follows_group(pilot) or live["holds"] != state["holds"]
                or protected_members(live) != protected
                or revision != (store.rotation.schedule_revision, store.rotation.file_signature)):
            return
        stamp = time.time()
        renewed = set(live.get("roster_recheck", [])) & retained - uncertain - protected
        if added or removed or renewed or live.get("roster_recheck", []) != sorted(uncertain):
            live["roster_recheck"] = sorted(uncertain)
            for aid in removed:
                del live["event_policy"][str(aid)]
            for aid in set(added) | renewed:
                # No sample, queued signal or cursor from before enrollment is actionable.
                account_policy.stage(live, aid, account_policy.fresh(stamp), "已自动纳入投产名单")
            bound = live["pilot"]
            bound["members"] = members
            if members:
                bound["id"] = members[0]
            else:
                bound.pop("id", None)
            live["control_version"] = version + 1
            event = dict(kind="scope", action="sync", actor="系统自动同步", group=group, at=stamp,
                         version=version+1, count=len(members), members=members, added=added, removed=removed)
            active_tuner().save(live, event=(secrets.token_hex(16), event))
            tuning_context.get().wakeup.set()
        tuning_context.get().roster_status = dict(checked=stamp, operating=len(operating), excluded=len(operating-set(members)))
        if uncertain:
            tuning_context.get().roster_status["error"] = "部分账号成员关系待读回，已暂停这些账号的新调参"
    if added_error:
        raise added_error


def roster_loop():
    while True:
        tuning_context.get().roster_wakeup.clear()
        try:
            sync_roster()
        except (RuntimeError, *account_monitor.CARD_STORE_ERRORS, KeyError, ValueError, TypeError,
                AttributeError, EOFError, HTTPException) as exc:
            reason = str(exc) if isinstance(exc, ScopeReadError) else "投产名单同步失败，保留原名单，下轮重试"
            tuning_context.get().roster_status = {**tuning_context.get().roster_status, "error": reason}
        tuning_context.get().roster_wakeup.wait(ROSTER_INTERVAL)


def change_rules(group, version, actor, key_ref, members, rules):
    """Pause new actions without interrupting pending receipts or timed returns."""
    with tuning_write_lock:
        state = active_tuner().read()
        pilot = state.get("pilot", {})
        if (state.get("control_version", 0) != version or not scope_confirmed(pilot)
                or pilot.get("checking") or group != pilot.get("group") or key_ref != writer_ref()
                or not all(account_policy.positive(i) for i in members)
                or tuple(members) != selected_accounts(pilot) or not set(members) <= registered_accounts(state)
                or not (pilot_matches(pilot, members[0]) if members else follows_group(pilot))):
            return "策略、名单或授权已变化，请刷新后重试"
        previous = policy_flags(state)
        if previous.get("tps") and "tps" not in rules:
            return "请刷新页面并确认 TPS 开关"
        if {"tps": False, **rules} == {"tps": False, **previous}:
            return "开关未变化"
        stamp = time.time()
        for aid in members:
            key = str(aid)
            node = state["event_policy"][key]
            summary = state["accounts"].get(key, {})
            if previous["breaker"] != rules["breaker"]:
                node["breaker_since"] = stamp
                node.pop("deferred", None)
                if summary.pop("waiting_503", False):
                    summary.pop("reason", None)
            for flag in ("ttft", "tps"):
                if previous.get(flag, False) != rules.get(flag, False):
                    node[flag + "_since"] = stamp
                    if flag == "tps":
                        node.pop("tps_slow_at", None)
                    node.pop("score", None)
                    summary.pop("score", None)
        state.update(rules=rules, control_version=version+1)
        # Use the existing scope audit schema so a rules edit does not block a subsequent release.
        event = dict(kind="scope", action="rules", count=len(members), at=stamp, actor=redact_text(actor),
                     group=group, members=members,
                     version=version+1, rules=rules, previous_rules=previous)
        active_tuner().save(state, event=(secrets.token_hex(16), event))
        tuning_context.get().status = {"last_evaluated_at": None, "error": "", "waiting": "已暂停" if state.get("paused") else "等待采样"}
        tuning_context.get().wakeup.set()
        return ""


def rollout(aid, group, version, actor, requested=None):
    """Preview or save an explicit scope while paused. Never mutates upstream."""
    def ready(state):
        pilot = state.get("pilot", {})
        return (pilot.get("id") == aid and pilot.get("group") == group and pilot_matches(pilot, aid)
                and pilot.get("verified_at") and not pilot.get("checking")
                and state.get("paused") is True and state.get("control_version") == version
                and not state["trial"] and not account_policy.active(state)
                and aid not in state["holds"])

    with tuning_write_lock:
        state = active_tuner().read()
        if not ready(state):
            return "须先暂停已核验的试点并结清离组和待核对操作", []
        original = state["pilot"]
        if requested is not None and (not isinstance(requested, list) or not requested
                or any(not account_policy.positive(i) for i in requested)
                or requested != sorted(set(requested)) or aid not in requested
                or not set(requested) <= TUNING_ACCOUNTS):
            return "名单无效或超出登记范围", []
        current = selected_accounts(original)
        if requested is not None and requested != [aid] and not set(current) <= set(requested):
            return "不能部分替换原名单，请使用全量核对", []
    candidates = sorted(TUNING_ACCOUNTS) if requested is None else requested
    allowed = []
    backend = EventBackend()
    for candidate in candidates:
        if candidate in state["holds"]:
            continue
        try:
            with store.rotation.lock:
                if eligible_member(backend, candidate, group):
                    allowed.append(candidate)
        except APIError:
            # Membership or permissions cannot be established for this account.
            continue
    with tuning_write_lock:
        live = active_tuner().read()
        if (not ready(live) or live["pilot"] != original or set(allowed).intersection(live["holds"])
                or aid not in allowed):
            return "试点状态变化或原核验账号暂不可用，请刷新", []
        if requested is None:
            return "", allowed
        if requested != allowed or tuple(allowed) == selected_accounts(original):
            return "名单未变或有账号已不符合条件，请重新检查", []
        stamp = time.time()
        for member in allowed:
            live["event_policy"].setdefault(str(member), account_policy.fresh(stamp))
        live["pilot"]["members"] = allowed
        live["control_version"] += 1
        event = dict(kind="scope", at=stamp, actor=redact_text(actor), count=len(allowed),
                     group=group, version=version+1, members=allowed)
        active_tuner().save(live, event=(secrets.token_hex(16), event))
        tuning_context.get().wakeup.set()
        return "", allowed


def policy_logs(cursors, end, *, cancel=None, checkpoint=None, required=()):
    base, key = account_monitor._config()
    reader = account_monitor._DailyOverloadReader(account_monitor._opener(), base, key, cancel=cancel,
                                                 checkpoint=checkpoint)
    start = min(cursors.values()) - account_policy.OVERLAP
    missing = {f"{account_policy.ERRORS}/{row_id}" for row_id in required}

    def read(path, params=None):
        result = reader.get(path, params)
        missing.discard(path)
        return result

    try:
        events = account_policy.collect(read, start, end, cursors, tuning_groups())
    except account_policy.IncompleteSample as exc:
        exc.missing_count = len(missing)
        raise
    if missing:
        raise account_policy.IncompleteSample({}, events, len(missing))
    return events


def tuning_health():
    health = {**tuning_context.get().status, "overdue_count": None, "oldest_overdue_seconds": None,
              "unconfirmed_count": None, "overdue_reasons": {}, "recovery_error": ""}
    if not TUNING_READY:
        return health
    try:
        current = time.time()
        state = active_tuner().read()
        nodes = state.get("event_policy", {})
        overdue = [(int(aid), node) for aid, node in nodes.items()
                   if "rest" in node and node["rest"]["until"] <= current]
        health["unconfirmed_count"] = sum("intent" in node for node in nodes.values())
        oldest = min((node["rest"]["until"] for _, node in overdue), default=None)
        health.update(overdue_count=len(overdue), oldest_overdue_seconds=max(0, int(current - oldest))
                      if oldest is not None else 0)
    except (*account_monitor.CARD_STORE_ERRORS, AttributeError, TypeError, ValueError, KeyError, OverflowError):
        health.update(recovery_error="调参恢复账本暂不可读", overdue_count=None,
                      oldest_overdue_seconds=None, unconfirmed_count=None)
        return health

    pilot = state.get("pilot", {})
    paused = state.get("paused", False) and not pilot.get("checking")
    health["recovery_mode"] = ("paused" if paused else "active" if any(policy_flags(state).values())
                               else "recovery_only")
    owner, version, failures = tuning_context.get().recovery_failures
    in_scope = policy_control_available() and (scope_confirmed(pilot) or pilot.get("checking"))
    reasons = Counter()
    for aid, node in overdue:
        if paused:
            reason = "paused"
        elif aid in state["holds"] and not account_policy.schedule_only_rest(state, aid, node):
            reason = "held"
        elif not in_scope or not pilot_matches(pilot, aid) or state["trial"]:
            reason = "authorization_or_scope"
        elif "intent" in node:
            reason = "unconfirmed"
        elif (owner is active_tuner() and version == state["control_version"]
              and failures.get(aid, {}).get("until") == node["rest"]["until"]):
            reason = "restore_failed"
        else:
            reason = "waiting_for_restore"
        reasons[reason] += 1
    health["overdue_reasons"] = dict(reasons)
    for field in ("breaker_gap", "last_breaker_gap"):
        gap = state.get(field)
        if gap:
            health[field] = {key: gap[key] for key in ("start", "end", "first_seen_at", "confirmed_hits")}
    if "breaker_gap" in health:
        owner, first_seen, retry = tuning_context.get().breaker_retry
        retry = retry if owner is active_tuner() and first_seen == state["breaker_gap"]["first_seen_at"] else {}
        health["breaker_gap"].update(retry, reason="incomplete_upstream_attempts",
                                     scope="whole_sampled_group", truncated_count=len(state["breaker_gap"]["rows"]))
    if "last_breaker_gap" in health:
        health["last_breaker_gap"].update(reason="outside_backfill", scope="whole_sampled_group")
    return health


def policy_scores(nodes, group, stamp):
    # Read only a fully backfilled, recently synchronized local usage snapshot.
    # Collection/validation of 503s and due returns never depends on this feed.
    end = int(stamp // 60) * 60 - 60
    due = {aid: node for aid, node in nodes.items()
           if node.get("score", {}).get("at", 0) < end and node["since"] < end}
    if not due:
        return {}
    with store.lock:
        usage = store.value["sources"]["usage"]
        logs = store.value["usage_logs"]
        if (usage.get("state") != "ok" or store.value["usage_history"].get("state") != "ok"
                or store.source_cursors.get("usage", 0) < end):
            return {}
    return account_policy.assess(logs, due, group, end)


def finish_probe(state, backend, aid):
    # Recovery is part of the explicitly requested round trip, not automatic tuning.
    for _ in range(2):
        if not state["pilot"]["checking"]:
            return "" if state["pilot"].get("verified_at") else "核验未通过，请核对主站参数"
        node = state["event_policy"][str(aid)]
        if not ("rest" in node or "intent" in node):
            return "缺少核验记录，已停止"
        error = account_policy.process(active_tuner(), state, backend, aid, (), 0, tuning_groups())
        if error:
            return error
    return "" if state["pilot"].get("verified_at") else "核验待回读，请核对日志"


def verify_pilot(aid, group, version, actor):
    if tuning_context.get().group is not None or not writer_ref() or aid not in TUNING_ACCOUNTS or tuning_groups() != {group}:
        return "仅可核验已登记的单个分组和账号"

    def blocked(state):
        pilot = state.get("pilot", {})
        return (version != state.get("control_version", 0) or state["trial"] or account_policy.active(state)
                or pilot.get("confirmed_at") or pilot.get("checking") or (pilot and not state.get("paused")) or aid in state["holds"]
                or (pilot and pilot.get("id") != aid)
                or (pilot.get("verified_at") and pilot_matches(pilot, aid)))

    with tuning_write_lock:
        if blocked(active_tuner().read()):
            return "请先暂停并处理在途记录，刷新后再核验"
    end = int(time.time()) - account_policy.LAG
    policy_logs({aid: end-60}, end)
    with tuning_action_lock(wait=True), tuning_write_lock, store.rotation.lock:
        state = active_tuner().read()
        if blocked(state):
            return "状态已变化，未核验"
        backend = EventBackend()
        store.rotation.ensure_storage()
        before = backend.inspect(aid, tuning_groups())
        if not before or before["groups"] != [group]:
            return "账号须可调度且仅属于指定分组，检查完整成员关系和优先级"
        row = read_account(backend.membership_reader, str(aid))
        if (not candidate_available(row, None, backend.now()) or not explicit_models(row)
                or any(not candidate_available(row, m, backend.now()) for m in explicit_models(row))):
            return "账号或模型暂不可用，未执行移组"
        # process() atomically checkpoints selection, prior membership and intent before PUT.
        state.update(paused=True, control_version=version+1,
                     pilot=dict(id=aid, group=group, writer=writer_ref(), original=before,
                                operator=redact_text(actor), checking=True))
        state.setdefault("event_policy", {}).setdefault(str(aid), account_policy.fresh(backend.now()))
        try:
            error = account_policy.process(active_tuner(), state, backend, aid, (), 0, tuning_groups(), verify=True)
            if error:
                return error
            return finish_probe(state, backend, aid)
        finally:
            tuning_context.get().wakeup.set()


def change_scheduler(running, version, actor):
    """Legacy global controls can stop the scheduler or start an unbound standby.
    They cannot authorize an account, restart a bound pilot, or send an upstream PUT.
    """
    with tuning_write_lock:
        state = active_tuner().read()
        if running and (tuning_context.get().group is not None or state.get("pilot")
                        or state["trial"] or account_policy.active(state)):
            return "已绑定账号，请从新版页面核对完整名单后开启"
        if not active_tuner().set_running(running, version, redact_text(actor)):
            return "开关状态已变化，请刷新后核对"
        tuning_context.get().status = {"last_evaluated_at": None, "error": "",
                         "waiting": "调参任务待命，未选择账号，不执行写入" if running else "已暂停"}
        tuning_context.get().wakeup.set()
        return ""


def change_tuning(running, version, actor, aid, members=None):
    with tuning_write_lock:
        state = active_tuner().read()
        pilot = state.get("pilot", {})
        legacy_id = None if pilot.get("confirmed_at") else pilot.get("id")
        if (legacy_id != aid or not scope_confirmed(pilot) or pilot.get("checking")
                or version != state.get("control_version", 0)):
            return "名单未确认或开关版本已变化"
        if running:
            ids = selected_accounts(pilot)
            if ((aid is None or len(ids) > 1 or members is not None) and
                    (not isinstance(members, list) or not all(account_policy.positive(i) for i in members)
                     or tuple(members) != ids)):
                return "须确认当前完整名单，刷新后重试"
            keys = {str(i) for i in ids}
            if (not (pilot_matches(pilot, ids[0]) if ids else follows_group(pilot)) or not set(ids) <= registered_accounts(state)
                    or (pilot.get("auto_enroll") and not follows_group(pilot))
                    or state["trial"] or (aid is not None and set(ids).intersection(state["holds"]))
                    or any(k not in keys and ("intent" in v or "rest" in v)
                           for k, v in state.get("event_policy", {}).items())):
                return "授权已变化或仍有待核对记录"
            backend = EventBackend()
            for member in ids:
                node = state["event_policy"][str(member)]
                if "intent" in node:
                    return "请先核对未确认操作"
                if not follows_group(pilot) and "rest" not in node and member not in state["holds"]:
                    with store.rotation.lock:
                        before = backend.inspect(member, tuning_groups())
                    if not before or before["groups"] != [pilot["group"]]:
                        return "账号状态或分组已变化"
        if not active_tuner().set_running(running, version, redact_text(actor), reset_events=True):
            return "开关状态已变化，请刷新后核对"
        if running and follows_group(pilot):
            tuning_context.get().roster_status = {}
            tuning_context.get().roster_wakeup.set()
        tuning_context.get().status = {"last_evaluated_at": None, "error": "", "waiting": "等待完整采样" if running else "已暂停"}
        tuning_context.get().wakeup.set()
        return ""


def save_breaker_gap(state, gap, *, archive=None):
    with site_operation_lock(), tuning_write_lock:
        live = active_tuner().read()
        if (live.get("paused") or live["trial"] or live["control_version"] != state["control_version"]
                or live.get("pilot") != state.get("pilot") or live.get("holds") != state["holds"]):
            return False
        if archive is not None:
            live["last_breaker_gap"] = archive
        if gap is None:
            live.pop("breaker_gap", None)
        elif archive is None and live.get("breaker_gap") == gap:
            return True
        else:
            live["breaker_gap"] = gap
        active_tuner().save(live)
    return True


def collect_breaker_events(state, cursors, end, stamp, checkpoint):
    start = min(cursors.values()) - account_policy.OVERLAP
    gap = state.get("breaker_gap")
    last_gap = state.get("last_breaker_gap")
    changed = "开关或记录已变化，本轮停止"
    if gap:
        # Age out the affected rows individually rather than discard the rest of a valid window.
        expired = [logged for logged in gap["rows"].values() if logged < start]
        if expired:
            last_gap = {key: gap[key] for key in ("start", "first_seen_at", "confirmed_hits")}
            last_gap.update(end=math.nextafter(max(expired), math.inf))
            remaining = {row: logged for row, logged in gap["rows"].items() if logged >= start}
            gap = {**gap, "rows": remaining} if remaining else None
            if not save_breaker_gap(state, gap, archive=last_gap):
                return {}, changed
    owner, first_seen, retry = tuning_context.get().breaker_retry
    retry = retry if gap and owner is active_tuner() and first_seen == gap["first_seen_at"] else {}
    if stamp < retry.get("next_retry_at", 0):
        return {}, "上游尝试详情不完整，等待重采"
    try:
        events = policy_logs(cursors, end, cancel=tuning_context.get().wakeup, checkpoint=checkpoint,
                             required=gap["rows"] if gap else ())
    except account_policy.IncompleteSample as exc:
        checkpoint()
        previous = gap or {"start": start, "end": end, "first_seen_at": int(stamp), "confirmed_hits": 0, "rows": {}}
        incomplete = {**previous, "rows": {**previous["rows"], **exc.truncated},
                      "confirmed_hits": max(previous["confirmed_hits"], exc.confirmed_hits)}
        if set(exc.truncated) - previous["rows"].keys():
            incomplete["end"] = end
        if not save_breaker_gap(state, incomplete):
            return {}, changed
        attempts = retry.get("attempts", 0) + 1
        tuning_context.get().breaker_retry = (active_tuner(), incomplete["first_seen_at"], {"attempts": attempts,
                         "missing_count": exc.missing_count,
                         "next_retry_at": int(EventBackend.now()) + min(300, 10 * 2 ** min(attempts, 5))})
        return {}, "上游尝试详情不完整，整组暂停新增自动调参，等待重采"
    checkpoint()
    if gap and not save_breaker_gap(state, None):
        return {}, changed
    if last_gap:
        # Parent records in a newer range can still carry attempts from an unresolved older range.
        events = {member: [event for event in hits if event[0] >= last_gap["end"]]
                  for member, hits in events.items()}
    return events, ""


def event_cycle(stamp):
    if not policy_control_available():
        return "自动调参缺少可暂停调参的授权操作员，未运行"
    end = int(stamp) - account_policy.LAG
    with site_operation_lock(), tuning_write_lock:
        state = active_tuner().read()
        pilot = state.get("pilot", {})
        aid = pilot.get("id")
        if not pilot:
            if state.get("paused", False):
                return "已暂停，可核对全部账号"
            return "调参任务待命，自动写入已暂停，可核对全部账号"
        if follows_group(pilot) and not pilot["members"]:
            return "暂无投产账号，等待自动纳入"
        if not any(pilot_matches(pilot, member) for member in selected_accounts(pilot)):
            return "调参授权变化，停止写入"
        if state["trial"]:
            return "旧试调记录待核对，禁止自动回滚"
        if pilot.get("checking"):
            with store.rotation.lock:
                store.rotation.ensure_storage()
                return finish_probe(state, EventBackend(), aid) or "核验通过，自动调参已暂停"
        if not scope_confirmed(pilot) or state.get("paused") is not False:
            return "已暂停，静置到期恢复也暂停"
        version = state["control_version"]
        nodes = state["event_policy"]
        ids = selected_accounts(pilot)
        rules = policy_flags(state)
        missing = set(ids) - registered_accounts(state)
        pending = [i for i in ids if "rest" in nodes[str(i)] or "intent" in nodes[str(i)]]
        if missing and not pending:
            return "登记范围变化，停止新调参"
        if not pending and set(ids) <= set(state["holds"]):
            return "调参账号人工暂挂"

    excluded_backups = {str(i) for i in pending}
    scores = {}

    def evaluate(member, events, score=None):
        if operation_waiters:
            # The file lock is not fair. Leave a gap longer than the waiters' polling interval.
            time.sleep(.25)
        with site_operation_lock(), tuning_write_lock, store.rotation.lock:
            live = active_tuner().read()
            if not policy_control_available():
                raise APIError("调参授权变化，停止写入", status=403)
            if (live.get("paused") or live.get("control_version") != version or live["trial"]
                    or live.get("pilot") != pilot or live["event_policy"].get(str(member)) != nodes[str(member)]):
                return "开关或记录已变化，本轮停止"
            if ((member in live["holds"] and not account_policy.schedule_only_rest(live, member, nodes[str(member)]))
                    or not pilot_matches(pilot, member)):
                return "账号暂挂或授权已变化"
            if str(member) in live.get("manual_priorities", {}) or str(member) in live.get("manual_rests", {}):
                return "账号有人工调档或定时停调记录"
            store.rotation.ensure_storage()
            try:
                backend = EventBackend()
                backend.excluded_backups = excluded_backups
                backend.backup_scores = scores
                return account_policy.process(active_tuner(), live, backend, member, events,
                                              end, tuning_groups(), score=score)
            except (APIError, ScopeReadError) as exc:
                if exc.status in (401, 403):
                    raise
                return "账号读写未确认，检查权限及待核对记录"
            except (CapacityDeferred, IncompleteRead):
                return "账号读写未确认，检查权限及待核对记录"

    # The same event-policy writer can service a deadline between reads without dropping the sample.
    waiting = ""
    failures = {}
    tuning_context.get().recovery_failures = (active_tuner(), version, failures)
    due = deque(sorted((nodes[str(member)]["rest"]["until"], member) for member in pending
                       if "rest" in nodes[str(member)]))
    attempted = set()

    def recover(member, until=None):
        nonlocal waiting
        attempted.add(member)
        error = evaluate(member, ())
        if error and until is not None:
            failures[member] = dict(until=until, reason=error, checked_at=EventBackend.now())
        waiting = waiting or error

    def recovery_checkpoint():
        while due:
            until, member = due[0]
            delay = until - EventBackend.now()
            if delay > 0:
                return delay
            due.popleft()
            if member not in attempted:
                recover(member, until)
        return float("inf")

    recovery_checkpoint()
    for member in pending:
        if member not in attempted and "intent" in nodes[str(member)]:
            recover(member)
    if pilot.get("auto_enroll") and not follows_group(pilot):
        return "整组授权已变化，停止新调参，请核对"
    if pilot.get("auto_enroll") and not tuning_context.get().roster_status.get("checked"):
        return waiting or "等待核对全组投产名单"
    if missing:
        return waiting or "登记范围变化，停止新调参"
    cursors = {}
    for member in ids:
        node = nodes[str(member)]
        if (member in pending or member in state["holds"] or node["cursor"] >= end
                or pilot.get("auto_enroll") and member in state.get("roster_recheck", [])):
            continue
        if node.get("policy") != account_policy.POLICY:
            waiting = "策略已变更，需先暂停并确认开启自动调参"
            continue
        cursors[member] = max(node["cursor"], end - account_policy.DAY)
    if not cursors:
        return waiting or ("" if pending else "等待首个完整采样区间")
    events = {}
    if rules["breaker"]:
        events, sample_error = collect_breaker_events(state, cursors, end, stamp, recovery_checkpoint)
        if sample_error:
            return waiting or sample_error
    breaking = {i for i in cursors if rules["breaker"]
                and (events.get(i) or account_policy.pending_overload(nodes[str(i)]))}
    regular = {i: nodes[str(i)] for i in cursors if i not in breaking}
    tps = rules.get("tps") is True
    # Exclude simultaneous failures across both policies, but never depend on usage for a 503.
    excluded_backups.update(map(str, breaking))
    try:
        scores = policy_scores(regular, pilot["group"], stamp)
    except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
        scores = {}
        waiting = waiting or "用量采样异常，本轮跳过首字和 TPS 调参"
    if tps:
        excluded_backups.update(str(i) for i, node in regular.items()
                                if account_policy.slow_backup(node, scores.get(i), stamp))
    for member in sorted(breaking):
        recovery_checkpoint()
        error = evaluate(member, events.get(member, ()))
        waiting = waiting or error
    observations = {}
    for member, node in regular.items():
        score = scores.get(member)
        if account_policy.may_adjust(score, adjust=rules["ttft"], tps=tps):
            recovery_checkpoint()
            error = evaluate(member, (), score)
            waiting = waiting or error
        else:
            # A clean poll needs one ledger commit for the whole roster, not one per account.
            if not rules["breaker"] and "deferred" in node:
                node = {k:v for k,v in node.items() if k != "deferred"}
            observations[member] = account_policy.advance(node, 1, (), end, score, adjust=False, tps=tps)[0]
    if observations:
        with site_operation_lock(), tuning_write_lock:
            live = active_tuner().read()
            if (live.get("paused") or live.get("control_version") != version or live["trial"]
                    or live.get("pilot") != pilot or live["holds"] != state["holds"]
                    or any(live["event_policy"].get(str(i)) != nodes[str(i)] for i in observations)):
                return "开关或记录已变化，本轮停止"
            for member, node in observations.items():
                account_policy.stage(live, member, node)
            active_tuner().save(live)
    return waiting


def tuning_cycle(stamp):
    # Sampling can wait minutes for shared read quota, so only decisions and writes take the
    # operation lock. Every one of them compares the live record with the one sampled here.
    return event_cycle(stamp)


def tuning_display(row, state, snapshot, *, can_resume=False):
    summary = dict(state["accounts"].get(str(row["id"]), {}))
    sampled = snapshot.get("directory_started_at") or parse_time(snapshot.get("updated_at")) or 0
    verified = summary.get("verified_at") or summary.get("changed_at") or 0
    if not summary.get("current") or sampled > verified:
        summary.update(current=account_tuning.parameters(row), verified_at=sampled, source="目录快照")
    else:
        summary.update(verified_at=verified, source="主站回读")
    if not state.get("paused") and row["id"] in selected_accounts(state.get("pilot", {})) and (
            summary.get("reason", "").startswith("移组核验通过")):
        summary["reason"] = "已纳入自动调参"
    return {**summary, "hold": row["id"] in state["holds"], "can_resume": can_resume,
            "hold_ref": account_tuning.hold_reference(state, row["id"]),
            "tps_enabled": policy_flags(state).get("tps") is True,
            "selected": row["id"] in selected_accounts(state.get("pilot", {}))}


def tuning_control_url():
    """Optional navigation from a read-only replica. Never forward requests or credentials."""
    origin = os.getenv("OPS_ACCOUNT_TUNING_CONTROL_URL", "").strip()
    if not re.fullmatch(r"https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/?", origin):
        return None
    try:
        if urllib.parse.urlsplit(origin).port == 0:
            return None
    except ValueError:
        return None
    return origin.rstrip("/") + "/#tuning"


def tuning_group_options(actor):
    if not extra_tuning_runtimes or not named_tuning_operator(actor):
        return []
    with store.lock:
        names = store.group_names.copy()
    return [{"id": value, "label": names.get(str(value), f"分组 #{value}")}
            for value in sorted(TUNING_GROUPS | extra_tuning_runtimes.keys())]


def tuning_controls(actor):
    if not TUNING_ENABLED:
        return {"can_control": False, "master_on": False, "control_url": tuning_control_url(),
                "readonly": "本实例未启用自动调参。请在有调参权限的 Monitor 上操作。"}
    if not policy_control_available():
        return {"can_control": False, "readonly": "自动调参需要可暂停调参的授权操作员"}
    if not TUNING_READY:
        return {"can_control": False, "readonly": "账号范围或调参密钥未配置完整"}
    try:
        state = active_tuner().read()
    except (*account_monitor.CARD_STORE_ERRORS, ValueError, TypeError, KeyError):
        return {"can_control": False, "readonly": "调参记录暂不可读"}
    allowed = named_tuning_operator(actor)
    pilot = state.get("pilot", {})
    running = not state.get("paused", False)
    ids = selected_accounts(pilot)
    compatible = all(state.get("event_policy", {}).get(str(i), {}).get("policy") == TUNING_POLICY for i in ids)
    valid = (follows_group(pilot) if pilot.get("auto_enroll") else
             bool(ids and pilot_matches(pilot, ids[0]) and set(ids) <= registered_accounts(state)))
    active = running and compatible and scope_confirmed(pilot) and valid
    # A fresh scheduler runs in standby. It has no approved roster and must show OFF.
    # Keep pause available if a previously authorized running roster loses its scope.
    has_roster = bool(pilot and not pilot.get("checking"))
    info = {"running": running, "active": active, "master_on": running and has_roster,
            "master_paused": not running and has_roster,
            "version": state.get("control_version", 0),
            "rules": policy_flags(state), "member_count": len(ids),
            "can_control": allowed, "readonly": "" if allowed else "需要账号调度写入权限"}
    if allowed:
        group = next(iter(tuning_groups())) if len(tuning_groups()) == 1 else None
        nodes = state.get("event_policy", {}).values()
        worker_name = "account-tuning" if tuning_context.get().group is None else f"account-tuning-{tuning_context.get().group}"
        info.update(worker_alive=any(thread.name==worker_name and thread.is_alive() for thread in threading.enumerate()),
                    pilot_id=None if pilot.get("confirmed_at") else pilot.get("id"), group_id=group,
                    recovery_records=[dict(account_id=key, ref=hashlib.sha256(json.dumps(value["rest"],sort_keys=True).encode()).hexdigest())
                                      for key,value in state.get("event_policy",{}).items() if "rest" in value],
                    resting_count=sum("rest" in node for node in nodes),
                    unconfirmed=bool(state["trial"] or any("intent" in node for node in nodes)),
                    can_verify=bool(group and writer_ref() and not whole_group_tuning()),
                    can_follow=bool(group and whole_group_tuning() and writer_ref() and can_control_tuning(actor)),
                    auto_enroll=follows_group(pilot), roster=tuning_context.get().roster_status if follows_group(pilot) else {},
                    members=list(ids), registered=None if whole_group_tuning() else len(TUNING_ACCOUNTS),
                    all_group=whole_group_tuning(), confirmed_at=pilot.get("confirmed_at") if valid else None,
                    checking=bool(pilot.get("checking")),
                    verified_at=pilot.get("verified_at") if valid else None,
                    key_ref=writer_ref(), pending=account_policy.active(state) or bool(state["trial"]))
        if extra_tuning_runtimes:
            info["group_options"] = tuning_group_options(actor)
        if TUNING_EXTRA_CONFIG_ERROR:
            info["group_configuration_error"] = "额外调参分组或独立分组写入密钥未配置完整"
        info["can_retire"] = (tuning_context.get().group is not None and bool(pilot)
                              and state.get("paused") is True and not state["trial"]
                              and not pilot.get("checking") and not account_policy.active(state))
    return info


def retire_tuning_group(actor, payload):
    group = tuning_context.get().group
    if group is None or not can_control_tuning(actor):
        return 403, {"error": "当前身份无权退役此额外分组"}
    if (set(payload) != {"group_id", "version"} or type(payload["group_id"]) is not int
            or payload["group_id"] != group or type(payload["version"]) is not int):
        return 400, {"error": "请从当前分组提交退役请求"}
    with tuning_action_lock(), tuning_write_lock:
        root = account_tuner.read()
        key = str(group)
        profiles = root.get("group_tuning", {})
        state = profiles.get(key)
        if (not state or not state.get("pilot") or state.get("paused") is not True
                or state.get("control_version", 0) != payload["version"] or state.get("trial")
                or state["pilot"].get("checking") or account_policy.active(state)):
            return 409, {"error": "请先暂停此组并结清静置和待确认记录，再刷新退役"}
        del profiles[key]
        stamp = time.time()
        version = payload["version"] + 1
        root.setdefault("retired_tuning_groups", {})[key] = version
        audit = dict(kind="retire_group", at=stamp, actor=redact_text(actor), group=group, version=version)
        account_tuner.save(root, event=(secrets.token_hex(16), audit))
        tuning_context.get().roster_status = {}
        tuning_context.get().status = {"last_evaluated_at": None, "error": "", "waiting": "分组已退役，等待重新授权"}
        tuning_context.get().wakeup.set()
    return 200, tuning_controls(actor)


def tuning_loop():
    if TUNING_READY and not policy_control_available():
        tuning_context.get().status = {**tuning_context.get().status, "waiting": "", "error": "自动调参缺少可暂停调参的授权操作员，未运行"}
        return
    if not TUNING_READY:
        # An opt-in pilot can be absent on an otherwise healthy monitor.
        # A partially configured pilot must still surface a configuration error.
        if not (whole_group_tuning() or TUNING_ACCOUNTS or tuning_groups() or TUNING_API_KEY or TUNING_MEMBERSHIP_KEY):
            tuning_context.get().status = {**tuning_context.get().status, "waiting": "尚未配置试点，未运行自动调参"}
            return
        tuning_context.get().status = {**tuning_context.get().status, "waiting": "", "error": "自动调参需要账号范围、分组、受限写入密钥及能读取完整成员关系的独立读取身份"}
        return
    while True:
        tuning_context.get().wakeup.clear()
        try:
            waiting = tuning_cycle(time.time())
            with tuning_write_lock:
                if not tuning_context.get().wakeup.is_set():
                    tuning_context.get().status = {"waiting": waiting, "error": "",
                                     "last_evaluated_at": tuning_context.get().status["last_evaluated_at"] if waiting else now()}
        except (RuntimeError, *account_monitor.CARD_STORE_ERRORS,
                KeyError, ValueError, TypeError, AttributeError, EOFError, HTTPException) as exc:
            # Report error categories only. Raw upstream exceptions may contain credentials.
            reason = "上游采样返回业务错误" if type(exc) is RuntimeError else "采样、参数写入或回读失败"
            if isinstance(exc, TuningSampleError):
                reason = str(exc)
            if isinstance(exc, (APIError, ScopeReadError)) and exc.status in (401, 403):
                reason = "上游管理接口拒绝授权，已停止本轮写入"
            try:
                with tuning_write_lock:
                    if tuning_context.get().wakeup.is_set():
                        continue
                    tuning_context.get().status = {**tuning_context.get().status, "waiting": "", "error": f"{reason}（{type(exc).__name__}），下轮重试"}
                    active_tuner().expire_unobserved_trial(time.time())
            except (*account_monitor.CARD_STORE_ERRORS, ValueError, KeyError, TypeError):
                pass
        tuning_context.get().wakeup.wait(account_policy.POLL)


def recovery_loop() -> None:
    while True:
        started = time.monotonic()
        store.recover_rotation()
        time.sleep(max(2, POLL_SECONDS - (time.monotonic() - started)))


def admin_console_origin():
    """Use the configured frontend origin. Never embed credentials in management links."""
    try:
        url = urllib.parse.urlsplit(os.getenv("OPS_ADMIN_CONSOLE_URL", "").strip() or BASE_URL)
        port = url.port
        local_http = url.scheme == "http" and (url.hostname == "localhost" or is_loopback_bind(url.hostname or ""))
        if ((url.scheme != "https" and not local_http) or not url.hostname or port == 0 or url.username is not None
                or url.password is not None or url.path not in {"", "/"} or url.query or url.fragment
                or any(ord(ch) < 33 or ch in "\\<>" for ch in url.netloc)):
            return ""
        return urllib.parse.urlunsplit((url.scheme, url.netloc, "", "", ""))
    except ValueError:
        return ""


def can_open_management(actor):
    configured = os.getenv("OPS_ADMIN_CONSOLE_VIEWERS", "").strip()
    operators = {name.strip() for name in configured.split(",")} if configured else SCHEDULING_OPERATORS
    return len(AUDIT_PROXY_SECRET) >= 32 and account_operator_allowed(actor, operators)


def can_close_missing_account(actor):
    return can_open_management(actor) and can_control_site_schedule(actor)


def pending_schedule_reference(aid, pending):
    # Operation ids are supplied by browsers and unique only within one account.
    binding = ["schedule", aid, pending["seq"], pending["id"], pending["desired"]]
    return hmac.digest(WRITE_TOKEN.encode(), json.dumps(binding).encode(), "sha256").hex()[:32]


def missing_tuning_record(state, aid):
    pilot = state.get("pilot", {})
    node = state.get("event_policy", {}).get(aid, {})
    if (state.get("trial") or not scope_confirmed(pilot) or pilot.get("checking")
            or int(aid) not in selected_accounts(pilot)
            or not ("intent" in node or "rest" in node)):
        return None
    binding = [aid, pilot["group"], pilot["writer"], state.get("control_version", 0), node]
    ref = hmac.digest(WRITE_TOKEN.encode(), json.dumps(binding, sort_keys=True).encode(), "sha256").hex()[:32]
    return {"account_id": aid, "operation_id": ref, "kind": "tuning", "group_id": pilot["group"],
            "phase": "pending" if "intent" in node else "resting"}


def close_deleted_tuning_record(state, aid):
    pilot = state["pilot"]
    node = state["event_policy"].pop(str(aid))
    state["accounts"].pop(str(aid), None)
    state["holds"] = [item for item in state["holds"] if item != aid]
    if aid in state.get("schedule_holds", ()):
        state["schedule_holds"].remove(aid)
    state["control_version"] = state.get("control_version", 0) + 1
    members = [item for item in selected_accounts(pilot) if item != aid]
    if members:
        pilot.update(id=members[0], members=members)
    elif pilot.get("auto_enroll"):
        pilot.pop("id", None)
        pilot["members"] = []
    else:
        state.pop("pilot")
        state["paused"] = True
    audit = {"group": pilot["group"]}
    if "intent" in node:
        audit["interrupted_operation"] = node["intent"]["id"]
    if "rest" in node:
        audit["rest_until"] = node["rest"]["until"]
    return audit


def close_missing_account(actor, payload):
    if not can_close_missing_account(actor):
        return 403, {"error": "当前操作员无异常结案权限"}
    aid, operation_id = payload.get("account_id"), payload.get("operation_id")
    tuning = "tuning_group" in payload
    fields = {"account_id", "operation_id", "tuning_group"} if tuning else {"account_id", "operation_id"}
    group = payload.get("tuning_group")
    if (set(payload) != fields or type(aid) is not int or not 0 < aid < 2**53
            or (group is not None and (type(group) is not int or not 0 < group < 2**53))
            or not isinstance(operation_id, str) or not re.fullmatch("[a-f0-9]{32}", operation_id)):
        return 400, {"error": "请从待核对列表选择原操作"}
    lock_key = "event-policy" if group is None else f"event-policy-{group}"
    with account_tuner.ledger._account_lock(lock_key), tuning_write_lock, store.rotation.lock, schedule_journal.lock(aid):
        root = account_tuner.read()
        key = str(aid)
        pending = schedule_journal.pending(aid)
        interrupted = None
        if tuning:
            profile = root if group is None else root.get("group_tuning", {}).get(str(group), {})
            record = missing_tuning_record(profile, key)
            if not record or record["operation_id"] != operation_id:
                return 409, {"error": "原记录已变化或结案，请刷新"}
            kind, entry = "tuning", {}
            interrupted = profile["event_policy"][key].get("intent")
        else:
            records = ((kind, root.get(field, {})) for kind, field in (
                ("priority", "manual_priorities"), ("rest", "manual_rests")))
            match = next(((kind, items, items[key]) for kind, items in records
                          if key in items and items[key]["id"] == operation_id), None)
            if match is not None:
                kind, items, entry = match
            elif (pending and operation_id == pending_schedule_reference(aid, pending)
                  and pending["id"] != root.get("manual_rests", {}).get(key, {}).get("schedule_id")):
                kind, entry = "schedule", {"schedule_id": pending["id"]}
            else:
                return 409, {"error": "原记录已变化或结案，请刷新"}
        try:
            read_account(Client(BASE_URL, membership_key), key)
        except APIError as exc:
            if (exc.status, exc.reason) != (404, "ACCOUNT_NOT_FOUND"):
                return 503, {"error": "主站未明确确认账号不存在。请检查完整账号读取权限或主站连通性"}
        else:
            return 409, {"error": "主站账号仍然存在，请在账号详情核对原操作"}
        if pending and pending["id"] != entry.get("schedule_id"):
            return 409, {"error": "此账号还有另一笔调度记录，请先核对对应操作"}
        audit = dict(kind="missing_account", action=kind, account_id=key, at=time.time(),
                     actor=redact_text(actor), operation_id=operation_id, evidence="ACCOUNT_NOT_FOUND")
        if tuning:
            audit.update(close_deleted_tuning_record(profile, aid))
            if group is not None:
                audit["profile_group"] = group
        elif kind == "schedule":
            audit["interrupted_operation"] = entry["schedule_id"]
        else:
            del items[key]

        def settle(db):
            if kind != "schedule":
                account_tuner._save(db, root)
            if interrupted:
                account_tuner.review_deleted_write(db, interrupted, audit)
            account_tuner._record(db, operation_id, audit)

        if pending:
            schedule_journal.finish(aid, pending["id"], {"account_deleted": True}, on_verified=settle)
        else:
            with account_tuner.ledger._db() as db:
                settle(db)
        if tuning:
            runtime = primary_tuning_runtime if group is None else extra_tuning_runtimes.get(group)
            if runtime is not None:
                runtime.wakeup.set()
    return 200, {"outcome": "closed"}


def management_pending_operations(actor):
    if not can_close_missing_account(actor):
        return []
    root = account_tuner.read()
    result = [{"account_id": aid, "operation_id": entry["id"], "kind": kind,
               "phase": entry.get("phase", "pending"), "until": entry.get("until")}
              for kind, field in (("priority", "manual_priorities"), ("rest", "manual_rests"))
              for aid, entry in root.get(field, {}).items()]
    for pending in schedule_journal.outstanding():
        aid = pending["account_id"]
        if pending["id"] != root.get("manual_rests", {}).get(str(aid), {}).get("schedule_id"):
            result.append(dict(account_id=str(aid), kind="schedule", phase="pending",
                               operation_id=pending_schedule_reference(aid, pending)))
    for group, state in site_policy_states(root):
        for aid in state.get("event_policy", {}):
            if record := missing_tuning_record(state, aid):
                result.append({**record, "tuning_group": group,
                               "until": state["event_policy"][aid].get("rest", {}).get("until")})
    return sorted(result, key=lambda row: (int(row["account_id"]), row["kind"]))


def console_navigation(page, actor):
    origin = admin_console_origin()
    visible = can_open_management(actor) and bool(origin)
    return page.replace("__MGMT_NAV_HIDDEN__", "" if visible else "hidden").replace(
        "__MGMT_ACCOUNTS_URL__", html.escape(origin + "/admin/accounts", quote=True) if visible else "")


def management_overview(actor):
    snapshot = account_monitor.snapshot()
    catalog = usage.catalog(store, max(3 * POLL_SECONDS, 180))
    by_id = {str(row["id"]): row for row in snapshot["accounts"]}
    groups = []

    def condition(row):
        if row.get("schedulable") is False:
            return "disabled"
        if (row.get("schedulable") is not True or type(row.get("healthy")) is not bool
                or row.get("status") == "状态待确认"):
            return "unknown"
        return "healthy" if row["healthy"] else "unavailable"

    for group in catalog["groups"]:
        members = set(group["members"])
        states = Counter(condition(by_id.get(str(aid), {})) for aid in members)
        groups.append({"id": group["id"], "name": group["name"], "total": len(members), **states})
    loose = [row for row in snapshot["accounts"] if row.get("groups_scope") == "full" and not row.get("groups")]
    if loose:
        # Accounts outside every group would otherwise be missing from the site overview.
        states = Counter(map(condition, loose))
        groups.append({"id": None, "name": "未分组", "total": len(loose), **states})
    health = store.health()
    tuning = health["tuning"] or {}
    additional = health.get("additional_tuning", {}).values()
    def aggregate(field):
        values = [item.get(field) for item in [tuning, *additional]]
        return sum(values) if all(type(value) is int for value in values) else None

    pending_schedule = pending_cards = None
    try:
        if can_schedule_accounts(actor):
            pending_schedule = len(schedule_journal.outstanding())
        if can_reset_cards(actor):
            pending_cards = reset_card_actions.unresolved_count()
    except account_monitor.CARD_STORE_ERRORS:
        # The dashboard may still display pool data when receipts need repair.
        pass
    return {
        "accounts": len(by_id), "account_snapshot": snapshot.get("updated_at"),
        "stale": bool(snapshot.get("stale")), "groups": groups,
        "last_sync": health["last_success_at"],
        "overdue": aggregate("overdue_count"), "unconfirmed": aggregate("unconfirmed_count"),
        "pending_schedule": pending_schedule, "pending_cards": pending_cards,
    }


def read_html(actor="") -> str:
    # Read per request so UI edits show up on a browser refresh without restarting.
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    rendered = html.replace("__ACCOUNT_NAV_HIDDEN__", "" if ACCOUNT_MONITOR_ENABLED else "hidden").replace("__OPS_WRITE_TOKEN__", WRITE_TOKEN).replace(
        "</body>", '<script src="/schedule.js"></script><script src="/quality.js"></script></body>')
    return console_navigation(rendered, actor)


def query_number(query: dict[str, list[str]], key: str) -> float | None:
    """Query values arrive in milliseconds from the browser."""
    try:
        value = float(query.get(key, [""])[0])
    except ValueError:
        return None
    return value / 1000 if math.isfinite(value) else None


def read_schedule(client: Client, path: str, account_id: int) -> dict[str, Any]:
    response = client.get(path)
    if isinstance(response, dict) and response.get("code") not in (None, 0, 200):
        raise APIError("读取账号调度失败")
    row = unwrap(response)
    if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] != account_id
            or type(row.get("schedulable")) is not bool):
        raise APIError("上游未返回该账号的调度状态")
    return row


def proven_ungrouped(row):
    """Scheduling prechecks read with API_KEY; only a complete administrator can prove zero groups."""
    return bool(FULL_ADMIN_ACCESS and row.get("platform") and row.get("type")
                and not {"group_ids", "groups", "account_groups"} & row.keys())


def schedule_membership_known(row):
    return any(isinstance(row.get(key), list) for key in ("group_ids", "groups")) or proven_ungrouped(row)


def schedule_pending(account_id, operation, observed=None):
    result = {**account_monitor.unknown_schedule(account_id), "outcome": "pending",
              "operation_id": operation["id"], "desired": bool(operation["desired"]),
              "schedule_revision": 2 * operation["seq"],
              "error": "调度结果待核对，请读取该账号的最新状态"}
    if type(observed) is bool:
        result["observed_schedulable"] = observed
    return result


def recent_tps_controls(result, actor):
    """Keep schedule changes ahead of a cached poll without exposing private receipts."""
    reason = schedule_readonly_reason(actor)
    result.update(scheduling_enabled=False, scheduling_readonly_reason=reason)
    if reason:
        return
    # Browser writes require an exact numeric ID. Larger IDs remain viewable.
    visible = {int(r["id"]): r for r in result["rows"]
               if re.fullmatch(r"[1-9][0-9]{0,15}", r["id"]) and int(r["id"]) < 2**53}
    try:
        changes = schedule_journal.changes({"directory_started_at": result["directory_updated_at"],
                                            "accounts": [{"id": aid} for aid in visible]})
    except (*account_monitor.CARD_STORE_ERRORS, ValueError, KeyError, TypeError):
        result["scheduling_readonly_reason"] = "调度记录不可读取，暂时无法更改调度"
        result["scheduling_unavailable"] = True
        return
    # Only recent/unfinished changes need the same bounded, live access check as /accounts.
    if changes:
        pending = [aid for aid, change in changes.items() if "schedule_operation_id" in change]
        settled = [aid for aid, change in changes.items() if "schedule_operation_id" not in change]
        access, live = account_monitor.receipt_access(chain(pending, settled))
        for aid, change in changes.items():
            visible[aid]["schedulable"] = (live.get(aid, {}).get("schedulable")
                                            if "schedule_operation_id" not in change else None)
        denied = {str(aid) for aid, status in access.items() if status == "denied"}
        result["rows"] = [row for row in result["rows"] if row["id"] not in denied]
    result["scheduling_enabled"] = True
    if not can_control_tuning(actor):
        return
    try:
        state = active_tuner().read()
        for aid, row in visible.items():
            node = state.get("event_policy", {}).get(str(aid), {})
            if node.get("intent", {}).get("action") == "adjust":
                row["priority_pending"] = True
                continue
            summary = state["accounts"].get(str(aid), {})
            if (summary.get("verified_at") or 0) >= result["directory_updated_at"] and summary.get("current"):
                row["priority"] = summary["current"]["priority"]
            if row.get("schedulable") is True:
                ref = priority_reference(state, aid, row.get("priority"))
                if ref:
                    row["priority_ref"] = ref
    except (*account_monitor.CARD_STORE_ERRORS, KeyError, ValueError, TypeError):
        for row in result["rows"]:
            row.pop("priority_ref", None)


def read_pause_backups(client, protected, resting, excluded, platform, deadline):
    backups = {gid: {} for gid in protected}
    for page in range(1, min(MAX_API_PAGES, STOCK_SCAN_MAX_READS) + 1):
        if time.monotonic() >= deadline:
            raise CapacityDeferred("容量核对超时")
        raw = client.get("/api/v1/admin/accounts", {"page": str(page)}, deadline=deadline)
        batch, meta = rows(raw), page_meta(raw)
        for candidate in batch:
            member = str(candidate.get("id") or "")
            if (not member.isdecimal() or int(member) <= 0 or member in excluded
                    or str(candidate.get("platform") or "").lower() != platform):
                continue
            for gid in protected.intersection(group_ids_for(candidate)):
                if member not in resting[gid] and candidate_available(candidate, None, time.time()):
                    backups[gid][member] = candidate
        if all(len(members) >= MIN_GROUP_CAPACITY for members in backups.values()):
            break
        pages = meta.get("pages")
        if not batch or (page >= pages if pages else len(batch) < (meta.get("page_size") or PAGE_SIZE)):
            break
    return backups


def site_tuning_busy(state, aid):
    return account_has_tuning_operation(state, aid) or any(
        account_policy.pending_overload(profile.get("event_policy", {}).get(str(aid), {}))
        for _, profile in site_policy_states(state))


def pause_backup_exclusions(state, stamp, *, include_inactive=False, current_scores=None):
    # Every profile shares one upstream scheduler. Exclude unsettled site writes even
    # when a stale directory still shows the affected account as schedulable.
    excluded = set(state.get("manual_priorities", {})) | set(state.get("manual_rests", {}))
    for group, profile in site_policy_states(state):
        rules = policy_flags(profile)
        # A fresh complete sample can clear this group's old slow signal only.
        scores = current_scores if current_scores and group == tuning_context.get().group else {}
        excluded.update(key for key, node in profile.get("event_policy", {}).items()
                        if "rest" in node or "intent" in node
                        or ((include_inactive or rules["breaker"]) and account_policy.pending_overload(node))
                        or ((include_inactive or rules.get("tps"))
                            and account_policy.slow_backup(node, scores.get(int(key)), stamp)))
    return excluded


def check_tuned_pause(account_id, row, actor):
    """Called under the tuning and rotation locks before reserving a manual pause."""
    state = account_tuner.read()
    if proven_ungrouped(row) and not any("intent" in policy.get("event_policy", {}).get(str(account_id), {})
                                         for _, policy in site_policy_states(state)):
        # It serves no group, so no backup can be missing. This includes a resting member
        # whose switch was opened early; its rest and deadline stay with the tuner.
        return None
    memberships = set(group_ids_for(row))
    nodes = [node for _, policy in site_policy_states(state) for node in policy.get("event_policy", {}).values()]
    resting_groups = {group for node in nodes
                      for group in (node.get("rest") or {}).get("groups", ())}
    resting_groups.update(group for node in nodes
                          if node.get("intent", {}).get("action") == "remove"
                          for group in node["intent"].get("before", {}).get("groups", ()))
    membership_known = schedule_membership_known(row)
    protected = memberships & resting_groups if membership_known else resting_groups
    managed = has_tuning_membership(state, account_id) or (TUNING_GROUPS | extra_tuning_runtimes.keys()).intersection(memberships)
    if not protected and (not managed or not TUNING_READY):
        return None
    if not TUNING_READY:
        raise RotationConflict("无法核实静置分组的授权，本次未暂停")
    store.rotation.ensure_storage()
    # An OAuth tuning identity may see only part of a shared account or none
    # of a different account type. Use the operator's restricted scheduling
    # identity for those. The full reader must still confirm all memberships.
    needs_site_scope = (len(memberships) > 1 or row.get("type") not in (None, "oauth")
                        or row.get("platform") not in (None, "openai"))
    if needs_site_scope and can_control_site_schedule(actor):
        backend = TuningBackend(Client(BASE_URL, SCHEDULING_API_KEY), {}, Client(BASE_URL, membership_key))
    else:
        backend = EventBackend()
    backend.excluded_backups = pause_backup_exclusions(state, time.time())
    # Scoped detail omits model mappings. Keep discovery scoped and
    # use the same full read-only detail checks as automatic tuning.
    def read_target():
        scoped = backend.detail(account_id)
        full = read_account(backend.membership_reader, str(account_id))
        if (not backend.full_groups_match(account_id, scoped, full=full)
                or scoped.get("schedulable") is not True or full.get("schedulable") is not True
                or (membership_known and set(group_ids_for(full)) != memberships)):
            raise RotationConflict("账号分组或调度状态已变化，本次未暂停")
        return full

    full = read_target()
    old_groups = {entry["group_id"] for entry in store.rotation.entries.values() if entry["status"] != "ready"}
    group_minima = dict.fromkeys(set(group_ids_for(full)) & (resting_groups | old_groups), MIN_GROUP_CAPACITY)
    if not backend.backups(account_id, full, group_minima=group_minima,
                           detail_reader=backend.membership_reader):
        raise RotationConflict("无法确认该账号暂停后的分组或逐模型备用容量")

    def revalidate():
        store.rotation.ensure_storage()
        fresh = read_target()
        if (sorted(group_ids_for(fresh)) != sorted(group_ids_for(full))
                or fresh.get("platform") != full.get("platform") or not explicit_models(fresh)
                or fresh["credentials"]["model_mapping"] != full["credentials"]["model_mapping"]):
            raise RotationConflict("账号分组、平台或模型已变化，本次未暂停")

    return revalidate


def begin_schedule_change(client, account_id, row, operation_id, desired, membership_version, revalidate=None):
    """Serialize pause intents with stock membership writes, including after restart."""
    if desired or not STOCK_ROTATION:
        if revalidate:
            revalidate()
        return schedule_journal.begin(account_id, operation_id, desired)
    rotation = store.rotation

    def reserve_pause():
        if revalidate:
            revalidate()
        seq = schedule_journal.begin(account_id, operation_id, False)
        if seq:
            rotation.schedule_revision += 1
        return seq

    with rotation.lock:
        rotation.ensure_storage()
        if membership_version != rotation.file_signature:
            raise RotationConflict("核对账号期间分组状态发生变化，请重新操作")
        resting = {}
        for entry in rotation.entries.values():
            if entry["status"] in ("quarantined", "quarantine_pending"):
                resting.setdefault(int(entry["group_id"]), set()).add(str(entry["account_id"]))
        membership_known = schedule_membership_known(row)
        protected = set(group_ids_for(row)) & resting.keys() if membership_known else set(resting)
        if not protected:
            return reserve_pause()
        signature = rotation.file_signature, rotation.schedule_revision
        excluded = schedule_journal.pending_pauses() | {str(account_id)}
        if TUNING_ENABLED:
            excluded |= pause_backup_exclusions(account_tuner.read(), time.time())
        platform = str(row.get("platform") or "").lower()
        for gid in protected:
            failures = rotation.recent_failures.get(json.dumps([platform, str(gid), ""]), {})
            for member, failed_at in failures.items():
                restored = float(rotation.entries.get(rotation.key(member, str(gid)), {}).get("restored_at") or 0)
                if failed_at >= time.time() - ERROR_LOOKBACK_SECONDS and failed_at > restored:
                    resting[gid].add(member)

        # A late directory response can only produce a discarded list of backups.
        # The request thread alone owns the intent reservation and any schedule write.
        if not platform:
            raise RotationConflict("无法核对账号平台，本次未暂停")
        deadline = time.monotonic() + STOCK_SCAN_SECONDS
        future = rotation.start_capacity_read(
            ("pause", account_id), lambda: read_pause_backups(client, protected, resting, excluded, platform, deadline))
    backups = await_capacity_read(future, deadline)
    with rotation.lock:
        rotation.ensure_storage()
        if time.monotonic() >= deadline:
            raise CapacityDeferred("容量核对超时")
        if signature != (rotation.file_signature, rotation.schedule_revision):
            raise RotationConflict("容量核对期间状态发生变化，请重新操作")
        checked = time.time()
        missing = sorted(gid for gid, members in backups.items()
                         if sum(candidate_available(candidate, None, checked) for candidate in members.values()) < MIN_GROUP_CAPACITY)
        if missing:
            raise RotationConflict(f"分组 {', '.join(map(str, missing))} 有账号正在静置，"
                                   f"暂停后无法确认保留 {MIN_GROUP_CAPACITY} 个健康备用账号")
        return reserve_pause()


def account_schedule(account_id, actor, **options):
    if TUNING_ENABLED or MANUAL_PRIORITY_ENABLED or MANUAL_REST_ENABLED:
        with tuning_write_lock, store.rotation.lock:
            status, result = _account_schedule(account_id, actor, **options)
            try:
                if whole_group_tuning() or account_id in TUNING_ACCOUNTS:
                    state = account_tuner.read()
                    if account_id in registered_accounts(state) or result.get("tuning_resumed"):
                        result["tuning_hold"] = account_id in state["holds"]
                        result["tuning_schedule_hold"] = account_id in state.get("schedule_holds", ())
            except account_monitor.CARD_STORE_ERRORS:
                result["tuning_hold"] = None
            return status, result
    return _account_schedule(account_id, actor, **options)


def _account_schedule(account_id, actor, *, expected=None, desired=None, operation_id=None, acknowledge=None,
                      rest_snapshot=None):
    """Serialize local decisions across workers. Only the explicit change path can dispatch a POST."""
    path = f"/api/v1/admin/accounts/{account_id}"
    operation_id = operation_id or (secrets.token_hex(16) if desired is not None else None)

    def audit(outcome, receipt=None):
        print(json.dumps({"at": now(), "action": "account_schedulable", "operator": redact_text(actor),
                          "account_id": account_id, "desired": desired, "operation_id": receipt or operation_id,
                          "outcome": outcome}, ensure_ascii=False), flush=True)

    def observe(row):
        state = account_monitor.update_account(row, publish=False)
        seq = schedule_journal.observe(account_id, state)
        return {**state, "schedule_revision": 2 * seq + 1}

    def confirm(operation, row, availability=None):
        state = account_monitor.update_account(row, availability, publish=False)
        # Use the same path for immediate readback and late verification. A GET
        # without a pending operation, a conflict or a rejection cannot resume tuning.
        def resume(db):
            params = account_tuning.parameters(row)
            resumed = [tuner.resume_scheduled(db, account_id, params) for tuner in
                       (account_tuner, *(runtime.tuner for runtime in extra_tuning_runtimes.values()))]
            return any(resumed)

        enabling = (row["schedulable"] and operation["desired"] and can_control_tuning(actor)
                    and (TUNING_ALL or account_id in TUNING_ACCOUNTS or extra_tuning_runtimes))
        resumed = schedule_journal.finish(account_id, operation["id"], state,
                                          on_verified=resume if enabling else None)
        if resumed:
            state["tuning_resumed"] = True
        if enabling:
            # The roster may have dropped this account during a long pause.
            # Recheck membership and eligibility instead of inserting it directly.
            for runtime in (primary_tuning_runtime, *extra_tuning_runtimes.values()):
                runtime.roster_wakeup.set()
        return state

    def hold():
        state = account_tuner.read()
        changed = False
        for group, policy in site_policy_states(state):
            known = (account_id in primary_tuning_runtime.run(lambda: registered_accounts(policy)) if group is None
                     else account_id in selected_accounts(policy.get("pilot", {})))
            if known:
                account_tuning.Tuning.mark_hold(policy, account_id, schedule=True)
                changed = True
        if changed:
            account_tuner.save(state)

    intent_seq = None
    if not API_KEY:
        return 503, {"outcome": "not_sent", "error": "未配置 Sub2API 管理密钥"}
    try:
        with schedule_journal.lock(account_id):
            if (MANUAL_PRIORITY_ENABLED or MANUAL_REST_ENABLED) and rest_snapshot is None:
                state = account_tuner.read()
                if ((desired is not None and str(account_id) in state.get("manual_priorities", {}))
                        or ((desired is not None or acknowledge) and str(account_id) in state.get("manual_rests", {}))):
                    return 409, {"outcome": "not_sent", "error": "请先在账号详情核对人工调档或定时停调"}
            if extra_tuning_runtimes and desired is not None and account_has_tuning_operation(
                    account_tuner.read(), account_id, skip_current=True):
                return 409, {"outcome": "not_sent", "error": "其他调参分组有此账号的待确认操作或恢复记录"}
            pending = schedule_journal.pending(account_id)
            try:
                client = Client(BASE_URL, API_KEY)
                membership_version = store.rotation.file_signature if STOCK_ROTATION and desired is False else None
                row = read_schedule(client, path, account_id)
            except (APIError, HTTPException, OSError):
                audit("precheck_failed")
                if pending or desired is None:
                    return 502, {"outcome": "unavailable", "error": "暂时无法核对该账号的调度状态"}
                return 502, {"outcome": "not_sent", "error": "无法读取上游账号，本次请求未更改调度"}
            if desired is None and not acknowledge and operation_id:
                # Serialize a no-intent observation with any delayed dispatch
                # carrying that ID, even when another operator has an open intent.
                schedule_journal.begin(account_id, operation_id, None)
            if pending:
                if desired is not None or (acknowledge and acknowledge != pending["id"]):
                    return 409, schedule_pending(account_id, pending)
                if row["schedulable"] != bool(pending["desired"]) and not acknowledge:
                    return 200, schedule_pending(account_id, pending, row["schedulable"])
                if TUNING_ENABLED and pending["desired"] == 0:
                    hold()
                state = confirm(pending, row)
                audit("acknowledged" if acknowledge else "verified", pending["id"])
                return 200, {**state, "outcome": "verified", "operation_id": pending["id"],
                             "schedule_revision": 2 * pending["seq"] + 1}
            if acknowledge:
                return 409, {"outcome": "rejected", "error": "该调度记录已变化，请重新核对"}
            if desired is None:
                return 200, {**observe(row), "outcome": "verified"}
            if row["schedulable"] != expected:
                return 409, {**observe(row), "outcome": "conflict",
                             "error": "调度状态已变化，请核对后再操作"}
            if desired == expected:
                return 200, {**observe(row), "outcome": "verified"}
            try:
                capacity_check = check_tuned_pause(account_id, row, actor) if TUNING_ENABLED and desired is False else None

                def revalidate():
                    if capacity_check:
                        capacity_check()
                    if rest_snapshot is not None:
                        revalidate_manual_rest(account_id, row, rest_snapshot, desired)

                intent_seq = begin_schedule_change(client, account_id, row, operation_id, desired, membership_version,
                                                   revalidate=revalidate)
            except RotationConflict as exc:
                audit("capacity_blocked")
                return 409, {"outcome": "not_sent", "error": str(exc)}
            except (RotationStorageError, CapacityDeferred, APIError, OSError, HTTPException):
                audit("capacity_unavailable")
                if rest_snapshot is not None:
                    return 503, {"outcome": "not_sent", "error": "无法核实定时停调的账号状态或备用容量，未更改接单状态"}
                return 503, {"outcome": "not_sent", "error": "无法核实静置分组的备用容量，本次未暂停"}
            if not intent_seq:
                return 409, {**observe(row), "outcome": "rejected",
                             "error": "此调度请求已处理，请核对当前状态"}
            audit("requested")
            operation = {"id": operation_id, "desired": desired, "seq": intent_seq}
            try:
                writer = Client(BASE_URL, SCHEDULING_API_KEY) if SCHEDULING_API_KEY else client
                result = writer.post(path + "/schedulable", {"schedulable": desired})
                if isinstance(result, dict) and result.get("code") not in (None, 0, 200):
                    raise APIError("主站未确认调度写入")
            except RejectedWrite as exc:
                state = account_monitor.update_account(row, publish=False)
                schedule_journal.finish(account_id, operation_id, state)
                audit("rejected")
                error = ("上游拒绝更改调度，请检查该账号的 accounts.status 权限" if exc.status in (401, 403)
                         else "上游已拒绝此次调度更改")
                return (403 if exc.status in (401, 403) else exc.status), {
                    **state, "outcome": "rejected", "error": error, "schedule_revision": 2 * intent_seq + 1}
            except (APIError, HTTPException, OSError):
                pass  # Only an authoritative account read may confirm this change.
            if TUNING_ENABLED and desired is False:
                hold()
            try:
                row = read_schedule(client, path, account_id)
            except (APIError, HTTPException, OSError):
                audit("unconfirmed")
                return 502, schedule_pending(account_id, operation)
            if row["schedulable"] != desired:
                audit("unconfirmed")
                return 502, schedule_pending(account_id, operation, row["schedulable"])
            availability = None
            if desired:
                try:
                    data = unwrap(client.get("/api/v1/admin/ops/account-availability"))
                    states = data.get("account") if isinstance(data, dict) else None
                    if isinstance(states, dict):
                        availability = states.get(str(account_id))
                except (APIError, HTTPException, OSError):
                    pass
            state = confirm(operation, row, availability)
            audit("confirmed")
            return 200, {**state, "outcome": "confirmed", "operation_id": operation_id, "schedule_revision": 2 * intent_seq + 1}
    except account_monitor.CARD_STORE_ERRORS:
        audit("journal_unavailable")
        if intent_seq:
            return 503, schedule_pending(account_id, {"id": operation_id, "desired": desired, "seq": intent_seq})
        return 503, {"outcome": "unavailable", "error": "调度记录暂不可用，请稍后核对"}




LOG_PAGE_SIZE = 20
LOG_BROWSE_LIMIT = 5_000_000
log_page_slots = threading.BoundedSemaphore(3)


def request_log_page(client, start, end, number, filters=None):
    query = {"start_time": utc_iso(datetime.fromtimestamp(start, timezone.utc)),
             "end_time": utc_iso(datetime.fromtimestamp(end, timezone.utc)),
             "page_size": str(LOG_PAGE_SIZE), "page": str(number)}
    query.update(filters or {})
    source = "logs"
    try:
        raw = client.get(ENDPOINTS[source], query)
    except APIError as exc:
        if not str(exc).startswith(f"HTTP 404 {ENDPOINTS[source]}:"):
            raise
        if query.pop("kind", None) == "success":
            return {"rows": [], "total": 0, "truncated": False, "page": number,
                    "source": "request", "success_unavailable": True}
        source = "request"
        raw = client.get(ENDPOINTS[source], query)
    meta = page_meta(raw)
    total = meta.get("total")
    batch = rows(raw)
    if (total is None or total < 0 or meta.get("page", number) != number
            or meta.get("page_size", LOG_PAGE_SIZE) != LOG_PAGE_SIZE):
        raise APIError("主站返回了不完整的分页数据")
    expected_rows = min(LOG_PAGE_SIZE, max(0, total - (number - 1) * LOG_PAGE_SIZE))
    if len(batch) != expected_rows:
        raise APIError("主站返回了不完整的分页数据")
    fields = ("created_at", "status", "status_code", "account_id", "account_name", "group_id",
              "group_name", "platform", "model", "duration_ms", "first_token_ms", "completion_tokens", "stream")
    result = []
    for item in batch:
        row = normalize_log(item)
        for key, names in (("account", store.account_names), ("group", store.group_names)):
            row[key + "_name"] = names.get(str(row[key + "_id"]), row[key + "_name"])
        if source == "request":
            row["status"] = "error"
        result.append({k: v for k in fields if isinstance(v := row.get(k), (str, int, float, bool))})
    return {"rows": sanitize(result), "total": min(total, LOG_BROWSE_LIMIT), "truncated": total > LOG_BROWSE_LIMIT,
            "page": number, "source": source}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def allowed_host(self) -> bool:
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def allowed_write(self) -> bool:
        origin = self.headers.get("Origin")
        token = self.headers.get("X-Ops-Token", "")
        return (self.allowed_host()
                and (not origin or origin in {f"{scheme}://{host}" for host in ALLOWED_HOSTS for scheme in ("http", "https")})
                and secrets.compare_digest(token.encode(), WRITE_TOKEN.encode()))

    def read_write_payload(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > 65536:
            raise ValueError("请求体超过 64 KiB 上限")
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return payload

    def send_bytes(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status: int, payload: Any, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = dict(extra or {})
        if len(body) >= 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower():
            body = gzip.compress(body, compresslevel=5)
            headers["Content-Encoding"] = "gzip"
            headers["Vary"] = "Accept-Encoding"
        self.send_bytes(status, body, "application/json; charset=utf-8", headers)

    def send_status(self, query: dict[str, list[str]], actor: str) -> None:
        start, end = query_number(query, "start"), query_number(query, "end")
        include_logs = query.get("logs") != ["paged"]
        tag, payload = store.snapshot(start, end, include_logs=include_logs)
        payload["tuning"].update(tuning_controls(actor))
        payload["capabilities"] = {"management":True,"usage":True,"model_stats":True,"execution_records":1}
        # The operator's permissions and the runtime switch change independently of polls.
        control_tag = hashlib.sha256(json.dumps(payload["tuning"], sort_keys=True).encode()).hexdigest()[:16]
        tag = tag[:-1] + '|' + control_tag + '"'
        if not include_logs:
            # Incremental error lists cover only 30 minutes. The summary always uses the selected timeline.
            if "model_start" in query or "model_end" in query:
                start, end = query_number(query, "model_start"), query_number(query, "model_end")
            payload["model_stats"] = store.model_snapshot(start, end)
            model_tag = hashlib.sha256(json.dumps(payload["model_stats"], sort_keys=True).encode()).hexdigest()[:16]
            tag = tag[:-1] + '|paged|' + model_tag + '"'
        if self.headers.get("If-None-Match") == tag:
            return self.send_bytes(304, b"", "application/json; charset=utf-8", {"ETag": tag})
        self.send_json(200, payload, {"ETag": tag})

    def send_usage(self, path, query):
        def read(endpoint, params):
            try:
                response = Client(BASE_URL, API_KEY).get(endpoint, params)
                if isinstance(response, dict) and response.get("code") not in (None, 0, 200):
                    raise usage.Unavailable("主站拒绝用量查询")
                payload = unwrap(response)
            except APIError as exc:
                if str(exc).startswith("HTTP 429 "):
                    raise usage.Unavailable("主站用量查询频繁，请稍后重试") from None
                raise usage.Unavailable("无法读取主站用量，请检查连接和管理密钥的读取权限") from None
            if not isinstance(payload, dict):
                raise usage.Unavailable("主站用量响应无效")
            return payload

        max_age = max(3 * POLL_SECONDS, 180)
        try:
            if path == "/api/usage/catalog":
                result = usage.catalog(store, max_age)
            else:
                result = usage.report(query, store, read, max_age, scoped=limited_admin_key(API_KEY))
        except usage.Busy as exc:
            return self.send_json(429, {"error": str(exc), "retry_after": exc.delay}, {"Retry-After": str(exc.delay)})
        except usage.InvalidQuery as exc:
            return self.send_json(400, {"error": str(exc)})
        except usage.Unavailable as exc:
            return self.send_json(503, {"error": str(exc)})
        self.send_json(200, sanitize(result))

    def send_accounts(self, actor: str, *, force: bool = False) -> None:
        try:
            snapshot = account_monitor.snapshot(force=force)
        except account_monitor.SnapshotUnavailable as exc:
            return self.send_json(503, {"error": str(exc)})
        readonly_reason = schedule_readonly_reason(actor)
        can_schedule = not readonly_reason
        schedule_error = ""
        schedule_changes = {}
        if can_schedule:
            try:
                schedule_changes = schedule_journal.changes(snapshot)
            except account_monitor.CARD_STORE_ERRORS:
                can_schedule = False
                schedule_error = "调度记录不可读取，暂时无法更改调度"
        can_use = can_reset_cards(actor)
        if not ACCOUNT_RESET_CARDS_ENABLED:
            card_readonly_reason = "服务端未开启重置卡写入"
        elif not can_use:
            card_readonly_reason = "当前登录身份未获用卡授权"
        elif not API_KEY.startswith("adm_sc_"):
            card_readonly_reason = "采集密钥只能读取缓存卡数，用卡需实时卡数"
        else:
            card_readonly_reason = account_monitor.reset_card_writer_error()
        card_operations = {}
        store_error = ""
        if can_use:
            try:
                card_operations = reset_card_actions.latest_for(row["id"] for row in snapshot["accounts"])
            except account_monitor.CARD_STORE_ERRORS:
                can_use = False
                store_error = "用卡记录不可读取，暂时无法使用重置卡"
        # The directory is cached, while permission to view a private receipt
        # can change immediately. Check active holds before historical receipts.
        active = [account_id for account_id, state in schedule_changes.items() if "schedule_operation_id" in state]
        active.extend(int(key) for key, op in card_operations.items() if op["outcome"] in ("pending", "unknown"))
        access, live = account_monitor.receipt_access(chain(active, schedule_changes, map(int, card_operations)))
        verified = {account_id for account_id, status in access.items() if status == "visible"}
        statuses = set(access.values())
        notes = []
        if "denied" in statuses:
            notes.append("已隐藏当前无权读取的账号")
        if "unavailable" in statuses:
            notes.append("暂时无法核验部分账号权限，可在账号行单独核对")
        if "deferred" in statuses:
            notes.append("部分操作记录超过本次核验预算，可在账号行单独核对")
        rows = []
        for row in snapshot["accounts"]:
            account_id = row["id"]
            if access.get(account_id) == "denied":
                continue
            if account_id in verified and account_id in schedule_changes:
                change = schedule_changes[account_id]
                if "schedule_operation_id" not in change:
                    observed = live[account_id]
                    # Detail omits availability. Keep verified health for the
                    # same active flag, but never replace a newer flag with it.
                    if (observed["schedulable"] is not change["schedulable"] or observed["status"] != "状态待确认"
                            or change["status"] not in ("正常", "429 / 限流", "上游拥载", "不可用")):
                        change = {**change, **observed}
                row = {**row, **change}
            rows.append(row)
        reviews = []
        if TUNING_ENABLED:
            try:
                tuning = active_tuner().read()
                registered = registered_accounts(tuning)
                can_manage = can_schedule and named_tuning_operator(actor)
                if can_manage:
                    if tuning["trial"]:
                        trial = active_tuner().review_ticket(tuning)
                        if trial:
                            reviews = [trial]
                    else:
                        reviews = [ticket for ticket in account_policy.tickets(tuning, registered)
                                   if EventBackend.can_review(tuning, ticket["account_id"])
                                   and access.get(ticket["account_id"]) != "denied"]
                rows = [{**row, "tuning": tuning_display(row, tuning, snapshot, can_resume=can_manage)}
                        if row["id"] in registered else row for row in rows]
            except (*account_monitor.CARD_STORE_ERRORS, ValueError):
                notes.append("自动调参状态暂不可读取")
        options = tuning_group_options(actor)
        self.send_json(200, {**snapshot, "tuning_review": reviews[0] if reviews else None, "tuning_reviews": reviews,
                             "tuning_group_id": next(iter(tuning_groups())) if (
                                 len(tuning_groups()) == 1 and named_tuning_operator(actor)) else None,
                             "tuning_group_options": options,
                             "tuning_health": tuning_context.get().status if TUNING_ENABLED else None, "accounts": rows, "total": len(rows), "scheduling_enabled": can_schedule,
                             "manual_priority_enabled": can_schedule and can_edit_site_priority(actor),
                             "manual_rest_enabled": can_schedule and can_control_manual_rest(actor),
                             "manual_group_rest_enabled": False,
                             "manual_config_enabled": can_schedule and can_edit_site_config(actor),
                             "manual_priority_reason": schedule_error or site_control_reason(
                                 actor, MANUAL_PRIORITY_ENABLED, "OPS_ACCOUNT_MANUAL_PRIORITY_ENABLED"),
                             "manual_rest_reason": schedule_error or site_control_reason(
                                 actor, MANUAL_REST_ENABLED, "OPS_ACCOUNT_MANUAL_REST_ENABLED"),
                             "manual_config_reason": schedule_error or site_config_reason(actor),
                             "schedule_store_error": schedule_error, "scheduling_readonly_reason": readonly_reason or schedule_error,
                             "reset_cards_enabled": can_use and not card_readonly_reason,
                             "reset_card_receipts_enabled": can_use,
                             "reset_cards_readonly_reason": store_error or card_readonly_reason,
                             "current_operator": redact_plain_text(actor),
                             "reset_card_operations": {k: v for k, v in card_operations.items() if int(k) in verified},
                             "schedule_review_accounts": sorted(aid for aid in schedule_changes
                                 if access.get(aid) in {"deferred", "unavailable"}),
                             "private_access_partial": bool(statuses & {"deferred", "unavailable"}),
                             "verified_private_accounts": sorted(verified) if notes else [], "private_access_note": " · ".join(notes),
                             "reset_card_store_error": store_error})

    def allow_card_record(self, account_id: int) -> bool:
        if account_id < 2**63:
            status, _ = account_monitor.query_reset_cards(account_id, identity_only=True)
            if status == 200:
                return True
            if status >= 500 or status == 429:
                self.send_json(503, {"error": "暂时无法核验账号访问权限"})
                return False
        self.send_json(404, {"error": "没有可访问的用卡记录"})
        return False

    def scoped_tuning_request(self, handle, *, write=False):
        parsed = urllib.parse.urlsplit(self.path)
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        groups = [value for key, value in pairs if key == "tuning_group"]
        if not groups:
            return handle()
        supported = (parsed.path in ("/api/refresh", "/api/accounts/refresh") or parsed.path.startswith("/api/tuning/")
                     or re.fullmatch(r"/api/accounts/[1-9][0-9]*/(?:priority|tuning/(?:resume|hold))", parsed.path)) if write else (
                         parsed.path in {"/api/status", "/api/accounts", "/api/quality", "/api/tuning/logs"})
        if not supported:
            return handle()
        if len(groups) != 1 or not re.fullmatch(r"[1-9][0-9]{0,17}", groups[0]):
            return self.send_json(400, {"error": "无效的调参分组"})
        try:
            actor = self.operator()
        except ValueError as exc:
            return self.send_json(403, {"error": str(exc)})
        if not named_tuning_operator(actor):
            return self.send_json(403, {"error": "当前操作员无分组调参权限"})
        group = int(groups[0])
        runtime = primary_tuning_runtime if TUNING_GROUPS == {group} else extra_tuning_runtimes.get(group)
        if runtime is None:
            return self.send_json(404, {"error": "此分组未登记调参授权"})
        path = self.path
        query = urllib.parse.urlencode([(key, value) for key, value in pairs if key != "tuning_group"])
        try:
            self.path = urllib.parse.urlunsplit(parsed._replace(query=query))
            return runtime.run(handle)
        finally:
            self.path = path

    def do_GET(self) -> None:
        if not self.allowed_host():
            return self.send_json(403, {"error": "仅允许已配置的本机地址"})
        return self.scoped_tuning_request(self.handle_get)

    def handle_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        local_healthcheck = parsed.path == "/health" and is_loopback_bind(self.client_address[0])
        actor = ""
        if not local_healthcheck:
            try:
                actor = self.operator()
            except ValueError as exc:
                return self.send_json(403, {"error": str(exc)})
        if parsed.path in {"/", "/index.html"}:
            return self.send_bytes(200, read_html(actor).encode("utf-8"), "text/html; charset=utf-8")
        if parsed.path in {"/monitor-shell.js", "/monitor-shell.css", "/usage.js", "/quality.js", "/schedule.js",
                           "/manage.js"} or (ACCOUNT_MONITOR_ENABLED and parsed.path == "/accounts.js"):
            content_type = "text/css" if parsed.path.endswith(".css") else "application/javascript"
            return self.send_bytes(200, (ROOT / parsed.path[1:]).read_bytes(), content_type + "; charset=utf-8")
        if parsed.path in {"/api/usage", "/api/usage/catalog"}:
            return self.send_usage(parsed.path, urllib.parse.parse_qs(parsed.query, keep_blank_values=True))
        if parsed.path == "/api/management/overview":
            if not can_open_management(actor):
                return self.send_json(403, {"error": "需要具名管理员身份"})
            try:
                return self.send_json(200, management_overview(actor))
            except (account_monitor.SnapshotUnavailable, usage.Unavailable) as exc:
                return self.send_json(503, {"error": str(exc)})
        if parsed.path == "/api/management/pending-operations":
            if not can_close_missing_account(actor):
                return self.send_json(403, {"error": "当前操作员无异常结案权限"})
            try:
                return self.send_json(200, {"operations": management_pending_operations(actor)})
            except (*account_monitor.CARD_STORE_ERRORS, KeyError, TypeError, ValueError):
                return self.send_json(503, {"error": "操作账本暂不可读"})
        if (parsed.path in {"/usage", "/usage/", "/manage", "/manage/"}
                or (ACCOUNT_MONITOR_ENABLED and parsed.path in {"/accounts", "/accounts/"})):
            if parsed.path.startswith("/manage"):
                if not can_open_management(actor):
                    return self.send_json(403, {"error": "需要具名管理员身份"})
                origin = admin_console_origin()
                if not origin:
                    return self.send_json(503, {"error": "主站后台地址未配置"})
                page = (ROOT / "manage.html").read_text(encoding="utf-8").replace(
                    "__ADMIN_ORIGIN__", html.escape(origin, quote=True)).replace(
                    "__ACCOUNT_NAV_HIDDEN__", "" if ACCOUNT_MONITOR_ENABLED else "hidden").replace(
                    "__OPS_WRITE_TOKEN__", WRITE_TOKEN if can_close_missing_account(actor) else "")
            elif parsed.path.startswith("/usage"):
                page = (ROOT / "usage.html").read_text(encoding="utf-8").replace(
                    "__ACCOUNT_NAV_HIDDEN__", "" if ACCOUNT_MONITOR_ENABLED else "hidden")
            else:
                page = (ROOT / "accounts.html").read_text(encoding="utf-8").replace("__OPS_WRITE_TOKEN__", WRITE_TOKEN)
            policy = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                      "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            return self.send_bytes(200, console_navigation(page, actor).encode(), "text/html; charset=utf-8",
                                   {"Content-Security-Policy": policy})
        if ACCOUNT_MONITOR_ENABLED and parsed.path == "/api/accounts":
            return self.send_accounts(actor)
        schedule = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,18})/schedulable", parsed.path)
        if ACCOUNT_MONITOR_ENABLED and schedule:
            if not self.allowed_write() or not can_schedule_accounts(actor):
                return self.send_json(403, {"error": "当前请求未获授权核对调度"})
            account_id = int(schedule[1])
            ids = query.get("operation_id", [])
            if account_id >= 2**63 or (ids and (len(ids) != 1 or not re.fullmatch("[0-9a-f]{32}", ids[0]))):
                return self.send_json(400, {"error": "无效账号或调度记录"})
            status, result = account_schedule(account_id, actor, operation_id=ids[0] if ids else None)
            return self.send_json(status, result)
        receipt = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,18})/reset-cards/operations/([0-9a-f]{32}|latest)", parsed.path)
        if ACCOUNT_MONITOR_ENABLED and receipt:
            if not can_reset_cards(actor):
                return self.send_json(403, {"error": "当前操作员未获授权查看用卡记录"})
            account_id = int(receipt[1])
            if self.allow_card_record(account_id):
                if receipt[2] == "latest":
                    try:
                        result = {"operation": reset_card_actions.latest_for([account_id]).get(str(account_id))}
                        status = 200
                    except account_monitor.CARD_STORE_ERRORS:
                        status, result = 503, {"error": "暂时无法取得用卡记录"}
                else:
                    status, result = reset_card_actions.find(account_id, receipt[2])
                self.send_json(status, result)
            return
        cards = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,18})/reset-cards", parsed.path)
        if ACCOUNT_MONITOR_ENABLED and cards:
            if query.get("prepare") == ["1"]:
                if not self.allowed_write() or not can_reset_cards(actor):
                    return self.send_json(403, {"error": "当前请求未获授权使用重置卡"})
                seen = self.headers.get("X-Ops-Seen-Card-Operation")
                if seen is not None and seen != "none" and not re.fullmatch("[0-9a-f]{32}", seen):
                    return self.send_json(400, {"error": "无效的前次用卡记录"})
                status, result = reset_card_actions.prepare(int(cards[1]), actor, seen=seen)
            else:
                status, result = account_monitor.query_reset_cards(int(cards[1]), quota_sample_only=query.get("sample") == ["1"])
            return self.send_json(status, result)
        if parsed.path == "/health":
            health = store.health()
            return self.send_json(200 if health["ok"] else 503, health)
        if parsed.path == "/api/request-logs":
            start, end = query_number(query, "start"), query_number(query, "end")
            page = query.get("page", ["1"])[0]
            coverage = query.get("coverage", [])
            stamp = time.time()
            if (start is None or end is None or not 0 <= start < end <= stamp + 120
                    or coverage not in ([], ["retained"])
                    or (not coverage and end - start > (DATA_RETENTION_HOURS + 1) * 3600)
                    or not re.fullmatch(r"[1-9][0-9]{0,5}", page)
                    or int(page) > LOG_BROWSE_LIMIT // LOG_PAGE_SIZE):
                return self.send_json(400, {"error": "请选择有效的时间范围和页码"})
            filters = {}
            for field in ("account_id", "group_id", "kind", "model"):
                values = query.get(field, [])
                if not values:
                    continue
                value = values[0]
                if (len(values) != 1
                        or (field.endswith("_id") and (not re.fullmatch("[1-9][0-9]{0,18}", value) or int(value) >= 2**63))
                        or (field == "kind" and value not in {"success", "error"})
                        or (field == "model" and (not 0 < len(value) <= 160 or not value.isprintable()))):
                    return self.send_json(400, {"error": "请求日志筛选条件无效"})
                filters[field] = value
            window = {}
            if coverage:
                oldest_ms = math.ceil((stamp - DATA_RETENTION_HOURS * 3600) * 1000)
                effective_ms = max(round(start * 1000), oldest_ms)
                window = {"start": effective_ms, "end": round(end * 1000), "limited": start < oldest_ms / 1000}
                if effective_ms >= window["end"]:
                    return self.send_json(200, {"rows": [], "total": 0, "truncated": False,
                                                "page": int(page), "source": None, "window": None})
                start = effective_ms / 1000
            if not log_page_slots.acquire(blocking=False):
                return self.send_json(429, {"error": "日志查询繁忙，请稍后刷新"})
            try:
                result = request_log_page(Client(BASE_URL, API_KEY), start, end, int(page), filters)
                if coverage:
                    result["window"] = window
                return self.send_json(200, result)
            except (APIError, OSError, HTTPException):
                return self.send_json(502, {"error": "主站请求日志暂不可查，请稍后刷新"})
            finally:
                log_page_slots.release()
        if parsed.path == "/api/status":
            return self.send_status(query, actor)
        if parsed.path == "/api/tuning/logs":
            pages = query.get("page", ["1"])
            if len(pages) != 1 or not re.fullmatch(r"[1-9][0-9]{0,4}", pages[0]):
                return self.send_json(400, {"error": "无效的日志页码"})
            kind = query.get("kind", ["all"])
            if kind not in (["priority"], ["membership"], ["all"], ["rest"]):
                return self.send_json(400, {"error": "无效的日志类型"})
            if not TUNING_ENABLED and not active_tuner().ledger.database.exists():
                return self.send_json(200, {"page": 1, "total": 0, "rows": []})
            try:
                if kind == ["rest"]:
                    tuning, result = active_tuner().rest_history(int(pages[0]), account_policy.RETURNABLE_RESTS)
                else:
                    result = active_tuner().journal(int(pages[0]), priority_only=kind == ["priority"],
                                                   membership_only=kind == ["membership"])
                    tuning = active_tuner().read()
            except (*account_monitor.CARD_STORE_ERRORS, ValueError, TypeError):
                return self.send_json(503, {"error": "调参记录暂不可读"})
            with store.lock:
                names = store.account_names if store.value["sources"]["accounts"]["state"] == "ok" else {}
            authorized = named_tuning_operator(actor)
            result["rests"] = breaker_status(tuning, names, can_control_tuning(actor))
            result["paused"] = bool(tuning.get("paused"))
            result["now"] = time.time()
            for row in result["rows"]:
                if not authorized:
                    row.pop("actor", None)
                    row.pop("reviewer", None)
                    for field in ("original_group", "groups_before", "groups_after"):
                        row.pop(field, None)
                for field in ("members", "added", "removed"):
                    if not authorized or any(str(i) not in names for i in row.get(field, [])):
                        row.pop(field, None)
                if "account_id" not in row:
                    continue
                if row["account_id"] in names:
                    row["account_name"] = names[row["account_id"]]
                elif row.get("kind") != "missing_account" or not can_close_missing_account(actor):
                    stamp = row["at"]
                    row.clear()
                    row.update(kind="hidden", at=stamp)
            return self.send_json(200, sanitize(result))
        if parsed.path == "/api/quality":
            if query.get("view") == ["recent-tps"]:
                result = store.recent_tps_snapshot(actor)
            else:
                result = store.quality_snapshot(review=query.get("view") == ["accounts"])
            return self.send_json(503 if "error" in result else 200, result)
        self.send_bytes(404, b'{"error":"not found"}', "application/json; charset=utf-8")

    def do_POST(self) -> None:
        try:
            return self.scoped_tuning_request(self.handle_post, write=True)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"error": redact_text(str(exc))})
        except RotationConflict as exc:
            return self.send_json(409, {"error": str(exc)})
        except RotationStorageError as exc:
            with store.lock:
                store.revision += 1
            return self.send_json(503, {"error": str(exc)})

    def send_rotation(self, **fields: Any) -> None:
        return self.send_json(200, {**fields, "rotation": sanitize(store.rotation.snapshot())})

    def operator(self) -> str:
        if not AUDIT_PROXY_SECRET:
            if REMOTE_BIND_REQUIRES_OPERATOR:
                raise ValueError("远程监听必须配置反向代理身份校验")
            return "本机操作（未识别个人）"
        supplied = self.headers.get("X-Ops-Proxy-Secret", "")
        actor = self.headers.get("X-Ops-Operator", "").strip()
        if (len(AUDIT_PROXY_SECRET) < 32 or not secrets.compare_digest(supplied.encode(), AUDIT_PROXY_SECRET.encode())
                or not actor or len(actor) > 120 or not actor.isprintable()):
            raise ValueError("需要反向代理提供已认证的操作员身份")
        return actor

    def handle_post(self) -> None:
        if not self.allowed_write():
            return self.send_json(403, {"error": "请求来源验证失败"})
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            actor = self.operator()
        except ValueError as exc:
            return self.send_json(403, {"error": str(exc)})
        if ACCOUNT_MONITOR_ENABLED and parsed.path == "/api/accounts/refresh":
            self.read_write_payload()
            return self.send_accounts(actor, force=True)
        if parsed.path == "/api/management/close-missing-account":
            try:
                status, result = close_missing_account(actor, self.read_write_payload())
            except BlockingIOError:
                return self.send_json(409, {"error": "账号操作正在核验，请稍后再试"})
            except (APIError, HTTPException, *account_monitor.CARD_STORE_ERRORS):
                return self.send_json(503, {"error": "无法核对主站或保存结案，原记录仍需核对"})
            return self.send_json(status, result)
        site_schedule_route = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,15})/(site-priority|manual-rest)", parsed.path)
        if site_schedule_route and not parsed.query:
            aid = int(site_schedule_route[1])
            if aid >= 2**53:
                return self.send_json(400, {"error": "账号 ID 超出支持范围"})
            try:
                run = site_priority if site_schedule_route[2] == "site-priority" else manual_rest
                status, result = run(aid, actor, self.read_write_payload())
            except BlockingIOError:
                return self.send_json(409, {"error": "账号操作正在核验，请稍后重新读取主站"})
            except (APIError, RotationStorageError, CapacityDeferred, HTTPException, *account_monitor.CARD_STORE_ERRORS):
                return self.send_json(503, {"error": "读取或操作未确认，请先查询主站及回执"})
            return self.send_json(status, result)
        priority = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,15})/priority", parsed.path)
        if ACCOUNT_MONITOR_ENABLED and priority:
            if not can_control_tuning(actor):
                return self.send_json(403, {"error": "当前操作员没有优先级写入权限"})
            payload = self.read_write_payload()
            if (parsed.query or set(payload) != {"expected", "priority", "priority_ref"}
                    or not isinstance(payload["priority_ref"], str)
                    or not re.fullmatch("[0-9a-f]{24}", payload["priority_ref"])):
                return self.send_json(400, {"error": "请刷新并选择优先级"})
            try:
                status, result = manual_priority(int(priority[1]), payload["expected"], payload["priority"],
                                                 payload["priority_ref"], actor)
            except (RuntimeError, *account_monitor.CARD_STORE_ERRORS, KeyError, TypeError, ValueError, HTTPException):
                return self.send_json(503, {"outcome": "pending", "error": "优先级未确认，请刷新并核对调参日志"})
            return self.send_json(status, result)
        use_card = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,18})/reset-cards/use", parsed.path)
        if ACCOUNT_MONITOR_ENABLED and use_card:
            if not can_reset_cards(actor):
                return self.send_json(403, {"outcome": "rejected", "error": "当前操作员未获授权使用或核对重置卡"})
            account_id = int(use_card[1])
            payload = self.read_write_payload()
            if set(payload) == {"acknowledge_operation_id"}:
                operation_id = payload["acknowledge_operation_id"]
                if not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id):
                    return self.send_json(400, {"outcome": "rejected", "error": "无效的用卡操作 ID"})
                if self.allow_card_record(account_id):
                    status, result = reset_card_actions.acknowledge(account_id, actor, operation_id)
                    print(json.dumps({"action": "reset_card_review", "at": now(), "operator": redact_text(actor),
                                      "account_id": account_id, "operation_id": operation_id,
                                      "outcome": result["outcome"]}, ensure_ascii=False), flush=True)
                    self.send_json(status, result)
                return
            token = payload.get("use_token")
            if (account_id >= 2**63 or set(payload) != {"use_token"} or not isinstance(token, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)):
                return self.send_json(400, {"outcome": "rejected", "error": "无效的账号或用卡确认凭证"})
            audit = {"action": "reset_card_use", "operator": redact_text(actor), "account_id": account_id}
            print(json.dumps({**audit, "at": now(), "outcome": "received"}, ensure_ascii=False), flush=True)
            status, result = reset_card_actions.use(account_id, actor, token)
            print(json.dumps({**audit, "at": now(), "outcome": result["outcome"],
                              "operation_id": result.get("operation", {}).get("id")}, ensure_ascii=False), flush=True)
            return self.send_json(status, result)
        if parsed.path == "/api/tuning/return":
            if not can_control_tuning(actor):
                return self.send_json(403, {"error": "当前操作员无恢复权限"})
            payload = self.read_write_payload()
            aid, ref = payload.get("account_id"), payload.get("return_ref")
            if (set(payload) != {"account_id", "return_ref"} or not isinstance(aid, str)
                    or not re.fullmatch(r"[1-9][0-9]{0,17}", aid)
                    or not isinstance(ref, str) or not re.fullmatch(r"[a-f0-9]{24}", ref)):
                return self.send_json(400, {"error": "请从当前静置列表选择账号"})
            try:
                error = manual_return(int(aid), ref, actor)
            except BlockingIOError:
                return self.send_json(409, {"error": "正在处理调参，请刷新静置列表后再试"})
            except (RuntimeError, *account_monitor.CARD_STORE_ERRORS, ValueError, TypeError, KeyError,
                    AttributeError, HTTPException):
                return self.send_json(503, {"error": "恢复结果未确认，请刷新核对回执和权限，勿重复提交"})
            if error:
                return self.send_json(409, {"error": error})
            return self.send_json(200, {"restored": True, "account_id": aid})
        if parsed.path in ("/api/tuning/all/preview", "/api/tuning/all/start", "/api/tuning/rules"):
            if not can_control_tuning(actor):
                return self.send_json(403, {"error": "当前操作员无调参权限"})
            payload = self.read_write_payload()
            action = parsed.path.rsplit("/", 1)[1]
            fields = {"group_id", "version", "key_ref"}
            if action == "start" and whole_group_tuning():
                fields.add("auto_enroll")
            if action == "preview" and payload.get("explain") is True:
                fields.add("explain")
            if action != "preview":
                fields.update(("members", "rules"))
            rules = payload.get("rules")
            members = payload.get("members")
            if (set(payload) != fields or not account_policy.positive(payload.get("group_id"))
                    or type(payload.get("version")) is not int or payload["version"] < 0
                    or not isinstance(payload.get("key_ref"), str) or not payload["key_ref"]
                    or (action != "preview" and (
                        not isinstance(members, list) or (action == "start" and not members)
                        or ("auto_enroll" in fields and payload.get("auto_enroll") is not True)
                        or not all(account_policy.positive(i) for i in members)
                        or members != sorted(set(members)) or not isinstance(rules, dict)
                        or set(rules) not in ({"ttft", "breaker"}, {"ttft", "breaker", "tps"})
                        or any(type(v) is not bool for v in rules.values())))):
                return self.send_json(400, {"error": "请核对分组、开关、授权标识和完整名单"})
            args = (payload["group_id"], payload["version"], actor, payload["key_ref"], members, rules)
            try:
                if action == "rules":
                    error = change_rules(*args)
                else:
                    if not scope_slots.acquire(blocking=False):
                        return self.send_json(409, {"error": "正在核对账号，请稍后刷新"})
                    try:
                        error, result = full_scope(*args, auto_enroll=payload.get("auto_enroll", False),
                                                   explain=payload.get("explain", False))
                    finally:
                        scope_slots.release()
                if error:
                    return self.send_json(409, {"error": error})
                return self.send_json(200, result if action == "preview" else tuning_controls(actor))
            except ScopeReadError as exc:
                return self.send_json(503, {"error": str(exc)})
            except (*account_monitor.CARD_STORE_ERRORS, RotationStorageError):
                return self.send_json(503, {"error": "调参账本或静置记录不可用，请核对存储状态"})
            except (RuntimeError, ValueError, TypeError, KeyError,
                    AttributeError, HTTPException):
                reason = "未能完整读取分组和账号数据" if action == "preview" else "无法完整核对账号、采样或策略记录"
                return self.send_json(503, {"error": reason+"，请刷新确认状态"})
        if parsed.path in ("/api/tuning/preview", "/api/tuning/rollout"):
            if not can_control_tuning(actor):
                return self.send_json(403, {"error": "当前操作员无调参权限"})
            payload = self.read_write_payload()
            preview = parsed.path.endswith("/preview")
            fields = {"account_id", "group_id", "version"}
            if not preview:
                fields.add("members")
            if (set(payload) != fields or not account_policy.positive(payload["account_id"])
                    or not account_policy.positive(payload["group_id"]) or type(payload["version"]) is not int
                    or payload["version"] < 0 or (not preview and not isinstance(payload["members"], list))):
                return self.send_json(400, {"error": "请确认账号、范围和版本"})
            try:
                error, allowed = rollout(payload["account_id"], payload["group_id"], payload["version"],
                                         actor, payload.get("members"))
            except (RuntimeError, *account_monitor.CARD_STORE_ERRORS, ValueError, TypeError, KeyError, HTTPException):
                return self.send_json(503, {"error": "账号范围核对失败，刷新后请核实原名单"})
            if error:
                return self.send_json(409, {"error": error})
            return self.send_json(200, {"eligible": allowed} if preview else tuning_controls(actor))
        if parsed.path == "/api/tuning/retire":
            try:
                status, result = retire_tuning_group(actor, self.read_write_payload())
            except BlockingIOError:
                return self.send_json(409, {"error": "该组正在核对，请稍后再试"})
            except account_monitor.CARD_STORE_ERRORS:
                return self.send_json(503, {"error": "调参账本暂不可写，请刷新核对"})
            return self.send_json(status, result)
        if parsed.path in ("/api/tuning/control", "/api/tuning/verify"):
            if not can_control_tuning(actor):
                return self.send_json(403, {"error": "服务端未就绪或当前操作员无调参权限"})
            payload = self.read_write_payload()
            verify = parsed.path.endswith("/verify")
            if not verify and set(payload) == {"running", "version"}:
                if type(payload["running"]) is not bool or type(payload["version"]) is not int or payload["version"] < 0:
                    return self.send_json(400, {"error": "需要有效开关和版本"})
                try:
                    error = change_scheduler(payload["running"], payload["version"], actor)
                except (*account_monitor.CARD_STORE_ERRORS, ValueError, TypeError, KeyError):
                    return self.send_json(503, {"error": "调参开关保存失败，请刷新核对"})
                if error:
                    return self.send_json(409, {"error": error})
                return self.send_json(200, tuning_controls(actor))
            fields = {"account_id", "version", "group_id"} if verify else {"account_id", "version", "running"}
            if not verify and "members" in payload:
                if not isinstance(payload["members"], list):
                    return self.send_json(400, {"error": "账号名单无效"})
                fields.add("members")
                if "account_id" not in payload:
                    fields.remove("account_id")
            if (set(payload) != fields or ("account_id" in fields and not account_policy.positive(payload.get("account_id")))
                    or type(payload["version"]) is not int or payload["version"] < 0
                    or (verify and not account_policy.positive(payload["group_id"]))
                    or (not verify and type(payload["running"]) is not bool)):
                return self.send_json(400, {"error": "请核对账号名单并刷新当前开关版本"})
            try:
                aid, version = payload.get("account_id"), payload["version"]
                if verify:
                    error = verify_pilot(aid, payload["group_id"], version, actor)
                else:
                    error = change_tuning(payload["running"], version, actor, aid, payload.get("members"))
                if error:
                    return self.send_json(409, {"error": error})
            except (RuntimeError, *account_monitor.CARD_STORE_ERRORS, ValueError, TypeError, KeyError, HTTPException):
                return self.send_json(503, {"error": "核验或写入未确认，请核对账号、调参权限和操作日志，勿重复提交"})
            return self.send_json(200, tuning_controls(actor))
        if TUNING_ENABLED and parsed.path == "/api/tuning/close-review":
            if not named_tuning_operator(actor):
                return self.send_json(403, {"error": "当前操作员未获授权核对调参"})
            payload = self.read_write_payload()
            fields = {"account_id", "operation_id"}
            accept_conflict = "accept_parameter_conflict" in payload
            actual = None
            if accept_conflict:
                fields.update(("accept_parameter_conflict", "observed_parameters"))
                actual = payload.get("observed_parameters")
                if (payload["accept_parameter_conflict"] is not True or not isinstance(actual, dict)
                        or set(actual) != {"priority", "concurrency"} or not account_tuning.parameters(actual)):
                    return self.send_json(400, {"error": "请明确确认主站实际参数"})
            if (set(payload) != fields or not account_policy.positive(payload["account_id"])
                    or not isinstance(payload["operation_id"], str) or not re.fullmatch("[0-9a-f]{32}", payload["operation_id"])):
                return self.send_json(400, {"error": "无效调参核对记录"})
            conflict = {}
            try:
                with tuning_action_lock(wait=True), tuning_write_lock:
                    aid, ref = payload["account_id"], payload["operation_id"]
                    if active_tuner().read()["trial"]:
                        closed = not accept_conflict and active_tuner().close_review(aid, ref, redact_text(actor))
                    else:
                        with store.rotation.lock:
                            closed = account_policy.reconcile(active_tuner(), EventBackend(), aid, ref, redact_text(actor),
                                                              observed_parameters=actual, conflict=conflict)
            except (APIError, HTTPException, *account_monitor.CARD_STORE_ERRORS):
                return self.send_json(503, {"error": "调参结案记录保存失败"})
            if conflict:
                return self.send_json(409, {"error": "主站已回原分组，参数与原操作不同，请核对实际值",
                                            "parameter_conflict": conflict})
            return self.send_json(200 if closed else 409, {"closed": closed} if closed else {"error": "调参记录暂无法结案，请刷新并核对主站"})
        hold_route = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,15})/tuning/hold", parsed.path)
        if TUNING_ENABLED and hold_route:
            try:
                status, result = hold_tuning(int(hold_route[1]), actor, self.read_write_payload())
            except BlockingIOError:
                return self.send_json(409, {"error": "调参任务正在处理，请稍后重试"})
            except account_monitor.CARD_STORE_ERRORS:
                return self.send_json(503, {"error": "调参账本暂不可写"})
            return self.send_json(status, result)
        resume_tuning = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,17})/tuning/resume", parsed.path)
        if TUNING_ENABLED and resume_tuning:
            account_id = int(resume_tuning[1])
            if not named_tuning_operator(actor) or account_id not in registered_accounts():
                return self.send_json(403, {"error": "当前操作员未获授权恢复自动调参"})
            payload = self.read_write_payload()
            if (not isinstance(payload, dict) or set(payload) != {"hold_ref"}
                    or not isinstance(payload["hold_ref"], str)):
                return self.send_json(409, {"error": "暂挂记录已变化，请刷新后重试"})
            try:
                with tuning_write_lock:
                    if payload["hold_ref"] != account_tuning.hold_reference(active_tuner().read(), account_id):
                        return self.send_json(409, {"error": "暂挂记录已变化，请刷新后重试"})
                    live = read_account(Client(BASE_URL, API_KEY), str(account_id))
                    params = account_tuning.parameters(live)
                    if params and not 1 <= params["priority"] <= 4:
                        return self.send_json(409, {"error": "自动调参只管理优先级 1 至 4，请先调回再恢复"})
                    if (live.get("schedulable") is not True or schedule_journal.pending(account_id)
                            or not active_tuner().resume(account_id, account_tuning.parameters(live))):
                        return self.send_json(409, {"error": "请先核对主站参数并恢复账号调度"})
            except (APIError, *account_monitor.CARD_STORE_ERRORS):
                return self.send_json(503, {"error": "暂时无法核对账号调参状态"})
            return self.send_json(200, {"resumed": True})
        schedule = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,18})/schedulable", parsed.path)
        if ACCOUNT_MONITOR_ENABLED and schedule:
            if not can_schedule_accounts(actor):
                return self.send_json(403, {"outcome": "not_sent", "error": "当前操作员没有账号调度写入权限"})
            account_id = int(schedule[1])
            if account_id > 2**63 - 1:
                return self.send_json(400, {"error": "无效账号 ID"})
            payload = self.read_write_payload()
            if set(payload) == {"acknowledge_operation_id"}:
                ack = payload["acknowledge_operation_id"]
                if not isinstance(ack, str) or not re.fullmatch("[0-9a-f]{32}", ack):
                    return self.send_json(400, {"error": "无效调度记录"})
                status, result = account_schedule(account_id, actor, acknowledge=ack)
            else:
                valid_fields = ({"schedulable", "expected"}, {"schedulable", "expected", "operation_id"})
                op = payload.get("operation_id")
                if (set(payload) not in valid_fields or type(payload["schedulable"]) is not bool
                        or type(payload["expected"]) is not bool or ("operation_id" in payload
                        and (not isinstance(op, str) or not re.fullmatch("[0-9a-f]{32}", op)))):
                    return self.send_json(400, {"error": "请提供有效的调度记录和更改前后的布尔值"})
                status, result = account_schedule(account_id, actor, expected=payload["expected"],
                                                  desired=payload["schedulable"], operation_id=op)
            return self.send_json(status, result)
        if parsed.path == "/api/refresh":
            store.poll()
            return self.send_status(query, actor)
        if parsed.path in ("/api/rotation/toggle", "/api/rotation/settings"):
            self.close_connection = True  # Retired endpoint ignores the request body.
            self.send_json(410, {"error": "静置调度已停用，请在运维监控查看并发与优先级策略"})
            return
        if parsed.path == "/api/rotation/review":
            try:
                payload = self.read_write_payload()
                store.rotation.acknowledge_review(str(payload.get("key") or ""), str(payload.get("note") or ""),
                                                  actor, str(payload.get("review_id") or ""))
                with store.lock:
                    store.revision += 1
                store.update_rotation_readiness()
                return self.send_rotation()
            except ValueError as exc:
                return self.send_json(400, {"error": str(exc)})
        if parsed.path == "/api/rotation/restore":
            try:
                payload = self.read_write_payload()
                key = str(payload.get("key") or "")
                client = Client(BASE_URL, API_KEY, shared_cache=True)
                with store.poll_lock:
                    verified: dict[str, dict[str, Any]] = {}
                    restored = store.rotation.restore_one(client, verified, key, time.time(), payload.get("operation_id"), actor)
                    with store.lock:
                        memberships = store.value["group_stats"]["account_ids_by_group"]
                        if restored and memberships is not None:
                            updated = {group: ids.copy() for group, ids in memberships.items()}
                            account_id, group_id = key.split(":")
                            if account_id in verified:
                                update_memberships(updated, account_id, verified[account_id])
                            elif account_id not in updated.setdefault(group_id, []):
                                updated[group_id].append(account_id)
                            store.value["group_stats"] = {"account_ids_by_group": updated}
                        store.revision += 1
                if not restored:
                    return self.send_json(404, {"error": "静置账号不存在或已恢复"})
                store.update_rotation_readiness()
                return self.send_rotation()
            except (APIError, ValueError, TypeError, json.JSONDecodeError) as exc:
                store.update_rotation_readiness()
                return self.send_json(400, {"error": redact_text(str(exc))})
        self.send_bytes(404, b'{"error":"not found"}', "application/json; charset=utf-8")

    def log_message(self, *_args: object) -> None:
        return


class Server(ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    state_path = AUTO_ROTATION_STATE_FILE.resolve()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.with_name(state_path.name + ".lock").open("a") as state_lock:
        try:
            fcntl.flock(state_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("轮换状态已被另一监控进程使用，请停掉旧实例后重试") from None
        with Server((BIND_HOST, PORT), Handler) as server:
            threading.Thread(target=recovery_loop, daemon=True, name="rotation-recovery").start()
            threading.Thread(target=poll_loop, daemon=True).start()
            if os.getenv("OPS_ACCOUNT_OVERLOAD_ENABLED", "true").strip().lower() == "true":
                threading.Thread(target=quality_load_loop, daemon=True, name="quality-load").start()
            if TUNING_ENABLED:
                threading.Thread(target=tuning_loop, daemon=True, name="account-tuning").start()
                if whole_group_tuning() and TUNING_READY:
                    threading.Thread(target=roster_loop, daemon=True, name="tuning-roster").start()
                for group, runtime in extra_tuning_runtimes.items():
                    threading.Thread(target=runtime.run, args=(tuning_loop,), daemon=True,
                                     name=f"account-tuning-{group}").start()
                    threading.Thread(target=runtime.run, args=(roster_loop,), daemon=True,
                                     name=f"tuning-roster-{group}").start()
            if MANUAL_REST_ENABLED:
                threading.Thread(target=manual_rest_loop, daemon=True, name="manual-rest").start()
            print(f"Sub2API ops monitor listening on {BIND_HOST}:{PORT}", flush=True)
            server.serve_forever()
