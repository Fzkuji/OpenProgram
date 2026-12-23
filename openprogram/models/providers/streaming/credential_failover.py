"""What a failed request does to the credential that sent it.

Every provider request goes through :func:`with_credential`
(``streaming/stream.py`` wraps every registered adapter in it), so one place
decides, for every adapter, what a failure does. The credential itself is
chosen in ``models/auth/selection.py``; a failure is recorded on it there.

**What a failure does** (before the reply has shown anything the same
request goes out again on the next credential; after, the failure is
raised and the next turn chooses again):

==========================  ===================================================
429                         ``Retry-After`` of 5 s or less: once more on the same
                            key. Otherwise it cools down until the provider's
                            reset, else 60 s doubling per repeat up to 15 min,
                            and the next one is tried. Requests refused
                            together count as one (``selection.rate_limited``)
402 / spent quota           cools down until the quota reader's reset, else
                            24 h (a passing check clears it); next one
401 / 403                   a sign-in is refreshed once and retried; a refused
                            refresh marks it ``needs_login``, a key
                            ``invalid_key``; next one
model not allowed           only that model is blocked on that key for 24 h
5xx, overload               the key is left alone; two more tries with backoff.
                            After content it is left to the stream's re-send
                            (``streaming/resend.py``)
refresh not reached         the sign-in keeps its state; next one. With none
                            left the failure is the network's, not a limit
network                     left to the stream's re-send (``streaming/resend.py``)
none usable                 the earliest back within 60 s is waited for, with a
                            notice; else the error lists every credential's
                            state (model fallback, when configured, runs on it)
==========================  ===================================================

A switch adds one muted line to the conversation (a ``retry`` event with
reason ``credential``), never a dialog.

The SDKs' own retries are off (``max_retries=0``) so this layer sees every
failure once.
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Optional
from urllib.parse import unquote, urlsplit

from openprogram.models.auth.selection import (
    COOLDOWN_BASE_MS,
    COOLDOWN_MAX_MS,
    QUOTA_HOLD_MS,
    NoUsableCredential,
    block_model,
    choose,
    conversation_of,
    lease,
    mark,
    rate_limited,
    succeeded,
    without_secrets,
)
from openprogram.models.auth.store import canonical_provider, get_store
from openprogram.models.auth.types import Credential
from ..streams.progress import StreamProgress
from ..streams.stream_retry import check_dispatch

_log = logging.getLogger(__name__)

SHORT_RETRY_AFTER_S = 5.0
WAIT_FOR_RECOVERY_MS = 60_000
SERVER_RETRIES = 2


def _now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Classifying a failure
# ---------------------------------------------------------------------------

@dataclass
class Outcome:
    #: rate_limit | quota | auth | model | server | network | other
    kind: str
    status: Optional[int] = None
    retry_after_s: Optional[float] = None
    resets_at: Optional[float] = None
    text: str = ""


_MODEL_MARKERS = ("does not have access to model", "not have access to the model",
                  "do not have access to model", "does not exist or you do not have access",
                  "model_not_found", "model not found", "model is not available",
                  "model not available", "not supported for this model",
                  "is not allowed to use model", "no access to model", "unsupported model",
                  "must be verified", "organization", "not available in your")
# A 403 that names the credential itself (anything else a 403 says is about
# the model, the region or the request, and is not the key's fault).
_KEY_REFUSED_MARKERS = ("invalid api key", "incorrect api key", "invalid_api_key", "api key not valid",
                        "api key is invalid", "api key invalid", "invalid x-api-key", "revoked",
                        "expired", "authentication_error", "permission_denied", "invalid token",
                        "invalid_token", "invalid authentication", "unauthenticated",
                        "account has been disabled", "account is disabled", "deactivated",
                        "key is disabled", "no such key", "permission denied")


def classify(exc: BaseException) -> Outcome:
    """What a failed request says about the credential that sent it."""
    from openprogram.models.providers.failures.errors import (
        ErrorReason, LLMError, _chain, _daily_quota, classify_error,
        is_quota_spent, parse_retry_after, web_page_text,
    )
    chain = _chain(exc)
    status = next((s for e in chain for s in (getattr(e, "http_status", None),
                                              getattr(e, "status_code", None),
                                              getattr(e, "code", None))
                   # An error event of an open stream arrives with that
                   # stream's 200, which says nothing about the failure.
                   if isinstance(s, int) and 400 <= s < 600), None)
    text = " ".join(str(e) + " " + str(getattr(e, "error_text", "") or "") for e in chain)
    low = text.lower()
    retry_after = next((float(getattr(e, "retry_after_s")) for e in chain
                        if isinstance(getattr(e, "retry_after_s", None), (int, float))), None)
    if retry_after is None:
        for e in chain:
            headers = getattr(getattr(e, "response", None), "headers", None)
            retry_after = parse_retry_after(headers) if headers is not None else None
            if retry_after is not None:
                break
    if any(getattr(e, "web_page", False) for e in chain) or (
            status == 403 and web_page_text(text) is not None):
        return Outcome("other", status, text=text)
    if status == 402 or is_quota_spent(low):
        from openprogram.models.providers.failures.errors import _body_reset
        resets_at, _plan = _body_reset(text, time.time())
        if resets_at is None and retry_after and not _daily_quota(text):
            resets_at = time.time() + retry_after
        return Outcome("quota", status, retry_after, resets_at, text)
    if status == 429:
        return Outcome("rate_limit", status, retry_after or parse_retry_after(None, text), text=text)
    if status in (403, 404) and "model" in low and any(m in low for m in _MODEL_MARKERS):
        return Outcome("model", status, text=text)
    if status == 401 or (status == 403 and any(m in low for m in _KEY_REFUSED_MARKERS)):
        return Outcome("auth", status, text=text)
    if status == 403:
        # A policy, region or verification refusal: this request fails, the
        # key stays usable for every other model and conversation.
        return Outcome("other", status, text=text)
    if any(type(e).__name__ == "AuthNeedsReauthError" for e in chain):
        return Outcome("auth", status, text=text)
    if status is not None and 500 <= status < 600:
        return Outcome("server", status, retry_after, text=text)
    if status is None:
        if isinstance(exc, LLMError):
            reason = exc.reason
        else:
            reason, _ = classify_error(exc, error_text=getattr(exc, "error_text", "") or "")
        if reason == ErrorReason.RATE_LIMIT:
            if "overloaded" in low:
                return Outcome("server", None, retry_after, text=text)
            return Outcome("rate_limit", None, retry_after or parse_retry_after(None, text), text=text)
        if reason == ErrorReason.AUTHENTICATION:
            return Outcome("auth", None, text=text)
        if reason == ErrorReason.PROVIDER_INTERNAL:
            return Outcome("server", None, retry_after, text=text)
        if reason == ErrorReason.TRANSPORT:
            return Outcome("network", None, text=text)
    return Outcome("other", status, text=text)


def _quota_until(provider: str, cred: Credential, outcome: Outcome) -> int:
    if outcome.resets_at:
        return int(outcome.resets_at * 1000)
    with contextlib.suppress(Exception):
        from openprogram.models.providers.usage_port import exhausted_limit
        limit = exhausted_limit(provider, cred.id)
        if limit is not None and limit.resets_at:
            return int(limit.resets_at * 1000)
    return _now_ms() + QUOTA_HOLD_MS


_REASON_TEXT = {
    "rate_limit": "hit a rate limit", "quota": "used up its quota",
    "auth": "was refused", "model": "cannot use this model",
    "server": "returned a server error", "network": "was unreachable",
}

_MESH_METADATA_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::/32"),
)
_STATUS_IN_MSG_RE = re.compile(r"\b(401|402|403|429|500|502|503|504|529)\b")


def _is_verified_mesh_inference_url(dep: Any, base_url: str) -> bool:
    """Allow pinned peer mesh inference URLs while failing closed on metadata/DNS tricks."""
    from openprogram.host.security.url_policy import URLPolicyError, resolve_all

    dep_id = str(getattr(dep, "deployment_id", "") or "")
    secret_name = str(getattr(dep, "secret_name", "") or "")
    if not (dep_id.startswith("mesh_inf_") and secret_name.startswith("MESH_INF_TOK_")):
        return False
    parsed = urlsplit(str(base_url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip("[]").lower()
    if not host:
        return False
    decoded_path = unquote(parsed.path)
    if ".." in decoded_path.split("/") or "\\" in decoded_path or "\x00" in decoded_path:
        return False

    def _bad_addr(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        canon = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None else addr
        return bool(canon.is_unspecified or canon.is_multicast or any(canon in net for net in _MESH_METADATA_NETS))

    try:
        ip_lit = ipaddress.ip_address(host)
    except ValueError:
        ip_lit = None

    is_loopback = (
        (ip_lit is not None and ip_lit.is_loopback)
        or host in {"localhost"}
        or host.endswith(".localhost")
    )
    if ip_lit is not None:
        if _bad_addr(ip_lit):
            return False
        if not ip_lit.is_loopback and not (
            parsed.path.startswith("/api/mesh/inference/proxy/")
            or parsed.path.startswith("/api/mesh/nodes/")
        ):
            return False
        return True

    if not is_loopback:
        if not (
            parsed.path.startswith("/api/mesh/inference/proxy/")
            or parsed.path.startswith("/api/mesh/nodes/")
        ):
            return False
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            answers = resolve_all(host, port)
            addrs = [ipaddress.ip_address(str(item[4][0]).split("%", 1)[0]) for item in answers]
        except (URLPolicyError, ValueError, OSError):
            return False
        if not addrs or any(_bad_addr(addr) for addr in addrs):
            return False
    return True


def _classify_stream_error_event(final: Any) -> Outcome:
    """Classify a yielded ``EventError`` payload into a credential failover ``Outcome``."""
    from openprogram.models.providers.failures.errors import (
        ErrorReason,
        LLMError,
        is_quota_spent,
    )

    err_msg = str(getattr(final, "error_message", "") or "")
    low = err_msg.lower()
    status = getattr(final, "error_http_status", None)
    if not (isinstance(status, int) and not isinstance(status, bool)):
        m = _STATUS_IN_MSG_RE.search(err_msg)
        status = int(m.group(1)) if m else None
    retry_after = getattr(final, "error_retry_after_s", None)
    if not (isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool)):
        retry_after = None

    cred_or_quota_issue = (
        status in (401, 402, 403)
        or is_quota_spent(low)
        or any(marker in low for marker in _KEY_REFUSED_MARKERS)
        or any(marker in low for marker in _MODEL_MARKERS)
    )
    if getattr(final, "error_retryable", None) is False and not cred_or_quota_issue:
        return Outcome("other", status, text=err_msg)

    reason = ErrorReason.UNKNOWN
    if status == 429 or "rate limit" in low or "too many requests" in low:
        reason = ErrorReason.RATE_LIMIT
    elif status in (500, 502, 503, 504, 529) or "overloaded" in low or "service unavailable" in low:
        reason = ErrorReason.PROVIDER_INTERNAL
    elif any(tok in low for tok in ("connection", "timeout", "unreachable", "econnreset", "refused")):
        reason = ErrorReason.TRANSPORT
    elif status in (401, 403) or "unauthorized" in low or "invalid api key" in low:
        reason = ErrorReason.AUTHENTICATION

    synthetic = LLMError(
        message=err_msg,
        reason=reason,
        retryable=bool(getattr(final, "error_retryable", False)),
        http_status=status,
        retry_after_s=float(retry_after) if retry_after is not None else None,
    )
    return classify(synthetic)


def _kind_of(event: Any) -> Optional[str]:
    return event.get("type") if isinstance(event, dict) else getattr(event, "type", None)


def _final_of(event: Any):
    kind = _kind_of(event)
    if kind == "done":
        return event.get("message") if isinstance(event, dict) else getattr(event, "message", None)
    if kind == "error":
        return event.get("error") if isinstance(event, dict) else getattr(event, "error", None)
    return None


def _governed() -> bool:
    try:
        from openprogram.models.providers.streaming.budget import provider_retry_attempts
        return provider_retry_attempts(2) == 1
    except Exception:
        return False


def _notice(attempt: int, reason: str, text: str, delay_ms: int = 0, credential: Optional[dict] = None):
    from openprogram.models.providers.types import EventRetry
    return EventRetry(attempt=attempt, reason=reason, error=text, delay_ms=delay_ms,
                      credential=credential)


def _choose_with_import_revival(
    provider: str,
    model_id: str = "",
    *,
    session_id: str = "",
    exclude: frozenset = frozenset(),
    effort: str = "",
) -> Credential:
    """Choose a credential, reviving externally renewed ``import`` files once on exhaustion."""
    try:
        return choose(
            provider,
            model_id,
            session_id=session_id,
            exclude=exclude,
            effort=effort,
        )
    except NoUsableCredential:
        pool = get_store().get(provider)
        has_stale_import = any(
            c.enabled and c.kind == "import" and c.status == "needs_login" and c.id not in exclude
            for c in pool.credentials
        )
        if not has_stale_import:
            raise
        from openprogram.models.auth.credential_provider import get_provider_config

        cfg = get_provider_config(provider)
        if cfg.reread_login is not None:
            with contextlib.suppress(Exception):
                cfg.reread_login()
        return choose(
            provider,
            model_id,
            session_id=session_id,
            exclude=exclude,
            effort=effort,
        )


def with_credential(model: Any, opts: Any,
                    attempt: Callable[[Any], AsyncIterator[Any]]) -> AsyncIterator[Any]:
    """Send one request through the provider's credentials (module docstring).

    ``attempt(opts)`` starts the adapter with ``opts.api_key`` and
    ``opts.credential`` (a ``selection.Lease``) set to the chosen credential.
    All disk, SQLite, file-lock, and refresh operations run off the event loop
    once the caller iterates. A provider with no credential at all (a local
    server, a cloud credential chain) is passed through unchanged."""
    check_dispatch(getattr(opts, "signal", None))
    if getattr(opts, "credential", None) is not None:
        return attempt(opts)

    provider = canonical_provider(getattr(model, "provider", "") or "")
    model_id = getattr(model, "id", "") or ""

    async def _dispatch() -> AsyncIterator[Any]:
        from openprogram.models.auth.tenant_resolver import TenantByokPolicyError, resolve_tenant_pool
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError
        from openprogram.models.providers.usage_port import call_context
        from ..streams.event_stream import close_stream

        ctx = call_context()
        org_id = getattr(ctx, "org_id", None) if ctx is not None else None
        ws_id = (getattr(ctx, "workspace_id", None) or getattr(ctx, "tenant_id", None)) if ctx is not None else None
        if org_id or ws_id:
            try:
                deps, byok_only = await asyncio.to_thread(
                    resolve_tenant_pool, provider, org_id=org_id, workspace_id=ws_id
                )
            except TenantByokPolicyError as err:
                raise LLMError(
                    message=str(err),
                    reason=ErrorReason.AUTHENTICATION,
                    retryable=False,
                    provider=provider,
                    model=model_id,
                ) from err
            if deps or byok_only:
                tenant_events = _TenantPoolRun(
                    provider,
                    model,
                    model_id,
                    opts,
                    attempt,
                    org_id=org_id,
                    workspace_id=ws_id,
                    byok_only=byok_only,
                ).events()
                tenant_exhausted = False
                try:
                    async for ev in tenant_events:
                        yield ev
                    tenant_exhausted = True
                finally:
                    if not tenant_exhausted:
                        await close_stream(tenant_events)
                return

        run = _Run(provider, model, model_id, opts, attempt, defer_init=True)
        has_pool_creds = await asyncio.to_thread(run._init_sync)
        check_dispatch(getattr(opts, "signal", None))
        target_events = run.events() if has_pool_creds else attempt(opts)
        target_exhausted = False
        try:
            async for ev in target_events:
                yield ev
            target_exhausted = True
        finally:
            if not target_exhausted:
                await close_stream(target_events)

    return _dispatch()


def ensure_not_blocked_by_byok_only(model: Any, opts: Any) -> None:
    """Reject pre-supplied platform API keys when the active tenant mandates ``byok_only``."""
    if getattr(opts, "credential", None) is not None:
        return
    from openprogram.models.auth.tenant_resolver import TenantByokPolicyError, resolve_tenant_pool
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    from openprogram.models.providers.usage_port import call_context

    provider = canonical_provider(getattr(model, "provider", "") or "")
    model_id = getattr(model, "id", "") or ""
    ctx = call_context()
    org_id = getattr(ctx, "org_id", None) if ctx is not None else None
    ws_id = (getattr(ctx, "workspace_id", None) or getattr(ctx, "tenant_id", None)) if ctx is not None else None
    if not (org_id or ws_id):
        return
    try:
        _, byok_only = resolve_tenant_pool(provider, org_id=org_id, workspace_id=ws_id)
    except TenantByokPolicyError as err:
        raise LLMError(
            message=str(err),
            reason=ErrorReason.AUTHENTICATION,
            retryable=False,
            provider=provider,
            model=model_id,
        ) from err
    if byok_only:
        raise LLMError(
            message=f"tenant BYOK-only policy active for provider {provider!r}; caller API key override denied",
            reason=ErrorReason.AUTHENTICATION,
            retryable=False,
            provider=provider,
            model=model_id,
        )


class _TenantPoolRun:
    """Failover loop across tenant-scoped BYOK/dedicated upstream deployments."""

    def __init__(
        self,
        provider: str,
        model: Any,
        model_id: str,
        opts: Any,
        attempt: Callable[[Any], AsyncIterator[Any]],
        *,
        org_id: str | None,
        workspace_id: str | None,
        byok_only: bool,
    ) -> None:
        self.provider = provider
        self.model = model
        self.model_id = model_id
        self.opts = opts
        self.attempt = attempt
        self.org_id = org_id
        self.workspace_id = workspace_id
        self.byok_only = byok_only
        self.tried: set[str] = set()
        self.started = False
        self.notices = 0

    async def events(self):
        from openprogram.host.security.url_policy import URLPolicyError, URLTrustClass, evaluate_url
        from openprogram.models.auth.selection import MODEL_BLOCK_MS
        from openprogram.models.auth.tenant_resolver import (
            TenantByokPolicyError,
            get_deployment_rate_tracker,
            select_tenant_deployment,
        )
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError

        def _record_tenant_failure(dep_id: str, outcome: Outcome) -> None:
            now = _now_ms()
            if outcome.kind == "rate_limit":
                until = now + int((outcome.retry_after_s or 60.0) * 1000)
                tracker.record_cooldown(dep_id, until)
            elif outcome.kind == "quota":
                until = int(outcome.resets_at * 1000) if outcome.resets_at else now + QUOTA_HOLD_MS
                tracker.record_cooldown(dep_id, until)
            elif outcome.kind in {"auth", "model"}:
                tracker.record_cooldown(dep_id, now + MODEL_BLOCK_MS)
            elif outcome.kind in {"server", "network"}:
                from ..failures.circuit_breaker import get_circuit_breaker

                get_circuit_breaker().record_failure(self.provider, self.model_id)
                tracker.record_cooldown(dep_id, now + 15_000)

        tracker = get_deployment_rate_tracker()
        last_exc: BaseException | None = None
        last_error_event: Any = None
        last_cred_label: str | None = None
        last_outcome: Outcome | None = None

        while True:
            try:
                resolved = await asyncio.to_thread(
                    select_tenant_deployment,
                    self.provider,
                    org_id=self.org_id,
                    workspace_id=self.workspace_id,
                    exclude=frozenset(self.tried),
                )
            except TenantByokPolicyError as err:
                raise LLMError(
                    message=str(err),
                    reason=ErrorReason.AUTHENTICATION,
                    retryable=False,
                    provider=self.provider,
                    model=self.model_id,
                ) from err

            if resolved is None:
                if not self.byok_only and not self.started:
                    fallback_run = _Run(
                        self.provider, self.model, self.model_id, self.opts, self.attempt, defer_init=True
                    )
                    if await asyncio.to_thread(fallback_run._init_sync):
                        from ..streams.event_stream import close_stream

                        run_events = fallback_run.events()
                        run_exhausted = False
                        try:
                            async for event in run_events:
                                yield event
                            run_exhausted = True
                        finally:
                            if not run_exhausted:
                                await close_stream(run_events)
                        return
                if last_error_event is not None and last_exc is None:
                    yield last_error_event
                    return
                if last_exc is not None:
                    raise last_exc
                raise LLMError(
                    message=f"no usable tenant credential for provider {self.provider!r}",
                    reason=ErrorReason.AUTHENTICATION,
                    retryable=False,
                    provider=self.provider,
                    model=self.model_id,
                )

            dep = resolved.deployment
            cred = resolved.credential
            if resolved.base_url:
                mesh_url_ok = await asyncio.to_thread(_is_verified_mesh_inference_url, dep, resolved.base_url)
            else:
                mesh_url_ok = True
            if resolved.base_url and not mesh_url_ok:
                try:
                    await asyncio.to_thread(
                        evaluate_url,
                        "tenant_provider_pool",
                        "POST",
                        resolved.base_url,
                        trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
                        allowed_schemes=frozenset({"https"}),
                        allowed_methods=frozenset({"POST"}),
                    )
                except URLPolicyError as uerr:
                    self.tried.add(dep.deployment_id)
                    last_exc = LLMError(
                        message=f"tenant deployment base_url rejected by URL policy: {uerr}",
                        reason=ErrorReason.AUTHENTICATION,
                        retryable=False,
                        provider=self.provider,
                        model=self.model_id,
                    )
                    last_cred_label = cred.display_label()
                    last_outcome = None
                    continue

            if tracker.try_reserve(dep) is None:
                self.tried.add(dep.deployment_id)
                last_cred_label = cred.display_label()
                last_outcome = None
                continue

            if last_cred_label and last_outcome is not None:
                from openprogram.models.providers.types import AssistantMessage, EventStart

                self.notices += 1
                if not self.started:
                    self.started = True
                    yield EventStart(partial=AssistantMessage.empty(self.model))
                yield _notice(
                    self.notices,
                    "credential",
                    f"Switched to {cred.display_label()}: {last_cred_label} "
                    f"{_REASON_TEXT.get(last_outcome.kind, 'failed')}",
                    credential={
                        "to": cred.display_label(),
                        "from": last_cred_label,
                        "cause": last_outcome.kind,
                    },
                )

            sent_lease = await asyncio.to_thread(lease, cred)
            eff_opts = self.opts.model_copy(
                update={"api_key": sent_lease.auth_value, "credential": sent_lease}
            )
            shown = False
            progress = StreamProgress()
            failed_over = False
            check_dispatch(getattr(self.opts, "signal", None))
            inner_stream = self.attempt(eff_opts)
            inner_exhausted = False
            try:
                try:
                    async for event in inner_stream:
                        kind = progress.observe(event)
                        final = _final_of(event)
                        if kind == "start":
                            if self.started:
                                continue
                            self.started = True
                        elif kind not in {"retry", "error"}:
                            shown = True
                        if (kind == "error" and final is not None and not shown
                                and not progress.irreversible and not _cancelled(self.opts)):
                            outcome = _classify_stream_error_event(final)
                            if outcome.kind in {"rate_limit", "quota", "auth", "model", "server", "network"}:
                                _record_tenant_failure(dep.deployment_id, outcome)
                                self.tried.add(dep.deployment_id)
                                last_error_event = event
                                last_exc = None
                                last_cred_label = cred.display_label()
                                last_outcome = outcome
                                failed_over = True
                                break
                        if final is not None:
                            try:
                                final.credential_id = sent_lease.credential_id
                                final.billing_mode = resolved.billing_mode
                                final.markup_bps = int(resolved.markup_bps)
                            except (AttributeError, ValueError):
                                pass
                            if kind == "done":
                                from ..failures.circuit_breaker import get_circuit_breaker

                                get_circuit_breaker().record_success(self.provider, self.model_id)
                                tracker.clear_cooldown(dep.deployment_id)
                                u = getattr(final, "usage", None)
                                if u is not None:
                                    toks = int(getattr(u, "total_tokens", 0) or 0) or (
                                        int(getattr(u, "input", 0) or 0)
                                        + int(getattr(u, "output", 0) or 0)
                                        + int(getattr(u, "cache_read", 0) or 0)
                                        + int(getattr(u, "cache_write", 0) or 0)
                                    )
                                    if toks > 0:
                                        tracker.record_tokens(dep.deployment_id, toks)
                        yield event
                    else:
                        inner_exhausted = True
                finally:
                    if not inner_exhausted:
                        from ..streams.event_stream import close_stream

                        await close_stream(inner_stream)
                if not failed_over:
                    return
            except Exception as exc:
                if _cancelled(self.opts) or shown or progress.irreversible or getattr(exc, "replay_blocked", False):
                    raise
                outcome = classify(exc)
                if outcome.kind in {"rate_limit", "quota", "auth", "model", "server", "network"}:
                    _record_tenant_failure(dep.deployment_id, outcome)
                else:
                    raise
                self.tried.add(dep.deployment_id)
                last_exc = exc
                last_error_event = None
                last_cred_label = cred.display_label()
                last_outcome = outcome


class _Run:
    """One request through a provider's credentials."""

    def __init__(
        self,
        provider: str,
        model: Any,
        model_id: str,
        opts: Any,
        attempt,
        *,
        defer_init: bool = False,
    ) -> None:
        self.provider = provider
        self.model = model
        self.model_id = model_id
        self.opts = opts
        self.attempt = attempt
        self.session = ""
        self.outside: frozenset = frozenset()
        self.tried: set[str] = set()
        # the reasoning level asked for, and the refusal of it a sign-in
        # sent last (held_accounts: no fault of the request)
        reasoning = getattr(opts, "reasoning", None)
        self.effort = str(getattr(reasoning, "value", reasoning) or "")
        self.effort_refusal: Optional[tuple[Credential, list[str], str]] = None
        self.notices = 0
        # One wait per request; a hold that grew while it was waited for is
        # waited out within the same allowance.
        self.waited = False
        self.waited_ms = 0
        self.sent_at_ms = 0
        # A sign-in that could not be renewed for the network or the token
        # endpoint, which says nothing about the sign-in itself.
        self.refresh_failure: Optional[tuple[Credential, BaseException]] = None
        self.started = False
        self.pending: Optional[NoUsableCredential] = None
        self.first: Optional[Credential] = None
        self.cred = self.lease = self.inner = None
        self._initialized = False
        if not defer_init:
            self._init_sync()

    def _init_sync(self) -> bool:
        """Select the initial credential off the event loop; return False when pool is empty."""
        if self._initialized:
            return True
        pool = get_store().get(self.provider)
        if not pool.credentials:
            return False
        self.session = conversation_of(getattr(self.opts, "session_id", None))
        # A request moved here along its keys uses those keys and no other.
        only = getattr(self.opts, "only_credentials", None)
        self.outside = (
            frozenset(c.id for c in pool.credentials if c.id not in only)
            if only
            else frozenset()
        )
        self.tried = set(self.outside)
        self._initialized = True
        try:
            self.first = _choose_with_import_revival(
                self.provider,
                self.model_id,
                session_id=self.session,
                exclude=self.outside,
                effort=self.effort,
            )
        except NoUsableCredential as none:
            if none.wait_ms is None or none.wait_ms > WAIT_FOR_RECOVERY_MS:
                raise _llm_error(self.provider, self.model, none) from none
            self.pending = none
        return True

    def _choose(self, first: Optional[Credential] = None) -> Credential:
        """The next credential, ready to send (``first`` when given, already
        chosen). One whose sign-in cannot be refreshed now is marked (when
        the refusal says so) and passed over."""
        from openprogram.models.auth.credential_provider import get_credential_provider
        from openprogram.models.auth.types import (
            AuthError,
            AuthNeedsReauthError,
            AuthReadOnlyError,
        )
        while True:
            cred = first or _choose_with_import_revival(
                self.provider,
                self.model_id,
                session_id=self.session,
                exclude=frozenset(self.tried),
                effort=self.effort,
            )
            first = None
            if self.effort_refusal is not None and not _takes(self.provider, cred, self.model_id, self.effort):
                # none left that may take the level: the caller is told so,
                # the level never lowered behind its back (magpie effortError)
                raise self._effort_error()
            try:
                return get_credential_provider().prepare(cred)
            except AuthError as err:
                if isinstance(err, (AuthNeedsReauthError, AuthReadOnlyError)):
                    mark(self.provider, cred.id, "needs_login", message=str(err))
                self._note_refresh_failure(cred, err)
                self.tried.add(cred.id)
            except TimeoutError as err:
                # Another process held the refresh lock for its whole timeout.
                self.refresh_failure = (cred, err)
                self.tried.add(cred.id)

    def _note_refresh_failure(self, cred: Credential, err: BaseException) -> bool:
        from openprogram.models.auth.credential_provider import is_transient_refresh_failure
        if not is_transient_refresh_failure(err):
            return False
        self.refresh_failure = (cred, err)
        return True

    def _refresh_error(self, cred: Credential, err: BaseException):
        """The network failure a request ends with when only its sign-in's
        renewal stood in the way; the stream's re-send tries it again."""
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError
        # Shown on the retry row and the error card, as ``last_error`` is.
        said = without_secrets(cred, str(err)) or type(err).__name__
        return LLMError(
            message=f"The {self.provider} sign-in {cred.display_label()} could not be renewed: {said}",
            # The lock was already waited for longer than a refresh takes.
            reason=ErrorReason.TRANSPORT, retryable=not isinstance(err, TimeoutError),
            provider=self.provider, model=self.model_id, cause=err)

    async def _start_async(self, cred: Credential):
        sent = await asyncio.to_thread(lease, cred)
        opts = self.opts.model_copy(update={"api_key": sent.auth_value, "credential": sent})
        self.waited = self.waited_ms > 0
        self.sent_at_ms = _now_ms()
        check_dispatch(getattr(opts, "signal", None))
        return sent, self.attempt(opts)

    def _show(self, notice):
        """The events that put ``notice`` on the reply (a ``start`` first
        when nothing has started it)."""
        from openprogram.models.providers.types import AssistantMessage, EventStart
        out = []
        if not self.started:
            self.started = True
            out.append(EventStart(partial=AssistantMessage.empty(self.model)))
        out.append(notice)
        return out

    async def _wait_for(self, none: NoUsableCredential):
        """Wait, with a notice, for the credential back soonest."""
        self.waited_ms += max(1, none.wait_ms)
        seconds = max(1, round(none.wait_ms / 1000))
        self.notices += 1
        for event in self._show(_notice(self.notices, "credential_wait",
                                        f"Waiting for {none.wait_label}, back in {seconds} s",
                                        int(none.wait_ms), {"to": none.wait_label})):
            yield event
        # A little past the time, so the clock has surely passed it.
        from ..http_transport.deadline import remaining
        from ..streams.stream_retry import ProviderStreamError, _sleep_unless_aborted

        wait_s = (none.wait_ms + 50) / 1000
        left = remaining()
        if left is not None and left <= wait_s:
            raise ProviderStreamError("credential unavailable before deadline", retryable=False)
        await _sleep_unless_aborted(wait_s, getattr(getattr(self.opts, "signal", None), "is_set", None))
        self.tried = set(self.outside)
        self.refresh_failure = None

    async def _pick_after(self, failed: Optional[Credential], outcome: Optional[Outcome],
                          first: Optional[Credential] = None):
        """Yield notices, then ``("cred", credential)`` for the next one to
        try; waits once for one back within a minute, else raises the error
        that lists every credential's state."""
        if failed is not None:
            self.tried.add(failed.id)
        while True:
            try:
                cred = await asyncio.to_thread(self._choose, first)
                break
            except NoUsableCredential as none:
                if self.effort_refusal is not None:
                    raise self._effort_error() from none
                if none.wait_ms is not None and not self.waited \
                        and none.wait_ms <= WAIT_FOR_RECOVERY_MS - self.waited_ms:
                    async for event in self._wait_for(none):
                        yield event
                    first = None
                    continue
                if self.refresh_failure is not None:
                    raise self._refresh_error(*self.refresh_failure) from self.refresh_failure[1]
                raise _llm_error(self.provider, self.model, none) from none
        if failed is not None and outcome is not None and cred.id != failed.id:
            self.notices += 1
            for event in self._show(_notice(
                    self.notices, "credential",
                    f"Switched to {cred.display_label()}: {failed.display_label()} "
                    f"{_REASON_TEXT.get(outcome.kind, 'failed')}",
                    credential={"to": cred.display_label(), "from": failed.display_label(),
                                "cause": outcome.kind})):
                yield event
        yield ("cred", cred)

    async def _switch(self, failed: Optional[Credential], outcome: Optional[Outcome],
                      first: Optional[Credential] = None):
        chosen = None
        async for item in self._pick_after(failed, outcome, first):
            if isinstance(item, tuple) and item and item[0] == "cred":
                chosen = item[1]
            else:
                yield item
        self.cred = chosen
        self.lease, self.inner = await self._start_async(chosen)

    async def events(self):
        if not self._initialized:
            await asyncio.to_thread(self._init_sync)
        if self.pending is not None:
            none, self.pending = self.pending, None
            async for event in self._wait_for(none):
                yield event
            async for event in self._switch(None, None):
                yield event
        elif self.first is not None:
            first, self.first = self.first, None
            async for event in self._switch(None, None, first):
                yield event
        # The two second chances on one credential are counted apart, so a
        # short-429 retry does not use up the refresh a 401 after it gets.
        rate_retry_used = refresh_used = False
        server_tries = 0
        governed = _governed()
        while True:
            cred, lease, inner = self.cred, self.lease, self.inner
            shown = False
            inner_exhausted = False
            progress = StreamProgress()
            try:
                try:
                    async for event in inner:
                        kind = progress.observe(event)
                        if kind == "start":
                            if self.started:
                                continue
                            self.started = True
                        elif kind != "retry":
                            shown = True
                        final = _final_of(event)
                        if final is not None:
                            try:
                                final.credential_id = lease.credential_id
                            except (AttributeError, ValueError):
                                pass
                            if kind == "done":
                                from ..failures.circuit_breaker import get_circuit_breaker
                                get_circuit_breaker().record_success(self.provider, self.model_id)
                                await asyncio.to_thread(succeeded, self.provider, cred.id)
                        yield event
                    else:
                        inner_exhausted = True
                finally:
                    if not inner_exhausted:
                        from ..streams.event_stream import close_stream

                        await close_stream(inner)
                return
            except Exception as exc:
                if _cancelled(self.opts) or getattr(exc, "replay_blocked", False):
                    raise
                outcome = classify(exc)
                action = await asyncio.to_thread(self._settle, cred, outcome,
                                                 rate_retry_used, refresh_used)
                # After the reply has shown something the failure is the
                # caller's; the state recorded above makes the next turn switch.
                if action == "raise" or shown or progress.irreversible:
                    if action == "server":
                        # The tries spent here count against the re-send's.
                        with contextlib.suppress(AttributeError):
                            exc.server_retries = server_tries  # type: ignore[attr-defined]
                    raise
                if action == "same":
                    rate_retry_used = True
                    from ..http_transport.deadline import expired, remaining
                    from ..streams.stream_retry import _sleep_unless_aborted
                    wait_s = outcome.retry_after_s or 0.0
                    left = remaining()
                    if expired() or (left is not None and left <= wait_s):
                        raise
                    await _sleep_unless_aborted(wait_s, lambda: _cancelled(self.opts))
                    self.lease, self.inner = await self._start_async(cred)
                elif action == "refreshed":
                    refresh_used = True
                    from openprogram.models.auth.credential_provider import get_credential_provider

                    def _prepare_refreshed(current_cred: Credential) -> Credential:
                        fresh_row = get_store().find(self.provider, current_cred.id) or current_cred
                        return get_credential_provider().prepare(fresh_row)

                    self.cred = await asyncio.to_thread(_prepare_refreshed, cred)
                    self.lease, self.inner = await self._start_async(self.cred)
                elif action == "server":
                    if governed or server_tries >= SERVER_RETRIES or getattr(exc, "transport_exhausted", False):
                        raise
                    from ..http_transport.deadline import expired, remaining
                    from ..streams.stream_retry import _sleep_unless_aborted, stream_backoff_seconds
                    server_tries += 1
                    wait_s = min(8.0, stream_backoff_seconds(server_tries - 1))
                    left = remaining()
                    if expired() or (left is not None and left <= wait_s):
                        raise
                    await _sleep_unless_aborted(wait_s, lambda: _cancelled(self.opts))
                    self.lease, self.inner = await self._start_async(cred)
                else:  # next
                    rate_retry_used = refresh_used = False
                    server_tries = 0
                    try:
                        async for event in self._switch(cred, outcome):
                            yield event
                    except Exception as err:
                        raise err from exc

    def _effort_refused(self, cred: Credential, outcome: Outcome) -> Optional[list[str]]:
        """The levels a sign-in's 400 says it takes, when it turned the level
        asked for away; ``None`` for any other failure."""
        from openprogram.models.auth.held_accounts import effort_refused, is_account
        if not self.effort or outcome.status != 400 or not is_account(cred.kind):
            return None
        takes, refused = effort_refused(outcome.text, self.effort)
        return takes if refused else None

    def _effort_error(self):
        from openprogram.models.auth.held_accounts import effort_error
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError
        cred, takes, vendor = self.effort_refusal or (None, [], "")
        label = cred.display_label() if cred is not None else self.provider
        return LLMError(message=effort_error(label, self.effort, self.model_id, takes, vendor.strip()[:500]),
                        reason=ErrorReason.INVALID_REQUEST, retryable=False, provider=self.provider,
                        model=self.model_id)

    def _settle(self, cred: Credential, outcome: Outcome, rate_retry_used: bool = False,
                refresh_used: bool = False) -> str:
        """Record what ``outcome`` says about ``cred`` and name what comes next:
        ``same`` / ``refreshed`` (send again on it), ``server`` (back off and
        send again), ``next`` (another credential), ``raise``."""
        provider = self.provider
        refused = self._effort_refused(cred, outcome)
        if refused is not None:
            # the plan's, not the request's: remembered for an hour, the
            # credential not cooled down, the next one asked (magpie #520)
            from openprogram.models.auth.held_accounts import note_effort_refused
            note_effort_refused(provider, cred.id, self.model_id, self.effort, refused)
            self.effort_refusal = (cred, refused, outcome.text)
            return "next"
        if outcome.kind == "rate_limit":
            if outcome.retry_after_s is not None and outcome.retry_after_s <= SHORT_RETRY_AFTER_S \
                    and not rate_retry_used:
                return "same"
            asked = outcome.retry_after_s
            hold_ms = int(asked * 1000) if asked is not None and math.isfinite(asked) and asked > 0 else None
            rate_limited(provider, cred.id, sent_at_ms=self.sent_at_ms, hold_ms=hold_ms, message=outcome.text)
            return "next"
        if outcome.kind == "quota":
            mark(provider, cred.id, "quota", until_ms=_quota_until(provider, cred, outcome),
                 code="quota", message=outcome.text)
            return "next"
        if outcome.kind == "auth":
            if provider == "github-copilot" and not refresh_used:
                try:
                    from openprogram.models.providers.adapters.github_copilot.auth_adapter import (
                        refresh_session_token,
                    )
                    refreshed = refresh_session_token(cred)
                    if refreshed.payload.auth_value and refreshed.payload.auth_value != cred.payload.auth_value:
                        return "refreshed"
                except Exception:
                    _log.info("%s: session token refresh after a refusal failed", provider, exc_info=True)
            elif cred.kind in ("oauth", "device_code") and not cred.read_only and not refresh_used:
                try:
                    from openprogram.models.auth.credential_provider import get_credential_provider
                    refreshed = get_credential_provider().force_refresh_sync(cred)
                    if refreshed.payload.auth_value and refreshed.payload.auth_value != cred.payload.auth_value:
                        return "refreshed"
                except Exception as err:
                    _log.info("%s: refresh after a refusal failed", provider, exc_info=True)
                    if self._note_refresh_failure(cred, err):
                        return "next"
            elif cred.kind == "import" and provider == "gemini-subscription" and not refresh_used:
                try:
                    from openprogram.models.providers.adapters.google_gemini_cli.auth_adapter import (
                        refresh_delegated_login,
                    )
                    refreshed = refresh_delegated_login(cred)
                    if refreshed.payload.auth_value and refreshed.payload.auth_value != cred.payload.auth_value:
                        return "refreshed"
                except Exception:
                    _log.info("%s: delegated refresh after a refusal failed", provider, exc_info=True)
            status = "invalid_key" if cred.kind in ("api_key", "credential_process") else "needs_login"
            mark(provider, cred.id, status, code=status, message=outcome.text)
            return "next"
        if outcome.kind == "model" and self.model_id:
            block_model(provider, cred.id, self.model_id, message=outcome.text)
            return "next"
        if outcome.kind == "server":
            from ..failures.circuit_breaker import get_circuit_breaker
            get_circuit_breaker().record_failure(provider, self.model_id)
            return "server"
        return "raise"


def _cancelled(opts: Any) -> bool:
    signal = getattr(opts, "signal", None)
    return bool(signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set())


_WAITING = ("cooling", "quota", "model_blocked")


def _takes(provider: str, cred: Credential, model: str, effort: str) -> bool:
    from openprogram.models.auth.held_accounts import is_account, takes_effort
    return not is_account(cred.kind) or takes_effort(provider, cred.id, model, effort)


def _llm_error(provider: str, model: Any, none: NoUsableCredential):
    """The error a request ends with when no credential can be used."""
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    if none.pinned_id:
        # The pinned row decides: a wait is a limit, a refusal is the key's,
        # and a key turned off or removed is a setting to change, not a
        # failed sign-in.
        pin = next((r for r in none.rows if r["id"] == none.pinned_id), None)
        if pin is None or pin["state"] == "off":
            reason = ErrorReason.INVALID_REQUEST
        elif pin["state"] in _WAITING:
            reason = ErrorReason.RATE_LIMIT
        else:
            reason = ErrorReason.AUTHENTICATION
    else:
        waiting = any(r["state"] in _WAITING for r in none.rows)
        reason = ErrorReason.RATE_LIMIT if waiting else ErrorReason.AUTHENTICATION
    err = LLMError(message=str(none), reason=reason, retryable=False, provider=provider,
                   model=getattr(model, "id", None))
    with contextlib.suppress(Exception):
        err.failure = {"cause": "credentials_unavailable", "http_status": None, "provider": provider,
                       "limit": None, "resets_at": None, "account": None, "other_limits": [],
                       "credentials": none.rows, "pinned": none.pinned_id or None}
    return err


def unavailable_error(provider: str, model: Any, none: NoUsableCredential):
    return _llm_error(provider, model, none)


__all__ = [
    "COOLDOWN_BASE_MS", "COOLDOWN_MAX_MS", "Outcome", "SERVER_RETRIES", "SHORT_RETRY_AFTER_S",
    "WAIT_FOR_RECOVERY_MS", "classify", "unavailable_error", "with_credential",
]
