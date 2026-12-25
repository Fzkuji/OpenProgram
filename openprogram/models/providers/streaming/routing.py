"""Which way of a company a request goes through.

A request goes through the way its model was picked on. An API key is its
company's and every way of the company lists it, so the way picked can be one
the key does not work on: a MiniMax key of the China plan picked on the
international API. When that way has refused every key it has, the request is
sent again, for the same model, through another way of the company that lists
one of those keys and has not refused it (``company_keys.ways_for_refused_keys``),
and uses there only those keys, never another credential of that way.

Only a refusal moves a request. A limit, a spent quota or a server error stays
on the way picked: moving those could spend another plan's money. A request
whose conversation pins a credential, or that carries its own key, is not
moved. The reply says once per way which way answered; after that the picked
way fails before any request (its keys are marked refused) and the move costs
nothing.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from contextlib import aclosing
from dataclasses import dataclass, field
import json
import logging
import math
import threading
import time
from typing import Any, AsyncIterator, Callable

_log = logging.getLogger(__name__)
_ROUTER_SLA_NS = "router_sla"
_ROUTER_PINS_NS = "router_prefix_pins"

#: (picked way, way that answered) pairs already said on a reply.
_said: set[tuple[str, str]] = set()


def _keys_refused(exc: BaseException) -> bool:
    """``exc`` is "no credential of this way can be used", every one of them
    refused (not waiting, not pinned)."""
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    failure = getattr(exc, "failure", None)
    return (isinstance(exc, LLMError) and isinstance(failure, dict)
            and failure.get("cause") == "credentials_unavailable" and not failure.get("pinned")
            and exc.reason == ErrorReason.AUTHENTICATION)


def _next_way(model: Any, tried: set[str]):
    """The same model on the next way of the company to try, with the ids
    of the keys the request follows there, or ``None``."""
    from openprogram.models.auth.company_keys import ways_for_refused_keys
    from openprogram.models.auth.selection import canonical_provider
    from openprogram.models.providers.catalog.enabled_models import use_model_in_process
    from openprogram.models.providers.catalog.models import get_model
    picked = canonical_provider(model.provider or "")
    for way, keys in ways_for_refused_keys(picked, model.id, frozenset(tried)):
        # The model need not be enabled on the other way: its row is read
        # from that way's list for this process, and nothing is enabled.
        if use_model_in_process(way, model.id):
            return get_model(way, model.id), keys
    return None


def _label(provider: str) -> str:
    from openprogram.models.auth.login.login_method_registry import company_of
    found = company_of(provider)
    return f"{found[0].label} {found[1].short}" if found is not None else provider


def _event_kind(event: Any):
    return getattr(event, "type", None) or (event.get("type") if isinstance(event, dict) else None)


async def routed(model: Any, send: Callable[[Any, Any], AsyncIterator[Any]]) -> AsyncIterator[Any]:
    """``send(model, None)``'s events; when the way refuses every key before
    anything is shown, ``send(other, keys)``: the same model on another way
    of the company, with only the keys the request follows there."""
    from openprogram.models.providers.types import AssistantMessage, EventRetry, EventStart
    current, keys = model, None
    tried = {model.provider}
    started = False
    moves = 0
    while True:
        shown = False
        try:
            async with aclosing(send(current, keys)) as events:
                async for event in events:
                    kind = _event_kind(event)
                    if kind == "start":
                        if started:
                            continue
                        started = True
                    elif kind != "retry":
                        shown = True
                    yield event
            return
        except Exception as exc:
            if shown or not _keys_refused(exc):
                raise
            try:
                found = await asyncio.to_thread(_next_way, model, tried)
            except Exception:
                found = None
            if found is None:
                raise
            other, next_keys = found
            tried.add(other.provider)
            moves += 1
            pair = (current.provider, other.provider)
            if pair not in _said:
                _said.add(pair)
                if not started:
                    started = True
                    yield EventStart(partial=AssistantMessage.empty(model))
                to, source = _label(other.provider), _label(current.provider)
                yield EventRetry(attempt=moves, reason="credential",
                                 error=f"Switched to {to}: the key is refused on {source}",
                                 credential={"to": to, "from": source, "cause": "auth"})
            current, keys = other, next_keys


@dataclass(frozen=True)
class ModelRouteCandidate:
    """Selectable `(provider, model_id)` endpoint with baseline unit cost & priority."""

    provider: str
    model_id: str
    cost_per_1k: float = 0.0
    priority: int = 0


@dataclass
class _RouteStats:
    ewma_latency_ms: float = 200.0
    ewma_error_rate: float = 0.0
    last_error_at: float = 0.0
    last_error_wall: float = 0.0
    samples: int = 0
    cache_read_tokens: int = 0
    input_tokens: int = 0
    ewma_cache_hit_rate: float = 0.0
    updated_wall: float = 0.0
    recent_latencies: deque[float] = field(default_factory=lambda: deque(maxlen=64))

    def p95_latency_ms(self) -> float:
        if not self.recent_latencies:
            return self.ewma_latency_ms
        ordered = sorted(self.recent_latencies)
        idx = min(len(ordered) - 1, max(0, int(math.ceil(0.95 * len(ordered))) - 1))
        return float(ordered[idx])


class AdaptiveModelRouter:
    """Health/latency/cost/cache EWMA router across provider/model candidates."""

    _PREFIX_PINS_MAX = 4096

    def __init__(
        self,
        *,
        alpha: float = 0.3,
        error_cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] | None = None,
        adapter: Any | None = None,
    ) -> None:
        self._alpha = max(0.05, min(1.0, float(alpha)))
        self._error_cooldown_s = max(0.0, float(error_cooldown_s))
        self._clock = clock
        self._wall_clock: Callable[[], float] = (
            wall_clock
            if wall_clock is not None
            else (clock if clock is not time.monotonic else time.time)
        )
        self._adapter = adapter
        self._lock = threading.Lock()
        self._stats: dict[tuple[str, str], _RouteStats] = {}
        self._prefix_pins: OrderedDict[str, tuple[str, str, float]] = OrderedDict()
        self._published_samples: dict[tuple[str, str], int] = {}
        self._published_cache_reads: dict[tuple[str, str], int] = {}
        self._published_input_tokens: dict[tuple[str, str], int] = {}
        self._rate_limit_deadlines: dict[str, float] = {}
        self._rl_remote_checked_at: dict[str, float] = {}

    def _shared_kv(self) -> Any | None:
        if self._adapter is not None:
            return self._adapter
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                return get_state_backend_adapter()
        except Exception:
            _log.debug("shared router KV lookup skipped", exc_info=True)
        return None

    @staticmethod
    def _sla_key(provider: str, model_id: str) -> str:
        return f"{provider}\x1f{model_id}"

    def _publish_route_stats(self, key: tuple[str, str], st: _RouteStats) -> None:
        kv = self._shared_kv()
        if kv is None:
            return
        skey = self._sla_key(key[0], key[1])
        prev_pub = self._published_samples.get(key, 0)
        if st.samples <= prev_pub:
            return
        local_delta = st.samples - prev_pub
        cread_delta = max(0, st.cache_read_tokens - self._published_cache_reads.get(key, 0))
        inp_delta = max(0, st.input_tokens - self._published_input_tokens.get(key, 0))
        base_payload = {
            "provider": key[0],
            "model_id": key[1],
            "ewma_latency_ms": st.ewma_latency_ms,
            "ewma_error_rate": st.ewma_error_rate,
            "last_error_wall": st.last_error_wall,
            "samples": st.samples,
            "cache_read_tokens": st.cache_read_tokens,
            "input_tokens": st.input_tokens,
            "ewma_cache_hit_rate": st.ewma_cache_hit_rate,
            "updated_wall": st.updated_wall,
            "recent_latencies": list(st.recent_latencies),
        }
        cas_fn = getattr(kv, "cas", None)
        get_fn = getattr(kv, "get", None)
        try:
            if callable(cas_fn) and callable(get_fn):
                for _attempt in range(3):
                    existing_raw = get_fn(_ROUTER_SLA_NS, skey)
                    merged = dict(base_payload)
                    if existing_raw is not None:
                        try:
                            peer = json.loads(existing_raw.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            peer = None
                        if isinstance(peer, dict):
                            peer_samples = max(0, int(peer.get("samples") or 0))
                            total = max(1, peer_samples + local_delta)
                            w_peer = float(peer_samples) / float(total)
                            w_loc = 1.0 - w_peer
                            peer_recent = [float(x) for x in (peer.get("recent_latencies") or ())]
                            local_tail = list(st.recent_latencies)[-local_delta:]
                            merged = {
                                "provider": key[0],
                                "model_id": key[1],
                                "ewma_latency_ms": (w_peer * float(peer.get("ewma_latency_ms", st.ewma_latency_ms))) + (w_loc * st.ewma_latency_ms),
                                "ewma_error_rate": (w_peer * float(peer.get("ewma_error_rate", st.ewma_error_rate))) + (w_loc * st.ewma_error_rate),
                                "last_error_wall": max(st.last_error_wall, float(peer.get("last_error_wall") or 0.0)),
                                "samples": peer_samples + local_delta,
                                "cache_read_tokens": int(peer.get("cache_read_tokens") or 0) + cread_delta,
                                "input_tokens": int(peer.get("input_tokens") or 0) + inp_delta,
                                "ewma_cache_hit_rate": (w_peer * float(peer.get("ewma_cache_hit_rate", st.ewma_cache_hit_rate))) + (w_loc * st.ewma_cache_hit_rate),
                                "updated_wall": max(st.updated_wall, float(peer.get("updated_wall") or 0.0)),
                                "recent_latencies": (peer_recent + local_tail)[-64:],
                            }
                    encoded = json.dumps(merged, separators=(",", ":")).encode("utf-8")
                    if cas_fn(_ROUTER_SLA_NS, skey, existing_raw, encoded, ttl_s=3600.0):
                        self._published_samples[key] = st.samples
                        self._published_cache_reads[key] = st.cache_read_tokens
                        self._published_input_tokens[key] = st.input_tokens
                        return
                _log.debug("shared SLA CAS exhausted retries for %s; skipping clobber", key)
                return
            kv.set(
                _ROUTER_SLA_NS,
                skey,
                json.dumps(base_payload, separators=(",", ":")).encode("utf-8"),
                ttl_s=3600.0,
            )
            self._published_samples[key] = st.samples
            self._published_cache_reads[key] = st.cache_read_tokens
            self._published_input_tokens[key] = st.input_tokens
        except Exception:
            _log.debug("failed publishing shared SLA for %s", key, exc_info=True)

    def sync_from_shared(self) -> int:
        """Pull fresh route SLA/error/cache metrics written by peer workers into local state."""
        kv = self._shared_kv()
        if kv is None:
            return 0
        try:
            raw_keys = kv.list_prefix(_ROUTER_SLA_NS, "")
        except Exception:
            _log.debug("failed listing shared router SLA keys", exc_info=True)
            return 0
        now_mono = float(self._clock())
        now_wall = float(self._wall_clock())
        updated = 0
        for rkey in raw_keys:
            try:
                raw = kv.get(_ROUTER_SLA_NS, rkey)
                if raw is None:
                    continue
                doc = json.loads(raw.decode("utf-8"))
                prov = str(doc["provider"])
                mid = str(doc["model_id"])
            except Exception:
                continue
            key = (prov, mid)
            peer_samples = int(doc.get("samples") or 0)
            peer_updated = float(doc.get("updated_wall") or 0.0)
            peer_err_wall = float(doc.get("last_error_wall") or 0.0)
            mapped_err_mono = (
                max(0.0, now_mono - max(0.0, now_wall - peer_err_wall))
                if peer_err_wall > 0.0
                else 0.0
            )
            with self._lock:
                cur = self._stats.get(key)
                peer_lat = float(doc.get("ewma_latency_ms", 200.0))
                peer_err = float(doc.get("ewma_error_rate", 0.0))
                peer_hit = float(doc.get("ewma_cache_hit_rate", 0.0))
                recent = [float(x) for x in (doc.get("recent_latencies") or ())]
                if cur is None:
                    self._stats[key] = _RouteStats(
                        ewma_latency_ms=peer_lat,
                        ewma_error_rate=peer_err,
                        last_error_at=mapped_err_mono,
                        last_error_wall=peer_err_wall,
                        samples=peer_samples,
                        cache_read_tokens=int(doc.get("cache_read_tokens") or 0),
                        input_tokens=int(doc.get("input_tokens") or 0),
                        ewma_cache_hit_rate=peer_hit,
                        updated_wall=peer_updated,
                        recent_latencies=deque(recent[-64:], maxlen=64),
                    )
                    updated += 1
                elif peer_samples > cur.samples or peer_updated > cur.updated_wall:
                    total_samples = max(1, cur.samples + max(0, peer_samples))
                    w_peer = float(max(0, peer_samples)) / float(total_samples)
                    w_cur = 1.0 - w_peer
                    merged_recent = list(cur.recent_latencies) + recent
                    self._stats[key] = _RouteStats(
                        ewma_latency_ms=(w_cur * cur.ewma_latency_ms) + (w_peer * peer_lat),
                        ewma_error_rate=(w_cur * cur.ewma_error_rate) + (w_peer * peer_err),
                        last_error_at=max(cur.last_error_at, mapped_err_mono),
                        last_error_wall=max(cur.last_error_wall, peer_err_wall),
                        samples=max(cur.samples, peer_samples),
                        cache_read_tokens=max(cur.cache_read_tokens, int(doc.get("cache_read_tokens") or 0)),
                        input_tokens=max(cur.input_tokens, int(doc.get("input_tokens") or 0)),
                        ewma_cache_hit_rate=(w_cur * cur.ewma_cache_hit_rate) + (w_peer * peer_hit),
                        updated_wall=max(cur.updated_wall, peer_updated),
                        recent_latencies=deque(merged_recent[-64:], maxlen=64),
                    )
                    updated += 1
        return updated

    def record_prefix_affinity(
        self,
        prefix_key: str,
        provider: str,
        model_id: str,
        *,
        ttl_s: float = 300.0,
    ) -> None:
        """Pin ``prefix_key`` to ``(provider, model_id)`` to preserve prompt-cache locality."""
        pkey = str(prefix_key or "").strip()
        if not pkey or (not provider and not model_id):
            return
        eff_ttl = max(0.05, float(ttl_s))
        expires_at = float(self._clock()) + eff_ttl
        expires_wall = float(self._wall_clock()) + eff_ttl
        with self._lock:
            self._prefix_pins.pop(pkey, None)
            self._prefix_pins[pkey] = (str(provider), str(model_id), expires_at)
            while len(self._prefix_pins) > self._PREFIX_PINS_MAX:
                self._prefix_pins.popitem(last=False)
        kv = self._shared_kv()
        if kv is not None:
            try:
                kv.set(
                    _ROUTER_PINS_NS,
                    pkey,
                    json.dumps(
                        {"provider": str(provider), "model_id": str(model_id), "expires_wall": expires_wall},
                        separators=(",", ":"),
                    ).encode("utf-8"),
                    ttl_s=eff_ttl,
                )
            except Exception:
                _log.debug("failed persisting shared prefix pin", exc_info=True)

    def forget_prefix_affinity(self, prefix_key: str) -> None:
        """Drop the pin of ``prefix_key``: its model is no longer preferred."""
        pkey = str(prefix_key or "").strip()
        with self._lock:
            self._prefix_pins.pop(pkey, None)
        kv = self._shared_kv()
        if kv is not None and pkey:
            try:
                kv.delete(_ROUTER_PINS_NS, pkey)
            except Exception:
                _log.debug("failed removing shared prefix pin", exc_info=True)

    def get_pinned_route(self, prefix_key: str) -> tuple[str, str] | None:
        """Return active ``(provider, model_id)`` pinned to ``prefix_key``, or None if missing/expired."""
        pkey = str(prefix_key or "").strip()
        if not pkey:
            return None
        now = float(self._clock())
        with self._lock:
            pin = self._prefix_pins.get(pkey)
            if pin is not None:
                prov, mid, expires_at = pin
                if now >= expires_at:
                    self._prefix_pins.pop(pkey, None)
                else:
                    self._prefix_pins.move_to_end(pkey)
                    return prov, mid
        kv = self._shared_kv()
        if kv is not None:
            try:
                raw = kv.get(_ROUTER_PINS_NS, pkey)
                if raw is not None:
                    doc = json.loads(raw.decode("utf-8"))
                    expires_wall = float(doc.get("expires_wall") or 0.0)
                    now_wall = float(self._wall_clock())
                    if expires_wall > now_wall:
                        prov = str(doc["provider"])
                        mid = str(doc["model_id"])
                        with self._lock:
                            self._prefix_pins.pop(pkey, None)
                            self._prefix_pins[pkey] = (prov, mid, now + (expires_wall - now_wall))
                            while len(self._prefix_pins) > self._PREFIX_PINS_MAX:
                                self._prefix_pins.popitem(last=False)
                        return prov, mid
            except Exception:
                _log.debug("failed reading shared prefix pin", exc_info=True)
        return None

    def record_outcome(
        self,
        provider: str,
        model_id: str,
        *,
        latency_ms: float,
        ok: bool,
        cost_per_1k: float | None = None,
        cache_read_tokens: int = 0,
        input_tokens: int = 0,
    ) -> None:
        del cost_per_1k
        key = (str(provider), str(model_id))
        lat = max(1.0, float(latency_ms))
        err_val = 0.0 if ok else 1.0
        now = float(self._clock())
        now_wall = float(self._wall_clock())
        c_read = max(0, int(cache_read_tokens))
        c_in = max(0, int(input_tokens))
        hit_ratio = min(1.0, float(c_read) / float(c_in)) if c_in > 0 else None

        with self._lock:
            st = self._stats.get(key)
            if st is None:
                st = _RouteStats(
                    ewma_latency_ms=lat,
                    ewma_error_rate=err_val,
                    samples=1,
                    cache_read_tokens=c_read,
                    input_tokens=c_in,
                    ewma_cache_hit_rate=hit_ratio if hit_ratio is not None else 0.0,
                    updated_wall=now_wall,
                )
                st.recent_latencies.append(lat)
                self._stats[key] = st
            else:
                a = self._alpha
                st.ewma_latency_ms = a * lat + (1.0 - a) * st.ewma_latency_ms
                st.ewma_error_rate = a * err_val + (1.0 - a) * st.ewma_error_rate
                st.samples += 1
                st.cache_read_tokens += c_read
                st.input_tokens += c_in
                if hit_ratio is not None:
                    st.ewma_cache_hit_rate = a * hit_ratio + (1.0 - a) * st.ewma_cache_hit_rate
                st.recent_latencies.append(lat)
                st.updated_wall = now_wall
            if not ok:
                st.last_error_at = now
                st.last_error_wall = now_wall
            snapshot_st = _RouteStats(
                ewma_latency_ms=st.ewma_latency_ms,
                ewma_error_rate=st.ewma_error_rate,
                last_error_at=st.last_error_at,
                last_error_wall=st.last_error_wall,
                samples=st.samples,
                cache_read_tokens=st.cache_read_tokens,
                input_tokens=st.input_tokens,
                ewma_cache_hit_rate=st.ewma_cache_hit_rate,
                updated_wall=st.updated_wall,
                recent_latencies=deque(st.recent_latencies, maxlen=64),
            )
        self._publish_route_stats(key, snapshot_st)

    def record_rate_limit(
        self,
        provider: str,
        model_id: str,
        retry_after_s: float,
        *,
        credential_id: str | None = None,
        adapter: Any | None = None,
    ) -> float:
        """Record an upstream 429 cooldown window locally and across workers via shared KV."""
        rl_key = f"{provider}:{model_id}:{credential_id or '*'}"
        dur = max(1.0, float(retry_after_s))
        now_wall = float(self._wall_clock())
        deadline_wall = now_wall + dur
        deadline_mono = float(self._clock()) + dur
        with self._lock:
            self._rate_limit_deadlines[rl_key] = max(
                self._rate_limit_deadlines.get(rl_key, 0.0),
                deadline_mono,
            )
        kv = adapter or self._shared_kv()
        if kv is not None:
            cas_fn = getattr(kv, "cas", None)
            try:
                if callable(cas_fn):
                    for _ in range(4):
                        expected = kv.get("router_rate_limits", rl_key)
                        merged_wall = deadline_wall
                        if expected is not None:
                            try:
                                prev_doc = json.loads(expected.decode("utf-8"))
                                prev_wall = float(prev_doc.get("deadline_wall") or 0.0)
                                if prev_wall > merged_wall:
                                    merged_wall = prev_wall
                            except (ValueError, TypeError, UnicodeDecodeError):
                                _log.debug("ignoring corrupt remote rate-limit doc for %s", rl_key, exc_info=True)
                        eff_ttl = max(1.0, (merged_wall - now_wall) + 2.0)
                        payload = json.dumps({"deadline_wall": merged_wall}, separators=(",", ":")).encode("utf-8")
                        if cas_fn("router_rate_limits", rl_key, expected, payload, ttl_s=eff_ttl):
                            deadline_wall = merged_wall
                            break
                else:
                    payload = json.dumps({"deadline_wall": deadline_wall}, separators=(",", ":")).encode("utf-8")
                    kv.set("router_rate_limits", rl_key, payload, ttl_s=dur + 2.0)
            except Exception:
                _log.debug("failed publishing router rate limit for %s", rl_key, exc_info=True)
        return deadline_wall

    def rate_limit_remaining_s(
        self,
        provider: str,
        model_id: str,
        *,
        credential_id: str | None = None,
        adapter: Any | None = None,
    ) -> float:
        """Return remaining cooldown seconds for a (provider, model, credential) tuple."""
        keys_to_check = [f"{provider}:{model_id}:*"]
        if credential_id:
            keys_to_check.insert(0, f"{provider}:{model_id}:{credential_id}")
        now_mono = float(self._clock())
        now_wall = float(self._wall_clock())
        best = 0.0
        to_fetch: list[str] = []
        with self._lock:
            for rk in keys_to_check:
                dl = self._rate_limit_deadlines.get(rk, 0.0)
                if dl > now_mono:
                    best = max(best, dl - now_mono)
                elif rk in self._rate_limit_deadlines:
                    self._rate_limit_deadlines.pop(rk, None)
                last_chk = self._rl_remote_checked_at.get(rk, -1e9)
                if (now_mono - last_chk) >= 2.0 or adapter is not None:
                    to_fetch.append(rk)
        kv = adapter or self._shared_kv()
        if kv is not None and to_fetch:
            for rk in to_fetch:
                try:
                    raw = kv.get("router_rate_limits", rk)
                    with self._lock:
                        self._rl_remote_checked_at[rk] = now_mono
                    if raw is None:
                        continue
                    doc = json.loads(raw.decode("utf-8"))
                    rem_wall = float(doc.get("deadline_wall") or 0.0) - now_wall
                    if rem_wall > 0.0:
                        with self._lock:
                            self._rate_limit_deadlines[rk] = max(
                                self._rate_limit_deadlines.get(rk, 0.0),
                                now_mono + rem_wall,
                            )
                        if rem_wall > best:
                            best = rem_wall
                except Exception:
                    continue
        return round(max(0.0, best), 3)

    def health_score(
        self,
        candidate: ModelRouteCandidate,
        *,
        prefix_key: str | None = None,
        cache_affinity_bonus: float = 150.0,
        sla_budget_ms: float | None = None,
        cache_hit_bonus: float = 80.0,
    ) -> float:
        """Lower score is better (latency + error/SLA/rate-limit penalties + cost - cache bonuses)."""
        key = (str(candidate.provider), str(candidate.model_id))
        now = float(self._clock())
        bonus = 0.0
        pinned = self.get_pinned_route(prefix_key) if prefix_key else None
        with self._lock:
            st = self._stats.get(key)
            lat = st.ewma_latency_ms if st is not None else 200.0
            p95 = st.p95_latency_ms() if st is not None else 200.0
            err = st.ewma_error_rate if st is not None else 0.0
            hit_rate = st.ewma_cache_hit_rate if st is not None else 0.0
            in_cooldown = (
                st is not None
                and st.last_error_at > 0.0
                and (now - st.last_error_at) < self._error_cooldown_s
            )
            if pinned is not None and pinned == key and not in_cooldown and err < 0.5:
                bonus += max(0.0, float(cache_affinity_bonus))
        rl_rem = self.rate_limit_remaining_s(key[0], key[1])
        if not in_cooldown and rl_rem <= 0.0 and err < 0.5 and hit_rate > 0.0:
            bonus += hit_rate * max(0.0, float(cache_hit_bonus))
        sla_penalty = 0.0
        if sla_budget_ms is not None and p95 > float(sla_budget_ms):
            sla_penalty = 2_000.0 + (p95 - float(sla_budget_ms))
        rl_penalty = 20_000.0 if rl_rem > 0.0 else 0.0
        penalty = (err * 5_000.0) + (10_000.0 if in_cooldown else 0.0) + sla_penalty + rl_penalty
        return round(
            lat + penalty + (float(candidate.cost_per_1k) * 50.0) + (candidate.priority * 10.0) - bonus,
            4,
        )

    def rank_candidates(
        self,
        candidates: list[ModelRouteCandidate] | tuple[ModelRouteCandidate, ...],
        *,
        prefix_key: str | None = None,
        cache_affinity_bonus: float = 150.0,
        sla_budget_ms: float | None = None,
        cache_hit_bonus: float = 80.0,
    ) -> list[ModelRouteCandidate]:
        return sorted(
            candidates,
            key=lambda c: self.health_score(
                c,
                prefix_key=prefix_key,
                cache_affinity_bonus=cache_affinity_bonus,
                sla_budget_ms=sla_budget_ms,
                cache_hit_bonus=cache_hit_bonus,
            ),
        )

    def select_best(
        self,
        candidates: list[ModelRouteCandidate] | tuple[ModelRouteCandidate, ...],
        *,
        prefix_key: str | None = None,
        sla_budget_ms: float | None = None,
        cache_hit_bonus: float = 80.0,
    ) -> ModelRouteCandidate:
        if not candidates:
            raise ValueError("candidates must be non-empty")
        return self.rank_candidates(
            candidates,
            prefix_key=prefix_key,
            sla_budget_ms=sla_budget_ms,
            cache_hit_bonus=cache_hit_bonus,
        )[0]

    def has_samples(self, provider: str, model_id: str) -> bool:
        """Return True once at least one outcome sample has been recorded."""
        key = (str(provider), str(model_id))
        with self._lock:
            st = self._stats.get(key)
            return st is not None and st.samples > 0

    def is_degraded(self, provider: str, model_id: str, *, min_samples: int = 1) -> bool:
        """Return True when the route has >= ``min_samples`` and is in cooldown or high error rate."""
        key = (str(provider), str(model_id))
        now = float(self._clock())
        with self._lock:
            st = self._stats.get(key)
            if st is None or st.samples < max(1, int(min_samples)):
                return False
            if st.last_error_at > 0.0 and (now - st.last_error_at) < self._error_cooldown_s:
                return True
            return st.ewma_error_rate >= 0.5

    def snapshot(self) -> list[dict[str, Any]]:
        """Return a thread-safe health/latency snapshot across all observed model routes."""
        now = float(self._clock())
        rows: list[dict[str, Any]] = []
        with self._lock:
            items = sorted(self._stats.items(), key=lambda kv: kv[0])
            for (provider, model_id), st in items:
                remaining = 0.0
                if st.last_error_at > 0.0 and self._error_cooldown_s > 0.0:
                    remaining = max(0.0, self._error_cooldown_s - (now - st.last_error_at))
                in_cooldown = remaining > 0.0
                degraded = st.samples >= 3 and (in_cooldown or st.ewma_error_rate >= 0.5)
                rows.append({
                    "provider": provider,
                    "model_id": model_id,
                    "samples": st.samples,
                    "ewma_latency_ms": round(st.ewma_latency_ms, 2),
                    "p95_latency_ms": round(st.p95_latency_ms(), 2),
                    "ewma_error_rate": round(st.ewma_error_rate, 4),
                    "ewma_cache_hit_rate": round(st.ewma_cache_hit_rate, 4),
                    "cache_read_tokens": st.cache_read_tokens,
                    "input_tokens": st.input_tokens,
                    "in_cooldown": in_cooldown,
                    "cooldown_remaining_s": round(remaining, 2),
                    "degraded": degraded,
                })
        return rows

    def sla_summary(self) -> dict[str, Any]:
        """Return aggregate SLA, degraded-route count, and cache-hit metrics across observed routes."""
        routes = self.snapshot()
        total_cache = sum(int(r["cache_read_tokens"]) for r in routes)
        total_in = sum(int(r["input_tokens"]) for r in routes)
        avg_hit = (
            sum(float(r["ewma_cache_hit_rate"]) for r in routes) / len(routes)
            if routes
            else 0.0
        )
        return {
            "total_routes": len(routes),
            "degraded_routes": sum(1 for r in routes if r["degraded"]),
            "avg_cache_hit_rate": round(avg_hit, 4),
            "total_cache_read_tokens": total_cache,
            "total_input_tokens": total_in,
        }


_ROUTER_LOCK = threading.Lock()
_DEFAULT_ROUTER: AdaptiveModelRouter | None = None


def get_adaptive_model_router() -> AdaptiveModelRouter:
    """Return the process-wide AdaptiveModelRouter singleton."""
    global _DEFAULT_ROUTER
    with _ROUTER_LOCK:
        if _DEFAULT_ROUTER is None:
            _DEFAULT_ROUTER = AdaptiveModelRouter()
        return _DEFAULT_ROUTER


def reset_adaptive_model_router() -> None:
    """Reset the process-wide AdaptiveModelRouter singleton (test isolation)."""
    global _DEFAULT_ROUTER
    with _ROUTER_LOCK:
        _DEFAULT_ROUTER = None


async def hedged_execute(
    candidates: list[ModelRouteCandidate] | tuple[ModelRouteCandidate, ...],
    invoke_fn: Callable[[ModelRouteCandidate], Any],
    *,
    hedge_delay_s: float | None = None,
    router: AdaptiveModelRouter | None = None,
) -> tuple[ModelRouteCandidate, Any, bool]:
    """Execute ``candidates[0]`` and speculatively hedge with ``candidates[1]`` on tail latency."""
    if not candidates:
        raise ValueError("candidates must be non-empty")
    import asyncio

    primary = candidates[0]
    t_primary = asyncio.create_task(invoke_fn(primary))
    t_backup: asyncio.Task[Any] | None = None
    try:
        if len(candidates) < 2:
            return primary, await t_primary, False

        delay = float(hedge_delay_s) if hedge_delay_s is not None else 0.0
        if hedge_delay_s is None:
            base_ms = 250.0
            if router is not None:
                with router._lock:
                    st = router._stats.get((str(primary.provider), str(primary.model_id)))
                    if st is not None:
                        base_ms = max(250.0, 1.5 * float(st.ewma_latency_ms))
            delay = base_ms / 1000.0
        delay = max(0.005, delay)

        done, _pending = await asyncio.wait({t_primary}, timeout=delay)
        if t_primary in done:
            try:
                res = t_primary.result()
                return primary, res, False
            except Exception:
                backup = candidates[1]
                return backup, await invoke_fn(backup), True

        backup = candidates[1]
        t_backup = asyncio.create_task(invoke_fn(backup))
        task_map = {t_primary: (primary, False), t_backup: (backup, True)}
        done2, pending2 = await asyncio.wait(
            {t_primary, t_backup},
            return_when=asyncio.FIRST_COMPLETED,
        )
        last_exc: BaseException | None = None
        winner: tuple[ModelRouteCandidate, Any, bool] | None = None
        for dt in done2:
            if winner is not None:
                # Consume any secondary completed task exception silently
                if not dt.cancelled():
                    dt.exception()
                continue
            try:
                cand, is_h = task_map[dt]
                winner = (cand, dt.result(), is_h)
            except BaseException as exc:
                last_exc = exc
        if winner is not None:
            for pt in pending2:
                if not pt.done():
                    pt.cancel()
            if pending2:
                await asyncio.gather(*pending2, return_exceptions=True)
            return winner

        if pending2:
            for pt in pending2:
                try:
                    cand, is_h = task_map[pt]
                    res = await pt
                    return cand, res, is_h
                except BaseException as exc:
                    last_exc = exc
        assert last_exc is not None
        raise last_exc
    except BaseException:
        for t in (t_primary, t_backup):
            if t is not None and not t.done():
                t.cancel()
        await asyncio.gather(*(t for t in (t_primary, t_backup) if t is not None), return_exceptions=True)
        raise


__all__ = [
    "AdaptiveModelRouter",
    "ModelRouteCandidate",
    "get_adaptive_model_router",
    "hedged_execute",
    "reset_adaptive_model_router",
    "routed",
]
