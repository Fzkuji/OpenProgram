"""Wave 1 Commit 1B unit regression tests for model adapters, reasoning flags, and overflow/usage."""
from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    Model,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    Usage,
    UserMessage,
)


def _model(provider: str = "anthropic", model_id: str = "claude-sonnet-4-5", api: str = "anthropic-messages") -> Model:
    return Model(id=model_id, name=model_id, api=api, provider=provider, base_url="https://api.example.com")


# ---------------------------------------------------------------------------
# 1. opts.reasoning == "off" normalization across budget + adapters
# ---------------------------------------------------------------------------

def test_reasoning_off_returns_zero_budget_and_bedrock_omits_thinking():
    from openprogram.models.providers.adapters.amazon_bedrock.amazon_bedrock import (
        _build_additional_model_request_fields,
    )
    from openprogram.models.providers.streaming.budget import reasoning_budget

    model = _model("amazon-bedrock", "anthropic.claude-sonnet-4-5-20250929-v1:0", "bedrock-converse-stream")
    assert reasoning_budget(SimpleStreamOptions(reasoning="off"), model) == 0
    assert reasoning_budget(SimpleNamespace(reasoning="none"), model) == 0
    assert _build_additional_model_request_fields(model, {"reasoning": "off"}) is None
    assert _build_additional_model_request_fields(model, {"reasoning": "none"}) is None


def test_anthropic_reasoning_off_preserves_temperature_and_omits_thinking(monkeypatch):
    from openprogram.models.providers.adapters.anthropic import anthropic as ant

    captured: dict = {}

    class _FakeStream:
        def __init__(self, params):
            captured["params"] = params

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def get_final_message(self):
            return SimpleNamespace(
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0),
            )

    class _FakeClient:
        def __init__(self):
            self.messages = SimpleNamespace(stream=lambda **kwargs: _FakeStream(kwargs))

    monkeypatch.setattr(ant, "_build_client", lambda *a, **k: (_FakeClient(), False))

    async def _run():
        ctx = Context(messages=[UserMessage(content="hi", timestamp=0)])
        opts = SimpleStreamOptions(api_key="sk-ant-test", reasoning="off", temperature=0.3)
        events = []
        async for ev in ant.stream_simple(_model("anthropic", "claude-sonnet-4-5"), ctx, opts):
            events.append(ev)
        return events

    asyncio.run(_run())
    assert "thinking" not in captured["params"]
    assert "output_config" not in captured["params"]
    assert captured["params"]["temperature"] == 0.3


def test_google_reasoning_off_and_thinking_only_models():
    from openprogram.models.providers.adapters.google.google import _build_config

    ctx = Context(messages=[UserMessage(content="hi", timestamp=0)])
    # These Gemini models all think; the catalog marks them reasoning-capable, and a model
    # that is not gets no thinking config at all.
    flash = _model("google", "gemini-2.5-flash", "google-generative-ai").model_copy(update={"reasoning": True})
    cfg_off = _build_config(flash, ctx, SimpleStreamOptions(reasoning="off"))
    assert cfg_off.thinking_config is not None
    assert cfg_off.thinking_config.thinking_budget == 0

    # Thinking-only models reject thinking_budget=0 with HTTP 400
    pro25 = _model("google", "gemini-2.5-pro", "google-generative-ai").model_copy(update={"reasoning": True})
    cfg_pro = _build_config(pro25, ctx, SimpleStreamOptions(reasoning=None))
    assert cfg_pro.thinking_config is None

    pro3 = _model("google", "gemini-3-pro-preview", "google-generative-ai").model_copy(update={"reasoning": True})
    cfg_g3 = _build_config(pro3, ctx, SimpleStreamOptions(reasoning="off"))
    assert cfg_g3.thinking_config is None


# ---------------------------------------------------------------------------
# 2. AWS Bedrock image base64 -> bytes
# ---------------------------------------------------------------------------

def test_bedrock_image_block_decodes_base64_to_bytes():
    from openprogram.models.providers.adapters.amazon_bedrock.amazon_bedrock import (
        _create_image_block_bedrock,
    )

    raw = b"\x89PNG\r\n\x1a\npayload"
    encoded = base64.b64encode(raw).decode("ascii")
    block = _create_image_block_bedrock("image/png", encoded)
    assert block["format"] == "png"
    assert isinstance(block["source"]["bytes"], bytes)
    assert block["source"]["bytes"] == raw


# ---------------------------------------------------------------------------
# 3. Anthropic _cap_breakpoints, thinking_delta signature preservation, usage
# ---------------------------------------------------------------------------

def test_anthropic_cap_breakpoints_never_exceeds_four():
    from openprogram.models.providers.adapters.anthropic.anthropic import _cap_breakpoints

    tools = [
        {"name": "t1", "cache_control": {"type": "ephemeral"}},
        {"name": "t2", "cache_control": {"type": "ephemeral"}},
        {"name": "t3", "cache_control": {"type": "ephemeral"}},
    ]
    system = [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "m1", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": [{"type": "text", "text": "m2", "cache_control": {"type": "ephemeral"}}]},
    ]
    _cap_breakpoints(system, tools, messages)
    total = (
        sum("cache_control" in t for t in tools)
        + sum("cache_control" in s for s in system)
        + sum("cache_control" in b for m in messages for b in m["content"])
    )
    assert total <= 4
    # Final message breakpoint is highest-value and must be retained
    assert "cache_control" in messages[-1]["content"][0]


def test_anthropic_thinking_delta_preserves_signature_and_fallback_usage_sets_totals(monkeypatch):
    from openprogram.models.providers.adapters.anthropic import anthropic as ant

    events_to_emit = [
        SimpleNamespace(
            type="message_start",
            message=SimpleNamespace(
                usage=SimpleNamespace(
                    input_tokens=100, output_tokens=0,
                    cache_read_input_tokens=50, cache_creation_input_tokens=20,
                ),
            ),
        ),
        SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(type="thinking")),
        SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(type="thinking_delta", thinking="step1 ")),
        SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(type="signature_delta", signature="sigA")),
        SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(type="thinking_delta", thinking="step2")),
        SimpleNamespace(type="content_block_stop", index=0),
        SimpleNamespace(
            type="message_delta",
            delta=SimpleNamespace(stop_reason="end_turn"),
            usage=SimpleNamespace(output_tokens=15),
        ),
    ]

    class _FakeStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            self._it = iter(events_to_emit)
            return self

        async def __anext__(self):
            try:
                return next(self._it)
            except StopIteration:
                raise StopAsyncIteration

        async def get_final_message(self):
            raise RuntimeError("stream closed before final message")

    class _FakeClient:
        def __init__(self):
            self.messages = SimpleNamespace(stream=lambda **_kwargs: _FakeStream())

    monkeypatch.setattr(ant, "_build_client", lambda *a, **k: (_FakeClient(), False))

    async def _run():
        ctx = Context(messages=[UserMessage(content="hi", timestamp=0)])
        opts = SimpleStreamOptions(api_key="sk-ant-test")
        out = []
        async for ev in ant.stream_simple(_model("anthropic", "claude-sonnet-4-5"), ctx, opts):
            out.append(ev)
        return out

    ev_list = asyncio.run(_run())
    done_ev = [e for e in ev_list if e.type == "done"][-1]
    thinking_blk = done_ev.message.content[0]
    assert isinstance(thinking_blk, ThinkingContent)
    assert thinking_blk.thinking == "step1 step2"
    assert thinking_blk.thinking_signature == "sigA"
    assert done_ev.message.usage.total_tokens == 100 + 15 + 50 + 20
    assert done_ev.message.usage.tokens_reported is True


# ---------------------------------------------------------------------------
# 4. Google tool call ID preservation + overflow/responses clamps
# ---------------------------------------------------------------------------

def test_google_stream_preserves_fc_id_and_uses_unique_fallback(monkeypatch):
    from google import genai
    from openprogram.models.providers.adapters.google import google as gg

    chunks = [
        SimpleNamespace(
            usage_metadata=None,
            prompt_feedback=None,
            candidates=[
                SimpleNamespace(
                    finish_reason=None,
                    grounding_metadata=None,
                    content=SimpleNamespace(parts=[
                        SimpleNamespace(function_call=SimpleNamespace(id="fc_provider_123", name="read", args={"path": "a"}), text=None, thought=False),
                        SimpleNamespace(function_call=SimpleNamespace(name="grep", args={"pattern": "x"}), text=None, thought=False),
                    ]),
                )
            ],
        )
    ]

    async def _gen_stream(**_kw):
        async def _iter():
            for c in chunks:
                yield c
        return _iter()

    fake_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_gen_stream)))
    monkeypatch.setattr(genai, "Client", lambda **_kw: fake_client)
    monkeypatch.setattr(
        "openprogram.models.providers.http_transport.http_client.build_google_http_options",
        lambda *a, **k: None,
    )

    async def _run():
        ctx = Context(messages=[UserMessage(content="hi", timestamp=0)])
        opts = SimpleStreamOptions(api_key="AIza-test")
        out = []
        async for ev in gg.stream_simple(_model("google", "gemini-2.5-flash", "google-generative-ai"), ctx, opts):
            out.append(ev)
        return out

    events = asyncio.run(_run())
    done = [e for e in events if e.type == "done"][-1]
    assert done.message.content[0].id == "fc_provider_123"
    assert done.message.content[1].id != "call_1_grep"
    assert "grep" in done.message.content[1].id


def test_overflow_includes_cache_write_error_text_and_413_and_responses_clamps():
    from openprogram.models.providers.failures.overflow import is_context_overflow, is_overflow_error

    msg = AssistantMessage(
        role="assistant",
        content=[TextContent(text="ok")],
        api="anthropic-messages",
        provider="anthropic",
        model="claude-sonnet-4-5",
        usage=Usage(input=50, cache_read=20, cache_write=100),
        stop_reason="stop",
        timestamp=0,
    )
    assert is_context_overflow(msg, context_window=150) is True

    class _ProviderErr(Exception):
        error_text = "HTTP 413 Payload Too Large"

    assert is_overflow_error(_ProviderErr("request failed")) is True
    assert is_overflow_error(RuntimeError("API error: HTTP 413 Payload Too Large")) is True
    assert is_overflow_error(RuntimeError("processed 413 tokens")) is False


def test_http_client_cleanup_loop_ignores_gc_on_foreign_loop():
    from openprogram.models.providers.http_transport import http_client as hc

    loop_a = asyncio.new_event_loop()
    foreign = asyncio.new_event_loop()
    fake = object()
    key = ("test-gc", "consumer", "https://example.invalid", None, False, loop_a)
    try:
        hc._shared[key] = fake
        asyncio.set_event_loop(loop_a)
        coro = hc._cleanup_loop(loop_a)
        coro.send(None)
        loop_a.close()
        asyncio.set_event_loop(foreign)
        # Closing the unawaited coroutine while another loop is active must not raise.
        coro.close()
        assert key not in hc._shared
    finally:
        with hc._shared_lock:
            hc._shared.pop(key, None)
            hc._loop_cleanup_tasks.pop(loop_a, None)
        asyncio.set_event_loop(None)
        if not loop_a.is_closed():
            loop_a.close()
        foreign.close()


def test_openai_responses_clamps_negative_input_tokens():
    from openprogram.models.providers.shared.openai_responses import process_responses_stream
    from openprogram.models.providers.streams.event_stream import EventStream

    output = AssistantMessage.empty(_model("openai", "gpt-5", "openai-responses"))
    stream = EventStream()

    async def _events():
        yield {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                    "input_tokens_details": {"cached_tokens": 25},
                },
            },
        }

    asyncio.run(process_responses_stream(_events(), output, stream, _model("openai", "gpt-5", "openai-responses")))
    assert output.usage.input == 0
    assert output.usage.cache_read == 25
