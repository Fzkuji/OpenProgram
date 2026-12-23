"""Wave 12C tests: cache-pinned AdaptiveModelRouter, gateway streaming parity, and SDK partial stream_object."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace

from fastapi import FastAPI
from pydantic import BaseModel
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.middleware import PartialObjectStreamParser
from openprogram.interfaces.sdk.sync import _Loop, Session
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes import (
    anthropic_compatible,
    openai_compatible,
)
from openprogram.models.providers.failures.circuit_breaker import get_circuit_breaker
from openprogram.models.providers.failures.failover import stream_with_failover
from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    Model,
    TextContent,
)


BASE = "http://127.0.0.1:18100"


@dataclass
class _FakeTurnResult:
    final_text: str = "final reply"
    failed: bool = False
    error: str | None = None
    error_reason: str | None = None
    usage: dict[str, int] | None = None


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


class _PlanModel(BaseModel):
    summary: str
    steps: list[str]
    confidence: float


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_adaptive_model_router()
    get_circuit_breaker().reset()
    yield
    get_circuit_breaker().reset()
    reset_adaptive_model_router()


def test_adaptive_router_prefix_affinity_ttl_degradation_and_failover(monkeypatch) -> None:
    clock = _FakeClock(1000.0)
    router = AdaptiveModelRouter(clock=clock)
    cand_a = ModelRouteCandidate(provider="anthropic", model_id="claude-sonnet-4", priority=0)
    cand_b = ModelRouteCandidate(provider="bedrock", model_id="claude-sonnet-4", priority=1)

    # Without pin, cand_b with lower measured latency wins
    router.record_outcome("anthropic", "claude-sonnet-4", latency_ms=220.0, ok=True)
    router.record_outcome("bedrock", "claude-sonnet-4", latency_ms=140.0, ok=True)
    assert router.select_best([cand_a, cand_b]) == cand_b

    # Pin prefix to cand_a -> cache affinity bonus keeps cand_a first while healthy
    router.record_prefix_affinity("sess_p1:abc", "anthropic", "claude-sonnet-4", ttl_s=60.0)
    assert router.get_pinned_route("sess_p1:abc") == ("anthropic", "claude-sonnet-4")
    assert router.select_best([cand_a, cand_b], prefix_key="sess_p1:abc") == cand_a

    # If cand_a enters cooldown/degrades, affinity yields to healthy cand_b
    router.record_outcome("anthropic", "claude-sonnet-4", latency_ms=300.0, ok=False)
    assert router.select_best([cand_a, cand_b], prefix_key="sess_p1:abc") == cand_b

    # Clear cooldown after TTL + re-pin -> verify pin expiration
    clock.now += 100.0
    assert router.get_pinned_route("sess_p1:abc") is None

    # End-to-end with stream_with_failover: done records prefix affinity for subsequent calls
    monkeypatch.setenv("OPENPROGRAM_ADAPTIVE_ROUTING", "1")
    reset_adaptive_model_router()
    singleton = get_adaptive_model_router()
    m1 = Model(id="m1", name="m1", api="completion", provider="p1", base_url="https://example.invalid")
    m2 = Model(id="m2", name="m2", api="completion", provider="p2", base_url="https://example.invalid")
    singleton.record_outcome("p1", "m1", latency_ms=160.0, ok=True)
    singleton.record_outcome("p2", "m2", latency_ms=60.0, ok=True)

    calls: list[str] = []

    def _base_stream(cand, _ctx, _opts):
        calls.append(f"{cand.provider}/{cand.id}")

        async def _gen():
            msg = AssistantMessage(
                content=[TextContent(text="ok")],
                api="completion",
                provider=cand.provider,
                model=cand.id,
                stop_reason="stop",
                timestamp=1000,
            )
            yield EventStart(partial=AssistantMessage.empty(cand))
            yield EventDone(reason="stop", message=msg)

        return _gen()

    async def _run_twice():
        opts = SimpleNamespace(session_id="sess_sticky")
        ctx = SimpleNamespace(system_prompt="You are helpful.")
        # Inject pin onto p1/m1 (even though p2/m2 has 50ms faster EWMA) -> p1/m1 wins!
        from openprogram.models.providers.failures.failover import _resolve_prefix_key

        pk = _resolve_prefix_key(ctx, opts)
        assert pk is not None
        singleton.record_prefix_affinity(pk, "p1", "m1")

        st1 = stream_with_failover(_base_stream, m1, ctx, opts, [m2])
        async for _ in st1:
            pass
        assert calls == ["p1/m1"]

        # Unpinned cold call goes to faster p2/m2 and records its prefix affinity
        opts2 = SimpleNamespace(session_id="sess_cold")
        st2 = stream_with_failover(_base_stream, m1, ctx, opts2, [m2])
        async for _ in st2:
            pass
        assert calls[1] == "p2/m2"
        pk2 = _resolve_prefix_key(ctx, opts2)
        assert pk2 is not None and singleton.get_pinned_route(pk2) == ("p2", "m2")

    asyncio.run(_run_twice())


def test_gateway_responses_and_messages_thinking_tool_use_and_cache_tokens(
    tmp_path, monkeypatch
) -> None:
    del tmp_path
    from openprogram.runtime.agent_registry import manager
    from openprogram.runtime.context.session_database import default_db
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    specs = {"main": manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0)}
    monkeypatch.setattr(manager, "list_ids", lambda: ["main"])
    monkeypatch.setattr(manager, "get", lambda aid: specs.get(aid))
    monkeypatch.setattr(manager, "get_default", lambda: specs["main"])

    db = default_db()
    sessions: dict[str, dict] = {}
    monkeypatch.setattr(db, "get_session", lambda sid: sessions.get(sid))
    monkeypatch.setattr(
        db,
        "create_session",
        lambda sid, aid, title="", source="api": sessions.setdefault(
            sid, {"session_id": sid, "agent_id": aid, "title": title, "source": source}
        ),
    )

    async def _direct_call(_conv_id, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(conv_work_mod, "run_for_conversation", _direct_call)

    pause_notifications = []

    def _fake_start(
        session_id,
        agent_id,
        text,
        *,
        name="",
        reason_code="",
        on_done=None,
        msg_id="",
        source="api",
        authority=None,
        unattended=True,
        on_event=None,
        notify_on_pause=False,
    ):
        pause_notifications.append(notify_on_pause)
        assert notify_on_pause is True
        del agent_id, text, name, reason_code, source, authority, unattended
        if on_event is not None:
            on_event({
                "type": "chat_response",
                "data": {
                    "type": "stream_event",
                    "session_id": session_id,
                    "msg_id": f"{msg_id}_reply",
                    "event": {"type": "thinking", "thinking": "Inspecting module."},
                },
            })
            on_event({
                "type": "chat_response",
                "data": {
                    "type": "stream_event",
                    "session_id": session_id,
                    "msg_id": f"{msg_id}_reply",
                    "event": {
                        "type": "tool_call",
                        "id": "call_read_1",
                        "name": "read",
                        "input": {"path": "app.py"},
                    },
                },
            })
            on_event({
                "type": "chat_response",
                "data": {
                    "type": "stream_event",
                    "session_id": session_id,
                    "msg_id": f"{msg_id}_reply",
                    "event": {"type": "text", "text": "Done."},
                },
            })
        if on_done is not None:
            on_done(
                _FakeTurnResult(
                    final_text="Done.",
                    usage={
                        "input_tokens": 40,
                        "output_tokens": 15,
                        "cache_read_tokens": 120,
                        "cache_write_tokens": 20,
                    },
                )
            )
        return "exec_12c"

    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_start)

    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    app = FastAPI()
    anthropic_compatible.register(app)
    openai_compatible.register(app)
    hdrs = {"Authorization": f"Bearer {state.token}"}

    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url=BASE) as client:
        invalid = client.post("/v1/responses", headers=hdrs, json={"model": "main", "input": []})
        assert invalid.status_code == 400 and not pause_notifications

        # /v1/responses SSE
        with client.stream(
            "POST",
            "/v1/responses",
            headers=hdrs,
            json={"model": "main", "input": "inspect", "stream": True},
        ) as resp:
            assert resp.status_code == 200
            sse_resp = "".join(resp.iter_text())
        assert "response.reasoning_summary_text.delta" in sse_resp
        assert "Inspecting module." in sse_resp
        assert "response.function_call_arguments.delta" in sse_resp
        assert '"cached_tokens": 120' in sse_resp

        # /v1/messages sync
        ant_sync = client.post(
            "/v1/messages",
            headers=hdrs,
            json={"model": "main", "messages": [{"role": "user", "content": "inspect"}], "max_tokens": 128},
        )
        assert ant_sync.status_code == 200
        ant_body = ant_sync.json()
        block_types = [b["type"] for b in ant_body["content"]]
        assert block_types == ["thinking", "tool_use", "text"]
        assert ant_body["content"][1]["name"] == "read"
        assert ant_body["content"][1]["input"] == {"path": "app.py"}
        assert ant_body["usage"]["cache_read_input_tokens"] == 120
        assert ant_body["usage"]["cache_creation_input_tokens"] == 20
        assert ant_body["stop_reason"] == "tool_use"

        # /v1/messages SSE
        with client.stream(
            "POST",
            "/v1/messages",
            headers=hdrs,
            json={
                "model": "main",
                "messages": [{"role": "user", "content": "inspect"}],
                "max_tokens": 128,
                "stream": True,
            },
        ) as aresp:
            assert aresp.status_code == 200
            ant_sse = "".join(aresp.iter_text())
        assert "thinking_delta" in ant_sse
        assert "input_json_delta" in ant_sse
        assert "text_delta" in ant_sse
        assert '"cache_read_input_tokens": 120' in ant_sse
        assert pause_notifications == [True, True, True]


def test_partial_object_stream_parser_and_sdk_stream_object() -> None:
    parser = PartialObjectStreamParser()
    snapshots = []
    for chunk in (
        '```json\n{"sum',
        'mary": "Fix bug"',
        ', "steps": ["a"',
        ', "b"], "confi',
        'dence": 0.92}\n```',
    ):
        snap = parser.feed(chunk)
        if snap is not None:
            snapshots.append(snap)
    assert len(snapshots) >= 3
    assert snapshots[0] == {"summary": "Fix bug"}
    assert snapshots[-1] == {"summary": "Fix bug", "steps": ["a", "b"], "confidence": 0.92}
    model = parser.finalize(_PlanModel)
    assert isinstance(model, _PlanModel)
    assert model.confidence == pytest.approx(0.92)

    # AsyncSession.stream_object & Session.stream_object integration
    class _MockTurn:
        def __init__(self, deltas: list[str], final_text: str) -> None:
            self._deltas = deltas
            self._final_text = final_text

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for d in self._deltas:
                yield ev.TextDelta(session_id="s1", text=d)

        async def result(self) -> ev.TurnResult:
            return ev.TurnResult(
                session_id="s1",
                text=self._final_text,
                structured_output=None,
                raw={},
            )

    class _MockClient(AsyncOpenProgram):
        def __init__(self) -> None:
            pass

    async def _run_async():
        client = _MockClient()
        sess = client.session("s1")

        async def _fake_send(_text, *, response_format=None, **_opts):
            assert response_format is _PlanModel
            return _MockTurn(
                ['{"summary": "Roll', 'out", "steps": ["1"], ', '"confidence": 0.88}'],
                '{"summary": "Rollout", "steps": ["1"], "confidence": 0.88}',
            )

        sess.send = _fake_send  # type: ignore[method-assign]
        emitted = [item async for item in sess.stream_object("plan", _PlanModel)]
        assert isinstance(emitted[0], dict)
        assert isinstance(emitted[-1], _PlanModel)
        assert emitted[-1].summary == "Rollout"
        assert emitted[-1].confidence == pytest.approx(0.88)

    asyncio.run(_run_async())

    # Sync Session.stream_object wrapper via _Loop
    loop = _Loop()
    try:
        mock_async_client = _MockClient()
        async_sess = mock_async_client.session("s2")

        async def _fake_send_sync(_text, *, response_format=None, **_opts):
            assert response_format is _PlanModel
            return _MockTurn(
                ['{"summary": "Sync"', ', "steps": ["x"], "confidence": 0.95}'],
                '{"summary": "Sync", "steps": ["x"], "confidence": 0.95}',
            )

        async_sess.send = _fake_send_sync  # type: ignore[method-assign]
        sync_sess = Session(loop, async_sess)
        sync_emitted = list(sync_sess.stream_object("plan", _PlanModel))
        assert isinstance(sync_emitted[0], dict)
        assert isinstance(sync_emitted[-1], _PlanModel)
        assert sync_emitted[-1].summary == "Sync"
    finally:
        loop.stop()
