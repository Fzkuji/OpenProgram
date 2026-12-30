"""Feishu / Lark bot channel gateway (Event Subscription webhooks + OpenAPI).

Supports both Feishu (``https://open.feishu.cn``) and international Lark
(``https://open.larksuite.com``) via the account's configured ``domain`` /
``api_base`` credential field.

Credentials stored under
``<state>/channels/feishu/accounts/<account_id>/credentials.json``:

    app_id             — Feishu / Lark application ID (cli_...)
    app_secret         — Feishu / Lark application secret
    domain / api_base  — optional: "feishu" (default), "lark", or exact base URL
    verification_token — optional: event subscription verification token
    encrypt_key        — optional: event subscription encrypt key (enables
                         X-Lark-Signature verification and AES-256-CBC decryption)
    bot_open_id        — optional: bot's own open_id (also fetched via /open-apis/bot/v3/info)
    reply_in_thread    — optional bool (default True): reply in-thread for group messages
    webhook_host       — optional local bind host when webhook_port is set (default 127.0.0.1)
    webhook_port       — optional local HTTP webhook listener port (disabled by default)

All outbound HTTP calls use the managed ``channel.feishu.api`` safe_http client.
"""
from __future__ import annotations

import base64
import binascii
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

from openprogram.host._platform.language import Both
from openprogram.host.security.url_policy import URLPolicyError, normalize_origin
from openprogram.interfaces.channels.base import Channel

_log = logging.getLogger(__name__)

FEISHU_API_BASE = "https://open.feishu.cn"
LARK_API_BASE = "https://open.larksuite.com"
ALLOWED_FEISHU_ORIGINS = frozenset({FEISHU_API_BASE, LARK_API_BASE})

#: Refresh tenant_access_token this many seconds before platform expiry.
TOKEN_REFRESH_LEAD_SECONDS = 300.0
#: Default replay-protection window for X-Lark-Request-Timestamp.
DEFAULT_REPLAY_WINDOW_SECONDS = 300.0
#: Maximum accepted inbound webhook body size (1 MiB).
MAX_WEBHOOK_BODY_BYTES = 1024 * 1024
#: Socket timeout for the optional standalone local webhook HTTP server (seconds).
LOCAL_WEBHOOK_SOCKET_TIMEOUT_SECONDS = 10.0

#: Feishu OpenAPI error codes indicating credential / token authentication failure.
FEISHU_AUTH_ERROR_CODES = frozenset({
    10003,      # invalid app_id / app_secret
    10014,      # invalid app_secret
    20001,      # app not installed / unauthorized
    99991663,   # invalid access token
    99991664,   # invalid tenant access token
    99991668,   # access token expired
    99991671,   # token invalid
    99991672,   # access denied / missing scope
})
#: Feishu OpenAPI error codes indicating an expired/invalid tenant token worth one refresh.
FEISHU_TOKEN_RETRY_CODES = frozenset({99991663, 99991664, 99991668, 99991671})
#: Feishu OpenAPI error codes indicating rate limiting.
FEISHU_RATE_LIMIT_CODES = frozenset({11232, 99991400, 99991403})
#: Feishu OpenAPI error codes indicating an invalid or unreachable target.
FEISHU_BAD_TARGET_CODES = frozenset({230001, 230002, 230006, 230011, 230013})

_EVENT_DEDUP_MAX = 2048
_EVENT_DEDUP_TTL = 24 * 3600.0
_SENT_IDS_MAX = 512

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_MANAGERS: dict[tuple[str, str, str], "FeishuTokenManager"] = {}

_EVENT_DEDUP_LOCK = threading.Lock()
_SEEN_EVENTS: OrderedDict[tuple[str, str], float] = OrderedDict()

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_ADAPTERS: dict[str, "FeishuChannel"] = {}

_SENT_LOCK = threading.Lock()
_SENT_MESSAGE_IDS: OrderedDict[tuple[str, str], float] = OrderedDict()

_RECEIVE_ID_PREFIXES = ("chat_id", "open_id", "union_id", "user_id", "email")
_FEISHU_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)
_TS_DIGITS = re.compile(r"^[0-9]{9,15}$", re.ASCII)


def is_valid_message_id(value: str) -> bool:
    """Return True when ``value`` is a safe Feishu message / thread ID token."""
    return bool(isinstance(value, str) and _FEISHU_ID_RE.fullmatch(value))


def parse_feishu_code(data: Mapping[str, Any], *, default: int = -1) -> int:
    """Safely parse Feishu's integer status ``code`` (returns ``default`` on non-int/bool)."""
    raw = data.get("code", default)
    if isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _parse_webhook_port(raw_port: Any) -> int:
    """Validate optional ``webhook_port`` as an integer in ``0..65535``."""
    if raw_port is None or raw_port == "":
        return 0
    if isinstance(raw_port, bool):
        raise ValueError("Feishu webhook_port must be an integer between 0 and 65535")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("Feishu webhook_port must be an integer between 0 and 65535") from exc
    if not (0 <= port <= 65535):
        raise ValueError("Feishu webhook_port must be between 0 and 65535")
    return port


class FeishuError(RuntimeError):
    """Base error for Feishu / Lark gateway operations."""


class FeishuAuthError(FeishuError):
    """Permanent credential or authorization failure."""


class FeishuAPIError(FeishuError):
    """Transient or API-level failure from Feishu / Lark OpenAPI."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        code: int = 0,
        retryable: bool = False,
        retry_after: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


class FeishuWebhookError(FeishuError):
    """Webhook verification, decryption, or payload parsing failure."""

    def __init__(self, reason: str, *, status_code: int = 401) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


def resolve_api_base(configured: str | None = None) -> str:
    """Resolve ``feishu`` / ``lark`` or an explicit URL to an audited API origin."""
    raw = str(configured or "").strip()
    if not raw:
        return FEISHU_API_BASE
    low = raw.lower()
    if low in ("feishu", "cn", "china"):
        return FEISHU_API_BASE
    if low in ("lark", "intl", "global", "larksuite"):
        return LARK_API_BASE
    try:
        origin = normalize_origin(raw)
    except URLPolicyError as exc:
        raise ValueError(f"invalid Feishu/Lark api_base: {exc.reason}") from exc
    if origin not in ALLOWED_FEISHU_ORIGINS:
        raise ValueError(
            f"unsupported Feishu/Lark origin {origin!r}; "
            f"expected one of {sorted(ALLOWED_FEISHU_ORIGINS)}"
        )
    return origin


def api_base_from_creds(creds: Mapping[str, Any]) -> str:
    configured = creds.get("api_base") or creds.get("base_url") or creds.get("domain")
    return resolve_api_base(str(configured) if configured else None)


def resolve_receive_id(target: str) -> tuple[str, str]:
    """Infer ``(receive_id_type, receive_id)`` from an outbound target string.

    Supports explicit ``<type>:<id>`` prefixes as well as standard Feishu ID
    prefixes (``oc_`` chat_id, ``ou_`` open_id, ``on_`` union_id, ``@`` email).
    """
    clean = str(target or "").strip()
    if ":" in clean:
        prefix, _, rest = clean.partition(":")
        if prefix in _RECEIVE_ID_PREFIXES and rest.strip():
            return prefix, rest.strip()
    if clean.startswith("oc_"):
        return "chat_id", clean
    if clean.startswith("ou_"):
        return "open_id", clean
    if clean.startswith("on_"):
        return "union_id", clean
    if "@" in clean:
        return "email", clean
    return "chat_id", clean


def build_interactive_card(markdown_text: str) -> dict[str, Any]:
    """Build an editable Feishu interactive card carrying Markdown content.

    ``update_multi: True`` allows in-place PATCH updates for both DM and group
    cards (used for live draft streaming and placeholder finalization).
    """
    return {
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "elements": [
            {
                "tag": "markdown",
                "content": markdown_text,
            }
        ],
    }


def remember_sent_message(account_id: str, message_id: str) -> None:
    """Record a message ID sent by this bot so group replies to it count as mentions."""
    mid = str(message_id or "").strip()
    if not mid:
        return
    now = time.monotonic()
    key = (account_id, mid)
    with _SENT_LOCK:
        _SENT_MESSAGE_IDS[key] = now
        _SENT_MESSAGE_IDS.move_to_end(key)
        while len(_SENT_MESSAGE_IDS) > _SENT_IDS_MAX:
            _SENT_MESSAGE_IDS.popitem(last=False)


def _was_sent_by_bot(account_id: str, message_id: str) -> bool:
    mid = str(message_id or "").strip()
    if not mid:
        return False
    with _SENT_LOCK:
        return (account_id, mid) in _SENT_MESSAGE_IDS


# ---------------------------------------------------------------------------
# Thread-safe tenant_access_token manager
# ---------------------------------------------------------------------------

def _parse_retry_after(headers: Any, body: Mapping[str, Any] | None = None) -> float:
    raw = None
    if headers is not None:
        with contextlib.suppress(Exception):
            raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None and isinstance(body, Mapping):
        raw = body.get("retry_after")
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, val) if math.isfinite(val) else 0.0


class FeishuTokenManager:
    """Thread-safe ``tenant_access_token`` cache with proactive refresh ahead of expiry."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        api_base: str = FEISHU_API_BASE,
        refresh_lead_s: float = TOKEN_REFRESH_LEAD_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app_id = str(app_id).strip()
        self.app_secret = str(app_secret).strip()
        self.api_base = resolve_api_base(api_base)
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
            token, expire = self._fetch_token()
            fetched_at = self._clock()
            ttl = max(1.0, float(expire))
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

        url = f"{self.api_base}/open-apis/auth/v3/tenant_access_token/internal"
        with safe_client("channel.feishu.api") as client:
            resp = client.post(
                url,
                headers={"Content-Type": "application/json; charset=utf-8"},
                json={"app_id": self.app_id, "app_secret": self.app_secret},
                timeout=10,
            )
        data: dict[str, Any] = {}
        with contextlib.suppress(ValueError):
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed
        if resp.status_code in (401, 403):
            raise FeishuAuthError(f"Feishu token request rejected (HTTP {resp.status_code})")
        if resp.status_code == 429:
            raise FeishuAPIError(
                "Feishu token request rate limited",
                status_code=429,
                retryable=True,
                retry_after=_parse_retry_after(getattr(resp, "headers", None), data),
            )
        if not resp.is_success:
            raise FeishuAPIError(
                f"Feishu token request failed (HTTP {resp.status_code})",
                status_code=resp.status_code,
                retryable=resp.status_code >= 500,
            )
        code = parse_feishu_code(data, default=-1)
        if code != 0:
            if code in FEISHU_AUTH_ERROR_CODES:
                raise FeishuAuthError(f"Feishu auth failed (code={code})")
            if code in FEISHU_RATE_LIMIT_CODES:
                raise FeishuAPIError(
                    f"Feishu token rate limited (code={code})",
                    status_code=429,
                    code=code,
                    retryable=True,
                    retry_after=_parse_retry_after(getattr(resp, "headers", None), data),
                )
            raise FeishuAPIError(
                f"Feishu token API error (code={data.get('code', code)!r})",
                code=code,
            )
        token = str(data.get("tenant_access_token") or "").strip()
        if not token:
            raise FeishuAPIError("Feishu token response missing tenant_access_token")
        raw_expire = data.get("expire")
        if raw_expire is None or isinstance(raw_expire, bool):
            expire = 7200.0
        else:
            try:
                expire = float(raw_expire)
            except (TypeError, ValueError):
                expire = 7200.0
        if not math.isfinite(expire) or expire <= 0:
            expire = 7200.0
        return token, expire


def _token_manager_for_creds(
    creds: Mapping[str, Any],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> FeishuTokenManager:
    app_id = str(creds.get("app_id") or "").strip()
    app_secret = str(creds.get("app_secret") or "").strip()
    if not app_id or not app_secret:
        raise FeishuAuthError("Feishu account missing app_id or app_secret")
    api_base = api_base_from_creds(creds)
    key = (api_base, app_id, app_secret)
    with _TOKEN_CACHE_LOCK:
        mgr = _TOKEN_MANAGERS.get(key)
        if mgr is None:
            mgr = FeishuTokenManager(app_id, app_secret, api_base=api_base, clock=clock)
            _TOKEN_MANAGERS[key] = mgr
        return mgr


def get_tenant_access_token(
    account_id: str,
    *,
    creds: Mapping[str, Any] | None = None,
    force_refresh: bool = False,
) -> tuple[str, str]:
    """Return ``(api_base, tenant_access_token)`` for ``account_id``."""
    if creds is None:
        from openprogram.interfaces.channels import accounts as _accounts
        creds = _accounts.load_credentials("feishu", account_id)
    mgr = _token_manager_for_creds(creds)
    return mgr.api_base, mgr.get_token(force_refresh=force_refresh)


def invalidate_tenant_access_token(
    account_id: str,
    *,
    creds: Mapping[str, Any] | None = None,
) -> None:
    if creds is None:
        from openprogram.interfaces.channels import accounts as _accounts
        creds = _accounts.load_credentials("feishu", account_id)
    app_id = str(creds.get("app_id") or "").strip()
    app_secret = str(creds.get("app_secret") or "").strip()
    if not app_id or not app_secret:
        return
    try:
        api_base = api_base_from_creds(creds)
    except ValueError:
        return
    with _TOKEN_CACHE_LOCK:
        mgr = _TOKEN_MANAGERS.get((api_base, app_id, app_secret))
    if mgr is not None:
        mgr.invalidate()


def clear_token_cache() -> None:
    """Reset cached tokens and dedup state (intended for tests)."""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_MANAGERS.clear()
    with _EVENT_DEDUP_LOCK:
        _SEEN_EVENTS.clear()
    with _SENT_LOCK:
        _SENT_MESSAGE_IDS.clear()


# ---------------------------------------------------------------------------
# Webhook verification & AES-256-CBC decryption
# ---------------------------------------------------------------------------

def verify_feishu_signature(
    headers: Mapping[str, str],
    raw_body: bytes,
    encrypt_key: str,
    *,
    now: float | None = None,
    replay_window_s: float = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> tuple[bool, str | None]:
    """Verify Feishu / Lark ``X-Lark-Signature`` with replay-window protection.

    Algorithm (Feishu / Lark Event Subscription 2.0):
        ``sha256((timestamp + nonce + encrypt_key).encode("utf-8") + raw_body).hexdigest()``
    compared in constant time via :func:`hmac.compare_digest`.
    """
    if not encrypt_key:
        return False, "missing_encrypt_key"
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    timestamp = lowered.get("x-lark-request-timestamp") or ""
    nonce = lowered.get("x-lark-request-nonce") or ""
    signature = lowered.get("x-lark-signature") or ""
    if not timestamp or not nonce or not signature:
        return False, "missing_lark_signature_headers"
    if not _TS_DIGITS.fullmatch(timestamp):
        return False, "invalid_lark_timestamp"
    ts_val = int(timestamp)
    # Support standard Unix seconds (and guard ms if ever supplied).
    ts_seconds = ts_val / 1000.0 if ts_val > 10**12 else float(ts_val)
    cur = time.time() if now is None else float(now)
    if abs(cur - ts_seconds) > replay_window_s:
        return False, "timestamp_outside_replay_window"
    prefix = f"{timestamp}{nonce}{encrypt_key}".encode("utf-8")
    expected = hashlib.sha256(prefix + raw_body).hexdigest()
    if hmac.compare_digest(signature.lower().encode("utf-8"), expected.encode("utf-8")):
        return True, None
    return False, "invalid_lark_signature"


def decrypt_event_payload(encrypt_b64: str, encrypt_key: str) -> dict[str, Any]:
    """Decrypt a Feishu / Lark AES-256-CBC encrypted webhook payload.

    Key derivation: ``SHA-256(encrypt_key)`` (32 bytes).
    Ciphertext layout: ``base64(iv[16] || AES_CBC_PKCS7(utf8_json))``.
    """
    if not encrypt_key or not isinstance(encrypt_b64, str) or not encrypt_b64.strip():
        raise FeishuWebhookError("invalid_encrypted_payload", status_code=400)
    try:
        raw = base64.b64decode(encrypt_b64.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise FeishuWebhookError("invalid_encrypted_payload", status_code=400) from exc
    if len(raw) < 32 or (len(raw) - 16) % 16 != 0:
        raise FeishuWebhookError("invalid_encrypted_payload", status_code=400)
    iv = raw[:16]
    ciphertext = raw[16:]
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()

    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plaintext = unpadder.update(padded) + unpadder.finalize()
        parsed = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - never leak decryption oracle details
        raise FeishuWebhookError("decryption_failed", status_code=401) from exc
    if not isinstance(parsed, dict):
        raise FeishuWebhookError("invalid_encrypted_payload", status_code=400)
    return parsed


def _first_event(account_id: str, event_id: str, *, now: float | None = None) -> bool:
    """Return True if ``event_id`` has not been seen recently for ``account_id``."""
    clean = str(event_id or "").strip()
    if not clean:
        return True
    cur = time.monotonic() if now is None else float(now)
    key = (account_id, clean)
    with _EVENT_DEDUP_LOCK:
        # Prune expired entries from the oldest end first.
        while _SEEN_EVENTS:
            oldest_key, oldest_ts = next(iter(_SEEN_EVENTS.items()))
            if len(_SEEN_EVENTS) > _EVENT_DEDUP_MAX or (cur - oldest_ts > _EVENT_DEDUP_TTL):
                _SEEN_EVENTS.popitem(last=False)
            else:
                break
        if key in _SEEN_EVENTS:
            return False
        _SEEN_EVENTS[key] = cur
        _SEEN_EVENTS.move_to_end(key)
        while len(_SEEN_EVENTS) > _EVENT_DEDUP_MAX:
            _SEEN_EVENTS.popitem(last=False)
        return True


# ---------------------------------------------------------------------------
# Content & mention parsing helpers
# ---------------------------------------------------------------------------

def _extract_post_text(content_obj: Mapping[str, Any]) -> str:
    """Flatten a Feishu rich-text ``post`` message JSON object into plain text."""
    block: Mapping[str, Any] = content_obj
    if "content" not in block:
        # Multi-locale envelope: {"zh_cn": {"title": ..., "content": [...]}, ...}
        for locale in ("zh_cn", "en_us", "ja_jp"):
            candidate = block.get(locale)
            if isinstance(candidate, Mapping):
                block = candidate
                break
        else:
            for candidate in block.values():
                if isinstance(candidate, Mapping) and "content" in candidate:
                    block = candidate
                    break
    lines: list[str] = []
    title = str(block.get("title") or "").strip()
    if title:
        lines.append(title)
    paragraphs = block.get("content")
    if isinstance(paragraphs, list):
        for para in paragraphs:
            if not isinstance(para, list):
                continue
            parts: list[str] = []
            for elem in para:
                if not isinstance(elem, Mapping):
                    continue
                tag = str(elem.get("tag") or "").lower()
                if tag == "text":
                    parts.append(str(elem.get("text") or ""))
                elif tag == "a":
                    label = str(elem.get("text") or "").strip()
                    href = str(elem.get("href") or "").strip()
                    parts.append(f"[{label}]({href})" if label and href else (label or href))
                elif tag == "at":
                    user_name = str(elem.get("user_name") or elem.get("user_id") or "").strip()
                    if user_name:
                        parts.append(f"@{user_name}")
                elif tag == "code_block":
                    lang = str(elem.get("language") or "").strip()
                    code = str(elem.get("text") or "")
                    parts.append(f"\n```{lang}\n{code}\n```\n")
            line = "".join(parts).strip()
            if line:
                lines.append(line)
    return "\n".join(lines).strip()


def _extract_message_text(message_type: str, raw_content: Any) -> str:
    """Extract readable text from Feishu's JSON-encoded ``message.content``."""
    mtype = str(message_type or "text").strip().lower()
    if isinstance(raw_content, Mapping):
        obj: dict[str, Any] = dict(raw_content)
    elif isinstance(raw_content, str):
        text_raw = raw_content.strip()
        if not text_raw:
            return ""
        try:
            parsed = json.loads(text_raw)
        except ValueError:
            return text_raw if mtype == "text" else ""
        if not isinstance(parsed, dict):
            return ""
        obj = parsed
    else:
        return ""

    if mtype == "text":
        return str(obj.get("text") or "").strip()
    if mtype == "post":
        return _extract_post_text(obj)
    if mtype == "interactive":
        parts: list[str] = []
        title = str(obj.get("title") or "").strip()
        if title:
            parts.append(title)
        for elem in obj.get("elements") or ():
            if isinstance(elem, list):
                for sub in elem:
                    if isinstance(sub, Mapping) and sub.get("text"):
                        parts.append(str(sub.get("text")))
            elif isinstance(elem, Mapping):
                if elem.get("content"):
                    parts.append(str(elem.get("content")))
                elif isinstance(elem.get("text"), Mapping) and elem["text"].get("content"):
                    parts.append(str(elem["text"]["content"]))
        return "\n".join(p.strip() for p in parts if p and p.strip()).strip()
    return ""


def _parse_mentions(
    text: str,
    mentions: Any,
    *,
    bot_open_id: str = "",
    bot_name: str = "",
) -> tuple[str, bool]:
    """Detect whether the bot was @-mentioned and strip the bot's mention token."""
    if not isinstance(mentions, list) or not mentions:
        return text.strip(), False
    mentioned = False
    cleaned = text
    for item in mentions:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("key") or "").strip()
        if key == "@_all":
            continue
        id_obj = item.get("id")
        open_id = ""
        if isinstance(id_obj, Mapping):
            open_id = str(id_obj.get("open_id") or "").strip()
        elif isinstance(id_obj, str):
            open_id = id_obj.strip()
        name = str(item.get("name") or "").strip()
        is_bot = False
        if bot_open_id:
            is_bot = bool(open_id and open_id == bot_open_id)
        elif bot_name:
            is_bot = bool(name and name.lower() == bot_name.lower())
        if is_bot:
            mentioned = True
            if key:
                cleaned = cleaned.replace(key, "")
        elif key and name:
            # Replace other users' @_user_N placeholders with readable @Name.
            cleaned = cleaned.replace(key, f"@{name}")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned, mentioned


# ---------------------------------------------------------------------------
# Active adapter registry for server webhook routing
# ---------------------------------------------------------------------------

def get_active_adapter(account_id: str) -> "FeishuChannel | None":
    with _ACTIVE_LOCK:
        return _ACTIVE_ADAPTERS.get(account_id)


def _verify_and_decode_webhook(
    headers: Mapping[str, str],
    body: bytes | str,
    *,
    encrypt_key: str,
    verification_token: str,
    now: float | None = None,
    replay_window_s: float = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None]:
    """Verify, decrypt, and authenticate a Feishu / Lark webhook POST.

    Returns ``(status, immediate_response, verified_payload)``. When
    ``immediate_response`` is not ``None`` (auth/parse error or authenticated
    ``url_verification`` challenge), the caller returns ``(status, immediate_response)``
    without touching adapter state or spawning workers.
    """
    raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    if len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
        return 413, {"error": "payload_too_large"}, None
    if not encrypt_key and not verification_token:
        return 401, {"error": "webhook_verification_not_configured"}, None

    try:
        outer = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 400, {"error": "invalid_json"}, None
    if not isinstance(outer, dict):
        return 400, {"error": "invalid_json"}, None

    if encrypt_key:
        ok, reason = verify_feishu_signature(
            headers,
            raw_body,
            encrypt_key,
            now=now,
            replay_window_s=replay_window_s,
        )
        if not ok:
            return 401, {"error": reason or "invalid_lark_signature"}, None

    if "encrypt" in outer:
        if not encrypt_key:
            return 401, {"error": "encrypt_key_required"}, None
        try:
            payload = decrypt_event_payload(str(outer.get("encrypt") or ""), encrypt_key)
        except FeishuWebhookError as exc:
            return exc.status_code, {"error": exc.reason}, None
    else:
        payload = outer

    if verification_token:
        header = payload.get("header")
        token = ""
        if isinstance(header, Mapping):
            token = str(header.get("token") or "")
        if not token:
            token = str(payload.get("token") or "")
        if not token or not hmac.compare_digest(
            token.encode("utf-8"), verification_token.encode("utf-8")
        ):
            return 401, {"error": "invalid_verification_token"}, None

    # URL verification challenge (only echoed after verification succeeds).
    if payload.get("type") == "url_verification":
        return 200, {"challenge": str(payload.get("challenge") or "")}, None

    return 200, None, payload


def dispatch_webhook(
    account_id: str,
    headers: Mapping[str, str],
    body: bytes | str,
    *,
    now: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """Deliver an HTTP webhook request to the active Feishu adapter.

    Never instantiates ad-hoc adapters or thread pools per request. When no
    active adapter is running, validates configuration and handles stateless
    authenticated ``url_verification`` challenges cleanly, returning ``503``
    for non-challenge events so Feishu retries once the adapter is active.
    """
    adapter = get_active_adapter(account_id)
    if adapter is not None:
        return adapter.handle_webhook(headers, body, now=now)

    from openprogram.interfaces.channels import accounts as _accounts

    try:
        creds = _accounts.load_credentials("feishu", account_id)
        app_id = str(creds.get("app_id") or "").strip()
        app_secret = str(creds.get("app_secret") or "").strip()
        if not app_id or not app_secret:
            return 503, {"error": "channel_account_misconfigured"}
        api_base_from_creds(creds)
        _parse_webhook_port(creds.get("webhook_port"))
    except (ValueError, RuntimeError):
        _log.warning("[feishu:%s] webhook rejected due to invalid account configuration", account_id)
        return 503, {"error": "channel_account_misconfigured"}

    encrypt_key = str(creds.get("encrypt_key") or "").strip()
    verification_token = str(creds.get("verification_token") or "").strip()
    status, immediate, _payload = _verify_and_decode_webhook(
        headers,
        body,
        encrypt_key=encrypt_key,
        verification_token=verification_token,
        now=now,
    )
    if immediate is not None:
        return status, immediate
    return 503, {"error": "channel_adapter_not_running"}


# ---------------------------------------------------------------------------
# Channel implementation
# ---------------------------------------------------------------------------

class FeishuChannel(Channel):
    """Feishu / Lark Event Subscription channel adapter."""

    platform_id = "feishu"
    progress_stream = True

    def __init__(
        self,
        account_id: str = "default",
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(account_id=account_id)
        from openprogram.interfaces.channels import accounts as _accounts

        creds = _accounts.load_credentials("feishu", account_id)
        app_id = str(creds.get("app_id") or "").strip()
        app_secret = str(creds.get("app_secret") or "").strip()
        if not app_id or not app_secret:
            login = f"openprogram channels accounts login feishu --id {account_id}"
            raise RuntimeError(Both(
                f"Feishu account {account_id!r} needs app_id and app_secret. Run `{login}`.",
                f"飞书账号 {account_id!r} 需要 app_id 和 app_secret。请运行 `{login}`。",
            ))
        self.app_id = app_id
        self.app_secret = app_secret
        self.api_base = api_base_from_creds(creds)
        self.verification_token = str(creds.get("verification_token") or "").strip()
        self.encrypt_key = str(creds.get("encrypt_key") or "").strip()
        self.bot_open_id = str(creds.get("bot_open_id") or "").strip()
        self.bot_name = str(creds.get("bot_name") or "").strip()
        self.reply_in_thread = bool(creds.get("reply_in_thread", True))
        self.webhook_host = str(creds.get("webhook_host") or "127.0.0.1").strip() or "127.0.0.1"
        self.webhook_port = _parse_webhook_port(creds.get("webhook_port"))
        self._token_manager = _token_manager_for_creds(creds, clock=clock)

    def get_tenant_access_token(self, *, force_refresh: bool = False) -> str:
        return self._token_manager.get_token(force_refresh=force_refresh)

    def _learn_bot_identity(self) -> bool:
        """Fetch bot open_id and display name via ``GET /open-apis/bot/v3/info``."""
        from openprogram.host.security.safe_http import safe_client

        token = self.get_tenant_access_token()
        url = f"{self.api_base}/open-apis/bot/v3/info"
        with safe_client("channel.feishu.api") as client:
            resp = client.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
        if not resp.is_success:
            return False
        try:
            data = resp.json()
        except ValueError:
            return False
        if not isinstance(data, dict) or parse_feishu_code(data, default=-1) != 0:
            return False
        bot = data.get("bot")
        if not isinstance(bot, dict):
            return False
        if not self.bot_open_id and bot.get("open_id"):
            self.bot_open_id = str(bot["open_id"]).strip()
        if not self.bot_name and bot.get("app_name"):
            self.bot_name = str(bot["app_name"]).strip()
        return bool(self.bot_open_id or self.bot_name)

    def handle_webhook(
        self,
        headers: Mapping[str, str],
        body: bytes | str,
        *,
        now: float | None = None,
        replay_window_s: float = DEFAULT_REPLAY_WINDOW_SECONDS,
    ) -> tuple[int, dict[str, Any]]:
        """Verify, decrypt, deduplicate, and ingest a Feishu / Lark webhook POST."""
        status, immediate, payload = _verify_and_decode_webhook(
            headers,
            body,
            encrypt_key=self.encrypt_key,
            verification_token=self.verification_token,
            now=now,
            replay_window_s=replay_window_s,
        )
        if immediate is not None or payload is None:
            return status, immediate or {"error": "invalid_payload"}

        header = payload.get("header") if isinstance(payload.get("header"), Mapping) else {}
        event_id = str(header.get("event_id") or payload.get("uuid") or "").strip()
        if event_id and not _first_event(self.account_id, event_id):
            return 200, {"ok": True, "duplicate": True, "event_id": event_id}

        ch_msg = self.parse_event(payload)
        if ch_msg is None:
            return 200, {"ok": True, "ignored": True, "event_id": event_id}

        self.handle_inbound(ch_msg)
        return 200, {
            "ok": True,
            "event_id": event_id,
            "message_id": ch_msg.message_id,
        }

    def parse_event(self, payload: Mapping[str, Any]):
        """Parse a verified Feishu event payload into a :class:`ChannelMessage`, or ``None``."""
        from openprogram.interfaces.channels.inbound._message import ChannelMessage

        header = payload.get("header") if isinstance(payload.get("header"), Mapping) else {}
        event = payload.get("event") if isinstance(payload.get("event"), Mapping) else {}
        event_type = str(header.get("event_type") or event.get("type") or "").strip()
        if event_type != "im.message.receive_v1":
            return None

        sender = event.get("sender") if isinstance(event.get("sender"), Mapping) else {}
        sender_type = str(sender.get("sender_type") or "").strip().lower()
        sender_id_obj = sender.get("sender_id") if isinstance(sender.get("sender_id"), Mapping) else {}
        user_id = str(
            sender_id_obj.get("open_id")
            or sender_id_obj.get("user_id")
            or sender_id_obj.get("union_id")
            or ""
        ).strip()
        from_bot = sender_type in ("app", "bot")
        if self.bot_open_id and user_id == self.bot_open_id:
            return None

        message = event.get("message") if isinstance(event.get("message"), Mapping) else {}
        chat_id = str(message.get("chat_id") or "").strip()
        message_id = str(message.get("message_id") or "").strip()
        if not chat_id or not is_valid_message_id(message_id):
            return None

        raw_text = _extract_message_text(
            str(message.get("message_type") or "text"),
            message.get("content"),
        )
        if not raw_text:
            return None

        # Fail closed: only explicit "p2p" counts as DM; missing/other types require group access.
        chat_type_raw = str(message.get("chat_type") or "").strip().lower()
        is_group = chat_type_raw != "p2p"
        chat_type = "group" if is_group else "direct"

        text, mentioned = _parse_mentions(
            raw_text,
            message.get("mentions"),
            bot_open_id=self.bot_open_id,
            bot_name=self.bot_name,
        )
        if not text:
            return None
        raw_root_id = str(message.get("root_id") or "").strip()
        raw_parent_id = str(message.get("parent_id") or "").strip()
        root_id = raw_root_id if is_valid_message_id(raw_root_id) else ""
        parent_id = raw_parent_id if is_valid_message_id(raw_parent_id) else ""
        reply_to_id = parent_id or root_id
        if parent_id and _was_sent_by_bot(self.account_id, parent_id):
            mentioned = True
        if not is_group:
            mentioned = True

        # Reply-in-thread context: preserve existing thread root/parent message ID,
        # or anchor a new thread on the inbound group message when enabled.
        thread_id = root_id or parent_id or (
            message_id if (is_group and self.reply_in_thread and message_id) else ""
        )

        create_time_raw = message.get("create_time") or header.get("create_time") or 0
        try:
            create_time = float(create_time_raw)
        except (TypeError, ValueError):
            create_time = 0.0
        ts = create_time / 1000.0 if create_time > 1e12 else create_time

        return ChannelMessage(
            text=text,
            chat_id=chat_id,
            user_id=user_id,
            user_display=user_id or chat_id,
            message_id=message_id,
            chat_type=chat_type,
            ts=ts,
            reply_to_id=reply_to_id,
            thread_id=thread_id,
            mentioned=mentioned,
            from_bot=from_bot,
        )

    def run(self, stop: threading.Event) -> None:
        """Verify credentials, register active webhook receiver, and wait until ``stop``."""
        tag = f"feishu:{self.account_id}"
        try:
            self.get_tenant_access_token()
        except FeishuAuthError as exc:
            _log.error("[%s] Feishu credentials rejected (%s) — operator action needed.", tag, exc)
            return

        with contextlib.suppress(Exception):
            self._learn_bot_identity()

        with _ACTIVE_LOCK:
            _ACTIVE_ADAPTERS[self.account_id] = self

        server = None
        server_thread = None
        try:
            if self.webhook_port > 0:
                server, server_thread = self._start_local_webhook_server()
                _log.info(
                    "[%s] listening for Feishu webhooks on %s:%s",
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
                _log.debug("[feishu:%s] " + format, adapter.account_id, *args)

        server = ThreadingHTTPServer((self.webhook_host, self.webhook_port), _Handler)
        server.daemon_threads = True
        thread = threading.Thread(
            target=server.serve_forever,
            daemon=True,
            name=f"feishu-webhook-{self.account_id}",
        )
        thread.start()
        return server, thread


__all__ = [
    "ALLOWED_FEISHU_ORIGINS",
    "DEFAULT_REPLAY_WINDOW_SECONDS",
    "FEISHU_API_BASE",
    "FEISHU_AUTH_ERROR_CODES",
    "FEISHU_BAD_TARGET_CODES",
    "FEISHU_RATE_LIMIT_CODES",
    "FEISHU_TOKEN_RETRY_CODES",
    "FeishuAPIError",
    "FeishuAuthError",
    "FeishuChannel",
    "FeishuError",
    "FeishuTokenManager",
    "FeishuWebhookError",
    "LARK_API_BASE",
    "LOCAL_WEBHOOK_SOCKET_TIMEOUT_SECONDS",
    "MAX_WEBHOOK_BODY_BYTES",
    "TOKEN_REFRESH_LEAD_SECONDS",
    "api_base_from_creds",
    "build_interactive_card",
    "clear_token_cache",
    "decrypt_event_payload",
    "dispatch_webhook",
    "get_active_adapter",
    "get_tenant_access_token",
    "invalidate_tenant_access_token",
    "is_valid_message_id",
    "parse_feishu_code",
    "remember_sent_message",
    "resolve_api_base",
    "resolve_receive_id",
    "verify_feishu_signature",
]
