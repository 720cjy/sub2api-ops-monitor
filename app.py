#!/usr/bin/env python3
"""Sub2API operations dashboard with account group rotation."""

from __future__ import annotations

import json
from itertools import chain
import fcntl
import ipaddress
import math
import tempfile
import os
import re
import gzip
import hashlib
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import account_monitor
import account_tuning
import quality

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
RESET_CARD_OPERATORS = {name.strip() for name in os.getenv("OPS_ACCOUNT_RESET_CARDS_OPERATORS", "").split(",") if name.strip()}
SCHEDULING_OPERATORS = {name.strip() for name in os.getenv("OPS_ACCOUNT_SCHEDULING_OPERATORS", "").split(",") if name.strip()}
schedule_journal = account_monitor.ScheduleJournal(reset_card_actions)
account_tuner = account_tuning.Tuning(reset_card_actions)
tuning_write_lock = threading.Lock()
TUNING_ENABLED = ACCOUNT_MONITOR_ENABLED and account_tuning.configured()
TUNING_ACCOUNTS = account_tuning.ids("OPS_ACCOUNT_TUNING_ACCOUNT_IDS", 16) if TUNING_ENABLED else frozenset()
TUNING_GROUPS = account_tuning.ids("OPS_ACCOUNT_TUNING_GROUP_IDS", 8) if TUNING_ENABLED else frozenset()
TUNING_API_KEY = os.getenv("OPS_ACCOUNT_TUNING_API_KEY", "").strip() if TUNING_ENABLED else ""
tuning_status = {"last_evaluated_at": None, "error": "", "waiting": "等待完整采样"}
TUNING_MEMBERSHIP_KEY = os.getenv("OPS_ACCOUNT_TUNING_MEMBERSHIP_API_KEY", "").strip()

AUDIT_PROXY_SECRET = os.getenv("OPS_AUDIT_PROXY_SECRET", "")
BASE_URL = os.getenv("SUB2API_BASE_URL", "").rstrip("/")
API_KEY = os.getenv("SUB2API_ADMIN_API_KEY", "").strip()
membership_key = TUNING_MEMBERSHIP_KEY or API_KEY
TUNING_READY = bool(TUNING_ACCOUNTS and TUNING_GROUPS and TUNING_API_KEY.startswith("adm_sc_")
                    and membership_key and not membership_key.startswith("adm_sc_"))
TUNING_GROUP_IDS = frozenset(map(str, TUNING_GROUPS)) if TUNING_READY else frozenset()
TUNING_ACCOUNT_IDS = frozenset(map(str, TUNING_ACCOUNTS))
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
EVENTS_LIMIT = 300
AUTO_ROTATION_ENABLED = os.getenv("AUTO_ROTATION_ENABLED", "true").lower() == "true"
ROTATION_REMOVALS_BLOCKED = os.getenv("AUTO_ROTATION_ENABLED", "").strip().lower() == "false"
AUTO_ROTATION_STATE_FILE = Path(os.getenv("AUTO_ROTATION_STATE_FILE", "./data/auto-rotation.json"))
AUTO_ROTATION_BOOTSTRAP = os.getenv("AUTO_ROTATION_BOOTSTRAP", "baseline").lower()
PROBE_ENABLED = os.getenv("ROTATION_PROBE_ENABLED", "true").lower() == "true"
PROBE_MODEL = os.getenv("ROTATION_PROBE_MODEL", "gpt-6-sol").strip() or "gpt-6-sol"
PROBE_MODELS = ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-6-sol", "gpt-6-astra")
QUIET_RESET_SECONDS = 24 * 60 * 60
COOLDOWN_SECONDS = (600, 3 * 60 * 60, 6 * 60 * 60, 24 * 60 * 60)
ROTATION_ERROR_PATTERNS = (
    "overloaded",
    "our servers are currently overloaded",
    "service temporarily unavailable",
    "upstream response failed",
    "upstream service temporarily unavailable",
    "upstream response stream was interrupted",
    "bad response status",
)
DEFAULT_STRATEGY_ID = "default-upstream"
MAX_QUARANTINE_RATIO = 0.8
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
    return ACCOUNT_SCHEDULING_ENABLED and account_operator_allowed(actor, SCHEDULING_OPERATORS)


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
    for secret in (API_KEY, AUDIT_PROXY_SECRET):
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
    pass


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

    def get(self, path: str, extra_query: dict[str, str] | None = None, *, deadline: float | None = None) -> Any:
        query_values = {"page": "1", "page_size": str(PAGE_SIZE)}
        if extra_query:
            query_values.update(extra_query)
        request = urllib.request.Request(f"{self.base_url}{path}?{urllib.parse.urlencode(query_values)}", headers=self._headers(), method="GET")
        try:
            with (self._urlopen(request) if deadline is None else self._urlopen(request, deadline=deadline)) as response:
                body = self.read_body(response, 8 * 1024 * 1024, deadline)
        except urllib.error.HTTPError as exc:
            with exc:
                raw_error = self.read_body(exc, 500, deadline).decode("utf-8", "replace")
            if exc.code == 404 and path.startswith(f"{ROTATION_API}/operations/"):
                try:
                    result = unwrap(json.loads(raw_error))
                except json.JSONDecodeError:
                    result = None
                if (isinstance(result, dict) and result.get("status") == "not_received"
                        and result.get("operation_id") == path.rsplit("/", 1)[1]):
                    raise OperationNotRecorded("主站尚无此操作的回执") from None
            detail = redact_text(raw_error)
            raise APIError(f"HTTP {exc.code} {path}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise APIError(f"连接失败 {path}: {reason}") from None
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
            detail = redact_text(exc.read(500).decode("utf-8", "replace"))
            raise APIError(f"HTTP {exc.code} {path}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise APIError(f"写入失败 {path}: {reason}") from None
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

    def check_rotation_support(self, probe: bool, action: str = "remove") -> None:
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
        if action == "remove":
            required.extend(("remove", "capacity_guard"))
        if probe and action != "lookup":
            required.append("readonly_probe")
        if (not isinstance(caps, dict) or caps.get("protocol") != ROTATION_PROTOCOL
                or any(caps.get(field) is not True for field in required)):
            raise APIError("主站未确认当前密钥的轮换协议、权限或只读探活能力")

    def change_group(self, account_id: str, command: dict[str, Any]) -> Any:
        self.check_rotation_support(False, "restore" if command["member"] else "remove")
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
        return rows(raw), page_meta(raw)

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
        for number in range(1, MAX_API_PAGES + 1):
            batch, meta = self.page(path, start, end, number)
            if batch:
                on_page(batch)
            size = meta.get("page_size") or PAGE_SIZE
            pages = meta.get("pages") or 0
            total = meta.get("total")
            if (pages and number >= pages) or (not pages and (
                (total is not None and number * size >= total) or (total is None and len(batch) < size)
            )):
                return
            if not batch:
                break
        raise APIError(f"{path} 历史分页未读取完整")

    def usage_window(self, start: datetime, end: datetime, on_page: Any) -> None:
        """Read paginated usage rows; the API filters by local dates, so trim times locally."""
        path = "/api/v1/admin/usage"
        local_start = start.astimezone(timezone.utc)
        local_end = (end - timedelta(microseconds=1)).astimezone(timezone.utc)
        query = {
            "start_date": local_start.date().isoformat(),
            "end_date": local_end.date().isoformat(), "timezone": "UTC",
            "sort_by": "created_at", "sort_order": "desc", "exact_total": "false",
            "page_size": "1000",
        }
        for number in range(1, MAX_API_PAGES + 1):
            raw = self.get(path, dict(query, page=str(number)))
            batch, meta = rows(raw), page_meta(raw)
            selected = [item for item in batch
                        if (ts := parse_time(pick(item, "created_at"))) is not None
                        and start.timestamp() <= ts < end.timestamp()]
            if selected:
                on_page(selected)
            # created_at desc, including all pages tied at the inclusive lower bound.
            last = parse_time(batch[-1].get("created_at")) if batch else None
            if not batch or len(batch) < (meta.get("page_size") or 1000) or (last is not None and last < start.timestamp()):
                return
        raise APIError(f"{path} 历史分页未读取完整")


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


def candidate_available(account: dict[str, Any], model: str | None, current: float) -> bool:
    """Conservative subset of Sub2API's account scheduling checks."""
    if account.get("schedulable") is not True or str(account.get("status") or "").lower() != "active":
        return False
    for field in ("rate_limit_reset_at", "overload_until", "temp_unschedulable_until"):
        value = account.get(field)
        if value:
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
        for name in model_keys.intersection(limits):
            value = limits[name]
            until = parse_time(value.get("rate_limit_reset_at") if isinstance(value, dict) else value)
            if until is None or until > current:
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
        "created_at": created,
        "ts": parse_time(created),
        "status": status,
        "explicit_outcome": explicit,
        "status_code": code,
        "method": pick(item, "method", "http_method", "request_method"),
        "path": pick(item, "request_path", "path", "endpoint", "url"),
        "model": pick(item, "requested_model", "model"),
        "platform": pick(item, "platform"),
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
    """Keep only fields needed to assess Sub2API's displayed output TPS."""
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
        "output_tokens": pick(item, "output_tokens"),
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
    return "|".join(str(item.get(key) or "") for key in ("created_at", "account_id", "group_id", "model", "duration_ms", "first_token_ms"))


def in_window(item: dict[str, Any], start: float | None, end: float | None) -> bool:
    ts = item.get("ts")
    if ts is None:
        return True
    if start is not None and ts < start:
        return False
    return not (end is not None and ts > end)


def default_strategies(cooldowns: list[int] | None = None) -> list[dict[str, Any]]:
    return [{"id": DEFAULT_STRATEGY_ID, "name": "默认上游异常", "platforms": ["openai"],
             "group_ids": [], "status_codes": [503] if STOCK_ROTATION else [500, 502, 503], "keywords": list(ROTATION_ERROR_PATTERNS),
             "cooldowns": list(COOLDOWN_SECONDS) if cooldowns is None else cooldowns}]


class RotationStore:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.poll_rotation_lock = threading.Lock()
        self.schedule_revision = 0
        self.stock_retry_errors = {}
        self.next_stock_scope = None
        self.stock_network_resume_at = None
        self.last_capacity_read = {}
        self.preferred_backups = set()
        self.pending_capacity_reads = {}
        self.started_at = time.time()
        self.enabled = AUTO_ROTATION_ENABLED
        self.resume_after_network = False
        self.cooldowns = list(COOLDOWN_SECONDS)
        self.seen_error_ids: dict[str, float] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.probe_enabled = PROBE_ENABLED
        self.probe_model = PROBE_MODEL if PROBE_MODEL in PROBE_MODELS else PROBE_MODELS[0]
        self.strategies = default_strategies()
        self.recent_failures = {}
        self.capability_error = "等待核验主站轮换能力"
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
        self.enabled = not ROTATION_REMOVALS_BLOCKED and raw.get("enabled", AUTO_ROTATION_ENABLED)
        self.resume_after_network = not ROTATION_REMOVALS_BLOCKED and raw.get("resume_after_network", False)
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
        self.strategies = raw["strategies"] if "strategies" in raw else default_strategies()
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
                    "restore_error": self.restore_error, "capability_error": self.capability_error, "pending": pending, "storage_error": self.storage_error, "enabled": self.enabled, "network_paused": self.resume_after_network, "cooldowns": self.cooldowns, "active": active, "events": list(reversed(self.events[-EVENTS_LIMIT:])), "probe_enabled": self.probe_enabled, "probe_model": self.probe_model, "strategies": self.strategies, "settings_revision": self.settings_revision, "atomic_group_path_configured": atomic_group_path_ready()}

    def check_support(self, client: Client, action: str = "remove") -> None:
        try:
            if STOCK_ROTATION:
                if self.probe_enabled:
                    raise APIError("兼容模式需要关闭探活，旧测试接口会改变账号状态")
            else:
                if not atomic_group_path_ready():
                    raise APIError("缺少原子分组接口")
                client.check_rotation_support(self.probe_enabled, action)
        except APIError as exc:
            if action == "remove":
                self.capability_error = friendly_error(exc)
            elif action == "restore":
                self.restore_error = friendly_error(exc)
            raise
        if action == "remove":
            self.capability_error = ""
        elif action == "restore":
            self.restore_error = ""

    def set_enabled(self, enabled: bool, actor: str = "本机操作") -> bool:
        with self.lock:
            self.ensure_storage()
            if type(enabled) is not bool:
                raise ValueError("请刷新页面并明确选择启用或停用")
            if enabled and ROTATION_REMOVALS_BLOCKED:
                raise APIError("部署配置 AUTO_ROTATION_ENABLED=false 已禁止新增静置")
            if self.enabled == enabled and not self.resume_after_network:
                return self.enabled
            if enabled:
                self.check_support(Client(BASE_URL, API_KEY, shared_cache=True))
            previous = self.enabled, self.resume_after_network, self.started_at, self.events
            self.enabled = enabled
            self.resume_after_network = False
            if self.enabled:
                self.started_at = time.time()
            self.events = [*self.events, {"at": now(), "actor": actor, "action": "enabled" if self.enabled else "disabled", "before": previous[0], "after": self.enabled}]
            try:
                self.save()
            except RotationStorageError:
                self.enabled, self.resume_after_network, self.started_at, self.events = previous
                raise
            self.stock_retry_errors.clear()
            self.next_stock_scope = self.stock_network_resume_at = None
            return self.enabled

    @property
    def settings_revision(self) -> str:
        # A restored backup or an older-format file also has a stable revision.
        fields = [self.strategies, self.cooldowns, self.probe_enabled, self.probe_model]
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def set_settings(self, strategies: list[dict[str, Any]], probe_enabled: bool, probe_model: str,
                     expected_revision: str, actor: str = "本机操作") -> None:
        with self.lock:
            self.ensure_storage()
            if expected_revision != self.settings_revision:
                raise RotationConflict("策略版本已变化，请放弃旧草稿后按最新设置重新编辑")
            if STOCK_ROTATION and probe_enabled:
                raise ValueError("兼容模式需要关闭探活，旧测试接口会改变账号状态")
            previous = self.strategies, self.cooldowns, self.probe_enabled, self.probe_model, self.events
            self.strategies = strategies
            self.cooldowns = list(strategies[0]["cooldowns"]) if strategies else list(COOLDOWN_SECONDS)
            self.probe_enabled, self.probe_model = probe_enabled, probe_model
            self.events = [*self.events, {"at": now(), "action": "settings_saved", "actor": actor,
                           "before": {"strategies": previous[0], "probe_enabled": previous[2], "probe_model": previous[3]},
                           "after": {"strategies": strategies, "probe_enabled": probe_enabled, "probe_model": probe_model}}]
            try:
                self.save()
            except RotationStorageError:
                self.strategies, self.cooldowns, self.probe_enabled, self.probe_model, self.events = previous
                raise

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

    def pause_for_network(self, reason: str) -> None:
        with self.lock:
            self.ensure_storage()
            if self.enabled:
                self.enabled = False
                self.resume_after_network = True
                self.events.append({"at": now(), "action": "network_paused", "reason": reason})
                self.save()

    def resume_network(self, current: float) -> None:
        with self.lock:
            if self.resume_after_network:
                self.resume_after_network = False
                self.enabled = True
                if self.baseline_complete:
                    self.started_at = current
                    self.stock_network_resume_at = current
                self.events.append({"at": now(), "action": "network_resumed", "reason": "数据源恢复，重新开始处理新错误"})
                self.save()

    def key(self, account_id: Any, group_id: Any) -> str:
        return f"{account_id}:{group_id}"

    def match_strategy(self, error: dict[str, Any]) -> dict[str, Any] | None:
        message = str(error.get("message") or "").lower()
        platform = str(error.get("platform") or "").lower()
        group_id = str(error.get("group_id") or "")
        try:
            status_code = int(error.get("status_code"))
        except (TypeError, ValueError):
            status_code = None
        for strategy in self.strategies:
            platforms = {str(value).lower() for value in strategy.get("platforms", [])}
            group_ids = {str(value) for value in strategy.get("group_ids", [])}
            if not platforms or platform not in platforms or not group_ids or group_id not in group_ids:
                continue
            codes = {int(code) for code in strategy.get("status_codes", []) if str(code).strip().isdigit()}
            keywords = [str(word).strip().lower() for word in strategy.get("keywords", []) if str(word).strip()]
            if status_code is not None and status_code in codes and any(word in message for word in keywords):
                return strategy
        return None

    def prune(self, entry: dict[str, Any], current: float) -> None:
        entry["errors"] = [item for item in entry.get("errors", []) if current - float(item.get("at", 0)) < QUIET_RESET_SECONDS]

    def baseline(self, errors: list[dict[str, Any]]) -> None:
        if AUTO_ROTATION_BOOTSTRAP == "baseline" and not self.baseline_complete:
            self.seen_error_ids.update({error_dedup_id(item): self.started_at for item in errors
                                        if (parse_time(item.get("created_at")) or 0) < self.started_at})
            self.baseline_complete = True

    def recover(self, client: Client, accounts: dict[str, dict[str, Any]], current: float) -> None:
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

    def run(self, client: Client, errors: list[dict[str, Any]], accounts: dict[str, dict[str, Any]],
            current: float, allow_new_rotations: bool = True, *, recover: bool = True) -> None:
        with self.poll_rotation_lock, self.lock:
            self.ensure_storage()
            deferred: set[str] = set()
            try:
                if recover:
                    self.recover(client, accounts, current)
                if ROTATION_REMOVALS_BLOCKED:
                    self.capability_error = "部署配置已禁止新增静置"
                    return
                try:
                    self.check_support(client)
                except APIError:
                    return
                if not allow_new_rotations:
                    return
                self.seen_error_ids = {key: ts for key, ts in self.seen_error_ids.items()
                                       if ts >= current - ERROR_LOOKBACK_SECONDS - 2}
                self.baseline(errors)
                if not self.enabled:
                    return
                scan = StockCapacityScan(self, current) if STOCK_ROTATION else None
                if scan:
                    self.last_capacity_read = {key: ts for key, ts in self.last_capacity_read.items() if key in accounts}
                    self.preferred_backups.intersection_update(accounts)
                    errors = [*self.stock_retry_errors.values(), *errors]
                    self.stock_retry_errors.clear()
                resumed = scan and self.stock_network_resume_at == self.started_at
                recent = [error for error in errors
                          if (created := parse_time(error.get("created_at"))) is not None
                          and current - ERROR_LOOKBACK_SECONDS <= created <= current + 1
                          and (created >= self.started_at or resumed and error_dedup_id(error) in scan.retry_ids)]
                if scan:
                    # A request can produce separate upstream and client-visible
                    # rows with the same identity but different status and text.
                    matched = {}
                    for event in recent:
                        if self.match_strategy(event):
                            matched.setdefault(error_dedup_id(event), event)
                    recent = list(matched.values())
                for scope, failures in list(self.recent_failures.items()):
                    cutoff = current - ERROR_LOOKBACK_SECONDS
                    fresh = {key: ts for key, ts in failures.items() if ts >= (cutoff if resumed else max(self.started_at, cutoff))}
                    if fresh:
                        self.recent_failures[scope] = fresh
                    else:
                        del self.recent_failures[scope]
                for error in recent:
                    if scan or self.match_strategy(error):
                        scope = [str(error.get(k) or "") for k in ("platform", "group_id", "model")]
                        if STOCK_ROTATION:
                            scope = [scope[0].lower(), scope[1], ""]
                        failures = self.recent_failures.setdefault(json.dumps(scope), {})
                        key = str(error.get("account_id") or "")
                        failures[key] = max(failures.get(key, 0), parse_time(error["created_at"]))
                identified = {error_dedup_id(dict(e, attempt_id="")) for e in recent if e.get("attempt_id") and e.get("request_id")}
                ordered = sorted(recent, key=lambda item: parse_time(item.get("created_at")) or 0)
                if scan:
                    ordered = scan.order(ordered, self.next_stock_scope)
                for index, error in enumerate(ordered):
                    account_id = str(error.get("account_id"))
                    if account_id in deferred:
                        if scan and error_dedup_id(error) not in self.seen_error_ids:
                            self.stock_retry_errors[error_dedup_id(error)] = error
                        continue
                    alias = error_dedup_id(dict(error, attempt_id="")) if error.get("request_id") else ""
                    alias_seen = alias in self.seen_error_ids
                    if alias and not error.get("attempt_id") and alias in identified:
                        continue
                    if alias and error.get("attempt_id") and "unattributed:" + alias in self.seen_error_ids:
                        key = error_dedup_id(error)
                        if key not in self.seen_error_ids:
                            self.events.append({"at": now(), "action": "pending", "account_id": account_id,
                                                "group_id": error.get("group_id"), "reason": "此前同一请求缺少尝试标识，请核对错误归属"})
                            self.seen_error_ids[key] = current
                        continue
                    try:
                        reads_before = scan.remaining if scan else 0
                        self.handle_error(client, error, accounts, current, scan=scan)
                        if alias and error_dedup_id(error) in self.seen_error_ids:
                            if error.get("attempt_id"):
                                self.seen_error_ids[alias] = current
                            elif not alias_seen:
                                self.seen_error_ids["unattributed:" + alias] = current
                    except CapacityDeferred as exc:
                        self.seen_error_ids.pop(error_dedup_id(error), None)
                        self.stock_retry_errors.update({error_dedup_id(e): e for e in ordered[index:]
                                                        if self.match_strategy(e) and error_dedup_id(e) not in self.seen_error_ids})
                        lane = scan.scope(error)
                        self.next_stock_scope = lane
                        if reads_before != scan.remaining:
                            self.next_stock_scope = next((scan.scope(e) for e in chain(ordered[index+1:], ordered[:index])
                                                          if scan.scope(e) != lane), lane)
                        self.events.append({"at": now(), "action": "pending", "account_id": account_id,
                                            "group_id": error.get("group_id"), "reason": f"{exc}，下轮重新核对"})
                        break
                    except RejectedWrite:
                        continue
                    except APIError:
                        entry = self.entries.get(self.key(account_id, error.get("group_id")), {})
                        if entry.get("remove_command") or entry.get("review_reason"):
                            continue
                        self.seen_error_ids.pop(error_dedup_id(error), None)
                        if scan:
                            self.stock_retry_errors[error_dedup_id(error)] = error
                        deferred.add(account_id)
            finally:
                if not self.storage_error:
                    self.save()

    def enrich(self, account_names: dict[str, Any], group_names: dict[str, Any]) -> None:
        with self.lock:
            for entry in self.entries.values():
                entry["account_name"] = account_names.get(str(entry.get("account_id")), entry.get("account_name", ""))
                entry["group_name"] = group_names.get(str(entry.get("group_id")), entry.get("group_name", ""))
            for event in self.events:
                event["account_name"] = account_names.get(str(event.get("account_id")), event.get("account_name", ""))
                event["group_name"] = group_names.get(str(event.get("group_id")), event.get("group_name", ""))

    def handle_error(
        self,
        client: Client,
        error: dict[str, Any],
        accounts: dict[str, dict[str, Any]],
        current: float,
        excluded_accounts: set[str] | None = None,
        *, scan=None,
    ) -> None:
        strategy = self.match_strategy(error)
        # The pilot owns new OpenAI overload decisions in these groups;
        # recovery of previously removed members is independent.
        pilot_overload = (TUNING_GROUPS and str(error.get("group_id")) in TUNING_GROUP_IDS
                          and str(error.get("account_id")) in TUNING_ACCOUNT_IDS
                          and str(error.get("platform")).lower() == "openai" and is_pilot_overload(error))
        if not strategy or ROTATION_REMOVALS_BLOCKED or pilot_overload:
            return
        error_id = str(error.get("id") or "")
        dedup_id = error_dedup_id(error)
        account_id = str(error.get("account_id") or "")
        group_id = str(error.get("group_id") or "")
        if (not account_id or not group_id or dedup_id in self.seen_error_ids
                or error.get("request_id") and "request:" + str(error["request_id"]) in self.seen_error_ids):
            return
        self.seen_error_ids[dedup_id] = current
        try:
            account_number = int(account_id)
            group_number = int(group_id)
            if account_number <= 0 or group_number <= 0:
                raise ValueError("ID 必须为正整数")
        except (TypeError, ValueError):
            self.events.append({"at": now(), "action": "pending", "account_id": account_id, "group_id": group_id, "error_at": error.get("created_at", ""), "reason": "账号或分组 ID 无效，跳过静置"})
            return
        entry_key = self.key(account_id, group_id)
        entry = self.entries.setdefault(entry_key, {"account_id": account_number, "group_id": group_number, "errors": [], "status": "ready"})
        if current < entry.get("remove_retry_at", 0) or any(
                record.get("rejection_status") in (401, 403, 404) and record["group_id"] == group_number
                for record in self.entries.values()):
            return
        created = parse_time(error.get("created_at"))
        if created is not None and created <= float(entry.get("restored_at") or 0):
            return
        if entry.get("status") != "ready" or entry.get("review_reason"):
            self.events.append({"at": now(), "action": "ignored", "account_id": account_id, "group_id": group_id, "reason": "静置期间重复错误", "error_id": error_id})
            return
        self.prune(entry, current)
        cooldowns = strategy.get("cooldowns") or self.cooldowns
        error_count = len(entry["errors"]) + 1
        level = min(error_count, len(cooldowns))
        duration = int(cooldowns[level - 1])
        decision = {
            "account_id": account_id, "group_id": group_id,
            "account_name": error.get("account_name", ""), "group_name": error.get("group_name", ""),
            "error_at": error.get("created_at", ""), "error_id": error_id,
            "strategy_id": str(strategy.get("id") or ""), "strategy_name": strategy.get("name", ""),
            "error_count": error_count, "cooldown_level": level, "cooldown_levels": len(cooldowns),
            "duration_seconds": duration,
        }
        if account_id not in accounts:
            self.events.append(dict(decision, at=now(), action="pending", reason="账号不在本轮清单中"))
            return

        try:
            account = scan.read(client, account_id, dedup_id) if scan else read_account(client, account_id)
        except APIError as exc:
            self.events.append(dict(decision, at=now(), action="verification_failed", reason=f"写入前核对：{friendly_error(exc)}"))
            raise
        accounts[account_id] = account
        if str(account.get("platform") or "").lower() != str(error.get("platform") or "").lower():
            self.events.append(dict(decision, at=now(), action="guard_blocked", guard="平台不一致"))
            return
        groups = set(group_ids_for(account))
        if group_number not in groups:
            self.events.append(dict(decision, at=now(), action="ignored", reason="账号已不在目标分组"))
            return
        if not STOCK_ROTATION and not atomic_group_path_ready():
            self.events.append(dict(decision, at=now(), action="guard_blocked", guard="缺少原子分组接口"))
            return

        uncertain_members = {
            (str(item["account_id"]), int(item["group_id"])) for item in self.entries.values()
            if item.get("status") in {"quarantine_pending", "quarantined"}
        }
        # Capacity protection is scoped to the target group. Counting accounts
        # from unrelated groups can dilute the threshold and allow this group
        # to lose nearly all of its usable accounts.
        quarantined = {
            member_id for member_id, gid in uncertain_members
            if gid == group_number
        }
        production = {
            member_id for member_id, member in accounts.items()
            if group_number in group_ids_for(member)
        }
        production_total = len(production | quarantined)
        cap_reached = account_id not in quarantined and len(quarantined) >= int(production_total * MAX_QUARANTINE_RATIO)
        model = str(error.get("model") or "")
        scope = [str(error.get("platform") or ""), group_id]
        excluded = set(excluded_accounts or ())
        if STOCK_ROTATION:
            scope[0] = scope[0].lower()
        group_failures = self.recent_failures.get(json.dumps([*scope, ""]), {})
        if STOCK_ROTATION:
            # A restored account can serve again even if the overlapping error feed
            # still contains its pre-restoration failure.
            excluded.update(member for member, failed_at in group_failures.items()
                            if failed_at > float(self.entries.get(self.key(member, group_id), {}).get("restored_at", 0)))
        else:
            excluded.update(group_failures)
            excluded.update(self.recent_failures.get(json.dumps([*scope, model]), {}))
        all_abnormal = bool(production) and production <= excluded
        excluded.update(quarantined)
        group_status = f"分组 {production_total} 个账号，已静置 {len(quarantined)} 个"
        if STOCK_ROTATION and production_total == 1:
            self.events.append(dict(decision, at=now(), action="guard_blocked", guard="保留分组最后一个账号",
                                    reason=f"目标账号是分组最后一个成员（{group_status}）"))
            return
        if all_abnormal or cap_reached:
            guard = "全账号异常" if all_abnormal else "80% 静置上限"
            self.events.append(dict(decision, at=now(), action="guard_blocked", guard=guard,
                                    reason=f"{guard}，{group_status}"))
            return
        if STOCK_ROTATION:
            try:
                excluded.update(schedule_journal.pending_pauses())
            except account_monitor.CARD_STORE_ERRORS as exc:
                raise CapacityDeferred("无法核对待处理的账号暂停操作") from exc
        minimum = MIN_GROUP_CAPACITY if STOCK_ROTATION else MIN_GROUP_MODEL_CAPACITY
        if scan and minimum + 1 > STOCK_SCAN_MAX_READS:
            self.events.append(dict(decision, at=now(), action="guard_blocked", guard="容量核对读取上限不足",
                                    reason=f"核对目标和 {minimum} 个备用账号至少需读取 {minimum + 1} 次，"
                                           f"STOCK_SCAN_MAX_READS 当前为 {STOCK_SCAN_MAX_READS}"))
            return
        required_models = explicit_models(account) if STOCK_ROTATION else {model}
        if STOCK_ROTATION and not required_models:
            self.events.append(dict(decision, at=now(), action="guard_blocked", guard="无法核对账号模型映射"))
            return

        def remaining_capacity(check_at):
            if not STOCK_ROTATION:
                return sum(candidate_available(member, model, check_at) for member in backups)
            return min(
                sum(eligible_model_backup(member, name, check_at) for member in backups) for name in required_models
            )

        backups = []
        unreadable = 0
        if STOCK_ROTATION or model:
            members = accounts.items()
            if scan:
                # Recheck previously healthy candidates first, leaving room in
                # each poll to discover the next spare. IDs only affect ordering.
                members = sorted(members, key=lambda item: (
                    item[0] not in self.preferred_backups, self.last_capacity_read.get(item[0], 0)))
            for member_id, member in members:
                if member_id == account_id or member_id in excluded or group_number not in group_ids_for(member):
                    continue
                if str(member.get("platform") or "").lower() != str(error.get("platform") or "").lower():
                    continue
                try:
                    if scan:
                        self.preferred_backups.discard(member_id)
                    member = scan.read(client, member_id, dedup_id) if scan else read_account(client, member_id)
                except APIError:
                    unreadable += 1
                    continue
                accounts[member_id] = member
                if (group_number not in group_ids_for(member)
                        or str(member.get("platform") or "").lower() != str(error.get("platform") or "").lower()):
                    continue
                check_at = scan.checked_time() if scan else current
                covers_model = (
                    any(eligible_model_backup(member, name, check_at) for name in required_models)
                    if STOCK_ROTATION else candidate_available(member, model, check_at)
                )
                if covers_model:
                    if scan:
                        self.preferred_backups.add(member_id)
                    backups.append(member)
                    if remaining_capacity(check_at) >= minimum:
                        break
        check_at = scan.checked_time() if scan else current
        remaining = remaining_capacity(check_at)
        if remaining < minimum:
            guard = "目标分组可用容量不足"
            if STOCK_ROTATION:
                reason = f"移出后同组可确认的健康备用账号 {remaining} 个，至少需要 {minimum} 个"
            elif model:
                reason = f"移出后模型 {redact_text(model)[:120]} 可确认的备用账号 {remaining} 个，至少需要 {minimum} 个"
            else:
                reason = "错误记录缺少模型，无法核对备用账号"
            if unreadable:
                reason += f"，另有 {unreadable} 个账号详情读取失败"
            if scan:
                self.stock_retry_errors[dedup_id] = error
                self.seen_error_ids.pop(dedup_id, None)
            if not scan or dedup_id not in scan.retry_ids:
                self.events.append(dict(decision, at=now(), action="guard_blocked", guard=guard,
                                        reason=f"{reason}（{group_status}）"))
            return

        self.check_support(client)
        if scan:
            current = scan.checked_time()
            if created is not None and created < current - ERROR_LOOKBACK_SECONDS:
                raise CapacityDeferred("错误已超出本轮处理时间窗")
        safe_message = redact_text(str(error.get("message") or ""))
        if STOCK_ROTATION:
            try:
                self.save_pending(entry, status="quarantine_pending", restore_at=current + duration,
                                  model=model, last_error=safe_message, cooldown_seconds=duration,
                                  pending_groups=sorted(groups - {group_number}), decision=decision,
                                  errors=[*entry["errors"], {"at": current, "error_id": error_id}])
            except RotationStorageError:
                self.seen_error_ids.pop(dedup_id, None)
                self.stock_retry_errors[dedup_id] = error
                raise
            self.stock_change(client, accounts, entry, current, member=False, before=account)
            return
        command = {"operation_id": secrets.token_hex(16), "group_id": group_number, "member": False,
                   "model": model, "platform": error.get("platform"), "minimum_remaining": MIN_GROUP_MODEL_CAPACITY,
                   "excluded_account_ids": sorted(int(i) for i in excluded if i.isascii() and i.isdecimal()),
                   "expires_at": current + ERROR_LOOKBACK_SECONDS}
        try:
            self.save_pending(entry, status="quarantine_pending", restore_at=current + duration, model=model,
                              last_error=safe_message, cooldown_seconds=duration, remove_command=command,
                              pending_since=current, decision=decision, errors=[*entry["errors"], {"at": current, "error_id": error_id}])
        except RotationStorageError:
            self.seen_error_ids.pop(dedup_id, None)
            raise
        self.process_command(client, accounts, entry, command, current, submit=True)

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

    def stock_change(self, client: Client, accounts: dict[str, dict[str, Any]], entry: dict[str, Any],
                     current: float, *, member: bool, before: dict[str, Any],
                     manual: bool = False, actor: str = "自动轮换") -> None:
        account_id, group_id = str(entry["account_id"]), entry["group_id"]
        groups = group_ids_for(before)
        expected = [g for g in groups if member or g != group_id]
        if member and group_id not in expected:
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
        if member:
            entry.pop("stock_removed", None)
            entry.pop("stock_remaining_groups", None)
            event.update(error_count=len(entry["errors"]), duration_seconds=entry.get("cooldown_seconds"))
            self.finish_restore(entry, event, current, manual)
        else:
            decision = entry.pop("decision")
            entry.pop("pending_groups")
            entry.update(status="quarantined", stock_removed=True, stock_remaining_groups=expected, **{
                key: decision[key] for key in ("strategy_id", "strategy_name", "cooldown_level",
                                               "cooldown_levels", "account_name", "group_name")})
            self.events.append(dict(decision, at=now(), action="removed", actor=actor,
                                    reason=entry["last_error"], restore_at=entry["restore_at"]))
        self.save()

    def process_command(self, client: Client, accounts: dict[str, dict[str, Any]], entry: dict[str, Any],
                        command: dict[str, Any], current: float, *, submit: bool) -> None:
        account_id = str(entry["account_id"])
        operation_id = command["operation_id"]
        member = command["member"]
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
            self.stock_change(client, accounts, entry, current, member=True, before=account,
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


def update_memberships(memberships: dict[str, list[str]], account_id: str, account: dict[str, Any]) -> None:
    for ids in memberships.values():
        if account_id in ids:
            ids.remove(account_id)
    for group_id in group_ids_for(account):
        ids = memberships.setdefault(str(group_id), [])
        if account_id not in ids:
            ids.append(account_id)


class StockCapacityScan:
    """One poll's bounded read-only checks. Mutation and recovery share the state lock."""

    def __init__(self, rotation, current):
        self.rotation = rotation
        self.started = time.monotonic()
        self.current = current
        self.remaining = STOCK_SCAN_MAX_READS
        self.deadline = self.started + STOCK_SCAN_SECONDS
        self.retry_ids = set(rotation.stock_retry_errors)

    def checked_time(self):
        elapsed = time.monotonic() - self.started
        if elapsed >= STOCK_SCAN_SECONDS:
            raise CapacityDeferred("本轮容量核对超时")
        return self.current + elapsed

    @staticmethod
    def scope(error):
        return (str(error.get("account_id")), str(error.get("group_id")))

    @classmethod
    def order(cls, chronological, first):
        """Share reads across account/group pairs, retaining chronological order in each pair."""
        by_scope = {}
        for event in chronological:
            by_scope.setdefault(cls.scope(event), deque()).append(event)
        scopes = deque(by_scope)
        if first in by_scope:
            scopes.rotate(-scopes.index(first))
        ordered = []
        while scopes:
            scope = scopes.popleft()
            ordered.append(by_scope[scope].popleft())
            if by_scope[scope]:
                scopes.append(scope)
        return ordered

    def read(self, client, account_id, dedup_id):
        self.checked_time()
        if self.remaining <= 0:
            raise CapacityDeferred("本轮容量核对读取数已达上限")
        rotation = self.rotation
        future = rotation.start_capacity_read(account_id, lambda: read_account(client, account_id, deadline=self.deadline))
        self.remaining -= 1
        signature = rotation.file_signature
        schedule_revision = rotation.schedule_revision
        # An independent restore or settings save must not checkpoint this still pending error as handled.
        seen_at = rotation.seen_error_ids.pop(dedup_id)
        rotation.last_capacity_read[account_id] = time.monotonic()
        rotation.lock.release()
        try:
            return await_capacity_read(future, self.deadline)
        finally:
            rotation.lock.acquire()
            rotation.ensure_storage()
            if signature != rotation.file_signature or schedule_revision != rotation.schedule_revision:
                raise CapacityDeferred("容量核对期间轮换状态有变")
            self.checked_time()
            rotation.seen_error_ids[dedup_id] = seen_at


class Store:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.poll_lock = threading.Lock()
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

    def snapshot(self, start: float | None, end: float | None) -> tuple[str, dict[str, Any]]:
        """Rows of the requested time range only; the browser gets the newest MAX_WINDOW_ROWS per list."""
        with self.lock:
            out = {key: self.value[key] for key in META_FIELDS}
            for field in LIST_FIELDS.values():
                items = self.value[field]
                selected = [item for item in items if in_window(item, start, end)]
                out[field] = selected[:MAX_WINDOW_ROWS]
                out[f"{field}_total"] = len(selected)
                out[f"{field}_truncated"] = len(selected) > MAX_WINDOW_ROWS
            tag = self._tag(start, end)
        out["window"] = {"start": start, "end": end, "retained_after": time.time() - DATA_RETENTION_HOURS * 3600}
        out["rotation"] = self.rotation.snapshot()
        return tag, sanitize(out)

    def quality_snapshot(self) -> dict[str, Any]:
        with self.lock:
            usage_logs = list(self.value["usage_logs"])
            requests = list(self.value["request_logs"])
            upstream = list(self.value["upstream_errors"])
            upstream_ok = self.value["sources"]["upstream"]["state"] == "ok"
            names = dict(self.account_names)
            source = dict(self.value["sources"]["usage"])
            history = dict(self.value["usage_history"])
            ops_source = dict(self.value["sources"]["logs"])
            ops_history = dict(self.value["history"])
        result = quality.evaluate(quality.account_attempts(usage_logs, requests, upstream), names, assessment_ready=(
            source.get("state") == "ok" and history.get("state") == "ok"))
        result["retention_hours"] = DATA_RETENTION_HOURS
        result["client_requests"] = quality.request_outcomes(usage_logs, requests, time.time() - quality.WEEK_SECONDS)
        result["stability_complete"] = (result["assessment_ready"] and upstream_ok and
                                        ops_source.get("state") == "ok" and ops_history.get("state") == "ok"
                                        and DATA_RETENTION_HOURS >= 168)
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
                            self.rotation.save()  # Preserve the activation boundary before the first network request.
                        except RotationStorageError:
                            pass
                self._poll()
            except Exception as exc:  # Unexpected data or I/O must not terminate the scheduler.
                friendly = friendly_error(exc)
                if not isinstance(exc, RotationStorageError):
                    try:
                        self.rotation.pause_for_network(friendly)
                    except RotationStorageError:
                        pass  # The storage alarm is already available via /health and /api/status.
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
        required = bool(rotation["enabled"] or rotation["network_paused"] or rotation["active"] or rotation["pending"])
        review = any(e.get("review_reason") for e in rotation["pending"])
        error = ""
        if rotation["enabled"] or rotation["network_paused"]:
            error = rotation["capability_error"]
        if rotation["active"] or rotation["pending"]:
            error = error or rotation["restore_error"]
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
                                       "remove_ready": not rotation["capability_error"], "restore_ready": not rotation["restore_error"]}

    def health(self) -> dict[str, Any]:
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
            if TUNING_ENABLED and tuning_status["error"] and not error:
                error = tuning_status["error"]
            return {"tuning": dict(tuning_status) if TUNING_ENABLED else None, "rotation": readiness, "ok": not error, "error": error, "last_success_at": self.value["last_success_at"],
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
                    if (cursor is None or not self.rotation.baseline_complete) and name in ("upstream", "request"):
                        cursor = max(self.rotation.started_at, poll_started.timestamp() - ERROR_LOOKBACK_SECONDS)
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
            required = ("upstream", "request", "accounts")
            # Stock verifies group IDs on both target and backup account details.
            # Only a denied/missing group-name API is optional when IDs are visible.
            if sources["groups"]["state"] != "unavailable" or not memberships:
                required += ("groups",)
                if sources["groups"]["state"] == "unavailable":
                    errors.append(sources["groups"]["error"])
            sources_ready = all(sources[name]["state"] == "ok" for name in required)
            previous_accounts = account_map.copy()
            try:
                with self.rotation.lock:
                    self.rotation.ensure_storage()
                    if sources_ready:
                        self.rotation.resume_network(time.time())
                    else:
                        self.rotation.pause_for_network(next(sources[name]["error"] for name in required if sources[name]["state"] != "ok"))
                self.rotation.run(client, upstream + request, account_map, time.time(),
                                  allow_new_rotations=sources_ready, recover=False)
            except RotationStorageError:
                pass  # Keep upstream monitoring live and expose the storage fault separately.
            except APIError as exc:
                errors.append(friendly_error(exc))
                self.rotation.pause_for_network(errors[-1])
            if memberships is not None:
                for account_id, account in account_map.items():
                    if account is not previous_accounts.get(account_id):
                        update_memberships(memberships, account_id, account)

            self.rotation.enrich(self.account_names, self.group_names)
            rotation = self.rotation.snapshot()
            quarantined = {str(item["account_id"]) for item in rotation["active"]} & account_map.keys()
            account_stats = {"production": len(account_map) - len(quarantined), "total": len(account_map), "quarantined": len(quarantined)}
            cutoff = time.time() - DATA_RETENTION_HOURS * 3600
            with self.lock:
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
            self.rotation.pause_for_network(friendly)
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
            merged[record_key(item)] = item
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
                    try:
                        def on_page(batch: list[dict[str, Any]], name: str = name) -> None:
                            collected[name].extend(batch)
                            pages[name] += 1
                            self._set_history(f"{label} · 共 {sum(pages.values())} 页")
                        client.window(ENDPOINTS[name], start, end, on_page)
                    except APIError as exc:
                        failures[name] = str(exc)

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
            self._set_history("请求日志接口不可用，已回填错误日志" if logs_unavailable else "",
                              "partial" if logs_unavailable else "ok")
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
            client.usage_window(lower, upper, lambda page: batch.extend(normalize_usage(row) for row in page))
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
        self.source_cursors["usage"] = end.timestamp()
        with self.lock:
            self.value["sources"]["usage"] = {"state": "ok", "updated_at": now()}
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


def is_pilot_overload(error):
    return (str(error.get("status_code")) == "503" and
            any(marker in str(error.get("message") or "").lower()
                for marker in (*account_monitor.OVERLOAD_MARKERS, "overloaded")))


class TuningBackend:
    def __init__(self, client, metrics, membership_reader=None):
        self.client = client
        self.metrics = metrics
        self.membership_reader = membership_reader

    def full_groups_match(self, account_id, scoped):
        reader = self.membership_reader
        if reader is None:
            key = TUNING_MEMBERSHIP_KEY or API_KEY
            # The stock restricted DTO omits hidden memberships, even on repeated reads.
            if not key or key.startswith("adm_sc_"):
                return False
            reader = Client(BASE_URL, key)
        full = read_account(reader, str(account_id))
        members = set(group_ids_for(full))
        if not members or members != set(group_ids_for(scoped)):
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
        if any(entry["account_id"] == account_id and entry["status"] != "ready"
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

    def backups(self, account_id, target):
        required = explicit_models(target)
        memberships = set(group_ids_for(target))
        if not required or not memberships:
            return False
        excluded = schedule_journal.pending_pauses() | {str(account_id)}
        checks = {(group, model): 0 for group in memberships for model in required}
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
                if (not key.isascii() or not key.isdecimal() or key in seen or key in excluded
                        or not memberships.intersection(group_ids_for(entry)) or entry.get("platform") != target.get("platform")):
                    continue
                if read_budget <= 0:
                    return False
                read_budget -= 1
                seen.add(key)
                backup = read_account(self.client, key, deadline=deadline)
                if backup.get("platform") != target.get("platform") or not account_tuning.parameters(backup):
                    continue
                for group in memberships.intersection(group_ids_for(backup)):
                    if (key, group) in resting:
                        continue
                    recent = store.rotation.recent_failures
                    group_scope = json.dumps([target["platform"], str(group), ""])
                    for model in required:
                        scope = json.dumps([target["platform"], str(group), model])
                        stamp = time.time()
                        if (any(recent.get(item, {}).get(key, 0) >= stamp - ERROR_LOOKBACK_SECONDS for item in (scope, group_scope))
                                or not eligible_model_backup(backup, model, stamp)):
                            continue
                        checks[group, model] += 1
                if min(checks.values()) >= MIN_GROUP_MODEL_CAPACITY:
                    return True
            if not entries or (meta.get("pages") is not None and page >= meta["pages"]):
                break
        return False

    def write(self, account_id, desired):
        response = self.client.put(account_tuning.ACCOUNT_PATH + str(account_id), desired)
        if isinstance(response, dict) and response.get("code") not in (None, 0, 200):
            raise APIError("主站拒绝账号调参")


def tuning_group_samples(end, groups):
    base, key = account_monitor._config()
    read = account_monitor._DailyOverloadReader(account_monitor._opener(), base, key).get
    start = end - account_tuning.WINDOW
    result = {}
    for group in sorted(groups):
        events = {}
        identities = set()
        total = None
        for page in range(1, 41):
            data = read(ENDPOINTS["logs"], {"page": page, "page_size": 500, "group_id": str(group),
                                           "start_time": account_tuning.utc(start).isoformat(),
                                           "end_time": account_tuning.utc(end).isoformat()})
            if total is None:
                total = data["total"]
            if (not isinstance(data["items"], list) or type(total) is not int or not 0 <= total <= 20000
                    or total != data["total"] or type(data["pages"]) is not int):
                raise ValueError("试点分组请求日志分页不一致或超限")
            for item in data["items"]:
                row = normalize_log(item)
                if str(row["group_id"]) != str(group) or not row["request_id"] or row["status"] not in ("error", "success"):
                    raise ValueError("试点分组请求统计无法确认归属或最终结果")
                stamp = row["ts"]
                if stamp is None:
                    raise ValueError("试点分组请求时间缺失")
                identities.add((row["request_id"], stamp, row["status"], item.get("error_id")))
                if start <= stamp < end:
                    previous = events.get(row["request_id"])
                    rank = (row["explicit_outcome"], stamp, row["status"] == "error")
                    if previous is None or rank > previous[0]:
                        events[row["request_id"]] = (rank, row, pick(item, "queue_duration_ms", "queue_wait_ms"))
            if page >= data["pages"]:
                break
        else:
            raise ValueError("试点分组请求日志分页未完成")
        if len(identities) != total:
            raise ValueError("试点分组请求日志分页不完整")

        def tail(values):
            numbers = [value for value in values if type(value) in (float, int) and math.isfinite(value) and value >= 0]
            return quality.percentile(numbers, .95) if len(numbers) >= MIN_GROUP_SAMPLE else None

        result[str(group)] = {"requests": len(events),
                              "failures": sum(row["status"] == "error" for _, row, _ in events.values()),
                              "p95": tail(row["duration_ms"] for _, row, _ in events.values()),
                              "queue_p95": tail(queue for _, _, queue in events.values())}
    return result


MIN_GROUP_SAMPLE = account_tuning.MIN_GROUP_REQUESTS


def tuning_cycle(stamp):
    end = account_tuning.closed_window(stamp)
    with tuning_write_lock:
        state = account_tuner.read()
    trial = state["trial"]
    if trial:
        if trial["phase"] != "observing":
            return "待人工核对试调记录"
        if end - account_tuning.WINDOW < trial["applied_at"]:
            return "等待写入后的完整观察窗口"
        samples = ()
    else:
        if state["window"] == end:
            return "等待下一统计窗口"
        samples = tuple(account_monitor.tuning_attempts(account_tuning.utc(window), TUNING_ACCOUNTS)
                        for window in (end - account_tuning.WINDOW, end))
    metrics = tuning_group_samples(end, TUNING_GROUPS)
    backend = TuningBackend(Client(BASE_URL, TUNING_API_KEY), metrics)
    with tuning_write_lock, store.rotation.lock:
        # An operator may have taken over a trial while data was being collected.
        if account_tuner.read()["trial"] == trial:
            store.rotation.ensure_storage()
            account_tuner.step(backend, end, samples, TUNING_ACCOUNTS, TUNING_GROUPS)
            return ""
        return "试调记录已变化，等待重新评估"


def tuning_display(row, state, snapshot):
    summary = dict(state["accounts"].get(str(row["id"]), {}))
    sampled = snapshot.get("directory_started_at") or parse_time(snapshot.get("updated_at")) or 0
    verified = summary.get("verified_at") or summary.get("changed_at") or 0
    if not summary.get("current") or sampled > verified:
        summary.update(current=account_tuning.parameters(row), verified_at=sampled, source="目录快照")
    else:
        summary.update(verified_at=verified, source="主站回读")
    return {**summary, "hold": row["id"] in state["holds"]}


def tuning_loop():
    global tuning_status
    if not TUNING_READY:
        tuning_status = {**tuning_status, "error": "自动调参需要试点账号、分组、受限写入密钥及能读取完整成员关系的独立读取身份"}
        return
    while True:
        try:
            waiting = tuning_cycle(time.time())
            tuning_status = {"waiting": waiting, "error": "",
                             "last_evaluated_at": tuning_status["last_evaluated_at"] if waiting else now()}
        except (RuntimeError, *account_monitor.CARD_STORE_ERRORS,
                KeyError, ValueError, TypeError, AttributeError, EOFError, HTTPException) as exc:
            # Report error categories only. Raw upstream exceptions may contain credentials.
            reason = "上游采样返回业务错误" if type(exc) is RuntimeError else "采样、参数写入或回读失败"
            tuning_status = {**tuning_status, "waiting": "", "error": f"{reason}（{type(exc).__name__}），下轮重试"}
            try:
                with tuning_write_lock:
                    account_tuner.expire_unobserved_trial(time.time())
            except (*account_monitor.CARD_STORE_ERRORS, ValueError, KeyError, TypeError):
                pass
        time.sleep(900)


def recovery_loop() -> None:
    while True:
        started = time.monotonic()
        store.recover_rotation()
        time.sleep(max(2, POLL_SECONDS - (time.monotonic() - started)))


def read_html() -> str:
    # Read per request so UI edits show up on a browser refresh without restarting.
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    return html.replace("__ACCOUNT_NAV_HIDDEN__", "" if ACCOUNT_MONITOR_ENABLED else "hidden").replace("__OPS_WRITE_TOKEN__", WRITE_TOKEN).replace(
        "</body>", '<script src="/quality.js"></script></body>')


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


def schedule_pending(account_id, operation, observed=None):
    result = {**account_monitor.unknown_schedule(account_id), "outcome": "pending",
              "operation_id": operation["id"], "desired": bool(operation["desired"]),
              "schedule_revision": 2 * operation["seq"],
              "error": "调度结果待核对，请读取该账号的最新状态"}
    if type(observed) is bool:
        result["observed_schedulable"] = observed
    return result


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


def begin_schedule_change(client, account_id, row, operation_id, desired, membership_version):
    """Serialize pause intents with stock membership writes, including after restart."""
    if desired or not STOCK_ROTATION:
        return schedule_journal.begin(account_id, operation_id, desired)
    rotation = store.rotation

    def reserve_pause():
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
        membership_known = any(isinstance(row.get(key), list) for key in ("group_ids", "groups"))
        protected = set(group_ids_for(row)) & resting.keys() if membership_known else set(resting)
        if not protected:
            return reserve_pause()
        signature = rotation.file_signature, rotation.schedule_revision
        excluded = schedule_journal.pending_pauses() | {str(account_id)}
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
    if TUNING_ENABLED:
        with tuning_write_lock, store.rotation.lock:
            status, result = _account_schedule(account_id, actor, **options)
            if account_id in TUNING_ACCOUNTS:
                try:
                    result["tuning_hold"] = account_id in account_tuner.read()["holds"]
                except account_monitor.CARD_STORE_ERRORS:
                    result["tuning_hold"] = None
            return status, result
    return _account_schedule(account_id, actor, **options)


def _account_schedule(account_id, actor, *, expected=None, desired=None, operation_id=None, acknowledge=None):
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

    intent_seq = None
    if not API_KEY:
        return 503, {"outcome": "not_sent", "error": "未配置 Sub2API 管理密钥"}
    try:
        with schedule_journal.lock(account_id):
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
                state = account_monitor.update_account(row, publish=False)
                if TUNING_ENABLED and account_id in TUNING_ACCOUNTS and pending["desired"] == 0:
                    account_tuner.hold(account_id)
                schedule_journal.finish(account_id, pending["id"], state)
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
                if TUNING_ENABLED and desired is False:
                    if TUNING_READY and (account_id in TUNING_ACCOUNTS or TUNING_GROUPS.intersection(group_ids_for(row))):
                        with store.rotation.lock:
                            store.rotation.ensure_storage()
                            tuning_client = Client(BASE_URL, TUNING_API_KEY)
                            authoritative = read_account(tuning_client, str(account_id))
                            backend = TuningBackend(tuning_client, {})
                            if not backend.full_groups_match(account_id, authoritative) or not backend.backups(account_id, authoritative):
                                raise RotationConflict("无法确认该账号暂停后的逐模型备用容量")
                intent_seq = begin_schedule_change(client, account_id, row, operation_id, desired, membership_version)
            except RotationConflict as exc:
                audit("capacity_blocked")
                return 409, {"outcome": "not_sent", "error": str(exc)}
            except (RotationStorageError, CapacityDeferred, APIError, OSError, HTTPException):
                audit("capacity_unavailable")
                return 503, {"outcome": "not_sent", "error": "无法核实静置分组的备用容量，本次未暂停"}
            if not intent_seq:
                return 409, {**observe(row), "outcome": "rejected",
                             "error": "此调度请求已处理，请核对当前状态"}
            audit("requested")
            operation = {"id": operation_id, "desired": desired, "seq": intent_seq}
            try:
                client.post(path + "/schedulable", {"schedulable": desired})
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
            if TUNING_ENABLED and account_id in TUNING_ACCOUNTS and desired is False:
                account_tuner.hold(account_id)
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
            state = account_monitor.update_account(row, availability, publish=False)
            schedule_journal.finish(account_id, operation_id, state)
            audit("confirmed")
            return 200, {**state, "outcome": "confirmed", "operation_id": operation_id, "schedule_revision": 2 * intent_seq + 1}
    except account_monitor.CARD_STORE_ERRORS:
        audit("journal_unavailable")
        if intent_seq:
            return 503, schedule_pending(account_id, {"id": operation_id, "desired": desired, "seq": intent_seq})
        return 503, {"outcome": "unavailable", "error": "调度记录暂不可用，请稍后核对"}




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

    def send_status(self, query: dict[str, list[str]]) -> None:
        start, end = query_number(query, "start"), query_number(query, "end")
        tag, payload = store.snapshot(start, end)
        if self.headers.get("If-None-Match") == tag:
            return self.send_bytes(304, b"", "application/json; charset=utf-8", {"ETag": tag})
        self.send_json(200, payload, {"ETag": tag})

    def send_accounts(self, actor: str, *, force: bool = False) -> None:
        try:
            snapshot = account_monitor.snapshot(force=force)
        except account_monitor.SnapshotUnavailable as exc:
            return self.send_json(503, {"error": str(exc)})
        can_schedule = can_schedule_accounts(actor)
        schedule_error = ""
        schedule_changes = {}
        readonly_reason = ""
        if not ACCOUNT_SCHEDULING_ENABLED:
            readonly_reason = "服务端未开启账号调度写入"
        elif not can_schedule:
            readonly_reason = "当前登录身份未获调度授权"
        if can_schedule:
            try:
                schedule_changes = schedule_journal.changes(snapshot)
            except account_monitor.CARD_STORE_ERRORS:
                can_schedule = False
                schedule_error = "调度记录不可读取，暂时无法更改调度"
        can_use = can_reset_cards(actor)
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
        review = None
        if TUNING_ENABLED:
            try:
                tuning = account_tuner.read()
                if can_schedule:
                    review = account_tuner.review_ticket(tuning)
                rows = [{**row, "tuning": tuning_display(row, tuning, snapshot)} if row["id"] in TUNING_ACCOUNTS
                        else row for row in rows]
            except (*account_monitor.CARD_STORE_ERRORS, ValueError):
                notes.append("自动调参状态暂不可读取")
        self.send_json(200, {**snapshot, "tuning_review": review, "tuning_health": tuning_status if TUNING_ENABLED else None, "accounts": rows, "total": len(rows), "scheduling_enabled": can_schedule,
                             "schedule_store_error": schedule_error, "scheduling_readonly_reason": readonly_reason or schedule_error,
                             "reset_cards_enabled": can_use,
                             "reset_card_operations": {k: v for k, v in card_operations.items() if int(k) in verified},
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

    def do_GET(self) -> None:
        if not self.allowed_host():
            return self.send_json(403, {"error": "仅允许已配置的本机地址"})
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
            return self.send_bytes(200, read_html().encode("utf-8"), "text/html; charset=utf-8")
        if parsed.path == "/quality.js":
            return self.send_bytes(200, (ROOT / "quality.js").read_bytes(), "application/javascript; charset=utf-8")
        if parsed.path in {"/monitor-shell.js", "/monitor-shell.css"} or (ACCOUNT_MONITOR_ENABLED and parsed.path == "/accounts.js"):
            content_type = "text/css" if parsed.path.endswith(".css") else "application/javascript"
            return self.send_bytes(200, (ROOT / parsed.path[1:]).read_bytes(), content_type + "; charset=utf-8")
        if ACCOUNT_MONITOR_ENABLED and parsed.path in {"/accounts", "/accounts/"}:
            page = (ROOT / "accounts.html").read_text(encoding="utf-8").replace("__OPS_WRITE_TOKEN__", WRITE_TOKEN)
            policy = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                      "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            return self.send_bytes(200, page.encode(), "text/html; charset=utf-8", {"Content-Security-Policy": policy})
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
        if parsed.path == "/api/status":
            return self.send_status(query)
        if parsed.path == "/api/quality":
            return self.send_json(200, store.quality_snapshot())
        self.send_bytes(404, b'{"error":"not found"}', "application/json; charset=utf-8")

    def do_POST(self) -> None:
        try:
            return self.handle_post()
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
        if TUNING_ENABLED and parsed.path == "/api/tuning/close-review":
            if not can_schedule_accounts(actor):
                return self.send_json(403, {"error": "当前操作员未获授权核对调参"})
            payload = self.read_write_payload()
            if (set(payload) != {"account_id", "operation_id"} or type(payload["account_id"]) is not int
                    or not isinstance(payload["operation_id"], str) or not re.fullmatch("[0-9a-f]{32}", payload["operation_id"])):
                return self.send_json(400, {"error": "无效调参核对记录"})
            try:
                with tuning_write_lock:
                    closed = account_tuner.close_review(payload["account_id"], payload["operation_id"], actor)
            except account_monitor.CARD_STORE_ERRORS:
                return self.send_json(503, {"error": "调参结案记录保存失败"})
            return self.send_json(200 if closed else 409, {"closed": closed} if closed else {"error": "试调记录已变化，请刷新"})
        resume_tuning = re.fullmatch(r"/api/accounts/([1-9][0-9]{0,17})/tuning/resume", parsed.path)
        if TUNING_ENABLED and resume_tuning:
            account_id = int(resume_tuning[1])
            if account_id not in TUNING_ACCOUNTS or not can_schedule_accounts(actor):
                return self.send_json(403, {"error": "当前操作员未获授权恢复自动调参"})
            if self.read_write_payload() != {}:
                return self.send_json(400, {"error": "恢复自动调参不接受附加参数"})
            try:
                with tuning_write_lock:
                    live = read_account(Client(BASE_URL, API_KEY), str(account_id))
                    if (live.get("schedulable") is not True or schedule_journal.pending(account_id)
                            or not account_tuner.resume(account_id, account_tuning.parameters(live))):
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
            return self.send_status(query)
        if parsed.path == "/api/rotation/toggle":
            try:
                enabled = store.rotation.set_enabled(self.read_write_payload().get("enabled"), actor)
            except APIError as exc:
                return self.send_json(409, {"error": friendly_error(exc)})
            except ValueError as exc:
                return self.send_json(400, {"error": str(exc)})
            with store.lock:
                store.revision += 1
            store.update_rotation_readiness()
            return self.send_rotation(enabled=enabled)
        if parsed.path == "/api/rotation/settings":
            try:
                payload = self.read_write_payload()
                values = payload.get("cooldowns_hours")
                if not isinstance(values, list) or not 1 <= len(values) <= 8:
                    raise ValueError("需要提供 1 到 8 个静置时长")
                hours = [float(value) for value in values]
                if any(not 0 < value <= 24 * 30 for value in hours):
                    raise ValueError("静置时长必须是大于 0 且不超过 720 的小时数")
                probe_enabled = payload.get("probe_enabled", store.rotation.probe_enabled) is True
                probe_model = str(payload.get("probe_model") or store.rotation.probe_model)
                if probe_model not in PROBE_MODELS:
                    raise ValueError("探活模型不在允许列表中")
                raw_strategies = payload.get("strategies")
                strategies = []
                if raw_strategies is not None and (not isinstance(raw_strategies, list) or len(raw_strategies) > 20):
                    raise ValueError("最多支持 20 条静置策略")
                if isinstance(raw_strategies, list):
                    for index, item in enumerate(raw_strategies, 1):
                        if not isinstance(item, dict):
                            raise ValueError("静置策略格式无效")
                        strategy_id = str(item.get("id") or f"strategy-{index}")[:80]
                        name = str(item.get("name") or f"静置策略 {index}")[:80]
                        codes = []
                        for value in item.get("status_codes", []):
                            try:
                                code = int(value)
                            except (TypeError, ValueError):
                                raise ValueError("错误码必须是 100 到 599 的整数") from None
                            if not 100 <= code <= 599:
                                raise ValueError("错误码必须是 100 到 599 的整数")
                            codes.append(code)
                        keywords = [str(value).strip()[:120] for value in item.get("keywords", []) if str(value).strip()][:30]
                        if not codes or not keywords:
                            raise ValueError("每个静置策略都需要状态码和关键词")
                        cooldown_values = [float(value) for value in item.get("cooldowns_hours", item.get("cooldowns", []))]
                        if not 1 <= len(cooldown_values) <= 8 or any(not 0 < value <= 24 * 30 for value in cooldown_values):
                            raise ValueError("每个静置策略都需要有效的静置时长")
                        platforms = [str(value).strip().lower() for value in item.get("platforms", []) if str(value).strip()]
                        group_ids = []
                        for value in item.get("group_ids", []):
                            number = str(value).strip()
                            if not number.isdecimal() or int(number) <= 0:
                                raise ValueError(f"策略“{name}”的分组 ID 必须为正整数，请填写 ModelAPI 分组管理中的 ID")
                            group_ids.append(int(number))
                        # Incomplete scopes are saved for editing; match_strategy skips them.
                        strategies.append({"id": strategy_id, "name": name, "platforms": sorted(set(platforms)), "group_ids": sorted(set(group_ids)), "status_codes": sorted(set(codes)), "keywords": keywords, "cooldowns": [max(60, round(value * 3600)) for value in cooldown_values]})
                if raw_strategies is None:
                    strategies = default_strategies([max(60, round(value * 3600)) for value in hours])
                store.rotation.set_settings(strategies, probe_enabled, probe_model, payload.get("settings_revision"), actor)
                with store.lock:
                    store.revision += 1
                store.update_rotation_readiness()
                return self.send_rotation()
            except (ValueError, TypeError, OverflowError) as exc:
                return self.send_json(400, {"error": redact_text(str(exc))})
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
            if TUNING_ENABLED:
                threading.Thread(target=tuning_loop, daemon=True, name="account-tuning").start()
            print(f"Sub2API ops monitor listening on {BIND_HOST}:{PORT}", flush=True)
            server.serve_forever()
