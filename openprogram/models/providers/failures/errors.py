"""Structured LLM error types for retry / recovery decisions.

Replaces the previous "raise RuntimeError(formatted_string)" pattern
that made callers regex-parse messages to decide whether to retry,
reauth, surface to user, or fall back. Now ``runtime.exec()``
(and provider streams) emit :class:`LLMError` carrying structured
fields:

  * ``reason`` — categorical (transport / rate_limit / auth / etc)
  * ``retryable`` — boolean already decided
  * ``http_status`` — when applicable
  * ``retry_after_s`` — server-supplied hint, honored by the backoff
  * ``attempts``, ``elapsed_s``, ``had_image`` — observability for
    upstream circuit-breakers / metrics
  * ``cause`` — original exception preserved for traceback

Design follows opencode's ``LLMError`` reason classification
(references/opencode/packages/llm/src/route/executor.ts) and
OpenClaw's onRetry observability (references/openclaw/src/infra/
retry.ts). The two share the same insight: providers fail in a
small number of *kinds*, and every kind has a specific recovery
strategy — RuntimeError + message regex loses that information.
"""
from __future__ import annotations

import enum
import errno
import html
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, NamedTuple, Optional

from openprogram.host._platform.language import chinese_of
from openprogram.host.cancellation import Cancelled, check_cancelled
from openprogram.host.errors import OpenProgramError
from openprogram.models.providers.failures.limit_reset import (
    SHORT_WAIT_S, is_plan_limit, limit_name, reset_from_text,
)
from openprogram.models.providers.failures.overflow import is_overflow_text


class ExecInterrupt(BaseException):
    """Hard-stop signal that bypasses every ``except Exception`` retry layer.

    Both ``runtime.exec`` (and ``async_exec``) and
    ``stream_retry.retry_stream`` wrap their per-attempt body in
    ``except Exception`` so a transport hiccup becomes a retry. That is
    exactly what must NOT happen to a caller's hard stop — a sample-level
    watchdog, a turn cancel, a deadline kill. ``TimeoutError`` /
    ``RuntimeError`` subclass ``Exception`` and get swallowed; a
    ``BaseException`` does not.

    So a caller that needs to abort an in-flight ``exec()`` / stream
    *now* — regardless of how many retry layers are between it and the
    network — raises this (e.g. from a ``signal`` handler or an
    ``asyncio`` cancel shim). It propagates cleanly out of both nested
    loops because neither ``except Exception`` catches it, and the loops
    additionally re-raise it explicitly for self-documentation.

    Contract: only the OUTERMOST owner of a call (the dispatcher, the
    benchmark runner) should raise this; provider/transport code never
    does. Sits beside ``KeyboardInterrupt`` / ``SystemExit`` /
    ``asyncio.CancelledError`` in the "not an error, a control signal"
    category.
    """



class ExecCancelled(ExecInterrupt, Cancelled):
    """The hard stop for a cancelled call: an :class:`ExecInterrupt` and a
    :class:`~openprogram.host.cancellation.Cancelled`.

    The retry layers let it through as an ``ExecInterrupt``; the code that
    called the Agent (a script's ``except Cancelled``, an ``App`` command)
    sees the documented ``Cancelled``.
    """


def raise_if_cancelled() -> None:
    """Stop this call here if the code that started it was stopped.

    :func:`~openprogram.host.cancellation.check_cancelled`, raising what
    gets through the retry layers.
    """
    try:
        check_cancelled()
    except Cancelled:
        raise ExecCancelled("cancelled") from None


class StreamAborted(Exception):
    """User-initiated cancel observed mid-stream.

    Raised by a provider's stream-reading loop when the caller's cancel
    signal (``SimpleStreamOptions.signal``) is set. Providers catch it in
    their error path (by re-checking the signal) and finalize the turn
    with ``stop_reason="aborted"`` — the anthropic provider's cancel
    semantics — instead of retrying or reporting an error. Unwinding the
    raise out of the ``async with client.stream(...)`` block is what
    actually closes the connection.
    """


class ErrorReason(str, enum.Enum):
    """Categorical reason for an LLM call failure.

    Distinguishes errors so the caller (dispatcher / GUI agent /
    web UI) can route to the right recovery path:

      * ``TRANSPORT`` — retry (with backoff)
      * ``RATE_LIMIT`` — retry honoring Retry-After
      * ``PROVIDER_INTERNAL`` — retry (transient upstream)
      * ``AUTHENTICATION`` — surface reauth flow
      * ``AUTHORIZATION`` — surface scope / plan error
      * ``NETWORK_BLOCK`` — a network edge in front of the provider refused
        the address the request came from; the user changes their route
      * ``INVALID_REQUEST`` — surface to user, don't retry
      * ``CONTEXT_LENGTH`` — trim prompt and retry at upper layer
      * ``CONTENT_POLICY`` — surface or rewrite, don't blindly retry
      * ``TIMEOUT`` — caller-supplied ``timeout_s`` deadline hit;
        retry budget irrelevant, decision is "give up this call"
      * ``UNKNOWN`` — conservative: surface message, don't retry
    """
    TRANSPORT = "transport"
    RATE_LIMIT = "rate_limit"
    PROVIDER_INTERNAL = "provider"
    AUTHENTICATION = "auth"
    AUTHORIZATION = "authz"
    NETWORK_BLOCK = "blocked"
    INVALID_REQUEST = "invalid"
    CONTEXT_LENGTH = "context"
    CONTENT_POLICY = "policy"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


@dataclass
class LLMError(OpenProgramError):
    """Structured exception raised when an LLM call fails terminally.

    "Terminally" means: either ``runtime.exec()`` exhausted its retry
    budget, or the underlying error was classified non-retryable
    (auth, invalid request, context overflow). Provider streams use
    the same type when they give up so upper layers see a single
    error shape regardless of which provider failed.

    ``code`` is ``reason``'s value (``"rate_limit"``, ``"auth"``, ...).

    Use ``raise LLMError(...) from original_exc`` to preserve the
    original traceback for debugging.
    """
    message: str
    reason: ErrorReason = ErrorReason.UNKNOWN
    retryable: bool = False
    http_status: Optional[int] = None
    retry_after_s: Optional[float] = None
    attempts: int = 1
    elapsed_s: float = 0.0
    had_image: bool = False
    provider: Optional[str] = None
    model: Optional[str] = None
    last_error_type: Optional[str] = None
    cause: Optional[BaseException] = None
    # Which limit or refusal the failure was (:func:`failure_cause`), carried
    # from the failed reply so it survives being re-raised.
    failure: Optional[dict] = None
    # The message in Chinese, where it is a sentence of OpenProgram itself.
    zh: str = ""

    def __post_init__(self) -> None:
        # Initialise Exception with the human-readable message so
        # str(exc) without our __str__ override still reads cleanly.
        super().__init__(self.message)

    @classmethod
    def of_reply(cls, reply: Any, message: str) -> "LLMError":
        """The failure a reply (``AssistantMessage``) ended with, raised again as it was read."""
        known = reply.error_reason in {reason.value for reason in ErrorReason}
        error = cls(
            message=message,
            reason=ErrorReason(reply.error_reason) if known else ErrorReason.UNKNOWN,
            retryable=bool(reply.error_retryable), retry_after_s=reply.error_retry_after_s,
            provider=reply.provider, model=reply.model, failure=reply.error_cause,
        )
        if known:
            error.read_entry = Entry("", error.reason, error.retryable)  # type: ignore[attr-defined]
        return error

    @property
    def code(self) -> str:
        return self.reason.value if isinstance(self.reason, ErrorReason) else str(self.reason)

    def __str__(self) -> str:
        parts = [self.message]
        tags: list[str] = []
        if self.reason != ErrorReason.UNKNOWN:
            tags.append(f"reason={self.reason.value}")
        if self.retryable:
            tags.append("retryable")
        if self.http_status:
            tags.append(f"status={self.http_status}")
        if self.attempts > 1:
            tags.append(f"attempts={self.attempts}")
        if self.elapsed_s:
            tags.append(f"elapsed={self.elapsed_s:.1f}s")
        if self.retry_after_s:
            tags.append(f"retry_after={self.retry_after_s:.1f}s")
        if self.had_image:
            tags.append("had_image")
        if tags:
            parts.append(f"[{', '.join(tags)}]")
        return " ".join(parts)


# An account out of money. Providers send it as 402, as 429 (OpenAI's
# ``insufficient_quota``) and also as 401 or 403 (OpenCode Zen answers a
# zero balance with 401 ``CreditsError`` "Insufficient balance"), so the body
# decides before the status code: topping up is the fix, not signing in.
# Phrasings from the adapters' own bodies and the peers' billing tables
# (hermes-agent ``_BILLING_PATTERNS``, openclaw ``failover-matches`` billing).
BILLING_MARKERS = (
    "creditserror",
    "insufficient credit",
    "insufficient_credit",
    "insufficient balance",
    "insufficient_balance",
    "insufficient account balance",
    "insufficient funds",
    "insufficient_quota",
    "insufficient quota",
    "insufficient_user_quota",
    "credit balance is too low",
    "credits have been exhausted",
    "used all available credits",
    "out of credits",
    "top up your credits",
    "payment required",
    "payment_required",
    "billing hard limit",
    "billing_hard_limit_reached",
    "exceeded your current quota",
    "arrearage",
    "余额不足",
    "欠费",
)


# Google sends one sentence, "You exceeded your current quota", for a limit per
# minute and for one per day; the details beside it say which. They are read
# from the text, where an SDK puts them as JSON or as a Python repr.
_QUOTA_ID = re.compile(r"""quotaId\\*['"]\s*:\s*\\*['"]([^'"\\]+)""", re.IGNORECASE)
_RETRY_DELAY = re.compile(r"""retryDelay\\*['"]\s*:\s*\\*['"](\d+(?:\.\d+)?s)""", re.IGNORECASE)


def _daily_quota(text: str) -> bool:
    return any("perday" in quota.lower() for quota in _QUOTA_ID.findall(text or ""))


# A longer ``retryDelay`` is the reset of a plan's allowance, not of a rate.
_SHORT_LIMIT_S = 120.0


def _short_limit(text: str) -> bool:
    """Whether the structured details of a 429 name a limit that clears in seconds.

    Any daily quota among them decides the other way: its ``retryDelay`` is
    also a few seconds, and waiting that long cannot help.
    """
    if _daily_quota(text):
        return False
    if any("perminute" in quota.lower() for quota in _QUOTA_ID.findall(text or "")):
        return True
    delays = [float(delay[:-1]) for delay in _RETRY_DELAY.findall(text or "")]
    return bool(delays) and max(delays) <= _SHORT_LIMIT_S


def is_billing_exhausted(text: str) -> bool:
    """Whether an error body says the account has no credit or balance left."""
    low = (text or "").lower()
    return any(m in low for m in BILLING_MARKERS) and not _short_limit(low)


# A spent quota arrives as 429 like ordinary throttling, but resets hours
# or days out rather than seconds. Retrying it can only fail, so it is
# classified as a plan/authorization problem instead of a rate limit.
_PERMANENT_MARKERS_QUOTA = (
    "usage_limit_reached",
    "usage limit reached",
    "quota_exceeded",
    "quota exceeded",
    "用量上限",  # MiniMax Token Plan, sent as a 429 rate_limit_error (2056)
) + BILLING_MARKERS


def is_quota_spent(text: str) -> bool:
    """Whether an error body says a plan's quota or an account's credit is used up."""
    low = (text or "").lower()
    return _daily_quota(low) or (any(m in low for m in _PERMANENT_MARKERS_QUOTA) and not _short_limit(low))


#: A limit of one model, in the refusal's own words.
_MODEL_LIMIT = re.compile(
    r"\b(?:on|for) (?:this|the requested) model\b|\bmodel: ?[\w@]|\bper[ _-]?model\b"
    r"|\b(?:opus|sonnet|haiku) (?:[\w-]+ )?limit\b", re.IGNORECASE)
#: A limit of the whole account, key or plan.
_ACCOUNT_LIMIT = re.compile(
    r"\b(?:your|this|the) (?:account|organization|org|project|workspace|team|plan|subscription|api key)\b"
    r"|usage[ _]limit|用量上限|exceeded your current quota", re.IGNORECASE)


def limit_covers_account(text: str, status: Optional[int] = None, model: str = "") -> bool:
    """Whether a refusal for a limit says that the whole account is held.

    Google names the scope in ``quotaId``; a balance or credit is always the
    account's; otherwise the words decide. A refusal that names neither a
    model nor the account counts as the limit of the model that was asked.
    """
    text = text or ""
    ids = [quota.lower() for quota in _QUOTA_ID.findall(text)]
    if ids:
        ids = [quota for quota in ids if "perday" in quota] or ids
        return any("model" not in quota for quota in ids)
    low = text.lower()
    if status == 402 or any(m in low for m in BILLING_MARKERS if m != "exceeded your current quota"):
        return True
    if _MODEL_LIMIT.search(text) or (model and model.lower() in low):
        return False
    return bool(_ACCOUNT_LIMIT.search(text)) or is_plan_limit(text)


# Exception class names that always mean "network layer hiccup". Kept
# as names (not isinstance) so we don't have to import httpx /
# requests at module load — providers that never use them won't pay
# the import cost.
_TRANSPORT_EXC_NAMES = frozenset({
    # httpx
    "ConnectError",
    "ConnectTimeout",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "RemoteProtocolError",
    "ProtocolError",
    "NetworkError",
    "ReadError",
    "WriteError",
    # openai / anthropic SDK wrappers around the httpx failures above
    "APIConnectionError",
    "APITimeoutError",
    # SSE-layer
    "StreamIdleTimeout",
    "StreamTotalTimeout",
    "StreamTruncated",
    # Python builtins
    "ConnectionError",
    "ConnectionResetError",
    "ConnectionAbortedError",
    "ConnectionRefusedError",
    "TimeoutError",
    "BrokenPipeError",
    # asyncio low-level
    "IncompleteReadError",
})
# Those of a host that could not be reached, against a connection that broke. An
# SDK's APIConnectionError is either; the error it was raised from says which.
_UNREACHABLE_EXC_NAMES = frozenset({
    "ConnectError", "ConnectTimeout", "ConnectionRefusedError", "gaierror", "SocketUnavailable",
})


_WEB_PAGE_START = re.compile(r"<!doctype\s+html|<html[\s>]", re.IGNORECASE)
_WEB_PAGE_HIDDEN = re.compile(r"<(style|script|head)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_WEB_PAGE_TAG = re.compile(r"<[^>]+>")
WEB_PAGE_TEXT_CHARS = 400


def web_page_text(body: str) -> Optional[str]:
    """The words of a response body that is a web page, or ``None`` when it is not one.

    A block or outage page is markup around one sentence; shown raw it
    hides that sentence behind its stylesheet.
    """
    if not body or not _WEB_PAGE_START.search(body[:2000]):
        return None
    start = _WEB_PAGE_START.search(body).start()
    words = html.unescape(_WEB_PAGE_TAG.sub(" ", _WEB_PAGE_HIDDEN.sub(" ", body[start:])))
    text = " ".join(words.split())
    return text if len(text) <= WEB_PAGE_TEXT_CHARS else text[:WEB_PAGE_TEXT_CHARS - 1] + "\u2026"


class Entry(NamedTuple):
    """What a failure was, and all that follows from it."""
    name: str
    reason: ErrorReason
    retryable: bool = False
    cause: Optional[str] = None


# What stopped a reply, in the terms a person acts on. Beside the reason
# (which says how to retry), the cause says which limit or refusal it was:
# a spent quota (and when it resets), a rejected key, a region or plan that
# is not served, or a host that could not be reached.
CAUSE_QUOTA = "quota_exhausted"
CAUSE_INVALID_KEY = "invalid_key"
CAUSE_NOT_AVAILABLE = "not_available"
CAUSE_UNREACHABLE = "unreachable"

ENTRIES = {entry.name: entry for entry in (
    Entry("quota", ErrorReason.AUTHORIZATION, cause=CAUSE_QUOTA),
    Entry("key", ErrorReason.AUTHENTICATION, cause=CAUSE_INVALID_KEY),
    Entry("sign_in", ErrorReason.AUTHENTICATION),
    Entry("model", ErrorReason.AUTHORIZATION, cause=CAUSE_NOT_AVAILABLE),
    Entry("unknown_model", ErrorReason.INVALID_REQUEST),
    Entry("access", ErrorReason.AUTHORIZATION, cause=CAUSE_NOT_AVAILABLE),
    Entry("address", ErrorReason.NETWORK_BLOCK),
    Entry("too_long", ErrorReason.CONTEXT_LENGTH),
    Entry("content", ErrorReason.CONTENT_POLICY),
    Entry("request", ErrorReason.INVALID_REQUEST),
    Entry("rate", ErrorReason.RATE_LIMIT, True),
    Entry("overloaded", ErrorReason.PROVIDER_INTERNAL, True),
    Entry("server", ErrorReason.PROVIDER_INTERNAL, True),
    Entry("unreachable", ErrorReason.TRANSPORT, True, CAUSE_UNREACHABLE),
    Entry("connection", ErrorReason.TRANSPORT, True),
    Entry("unknown", ErrorReason.UNKNOWN),
)}


def _words(pattern: str) -> Callable[[str], Any]:
    return re.compile(pattern, re.IGNORECASE).search


def _allowance_spent(text: str) -> bool:
    """A spent quota or credit, also in the sentence of an outside agent. A limit
    that clears within two minutes is a request rate."""
    if is_quota_spent(text):
        return True
    if not is_plan_limit(text):
        return False
    now = time.time()
    reset = reset_from_text(text, now)
    return reset is None or reset - now > SHORT_WAIT_S


#: The words for a region or a plan that is not served.
not_served = _words(
    r"unsupported_country|country, region, or territory|not (?:available|supported) in your (?:region|country)"
    r"|region is not supported|not (?:available on|included in) your plan|upgrade your plan"
    r"|(?:not|no) (?:have )?access to (?:the )?model")
#: The words for a missing or refused sign-in, also on the screen of an agent that waits for one.
no_sign_in = _words(
    r"\b(?:login|sign-in|token|authentication) (?:has |have )?(?:expired|failed)\b|\bre-auth"
    r"|\bnot (?:(?:signed|logged) in|authenticated)\b|\bunauthenticated\b|\bfailed to authenticate\b"
    r"|\b(?:login|authentication) (?:required|error)\b|\b(?:please|to) (?:sign|log) ?in\b|\bsign in to\b"
    r"|\brun (?:/login(?!\.?[\w/])|[`'\"][\w-]+ (?:auth )?login\b|cursor-agent login\b)"
    r"|\b(?:invalid|missing|expired) credentials\b|\bapi key is (?:missing|not (?:set|configured))\b"
    r"|\bno [\w -]{0,30}(?:provider configured|credentials (?:stored|found|configured))\b")
_says_rate = _words(r"rate[ _-]?limit|too many requests")


def _too_often(text: str) -> bool:
    """A request rate, which a plan's limit that clears within two minutes is too."""
    return bool(_says_rate(text)) or is_plan_limit(text)


_ANY = (None, *range(400, 600))
_SERVER = tuple(range(500, 600))
#: In order: the entry, the statuses its words count for (None: no status is known), the words. The first match wins.
_RULES = (
    ("quota", _ANY, _allowance_spent),
    ("too_long", (None, 400, 413, 422, 500), is_overflow_text),
    ("content", (None, 400, 403), _words(r"content[ _]policy|safety system")),
    ("request", (None, 400), _words(r"not a valid image|invalid image|image data is not|could not process image")),
    ("key", (None, 400, 401, 403), _words(
        r"\b(?:invalid|incorrect)[ _](?:x-)?api[ _-]key|api[ _]key(?: is)?[ _](?:not valid|invalid|revoked)"
        r"|invalid authentication|authentication_error|\bno api key\b|no such key|key is disabled")),
    ("sign_in", (None,), no_sign_in),
    ("key", (None,), _words(r"\bunauthorized\b")),
    # No such model, or not for this key: the answer does not say which.
    ("unknown_model", (400, 404), _words(r"model[ _]not[ _]found|does not exist or you do not have access")),
    ("model", (None, 400, 403, 404), _words(
        r"(?:not|no) (?:have )?access to (?:the )?model|does not exist or you do not have access"
        r"|model[ _](?:is )?not[ _]available|not allowed to use model|unsupported model|organization must be verified")),
    ("model", (403, 404), _words(r"model[ _]not[ _]found|not supported for this model")),
    ("access", (None, 400, 403, 404), not_served),
    # A 403 about the credential itself: it names no model, region or plan.
    ("key", (403,), _words(r"revoked|expired|invalid[ _]token|unauthenticated|permission[ _]denied"
                           r"|(?:account|key) (?:has been|is) disabled|deactivated")),
    ("access", (None, 400, 404), _words(r"permission_(?:denied|error)")),
    ("overloaded", (None, 400, 403, *_SERVER), _words(
        r"overloaded|at capacity|over capacity|high demand|(?:service|temporarily)[ _]unavailable")),
    # Google and GitHub refuse a request that came too soon with 403 too.
    ("rate", (None, 400, 403), _too_often),
)
#: What a status says where no words above decided.
_STATUSES = {401: "key", 402: "quota", 403: "access", 408: "connection", 413: "too_long", 429: "rate", 529: "overloaded"}

_says_unreachable = _words(
    rf"\b(?:{'|'.join(_UNREACHABLE_EXC_NAMES)})\b|connection refused\b|name or service not known"
    r"|nodename nor servname|getaddrinfo failed|temporary failure in name resolution|network is unreachable"
    r"|no route to host|could not resolve host")
_says_no_connection = _words(r"connection error\b")
_says_server = _words(r"internal(?: server)?[ _]error|\bserver error\b")
_says_broken = _words(
    rf"\b(?:{'|'.join(_TRANSPORT_EXC_NAMES)})\b|upstream connect|connection (?:reset|aborted)|econnreset|broken pipe"
    r"|temporarily|\btime(?:d )?out(?![a-z0-9])|other side closed|fetch failed|reset before headers"
    r"|unexpected[ _]eof|eof occurred")

_SAID_STATUS = re.compile(
    r"^\s*([45]\d\d)(?=:|\s+(?-i:[A-Z{]))"
    r"|\b(?:error code|api error|http(?: error)?|status(?: code)?|request rejected)[: (]+([45]\d\d)\b", re.IGNORECASE)


def _is_own(exc: BaseException) -> bool:
    """An error of the program itself, or a refusal it words itself (``zh``): its
    words name a key, a file or a setting and say nothing about the provider.
    A credential's error and one that only has its Chinese in its text (``Both``)
    are read: they say that a sign-in, a helper or a connection failed."""
    from openprogram.models.auth.types import AuthError

    return (isinstance(exc, (LookupError, TypeError, AttributeError, ImportError, AssertionError, ArithmeticError))
            or isinstance(exc, OSError) and (exc.errno == errno.ENOSPC or bool(exc.errno and exc.filename))
            or type(exc).__name__ == "MemoryPolicyError"
            or bool(getattr(exc, "zh", "")) and not isinstance(exc, AuthError))


def _text_of(chain: list[BaseException]) -> str:
    return " ".join(f"{e} {getattr(e, 'error_text', '') or ''}" for e in chain if not _is_own(e))


def _status_of(chain: list[BaseException], text: str) -> Optional[int]:
    """The status the provider answered with. An error event of an open stream
    arrives with that stream's 200, which says nothing about the failure."""
    found = next((s for e in chain for s in (getattr(e, name, None) for name in ("http_status", "status_code", "code"))
                  if isinstance(s, int) and 400 <= s < 600), None)
    said = _SAID_STATUS.search(text) if found is None else None
    return int(said[1] or said[2]) if said else found


def read_failure(exc: BaseException, *, http_status: Optional[int] = None, error_text: str = "") -> Entry:
    """What a failure was, as one of :data:`ENTRIES`.

    The only code that compares the words of a provider. The program's own
    errors are not read by words; then the rules decide, then the status, then
    the class of the exception, then the words of a connection failure.

    ``http_status`` and ``error_text`` are what a caller knows beside the
    exception. The exception keeps its entry (``read_entry``), and so does one
    raised from it, so nothing is read again after it was put in other words.
    """
    if not http_status and not error_text:
        kept = next((e.read_entry for e in _chain(exc, raised_from=True) if hasattr(e, "read_entry")), None)
        if kept is not None:
            return kept
    entry = vars(exc)["read_entry"] = ENTRIES[_entry_name(exc, http_status, error_text)]
    return entry


def _entry_name(exc: BaseException, http_status: Optional[int], error_text: str) -> str:
    if _is_own(exc):
        return "unknown"
    chain = _chain(exc)
    text = f"{_text_of(chain)} {error_text}"
    status = http_status if http_status and http_status >= 400 else _status_of(chain, text)
    # The provider's API answers in JSON. A web page instead comes from the
    # network edge in front of it, which refused the address the request came
    # from: nothing about the account.
    if status == 403 and (any(getattr(e, "web_page", False) for e in chain) or web_page_text(text) is not None):
        return "address"
    # A sign-in whose refresh token is spent: only signing in again helps.
    if status is None and any(cls.__name__ == "AuthNeedsReauthError" for e in chain for cls in type(e).__mro__):
        return "sign_in"
    for name, statuses, says in _RULES:
        if status in statuses and says(text):
            return name
    if status is not None:
        return _STATUSES.get(status) or ("server" if status >= 500 else "request")
    # SDKs re-raise network failures under their own types ("Connection
    # error.") with the httpx error as the cause.
    classes = {type(e).__name__ for e in chain}
    if classes & _UNREACHABLE_EXC_NAMES or _says_unreachable(text):
        return "unreachable"
    if classes & _TRANSPORT_EXC_NAMES:
        return "connection"
    if _says_no_connection(text):
        return "unreachable"
    return "server" if _says_server(text) else "connection" if _says_broken(text) else "unknown"


def classify_error(
    exc: BaseException,
    *,
    http_status: Optional[int] = None,
    error_text: str = "",
) -> tuple[ErrorReason, bool]:
    """``(reason, retryable)``: what an :class:`LLMError` states, else what :func:`read_failure` reads."""
    if isinstance(exc, LLMError):
        return exc.reason, exc.retryable
    entry = read_failure(exc, http_status=http_status, error_text=error_text)
    return entry.reason, entry.retryable


def taxonomy_fields(exc: BaseException) -> tuple[str | None, bool | None, float | None]:
    """``(reason_value, retryable, retry_after_s)`` for an exception — exactly
    what ``AssistantMessage.error_reason / error_retryable / error_retry_after_s``
    carry. An :class:`LLMError` already holds them; anything else is read.
    See docs/design/providers/reliability/error-taxonomy-propagation.md.
    """
    if isinstance(exc, LLMError):
        return exc.reason.value, exc.retryable, exc.retry_after_s
    reason, retryable = classify_error(exc)
    declared_retryable = getattr(exc, "retryable", None)
    if isinstance(declared_retryable, bool):
        retryable = declared_retryable
    return reason.value, retryable, getattr(exc, "retry_after_s", None)


#: Exception classes whose failure has a stable name of its own, beside the
#: broader ``ErrorReason`` (a stalled stream and a reset connection are both
#: ``transport``; a benchmark counts only the first as the environment's fault).
_KINDS = {
    "StreamIdleTimeout": "stream_idle",
    "StreamTotalTimeout": "stream_total",
    "MemoryPolicyError": "memory_unavailable",
    "DiskFull": "disk_full",
    "ModelUnavailableError": "model_unavailable",
}


def error_kind(exc: BaseException) -> str | None:
    """The stable category of a failure, or ``None`` when it has none.

    Found on the exception or anything it wraps (``LLMError.cause``,
    ``__cause__``, ``__context__``), so a stalled stream is ``stream_idle``
    whichever reader raised it and whatever retry layer gave up on it. A
    failure with no such class but an authentication reason is ``auth``.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        kind = _KINDS.get(type(current).__name__)
        if kind is None and isinstance(current, LLMError):
            kind = _KINDS.get(current.last_error_type or "")
        if kind is not None:
            return kind
        current = (getattr(current, "cause", None) if isinstance(current, LLMError) else None) \
            or current.__cause__ or current.__context__
    reason, _retryable, _after = taxonomy_fields(exc)
    return "auth" if reason == ErrorReason.AUTHENTICATION.value else None


def _chain(exc: BaseException, *, raised_from: bool = False) -> list[BaseException]:
    """The exception and those behind it; ``raised_from`` leaves out what was merely being handled."""
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and all(current is not s for s in seen) and len(seen) < 6:
        seen.append(current)
        current = (getattr(current, "cause", None) if isinstance(current, LLMError) else None) \
            or current.__cause__ or (None if raised_from else current.__context__)
    return seen


def _body_reset(text: str, now: float) -> Optional[float]:
    """The reset in a spent-quota body (Codex: ``resets_at``,
    ``resets_in_seconds``), when it is JSON that says so."""
    import json
    start = text.find("{")
    if start < 0:
        return None
    try:
        body, _end = json.JSONDecoder().raw_decode(text[start:])
    except (TypeError, ValueError):
        return None
    error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else body
    if not isinstance(error, dict):
        return None
    reset = error.get("resets_at")
    if not isinstance(reset, (int, float)) or isinstance(reset, bool):
        seconds = error.get("resets_in_seconds")
        reset = now + seconds if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None
    return float(reset) if reset else None


def quota_resets_at(text: str, now: float, retry_after_s: Optional[float]) -> Optional[float]:
    """When a spent quota resets, in Unix seconds: the body's own time, the wait
    the provider asked for, or the time an outside agent names in its sentence."""
    resets_at = _body_reset(text, now)
    if resets_at is None and retry_after_s and not _daily_quota(text):
        resets_at = now + float(retry_after_s)
    return resets_at or (reset_from_text(text, now) if is_plan_limit(text) else None)


def failure_cause(exc: BaseException, *, now: Optional[float] = None) -> Optional[dict]:
    """Which limit or refusal stopped a call, or ``None`` when it was none of them.

    Returns ``{"cause", "http_status", "provider", "limit", "resets_at",
    "account", "other_limits"}``: ``cause`` is one of :data:`CAUSE_QUOTA`,
    :data:`CAUSE_INVALID_KEY`, :data:`CAUSE_NOT_AVAILABLE`,
    :data:`CAUSE_UNREACHABLE`. For a spent quota ``limit`` names the window
    when the provider said which (from the last quota it reported),
    ``resets_at`` is Unix seconds when known, ``account`` is the credential
    whose limit is spent (null for an environment key or when unknown) and
    ``other_limits`` lists that key's other limits as
    ``{"label", "left_fraction", "resets_at"}`` ("Weekly 71% left").

    The first error in the chain that says it already is not read from words:
    by the ``failure`` it carries, or as a refusal of OpenProgram itself by its
    sentence in both languages (``zh``), kept as ``message`` and ``message_zh``.
    A credential's error names a limit or a refusal in its words, so those are
    read first and its sentence stands where they name none.
    """
    from openprogram.models.auth.types import AuthError

    chain = _chain(exc)
    said: dict = {}
    for error in chain:
        known, zh = getattr(error, "failure", None), chinese_of(error) or None
        if isinstance(known, dict) or zh and isinstance(zh, str):
            said = {"message": getattr(error, "message", None) or str(error), "message_zh": zh} if zh else {}
            if isinstance(known, dict) or not isinstance(error, AuthError):
                return {**said, **(known or {})}
            break
    cause = read_failure(exc).cause
    if cause is None:
        return said or None
    now = time.time() if now is None else now
    text = _text_of(chain)
    provider = next((getattr(e, "provider", None) for e in chain if getattr(e, "provider", None)), None)
    found = {"cause": cause, "http_status": _status_of(chain, text), "provider": provider,
             "limit": None, "resets_at": None, "account": None, "other_limits": []}
    if cause != CAUSE_QUOTA:
        return found
    resets_at = quota_resets_at(text, now, next(
        (e.retry_after_s for e in chain if isinstance(getattr(e, "retry_after_s", None), (int, float))), None))
    # An outside agent (Claude Code, Codex, Gemini CLI) says it in a sentence with no status.
    if is_plan_limit(text):
        found["limit"] = limit_name(text)
    spent = None
    if provider:
        try:
            from openprogram.models.providers.usage_port import exhausted_report
            spent = exhausted_report(provider)
        except Exception:
            spent = None
    if spent is not None:
        account, limit_record, other_records = spent
        found["account"] = account or None
        found["limit"] = limit_record.label
        resets_at = resets_at or limit_record.resets_at
        found["other_limits"] = [
            {"label": o.label, "left_fraction": None if o.used_fraction is None
             else round(1 - o.used_fraction, 4), "resets_at": o.resets_at}
            for o in other_records if o.used_fraction is not None]
    found["resets_at"] = resets_at
    return found


def _retry_after_date_seconds(value: str) -> Optional[float]:
    """Seconds until an HTTP-date ``Retry-After`` (RFC 7231), or None.

    e.g. ``Retry-After: Wed, 21 Oct 2025 07:28:00 GMT`` → seconds from now.
    Past dates / unparseable values return None.
    """
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone
        dt = parsedate_to_datetime(value)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return delta if delta > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


# A number with no unit is seconds, unless another word follows it ("3 days").
_TEXT_DELAY = re.compile(
    r"\b(?:retry in|retry[- ]?after|try again in|reset after)[\s:=]*("
    r"(?:\d+(?:\.\d+)?\s*(?:ms|h(?:(?:ou)?rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)(?![a-z])\s*)+"
    r"|\d+(?:\.\d+)?(?![\d.]*\s*[a-z]))", re.IGNORECASE)
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s|)", re.IGNORECASE)
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "": 1.0, "m": 60.0, "h": 3600.0}


def _body_retry_after(text: str) -> Optional[float]:
    """The wait an error body asks for: Google's ``retryDelay`` ("12s"),
    "Please retry in 850.3ms", OpenAI's "Please try again in 6m0s", "Retry-After: 7"."""
    waits = [sum(float(value) * _UNIT_SECONDS[unit.lower()] for value, unit in _DURATION_PART.findall(delay))
             for delay in [*_RETRY_DELAY.findall(text), *_TEXT_DELAY.findall(text)]]
    # The structured delay drops the fraction the sentence gives.
    longest = max(waits, default=0.0)
    return longest if longest > 0 else None


def parse_retry_after(headers: Any | None, error_text: str = "") -> Optional[float]:
    """Seconds the provider asks to wait, from its headers, else from its error body.

    Handles all three forms providers use (matching OpenClaw / OpenCode):

      * ``retry-after-ms: 1500`` — millisecond form (preferred when present)
      * ``Retry-After: 5`` — integer seconds
      * ``Retry-After: <HTTP-date>`` — absolute time → seconds-from-now

    ``headers`` accepts anything dict-like or httpx.Headers; ``None`` is OK.
    ``error_text`` is read when the headers say nothing (:func:`_body_retry_after`).
    """
    waits = _header_retry_after(headers)
    return _body_retry_after(error_text) if waits is None and error_text else waits


def _header_retry_after(headers: Any | None) -> Optional[float]:
    if headers is None:
        return None
    try:
        ms = headers.get("retry-after-ms") or headers.get("Retry-After-Ms")
        v = headers.get("Retry-After") or headers.get("retry-after")
    except AttributeError:
        return None
    # Millisecond form first — most precise.
    if ms:
        try:
            s = float(ms) / 1000.0
            if s > 0:
                return s
        except (TypeError, ValueError):
            pass
    if not v:
        return None
    # Integer-seconds form.
    try:
        s = float(v)
        return s if s > 0 else None
    except (TypeError, ValueError):
        pass
    # HTTP-date form.
    return _retry_after_date_seconds(v)


def had_image(content: Any) -> bool:
    """True if ``content`` (the exec() content list) contains an image block.

    Accepts the canonical block list (``[{"type": "image", ...}, ...]``).
    Image-bearing failures cost more to retry, so observability layers
    care about this signal even when the failure itself is generic.
    """
    if not isinstance(content, (list, tuple)):
        return False
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t in ("image", "image_url", "input_image"):
            return True
    return False


@dataclass
class RetryInfo:
    """Per-attempt context passed to ``on_retry`` callbacks.

    Fired by ``runtime.exec()`` / ``async_exec()`` immediately before
    each backoff sleep — i.e. when an attempt has failed transiently
    and the next attempt is scheduled. Not fired for permanent
    failures (those raise immediately) or for the terminal failure
    that exhausts the budget (those raise via :class:`LLMError`).

    Mirrors OpenClaw's ``RetryInfo`` (references/openclaw/src/infra/
    retry.ts) — same fields, same purpose: let consumers record
    metrics, drive circuit breakers, or emit structured logs without
    coupling to provider internals.

    Fields:
      * ``attempt`` — 1-based index of the attempt that **just
        failed** (so the very first failure reports ``attempt=1``).
      * ``max_attempts`` — total budget, including the upcoming retry.
      * ``reason`` — classified ``ErrorReason`` of this failure.
      * ``sleep_s`` — backoff delay about to be slept (after
        Retry-After clamp, jitter, etc.). May be 0 if the deadline
        is about to fire.
      * ``elapsed_s`` — wall-clock elapsed since exec() started.
      * ``retry_after_s`` — server hint that influenced the sleep,
        when present.
      * ``last_error_type`` — Python exception class name.
      * ``last_error_msg`` — ``str(exc)`` for log readability.
    """
    attempt: int
    max_attempts: int
    reason: ErrorReason
    sleep_s: float
    elapsed_s: float
    retry_after_s: Optional[float] = None
    last_error_type: Optional[str] = None
    last_error_msg: Optional[str] = None


__all__ = [
    "BILLING_MARKERS",
    "CAUSE_INVALID_KEY",
    "CAUSE_NOT_AVAILABLE",
    "CAUSE_QUOTA",
    "CAUSE_UNREACHABLE",
    "ENTRIES",
    "Entry",
    "ErrorReason",
    "ExecInterrupt",
    "LLMError",
    "RetryInfo",
    "StreamAborted",
    "classify_error",
    "error_kind",
    "failure_cause",
    "is_billing_exhausted",
    "is_quota_spent",
    "parse_retry_after",
    "quota_resets_at",
    "read_failure",
    "had_image",
]
