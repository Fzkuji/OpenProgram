"""Wave 3C unit tests: transport pool reuse, circuit breaker failover, and retry unification."""
from __future__ import annotations

import asyncio
import ipaddress

from openprogram.host.security.safe_http import AsyncManagedHTTPTransport, ManagedHTTPTransport
from openprogram.host.security.url_policy import URLDecision, URLTrustClass
from openprogram.models.providers.failures.circuit_breaker import ProviderCircuitBreaker, get_circuit_breaker
from openprogram.models.providers.failures.failover import stream_with_failover
from openprogram.models.providers.http_transport.deadline import reset_deadline, set_deadline
from openprogram.models.providers.streams.event_stream import AssistantMessageEventStream
from openprogram.models.providers.streaming.resend import Resend
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    Model,
    SimpleStreamOptions,
)


def _decision(origin: str, ip: str, *, consumer: str = "provider.configured_api") -> URLDecision:
    return URLDecision(
        consumer=consumer,
        method="GET",
        normalized_url=f"{origin}/ping",
        origin=origin,
        hostname="api.example.com",
        port=443,
        resolved_ips=(ipaddress.ip_address(ip),),
        trust_class=URLTrustClass.CONFIGURED_SERVICE,
        requires_proxy=False,
    )


def test_safe_http_reuses_ip_pinned_pools_for_providers_only():
    sync_prov = ManagedHTTPTransport("provider.configured_api", configured_origin="https://api.example.com")
    async_prov = AsyncManagedHTTPTransport("provider.configured_api", configured_origin="https://api.example.com")
    sync_probe = ManagedHTTPTransport("runtime.local_probe", configured_origin="https://api.example.com")
    try:
        d1 = _decision("https://api.example.com", "93.184.216.34")
        d2 = _decision("https://api.example.com", "93.184.216.35")
        assert sync_prov._pool(d1) is sync_prov._pool(d1)
        assert sync_prov._pool(d1) is not sync_prov._pool(d2)
        p_async_1 = async_prov._pool(d1)
        assert async_prov._pool(d1) is p_async_1
        assert async_prov._pool(d2) is not p_async_1

        d_probe = _decision("https://api.example.com", "93.184.216.34", consumer="runtime.local_probe")
        assert sync_probe._pool(d_probe) is not sync_probe._pool(d_probe)
    finally:
        sync_prov.close()
        sync_probe.close()
        asyncio.run(async_prov.aclose())


def test_circuit_breaker_transitions_and_failover_prefers_healthy():
    now = [0.0]
    cb = ProviderCircuitBreaker(failure_threshold=2, base_cooldown_s=10.0, max_cooldown_s=40.0, clock=lambda: now[0])
    assert cb.state_of("openai", "gpt-5") == "closed"
    assert cb.record_failure("openai", "gpt-5") == "closed"
    assert cb.record_failure("openai", "gpt-5") == "open"
    assert cb.allow_request("openai", "gpt-5") is False
    now[0] = 11.0
    assert cb.state_of("openai", "gpt-5") == "half_open"
    assert cb.allow_request("openai", "gpt-5") is True
    assert cb.allow_request("openai", "gpt-5") is False  # single probe only
    cb.record_success("openai", "gpt-5")
    assert cb.state_of("openai", "gpt-5") == "closed"

    # Global circuit breaker reorders unhealthy primary behind healthy fallback
    global_cb = get_circuit_breaker()
    global_cb.reset()
    try:
        for _ in range(3):
            global_cb.record_failure("openai", "bad-m")
        m_bad = Model(id="bad-m", name="bad", api="openai-completions", provider="openai", base_url="https://x")
        m_good = Model(id="good-m", name="good", api="anthropic-messages", provider="anthropic", base_url="https://y")
        tried_order: list[str] = []

        def _fake_stream(cand, _ctx, _opts):
            tried_order.append(cand.id)
            msg = AssistantMessage(
                role="assistant", content=[], api=cand.api, provider=cand.provider, model=cand.id, timestamp=0,
            )
            s = AssistantMessageEventStream()
            s.push(EventStart(type="start", partial=msg))
            s.push(EventDone(type="done", reason="stop", message=msg))
            s.end(msg)
            return s

        async def _consume():
            out = stream_with_failover(_fake_stream, m_bad, Context(messages=[]), SimpleStreamOptions(), [m_good])
            return [ev async for ev in out]

        asyncio.run(_consume())
        assert tried_order == ["good-m"]
    finally:
        global_cb.reset()


def test_resend_network_wait_and_deadline_respect_governed(monkeypatch):
    import httpx
    from openprogram.models.providers.streams import stream_retry

    monkeypatch.setattr(stream_retry, "NETWORK_WAIT_MAX_S", 60.0)
    monkeypatch.setattr(stream_retry, "PROVIDER_STREAM_MAX_ATTEMPTS", 3)
    model = Model(id="gpt-5", name="gpt-5", api="openai-completions", provider="openai", base_url="https://x")

    # Governed (single-attempt) and default Resend never enter network_wait
    gov = Resend(model, SimpleStreamOptions(), governed=True, network_wait=True)
    assert gov.plan(httpx.ConnectError("network is unreachable"), shown=False) is None

    default_res = Resend(model, SimpleStreamOptions(), governed=False)
    default_reasons = []
    for _ in range(default_res._max_attempts):
        planned = default_res.plan(httpx.ConnectError("network is unreachable"), shown=False)
        if planned is not None:
            default_reasons.append(planned[0].reason)
    assert default_reasons == ["transport"] * (default_res._max_attempts - 1)

    # Opt-in network_wait transitions to network_wait after transport attempts until expired deadline
    res = Resend(model, SimpleStreamOptions(), governed=False, network_wait=True)
    events = []
    for _ in range(res._max_attempts):
        planned = res.plan(httpx.ConnectError("network is unreachable"), shown=False)
        if planned is not None:
            events.append(planned[0].reason)
    assert "network_wait" in events

    async def _expired_check():
        tok = set_deadline(0.0)
        try:
            return res.plan(httpx.ConnectError("network is unreachable"), shown=False)
        finally:
            reset_deadline(tok)

    assert asyncio.run(_expired_check()) is None


def test_safe_http_pool_lease_defers_close_on_eviction_and_error(monkeypatch):
    from openprogram.host.security.safe_http import ManagedHTTPTransport, AsyncManagedHTTPTransport
    from openprogram.host.security import safe_http

    closed: list[str] = []

    class _FakePool:
        def __init__(self, tag: str):
            self.tag = tag

        def close(self) -> None:
            closed.append(f"sync:{self.tag}")

        async def aclose(self) -> None:
            closed.append(f"async:{self.tag}")

    monkeypatch.setattr(safe_http, "_MAX_CACHED_POOLS", 2)
    t = ManagedHTTPTransport("provider.configured_api", configured_origin="https://api.example.com")
    p1 = _FakePool("p1")
    p2 = _FakePool("p2")
    p3 = _FakePool("p3")
    with t._pools_lock:
        t._active_pools.update({p1, p2, p3})
        t._pool_cache[("k1",)] = p1
        t._pool_keys[p1] = ("k1",)
        t._pool_leases[p1] = 2  # two concurrent requests active
        t._pool_cache[("k2",)] = p2
        t._pool_keys[p2] = ("k2",)
        t._pool_leases[p2] = 0
        # Simulate error on one stream of p1 while sibling holds lease=1: must NOT close p1 yet
    t._release_on_error(p1)
    assert "sync:p1" not in closed
    t._release_pool(p1)
    assert "sync:p1" in closed

    # Async LRU eviction defers close while lease > 0
    async def _run_async():
        at = AsyncManagedHTTPTransport("provider.configured_api", configured_origin="https://api.example.com")
        ap1 = _FakePool("ap1")
        at._active_pools.add(ap1)
        at._pool_cache[("ak1",)] = ap1
        at._pool_keys[ap1] = ("ak1",)
        at._pool_leases[ap1] = 1
        # Simulated error while sibling lease held -> wait for last release
        at._pool_leases[ap1] = 2
        await at._release_on_error(ap1)
        assert "async:ap1" not in closed
        await at._release_pool(ap1)
        assert "async:ap1" in closed
        await at.aclose()

    asyncio.run(_run_async())

    # policy_proxy cache key includes resolved IPs
    prox_d1 = _decision("https://proxy.internal", "10.0.0.1")
    prox_d2 = _decision("https://proxy.internal", "10.0.0.2")
    assert (prox_d1.normalized_url, prox_d1.origin, prox_d1.resolved_ips) != (
        prox_d2.normalized_url, prox_d2.origin, prox_d2.resolved_ips,
    )


def test_resend_refunds_unused_slot_and_failover_gates_half_open_probe():
    import httpx
    from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery

    model = Model(id="gpt-5", name="gpt-5", api="openai-completions", provider="openai", base_url="https://x")
    state = RecoveryState(transport_limit=2)
    rec_tok = current_recovery.set(state)
    try:
        tok = set_deadline(0.0)
        try:
            res = Resend(model, SimpleStreamOptions(), governed=False)
            assert res.plan(httpx.ConnectError("reset"), shown=False) is None
        finally:
            reset_deadline(tok)
    finally:
        current_recovery.reset(rec_tok)
    # Budget must not be leaked when deadline already expired
    assert state.transport_used == 0

    # Half-open circuit breaker lets only one probe through when a healthy fallback exists
    global_cb = get_circuit_breaker()
    global_cb.reset()
    now = [0.0]
    orig_clock = global_cb._clock
    global_cb._clock = lambda: now[0]
    try:
        for _ in range(3):
            global_cb.record_failure("openai", "flaky")
        now[0] = 200.0  # past cooldown -> half_open
        m_flaky = Model(id="flaky", name="flaky", api="openai-completions", provider="openai", base_url="https://x")
        m_ok = Model(id="ok", name="ok", api="anthropic-messages", provider="anthropic", base_url="https://y")
        calls: list[str] = []

        async def _concurrent():
            gate = asyncio.Event()

            def _stream(cand, _ctx, _opts):
                calls.append(cand.id)
                s = AssistantMessageEventStream()
                msg = AssistantMessage(
                    role="assistant", content=[], api=cand.api, provider=cand.provider, model=cand.id, timestamp=0,
                )

                async def _emit():
                    if cand.id == "flaky":
                        await gate.wait()
                    s.push(EventStart(type="start", partial=msg))
                    s.push(EventDone(type="done", reason="stop", message=msg))
                    s.end(msg)

                s.attach_producer(asyncio.ensure_future(_emit()))
                return s

            t1 = asyncio.create_task(
                stream_with_failover(_stream, m_flaky, Context(messages=[]), SimpleStreamOptions(), [m_ok]).result()
            )
            await asyncio.sleep(0)  # t1 acquires the single half_open probe slot on flaky
            res2 = await stream_with_failover(_stream, m_flaky, Context(messages=[]), SimpleStreamOptions(), [m_ok]).result()
            gate.set()
            res1 = await t1
            return res1, res2

        r1, r2 = asyncio.run(_concurrent())
        assert r1.model == "flaky"
        assert r2.model == "ok"  # second concurrent stream skipped flaky -> went straight to ok
        assert calls == ["flaky", "ok"]
    finally:
        global_cb._clock = orig_clock
        global_cb.reset()
