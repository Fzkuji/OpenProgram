"""Feishu / Lark bot channel: messages over the long connection, replies over the OpenAPI.

The app is an internal app with the bot ability. Its event subscription uses
the long connection: this machine asks for an address (``/callback/ws/endpoint``)
and dials it, so no public address is needed (:mod:`._long_connection`,
:mod:`._feishu_frames`).

Credentials stored under
``<state>/channels/feishu/accounts/<account_id>/credentials.json``:

    app_id             — Feishu / Lark application ID (cli_...)
    app_secret         — Feishu / Lark application secret
    domain / api_base  — optional: "feishu", "lark", or an exact base URL. An app
                         that one refuses is looked up at the other, and the
                         platform it belongs to is saved as ``domain``
    bot_open_id        — optional: bot's own open_id (also fetched via /open-apis/bot/v3/info)
    reply_in_thread    — optional bool (default True): reply in-thread for group messages

All outbound HTTP calls use the managed ``channel.feishu.api`` safe_http client.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import replace
import json
import logging
import math
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from openprogram.host._platform.language import Both
from openprogram.host.security.url_policy import URLPolicyError, normalize_origin
from openprogram.interfaces.channels.base import Channel
from openprogram.interfaces.channels.implementations import _long_connection
from openprogram.interfaces.channels.implementations._feishu_frames import CONTROL, DATA, Frame

_log = logging.getLogger(__name__)

FEISHU_API_BASE = "https://open.feishu.cn"
LARK_API_BASE = "https://open.larksuite.com"
ALLOWED_FEISHU_ORIGINS = frozenset({FEISHU_API_BASE, LARK_API_BASE})

#: Refresh tenant_access_token this many seconds before platform expiry.
TOKEN_REFRESH_LEAD_SECONDS = 300.0
#: Seconds between the long connection's own keep-alive messages, until the platform names another.
PING_SECONDS = 120.0
#: What the address request answers when the app's credentials are the reason.
CONNECTION_AUTH_CODES = frozenset({403, 514, 1000040344, 1000040346})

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

_SENT_IDS_MAX = 512
_UNFINISHED_EVENTS_MAX = 32

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_MANAGERS: dict[tuple[str, str, str], "FeishuTokenManager"] = {}

_SENT_LOCK = threading.Lock()
_SENT_MESSAGE_IDS: OrderedDict[tuple[str, str], float] = OrderedDict()

_RECEIVE_ID_PREFIXES = ("chat_id", "open_id", "union_id", "user_id", "email")
_FEISHU_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)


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
    """Reset cached tokens and sent message ids (intended for tests)."""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_MANAGERS.clear()
    with _SENT_LOCK:
        _SENT_MESSAGE_IDS.clear()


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
# Channel implementation
# ---------------------------------------------------------------------------

class FeishuChannel(Channel):
    """Feishu / Lark adapter; events arrive on the long connection."""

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
        self.bot_open_id = str(creds.get("bot_open_id") or "").strip()
        self.bot_name = str(creds.get("bot_name") or "").strip()
        self.reply_in_thread = bool(creds.get("reply_in_thread", True))
        self._clock = clock
        self._token_manager = _token_manager_for_creds(creds, clock=clock)
        self._service_id = 0
        self._ping_seconds = PING_SECONDS
        #: Parts of events the platform sent in pieces, by message id.
        self._parts: OrderedDict[str, dict[int, bytes]] = OrderedDict()
        self._handled = _long_connection.Handled()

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

    def receive(self, raw: str | bytes) -> bytes | None:
        """Take one message of the long connection; the answer, once an event is saved."""
        if isinstance(raw, str):
            return None
        try:
            frame = Frame.decode(raw)
        except ValueError:
            _log.warning("[feishu:%s] unreadable message skipped", self.account_id)
            return None
        if frame.method == CONTROL:
            if frame.header("type") == "pong":
                self._configure(_long_connection.json_object(frame.payload))
            return None
        if frame.method != DATA or frame.header("type") != "event":
            return None
        payload = self._whole(frame)
        if payload is None:
            return None
        code = 200
        try:
            event = _long_connection.json_object(payload)
            event_id = str((event.get("header") or {}).get("event_id") or "")
            if event_id not in self._handled:
                if b'"mentions"' in payload and not self.bot_open_id:
                    # The platform names the bot only once the app's bot ability is
                    # released, which is after the account is first connected.
                    with contextlib.suppress(Exception):
                        self._learn_bot_identity()
                message = self.parse_event(event)
                if message is not None:
                    self.handle_inbound(message)
                self._handled.add(event_id)
        except Exception:  # noqa: BLE001 - the platform is told, and sends the event again
            _log.exception("[feishu:%s] event not handled", self.account_id)
            code = 500
        answer = json.dumps({"code": code, "headers": None, "data": None}).encode("utf-8")
        return replace(frame, payload=answer).encode()

    def _whole(self, frame: Frame) -> bytes | None:
        """The event's payload, or ``None`` until every piece of it is here."""
        count = int(frame.header("sum") or 1)
        if count <= 1:
            return frame.payload
        message_id = frame.header("message_id")
        parts = self._parts.setdefault(message_id, {})
        parts[int(frame.header("seq") or 0)] = frame.payload
        if len(parts) < count:
            while len(self._parts) > _UNFINISHED_EVENTS_MAX:
                self._parts.popitem(last=False)
            return None
        del self._parts[message_id]
        return b"".join(parts[index] for index in sorted(parts))

    def _configure(self, config: Mapping[str, Any]) -> None:
        with contextlib.suppress(TypeError, ValueError):
            self._ping_seconds = max(1.0, float(config["PingInterval"])) if config.get("PingInterval") else self._ping_seconds

    def _ping(self) -> tuple[bytes, float]:
        return Frame(service=self._service_id, method=CONTROL, headers=(("type", "ping"),)).encode(), self._ping_seconds

    def _address(self) -> str:
        """Ask the platform where to connect."""
        from openprogram.host.security.safe_http import safe_client

        with safe_client("channel.feishu.api") as client:
            resp = client.post(f"{self.api_base}/callback/ws/endpoint", headers={"locale": "zh"},
                               json={"AppID": self.app_id, "AppSecret": self.app_secret}, timeout=15)
        answer = _long_connection.read_answer(resp)
        code = parse_feishu_code(answer, default=resp.status_code)
        if code in CONNECTION_AUTH_CODES:
            raise FeishuAuthError(f"Feishu long connection refused (code={code})")
        data = answer.get("data")
        if code != 0 or not isinstance(data, Mapping):
            raise FeishuAPIError(f"Feishu gave no long connection (code={code}): {answer.get('msg') or ''}", code=code)
        url = str(data.get("URL") or "")
        if isinstance(data.get("ClientConfig"), Mapping):
            self._configure(data["ClientConfig"])
        with contextlib.suppress(ValueError):
            self._service_id = int(parse_qs(urlsplit(url).query).get("service_id", ["0"])[0])
        self._parts.clear()
        return url

    def parse_event(self, payload: Mapping[str, Any]):
        """Parse a Feishu event payload into a :class:`ChannelMessage`, or ``None``."""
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

    def _sign_in(self) -> None:
        """Check the credentials. The same two fields belong to either Feishu or
        Lark, so an app that one refuses is looked up at the other."""
        try:
            self.get_tenant_access_token()
            return
        except FeishuAuthError as refused:
            other = "feishu" if self.api_base == resolve_api_base("lark") else "lark"
            manager = _token_manager_for_creds(
                {"app_id": self.app_id, "app_secret": self.app_secret, "domain": other}, clock=self._clock)
            try:
                manager.get_token()
            except Exception:  # noqa: BLE001 - what this account's own platform said counts
                raise refused from None
        from openprogram.interfaces.channels import accounts as _accounts
        self.api_base, self._token_manager = manager.api_base, manager
        _accounts.update_credentials("feishu", self.account_id, {"domain": other})

    def run(self, stop: threading.Event) -> None:
        """Receive events on the long connection until ``stop``."""
        try:
            self._sign_in()
            with contextlib.suppress(Exception):
                self._learn_bot_identity()
            _long_connection.run(self, stop, self._address, self.receive, ping=self._ping)
        except FeishuAuthError as exc:
            _log.error("[feishu:%s] credentials rejected (%s) — run `openprogram channels "
                       "accounts login feishu --id %s`.", self.account_id, exc, self.account_id)


__all__ = [
    "ALLOWED_FEISHU_ORIGINS",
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
    "LARK_API_BASE",
    "TOKEN_REFRESH_LEAD_SECONDS",
    "api_base_from_creds",
    "build_interactive_card",
    "clear_token_cache",
    "get_tenant_access_token",
    "invalidate_tenant_access_token",
    "is_valid_message_id",
    "parse_feishu_code",
    "remember_sent_message",
    "resolve_api_base",
    "resolve_receive_id",
]
