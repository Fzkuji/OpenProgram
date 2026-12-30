"""Anthropic server-side context management edits (``clear_tool_uses_20250919``
and ``clear_thinking_20251015``) wire payloads, cache-preservation boundaries,
beta header gating, OAuth/proxy exclusion, and HTTP 400 fallback memory.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.shared.simple_options import claude_supports_context_editing
from openprogram.models.providers.types import (
    AssistantMessage,
    CompactionContent,
    Context,
    Model,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from openprogram.state import settings
from tests.support.request_wire import sdk_body


def _claude_model(model_id: str = "claude-sonnet-4-6", **updates) -> Model:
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
    def __init__(self, text: str = "ok", *, context_management: dict | None = None) -> None:
        self._text = text
        self._context_management = context_management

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
            context_management=self._context_management,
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
def _clean_state(monkeypatch):
    anthropic.reset_context_editing_fallback()
    anthropic.reset_mid_conversation_effort_fallback()
    monkeypatch.delenv("OPENPROGRAM_ANTHROPIC_CONTEXT_EDITS", raising=False)
    monkeypatch.delenv("OPENPROGRAM_ANTHROPIC_SERVER_COMPACT", raising=False)
    cfg: dict = {}
    monkeypatch.setattr(settings.user_config, "read_config", lambda: cfg)
    monkeypatch.setattr(settings.user_config, "update_config", lambda mut: mut(cfg))
    yield cfg
    anthropic.reset_context_editing_fallback()
    anthropic.reset_mid_conversation_effort_fallback()


def _send(monkeypatch, model: Model, context: Context, options: SimpleStreamOptions, *, stream_factory=None):
    sent_bodies: list[dict] = []
    client_flags: list[dict] = []

    def stream(**kwargs):
        sent_bodies.append(sdk_body(kwargs))
        return stream_factory(len(sent_bodies)) if stream_factory else _OkStream()

    def build_client(*args, **kwargs):
        client_flags.append(dict(kwargs))
        return NS(messages=NS(stream=stream)), bool(kwargs.get("is_oauth_override", False))

    monkeypatch.setattr(anthropic, "_build_client", build_client)

    async def run():
        return [ev async for ev in anthropic.stream_simple(model, context, options)]

    events = asyncio.run(run())
    return sent_bodies, client_flags, events


@pytest.mark.parametrize("model_id, supported", [
    ("claude-opus-4-6", True),
    ("claude-opus-4-6[1m]", True),
    ("claude-sonnet-4-6", True),
    ("claude-opus-4-5-20251101", True),
    ("claude-sonnet-4-5", True),
    ("claude-opus-4-20250514", True),
    ("claude-haiku-4-5-20251001", True),
    ("claude-opus-5", True),
    ("claude-haiku-5-5", True),
    ("claude-mythos-preview", True),
    ("claude-3-7-sonnet-20250219", False),
    ("claude-3-5-sonnet-20241022", False),
    ("claude-3-opus-20240229", False),
    ("claude-unlisted", False),
    ("gpt-5", False),
])
def test_model_eligibility_for_context_editing(model_id: str, supported: bool):
    assert claude_supports_context_editing(model_id) is supported
    model = _claude_model(model_id)
    assert anthropic.supports_context_editing(model) is supported


def test_oauth_non_anthropic_and_custom_proxy_never_send_context_edits(monkeypatch):
    """OAuth tokens, custom proxy base URLs, and non-Anthropic providers must
    never emit ``context_management`` edits or the context-management beta."""
    base_msgs = [UserMessage(content="inspect " * 100, timestamp=1)]
    ctx = Context(system_prompt="sys", messages=base_msgs)

    # 1. OAuth token (sk-ant-oat prefix)
    model = _claude_model("claude-sonnet-4-6")
    bodies, flags, _ = _send(
        monkeypatch, model, ctx,
        SimpleStreamOptions(api_key="sk-ant-oat01-secret", context_edits="auto"),
    )
    assert "context_management" not in bodies[0]
    assert flags[0]["context_management"] is False

    # 2. Custom proxy base URL
    proxy_model = _claude_model("claude-sonnet-4-6", base_url="https://proxy.corp.example/v1")
    bodies, flags, _ = _send(
        monkeypatch, proxy_model, ctx,
        SimpleStreamOptions(api_key="sk-ant-api-test", context_edits="auto"),
    )
    assert "context_management" not in bodies[0]
    assert flags[0]["context_management"] is False

    # 3. Non-Anthropic provider speaking anthropic-messages (e.g. minimax / relay)
    third_party = _claude_model("claude-sonnet-4-6", provider="openrouter")
    bodies, flags, _ = _send(
        monkeypatch, third_party, ctx,
        SimpleStreamOptions(api_key="sk-or-test", context_edits="auto"),
    )
    assert "context_management" not in bodies[0]
    assert flags[0]["context_management"] is False

    # 4. Credential object marked oauth even with non-oat api_key
    oauth_cred = NS(kind="oauth", base_url=None, headers={}, credential_id="c1")
    bodies, flags, _ = _send(
        monkeypatch, model, ctx,
        SimpleStreamOptions(api_key="plain-token", credential=oauth_cred, context_edits="auto"),
    )
    assert "context_management" not in bodies[0]
    assert flags[0]["context_management"] is False


def test_build_client_attaches_context_management_beta_without_duplicating_1m(monkeypatch):
    seen_headers: list[dict] = []

    class _FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            seen_headers.append(kwargs.get("default_headers") or {})

    monkeypatch.setattr(anthropic, "_sdk", lambda: NS(AsyncAnthropic=_FakeAsyncAnthropic))
    monkeypatch.setattr(anthropic, "_shared_http_client", lambda *_a, **_k: object())

    m_std = _claude_model("claude-sonnet-4-6")
    m_1m = _claude_model("claude-opus-4-6[1m]")

    anthropic._build_client(m_std, "sk-ant-api-test", context_management=False)
    anthropic._build_client(m_std, "sk-ant-api-test", context_management=True)
    anthropic._build_client(m_1m, "sk-ant-api-test", context_management=True)

    betas0 = seen_headers[0]["anthropic-beta"].split(",")
    betas1 = seen_headers[1]["anthropic-beta"].split(",")
    betas2 = seen_headers[2]["anthropic-beta"].split(",")

    assert anthropic._BETA_CONTEXT_MANAGEMENT not in betas0
    assert betas1.count(anthropic._BETA_CONTEXT_MANAGEMENT) == 1
    assert betas2.count(anthropic._BETA_CONTEXT_MANAGEMENT) == 1


def test_auto_mode_preserves_cache_below_threshold_and_activates_thinking_clear_above(monkeypatch):
    """In ``auto`` mode:
    - Below threshold: emits ``clear_tool_uses_20250919`` with high input-token
      trigger + ``clear_at_least`` + ``exclude_tools`` (no-op on server while
      below trigger, keeping prefix cache warm) and omits ``clear_thinking_20251015``.
    - Above threshold with thinking enabled and >2 thinking turns: emits
      ``clear_thinking_20251015`` FIRST, followed by ``clear_tool_uses_20250919``.
    - With thinking disabled: omits ``clear_thinking_20251015`` even above threshold.
    """
    model = _claude_model("claude-sonnet-4-6", context_window=200_000)

    def _thinking_turn(idx: int, body_text: str):
        return [
            UserMessage(content=f"q{idx}", timestamp=idx),
            AssistantMessage(
                content=[
                    ThinkingContent(thinking=f"plan {idx}", thinking_signature=f"sig_{idx}"),
                    ToolCall(id=f"c_{idx}", name="read", arguments={"path": f"f{idx}.py"}),
                ],
                api=model.api, provider=model.provider, model=model.id,
                usage=Usage(), stop_reason="toolUse", timestamp=idx,
            ),
            ToolResultMessage(
                tool_call_id=f"c_{idx}", tool_name="read",
                content=[TextContent(text=body_text)], timestamp=idx,
            ),
        ]

    # Small history (< 120K trigger): cache-warm intra-epoch turn.
    small_msgs = [m for i in range(4) for m in _thinking_turn(i, "small result")]
    small_msgs.append(UserMessage(content="next", timestamp=99))
    bodies, flags, _ = _send(
        monkeypatch, model, Context(system_prompt="sys", messages=small_msgs),
        SimpleStreamOptions(api_key="sk-ant-api-test", reasoning="high", context_edits="auto"),
    )
    assert flags[0]["context_management"] is True
    edits = bodies[0]["context_management"]["edits"]
    assert [e["type"] for e in edits] == ["clear_tool_uses_20250919"]
    tool_edit = edits[0]
    assert tool_edit["trigger"] == {"type": "input_tokens", "value": 120_000}
    assert tool_edit["keep"] == {"type": "tool_uses", "value": 6}
    assert tool_edit["clear_at_least"] == {"type": "input_tokens", "value": 8_192}
    assert tool_edit["exclude_tools"] == ["tool_search", "context_manage"]

    # Large history (>= 120K estimated tokens = >= 480K chars) + 4 thinking turns.
    big_chunk = "x" * 140_000
    large_msgs = [m for i in range(4) for m in _thinking_turn(i, big_chunk)]
    large_msgs.append(UserMessage(content="next", timestamp=99))
    bodies_big, flags_big, _ = _send(
        monkeypatch, model, Context(system_prompt="sys", messages=large_msgs),
        SimpleStreamOptions(api_key="sk-ant-api-test", reasoning="high", context_edits="auto"),
    )
    assert flags_big[0]["context_management"] is True
    edits_big = bodies_big[0]["context_management"]["edits"]
    assert [e["type"] for e in edits_big] == ["clear_thinking_20251015", "clear_tool_uses_20250919"]
    assert edits_big[0] == {"type": "clear_thinking_20251015", "keep": {"type": "thinking_turns", "value": 2}}

    # Same large history with reasoning disabled: never emit clear_thinking_20251015.
    bodies_nothink, _, _ = _send(
        monkeypatch, model, Context(system_prompt="sys", messages=large_msgs),
        SimpleStreamOptions(api_key="sk-ant-api-test", reasoning=None, context_edits="auto"),
    )
    assert [e["type"] for e in bodies_nothink[0]["context_management"]["edits"]] == ["clear_tool_uses_20250919"]

    # tools_only mode omits clear_thinking_20251015 even when reasoning is enabled & large.
    bodies_tools_only, _, _ = _send(
        monkeypatch, model, Context(system_prompt="sys", messages=large_msgs),
        SimpleStreamOptions(api_key="sk-ant-api-test", reasoning="high", context_edits="tools_only"),
    )
    assert [e["type"] for e in bodies_tools_only[0]["context_management"]["edits"]] == ["clear_tool_uses_20250919"]


def test_explicit_dict_list_and_coexistence_with_compact_20260112(monkeypatch):
    """Explicit dict/list configs normalize cleanly, enforce Anthropic edit
    ordering (clear_thinking -> clear_tool_uses -> compact_20260112), honor
    optional ``trigger_tokens`` gate on clear_thinking, and preserve
    ``compact_20260112`` alongside context edits."""
    model = _claude_model("claude-opus-4-6")
    ctx = Context(
        system_prompt="sys",
        messages=[
            UserMessage(content="a", timestamp=1),
            AssistantMessage(
                content=[CompactionContent(content="summary"), TextContent(text="b")],
                api=model.api, provider=model.provider, model=model.id,
                usage=Usage(), stop_reason="stop", timestamp=2,
            ),
            UserMessage(content="c", timestamp=3),
        ],
    )

    # Deliberately pass clear_tool_uses BEFORE clear_thinking in a list.
    custom_edits = [
        {
            "type": "clear_tool_uses_20250919",
            "trigger": 90_000,
            "keep": 4,
            "clear_at_least": 5_000,
            "exclude_tools": ["tool_search"],
            "clear_tool_inputs": True,
        },
        {
            "type": "clear_thinking_20251015",
            "keep": "all",
        },
    ]
    bodies, flags, _ = _send(
        monkeypatch, model, ctx,
        SimpleStreamOptions(
            api_key="sk-ant-api-test",
            reasoning="high",
            server_compaction=True,
            compact_trigger={"type": "input_tokens", "value": 150_000},
            context_edits=custom_edits,
        ),
    )
    assert flags[0]["context_management"] is True
    assert flags[0]["compact"] is True
    edits = bodies[0]["context_management"]["edits"]
    assert [e["type"] for e in edits] == [
        "clear_thinking_20251015",
        "clear_tool_uses_20250919",
        "compact_20260112",
    ]
    assert edits[0] == {"type": "clear_thinking_20251015", "keep": {"type": "all"}}
    assert edits[1] == {
        "type": "clear_tool_uses_20250919",
        "trigger": {"type": "input_tokens", "value": 90_000},
        "keep": {"type": "tool_uses", "value": 4},
        "clear_at_least": {"type": "input_tokens", "value": 5_000},
        "exclude_tools": ["tool_search"],
        "clear_tool_inputs": True,
    }
    assert edits[2] == {
        "type": "compact_20260112",
        "trigger": {"type": "input_tokens", "value": 150_000},
    }

    # Dict form with trigger_tokens cache gate on clear_thinking: withheld when below gate.
    plain_ctx = Context(system_prompt="sys", messages=[UserMessage(content="a", timestamp=1)])
    bodies_gated, _, _ = _send(
        monkeypatch, model, plain_ctx,
        SimpleStreamOptions(
            api_key="sk-ant-api-test",
            reasoning="high",
            context_edits={
                "clear_thinking": {"keep": 3, "trigger_tokens": 50_000},
                "clear_tool_uses": {"trigger": {"type": "tool_uses", "value": 10}, "keep": 3},
            },
        ),
    )
    edits_gated = bodies_gated[0]["context_management"]["edits"]
    assert [e["type"] for e in edits_gated] == ["clear_tool_uses_20250919"]
    assert edits_gated[0]["trigger"] == {"type": "tool_uses", "value": 10}
    assert edits_gated[0]["keep"] == {"type": "tool_uses", "value": 3}


def test_env_and_live_setting_precedence(monkeypatch, _clean_state):
    """Per-request option > env var > live setting (default ``off``)."""
    model = _claude_model("claude-sonnet-4-6")
    ctx = Context(system_prompt="sys", messages=[UserMessage(content="hello", timestamp=1)])

    # Default off
    bodies, flags, _ = _send(monkeypatch, model, ctx, SimpleStreamOptions(api_key="sk-ant-api-test"))
    assert "context_management" not in bodies[0]
    assert flags[0]["context_management"] is False

    # Live setting "tools_only"
    res = settings.set_setting("context.anthropic_context_edits", "tools_only")
    assert res == {"applied": "live", "value": "tools_only"}
    bodies, flags, _ = _send(monkeypatch, model, ctx, SimpleStreamOptions(api_key="sk-ant-api-test"))
    assert flags[0]["context_management"] is True
    assert [e["type"] for e in bodies[0]["context_management"]["edits"]] == ["clear_tool_uses_20250919"]

    # Per-request False overrides live setting
    bodies, flags, _ = _send(
        monkeypatch, model, ctx, SimpleStreamOptions(api_key="sk-ant-api-test", context_edits=False),
    )
    assert "context_management" not in bodies[0]
    assert flags[0]["context_management"] is False

    # Env var overrides live setting
    monkeypatch.setenv("OPENPROGRAM_ANTHROPIC_CONTEXT_EDITS", "off")
    bodies, flags, _ = _send(monkeypatch, model, ctx, SimpleStreamOptions(api_key="sk-ant-api-test"))
    assert "context_management" not in bodies[0]

    monkeypatch.setenv("OPENPROGRAM_ANTHROPIC_CONTEXT_EDITS", "auto")
    bodies, flags, _ = _send(monkeypatch, model, ctx, SimpleStreamOptions(api_key="sk-ant-api-test"))
    assert flags[0]["context_management"] is True


@pytest.mark.parametrize("error_msg", [
    "Unexpected value(s) 'context-management-2025-06-27' for the 'anthropic-beta' header",
    "context_management.edits.0: clear_tool_uses_20250919 is not enabled for this account",
    "clear_thinking_20251015: Extra inputs are not permitted",
])
def test_400_fallback_drops_context_edits_remembers_refusal_and_preserves_compact(monkeypatch, error_msg):
    """HTTP 400 rejecting context edits retries once cleanly without duplicate
    EventStart, remembers refusal for later calls, and preserves compact_20260112
    when explicitly requested."""
    model = _claude_model("claude-opus-4-6")
    ctx = Context(system_prompt="sys", messages=[UserMessage(content="go", timestamp=1)])

    def factory(call_num: int):
        if call_num == 1:
            return _FailingStream(_Fake400Error(error_msg))
        return _OkStream("recovered ok")

    bodies, flags, events = _send(
        monkeypatch, model, ctx,
        SimpleStreamOptions(
            api_key="sk-ant-api-test",
            context_edits="auto",
            server_compaction=True,
        ),
        stream_factory=factory,
    )
    assert len(bodies) == 2
    assert flags[0]["context_management"] is True
    assert flags[1]["context_management"] is False
    assert [e["type"] for e in bodies[0]["context_management"]["edits"]] == [
        "clear_tool_uses_20250919",
        "compact_20260112",
    ]
    # Fallback drops clear_tool_uses_20250919 while keeping compact_20260112 intact.
    assert [e["type"] for e in bodies[1]["context_management"]["edits"]] == ["compact_20260112"]
    assert sum(1 for ev in events if ev.type == "start") == 1
    assert any(ev.type == "done" and ev.message.content[0].text == "recovered ok" for ev in events)
    assert anthropic.supports_context_editing(model) is False

    # Subsequent turn skips context_edits immediately without hitting 400 again.
    bodies2, flags2, events2 = _send(
        monkeypatch, model, ctx,
        SimpleStreamOptions(api_key="sk-ant-api-test", context_edits="auto"),
    )
    assert len(bodies2) == 1
    assert flags2[0]["context_management"] is False
    assert "context_management" not in bodies2[0]
    assert any(ev.type == "done" for ev in events2)


def test_unrelated_400_does_not_fallback_or_poison_context_edits(monkeypatch):
    model = _claude_model("claude-sonnet-4-6")
    ctx = Context(system_prompt="sys", messages=[UserMessage(content="go", timestamp=1)])

    with pytest.raises(_Fake400Error, match="prompt is too long"):
        _send(
            monkeypatch, model, ctx,
            SimpleStreamOptions(api_key="sk-ant-api-test", context_edits="auto"),
            stream_factory=lambda _: _FailingStream(
                _Fake400Error("prompt is too long: 250000 tokens > 200000 maximum")
            ),
        )
    assert anthropic.supports_context_editing(model) is True


def test_coexistence_with_mid_conversation_effort_and_independent_400_fallback(monkeypatch):
    """When BOTH mid-conversation effort and context edits are active, a 400
    naming context_management falls back ONLY context edits while keeping
    mid-conversation effort active, and a second 400 naming mid-conversation
    effort falls back mid-conversation effort cleanly on the third attempt."""
    model = _claude_model("claude-sonnet-4-6")
    u1 = UserMessage(content="turn 1", effort="medium", timestamp=1)
    a1 = AssistantMessage(
        content=[TextContent(text="r1")],
        api=model.api, provider=model.provider, model=model.id,
        usage=Usage(), stop_reason="stop", timestamp=2,
    )
    u2 = UserMessage(content="turn 2", effort="high", timestamp=3)
    ctx = Context(system_prompt="sys", messages=[u1, a1, u2])

    announced: list[tuple[str | None, str]] = []
    monkeypatch.setattr(
        "openprogram.models.providers.usage_port.expect_break",
        lambda sid, cause: announced.append((sid, cause)),
    )

    def factory(call_num: int):
        if call_num == 1:
            return _FailingStream(_Fake400Error("clear_tool_uses_20250919 not enabled"))
        if call_num == 2:
            return _FailingStream(_Fake400Error("messages.2.role: Input should be 'user' or 'assistant'"))
        return _OkStream("both fell back ok")

    bodies, flags, events = _send(
        monkeypatch, model, ctx,
        SimpleStreamOptions(
            api_key="sk-ant-api-test",
            reasoning="high",
            session_id="s-both",
            context_edits="auto",
        ),
        stream_factory=factory,
    )
    assert len(bodies) == 3
    # Attempt 1: both on
    assert flags[0]["context_management"] is True and flags[0]["mid_conversation_output_config"] is True
    # Attempt 2: only context edits dropped; mid-conv effort preserved
    assert flags[1]["context_management"] is False and flags[1]["mid_conversation_output_config"] is True
    assert "context_management" not in bodies[1]
    assert bodies[1]["output_config"] == {"effort": "medium"}
    # Attempt 3: both dropped; top-level effort becomes "high"
    assert flags[2]["context_management"] is False and flags[2]["mid_conversation_output_config"] is False
    assert bodies[2]["output_config"] == {"effort": "high"}
    assert sum(1 for ev in events if ev.type == "start") == 1
    assert any(ev.type == "done" and ev.message.content[0].text == "both fell back ok" for ev in events)
    assert announced == [("s-both", "effort_switch")]
    assert anthropic.supports_context_editing(model) is False
    assert anthropic.supports_mid_conversation_effort(model) is False


def test_prebuilt_matches_typed_sdk_with_context_edits(monkeypatch):
    """``context_management`` edits serialized via ``prebuilt`` produce exact
    byte-for-byte parity with the typed Anthropic SDK call."""
    from tests.support import request_wire as wire

    model = _claude_model("claude-opus-4-6")
    ctx = Context(system_prompt="s", messages=[UserMessage(content="hi", timestamp=0)])
    opts = SimpleStreamOptions(
        api_key="sk-ant-api-test",
        reasoning="high",
        context_edits=[
            {"type": "clear_thinking_20251015", "keep": {"type": "thinking_turns", "value": 2}},
            {"type": "clear_tool_uses_20250919", "trigger": 80_000, "keep": 4},
        ],
    )
    sent = wire.sent_over(monkeypatch, model, ctx, opts)
    with monkeypatch.context() as patch:
        patch.setattr(anthropic, "prebuilt", lambda params: params)
        typed = wire.sent_over(monkeypatch, model, ctx, opts)

    assert sent.body == typed.body
    body = sent.json()
    assert [e["type"] for e in body["context_management"]["edits"]] == [
        "clear_thinking_20251015",
        "clear_tool_uses_20250919",
    ]
    assert anthropic._BETA_CONTEXT_MANAGEMENT in sent.headers.get("anthropic-beta", "")


def test_default_trigger_follows_live_auto_compact_settings(_clean_state):
    """``_default_context_edit_trigger_tokens`` reads ``settings.auto_compact_tokens``
    so custom ``context.auto_compact_percent`` and ``context.auto_compact_token_limit``
    shift the threshold accordingly."""
    m_200k = _claude_model("claude-sonnet-4-6", context_window=200_000)
    m_1m = _claude_model("claude-opus-4-6[1m]", context_window=1_000_000)

    # Defaults: 200K * 80% * 75% = 120K; 1M capped at 400K * 75% = 300K.
    assert anthropic._default_context_edit_trigger_tokens(m_200k) == 120_000
    assert anthropic._default_context_edit_trigger_tokens(m_1m) == 300_000

    # Lowering auto_compact_percent to 60% shifts 200K -> 120K * 75% = 90K.
    assert settings.set_setting("context.auto_compact_percent", 60)["value"] == 60
    assert anthropic._default_context_edit_trigger_tokens(m_200k) == 90_000

    # Setting auto_compact_token_limit to 200K shifts 1M -> 200K * 75% = 150K.
    assert settings.set_setting("context.auto_compact_token_limit", 200_000)["value"] == 200_000
    assert anthropic._default_context_edit_trigger_tokens(m_1m) == 150_000


def test_generic_400_fallback_does_not_cross_poison_or_poison_on_unrelated_extra_forbidden(monkeypatch):
    """Generic beta/extra_forbidden 400s must:
    1. Restore context edits and disable ONLY mid-conversation effort when only
       mid-conversation effort was rejected (zero cross-poisoning).
    2. Poison NEITHER refusal cache when an unrelated ``extra_forbidden`` 400
       persists across retries.
    """
    model = _claude_model("claude-sonnet-4-6")
    u1 = UserMessage(content="turn 1", effort="medium", timestamp=1)
    a1 = AssistantMessage(
        content=[TextContent(text="r1")],
        api=model.api, provider=model.provider, model=model.id,
        usage=Usage(), stop_reason="stop", timestamp=2,
    )
    u2 = UserMessage(content="turn 2", effort="high", timestamp=3)
    ctx = Context(system_prompt="sys", messages=[u1, a1, u2])

    # Case 1: Only mid-conversation effort causes generic beta 400.
    # Attempt 1 (ctx=True, mid=True) -> fails; Attempt 2 (ctx=False, mid=True) -> fails;
    # Attempt 3 (ctx=True, mid=False) -> succeeds! Context edits MUST stay enabled!
    sent_flags: list[tuple[bool, bool]] = []

    def build_client_case1(*args, **kwargs):
        ctx_on = bool(kwargs.get("context_management"))
        mid_on = bool(kwargs.get("mid_conversation_output_config"))
        sent_flags.append((ctx_on, mid_on))

        def stream(**_params):
            if mid_on:
                return _FailingStream(_Fake400Error("anthropic-beta: unexpected value for beta header"))
            return _OkStream("mid-only refused ok")

        return NS(messages=NS(stream=stream)), False

    monkeypatch.setattr(anthropic, "_build_client", build_client_case1)
    events1 = asyncio.run(
        _collect_stream(
            model, ctx,
            SimpleStreamOptions(api_key="sk-ant-api-test", reasoning="high", session_id="s-gen1", context_edits="auto"),
        )
    )
    assert sent_flags == [(True, True), (False, True), (True, False)]
    assert any(ev.type == "done" and ev.message.content[0].text == "mid-only refused ok" for ev in events1)
    assert anthropic.supports_context_editing(model) is True
    assert anthropic.supports_mid_conversation_effort(model) is False

    # Case 2: Unrelated extra_forbidden 400 fails on every combination -> NEITHER poisoned!
    anthropic.reset_context_editing_fallback()
    anthropic.reset_mid_conversation_effort_fallback()
    seen_case2: list[tuple[bool, bool]] = []

    def build_client_case2(*args, **kwargs):
        seen_case2.append((bool(kwargs.get("context_management")), bool(kwargs.get("mid_conversation_output_config"))))
        return NS(messages=NS(stream=lambda **_p: _FailingStream(_Fake400Error("extra_forbidden: bogus_field")))), False

    monkeypatch.setattr(anthropic, "_build_client", build_client_case2)
    with pytest.raises(_Fake400Error, match="extra_forbidden"):
        asyncio.run(
            _collect_stream(
                model, ctx,
                SimpleStreamOptions(api_key="sk-ant-api-test", reasoning="high", session_id="s-gen2", context_edits="auto"),
            )
        )
    assert seen_case2 == [(True, True), (False, True), (True, False), (False, False)]
    assert anthropic.supports_context_editing(model) is True
    assert anthropic.supports_mid_conversation_effort(model) is True


async def _collect_stream(model: Model, ctx: Context, opts: SimpleStreamOptions):
    return [ev async for ev in anthropic.stream_simple(model, ctx, opts)]


@pytest.mark.parametrize("url, expected", [
    (None, True),
    ("", True),
    ("   ", True),
    ("https://api.anthropic.com", True),
    ("https://api.anthropic.com:443/v1", True),
    ("http://api.anthropic.com", False),
    ("https://api.anthropic.com:8443", False),
    ("https://user:pass@api.anthropic.com", False),
    ("http://[::1", False),
    ("https://api.anthropic.com.evil.example", False),
])
def test_first_party_anthropic_url_strict_validation(url, expected):
    assert anthropic._is_first_party_anthropic_url(url) is expected
    model = _claude_model("claude-sonnet-4-6", base_url=url)
    assert anthropic.supports_context_editing(model, base_url=url) is expected
    assert anthropic.supports_mid_conversation_effort(model, base_url=url) is expected
