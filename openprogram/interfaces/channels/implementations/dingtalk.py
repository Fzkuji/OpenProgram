"""DingTalk bot channel: messages over Stream mode, replies over sessionWebhook and the OpenAPI.

The app is an enterprise internal app with a robot in Stream mode. This
machine asks for an address (``/v1.0/gateway/connections/open``) and dials it,
so no public address is needed (:mod:`._long_connection`). Replies go to the
validated ``sessionWebhook`` of the chat (``https://oapi.dingtalk.com``) while
it is valid and to DingTalk OpenAPI v1.0 (``https://api.dingtalk.com``) after.

Credentials stored under
``<state>/channels/dingtalk/accounts/<account_id>/credentials.json``:

    app_key (or client_id)         — Enterprise Internal App AppKey / ClientId
    app_secret (or client_secret)  — Enterprise Internal App AppSecret / ClientSecret
    robot_code                     — optional: defaults to app_key
    bot_name                       — optional: bot display name to strip from @mentions

All outbound HTTP calls use the managed ``channel.dingtalk.api`` safe_http client.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextlib
import json
import logging
import math
import re
import threading
import time
from typing import Any
from urllib.parse import quote_plus, unquote, urlsplit

from openprogram.host._platform.language import Both
from openprogram.host.security.url_policy import URLPolicyError, normalize_origin
from openprogram.interfaces.channels.base import Channel
from openprogram.interfaces.channels.implementations import _long_connection

_log = logging.getLogger(__name__)

DINGTALK_API_BASE = "https://api.dingtalk.com"
DINGTALK_OAPI_BASE = "https://oapi.dingtalk.com"
ALLOWED_DINGTALK_ORIGINS = frozenset({DINGTALK_API_BASE, DINGTALK_OAPI_BASE})

#: Refresh OAuth2 access_token this many seconds before platform expiry.
TOKEN_REFRESH_LEAD_SECONDS = 300.0
#: What the robot's messages arrive under.
MESSAGES_TOPIC = "/v1.0/im/bot/messages/get"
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
    "invalidClientIdOrSecret",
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

_SESSION_PARAM_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,512}$", re.ASCII)
_FORBIDDEN_WEBHOOK_QUERY_KEYS = frozenset({
    "access_token",
    "appkey",
    "appsecret",
    "sign",
    "timestamp",
})

_SESSION_CACHE_MAX = 4096
_SESSION_CACHE_TTL = 24 * 3600.0

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_MANAGERS: dict[tuple[str, str], "DingTalkTokenManager"] = {}

_SESSION_LOCK = threading.Lock()
_SESSION_CONTEXTS: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()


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
    """Reset cached tokens and sessionWebhook state (intended for tests)."""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_MANAGERS.clear()
    with _SESSION_LOCK:
        _SESSION_CONTEXTS.clear()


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
        self._token_manager = _token_manager_for_creds(creds, clock=clock)
        self._handled = _long_connection.Handled()

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        return self._token_manager.get_token(force_refresh=force_refresh)

    def receive(self, raw: str | bytes) -> str | None:
        """Take one message of the stream; the answer, once a chat message is saved."""
        frame = _long_connection.json_object(raw)
        headers = frame.get("headers") if isinstance(frame.get("headers"), Mapping) else {}
        kind, topic = frame.get("type"), headers.get("topic")

        def answer(data: Any, code: int = 200) -> str:
            return json.dumps({
                "code": code, "message": "OK" if code == 200 else "failed",
                "headers": {"messageId": headers.get("messageId"), "contentType": "application/json"},
                "data": data if isinstance(data, str) else json.dumps(data, ensure_ascii=False),
            }, ensure_ascii=False)

        if kind == "SYSTEM":
            if topic == "disconnect":
                raise _long_connection.PlatformEnded(answer(frame.get("data") or {}))
            return answer(frame.get("data") or {})
        if kind != "CALLBACK" or topic != MESSAGES_TOPIC:
            return None
        try:
            payload = _long_connection.json_object(frame.get("data"))
            message_id = str(payload.get("msgId") or "")
            if message_id not in self._handled:
                message = self.parse_callback(payload)
                if message is not None:
                    self.handle_inbound(message)
                self._handled.add(message_id)
        except Exception:  # noqa: BLE001 - the platform is told, and sends the message again
            _log.exception("[dingtalk:%s] message not handled", self.account_id)
            return answer({"response": None}, 500)
        return answer({"response": None})

    def _address(self) -> str:
        """Ask the platform where to connect."""
        from openprogram.host.security.safe_http import safe_client

        with safe_client("channel.dingtalk.api") as client:
            resp = client.post(
                f"{DINGTALK_API_BASE}/v1.0/gateway/connections/open",
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                json={"clientId": self.app_key, "clientSecret": self.app_secret, "ua": "openprogram",
                      "subscriptions": [{"type": "CALLBACK", "topic": MESSAGES_TOPIC}]},
                timeout=15)
        data = _long_connection.read_answer(resp)
        endpoint, ticket = str(data.get("endpoint") or ""), str(data.get("ticket") or "")
        if not resp.is_success or not endpoint or not ticket:
            code = str(data.get("code") or "")
            if resp.status_code == 401 or code in DINGTALK_AUTH_ERROR_CODES:
                raise DingTalkAuthError(f"DingTalk stream refused (HTTP {resp.status_code} {code})")
            raise DingTalkAPIError(f"DingTalk gave no stream (HTTP {resp.status_code} {code})",
                                   status_code=resp.status_code, code=code)
        return f"{endpoint}?ticket={quote_plus(ticket)}"

    def parse_callback(
        self,
        payload: Mapping[str, Any],
        *,
        now: float | None = None,
    ):
        """Parse a DingTalk callback payload into :class:`ChannelMessage`, or ``None``."""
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
        """Receive messages on the stream until ``stop``."""
        try:
            self.get_access_token()
            _long_connection.run(self, stop, self._address, self.receive)
        except DingTalkAuthError as exc:
            _log.error("[dingtalk:%s] credentials rejected (%s) — run `openprogram channels "
                       "accounts login dingtalk --id %s`.", self.account_id, exc, self.account_id)


__all__ = [
    "ALLOWED_DINGTALK_ORIGINS",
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
    "SESSION_WEBHOOK_EXPIRY_MARGIN_SECONDS",
    "TOKEN_REFRESH_LEAD_SECONDS",
    "clear_state",
    "credentials_pair",
    "get_access_token",
    "get_chat_context",
    "get_session_webhook",
    "invalidate_access_token",
    "invalidate_session_webhook",
    "markdown_title",
    "remember_session_context",
    "validate_session_webhook",
]
