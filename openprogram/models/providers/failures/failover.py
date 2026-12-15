"""Provider/model failover classification.

Decides whether an LLM-call failure is worth retrying on a *different*
provider/model (rather than the same one). Mirrors OpenClaw's
``failover-matches.ts`` and hermes' fallback chain: transient capacity /
availability problems (rate limit, overload, server error, timeout,
network) are failover-worthy; request-level problems (auth, invalid
request, context overflow, content policy) would fail on any provider, so
they are not.

``failover_category`` / ``should_failover`` are a PURE classifier — they
have no opinion on *which* fallback to use. The runtime fallback chain
(:func:`resolve_fallback_models` and below) layers on top.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import logging
import os
import time
from typing import Any, Callable, Optional

from ..streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
    get_adaptive_model_router,
)
from .circuit_breaker import get_circuit_breaker
from .errors import ErrorReason, classify_error

_log = logging.getLogger(__name__)


class FailoverCategory(str, enum.Enum):
    """Why a failure might warrant trying another provider/model."""

    NONE = "none"            # request-level / permanent — failover won't help
    RATE_LIMIT = "rate_limit"
    OVERLOADED = "overloaded"
    SERVER = "server"
    TIMEOUT = "timeout"
    NETWORK = "network"


_OVERLOAD_MARKERS = (
    "overloaded",
    "at capacity",
    "high demand",
    "service unavailable",
    "service_unavailable",
)


def failover_category(
    exc: BaseException,
    *,
    http_status: Optional[int] = None,
    error_text: str = "",
) -> FailoverCategory:
    """Map a failure to a :class:`FailoverCategory`.

    Reuses :func:`errors.classify_error` for the base reason, then refines
    provider-internal failures into ``overloaded`` vs ``server`` by body
    text (an overloaded provider is the canonical failover trigger).
    """
    # Auto-extract the structured fields a ProviderStreamError carries so
    # callers don't have to thread them through (429 etc. classify right
    # even when only the exception is passed).
    if http_status is None:
        http_status = getattr(exc, "http_status", None)
    if not error_text:
        error_text = getattr(exc, "error_text", "") or ""
    reason, _ = classify_error(exc, http_status=http_status, error_text=error_text)
    msg = (str(exc) + " " + (error_text or "")).lower()

    if reason == ErrorReason.RATE_LIMIT:
        return FailoverCategory.RATE_LIMIT
    if reason == ErrorReason.PROVIDER_INTERNAL:
        if any(m in msg for m in _OVERLOAD_MARKERS):
            return FailoverCategory.OVERLOADED
        return FailoverCategory.SERVER
    if reason == ErrorReason.TIMEOUT:
        return FailoverCategory.TIMEOUT
    if reason == ErrorReason.TRANSPORT:
        return FailoverCategory.NETWORK
    if reason in (
        ErrorReason.AUTHENTICATION,
        ErrorReason.AUTHORIZATION,
        ErrorReason.INVALID_REQUEST,
        ErrorReason.CONTEXT_LENGTH,
        ErrorReason.CONTENT_POLICY,
    ):
        return FailoverCategory.NONE
    # Stream adapters carry the most precise verdict on their exception.
    # Some pre-content EOFs have no HTTP status or marker for the generic
    # taxonomy to recognize, but ``retry_stream`` has already classified
    # them as safe to replay. They are equally safe to try on a fallback
    # model; ignoring this bit made the advertised fallback chain inert for
    # Codex's common "ended before terminal response" failure.
    if getattr(exc, "retryable", None) is True:
        return FailoverCategory.NETWORK
    return FailoverCategory.NONE


def should_failover(
    exc: BaseException,
    *,
    http_status: Optional[int] = None,
    error_text: str = "",
) -> bool:
    """True when retrying on a different provider/model could plausibly help."""
    return failover_category(
        exc, http_status=http_status, error_text=error_text
    ) is not FailoverCategory.NONE


# ---------------------------------------------------------------------------
# Orchestration — try a primary model, fall back to others on a
# failover-worthy *pre-content* failure. Off by default: a spent plan
# surfaces as 429 instead of answering on another model. The Settings
# page's ``model_fallback`` block (or OPENPROGRAM_FALLBACK_MODELS, which
# overrides it) picks ``same-provider`` for up to two other enabled models
# of the same provider, or a provider/model list to cross providers.
# ---------------------------------------------------------------------------

# Event types that mean real output has begun — once any of these has been
# forwarded we are "committed" and must NOT switch models (it would dupe or
# drop tokens). A text/thinking ``*_start`` is deliberately not substantive:
# Responses providers announce an empty block before sending any delta, and a
# stream can die immediately afterwards. Treating that placeholder as output
# disabled the fallback chain exactly when it was most useful.
_CONTENT_EVENT_TYPES = frozenset({
    "text_delta", "text_end",
    "thinking_delta", "thinking_end",
    "toolcall_start", "toolcall_delta", "toolcall_end",
})


# How many implicit (same-provider) fallbacks to try. Small on purpose: a
# rate-limited provider shouldn't turn one failure into a long serial retry
# storm across every model the user enabled.
_IMPLICIT_FALLBACK_LIMIT = 2


def _same_provider_fallbacks(primary_model: Any) -> list[Any]:
    """The user's other enabled models on the SAME provider as the primary.

    Same provider = same credential the call was already using, so this can
    never route a prompt to a provider the user never configured. Order is
    ENABLED_MODELS insertion order (the user's config row order), capped at
    ``_IMPLICIT_FALLBACK_LIMIT``.
    """
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS

    prov = getattr(primary_model, "provider", "") or ""
    pid = getattr(primary_model, "id", "") or ""
    if not prov:
        return []
    out: list[Any] = []
    for m in ENABLED_MODELS.values():
        if getattr(m, "provider", "") != prov or getattr(m, "id", "") == pid:
            continue
        out.append(m)
        if len(out) >= _IMPLICIT_FALLBACK_LIMIT:
            break
    return out


def _fallback_policy() -> tuple[str, list[str]]:
    """``(mode, specs)`` from ``OPENPROGRAM_FALLBACK_MODELS`` when it is set,
    else from the ``model_fallback`` config block the Settings page writes.

    ``mode`` is ``off``, ``same-provider`` or ``list``; ``specs`` holds the
    ``provider/model`` ids of a ``list`` policy.
    """
    raw = os.environ.get("OPENPROGRAM_FALLBACK_MODELS", "").strip()
    if raw:
        low = raw.lower()
        if low in ("off", "none"):
            return "off", []
        if low in ("same-provider", "same_provider"):
            return "same-provider", []
        return "list", [s.strip() for s in raw.split(",") if s.strip()]
    try:
        from openprogram.state.user import config as user_config

        block = user_config.read_config().get("model_fallback") or {}
    except Exception:
        return "off", []
    mode = str(block.get("mode") or "off").strip().lower().replace("_", "-")
    specs = [str(s).strip() for s in (block.get("models") or []) if str(s).strip()]
    if mode not in ("same-provider", "list"):
        return "off", []
    return mode, specs


def resolve_fallback_models(primary_model: Any) -> list[Any]:
    """Resolve the fallback models for ``primary_model``.

    The policy comes from ``OPENPROGRAM_FALLBACK_MODELS`` when set, else from
    the ``model_fallback`` setting (:func:`_fallback_policy`):

    - ``off`` (the default) → ``[]``. The picked model is the only one that
      runs; a spent plan surfaces as 429 instead of answering on another
      model.
    - ``same-provider`` → up to ``_IMPLICIT_FALLBACK_LIMIT`` other enabled
      models of the primary's own provider.
    - ``list`` → the given ``provider/model`` ids in order. Unresolvable
      entries and the primary itself are skipped.

    Never raises: any import/lookup failure resolves to ``[]``.
    """
    mode, specs = _fallback_policy()
    if mode == "off":
        return []
    if mode == "same-provider":
        try:
            return _same_provider_fallbacks(primary_model)
        except Exception:
            return []
    try:
        from openprogram.models.providers import get_model
    except Exception:
        return []
    prim = f"{getattr(primary_model, 'provider', '')}/{getattr(primary_model, 'id', '')}"
    out: list[Any] = []
    for spec in specs:
        # spec 是 "provider/model"，get_model 签名是 (provider, model_id)。
        prov, _, mid = spec.partition("/")
        try:
            m = get_model(prov, mid) if prov and mid else None
        except Exception:
            continue  # unconfigured / unknown fallback — skip, never crash
        if m is None:
            continue
        if f"{getattr(m, 'provider', '')}/{getattr(m, 'id', '')}" == prim:
            continue
        out.append(m)
    return out


def _resolve_prefix_key(context: Any, options: Any) -> str | None:
    cache_key = getattr(options, "cache_key", None) if options is not None else None
    session_id = getattr(options, "session_id", None) if options is not None else None
    if not cache_key and not session_id:
        try:
            from openprogram.models.providers.usage_port import call_context

            u_ctx = call_context()
            if u_ctx is not None:
                session_id = getattr(u_ctx, "session_id", None)
        except Exception:
            session_id = None
    base = str(cache_key or session_id or "").strip()
    if not base:
        return None
    sys_prompt = getattr(context, "system_prompt", None) if context is not None else None
    if isinstance(sys_prompt, str) and sys_prompt:
        digest = hashlib.sha256(sys_prompt.encode("utf-8")).hexdigest()[:12]
        return f"{base}:{digest}"
    return base


def _rank_models_with_router(
    router: AdaptiveModelRouter,
    models: list[Any],
    *,
    prefix_key: str | None = None,
) -> list[Any]:
    """Order ``models`` by EWMA route health, breaking ties via original list order."""
    if len(models) <= 1:
        return list(models)
    buckets: dict[tuple[str, str, int], Any] = {}
    specs: list[ModelRouteCandidate] = []
    for idx, cand in enumerate(models):
        prov = str(getattr(cand, "provider", "") or "")
        mid = str(getattr(cand, "id", "") or "")
        buckets[(prov, mid, idx)] = cand
        specs.append(ModelRouteCandidate(provider=prov, model_id=mid, priority=idx))
    ranked = router.rank_candidates(specs, prefix_key=prefix_key)
    return [buckets[(r.provider, r.model_id, r.priority)] for r in ranked]


def stream_with_failover(
    base_stream_fn: Callable[..., Any],
    model: Any,
    context: Any,
    options: Any,
    fallback_models: list[Any],
):
    """An EventStream that tries ``model`` then each fallback on a
    failover-worthy failure that happens *before any content* streamed.

    Forwards every event from the live candidate to the returned stream. The
    first ``start`` event is forwarded once (so the consumer doesn't append a
    second partial message when we switch candidates). Once a content event
    has been forwarded we are committed — any later failure propagates
    unchanged (no model switch). With an empty ``fallback_models`` this still
    works but never actually switches, so it's safe as a transparent wrapper.
    """
    from ..streams.event_stream import AssistantMessageEventStream, close_stream

    out = AssistantMessageEventStream()
    breaker = get_circuit_breaker()
    router = get_adaptive_model_router()
    prefix_key = _resolve_prefix_key(context, options)
    raw_candidates = [model] + list(fallback_models)
    if len(raw_candidates) > 1:
        healthy = [
            c for c in raw_candidates
            if breaker.is_available(getattr(c, "provider", "") or "", getattr(c, "id", "") or "")
        ]
        degraded = [c for c in raw_candidates if c not in healthy]
        adaptive_enabled = os.environ.get("OPENPROGRAM_ADAPTIVE_ROUTING", "").strip().lower() in {"1", "true", "yes"}
        prim_prov = str(getattr(model, "provider", "") or "")
        prim_id = str(getattr(model, "id", "") or "")
        prim_healthy = model in healthy
        if prim_healthy and not adaptive_enabled and not router.is_degraded(prim_prov, prim_id, min_samples=3):
            fallbacks_healthy = _rank_models_with_router(
                router,
                [c for c in healthy if c is not model],
                prefix_key=prefix_key,
            )
            ranked_healthy = [model, *fallbacks_healthy]
        else:
            ranked_healthy = _rank_models_with_router(router, healthy, prefix_key=prefix_key)
        ranked_degraded = _rank_models_with_router(router, degraded, prefix_key=prefix_key)
        candidates = [*ranked_healthy, *ranked_degraded] if ranked_healthy else ranked_degraded
    else:
        candidates = raw_candidates

    async def _run() -> None:
        started_forwarded = False
        last_exc: Optional[BaseException] = None
        skipped: list[dict[str, str]] = []
        for idx, cand in enumerate(candidates):
            committed = False
            is_last = idx == len(candidates) - 1
            inner = None
            cand_prov = str(getattr(cand, "provider", "") or "")
            cand_id = str(getattr(cand, "id", "") or "")
            if not breaker.allow_request(cand_prov, cand_id) and not is_last:
                skipped.append({
                    "provider": cand_prov,
                    "model": cand_id,
                    "reason": "circuit_open",
                })
                _record_switch(skipped[-1], candidates[idx + 1])
                continue
            probe_settled = False
            attempt_started = time.monotonic()
            try:
                inner = base_stream_fn(cand, context, options)
                async for ev in inner:
                    etype = getattr(ev, "type", None) or (
                        ev.get("type") if isinstance(ev, dict) else None
                    )
                    if etype == "start":
                        if started_forwarded:
                            continue  # avoid a duplicate partial in the consumer
                        started_forwarded = True
                    elif etype in _CONTENT_EVENT_TYPES:
                        committed = True
                    elif etype == "retry" and getattr(ev, "restart", False):
                        # The candidate re-sends its request and the consumer
                        # drops what it streamed: nothing is committed again.
                        committed = False
                    elif etype == "done":
                        breaker.record_success(cand_prov, cand_id)
                        router.record_outcome(
                            cand_prov,
                            cand_id,
                            latency_ms=(time.monotonic() - attempt_started) * 1000.0,
                            ok=True,
                        )
                        if prefix_key:
                            router.record_prefix_affinity(prefix_key, cand_prov, cand_id)
                        probe_settled = True
                        if skipped:
                            message = getattr(ev, "message", None)
                            if message is not None and hasattr(message, "failover"):
                                message.failover = list(skipped)
                    out.push(ev)
                    if etype in ("done", "error"):
                        return  # terminal event already ends `out`
                # Inner exhausted without a terminal event — defensive.
                out.fail(RuntimeError("stream ended without a final message"))
                return
            except BaseException as exc:  # noqa: BLE001
                last_exc = exc
                if isinstance(exc, asyncio.CancelledError):
                    breaker.release_probe(cand_prov, cand_id)
                    probe_settled = True
                    # A stop: the candidate's provider request ends with it.
                    out.fail(exc)
                    await close_stream(inner, timeout=0.5)
                    raise
                # Switch models only when nothing streamed yet, the failure is
                # failover-worthy, and another candidate remains.
                if should_failover(exc):
                    breaker.record_failure(cand_prov, cand_id)
                    router.record_outcome(
                        cand_prov,
                        cand_id,
                        latency_ms=(time.monotonic() - attempt_started) * 1000.0,
                        ok=False,
                    )
                    if failover_category(exc).value == "rate_limit":
                        raw_ra = getattr(exc, "retry_after", None)
                        ra_s = float(raw_ra) if isinstance(raw_ra, (int, float)) and raw_ra > 0 else 30.0
                        router.record_rate_limit(cand_prov, cand_id, retry_after_s=ra_s)
                    probe_settled = True
                if committed or is_last or not should_failover(exc):
                    out.fail(exc)
                    return
                nxt = candidates[idx + 1]
                skipped.append({
                    "provider": str(getattr(cand, "provider", "") or ""),
                    "model": str(getattr(cand, "id", "") or ""),
                    "reason": failover_category(exc).value,
                })
                _record_switch(skipped[-1], nxt)
                _log.info(
                    "%s/%s failed (%s: %s) — trying %s/%s",
                    getattr(cand, "provider", "?"), getattr(cand, "id", "?"),
                    type(exc).__name__, str(exc)[:80],
                    getattr(nxt, "provider", "?"), getattr(nxt, "id", "?"),
                )
                continue
            finally:
                if not probe_settled:
                    breaker.release_probe(cand_prov, cand_id)
        if last_exc is not None:
            out.fail(last_exc)

    # Owned by the stream: a consumer that stops reading cancels this task
    # through ``close_stream``, and the task closes the live candidate's.
    out.attach_producer(asyncio.ensure_future(_run()))
    return out


def _record_switch(skipped: dict[str, str], nxt: Any) -> None:
    """Keep the switch in the usage ledger for the routing overview. A
    bookkeeping failure never stops the request from moving on."""
    try:
        from openprogram.models.providers.usage_port import record_route_switch
        record_route_switch(
            from_provider=skipped["provider"],
            from_model=skipped["model"],
            to_provider=str(getattr(nxt, "provider", "") or ""),
            to_model=str(getattr(nxt, "id", "") or ""),
            reason=skipped["reason"],
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("could not record the switch: %s", exc, exc_info=True)


def failover_stream_fn(base_stream_fn: Callable[..., Any], fallback_models: list[Any]):
    """Wrap a ``stream_fn`` (``(model, context, options) -> EventStream``) so it
    fails over across ``fallback_models`` and records AdaptiveModelRouter telemetry."""
    if not fallback_models:
        from openprogram.models.providers.streaming.routing import get_adaptive_model_router

        def _single_fn(model: Any, context: Any, options: Any):
            prov = str(getattr(model, "provider", "") or "")
            mid = str(getattr(model, "id", "") or "")
            t0 = time.monotonic()
            ok = False
            try:
                stream = base_stream_fn(model, context, options)
                ok = True
                return stream
            finally:
                if prov or mid:
                    try:
                        get_adaptive_model_router().record_outcome(
                            prov,
                            mid,
                            latency_ms=(time.monotonic() - t0) * 1000.0,
                            ok=ok,
                        )
                    except Exception:
                        _log.debug("AdaptiveModelRouter.record_outcome failed", exc_info=True)

        return _single_fn

    def _fn(model: Any, context: Any, options: Any):
        return stream_with_failover(base_stream_fn, model, context, options, fallback_models)

    return _fn


__all__ = [
    "FailoverCategory",
    "failover_category",
    "should_failover",
    "resolve_fallback_models",
    "stream_with_failover",
    "failover_stream_fn",
]
