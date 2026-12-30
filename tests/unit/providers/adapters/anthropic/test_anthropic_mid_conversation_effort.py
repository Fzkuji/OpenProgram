"""Anthropic mid-conversation ``output_config.effort`` cache preservation and 400 fallback.

Verifies:
1. Toggling reasoning effort mid-conversation on first-party Anthropic adaptive
   models keeps top-level ``output_config.effort`` pinned to the active epoch's
   baseline effort and emits ``{"role": "system", "content": [], "output_config":
   {"effort": <new>}}`` delta turns with beta
   ``mid-conversation-output-config-2026-07-01``, producing 0 prefix breaks.
2. Full multi-turn ``TurnBench`` conversations persist ``turn_effort`` on DAG
   user nodes and keep 0 prefix breaks across multiple effort switches.
3. HTTP 400 rejection of the beta or ``role: "system"`` message triggers a clean
   single retry falling back to top-level ``output_config.effort`` without a
   duplicate ``EventStart``, announces ``expect_break(session_id, "effort_switch")``,
   reopens the capture slot, and remembers the refusal for later requests.
4. Unrelated HTTP 400 errors (e.g. context overflow) do NOT trigger the fallback.
5. ``branch_settings.write_branch_settings`` suppresses premature
   ``expect_break("effort_switch")`` for first-party Anthropic adaptive models
   switching between active effort levels, while keeping it for non-Anthropic
   models, ``off`` toggles, and models that fell back after 400.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.recording.capture import capturing
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    Model,
    SimpleStreamOptions,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from openprogram.models.usage import prefix_fingerprint
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from tests.support.request_bytes import install_bench, lookup_tool, reply
from tests.support.request_wire import sdk_body


def _adaptive_model(model_id: str = "claude-sonnet-4-6", **updates) -> Model:
    base = Model(
        id=model_id,
        name=model_id,
        provider="anthropic",
        api="anthropic-messages",
        base_url="https://api.anthropic.com",
        reasoning=True,
        thinking_levels=["low", "medium", "high", "max"],
        default_thinking_level="medium",
        context_window=200_000,
    )
    return base.model_copy(update=updates) if updates else base


class _OkStream:
    def __init__(self, text: str = "ok") -> None:
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def __aiter__(self):
        events = [
            NS(type="content_block_start", index=0, content_block=NS(type="text")),
            NS(type="content_block_delta", index=0, delta=NS(type="text_delta", text=self._text)),
            NS(type="content_block_stop", index=0),
            NS(type="message_delta", delta=NS(stop_reason="end_turn"), usage=NS(output_tokens=2)),
            NS(type="message_stop"),
        ]
        self._it = iter(events)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def get_final_message(self):
        return NS(
            usage=NS(input_tokens=10, output_tokens=2, cache_read_input_tokens=0, cache_creation_input_tokens=0),
            stop_reason="end_turn",
        )


class _Fake400Error(Exception):
    def __init__(self, message: str, *, status_code: int = 400, err_type: str = "invalid_request_error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = {"type": "error", "error": {"type": err_type, "message": message}}


class _FailingStream:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def __aenter__(self):
        raise self._exc

    async def __aexit__(self, *args):
        return None


@pytest.fixture(autouse=True)
def _reset_fallback():
    anthropic.reset_mid_conversation_effort_fallback()
    yield
    anthropic.reset_mid_conversation_effort_fallback()


def _send_turn(monkeypatch, model: Model, messages: list, reasoning: str | None, *, session_id: str = "s1"):
    sent_bodies: list[dict] = []
    client_flags: list[dict] = []

    def stream(**kwargs):
        sent_bodies.append(sdk_body(kwargs))
        return _OkStream()

    def build_client(*args, **kwargs):
        client_flags.append(dict(kwargs))
        return NS(messages=NS(stream=stream)), False

    monkeypatch.setattr(anthropic, "_build_client", build_client)

    async def run():
        with capturing(send=True) as captured:
            events = [
                ev async for ev in anthropic.stream_simple(
                    model,
                    Context(system_prompt="You are helpful.", messages=messages),
                    SimpleStreamOptions(api_key="sk-ant-test", reasoning=reasoning, session_id=session_id),
                )
            ]
        return events, captured

    events, captured = asyncio.run(run())
    assert len(sent_bodies) == 1 and len(captured) == 1
    return sent_bodies[0], client_flags[0], captured[0], events


def test_mid_conversation_effort_switch_preserves_top_level_and_zero_prefix_breaks(monkeypatch, tmp_path):
    """Switching effort medium -> high -> high -> low keeps top-level
    output_config.effort pinned to 'medium' and emits role:'system' deltas."""
    model = _adaptive_model()
    a_reply = lambda text: AssistantMessage(  # noqa: E731
        content=[TextContent(text=text)],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=0,
    )

    u1 = UserMessage(content="turn 1", effort="medium", timestamp=1)
    u2 = UserMessage(content="turn 2", effort="high", timestamp=2)
    u3 = UserMessage(content="turn 3", effort="high", timestamp=3)
    u4 = UserMessage(content="turn 4", effort="low", timestamp=4)

    body1, flags1, cap1, _ = _send_turn(monkeypatch, model, [u1], "medium")
    body2, flags2, cap2, _ = _send_turn(monkeypatch, model, [u1, a_reply("r1"), u2], "high")
    body3, flags3, cap3, _ = _send_turn(monkeypatch, model, [u1, a_reply("r1"), u2, a_reply("r2"), u3], "high")
    body4, flags4, cap4, _ = _send_turn(
        monkeypatch, model, [u1, a_reply("r1"), u2, a_reply("r2"), u3, a_reply("r3"), u4], "low",
    )

    # Turn 1: single effort -> no beta, no system turn, top-level medium.
    assert body1["output_config"] == {"effort": "medium"}
    assert flags1["mid_conversation_output_config"] is False
    assert [m["role"] for m in body1["messages"]] == ["user"]

    # Turn 2: switched to high -> top-level stays medium, beta enabled, system turn before u2.
    assert body2["output_config"] == {"effort": "medium"}
    assert flags2["mid_conversation_output_config"] is True
    assert [m["role"] for m in body2["messages"]] == ["user", "assistant", "system", "user"]
    assert body2["messages"][2] == {"role": "system", "content": [], "output_config": {"effort": "high"}}

    # Turn 3: stays high -> no extra system turn before u3, Turn 2's system turn preserved.
    assert body3["output_config"] == {"effort": "medium"}
    assert flags3["mid_conversation_output_config"] is True
    assert [m["role"] for m in body3["messages"]] == ["user", "assistant", "system", "user", "assistant", "user"]

    # Turn 4: switched to low -> top-level STILL medium, new system turn before u4.
    assert body4["output_config"] == {"effort": "medium"}
    assert flags4["mid_conversation_output_config"] is True
    assert [m["role"] for m in body4["messages"]] == [
        "user", "assistant", "system", "user", "assistant", "user", "assistant", "system", "user",
    ]
    assert body4["messages"][7] == {"role": "system", "content": [], "output_config": {"effort": "low"}}

    # Prefix fingerprint reports 0 breaks across all 4 turns.
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="s1", call_kind="chat", agent_id="main")
    checks = [
        prefix_fingerprint.settle_check(
            prefix_fingerprint.check_request(cap, context=lane, ledger=ledger, now=float(i)),
            None,
            ledger=ledger,
        )
        for i, cap in enumerate((cap1, cap2, cap3, cap4))
    ]
    assert [c.break_cause for c in checks] == [None, None, None, None]


def test_build_client_attaches_mid_conversation_output_config_beta(monkeypatch):
    """``_build_client`` adds ``mid-conversation-output-config-2026-07-01`` only
    when ``mid_conversation_output_config=True``."""
    seen_headers: list[dict] = []

    class _FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            seen_headers.append(kwargs.get("default_headers") or {})

    monkeypatch.setattr(anthropic, "_sdk", lambda: NS(AsyncAnthropic=_FakeAsyncAnthropic))
    monkeypatch.setattr(anthropic, "_shared_http_client", lambda *_a, **_k: object())
    model = _adaptive_model()

    anthropic._build_client(model, "sk-ant-api-test", mid_conversation_output_config=False)
    anthropic._build_client(model, "sk-ant-api-test", mid_conversation_output_config=True)

    assert anthropic._BETA_MID_CONVERSATION_OUTPUT_CONFIG not in seen_headers[0]["anthropic-beta"]
    assert anthropic._BETA_MID_CONVERSATION_OUTPUT_CONFIG in seen_headers[1]["anthropic-beta"]


def test_turn_bench_effort_switches_persist_on_dag_and_keep_prefix(monkeypatch, tmp_path):
    """End-to-end multi-turn TurnBench on claude-sonnet-4-6 toggling effort
    medium -> high -> high -> low preserves prefix cache with 0 breaks."""
    class Nothing:
        def search(self, query, **_kwargs):
            return ""

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Nothing())
    bench = install_bench(monkeypatch, tmp_path, "anthropic", [lookup_tool()])
    model = _adaptive_model()
    bench.model = model
    from openprogram.runtime.conversation import turn_runtime as D
    monkeypatch.setattr(D, "_resolve_model", lambda profile, override=None: model)
    monkeypatch.setattr("openprogram.models.providers.catalog.models.get_model",
                        lambda provider, model_id: model if model_id == model.id else None)

    bench.turn("q1", reply(model, TextContent(text="a1")), thinking_effort="medium")
    bench.turn("q2", reply(model, TextContent(text="a2")), thinking_effort="high")
    bench.turn("q3", reply(model, TextContent(text="a3")), thinking_effort="high")
    bench.turn("q4", reply(model, TextContent(text="a4")), thinking_effort="low")

    assert len(bench.requests) == 4
    assert [r.body["output_config"]["effort"] for r in bench.requests] == ["medium", "medium", "medium", "medium"]
    assert any(
        m.get("role") == "system" and (m.get("output_config") or {}).get("effort") == "high"
        for m in bench.requests[1].body["messages"]
    )
    assert any(
        m.get("role") == "system" and (m.get("output_config") or {}).get("effort") == "low"
        for m in bench.requests[3].body["messages"]
    )

    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")
    checks = [
        prefix_fingerprint.settle_check(
            prefix_fingerprint.check_request(req, context=lane, ledger=ledger, now=float(i)),
            None,
            ledger=ledger,
        )
        for i, req in enumerate(bench.requests)
    ]
    assert [c.break_cause for c in checks] == [None, None, None, None]


@pytest.mark.parametrize("error_msg", [
    "Unexpected value(s) 'mid-conversation-output-config-2026-07-01' for the 'anthropic-beta' header",
    "messages.2.role: Input should be 'user' or 'assistant'",
    "messages.2.output_config: Extra inputs are not permitted",
])
def test_400_fallback_retries_top_level_effort_once_and_remembers_refusal(monkeypatch, error_msg):
    """When the endpoint returns HTTP 400 rejecting the beta or system turn,
    the adapter retries once with top-level output_config.effort, emits no
    duplicate EventStart, announces effort_switch, and caches the refusal."""
    model = _adaptive_model()
    calls: list[dict] = []
    flags: list[dict] = []
    announced: list[tuple[str | None, str]] = []

    monkeypatch.setattr(
        "openprogram.models.providers.usage_port.expect_break",
        lambda sid, cause: announced.append((sid, cause)),
    )

    def stream(**kwargs):
        body = sdk_body(kwargs)
        calls.append(body)
        if len(calls) == 1:
            return _FailingStream(_Fake400Error(error_msg))
        return _OkStream("fallback ok")

    def build_client(*args, **kwargs):
        flags.append(dict(kwargs))
        return NS(messages=NS(stream=stream)), False

    monkeypatch.setattr(anthropic, "_build_client", build_client)

    u1 = UserMessage(content="turn 1", effort="medium", timestamp=1)
    a1 = AssistantMessage(
        content=[TextContent(text="r1")],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=2,
    )
    u2 = UserMessage(content="turn 2", effort="high", timestamp=3)

    async def run(msgs, effort):
        return [
            ev async for ev in anthropic.stream_simple(
                model,
                Context(system_prompt="sys", messages=msgs),
                SimpleStreamOptions(api_key="sk-ant-test", reasoning=effort, session_id="s-fallback"),
            )
        ]

    events = asyncio.run(run([u1, a1, u2], "high"))
    assert len(calls) == 2
    assert flags[0]["mid_conversation_output_config"] is True
    assert flags[1]["mid_conversation_output_config"] is False
    assert calls[0]["output_config"] == {"effort": "medium"}
    assert calls[1]["output_config"] == {"effort": "high"}
    assert any(m.get("role") == "system" for m in calls[0]["messages"])
    assert not any(m.get("role") == "system" for m in calls[1]["messages"])
    assert sum(1 for ev in events if ev.type == "start") == 1
    assert any(ev.type == "done" and ev.message.content[0].text == "fallback ok" for ev in events)
    assert announced == [("s-fallback", "effort_switch")]
    assert anthropic.supports_mid_conversation_effort(model) is False

    # Subsequent turn skips mid-conversation beta directly without another 400.
    a2 = AssistantMessage(
        content=[TextContent(text="r2")],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=4,
    )
    u3 = UserMessage(content="turn 3", effort="low", timestamp=5)
    events3 = asyncio.run(run([u1, a1, u2, a2, u3], "low"))
    assert len(calls) == 3
    assert flags[2]["mid_conversation_output_config"] is False
    assert calls[2]["output_config"] == {"effort": "low"}
    assert not any(m.get("role") == "system" for m in calls[2]["messages"])
    assert any(ev.type == "done" for ev in events3)


def test_unrelated_400_does_not_trigger_effort_fallback(monkeypatch):
    """Context-overflow or unrelated 400 errors propagate untouched without
    poisoning mid-conversation effort capability."""
    model = _adaptive_model()
    calls = 0

    def stream(**kwargs):
        nonlocal calls
        calls += 1
        return _FailingStream(_Fake400Error("prompt is too long: 250000 tokens > 200000 maximum"))

    monkeypatch.setattr(anthropic, "_build_client", lambda *a, **k: (NS(messages=NS(stream=stream)), False))

    u1 = UserMessage(content="turn 1", effort="medium", timestamp=1)
    a1 = AssistantMessage(
        content=[TextContent(text="r1")],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=2,
    )
    u2 = UserMessage(content="turn 2", effort="high", timestamp=3)

    async def run():
        return [
            ev async for ev in anthropic.stream_simple(
                model,
                Context(system_prompt="sys", messages=[u1, a1, u2]),
                SimpleStreamOptions(api_key="sk-ant-test", reasoning="high", session_id="s-err"),
            )
        ]

    with pytest.raises(_Fake400Error, match="prompt is too long"):
        asyncio.run(run())
    assert calls == 1
    assert anthropic.supports_mid_conversation_effort(model) is True


def test_legacy_turns_and_thinking_off_reset_effort_baseline(monkeypatch):
    """Legacy turns without ``effort`` stay on top-level output_config; toggling
    through ``off`` starts a fresh baseline on the next enabled turn."""
    model = _adaptive_model()
    a1 = AssistantMessage(
        content=[TextContent(text="r1")],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=0,
    )

    # Legacy Turn 1 has effort=None -> stay on top-level output_config.effort.
    legacy_body, legacy_flags, _, _ = _send_turn(
        monkeypatch, model, [UserMessage(content="old", timestamp=1), a1, UserMessage(content="new", effort="high", timestamp=2)], "high",
    )
    assert legacy_body["output_config"] == {"effort": "high"}
    assert legacy_flags["mid_conversation_output_config"] is False
    assert not any(m.get("role") == "system" for m in legacy_body["messages"])

    # medium -> off -> high -> low: Turn 3 ("high") resets baseline to "high",
    # so Turn 4 ("low") pins top-level "high" and emits system(low) only.
    msgs = [
        UserMessage(content="t1", effort="medium", timestamp=1), a1,
        UserMessage(content="t2", effort="off", timestamp=2), a1,
        UserMessage(content="t3", effort="high", timestamp=3), a1,
        UserMessage(content="t4", effort="low", timestamp=4),
    ]
    body4, flags4, _, _ = _send_turn(monkeypatch, model, msgs, "low")
    assert body4["output_config"] == {"effort": "high"}
    assert flags4["mid_conversation_output_config"] is True
    sys_turns = [m for m in body4["messages"] if m.get("role") == "system"]
    assert sys_turns == [{"role": "system", "content": [], "output_config": {"effort": "low"}}]


def test_branch_settings_effort_switch_expect_break_guard(monkeypatch, tmp_path):
    """``write_branch_settings`` skips ``expect_break("effort_switch")`` for
    active-to-active switches on first-party Anthropic adaptive models, but
    announces it for non-Anthropic models, ``off`` toggles, and refused models."""
    from openprogram.interfaces.server import branch_settings
    from openprogram.runtime.context.session_database import SessionDB

    db = SessionDB(tmp_path / "sessions")
    db.create_session("s-anth", "main")
    db.create_session("s-oai", "main")
    db.update_branch_config("s-anth", None, {
        "provider_override": "anthropic", "model_override": "claude-sonnet-4-6", "thinking_effort": "medium",
    })
    db.update_branch_config("s-oai", None, {
        "provider_override": "openai", "model_override": "gpt-5", "thinking_effort": "medium",
    })

    anth_model = _adaptive_model("claude-sonnet-4-6")
    oai_model = Model(
        id="gpt-5", name="gpt-5", provider="openai", api="openai-responses",
        base_url="https://api.openai.com/v1", reasoning=True,
    )
    announced: list[tuple[str | None, str]] = []
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(branch_settings, "refresh_mirror", lambda sid: db.get_session(sid) or {})
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.models.get_model",
        lambda p, m: anth_model if (p, m) == ("anthropic", "claude-sonnet-4-6") else oai_model if (p, m) == ("openai", "gpt-5") else None,
    )
    monkeypatch.setattr(
        "openprogram.models.usage.prefix_fingerprint.expect_break",
        lambda sid, cause, **_kw: announced.append((sid, cause)),
    )

    # 1. Anthropic adaptive medium -> high: cache preserved, no expect_break.
    branch_settings.write_branch_settings("s-anth", {}, {"thinking_effort": "high"})
    assert announced == []

    # 2. Anthropic adaptive high -> off: mutates top-level thinking, announces expect_break.
    branch_settings.write_branch_settings("s-anth", {}, {"thinking_effort": "off"})
    assert announced == [("s-anth", "effort_switch")]

    # 3. Anthropic adaptive off -> medium: mutates top-level thinking, announces expect_break.
    branch_settings.write_branch_settings("s-anth", {}, {"thinking_effort": "medium"})
    assert announced == [("s-anth", "effort_switch"), ("s-anth", "effort_switch")]

    # 4. Anthropic adaptive after 400 refusal: announces expect_break.
    anthropic._note_mid_conversation_effort_refused(anth_model)
    branch_settings.write_branch_settings("s-anth", {}, {"thinking_effort": "high"})
    assert len(announced) == 3

    # 5. OpenAI Responses medium -> high: always announces expect_break.
    branch_settings.write_branch_settings("s-oai", {}, {"thinking_effort": "high"})
    assert announced[-1] == ("s-oai", "effort_switch")

    # 6. Legacy session (active epoch has completed user turn lacking turn_effort)
    # announces expect_break because adapter falls back to top-level output_config.
    anthropic.reset_mid_conversation_effort_fallback()
    announced.clear()
    db.create_session("s-legacy", "main")
    db.update_branch_config("s-legacy", None, {
        "provider_override": "anthropic", "model_override": "claude-sonnet-4-6", "thinking_effort": "medium",
    })
    db.append_message("s-legacy", {"id": "lu1", "role": "user", "content": "old turn", "predecessor": "ROOT"})
    db.append_message("s-legacy", {"id": "la1", "role": "assistant", "content": "old reply", "predecessor": "lu1"})
    branch_settings.write_branch_settings("s-legacy", {}, {"thinking_effort": "high"})
    assert announced == [("s-legacy", "effort_switch")]

    # 7. Legacy session after compaction (fresh post-summary epoch) does NOT
    # announce expect_break, nor does a session whose completed turn has turn_effort.
    announced.clear()
    db.append_message(
        "s-legacy",
        {
            "id": "lsum",
            "role": "assistant",
            "token_model": "context/summary",
            "content": "summary",
            "predecessor": "la1",
            "covers_ids": ["lu1", "la1"],
        },
    )
    branch_settings.write_branch_settings("s-legacy", {}, {"thinking_effort": "low"})
    assert announced == []

    db.create_session("s-modern", "main")
    db.update_branch_config("s-modern", None, {
        "provider_override": "anthropic", "model_override": "claude-sonnet-4-6", "thinking_effort": "medium",
    })
    db.append_message("s-modern", {
        "id": "mu1", "role": "user", "content": "new turn", "predecessor": "ROOT", "turn_effort": "medium",
    })
    db.append_message("s-modern", {"id": "ma1", "role": "assistant", "content": "new reply", "predecessor": "mu1"})
    branch_settings.write_branch_settings("s-modern", {}, {"thinking_effort": "high"})
    assert announced == []


def test_oauth_and_proxy_effort_switch_announces_break_without_beta(monkeypatch):
    """OAuth tokens and non-first-party base_urls keep effort on top-level
    ``output_config.effort`` (never attaching the beta header or role:system
    turns) and announce ``effort_switch`` ONLY on the initial request of a turn
    where effort actually changed (never on later tool rounds or unchanged turns)."""
    announced: list[tuple[str | None, str]] = []
    monkeypatch.setattr(
        "openprogram.models.providers.usage_port.expect_break",
        lambda sid, cause: announced.append((sid, cause)),
    )

    model = _adaptive_model()
    seen_betas: list[bool] = []
    sent_params: list[dict] = []

    def fake_build_client(m, api_key, **kwargs):
        seen_betas.append(bool(kwargs.get("mid_conversation_output_config")))

        def stream(**params):
            sent_params.append(params)
            return _OkStream("done")

        return NS(messages=NS(stream=stream)), bool(kwargs.get("is_oauth_override", False))

    monkeypatch.setattr(anthropic, "_build_client", fake_build_client)

    u1 = UserMessage(content="turn 1", effort="high", timestamp=1)
    a1 = AssistantMessage(
        content=[TextContent(text="r1")],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=2,
    )
    u2 = UserMessage(content="turn 2", effort="low", timestamp=3)
    a2_tool = AssistantMessage(
        content=[ToolCall(id="call_1", name="lookup", arguments={})],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="toolUse", timestamp=4,
    )
    tr2 = ToolResultMessage(
        tool_call_id="call_1", tool_name="lookup", content=[TextContent(text="ok")], is_error=False, timestamp=5,
    )
    a2_done = AssistantMessage(
        content=[TextContent(text="r2")],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=6,
    )
    u3 = UserMessage(content="turn 3", effort="low", timestamp=7)

    async def _send(msgs, reasoning):
        return [
            ev async for ev in anthropic.stream_simple(
                model,
                Context(system_prompt="You are helpful.", messages=msgs),
                SimpleStreamOptions(api_key="sk-ant-oat01-oauth-token", reasoning=reasoning, session_id="s-oauth"),
            )
        ]

    # Turn 2 Round 1: high -> low announces effort_switch ONCE.
    events = asyncio.run(_send([u1, a1, u2], "low"))
    assert any(ev.type == "done" for ev in events)
    assert seen_betas == [False]
    body = sent_params[0]["extra_body"]
    assert body["output_config"] == {"effort": "low"}
    assert len(body["messages"]) == 3
    assert all(m.get("role") != "system" for m in body["messages"])
    assert announced == [("s-oauth", "effort_switch")]

    # Turn 2 Round 2 (tool round): must NOT announce again.
    asyncio.run(_send([u1, a1, u2, a2_tool, tr2], "low"))
    assert announced == [("s-oauth", "effort_switch")]

    # Turn 3 Round 1 (unchanged effort "low"): must NOT announce again.
    asyncio.run(_send([u1, a1, u2, a2_done, u3], "low"))
    assert announced == [("s-oauth", "effort_switch")]


@pytest.mark.parametrize(
    "sequence",
    [
        pytest.param([("off", "q1"), ("high", "q2"), ("low", "q3")], id="off_first"),
        pytest.param([("medium", "q1"), ("off", "q2"), ("high", "q3"), ("low", "q4")], id="medium_off_reset"),
    ],
)
def test_turn_bench_off_to_active_and_medium_off_high_low_reset_baseline(sequence, monkeypatch, tmp_path):
    """Real TurnBench turns with ``thinking_effort='off'`` persist
    ``turn_effort='off'`` on the DAG so ``off -> high -> low`` and
    ``medium -> off -> high -> low`` establish a fresh baseline at ``high``
    and keep 0 prefix breaks on ``high -> low``."""
    class Nothing:
        def search(self, query, **_kwargs):
            return ""

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Nothing())

    bench = install_bench(monkeypatch, tmp_path, "anthropic", [lookup_tool()])
    model = _adaptive_model()
    bench.model = model
    from openprogram.runtime.conversation import turn_runtime as D
    monkeypatch.setattr(D, "_resolve_model", lambda profile, override=None, _m=model: _m)
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.models.get_model",
        lambda provider, model_id, _m=model: _m if model_id == _m.id else None,
    )

    turns = []
    for idx, (eff, prompt) in enumerate(sequence, start=1):
        turns.append(bench.turn(prompt, reply(model, TextContent(text=f"a{idx}")), thinking_effort=eff))

    # Verify the "off" turn actually persisted turn_effort="off" on its user node.
    off_idx = next(i for i, (eff, _) in enumerate(sequence) if eff == "off")
    graph = bench.db.graph("c1")
    assert (graph.nodes[turns[off_idx].user_msg_id].metadata or {}).get("turn_effort") == "off"

    # Final two requests are high -> low: top-level stays "high", delta emits "low",
    # and prefix fingerprint sees 0 breaks on the high -> low transition.
    high_req = bench.requests[-2]
    low_req = bench.requests[-1]
    assert high_req.body["output_config"] == {"effort": "high"}
    assert low_req.body["output_config"] == {"effort": "high"}
    assert any(
        m.get("role") == "system" and (m.get("output_config") or {}).get("effort") == "low"
        for m in low_req.body["messages"]
    )

    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")
    c_high = prefix_fingerprint.settle_check(
        prefix_fingerprint.check_request(high_req, context=lane, ledger=ledger, now=1.0),
        None,
        ledger=ledger,
    )
    c_low = prefix_fingerprint.settle_check(
        prefix_fingerprint.check_request(low_req, context=lane, ledger=ledger, now=2.0),
        None,
        ledger=ledger,
    )
    assert c_high.break_cause is None
    assert c_low.break_cause is None


def test_abandoned_turn_before_effort_switch_merges_users_with_alternating_roles(monkeypatch):
    """If an abandoned user turn precedes a turn with an effort switch,
    ``_merge_adjacent_user_messages`` hoists the ``role: 'system'`` delta ahead
    of the merged user message (replacing any earlier system delta) so roles
    strictly alternate without ``user -> system -> user``."""
    model = _adaptive_model()
    a1 = AssistantMessage(
        content=[TextContent(text="r1")],
        api=model.api, provider=model.provider, model=model.id, usage=Usage(), stop_reason="stop", timestamp=2,
    )

    # Case 1: u2 (same effort, abandoned) -> u3 (switched effort)
    msgs_one = [
        UserMessage(content="t1", effort="medium", timestamp=1),
        a1,
        UserMessage(content="abandoned", effort="medium", timestamp=3),
        UserMessage(content="follow-up", effort="high", timestamp=4),
    ]
    body1, flags1, _, _ = _send_turn(monkeypatch, model, msgs_one, "high")
    assert flags1["mid_conversation_output_config"] is True
    assert body1["output_config"] == {"effort": "medium"}
    assert [m["role"] for m in body1["messages"]] == ["user", "assistant", "system", "user"]
    assert body1["messages"][2] == {"role": "system", "content": [], "output_config": {"effort": "high"}}
    merged_texts = [b["text"] for b in body1["messages"][3]["content"] if b.get("type") == "text"]
    assert merged_texts == ["abandoned", "follow-up"]

    # Case 2: u2 (switched to low, abandoned) -> u3 (switched to high) -> single system(high)
    msgs_two = [
        UserMessage(content="t1", effort="medium", timestamp=1),
        a1,
        UserMessage(content="abandoned", effort="low", timestamp=3),
        UserMessage(content="follow-up", effort="high", timestamp=4),
    ]
    body2, flags2, _, _ = _send_turn(monkeypatch, model, msgs_two, "high")
    assert flags2["mid_conversation_output_config"] is True
    assert [m["role"] for m in body2["messages"]] == ["user", "assistant", "system", "user"]
    assert body2["messages"][2] == {"role": "system", "content": [], "output_config": {"effort": "high"}}
