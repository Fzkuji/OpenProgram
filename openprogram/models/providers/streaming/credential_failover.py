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
                            key. Otherwise the model is held on that key until
                            the provider's reset, else 60 s doubling per repeat
                            up to 15 min, and the next key is tried. Requests
                            refused together count as one
                            (``selection.rate_limited``)
402 / spent quota           held until the quota reader's reset, else 24 h (a
                            passing check clears it); next one
either, for the account     the whole key is held, not only the model, when the
                            refusal says so (``errors.limit_covers_account``)
a refused key or sign-in    (401, a 400 or 403 that names it) a sign-in is
                            refreshed once and retried; a refused refresh marks
                            it ``needs_login``, a key ``invalid_key``; next one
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
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Optional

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
from ..failures.errors import (
    ErrorReason,
    LLMError,
    _chain,
    _status_of,
    _text_of,
    classify_error,
    limit_covers_account,
    parse_retry_after,
    quota_resets_at,
    read_failure,
)
from ..streams.progress import StreamProgress
from ..streams.stream_retry import ProviderStreamError, check_dispatch

_log = logging.getLogger(__name__)

SHORT_RETRY_AFTER_S = 5.0
WAIT_FOR_RECOVERY_MS = 60_000
# Cap single-provider cooldown waits when ``stream_with_failover`` has a ready
# fallback candidate so 429 cooldowns hand off immediately instead of stalling 60 s.
FALLBACK_WAIT_FOR_RECOVERY_MS = int(SHORT_RETRY_AFTER_S * 1000)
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


#: What an entry of ``failures/errors.py`` says about the credential, where it says more than its reason.
_BY_ENTRY = {"quota": "quota", "model": "model", "unknown_model": "model", "overloaded": "server"}
_BY_REASON = {ErrorReason.RATE_LIMIT: "rate_limit", ErrorReason.AUTHENTICATION: "auth",
              ErrorReason.PROVIDER_INTERNAL: "server", ErrorReason.TRANSPORT: "network"}


def classify(exc: BaseException) -> Outcome:
    """What a failed request says about the credential that sent it. A refusal
    for the region, the address, the content or the request itself is ``other``:
    the request fails and the key stays usable."""
    chain = _chain(exc)
    entry = read_failure(exc)
    reason = classify_error(exc)[0]
    if reason is ErrorReason.UNKNOWN:
        reason = entry.reason
    kind = _BY_ENTRY.get(entry.name) or _BY_REASON.get(reason, "other")
    text = _text_of(chain)
    retry_after = next((float(e.retry_after_s) for e in chain
                        if isinstance(getattr(e, "retry_after_s", None), (int, float))), None)
    if retry_after is None:
        waits = (parse_retry_after(getattr(getattr(e, "response", None), "headers", None)) for e in chain)
        retry_after = next((wait for wait in waits if wait is not None), None)
    if kind == "rate_limit" and not retry_after:
        retry_after = parse_retry_after(None, text)
    resets_at = quota_resets_at(text, time.time(), retry_after) if kind == "quota" else None
    return Outcome(kind, _status_of(chain, text), retry_after, resets_at, text)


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
        from ..streams.event_stream import close_stream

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

    def _recovery_wait_budget_ms(self) -> int:
        """Maximum cooldown wait before raising so caller failover can switch models."""
        if getattr(self.opts, "has_fallback_candidates", False):
            return min(WAIT_FOR_RECOVERY_MS, FALLBACK_WAIT_FOR_RECOVERY_MS)
        return WAIT_FOR_RECOVERY_MS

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
            if none.wait_ms is None or none.wait_ms > self._recovery_wait_budget_ms():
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
                    mark(self.provider, cred.id, "needs_login", message=str(err), message_zh=err.zh)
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
        from ..streams.stream_retry import _sleep_unless_aborted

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
                wait_budget_ms = self._recovery_wait_budget_ms()
                if none.wait_ms is not None and not self.waited \
                        and none.wait_ms <= wait_budget_ms - self.waited_ms:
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
        cred, takes, vendor = self.effort_refusal or (None, [], "")
        label = cred.display_label() if cred is not None else self.provider
        message, zh = effort_error(label, self.effort, self.model_id, takes, vendor.strip()[:500])
        return LLMError(message=message, zh=zh,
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
            rate_limited(provider, cred.id, sent_at_ms=self.sent_at_ms, hold_ms=hold_ms, message=outcome.text,
                         model="" if limit_covers_account(outcome.text, outcome.status, self.model_id) else self.model_id)
            return "next"
        if outcome.kind == "quota":
            until = _quota_until(provider, cred, outcome)
            if self.model_id and not limit_covers_account(outcome.text, outcome.status, self.model_id):
                block_model(provider, cred.id, self.model_id, until_ms=until, code="quota", message=outcome.text)
            else:
                mark(provider, cred.id, "quota", until_ms=until, code="quota", message=outcome.text)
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


_WAITING = ("cooling", "quota", "no_credit", "model_blocked", "model_held")


def _takes(provider: str, cred: Credential, model: str, effort: str) -> bool:
    from openprogram.models.auth.held_accounts import is_account, takes_effort
    return not is_account(cred.kind) or takes_effort(provider, cred.id, model, effort)


def _llm_error(provider: str, model: Any, none: NoUsableCredential):
    """The error a request ends with when no credential can be used."""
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
    if none.wait_ms is not None and none.wait_ms > 0:
        with contextlib.suppress(Exception):
            err.retry_after_s = none.wait_ms / 1000.0
    with contextlib.suppress(Exception):
        err.failure = {"cause": "credentials_unavailable", "http_status": None, "provider": provider,
                       "limit": None, "resets_at": None, "account": None, "other_limits": [],
                       "credentials": none.rows, "pinned": none.pinned_id or None,
                       "message": str(none), "message_zh": none.zh or str(none)}
    return err


def unavailable_error(provider: str, model: Any, none: NoUsableCredential):
    return _llm_error(provider, model, none)


__all__ = [
    "COOLDOWN_BASE_MS", "COOLDOWN_MAX_MS", "FALLBACK_WAIT_FOR_RECOVERY_MS", "Outcome",
    "SERVER_RETRIES", "SHORT_RETRY_AFTER_S",
    "WAIT_FOR_RECOVERY_MS", "classify", "unavailable_error", "with_credential",
]
