"""Read-only quota endpoints, behind one interface, and when they are read.

Each module here answers one provider's quota endpoint with ``parse(payload,
now) -> list[QuotaLimit]`` (or ``parse(payload, now, cred)`` when the provider's
currency depends on the credential) and names its request with ``request(cred) ->
(url, headers, configured_base)`` or ``(url, headers, configured_base, json_body)``
for POST requests. A fetcher whose payload shape comes from peer code and not from a
response OpenProgram has seen ships with ``VERIFIED = False``: it is never sent
until a real response has been recorded as its test fixture and the flag flipped.
Unverified sources are listed in docs/reference/design/providers/provider-quota.html.

When an endpoint is read (never on a timer, never a paid request):

  * a page or the CLI opens and the key's last read -- answered or not --
    is older than :data:`STALE_AFTER_S` (``reason="open"``), so a key whose
    endpoint refuses it (401, 5xx, an unparsable body) is not asked again on
    every open;
  * the person asks (Refresh, ``providers status --refresh``; ``"manual"``);
  * a call failed with 402, 429 or a spent quota (``"failure"``), at most
    once per key per :data:`STALE_AFTER_S`;
  * right after a key is added (``"key_added"``).

Every key that is due is read at the same time, each request for at most
:data:`TIMEOUT_S`. One read is in flight per key. A 429 from the endpoint
itself holds the key for its ``Retry-After``, or :data:`ENDPOINT_429_WAIT_S`
without one (the Oh My Pi Claude fetcher's rule). A key that is refused, or
answered without any quota, twice in a row is asked again only after hours,
unless the person asks.

Each read is recorded in ``usage.db`` (``quota_reads``): when, its HTTP
status, why it failed (cleared by a read that answered), the 429 hold and
the last failure read. Every process -- the Worker, each CLI run -- decides
from that record, so a refused read is not repeated by the next process. A
failed read leaves the key's earlier values, with their own observed times.
"""
from __future__ import annotations

import importlib
import inspect
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from ..quota import SOURCE_ENDPOINT, QuotaLimit, default_store


def number(value: Any) -> Optional[float]:
    """A payload field as a float; ``None`` for booleans and non-numbers."""
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def v1_base_url(configured: Optional[str], default: str) -> str:
    """Resolve an API base ending with ``/v1`` (or explicit custom path)."""
    if not configured:
        return default
    trimmed = configured.rstrip("/")
    if not trimmed:
        return default
    parts = urlsplit(trimmed)
    return f"{trimmed}/v1" if parts.path in ("", "/") else trimmed


_log = logging.getLogger(__name__)

#: An endpoint value older than this is read again when a page opens.
STALE_AFTER_S = 10 * 60
#: Wait after the quota endpoint itself answered 429 without Retry-After.
ENDPOINT_429_WAIT_S = 5 * 60
#: Backoff after consecutive 401/403 refusals or answers without a quota (manual / key_added still bypass).
ENDPOINT_AUTH_HOLD_S = 6 * 3600
#: Backoff after consecutive 5xx or unreachable failures (manual / key_added still bypass).
ENDPOINT_ERROR_HOLD_S = 60 * 60
#: A request's time budget. Of 873 answers recorded, 99 % took less than 3.5 s.
TIMEOUT_S = 5.0
_NO_QUOTA = "no quota in the answer"

REASONS = ("open", "manual", "failure", "key_added")

_MODULES = (
    "openrouter",
    "codex_usage",
    "zai",
    "minimax",
    "opencode_go",
    "github_copilot",
    "deepseek",
    "moonshot",
    "siliconflow",
    "gemini_cli",
)


@dataclass
class FetchCredential:
    """What one quota read needs: never stored, never logged."""

    provider: str
    account: str          # credential id
    token: str
    base_url: Optional[str] = None


HttpGet = Callable[[str, dict, Optional[str]], Optional[tuple[int, str, dict]]]
HttpPost = Callable[[str, dict, Optional[str], Any], Optional[tuple[int, str, dict]]]


def _modules() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in _MODULES:
        module = importlib.import_module(f"{__name__}.{name}")
        for provider in module.PROVIDERS:
            out[provider] = module
    return out


def fetcher_for(provider: str, *, include_unverified: bool = False) -> Any:
    """The fetcher module of a provider, or ``None`` (only verified ones by default)."""
    module = _modules().get(provider)
    if module is None or (not module.VERIFIED and not include_unverified):
        return None
    return module


def sources() -> list[dict]:
    """Every provider with a fetcher and whether it is sent (for the docs and CLI)."""
    return [
        {"provider": provider, "endpoint": module.ENDPOINT, "verified": bool(module.VERIFIED),
         "shape_from": module.SHAPE_FROM}
        for provider, module in sorted(_modules().items())
    ]


def _send_http(
    method: str,
    url: str,
    headers: dict,
    configured_base: Optional[str],
    *,
    json_body: Any = None,
) -> Optional[tuple[int, str, dict]]:
    """``(status, body, headers)`` through the guarded client, or ``None`` on a transport error.

    The request goes out as a read of the provider's own endpoint, the
    same managed consumer the key check uses (``credentials._http_get``),
    frozen to the origin of ``configured_base`` (or of ``url``).
    """
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    base = configured_base or url
    consumer = "webui.model_listing.configured"
    try:
        client = safe_http.configured_safe_client(
            consumer, base,
            owner_exception=OwnerURLException(consumer=consumer, origin=normalize_origin(base)),
        )
        with client:
            if method == "POST":
                response = client.post(url, headers=headers, json=json_body, timeout=TIMEOUT_S)
            else:
                response = client.get(url, headers=headers, timeout=TIMEOUT_S)
    except Exception:
        return None
    return response.status_code, response.text, dict(response.headers)


def _http_get(url: str, headers: dict, configured_base: Optional[str]) -> Optional[tuple[int, str, dict]]:
    return _send_http("GET", url, headers, configured_base)


def _http_post(
    url: str, headers: dict, configured_base: Optional[str], json_body: Any
) -> Optional[tuple[int, str, dict]]:
    return _send_http("POST", url, headers, configured_base, json_body=json_body)


def credentials(provider: str) -> list[FetchCredential]:
    """Every enabled credential of a provider (environment keys included),
    each read on its own: a quota belongs to one key or one sign-in."""
    out: list[FetchCredential] = []
    try:
        from openprogram.models.auth.credential_provider import get_credential_provider
        from openprogram.models.auth.resolver import resolve_connection
        from openprogram.models.auth.store import get_store
        cred_provider = get_credential_provider()
        for cred in get_store().get(provider).credentials:
            if not cred.enabled:
                continue
            try:
                prepared = cred_provider.prepare(cred)
            except Exception:
                prepared = cred
            try:
                conn = resolve_connection(prepared)
            except Exception:
                conn = None
            if conn is not None and conn.auth_value:
                out.append(FetchCredential(provider, cred.id, conn.auth_value, conn.base_url))
    except Exception:
        _log.debug("no stored credentials for %s", provider, exc_info=True)
    return out


class _Policy:
    """Reads in flight in this process; everything else is in :func:`_read_record`."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.in_flight: set[tuple[str, str]] = set()
        #: The read records when ``usage.db`` cannot be written.
        self.fallback: dict[tuple[str, str], dict] = {}

    def reset(self) -> None:
        with self.lock:
            self.in_flight.clear()
            self.fallback.clear()


_policy = _Policy()


def _read_record(provider: str, account: str) -> dict:
    """A key's last read, from ``usage.db`` (shared by every process)."""
    try:
        rows = default_store.ledger().quota_reads(provider, account)
    except Exception:
        _log.debug("quota read record of %s not readable", provider, exc_info=True)
        rows = []
    record = dict(_policy.fallback.get((provider, account), {}))
    if rows:
        record.update({k: v for k, v in rows[0].items() if k not in ("provider", "account")})
    return record


def _note_read(provider: str, account: str, **fields: Any) -> None:
    try:
        default_store.ledger().put_quota_read(provider, account, **fields)
        _policy.fallback.pop((provider, account), None)
    except Exception:
        _log.warning("quota read of %s not recorded", provider, exc_info=True)
        _policy.fallback.setdefault((provider, account), {}).update(fields)


def last_reads(provider: str) -> dict[str, dict]:
    """Each key's last read of a provider's quota endpoint, by account."""
    try:
        rows = default_store.ledger().quota_reads(provider)
    except Exception:
        rows = []
    out = {row["account"]: row for row in rows}
    for (p, account), fields in list(_policy.fallback.items()):
        if p == provider:
            out[account] = {**out.get(account, {"provider": p, "account": account}), **fields}
    return out


def _due(cred: FetchCredential, reason: str, now: float) -> bool:
    key = (cred.provider, cred.account)
    if key in _policy.in_flight:
        return False
    record = _read_record(cred.provider, cred.account)
    if (record.get("held_until") or 0.0) > now:
        # A 429 hold applies even to manual refreshes; auth/error holds only
        # suppress automatic polling so manual Refresh / key_added still work.
        if record.get("status") == 429 or reason not in ("manual", "key_added"):
            return False
    if reason == "open":
        stored = default_store.last_fetched(cred.provider, cred.account, SOURCE_ENDPOINT)
        last = max((t for t in (stored, record.get("read_at")) if t is not None), default=None)
        return last is None or now - last >= STALE_AFTER_S
    if reason == "failure":
        return now - (record.get("failure_read_at") or 0.0) >= STALE_AFTER_S
    return True


def _retry_after(headers: dict) -> Optional[float]:
    from openprogram.models.providers.failures.errors import parse_retry_after
    lowered = {str(k).lower(): v for k, v in (headers or {}).items()}
    return parse_retry_after(lowered)


def _dispatch_request(
    req: tuple,
    http_get: HttpGet,
    http_post: HttpPost,
) -> Optional[tuple[int, str, dict]]:
    if len(req) == 4:
        url, headers, configured, body = req
        return http_post(url, headers, configured, body)
    url, headers, configured = req
    return http_get(url, headers, configured)


def _call_parse(fn: Any, payload: Any, now: float, cred: FetchCredential) -> list[QuotaLimit]:
    params = inspect.signature(fn).parameters.values()
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    if has_varargs or len(positional) >= 3:
        return fn(payload, now, cred)
    return fn(payload, now)


def fetch_one(
    module: Any,
    cred: FetchCredential,
    *,
    http_get: HttpGet = _http_get,
    http_post: HttpPost = _http_post,
    now: Optional[float] = None,
) -> Optional[list[QuotaLimit]]:
    """Read one key's quota endpoint and record what it says. ``None`` when nothing was learnt."""
    now = time.time() if now is None else now
    from openprogram.models.usage.probe_log import KIND_QUOTA, probing

    if hasattr(module, "discover_request") and hasattr(module, "parse_discover"):
        disc = module.discover_request(cred)
        if disc is not None:
            with probing(cred.provider, KIND_QUOTA):
                disc_answer = _dispatch_request(disc, http_get, http_post)
            if disc_answer is not None and disc_answer[0] == 200:
                try:
                    disc_payload = json.loads(disc_answer[1])
                except (TypeError, ValueError):
                    disc_payload = None
                if disc_payload is not None:
                    module.parse_discover(disc_payload, cred)

    req = module.request(cred)
    with probing(cred.provider, KIND_QUOTA):
        answer = _dispatch_request(req, http_get, http_post)
    account = (cred.provider, cred.account)
    prev = _read_record(*account)
    if answer is None:
        held = now + ENDPOINT_ERROR_HOLD_S if prev.get("error") == "unreachable" else None
        _note_read(*account, read_at=now, status=None, error="unreachable", held_until=held)
        return None
    status, body, response_headers = answer
    if status == 429:
        wait = _retry_after(response_headers) or ENDPOINT_429_WAIT_S
        _note_read(*account, read_at=now, status=status, error="HTTP 429", held_until=now + wait)
        return None
    if status != 200:
        held: Optional[float] = None
        if status in (401, 403) and prev.get("status") in (401, 403):
            held = now + ENDPOINT_AUTH_HOLD_S
        elif status >= 500 and isinstance(prev.get("status"), int) and prev["status"] >= 500:
            held = now + ENDPOINT_ERROR_HOLD_S
        _note_read(*account, read_at=now, status=status, error=f"HTTP {status}", held_until=held)
        if status == 401 and cred.account and getattr(module, "VERIFIED", False) \
                and getattr(module, "REFUSAL_IS_THE_KEYS", True) and not _is_spent_balance(body):
            _refused_key(cred)
        return None
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        _note_read(*account, read_at=now, status=status, error="answer did not parse")
        return None
    limits = _call_parse(module.parse, payload, now, cred)
    if limits and all(limit.remaining is None for limit in limits) \
            and hasattr(module, "secondary_request") and hasattr(module, "parse_secondary"):
        sec_req = module.secondary_request(cred)
        with probing(cred.provider, KIND_QUOTA):
            sec_answer = _dispatch_request(sec_req, http_get, http_post)
        if sec_answer is not None and sec_answer[0] == 200:
            try:
                sec_payload = json.loads(sec_answer[1])
            except (TypeError, ValueError):
                sec_payload = None
            if sec_payload is not None:
                extra = _call_parse(module.parse_secondary, sec_payload, now, cred)
                if extra:
                    limits = extra
    if limits:
        default_store.observe(cred.provider, cred.account, limits, force_write=True, replace_source=True)
        _note_read(*account, read_at=now, status=status, error=None, held_until=None)
        return limits
    said = _vendor_words(payload)
    again = str(prev.get("error") or "").startswith(_NO_QUOTA)
    _note_read(*account, read_at=now, status=status, error=f"{_NO_QUOTA}: {said}" if said else _NO_QUOTA,
               held_until=now + ENDPOINT_AUTH_HOLD_S if again else None)
    return None


def _vendor_words(payload: Any) -> str:
    """What an answer without a quota says instead ("invalid api key"), if anything."""
    from openprogram.state.secrets.removal import remove_secrets
    if not isinstance(payload, dict) or payload.get("success") is True:
        return ""
    for part in (payload.get("base_resp"), payload.get("error"), payload):
        words = (part.get("status_msg") or part.get("message") or part.get("msg")) if isinstance(part, dict) else part
        if isinstance(words, str) and words.strip().lower() not in ("", "ok", "success"):
            return remove_secrets(words.strip())[:200]
    return ""


def _is_spent_balance(body: object) -> bool:
    """A 401 whose body says the balance ran out (OpenCode's CreditsError)."""
    try:
        from openprogram.models.providers.failures.errors import is_billing_exhausted
        return bool(body) and is_billing_exhausted(str(body))
    except Exception:
        return False


def _refused_key(cred: FetchCredential) -> None:
    """A key its own quota endpoint refused is marked on its row, so the
    provider's list says what its card does. Only a verified endpoint's 401
    marks: an unverified one (a plan endpoint a plain key may not reach, a
    region the key is not for) only records its read error. A key already
    marked stays as it is: its endpoint is asked again every ten minutes a
    page shows it, and each mark told every open window the provider's keys
    had changed."""
    try:
        from openprogram.models.auth.selection import mark
        from openprogram.models.auth.store import get_store
        row = get_store().find(cred.provider, cred.account)
        if row is None or row.kind not in ("api_key", "credential_process"):
            return
        if row.status == "invalid_key":
            return
        mark(cred.provider, cred.account, "invalid_key", code="invalid_key",
             message="quota endpoint answered 401")
    except Exception:
        _log.debug("refused key of %s not marked", cred.provider, exc_info=True)


def refresh(
    providers: Optional[Iterable[str]] = None,
    *,
    reason: str = "open",
    http_get: HttpGet = _http_get,
    http_post: HttpPost = _http_post,
    now: Optional[float] = None,
) -> dict[str, int]:
    """Read the quota endpoints that are due for ``reason``; how many keys each provider answered for.

    Providers without a verified fetcher are skipped: they keep the values
    their replies' headers carry, or report no quota data.
    """
    if reason not in REASONS:
        raise ValueError(f"unknown quota refresh reason {reason!r}")
    now = time.time() if now is None else now
    modules = {name: fetcher_for(name) for name in (providers if providers is not None else _modules())}
    names = [name for name, module in modules.items() if module is not None]

    def read(cred: FetchCredential) -> bool:
        key = (cred.provider, cred.account)
        with _policy.lock:
            if not _due(cred, reason, now):
                return False
            _policy.in_flight.add(key)
        try:
            if reason == "failure":
                _note_read(*key, failure_read_at=now)
            return bool(fetch_one(modules[cred.provider], cred, http_get=http_get, http_post=http_post, now=now))
        except Exception:
            _log.warning("quota read of %s failed", cred.provider, exc_info=True)
            return False
        finally:
            with _policy.lock:
                _policy.in_flight.discard(key)

    answered: dict[str, int] = {}

    def read_all(name: str) -> None:
        answered[name] = sum(at_once(read, credentials(name)))

    at_once(read_all, names)
    return {name: count for name, count in answered.items() if count}


def at_once(work: Callable[[Any], Any], items: Iterable[Any], *, wait_s: Optional[float] = None) -> list[Any]:
    """``work`` of every item at the same time; the results of those done within ``wait_s``.

    On daemon threads, not a thread pool: the process waits for a pool's
    threads before it ends, so a slow endpoint would hold up a command that
    has already answered."""
    items, results = list(items), {}

    def run(index: int) -> None:
        results[index] = work(items[index])

    threads = [threading.Thread(target=run, args=(index,), name="quota-refresh", daemon=True)
               for index in range(len(items))]
    for thread in threads:
        thread.start()
    end = None if wait_s is None else time.monotonic() + wait_s
    for thread in threads:
        thread.join(None if end is None else max(0.0, end - time.monotonic()))
    return [results[index] for index in range(len(items)) if index in results]


def refresh_later(providers: Optional[Iterable[str]] = None, *, reason: str) -> None:
    """:func:`refresh` on a background thread, when any of ``providers`` has a verified fetcher."""
    names = list(providers) if providers is not None else None
    if names is not None and not any(fetcher_for(p) for p in names):
        return
    _spawn(lambda: refresh(names, reason=reason))


def _spawn(work: Callable[[], Any]) -> None:
    """Run ``work`` on a daemon thread (replaced in tests, which never read in the background)."""
    threading.Thread(target=work, name="quota-refresh", daemon=True).start()


def after_failure(provider: str, exc: BaseException) -> None:
    """A call failed: read the provider's quota once if the failure was about it."""
    try:
        if fetcher_for(provider) is None:
            return
        from openprogram.models.providers.failures.errors import is_quota_spent
        status = getattr(exc, "http_status", None) or getattr(exc, "status_code", None)
        if status in (402, 429) or is_quota_spent(f"{exc} {getattr(exc, 'error_text', '') or ''}"):
            refresh_later([provider], reason="failure")
    except Exception:
        _log.debug("quota read after a failure not scheduled", exc_info=True)


def after_key_added(provider: str) -> None:
    """A key was just saved: read its quota now."""
    from ..quota import forget_accounts
    forget_accounts()
    refresh_later([provider], reason="key_added")


def reset_policy() -> None:
    """Forget this process's in-flight reads (tests)."""
    _policy.reset()


__all__ = [
    "ENDPOINT_429_WAIT_S",
    "FetchCredential",
    "REASONS",
    "STALE_AFTER_S",
    "after_failure",
    "after_key_added",
    "at_once",
    "credentials",
    "fetch_one",
    "fetcher_for",
    "last_reads",
    "refresh",
    "refresh_later",
    "reset_policy",
    "sources",
]
