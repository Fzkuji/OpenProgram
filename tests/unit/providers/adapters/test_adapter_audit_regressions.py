"""Regression tests for provider adapter, schema dialect, and structured-output fixes."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from openprogram.models.providers.adapters.amazon_bedrock import amazon_bedrock
from openprogram.models.providers.adapters.anthropic import anthropic
from openprogram.models.providers.adapters.azure_openai_responses import azure_openai_responses
from openprogram.models.providers.adapters.google import google as google_adapter
from openprogram.models.providers.adapters.google_gemini_cli import google_gemini_cli as gcli
from openprogram.models.providers.adapters.openai_codex import openai_codex
from openprogram.models.providers.adapters.openai_completions import openai_completions
from openprogram.models.providers.adapters.openai_responses import openai_responses
from openprogram.models.providers.catalog.api_registry import get_structured_output_capabilities
from openprogram.models.providers.catalog.register import register_builtins
from openprogram.models.providers.schema.strict import fixup_for_strict
from openprogram.models.providers.shared.google import convert_messages as convert_google_messages
from openprogram.models.providers.shared.media_budget import IMAGE_OMITTED
from openprogram.models.providers.shared.openai_responses import (
    convert_responses_messages,
    process_responses_stream,
)
from openprogram.models.providers.shared.simple_options import (
    apply_on_payload,
    claude_sampling_refused,
    claude_supports_adaptive_thinking,
)
from openprogram.models.providers.structured_output import (
    StructuredOutputUnsupportedError,
    negotiate_structured_output,
    normalize_response_format,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    AudioContent,
    Context,
    ImageContent,
    Model,
    ModelCost,
    SimpleStreamOptions,
    TextContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
    VideoContent,
)

_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


class _Collector:
    def __init__(self) -> None:
        self.events: list = []

    def push(self, event) -> None:
        self.events.append(event)


def _model(
    api: str,
    provider: str,
    model_id: str,
    *,
    base_url: str = "https://example.invalid/v1",
    reasoning: bool = False,
    input_modalities: list[str] | None = None,
    structured_output: bool | None = None,
    cost: ModelCost | None = None,
) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api=api,
        provider=provider,
        base_url=base_url,
        reasoning=reasoning,
        input=input_modalities or ["text"],
        structured_output=structured_output,
        cost=cost or ModelCost(),
    )


# ---------------------------------------------------------------------------
# Anthropic regressions
# ---------------------------------------------------------------------------


def test_anthropic_preserves_container_id_tokens_reported_cost_and_context_stop(monkeypatch) -> None:
    events = [
        NS(
            type="message_start",
            message=NS(
                container=NS(id="cntr_123"),
                usage=NS(input_tokens=100, output_tokens=0, cache_read_input_tokens=20, cache_creation_input_tokens=10),
            ),
        ),
        NS(type="content_block_start", index=0, content_block=NS(type="tool_use", id="tu_1", name="ping")),
        NS(type="content_block_delta", index=0, delta=NS(type="input_json_delta", partial_json="[1, 2]")),
        NS(type="content_block_stop", index=0),
        NS(type="message_delta", delta=NS(stop_reason="model_context_window_exceeded"), usage=NS(output_tokens=50)),
    ]

    class _Stream:
        def __aiter__(self):
            async def _gen():
                for ev in events:
                    yield ev
            return _gen()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get_final_message(self):
            return NS(
                stop_reason="model_context_window_exceeded",
                container=None,
                usage=NS(input_tokens=100, output_tokens=50, cache_read_input_tokens=20, cache_creation_input_tokens=10),
            )

    monkeypatch.setattr(anthropic, "_build_client", lambda *a, **k: (NS(messages=NS(stream=lambda **kw: _Stream())), False))
    model = _model(
        "anthropic-messages",
        "anthropic",
        "claude-sonnet-4-5",
        base_url="https://api.anthropic.com",
        cost=ModelCost(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75),
    )

    async def _run():
        return [e async for e in anthropic.stream_simple(model, Context(messages=[UserMessage(content="hi", timestamp=0)]), SimpleStreamOptions(api_key="sk-ant-test"))]

    emitted = asyncio.run(_run())
    done = emitted[-1]
    assert done.type == "done"
    assert done.reason == "length"
    assert done.message.container_id == "cntr_123"
    assert done.message.usage.tokens_reported is True
    assert done.message.usage.total_tokens == 180
    assert done.message.usage.cost.total > 0
    assert done.message.content[0].arguments == {}


def test_anthropic_degrades_tool_result_image_on_text_only_model() -> None:
    msg = ToolResultMessage(
        tool_call_id="tu_1",
        tool_name="shot",
        content=[ImageContent(data=_PNG_B64, mime_type="image/png")],
        timestamp=0,
    )
    built = anthropic._build_messages(Context(messages=[msg]), accepts_image=False)
    assert built[0]["content"][0]["content"] == [{"type": "text", "text": IMAGE_OMITTED}]


def test_anthropic_adaptive_thinking_and_sampling_refused_for_claude_4_7_plus(monkeypatch) -> None:
    assert claude_supports_adaptive_thinking("claude-opus-4-7") is True
    assert claude_supports_adaptive_thinking("claude-opus-4-8") is True
    assert claude_supports_adaptive_thinking("claude-fable-5") is True
    assert claude_supports_adaptive_thinking("claude-opus-4-5-20251101") is False
    assert claude_sampling_refused("claude-opus-4-7") is True
    assert claude_sampling_refused("claude-sonnet-4-5") is False

    captured = {}

    class _Capture(Exception):
        pass

    def on_payload(params, _model):
        captured.update(params)
        raise _Capture

    monkeypatch.setattr(anthropic, "_build_client", lambda *a, **k: (object(), False))
    model = _model("anthropic-messages", "anthropic", "claude-opus-4-7", base_url="https://api.anthropic.com", reasoning=True)

    async def _run():
        async for _ in anthropic.stream_simple(
            model,
            Context(messages=[UserMessage(content="hi", timestamp=0)]),
            SimpleStreamOptions(api_key="sk-ant-test", reasoning="off", temperature=0.4, on_payload=on_payload),
        ):
            pass

    with pytest.raises(_Capture):
        asyncio.run(_run())
    assert "temperature" not in captured


# ---------------------------------------------------------------------------
# OpenAI Completions regressions
# ---------------------------------------------------------------------------


def test_openai_completions_sanitizes_surrogates_and_skips_empty_assistant() -> None:
    model = _model("openai-completions", "openai", "gpt-4o", base_url="https://api.openai.com/v1")
    ctx = Context(
        system_prompt="sys\ud800",
        messages=[
            UserMessage(content="usr\ud800", timestamp=0),
            AssistantMessage(content=[], api="openai-completions", provider="openai", model="gpt-4o", timestamp=1),
            AssistantMessage(content=[TextContent(text="ok\ud800")], api="openai-completions", provider="openai", model="gpt-4o", timestamp=2),
        ],
    )
    wire = openai_completions._build_messages(ctx, model)
    encoded = json.dumps(wire, ensure_ascii=False).encode("utf-8")
    assert encoded == b'[{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}, {"role": "assistant", "content": "ok"}]'

    # DeepSeek reasoning models inject reasoning_content="" via _replay_reasoning;
    # an empty AssistantMessage must still be skipped.
    ds_model = _model("openai-completions", "deepseek", "deepseek-reasoner", base_url="https://api.deepseek.com/v1", reasoning=True)
    ds_ctx = Context(
        messages=[
            UserMessage(content="u1", timestamp=0),
            AssistantMessage(content=[], api="openai-completions", provider="deepseek", model="deepseek-reasoner", timestamp=1),
            AssistantMessage(content=[TextContent(text="answer")], api="openai-completions", provider="deepseek", model="deepseek-reasoner", timestamp=2),
        ]
    )
    ds_wire = openai_completions._build_messages(ds_ctx, ds_model)
    assert ds_wire == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "answer", "reasoning_content": ""},
    ]


def test_openai_completions_omits_temp_for_reasoning_and_handles_missing_finish_reason(monkeypatch) -> None:
    captured = {}

    class _Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            async def _gen():
                yield NS(
                    usage=NS(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                    choices=[
                        NS(
                            finish_reason=None,
                            delta=NS(
                                reasoning_content=None,
                                reasoning=None,
                                reasoning_text=None,
                                content="hello",
                                tool_calls=None,
                            ),
                        )
                    ],
                )
            return _gen()

    class _Client:
        def __init__(self, **_kw):
            self.chat = NS(completions=NS(create=lambda **kw: _capture(kw)))

    async def _capture(kw):
        captured.update(kw)
        return _Stream()

    monkeypatch.setattr(openai_completions._openai, "AsyncOpenAI", _Client)
    model = _model(
        "openai-completions",
        "openai",
        "o3",
        base_url="https://api.openai.com/v1",
        reasoning=True,
        cost=ModelCost(input=1.0, output=2.0),
    )

    async def _run():
        return [
            ev
            async for ev in openai_completions.stream_simple(
                model,
                Context(messages=[UserMessage(content="hi", timestamp=0)]),
                SimpleStreamOptions(api_key="sk-test", reasoning="high", temperature=0.5),
            )
        ]

    events = asyncio.run(_run())
    assert "temperature" not in captured
    assert any(ev.type == "text_end" and ev.content == "hello" for ev in events)
    done = events[-1]
    assert done.type == "done"
    assert done.message.content[0].text == "hello"
    assert done.message.usage.cost.total > 0


def test_openai_completions_coerces_non_dict_tool_arguments(monkeypatch) -> None:
    class _Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            async def _gen():
                yield NS(
                    usage=None,
                    choices=[
                        NS(
                            finish_reason="tool_calls",
                            delta=NS(
                                reasoning_content=None,
                                reasoning=None,
                                reasoning_text=None,
                                content=None,
                                tool_calls=[NS(index=0, id="call_1", function=NS(name="fn", arguments="[1, 2]"))],
                            ),
                        )
                    ],
                )
            return _gen()

    class _Client:
        def __init__(self, **_kw):
            self.chat = NS(completions=NS(create=lambda **_kw: _async_return(_Stream())))

    async def _async_return(val):
        return val

    monkeypatch.setattr(openai_completions._openai, "AsyncOpenAI", _Client)
    model = _model("openai-completions", "openai", "gpt-4o", base_url="https://api.openai.com/v1")

    async def _run():
        return [
            ev
            async for ev in openai_completions.stream_simple(
                model,
                Context(messages=[UserMessage(content="hi", timestamp=0)]),
                SimpleStreamOptions(api_key="sk-test"),
            )
        ]

    events = asyncio.run(_run())
    assert events[-1].message.content[0].arguments == {}


# ---------------------------------------------------------------------------
# OpenAI Responses / Azure / Codex regressions
# ---------------------------------------------------------------------------


def test_responses_tool_output_omits_fake_image_note_and_parses_edge_events() -> None:
    text_only = _model("openai-responses", "openai", "gpt-5", input_modalities=["text"])
    ctx = Context(
        messages=[
            AssistantMessage(
                content=[ToolCall(id="c1", name="fn", arguments={}), ToolCall(id="c2", name="shot", arguments={})],
                api="openai-responses",
                provider="openai",
                model="gpt-5",
                timestamp=0,
            ),
            ToolResultMessage(tool_call_id="c1", tool_name="fn", content=[AudioContent(data="aa==", mime_type="audio/mp3")], timestamp=1),
            ToolResultMessage(tool_call_id="c2", tool_name="shot", content=[ImageContent(data=_PNG_B64, mime_type="image/png")], timestamp=2),
        ]
    )
    wire = convert_responses_messages(text_only, ctx)
    outputs = [item for item in wire if item.get("type") == "function_call_output"]
    assert outputs[0]["output"] == ""
    assert outputs[1]["output"] == IMAGE_OMITTED

    # Empty item_id avoids trailing "|", and done without added appends the block
    out_msg = AssistantMessage.empty(text_only)
    collector = _Collector()

    async def _events():
        yield {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {"type": "function_call", "call_id": "call_no_item", "id": "", "name": "ping", "arguments": "[1]"},
        }
        yield {"type": "response.completed", "response": {"status": "completed"}}

    asyncio.run(process_responses_stream(_events(), out_msg, collector, text_only))
    assert out_msg.content[0].id == "call_no_item"
    assert out_msg.content[0].arguments == {}
    assert [e["type"] for e in collector.events] == ["toolcall_start", "toolcall_end"]

    # response.failed surfaces real error details
    out_err = AssistantMessage.empty(text_only)

    async def _fail_events():
        yield {"type": "response.failed", "response": {"error": {"code": "rate_limit_exceeded", "message": "Slow down"}}}

    with pytest.raises(RuntimeError, match="rate_limit_exceeded: Slow down"):
        asyncio.run(process_responses_stream(_fail_events(), out_err, _Collector(), text_only))


def test_responses_and_azure_omit_temp_on_active_reasoning() -> None:
    oai = _model("openai-responses", "openai", "gpt-5.2", base_url="https://api.openai.com/v1", reasoning=True)
    p_on = openai_responses._build_params(oai, Context(), {"reasoning_effort": "medium", "temperature": 0.3})
    p_off = openai_responses._build_params(oai, Context(), {"reasoning_effort": "none", "temperature": 0.3})
    assert "temperature" not in p_on
    assert p_off["temperature"] == 0.3

    az = _model("azure-openai-responses", "azure-openai-responses", "gpt-5.2", reasoning=True)
    az_on = azure_openai_responses._build_params(az, Context(), {"reasoning_effort": "high", "temperature": 0.3}, "dep")
    az_off = azure_openai_responses._build_params(az, Context(), {"reasoning_effort": "none", "temperature": 0.3}, "dep")
    assert "temperature" not in az_on
    assert az_off["temperature"] == 0.3


def test_apply_on_payload_supports_1arg_2arg_and_async() -> None:
    model = _model("openai-responses", "openai", "gpt-5")
    assert asyncio.run(apply_on_payload(lambda p: p.__setitem__("a", 1), {"x": 0}, model)) == {"x": 0, "a": 1}
    assert asyncio.run(apply_on_payload(lambda p, m: {**p, "m": m.id}, {"x": 0}, model)) == {"x": 0, "m": "gpt-5"}

    async def _async_hook(p, m):
        return {**p, "async": m.provider}

    assert asyncio.run(apply_on_payload(_async_hook, {"x": 0}, model)) == {"x": 0, "async": "openai"}


# ---------------------------------------------------------------------------
# Google & Gemini CLI regressions
# ---------------------------------------------------------------------------


def test_google_keeps_consecutive_function_responses_together_before_images() -> None:
    gemini25 = _model("google-generative-ai", "google", "gemini-2.5-flash", input_modalities=["text", "image"])
    ctx = Context(
        messages=[
            AssistantMessage(
                content=[
                    ToolCall(id="t1", name="shot", arguments={}),
                    ToolCall(id="t2", name="read", arguments={}),
                ],
                api="google-generative-ai",
                provider="google",
                model="gemini-2.5-flash",
                timestamp=0,
            ),
            ToolResultMessage(tool_call_id="t1", tool_name="shot", content=[ImageContent(data=_PNG_B64, mime_type="image/png")], timestamp=1),
            ToolResultMessage(tool_call_id="t2", tool_name="read", content=[TextContent(text="ok")], timestamp=2),
        ]
    )
    wire = convert_google_messages(gemini25, ctx)
    assert len(wire) == 3
    fr_parts = wire[1]["parts"]
    assert len(fr_parts) == 2 and all("functionResponse" in p for p in fr_parts)
    assert any("inlineData" in p for p in wire[2]["parts"])


def test_google_wires_tool_choice_and_gemini_cli_handles_off_and_dict_tool_choice(monkeypatch) -> None:
    model = _model("google-generative-ai", "google", "gemini-2.5-flash", reasoning=True)
    tool = Tool(name="lookup", description="Look up", parameters={"type": "object", "properties": {"q": {"type": "string"}}})
    cfg = google_adapter._build_config(
        model,
        Context(tools=[tool]),
        SimpleStreamOptions(tool_choice={"type": "function", "name": "lookup"}),
    )
    dumped = cfg.model_dump(exclude_none=True, by_alias=True)
    assert dumped["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"] == ["lookup"]

    captured: dict = {}
    monkeypatch.setattr(gcli, "stream_google_gemini_cli", lambda m, c, opts: captured.update(opts) or "ok")
    g_cli_model = _model("gemini-subscription", "gemini-subscription", "gemini-2.5-flash", reasoning=True)
    gcli.stream_simple_google_gemini_cli(g_cli_model, Context(), SimpleStreamOptions(reasoning="off"))
    assert captured["thinking"] == {"enabled": False}

    body = gcli._build_request_body(
        g_cli_model,
        Context(tools=[tool]),
        {"tool_choice": {"type": "function", "name": "lookup"}},
        [],
        "proj",
    )
    assert body["request"]["toolConfig"]["functionCallingConfig"] == {
        "mode": "ANY",
        "allowedFunctionNames": ["lookup"],
    }


# ---------------------------------------------------------------------------
# Amazon Bedrock regressions
# ---------------------------------------------------------------------------


def test_bedrock_handles_modalities_adjacent_users_tool_choice_and_temperature() -> None:
    bed_model = _model("bedrock-converse-stream", "amazon-bedrock", "anthropic.claude-opus-4-7-v1", reasoning=True, input_modalities=["text"])
    ctx = Context(
        messages=[
            UserMessage(content=[TextContent(text="first"), VideoContent(data="AA==", mime_type="video/mp4")], timestamp=0),
            AssistantMessage(content=[], api="bedrock-converse-stream", provider="amazon-bedrock", model=bed_model.id, timestamp=1),
            UserMessage(content=[TextContent(text="second")], timestamp=2),
            AssistantMessage(content=[ToolCall(id="c1", name="fn", arguments={})], api="bedrock-converse-stream", provider="amazon-bedrock", model=bed_model.id, timestamp=3),
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="fn",
                content=[AudioContent(data="AA==", mime_type="audio/mp3"), ImageContent(data=_PNG_B64, mime_type="image/png")],
                timestamp=4,
            ),
        ]
    )
    wire = amazon_bedrock._convert_messages_bedrock(ctx, bed_model, "short")
    assert [m["role"] for m in wire] == ["user", "assistant", "user"]
    assert wire[0]["content"] == [{"text": "first"}, {"text": "second"}]
    assert wire[2]["content"][0]["toolResult"]["content"] == [{"text": IMAGE_OMITTED}]

    tool = Tool(name="fn", description="Run", parameters={"type": "object", "properties": {}})
    req_cfg = amazon_bedrock._convert_tool_config_bedrock([tool], "required", bed_model)
    fn_cfg = amazon_bedrock._convert_tool_config_bedrock([tool], {"type": "function", "name": "fn"}, bed_model)
    assert req_cfg["toolChoice"] == {"any": {}}
    assert fn_cfg["toolChoice"] == {"tool": {"name": "fn"}}

    fields = amazon_bedrock._build_additional_model_request_fields(bed_model, {"reasoning": "high"})
    assert fields == {"thinking": {"type": "adaptive", "effort": "high"}}

    out_usage = {"usage": amazon_bedrock._new_usage()}
    amazon_bedrock._handle_metadata_bedrock(
        {"usage": {"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 20, "cacheWriteInputTokens": 3}},
        bed_model,
        out_usage,
    )
    assert out_usage["usage"]["total_tokens"] == 38


# ---------------------------------------------------------------------------
# Schema & Structured output regressions
# ---------------------------------------------------------------------------


def test_strict_schema_widens_optional_oneof_and_const() -> None:
    schema = {
        "type": "object",
        "properties": {
            "choice": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
            "kind": {"const": "fixed"},
        },
        "required": [],
    }
    strict = fixup_for_strict(schema)
    assert {"type": "null"} in strict["properties"]["choice"]["oneOf"]
    assert {"type": "null"} in strict["properties"]["kind"]["anyOf"]


def test_non_strict_structured_output_allows_native_openai_constraints() -> None:
    register_builtins()
    model = _model("openai-responses", "openai", "gpt-5", base_url="https://api.openai.com/v1", structured_output=True)
    caps = get_structured_output_capabilities(model.api)
    schema = {"type": "object", "properties": {"n": {"type": "integer", "minimum": 0}}}

    with pytest.raises(StructuredOutputUnsupportedError):
        negotiate_structured_output(model, caps, normalize_response_format({"type": "json_schema", "schema": schema, "strict": True}), [])

    plan = negotiate_structured_output(model, caps, normalize_response_format({"type": "json_schema", "schema": schema, "strict": False}), [])
    assert plan.mode == "native"
    assert plan.provider_schema == schema


def test_codex_on_payload_signature_accepts_2args(monkeypatch) -> None:
    seen = {}

    class _Abort(Exception):
        pass

    def hook(body, m):
        seen["model"] = m.id
        raise _Abort("stop")

    model = _model("openai-codex", "openai-codex", "gpt-5.5")

    async def _consume():
        stream = openai_codex.stream_openai_codex_responses(
            model,
            Context(messages=[UserMessage(content="hi", timestamp=0)]),
            {"api_key": "tok", "on_payload": hook},
        )
        async for _ in stream:
            pass

    with pytest.raises(_Abort):
        asyncio.run(_consume())
    assert seen["model"] == "gpt-5.5"
