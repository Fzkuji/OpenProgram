"""What an adapter puts on the wire: method, URL, headers and body bytes.

:func:`tests.support.request_bytes.sent` reads a body where the adapter hands
it to its SDK. These helpers read it one step later, where the managed HTTP
client sends it, so whatever an SDK changes, adds or drops is in the record.
No request leaves the process: a canned reply of the wire's format answers.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import struct
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

from openprogram.models.providers.types import (
    AssistantMessage,
    AudioContent,
    CompactionContent,
    Context,
    ImageContent,
    Model,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)

PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
    + b"\xfb\xef\xff\xfe").decode()

#: Wire API -> the model fields its adapter is built for.
APIS: dict[str, dict[str, Any]] = {
    "anthropic-messages": dict(id="claude-sonnet-4-5", provider="anthropic", base_url="https://api.anthropic.com"),
    "openai-completions": dict(id="gpt-4.1", provider="openai", base_url="https://api.openai.com/v1"),
    "openai-responses": dict(id="gpt-5", provider="openai", base_url="https://api.openai.com/v1"),
    "azure-openai-responses": dict(id="gpt-5", provider="azure-openai-responses",
                                   base_url="https://x.openai.azure.com/openai/v1"),
    "google-generative-ai": dict(id="gemini-2.5-pro", provider="google",
                                 base_url="https://generativelanguage.googleapis.com/v1beta"),
    "bedrock-converse-stream": dict(id="anthropic.claude-sonnet-4-5-v1:0", provider="amazon-bedrock",
                                    base_url="https://bedrock-runtime.us-east-1.amazonaws.com"),
}


@dataclass
class WireRequest:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes = field(repr=False)

    def json(self) -> Any:
        return json.loads(self.body)


def api_model(api: str, **fields: Any) -> Model:
    return Model(**{"name": "m", "api": api, "input": ["text", "image"], "context_window": 1_000_000,
                    "max_tokens": 32_000, "reasoning": api != "openai-completions", **APIS[api], **fields})


def _replies() -> dict[str, tuple[str, bytes]]:
    from tests.component.providers import _sse_server as wire

    chat = (wire.data({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [
        {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}) + b"data: [DONE]\n\n")
    responses = wire.responses_text("ok") + wire.responses_done("ok")
    sse = "text/event-stream"
    return {
        "anthropic-messages": (sse, wire.anthropic_start() + wire.anthropic_text("ok") + wire.anthropic_stop()),
        "openai-completions": (sse, chat),
        "openai-responses": (sse, responses),
        "azure-openai-responses": (sse, responses),
        "google-generative-ai": (sse, wire.gemini_text("ok", "STOP")),
        "bedrock-converse-stream": ("application/vnd.amazon.eventstream", b"".join([
            _aws_event("messageStart", {"role": "assistant"}),
            _aws_event("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "ok"}}),
            _aws_event("contentBlockStop", {"contentBlockIndex": 0}),
            _aws_event("messageStop", {"stopReason": "end_turn"}),
            _aws_event("metadata", {"usage": {"inputTokens": 3, "outputTokens": 4, "totalTokens": 7}})])),
    }


def _aws_event(kind: str, payload: dict) -> bytes:
    """One event of the AWS event stream encoding."""
    head = b"".join(
        bytes([len(name)]) + name.encode() + b"\x07" + struct.pack(">H", len(value)) + value.encode()
        for name, value in ((":event-type", kind), (":content-type", "application/json"),
                            (":message-type", "event")))
    body = json.dumps(payload).encode()
    prelude = struct.pack(">II", 16 + len(head) + len(body), len(head))
    message = prelude + struct.pack(">I", binascii.crc32(prelude)) + head + body
    return message + struct.pack(">I", binascii.crc32(message))


@contextmanager
def recording(monkeypatch: Any, api: str) -> Iterator[list[WireRequest]]:
    """Every request ``api``'s adapter sends inside the block, answered without a network."""
    import httpx

    from openprogram.host.security import safe_http

    kind, reply = _replies()[api]
    seen: list[WireRequest] = []

    def answer(request: Any) -> Any:
        seen.append(WireRequest(request.method, str(request.url), dict(request.headers.items()), request.content))
        return httpx.Response(200, headers={"content-type": kind}, stream=httpx.ByteStream(reply),
                              request=request)

    async def send_async(self, request, **_options):
        return answer(request)

    def send(self, request, **_options):
        return answer(request)

    with monkeypatch.context() as patch:
        # The official Responses endpoint is asked over a WebSocket first,
        # whose frame this module writes itself.
        patch.setenv("OPENPROGRAM_OPENAI_RESPONSES_WS", "0")
        patch.setenv("OPENPROGRAM_GEMINI_EXPLICIT_CACHE", "0")
        patch.setattr(safe_http.SafeAsyncClient, "send", send_async)
        patch.setattr(safe_http.SafeClient, "send", send)
        yield seen


async def drive(model: Model, context: Context, options: SimpleStreamOptions | None = None) -> Any:
    """The adapter's own stream for one request; returns its final message."""
    from openprogram.models.providers.catalog.api_registry import get_api_provider

    options = (options or SimpleStreamOptions()).model_copy(update={"api_key": "test-key"})
    final = None
    async for event in get_api_provider(model.api).stream_simple(model, context, options):
        final = getattr(event, "message", None) or getattr(event, "error", None) or final
    return final


def sent_over(monkeypatch: Any, model: Model, context: Context,
              options: SimpleStreamOptions | None = None) -> WireRequest:
    """The one request ``model``'s adapter sends for ``context``."""
    with recording(monkeypatch, model.api) as seen:
        asyncio.run(drive(model, context, options))
    assert len(seen) == 1, f"{model.api} adapter sent {len(seen)} requests"
    return seen[0]


def sdk_body(arguments: dict[str, Any]) -> dict[str, Any]:
    """The body fields in the arguments of a stand-in SDK call, merged as the
    SDKs merge them: ``extra_body`` replaces the typed field of its name."""
    extra = arguments.get("extra_body") or {}
    return {**{name: value for name, value in arguments.items() if name != "extra_body"}, **extra}


# -- conversations -----------------------------------------------------------

LOOKUP = Tool(name="lookup", description="Looks a key up.", parameters={
    "type": "object", "required": ["key"], "properties": {
        "key": {"type": "string", "description": "which one"}, "limit": {"type": "integer"},
        "nested": {"type": "object", "properties": {"deep_name": {"type": "array", "items": {"type": "string"}}}}}})


def _assistant(api: str, *blocks: Any, stop: str = "stop") -> AssistantMessage:
    return AssistantMessage(content=list(blocks), api=api, provider=APIS[api]["provider"], model=APIS[api]["id"],
                            usage=Usage(), stop_reason=stop, timestamp=0)


def conversation(api: str, messages: int, *, system: str = "be brief") -> Context:
    """``messages`` messages of plain text and tool rounds, the shape of a long coding turn."""
    out: list[Any] = []
    turn = 0
    while len(out) < messages:
        turn += 1
        out.append(UserMessage(content=f"question {turn}: " + "words " * 20, timestamp=0))
        out.append(_assistant(api, TextContent(text="looking"),
                              ToolCall(id=f"call_{turn}|fc_{turn}", name="lookup",
                                       arguments={"key": f"k{turn}", "limit": turn}), stop="toolUse"))
        out.append(ToolResultMessage(tool_call_id=f"call_{turn}|fc_{turn}", tool_name="lookup", timestamp=0,
                                     content=[TextContent(text=f"value {turn} " + "data " * 30)]))
        out.append(_assistant(api, TextContent(text=f"answer {turn}")))
    return Context(system_prompt=system, tools=[LOOKUP], messages=[*out[:messages - 1],
                                                                   UserMessage(content="and now?", timestamp=0)])


def cases(api: str) -> dict[str, tuple[Context, dict[str, Any]]]:
    """Named requests that together use every kind of content an adapter writes."""
    from openprogram.models.providers.structured_output import normalize_response_format

    text = conversation(api, 12)
    images = Context(system_prompt="s", tools=[LOOKUP], messages=[
        UserMessage(content=[TextContent(text="look"), ImageContent(data=PNG, mime_type="image/png")], timestamp=0),
        _assistant(api, ToolCall(id="call_1|fc_1", name="lookup", arguments={
            "key": "a b", "nested": {"deep_name": ["x"], "camelCase": 1.5, "none": None}}), stop="toolUse"),
        ToolResultMessage(tool_call_id="call_1|fc_1", tool_name="lookup", timestamp=0, content=[
            TextContent(text="screen"), ImageContent(data=PNG, mime_type="image/png")]),
        UserMessage(content="ok", timestamp=0)])
    signature = base64.b64encode(b"\xfb\xef\xffsignature").decode()
    if api in ("openai-responses", "azure-openai-responses"):
        signature = json.dumps({"id": "rs_1", "type": "reasoning", "summary": [
            {"type": "summary_text", "text": "hm"}], "encrypted_content": "enc"})
    thinking = Context(system_prompt="s", tools=[LOOKUP], messages=[
        UserMessage(content="think", timestamp=0),
        _assistant(api, ThinkingContent(thinking="hm", thinking_signature=signature,
                                        reasoning_field="reasoning_content"),
                   TextContent(text="thought"),
                   ToolCall(id="call_1|fc_1", name="lookup", arguments={},
                            thought_signature=signature if api == "google-generative-ai" else None),
                   stop="toolUse"),
        ToolResultMessage(tool_call_id="call_1|fc_1", tool_name="lookup", timestamp=0, is_error=True,
                          content=[TextContent(text="failed")]),
        UserMessage(content="on", timestamp=0)])
    odd = Context(system_prompt="系统 \u2028 \"q\" é", messages=[
        UserMessage(content="你好 \u2028\u2029 \U0001f600 </script> \x07 \\ é", timestamp=0),
        _assistant(api, TextContent(text="ok \U0001f600")),
        UserMessage(content=[TextContent(text="tab\tline\n"), TextContent(text="second")], timestamp=0)])
    found = {
        "text": (text, {}),
        "no_system_no_tools": (Context(messages=[UserMessage(content="hi", timestamp=0)]), {}),
        "images": (images, {}),
        "thinking": (thinking, {"reasoning": "high"}),
        "characters": (odd, {}),
        "long_cache": (text, {"cache_retention": "long", "session_id": "conversation-1"}),
        "no_cache": (text, {"cache_retention": "none"}),
        "forced_tool": (text, {"tool_choice": {"type": "function", "name": "lookup"}, "parallel_tool_calls": False}),
        "sampling": (text, {"temperature": 0.2, "max_tokens": 77, "stop": ["END", "\n\n"]}),
        "structured": (text, {"response_format": normalize_response_format({
            "type": "object", "properties": {"answer": {"type": "string"}, "format": {"type": "string"}},
            "required": ["answer", "format"], "additionalProperties": False})}),
        "fast": (text, {"service_tier": "priority"}),
        "headers": (text, {"headers": {"X-Extra": "1", "anthropic-beta": "own-beta-1"}}),
        "web_search": (text, {"web_search": True}),
    }
    if api == "anthropic-messages":
        found["compaction"] = (Context(messages=[
            UserMessage(content="a", timestamp=0),
            _assistant(api, CompactionContent(content="summary"), TextContent(text="b")),
            UserMessage(content="c", timestamp=0)]), {"server_compaction": True})
        found["code_execution"] = (text, {"programmatic_tool_calling": True, "container_id": "container_1"})
    if api == "openai-completions":
        found["audio"] = (Context(messages=[UserMessage(content=[
            TextContent(text="listen"), AudioContent(data=PNG, mime_type="audio/wav")], timestamp=0)]), {})
    return found
