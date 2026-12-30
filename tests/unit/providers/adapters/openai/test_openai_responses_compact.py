"""OpenAI ``POST /responses/compact`` reactive fast-path adapter helper:
eligibility gating, request payload construction, response parsing, round-trip
replay through ``convert_responses_messages``, error/timeout/cancel handling,
and refusal memory.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from openprogram.models.providers.adapters.openai_responses import (
    ResponsesCompactionResult,
    build_responses_compact_payload,
    compact_via_responses_api,
    parse_responses_compact_output,
    reset_responses_compact_fallback,
    supports_responses_compact,
)
from openprogram.models.providers.shared.openai_responses import convert_responses_messages
from openprogram.models.providers.types import (
    AssistantMessage,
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


def _openai_model(model_id: str = "gpt-5", **updates) -> Model:
    base = Model(
        id=model_id,
        name=model_id,
        provider="openai",
        api="openai-responses",
        base_url="https://api.openai.com/v1",
        reasoning=True,
        context_window=200_000,
        max_tokens=16_384,
    )
    return base.model_copy(update=updates) if updates else base


@pytest.fixture(autouse=True)
def _reset_refusal_cache():
    reset_responses_compact_fallback()
    yield
    reset_responses_compact_fallback()


def test_supports_responses_compact_gates_first_party_openai_only():
    assert supports_responses_compact(_openai_model()) is True
    assert supports_responses_compact(_openai_model(base_url=None)) is True

    # Non-first-party base URL excluded unless explicitly allowed
    proxy = _openai_model(base_url="https://relay.example.invalid/v1")
    assert supports_responses_compact(proxy) is False
    assert supports_responses_compact(proxy, allow_custom_base_url=True) is True

    # Non-OpenAI providers & non-Responses APIs excluded
    assert supports_responses_compact(_openai_model(provider="xai", base_url="https://api.x.ai/v1")) is False
    assert supports_responses_compact(_openai_model(provider="github-copilot")) is False
    assert supports_responses_compact(_openai_model(provider="openai-codex", api="openai-codex")) is False
    assert supports_responses_compact(_openai_model(api="openai-completions")) is False


def test_build_responses_compact_payload_includes_instructions_and_cache_options():
    model = _openai_model()
    ctx = Context(
        system_prompt="You are a concise coding assistant.",
        messages=[
            UserMessage(content="inspect main.py", timestamp=1),
            AssistantMessage(
                content=[TextContent(text="Inspecting main.py.")],
                api=model.api, provider=model.provider, model=model.id,
                usage=Usage(), stop_reason="stop", timestamp=2,
            ),
        ],
    )
    payload = build_responses_compact_payload(
        model,
        ctx,
        {"session_id": "sess-1", "cache_retention": "long", "service_tier": "priority"},
    )
    assert payload["model"] == "gpt-5"
    assert payload["instructions"] == "You are a concise coding assistant."
    assert payload["prompt_cache_key"] == "sess-1"
    assert payload["prompt_cache_retention"] == "24h"
    assert payload["service_tier"] == "priority"
    # System prompt travels via top-level instructions, not duplicated in input.
    assert all(item.get("role") not in ("system", "developer") for item in payload["input"])
    assert len(payload["input"]) == 2


def test_parse_output_and_round_trip_replay_same_vs_foreign_model():
    """Parsed encrypted compaction item replays verbatim to the same OpenAI
    Responses model and is dropped safely if the conversation switches models."""
    model = _openai_model("gpt-5")
    payload = {
        "id": "resp_cmp_1",
        "object": "response.compaction",
        "created_at": 1700000000,
        "output": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Fix the auth bug"}],
            },
            {
                "type": "compaction",
                "id": "cmp_abc",
                "encrypted_content": "gAAAAAB_sealed_blob",
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Also add unit tests"}],
            },
        ],
        "usage": {
            "input_tokens": 120_000,
            "output_tokens": 450,
            "total_tokens": 120_450,
            "input_tokens_details": {"cached_tokens": 80_000},
        },
    }

    parsed = parse_responses_compact_output(model, payload)
    assert isinstance(parsed, ResponsesCompactionResult)
    assert parsed.response_id == "resp_cmp_1"
    assert parsed.compaction_count == 1
    assert parsed.sealer_model == "openai/gpt-5"
    assert parsed.usage is not None
    assert (parsed.usage.input, parsed.usage.cache_read, parsed.usage.output) == (40_000, 80_000, 450)
    assert len(parsed.messages) == 3
    assert isinstance(parsed.messages[0], UserMessage)
    assert isinstance(parsed.messages[1], AssistantMessage)
    assert isinstance(parsed.messages[2], UserMessage)

    blk = parsed.messages[1].content[0]
    assert isinstance(blk, ThinkingContent)
    assert blk.redacted is True
    assert json.loads(blk.thinking_signature or "") == {
        "type": "compaction",
        "encrypted_content": "gAAAAAB_sealed_blob",
    }

    # Same model replays exact compaction wire item (without server id).
    same_wire = convert_responses_messages(
        model,
        Context(system_prompt="sys", messages=[*parsed.messages, UserMessage(content="continue", timestamp=9)]),
    )
    compaction_items = [item for item in same_wire if item.get("type") == "compaction"]
    assert compaction_items == [{"type": "compaction", "encrypted_content": "gAAAAAB_sealed_blob"}]

    # Different model drops the opaque encrypted compaction item safely.
    other_model = _openai_model("gpt-4o")
    other_wire = convert_responses_messages(
        other_model,
        Context(system_prompt="sys", messages=[*parsed.messages, UserMessage(content="continue", timestamp=9)]),
    )
    assert not any(item.get("type") == "compaction" for item in other_wire)


@pytest.mark.parametrize("bad_payload", [
    "not a dict",
    {},
    {"output": []},
    {"output": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "only user"}]}]},
    {"output": [{"type": "compaction", "id": "cmp_1"}]},
    {"output": [{"type": "compaction", "encrypted_content": ""}]},
])
def test_parse_output_rejects_malformed_or_missing_compaction(bad_payload):
    with pytest.raises(ValueError):
        parse_responses_compact_output(_openai_model(), bad_payload)


def test_compact_via_responses_api_success_and_usage_recording(monkeypatch):
    model = _openai_model()
    posts: list[tuple[str, dict, dict, float]] = []
    recorded: list[tuple[str, int, int, int]] = []

    class _FakeClient:
        async def post(self, url, *, json, headers, timeout):
            posts.append((url, json, headers, timeout))
            return NS(
                status_code=200,
                text="",
                json=lambda: {
                    "id": "resp_cmp_ok",
                    "object": "response.compaction",
                    "output": [
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "task"}]},
                        {"type": "compaction", "id": "cmp_9", "encrypted_content": "sealed_xyz"},
                    ],
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 120,
                        "input_tokens_details": {"cached_tokens": 200},
                    },
                },
            )

    monkeypatch.setattr(
        "openprogram.models.providers.shared.responses_ws._responses_http_client",
        lambda base, key, hdrs: ("https://api.openai.com/v1", _FakeClient(), {"Authorization": f"Bearer {key}"}),
    )
    monkeypatch.setattr(
        "openprogram.models.providers.usage_port.record_message",
        lambda m, msg, **_kw: recorded.append((m.id, msg.usage.input, msg.usage.cache_read, msg.usage.output)),
    )

    ctx = Context(
        system_prompt="Be precise.",
        messages=[
            UserMessage(content="task", timestamp=1),
            AssistantMessage(
                content=[ToolCall(id="call_1", name="read", arguments={"path": "a.py"})],
                api=model.api, provider=model.provider, model=model.id,
                usage=Usage(), stop_reason="toolUse", timestamp=2,
            ),
            ToolResultMessage(
                tool_call_id="call_1", tool_name="read",
                content=[TextContent(text="content " * 50)], timestamp=3,
            ),
        ],
    )
    result = asyncio.run(
        compact_via_responses_api(
            model,
            ctx,
            SimpleStreamOptions(api_key="sk-test", session_id="s-ok"),
            timeout_s=12.0,
        )
    )
    assert result is not None
    assert result.response_id == "resp_cmp_ok"
    assert result.compaction_count == 1
    assert len(posts) == 1
    url, body, headers, timeout = posts[0]
    assert url == "https://api.openai.com/v1/responses/compact"
    assert body["model"] == "gpt-5"
    assert body["instructions"] == "Be precise."
    assert body["prompt_cache_key"] == "s-ok"
    assert headers["Authorization"] == "Bearer sk-test"
    assert timeout == 12.0
    assert recorded == [("gpt-5", 800, 200, 120)]


def test_compact_via_responses_api_excludes_oauth_and_missing_key(monkeypatch):
    called = False

    def _boom(*_a, **_k):
        nonlocal called
        called = True
        raise AssertionError("HTTP client should not be called")

    monkeypatch.setattr("openprogram.models.providers.shared.responses_ws._responses_http_client", _boom)

    model = _openai_model()
    ctx = Context(messages=[UserMessage(content="hi", timestamp=1)])

    # Missing API key
    assert asyncio.run(compact_via_responses_api(model, ctx, SimpleStreamOptions(api_key=""))) is None
    # OAuth credential kind
    oauth = NS(kind="oauth", base_url=None, headers={}, credential_id="c1")
    assert asyncio.run(
        compact_via_responses_api(model, ctx, SimpleStreamOptions(api_key="tok", credential=oauth))
    ) is None
    assert called is False


@pytest.mark.parametrize("status, body_dict, expects_refusal", [
    (404, {"error": {"message": "Unknown URL /v1/responses/compact"}}, True),
    (405, {"error": {"message": "Method not allowed"}}, True),
    (501, {"error": {"message": "Not implemented"}}, True),
    (400, {"error": {"message": "This model does not support /responses/compact"}}, True),
    (429, {"error": {"message": "Rate limit exceeded"}}, False),
    (500, {"error": {"message": "Internal server error"}}, False),
    (401, {"error": {"message": "Invalid API key"}}, False),
])
def test_compact_via_responses_api_error_handling_and_refusal_memory(monkeypatch, status, body_dict, expects_refusal):
    posts = 0

    class _ErrorClient:
        async def post(self, url, *, json, headers, timeout):
            nonlocal posts
            posts += 1
            return NS(status_code=status, text=str(body_dict), json=lambda: body_dict)

    monkeypatch.setattr(
        "openprogram.models.providers.shared.responses_ws._responses_http_client",
        lambda *_a, **_k: ("https://api.openai.com/v1", _ErrorClient(), {}),
    )

    model = _openai_model()
    ctx = Context(messages=[UserMessage(content="hi", timestamp=1)])
    opts = SimpleStreamOptions(api_key="sk-test")

    assert asyncio.run(compact_via_responses_api(model, ctx, opts, record_usage=False)) is None
    assert posts == 1
    assert supports_responses_compact(model) is (not expects_refusal)

    # Second call skips HTTP completely when refusal was remembered.
    assert asyncio.run(compact_via_responses_api(model, ctx, opts, record_usage=False)) is None
    assert posts == (1 if expects_refusal else 2)


def test_compact_via_responses_api_timeout_network_and_cancel(monkeypatch):
    model = _openai_model()
    ctx = Context(messages=[UserMessage(content="hi", timestamp=1)])

    # 1. Timeout returns None cleanly without poisoning refusal memory.
    class _TimeoutClient:
        async def post(self, *_a, **_k):
            raise TimeoutError("request timed out")

    monkeypatch.setattr(
        "openprogram.models.providers.shared.responses_ws._responses_http_client",
        lambda *_a, **_k: ("https://api.openai.com/v1", _TimeoutClient(), {}),
    )
    assert asyncio.run(compact_via_responses_api(model, ctx, SimpleStreamOptions(api_key="sk-test"))) is None
    assert supports_responses_compact(model) is True

    # 2. Caller signal already set raises CancelledError immediately.
    sig = asyncio.Event()
    sig.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(compact_via_responses_api(model, ctx, SimpleStreamOptions(api_key="sk-test", signal=sig)))


def test_parse_output_preserves_function_call_and_output_through_round_trip():
    """Preserved ``function_call`` (with both ``id`` and ``call_id``) and its
    ``function_call_output`` keep matching composite IDs and ``stop_reason='toolUse'``
    so ``convert_responses_messages`` never drops the tool output as orphaned."""
    model = _openai_model("gpt-5")
    payload = {
        "id": "resp_cmp_tools",
        "object": "response.compaction",
        "output": [
            {"type": "compaction", "id": "cmp_1", "encrypted_content": "sealed_tools_ctx"},
            {
                "type": "function_call",
                "id": "fc_999",
                "call_id": "call_abc",
                "name": "read",
                "arguments": '{"path": "app.py"}',
            },
            {
                "type": "function_call_output",
                "call_id": "call_abc",
                "output": "def main(): return 42",
            },
        ],
    }

    parsed = parse_responses_compact_output(model, payload)
    assert len(parsed.messages) == 2
    asst, tr = parsed.messages
    assert isinstance(asst, AssistantMessage)
    assert asst.stop_reason == "toolUse"
    assert isinstance(tr, ToolResultMessage)
    assert tr.is_error is False
    assert tr.tool_name == "read"
    assert tr.tool_call_id == "call_abc|fc_999"
    assert tr.content[0].text == "def main(): return 42"

    wire = convert_responses_messages(
        model,
        Context(system_prompt="sys", messages=[*parsed.messages, UserMessage(content="next", timestamp=9)]),
    )
    fc_items = [item for item in wire if item.get("type") == "function_call"]
    fco_items = [item for item in wire if item.get("type") == "function_call_output"]
    assert fc_items == [{
        "type": "function_call",
        "call_id": "call_abc",
        "id": "fc_999",
        "name": "read",
        "arguments": '{"path": "app.py"}',
    }]
    assert fco_items == [{
        "type": "function_call_output",
        "call_id": "call_abc",
        "output": "def main(): return 42",
    }]


@pytest.mark.parametrize("url, expected", [
    (None, True),
    ("", True),
    ("   ", True),
    ("https://api.openai.com/v1", True),
    ("https://api.openai.com:443/v1", True),
    ("http://api.openai.com/v1", False),
    ("https://api.openai.com:8443/v1", False),
    ("https://user:pass@api.openai.com/v1", False),
    ("http://[::1", False),
    ("https://api.openai.com.evil.example/v1", False),
])
def test_first_party_openai_url_strict_validation(url, expected):
    model = _openai_model(base_url=url)
    assert supports_responses_compact(model, base_url=url) is expected
