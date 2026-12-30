"""DingTalk Enterprise Internal App bot channel gateway.

Uses DingTalk OpenAPI v1.0 (``https://api.dingtalk.com``) for OAuth2
``access_token`` auto-refresh and proactive/fallback delivery, and validated
``sessionWebhook`` replies (``https://oapi.dingtalk.com``) for low-latency
in-session responses.

Credentials stored under
``<state>/channels/dingtalk/accounts/<account_id>/credentials.json``:

    app_key (or client_id)         — Enterprise Internal App AppKey / ClientId
    app_secret (or client_secret)  — Enterprise Internal App AppSecret / ClientSecret
    robot_code                     — optional: defaults to app_key
    bot_name                       — optional: bot display name to strip from @mentions
    webhook_host                   — optional local bind host when webhook_port is set (default 127.0.0.1)
    webhook_port                   — optional local HTTP webhook listener port (disabled by default)

All outbound HTTP calls use the managed ``channel.dingtalk.api`` safe_http client.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextlib
import hashlib
import hmac
import json
import logging
import math
import re
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from openprogram.host._platform.language import Both
from openprogram.host.security.url_policy import URLPolicyError, normalize_origin
from openprogram.interfaces.channels.base import Channel

_log = logging.getLogger(__name__)

DINGTALK_API_BASE = "https://api.dingtalk.com"
DINGTALK_OAPI_BASE = "https://oapi.dingtalk.com"
ALLOWED_DINGTALK_ORIGINS = frozenset({DINGTALK_API_BASE, DINGTALK_OAPI_BASE})

#: Refresh OAuth2 access_token this many seconds before platform expiry.
TOKEN_REFRESH_LEAD_SECONDS = 300.0
#: Default replay-protection window for DingTalk webhook ``timestamp`` header (seconds).
DEFAULT_REPLAY_WINDOW_SECONDS = 300.0
#: Maximum accepted inbound webhook body size (1 MiB).
MAX_WEBHOOK_BODY_BYTES = 1024 * 1024
#: Socket timeout for the optional standalone local webhook HTTP server (seconds).
LOCAL_WEBHOOK_SOCKET_TIMEOUT_SECONDS = 10.0
#: Default sessionWebhook lifetime when payload omits sessionWebhookExpiredTime.
DEFAULT_SESSION_WEBHOOK_TTL_SECONDS = 120.0
#: Safety margin subtracted from sessionWebhookExpiredTime before fallback to OpenAPI.
SESSION_WEBHOOK_EXPIRY_MARGIN_SECONDS = 5.0

DINGTALK_AUTH_ERROR_CODES = frozenset({
    "InvalidAuthentication",
    "invalidToken",
    "InvalidAccessToken",
    "invalidClient",
    "invalidClientSecret",
    "40014",
    "42001",
    "88",
})
DINGTALK_TOKEN_RETRY_CODES = frozenset({
    "InvalidAuthentication",
    "invalidToken",
    "InvalidAccessToken",
    "40014",
    "42001",
})
DINGTALK_RATE_LIMIT_CODES = frozenset({
    "Forbidden.AccessDenied.QpsLimit",
    "Throttling",
    "130101",
    "429",
})

_MS_DIGITS = re.compile(r"^[0-9]{12,16}$", re.ASCII)
_SESSION_PARAM_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,512}$", re.ASCII)
_FORBIDDEN_WEBHOOK_QUERY_KEYS = frozenset({
    "access_token",
    "appkey",
    "appsecret",
    "sign",
    "timestamp",
})

_MSG_DEDUP_MAX = 2048
_MSG_DEDUP_TTL = 24 * 3600.0
_SESSION_CACHE_MAX = 4096
_SESSION_CACHE_TTL = 24 * 3600.0

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_MANAGERS: dict[tuple[str, str], "DingTalkTokenManager"] = {}

_MSG_DEDUP_LOCK = threading.Lock()
_SEEN_MESSAGES: OrderedDict[tuple[str, str], float] = OrderedDict()

_SESSION_LOCK = threading.Lock()
_SESSION_CONTEXTS: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_ADAPTERS: dict[str, "DingTalkChannel"] = {}


class DingTalkError(RuntimeError):
    """Base error for DingTalk gateway operations."""


class DingTalkAuthError(DingTalkError):
    """Permanent credential or authorization failure."""


class DingTalkAPIError(DingTalkError):
    """Transient or API-level failure from DingTalk OpenAPI."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        code: str = "",
        retryable: bool = False,
        retry_after: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


def credentials_pair(creds: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return ``(app_key, app_secret, robot_code)`` from stored credentials."""
    app_key = str(creds.get("app_key") or creds.get("client_id") or "").strip()
    app_secret = str(creds.get("app_secret") or creds.get("client_secret") or "").strip()
    robot_code = str(creds.get("robot_code") or app_key).strip()
    return app_key, app_secret, robot_code


def _parse_webhook_port(raw_port: Any) -> int:
    """Validate optional ``webhook_port`` as an integer in ``0..65535``."""
    if raw_port is None or raw_port == "":
        return 0
    if isinstance(raw_port, bool):
        raise ValueError("DingTalk webhook_port must be an integer between 0 and 65535")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("DingTalk webhook_port must be an integer between 0 and 65535") from exc
    if not (0 <= port <= 65535):
        raise ValueError("DingTalk webhook_port must be between 0 and 65535")
    return port


def validate_session_webhook(url: str) -> str | None:
    """Return ``url`` only when it targets DingTalk's exact ``sendBySession`` webhook."""
    clean = str(url or "").strip()
    if not clean:
        return None
    if "\\" in clean or "#" in clean:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean):
        return None
    try:
        origin = normalize_origin(clean)
    except URLPolicyError:
        return None
    if origin != DINGTALK_OAPI_BASE:
        return None
    parts = urlsplit(clean)
    if parts.scheme.lower() != "https" or parts.fragment:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    if parts.hostname != "oapi.dingtalk.com" or parts.port not in (None, 443):
        return None
    if "%" in parts.path or parts.path != "/robot/sendBySession":
        return None
    if any(seg in (".", "..") for seg in parts.path.split("/")):
        return None
    if not parts.query:
        return None
    session_vals: list[str] = []
    for raw_pair in parts.query.split("&"):
        raw_key, sep, raw_val = raw_pair.partition("=")
        if not sep:
            return None
        key = unquote(raw_key)
        val = unquote(raw_val)
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in key + val):
            return None
        low_key = key.lower()
        if low_key in _FORBIDDEN_WEBHOOK_QUERY_KEYS:
            return None
        if low_key == "session":
            if key != "session":
                return None
            session_vals.append(val)
    if len(session_vals) != 1 or not _SESSION_PARAM_RE.fullmatch(session_vals[0]):
        return None
    return clean


def markdown_title(text: str, *, max_chars: int = 64) -> str:
    """Extract a concise single-line title required by DingTalk Markdown messages."""
    for raw_line in (text or "").splitlines():
        line = re.sub(r"^[#>\s*\-`]+", "", raw_line).strip()
        if line:
            return line[:max_chars]
    return "Message"


# ---------------------------------------------------------------------------
# Thread-safe OAuth2 access_token manager
# ---------------------------------------------------------------------------

def _parse_retry_after(headers: Any, body: Mapping[str, Any] | None = None) -> float:
    raw = None
    if headers is not None:
        with contextlib.suppress(Exception):
            raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None and isinstance(body, Mapping):
        raw = body.get("retry_after") or body.get("retryAfter")
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, val) if math.isfinite(val) else 0.0


class DingTalkTokenManager:
    """Thread-safe DingTalk OAuth2 ``access_token`` cache with proactive refresh."""

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        *,
        refresh_lead_s: float = TOKEN_REFRESH_LEAD_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app_key = str(app_key).strip()
        self.app_secret = str(app_secret).strip()
        self._refresh_lead_s = max(0.0, float(refresh_lead_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str = ""
        self._refresh_at: float = 0.0
        self._expires_at: float = 0.0

    def get_token(self, *, force_refresh: bool = False) -> str:
        """Return a valid cached token, refreshing ahead of expiry when needed."""
        now = self._clock()
        if not force_refresh and self._token and now < self._refresh_at:
            return self._token
        with self._lock:
            now = self._clock()
            if not force_refresh and self._token and now < self._refresh_at:
                return self._token
            token, expire_in = self._fetch_token()
            fetched_at = self._clock()
            ttl = max(1.0, float(expire_in))
            lead = min(self._refresh_lead_s, ttl * 0.5) if ttl <= self._refresh_lead_s else self._refresh_lead_s
            self._token = token
            self._expires_at = fetched_at + ttl
            self._refresh_at = fetched_at + max(0.0, ttl - lead)
            return self._token

    def invalidate(self) -> None:
        with self._lock:
            self._token = ""
            self._refresh_at = 0.0
            self._expires_at = 0.0

    def _fetch_token(self) -> tuple[str, float]:
        from openprogram.host.security.safe_http import safe_client

        url = f"{DINGTALK_API_BASE}/v1.0/oauth2/accessToken"
        with safe_client("channel.dingtalk.api") as client:
            resp = client.post(
                url,
                headers={"Content-Type": "application/json"},
                json={"appKey": self.app_key, "appSecret": self.app_secret},
                timeout=10,
            )
        data: dict[str, Any] = {}
        with contextlib.suppress(ValueError):
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed
        if resp.status_code in (401, 403):
            raise DingTalkAuthError(f"DingTalk OAuth2 rejected (HTTP {resp.status_code})")
        if resp.status_code == 429:
            raise DingTalkAPIError(
                "DingTalk OAuth2 rate limited",
                status_code=429,
                retryable=True,
                retry_after=_parse_retry_after(getattr(resp, "headers", None), data),
            )
        if not resp.is_success:
            code = str(data.get("code") or "")
            if code in DINGTALK_AUTH_ERROR_CODES:
                raise DingTalkAuthError(f"DingTalk auth failed (code={code})")
            raise DingTalkAPIError(
                f"DingTalk OAuth2 failed (HTTP {resp.status_code})",
                status_code=resp.status_code,
                code=code,
                retryable=resp.status_code >= 500,
            )
        token = str(data.get("accessToken") or "").strip()
        if not token:
            code = str(data.get("code") or data.get("errcode") or "")
            if code in DINGTALK_AUTH_ERROR_CODES:
                raise DingTalkAuthError(f"DingTalk auth failed (code={code})")
            raise DingTalkAPIError("DingTalk OAuth2 response missing accessToken", code=code)
        raw_expire = data.get("expireIn")
        if raw_expire is None or isinstance(raw_expire, bool):
            expire_in = 7200.0
        else:
            try:
                expire_in = float(raw_expire)
            except (TypeError, ValueError):
                expire_in = 7200.0
        if not math.isfinite(expire_in) or expire_in <= 0:
            expire_in = 7200.0
        return token, expire_in


def _token_manager_for_creds(
    creds: Mapping[str, Any],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> DingTalkTokenManager:
    app_key, app_secret, _ = credentials_pair(creds)
    if not app_key or not app_secret:
        raise DingTalkAuthError("DingTalk account missing app_key or app_secret")
    key = (app_key, app_secret)
    with _TOKEN_CACHE_LOCK:
        mgr = _TOKEN_MANAGERS.get(key)
        if mgr is None:
            mgr = DingTalkTokenManager(app_key, app_secret, clock=clock)
            _TOKEN_MANAGERS[key] = mgr
        return mgr


def get_access_token(
    account_id: str,
    *,
    creds: Mapping[str, Any] | None = None,
    force_refresh: bool = False,
) -> str:
    if creds is None:
        from openprogram.interfaces.channels import accounts as _accounts
        creds = _accounts.load_credentials("dingtalk", account_id)
    return _token_manager_for_creds(creds).get_token(force_refresh=force_refresh)


def invalidate_access_token(
    account_id: str,
    *,
    creds: Mapping[str, Any] | None = None,
) -> None:
    if creds is None:
        from openprogram.interfaces.channels import accounts as _accounts
        creds = _accounts.load_credentials("dingtalk", account_id)
    app_key, app_secret, _ = credentials_pair(creds)
    if not app_key or not app_secret:
        return
    with _TOKEN_CACHE_LOCK:
        mgr = _TOKEN_MANAGERS.get((app_key, app_secret))
    if mgr is not None:
        mgr.invalidate()


# ---------------------------------------------------------------------------
# SessionWebhook & chat context cache
# ---------------------------------------------------------------------------

def remember_session_context(
    account_id: str,
    target: str,
    *,
    session_webhook: str = "",
    expires_at: float = 0.0,
    chat_type: str = "direct",
    robot_code: str = "",
    now: float | None = None,
) -> None:
    """Cache validated ``sessionWebhook`` and conversation metadata for ``(account_id, target)``."""
    clean_target = str(target or "").strip()
    if not clean_target:
        return
    cur = time.time() if now is None else float(now)
    valid_webhook = validate_session_webhook(session_webhook) if session_webhook else None
    if session_webhook and not valid_webhook:
        _log.warning(
            "[dingtalk:%s] ignoring sessionWebhook with untrusted origin for %s",
            account_id, clean_target,
        )
    effective_expiry = (
        float(expires_at)
        if expires_at > 0
        else (cur + DEFAULT_SESSION_WEBHOOK_TTL_SECONDS if valid_webhook else 0.0)
    )
    key = (account_id, clean_target)
    entry = {
        "session_webhook": valid_webhook or "",
        "expires_at": effective_expiry,
        "chat_type": chat_type,
        "robot_code": robot_code,
        "updated_at": cur,
    }
    with _SESSION_LOCK:
        _SESSION_CONTEXTS[key] = entry
        _SESSION_CONTEXTS.move_to_end(key)
        while _SESSION_CONTEXTS:
            oldest_key, oldest_val = next(iter(_SESSION_CONTEXTS.items()))
            if len(_SESSION_CONTEXTS) > _SESSION_CACHE_MAX or (
                cur - float(oldest_val.get("updated_at") or 0.0) > _SESSION_CACHE_TTL
            ):
                _SESSION_CONTEXTS.popitem(last=False)
            else:
                break


def get_session_webhook(
    account_id: str,
    target: str,
    *,
    now: float | None = None,
) -> str | None:
    """Return a non-expired validated ``sessionWebhook`` URL for ``target``, else ``None``."""
    cur = time.time() if now is None else float(now)
    key = (account_id, str(target or "").strip())
    with _SESSION_LOCK:
        entry = _SESSION_CONTEXTS.get(key)
        if not entry:
            return None
        url = str(entry.get("session_webhook") or "")
        expires_at = float(entry.get("expires_at") or 0.0)
        if not url or cur >= expires_at - SESSION_WEBHOOK_EXPIRY_MARGIN_SECONDS:
            return None
        _SESSION_CONTEXTS.move_to_end(key)
        return url


def invalidate_session_webhook(account_id: str, target: str) -> None:
    """Clear a rejected/expired sessionWebhook while preserving chat_type metadata."""
    key = (account_id, str(target or "").strip())
    with _SESSION_LOCK:
        entry = _SESSION_CONTEXTS.get(key)
        if entry is not None:
            entry["session_webhook"] = ""
            entry["expires_at"] = 0.0


def get_chat_context(account_id: str, target: str) -> dict[str, Any] | None:
    key = (account_id, str(target or "").strip())
    with _SESSION_LOCK:
        entry = _SESSION_CONTEXTS.get(key)
        return dict(entry) if entry is not None else None


def clear_state() -> None:
    """Reset cached tokens, sessionWebhook state, and dedup cache (intended for tests)."""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_MANAGERS.clear()
    with _MSG_DEDUP_LOCK:
        _SEEN_MESSAGES.clear()
    with _SESSION_LOCK:
        _SESSION_CONTEXTS.clear()


# ---------------------------------------------------------------------------
# Strict HMAC-SHA256 webhook verification & deduplication
# ---------------------------------------------------------------------------

def compute_dingtalk_signature(timestamp_ms: str, app_secret: str) -> str:
    """Compute DingTalk callback HMAC-SHA256 signature (base64)."""
    string_to_sign = f"{timestamp_ms}\n{app_secret}".encode("utf-8")
    digest = hmac.new(
        app_secret.encode("utf-8"),
        string_to_sign,
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_dingtalk_signature(
    headers: Mapping[str, str],
    app_secret: str,
    *,
    now: float | None = None,
    replay_window_s: float = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> tuple[bool, str | None]:
    """Verify DingTalk callback ``timestamp`` (ms) and ``sign`` (HMAC-SHA256) headers.

    Rejects missing headers, malformed/non-millisecond timestamps, timestamps
    outside ``replay_window_s``, and signature mismatches using constant-time
    :func:`hmac.compare_digest`.
    """
    if not app_secret:
        return False, "missing_app_secret"
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    ts_raw = lowered.get("timestamp") or ""
    sign = lowered.get("sign") or ""
    if not ts_raw or not sign:
        return False, "missing_dingtalk_signature_headers"
    if not _MS_DIGITS.fullmatch(ts_raw):
        return False, "invalid_dingtalk_timestamp"
    ts_ms = int(ts_raw)
    cur_ms = (time.time() if now is None else float(now)) * 1000.0
    if abs(cur_ms - ts_ms) > float(replay_window_s) * 1000.0:
        return False, "timestamp_outside_replay_window"
    expected = compute_dingtalk_signature(ts_raw, app_secret)
    if hmac.compare_digest(sign.encode("utf-8"), expected.encode("utf-8")):
        return True, None
    return False, "invalid_dingtalk_signature"


def _first_msg(account_id: str, msg_id: str, *, now: float | None = None) -> bool:
    """Return True if ``msg_id`` has not been seen recently for ``account_id``."""
    clean = str(msg_id or "").strip()
    if not clean:
        return True
    cur = time.monotonic() if now is None else float(now)
    key = (account_id, clean)
    with _MSG_DEDUP_LOCK:
        while _SEEN_MESSAGES:
            oldest_key, oldest_ts = next(iter(_SEEN_MESSAGES.items()))
            if len(_SEEN_MESSAGES) > _MSG_DEDUP_MAX or (cur - oldest_ts > _MSG_DEDUP_TTL):
                _SEEN_MESSAGES.popitem(last=False)
            else:
                break
        if key in _SEEN_MESSAGES:
            return False
        _SEEN_MESSAGES[key] = cur
        _SEEN_MESSAGES.move_to_end(key)
        while len(_SEEN_MESSAGES) > _MSG_DEDUP_MAX:
            _SEEN_MESSAGES.popitem(last=False)
        return True


def _extract_message_text(payload: Mapping[str, Any], *, bot_name: str = "") -> str:
    """Extract clean text from DingTalk ``text`` / ``richText`` / ``markdown`` callbacks."""
    msgtype = str(payload.get("msgtype") or "text").strip().lower()
    text = ""
    if msgtype == "text":
        text_obj = payload.get("text")
        if isinstance(text_obj, Mapping):
            text = str(text_obj.get("content") or "")
    elif msgtype == "richtext":
        content = payload.get("content")
        items = content.get("richText") if isinstance(content, Mapping) else None
        if isinstance(items, list):
            parts = [
                str(item.get("text") or "")
                for item in items
                if isinstance(item, Mapping) and item.get("text")
            ]
            text = "".join(parts)
    elif msgtype == "markdown":
        md_obj = payload.get("markdown")
        if isinstance(md_obj, Mapping):
            text = str(md_obj.get("text") or "")

    text = text.strip()
    if bot_name and text:
        pattern = re.compile(rf"@{re.escape(bot_name)}(?:\s+|$)")
        text = pattern.sub("", text).strip()
    return text


# ---------------------------------------------------------------------------
# Active adapter registry for server webhook routing
# ---------------------------------------------------------------------------

def get_active_adapter(account_id: str) -> "DingTalkChannel | None":
    with _ACTIVE_LOCK:
        return _ACTIVE_ADAPTERS.get(account_id)


def dispatch_webhook(
    account_id: str,
    headers: Mapping[str, str],
    body: bytes | str,
    *,
    now: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """Deliver an HTTP webhook request to the active DingTalk adapter.

    Never instantiates ad-hoc adapters or thread pools per request. When no
    active adapter is running, validates configuration and HMAC-SHA256
    authentication first and returns ``503`` so DingTalk retries once active.
    """
    adapter = get_active_adapter(account_id)
    if adapter is not None:
        return adapter.handle_webhook(headers, body, now=now)

    from openprogram.interfaces.channels import accounts as _accounts

    try:
        creds = _accounts.load_credentials("dingtalk", account_id)
        app_key, app_secret, _ = credentials_pair(creds)
        if not app_key or not app_secret:
            return 503, {"error": "channel_account_misconfigured"}
        _parse_webhook_port(creds.get("webhook_port"))
    except (ValueError, RuntimeError):
        _log.warning("[dingtalk:%s] webhook rejected due to invalid account configuration", account_id)
        return 503, {"error": "channel_account_misconfigured"}

    raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    if len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
        return 413, {"error": "payload_too_large"}

    ok, reason = verify_dingtalk_signature(headers, app_secret, now=now)
    if not ok:
        return 401, {"error": reason or "invalid_dingtalk_signature"}
    return 503, {"error": "channel_adapter_not_running"}


# ---------------------------------------------------------------------------
# Channel implementation
# ---------------------------------------------------------------------------

class DingTalkChannel(Channel):
    """DingTalk Enterprise Internal App bot channel adapter."""

    platform_id = "dingtalk"
    # DingTalk robot messages (sessionWebhook / sampleMarkdown) cannot be edited
    # in place after sending; disable placeholder edits and use paragraph streaming.
    progress_stream = False

    def __init__(
        self,
        account_id: str = "default",
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(account_id=account_id)
        from openprogram.interfaces.channels import accounts as _accounts

        creds = _accounts.load_credentials("dingtalk", account_id)
        app_key, app_secret, robot_code = credentials_pair(creds)
        if not app_key or not app_secret:
            login = f"openprogram channels accounts login dingtalk --id {account_id}"
            raise RuntimeError(Both(
                f"DingTalk account {account_id!r} needs app_key and app_secret. Run `{login}`.",
                f"钉钉账号 {account_id!r} 需要 app_key 和 app_secret。请运行 `{login}`。",
            ))
        self.app_key = app_key
        self.app_secret = app_secret
        self.robot_code = robot_code
        self.bot_name = str(creds.get("bot_name") or "").strip()
        self.webhook_host = str(creds.get("webhook_host") or "127.0.0.1").strip() or "127.0.0.1"
        self.webhook_port = _parse_webhook_port(creds.get("webhook_port"))
        self._token_manager = _token_manager_for_creds(creds, clock=clock)

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        return self._token_manager.get_token(force_refresh=force_refresh)

    def handle_webhook(
        self,
        headers: Mapping[str, str],
        body: bytes | str,
        *,
        now: float | None = None,
        replay_window_s: float = DEFAULT_REPLAY_WINDOW_SECONDS,
    ) -> tuple[int, dict[str, Any]]:
        """Verify HMAC-SHA256 signature, deduplicate by ``msgId``, and ingest callback."""
        raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        if len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
            return 413, {"error": "payload_too_large"}

        ok, reason = verify_dingtalk_signature(
            headers,
            self.app_secret,
            now=now,
            replay_window_s=replay_window_s,
        )
        if not ok:
            return 401, {"error": reason or "invalid_dingtalk_signature"}

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, {"error": "invalid_json"}
        if not isinstance(payload, dict):
            return 400, {"error": "invalid_json"}

        msg_id = str(payload.get("msgId") or "").strip()
        if not msg_id:
            return 400, {"error": "missing_msg_id"}
        if not _first_msg(self.account_id, msg_id):
            return 200, {"ok": True, "duplicate": True, "msgId": msg_id}

        ch_msg = self.parse_callback(payload, now=now)
        if ch_msg is None:
            return 200, {"ok": True, "ignored": True, "msgId": msg_id}

        self.handle_inbound(ch_msg)
        return 200, {"ok": True, "msgId": ch_msg.message_id}

    def parse_callback(
        self,
        payload: Mapping[str, Any],
        *,
        now: float | None = None,
    ):
        """Parse a verified DingTalk callback payload into :class:`ChannelMessage`, or ``None``."""
        from openprogram.interfaces.channels.inbound._message import ChannelMessage

        text = _extract_message_text(payload, bot_name=self.bot_name)
        if not text:
            return None

        # Fail closed: require explicit conversationType ("1" = DM, "2" = group).
        conv_type = str(payload.get("conversationType") or "").strip()
        if conv_type not in ("1", "2"):
            return None
        is_group = conv_type == "2"
        chat_type = "group" if is_group else "direct"

        sender_staff_id = str(payload.get("senderStaffId") or "").strip()
        sender_id = str(payload.get("senderId") or "").strip()
        chatbot_user_id = str(payload.get("chatbotUserId") or "").strip()
        if chatbot_user_id and chatbot_user_id in (sender_staff_id, sender_id):
            return None

        user_id = sender_staff_id or sender_id
        conversation_id = str(payload.get("conversationId") or "").strip()
        chat_id = conversation_id if is_group else (user_id or conversation_id)
        if not chat_id:
            return None

        at_users = payload.get("atUsers")
        at_ids = {
            str(u.get("dingtalkId") or "").strip()
            for u in (at_users if isinstance(at_users, list) else ())
            if isinstance(u, Mapping)
        }
        mentioned = (
            (not is_group)
            or bool(payload.get("isInAtList"))
            or bool(chatbot_user_id and chatbot_user_id in at_ids)
        )

        # Cache validated sessionWebhook only after verifying sender authorization
        # for groups (and a non-empty sender id for DMs) so unauthorized group
        # members cannot poison sessionWebhook or robot_code.
        can_cache_session = bool(user_id)
        if is_group and can_cache_session:
            from openprogram.interfaces.channels.inbound import _access

            can_cache_session = (
                _access.group_sender_access(
                    "dingtalk", self.account_id, chat_id, user_id,
                )
                is not None
            )

        if can_cache_session:
            webhook_url = str(payload.get("sessionWebhook") or "").strip()
            exp_raw = payload.get("sessionWebhookExpiredTime") or 0
            try:
                exp_val = float(exp_raw) if not isinstance(exp_raw, bool) else 0.0
            except (TypeError, ValueError):
                exp_val = 0.0
            if not math.isfinite(exp_val):
                exp_val = 0.0
            expires_at = exp_val / 1000.0 if exp_val > 1e12 else exp_val

            payload_robot_code = str(payload.get("robotCode") or "").strip()
            if self.robot_code:
                effective_robot_code = self.robot_code
                if payload_robot_code and payload_robot_code != self.robot_code:
                    _log.warning(
                        "[dingtalk:%s] ignoring mismatched payload robotCode for %s",
                        self.account_id, chat_id,
                    )
            else:
                effective_robot_code = payload_robot_code

            remember_session_context(
                self.account_id,
                chat_id,
                session_webhook=webhook_url,
                expires_at=expires_at,
                chat_type=chat_type,
                robot_code=effective_robot_code,
                now=now,
            )

        create_at_raw = payload.get("createAt") or 0
        try:
            create_at = float(create_at_raw)
        except (TypeError, ValueError):
            create_at = 0.0
        ts = create_at / 1000.0 if create_at > 1e12 else create_at

        return ChannelMessage(
            text=text,
            chat_id=chat_id,
            user_id=user_id,
            user_display=str(payload.get("senderNick") or user_id or chat_id),
            message_id=str(payload.get("msgId") or "").strip(),
            chat_type=chat_type,
            ts=ts,
            mentioned=mentioned,
            from_bot=False,
        )

    def run(self, stop: threading.Event) -> None:
        """Verify credentials, register active webhook receiver, and wait until ``stop``."""
        tag = f"dingtalk:{self.account_id}"
        try:
            self.get_access_token()
        except DingTalkAuthError as exc:
            _log.error("[%s] DingTalk credentials rejected (%s) — operator action needed.", tag, exc)
            return

        with _ACTIVE_LOCK:
            _ACTIVE_ADAPTERS[self.account_id] = self

        server = None
        server_thread = None
        try:
            if self.webhook_port > 0:
                server, server_thread = self._start_local_webhook_server()
                _log.info(
                    "[%s] listening for DingTalk webhooks on %s:%s",
                    tag, self.webhook_host, server.server_address[1],
                )
            with self.waiting_for_platform():
                stop.wait()
        finally:
            with _ACTIVE_LOCK:
                if _ACTIVE_ADAPTERS.get(self.account_id) is self:
                    _ACTIVE_ADAPTERS.pop(self.account_id, None)
            if server is not None:
                with contextlib.suppress(Exception):
                    server.shutdown()
                    server.server_close()
            if server_thread is not None:
                server_thread.join(timeout=2.0)

    def _start_local_webhook_server(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        adapter = self

        class _Handler(BaseHTTPRequestHandler):
            timeout = LOCAL_WEBHOOK_SOCKET_TIMEOUT_SECONDS

            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(self.timeout)

            def do_POST(self) -> None:  # noqa: N802
                if str(self.headers.get("Transfer-Encoding") or "").strip():
                    self._send_json(411, {"error": "length_required"})
                    return
                raw_length = self.headers.get("Content-Length")
                if raw_length is None:
                    self._send_json(411, {"error": "length_required"})
                    return
                try:
                    length = int(raw_length)
                except ValueError:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                if length < 0:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                if length > MAX_WEBHOOK_BODY_BYTES:
                    self._send_json(413, {"error": "payload_too_large"})
                    return
                try:
                    raw = self.rfile.read(length) if length else b""
                except (TimeoutError, OSError):
                    return
                if len(raw) != length:
                    self._send_json(400, {"error": "incomplete_body"})
                    return
                headers = {k.lower(): v for k, v in self.headers.items()}
                status, payload = adapter.handle_webhook(headers, raw)
                self._send_json(status, payload)

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _log.debug("[dingtalk:%s] " + format, adapter.account_id, *args)

        server = ThreadingHTTPServer((self.webhook_host, self.webhook_port), _Handler)
        server.daemon_threads = True
        thread = threading.Thread(
            target=server.serve_forever,
            daemon=True,
            name=f"dingtalk-webhook-{self.account_id}",
        )
        thread.start()
        return server, thread


__all__ = [
    "ALLOWED_DINGTALK_ORIGINS",
    "DEFAULT_REPLAY_WINDOW_SECONDS",
    "DEFAULT_SESSION_WEBHOOK_TTL_SECONDS",
    "DINGTALK_API_BASE",
    "DINGTALK_AUTH_ERROR_CODES",
    "DINGTALK_OAPI_BASE",
    "DINGTALK_RATE_LIMIT_CODES",
    "DINGTALK_TOKEN_RETRY_CODES",
    "DingTalkAPIError",
    "DingTalkAuthError",
    "DingTalkChannel",
    "DingTalkError",
    "DingTalkTokenManager",
    "LOCAL_WEBHOOK_SOCKET_TIMEOUT_SECONDS",
    "MAX_WEBHOOK_BODY_BYTES",
    "SESSION_WEBHOOK_EXPIRY_MARGIN_SECONDS",
    "TOKEN_REFRESH_LEAD_SECONDS",
    "clear_state",
    "compute_dingtalk_signature",
    "credentials_pair",
    "dispatch_webhook",
    "get_access_token",
    "get_active_adapter",
    "get_chat_context",
    "get_session_webhook",
    "invalidate_access_token",
    "invalidate_session_webhook",
    "markdown_title",
    "remember_session_context",
    "validate_session_webhook",
    "verify_dingtalk_signature",
]
