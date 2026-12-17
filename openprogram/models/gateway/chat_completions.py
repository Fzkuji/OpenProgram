"""OpenAI Chat Completions (``POST /v1/chat/completions``) in and out.

For harnesses that speak only Chat Completions. Reasoning goes out as
``reasoning_content`` (the field DeepSeek and most compatible servers use);
it carries no signature. An earlier turn's reasoning a client sends back, in
any of the fields clients spell it in (``reasoning_content``,
``reasoning``, ``reasoning_text``, ``reasoning_details``), goes upstream as
the turn's thinking, to a model that takes unsigned thinking (never to
Anthropic's, which would refuse it).

After yetone/magpie ``internal/gateway/chat.go`` (``readChat``,
``chatEffort``), ``chattidy.go`` (``reasoningText``) and ``format.go``
(``openAIFormat``) (MIT License, Copyright (c) yetone): the effort is
``reasoning_effort``, else ``reasoning.effort`` or ``output_config.effort``,
else an Anthropic-style ``thinking`` budget; ``"none"`` turns thinking off;
``response_format`` asks for JSON (a schema the provider keeps to where it
can, else told in the system prompt); ``web_search_options`` or a
``web_search*`` tool has the provider search where it can.
"""
from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator

from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    Model,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

from . import conversion as cv
from .conversion import GatewayError
from .responses import error_body  # noqa: F401 - the same OpenAI error object

_FINISH = {"stop": "stop", "length": "length", "toolUse": "tool_calls"}


def _parts(value: Any) -> list[Any]:
    if isinstance(value, str):
        return [TextContent(text=value)] if value else []
    parts: list[Any] = []
    for part in value or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("text"):
            parts.append(TextContent(text=part["text"]))
        elif part.get("type") == "image_url":
            url = part.get("image_url")
            image = cv.image_from_data_url(url.get("url") if isinstance(url, dict) else url or "")
            if image is not None:
                parts.append(image)
    return parts


def _text(value: Any) -> str:
    return "".join(p.text for p in _parts(value) if isinstance(p, TextContent))


def reasoning_text(entry: dict[str, Any]) -> str:
    """An earlier assistant turn's reasoning as the client sent it back
    (magpie ``reasoningText``): the first of ``reasoning_content``,
    ``reasoning`` and ``reasoning_text`` that is a string, else the texts
    (or summaries) of ``reasoning_details``."""
    for field in ("reasoning_content", "reasoning", "reasoning_text"):
        value = entry.get(field)
        if isinstance(value, str) and value:
            return value
    out = ""
    for detail in entry.get("reasoning_details") or []:
        if isinstance(detail, dict):
            text = detail.get("text") or detail.get("summary")
            out += text if isinstance(text, str) else ""
    return out


def chat_effort(body: dict[str, Any]) -> str | None:
    """The effort a Chat request asks for (magpie ``chatEffort``):
    ``reasoning_effort``, else OpenRouter's ``reasoning.effort`` or
    Anthropic's ``output_config.effort``, else a ``thinking`` budget."""
    effort = body.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        return effort
    for field in ("reasoning", "output_config"):
        value = body.get(field)
        if isinstance(value, dict) and isinstance(value.get("effort"), str) and value["effort"].strip():
            return value["effort"]
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "enabled":
        return cv.budget_level(thinking.get("budget_tokens"))
    return None


def _format(value: Any) -> tuple[Any, str]:
    """``(schema, words)`` of a ``response_format`` (magpie ``openAIFormat``):
    a json_schema's :class:`JsonSchemaOutput`, or for any JSON object the
    line the system prompt is given; ``(None, "")`` for text."""
    if not isinstance(value, dict):
        return None, ""
    kind = value.get("type")
    if kind == "json_object":
        return None, "Reply with one JSON object and nothing else."
    if kind != "json_schema":
        return None, ""
    spec = value.get("json_schema") if isinstance(value.get("json_schema"), dict) else value
    if not isinstance(spec.get("schema"), dict) or not spec["schema"]:
        return None, "Reply with one JSON object and nothing else."
    from openprogram.models.providers.structured_output import JsonSchemaOutput
    return JsonSchemaOutput(schema=spec["schema"], name=str(spec.get("name") or "response"),
                            strict=bool(spec.get("strict", True))), ""


def _searching(body: dict[str, Any]) -> bool:
    """A request that asks for web search: ``web_search_options``, or a
    ``web_search*`` tool among its tools."""
    if body.get("web_search_options") is not None:
        return True
    return any(isinstance(t, dict) and str(t.get("type") or "").startswith("web_search")
               for t in body.get("tools") or [])


def parse_request(body: Any) -> tuple[Model, Context, SimpleStreamOptions, bool, bool]:
    """``(model, context, options, stream, include_usage)``."""
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        raise GatewayError(400, "invalid_request", "messages must be a list")
    model, asked = cv.resolve_model_at(body.get("model"))
    system: list[str] = []
    messages: list[Any] = []
    names: dict[str, str] = {}
    for entry in body["messages"]:
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        if role in {"system", "developer"}:
            system.append(_text(entry.get("content")))
        elif role == "user":
            parts = _parts(entry.get("content"))
            if parts:
                messages.append(UserMessage(content=parts, timestamp=cv.now_ms()))
        elif role == "assistant":
            content: list[Any] = []
            think = reasoning_text(entry)
            thinking = cv.thinking_for(model, think, None, raw_is_anthropic=False) if think else None
            if thinking is not None:
                content.append(thinking)
            text = _text(entry.get("content"))
            if text:
                content.append(TextContent(text=text))
            raw_calls = entry.get("tool_calls")
            for call in raw_calls if isinstance(raw_calls, list) else []:
                if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                    continue
                function = call["function"]
                if not function.get("name"):
                    continue
                call_id = cv.restore_tool_call_id(model, str(call.get("id") or cv.new_id("call_")))
                names[call_id] = str(function["name"])
                content.append(ToolCall(id=call_id, name=names[call_id],
                                        arguments=cv.json_arguments(function.get("arguments"))))
            if any(not isinstance(part, ThinkingContent) for part in content):
                messages.append(cv.assistant_message(model, content))
        elif role == "tool":
            call_id = cv.restore_tool_call_id(model, str(entry.get("tool_call_id") or ""))
            messages.append(ToolResultMessage(tool_call_id=call_id, tool_name=names.get(call_id, ""),
                                              content=_parts(entry.get("content")) or [TextContent(text="")],
                                              timestamp=cv.now_ms()))
    tools = [Tool(name=t["function"]["name"], description=str(t["function"].get("description") or ""),
                  parameters=t["function"]["parameters"]
                  if isinstance(t["function"].get("parameters"), dict)
                  else {"type": "object", "properties": {}})
             for t in body.get("tools") or []
             if isinstance(t, dict) and t.get("type") == "function" and isinstance(t.get("function"), dict)
             and t["function"].get("name")]
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        name = (choice.get("function") or {}).get("name")
        choice = {"type": "function", "name": name} if name else None
    elif choice not in {"auto", "required", "none"}:
        choice = None
    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
    effort = asked or chat_effort(body)
    schema, words = _format(body.get("response_format"))
    if schema is not None and model.api not in ("openai-responses", "openai-completions"):
        # a provider that may not keep to a schema is told it
        from openprogram.models.providers.structured_output import build_prompt_fallback
        system.append(build_prompt_fallback(schema))
        schema = None
    if words:
        system.append(words)
    options = SimpleStreamOptions(
        max_tokens=max_tokens if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) else None,
        temperature=cv.temperature(model, body.get("temperature")),
        tool_choice=choice,
        parallel_tool_calls=body.get("parallel_tool_calls") if isinstance(body.get("parallel_tool_calls"), bool) else None,
        reasoning=cv.reasoning_level(model, effort) if isinstance(effort, str) else None,
        session_id=cv.session_key(body.get("user") or body.get("prompt_cache_key")),
        web_search=True if _searching(body) and cv.searches(model) else None,
        response_format=schema,
        stop=cv.stop_list(body.get("stop")),
    )
    context = Context(system_prompt="\n\n".join(s for s in system if s) or None, messages=messages, tools=tools or None)
    stream_options = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
    return model, context, options, bool(body.get("stream")), bool(stream_options.get("include_usage"))


def _usage(message: AssistantMessage | None) -> dict[str, Any]:
    counts = cv.UsageCounts.of(getattr(message, "usage", None))
    prompt = counts.input + counts.cache_read + counts.cache_write
    return {"prompt_tokens": prompt, "completion_tokens": counts.output, "total_tokens": prompt + counts.output,
            "prompt_tokens_details": {"cached_tokens": counts.cache_read}}


def completion_body(model: Model, message: AssistantMessage) -> dict[str, Any]:
    text = "".join(b.text for b in message.content if isinstance(b, TextContent))
    reasoning = "".join(b.thinking for b in message.content if isinstance(b, ThinkingContent) and not b.redacted)
    calls = [{"id": cv.client_tool_call_id(model, b.id, prefix="call_", max_len=40),
              "type": "function", "function": {"name": b.name, "arguments": cv.arguments_json(b)}}
             for b in message.content if isinstance(b, ToolCall)]
    choice_message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if reasoning:
        choice_message["reasoning_content"] = reasoning
    if calls:
        choice_message["tool_calls"] = calls
    return {"id": cv.new_id("chatcmpl-"), "object": "chat.completion", "created": int(time.time()),
            "model": cv.model_ref(model),
            "choices": [{"index": 0, "message": choice_message,
                         "finish_reason": _FINISH.get(message.stop_reason, "stop")}],
            "usage": _usage(message)}


async def stream_events(call, include_usage: bool) -> AsyncIterator[bytes]:
    model: Model = call.model
    chunk_id = cv.new_id("chatcmpl-")
    created = int(time.time())
    tool_index = 0

    def chunk(delta: dict[str, Any], finish: str | None = None, usage: dict | None = None,
              choices: bool = True) -> bytes:
        payload: dict[str, Any] = {"id": chunk_id, "object": "chat.completion.chunk", "created": created,
                                   "model": cv.model_ref(model),
                                   "choices": [{"index": 0, "delta": delta, "finish_reason": finish}] if choices else []}
        if usage is not None:
            payload["usage"] = usage
        return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")

    yield chunk({"role": "assistant", "content": ""})
    try:
        async for event in call.events():
            kind = getattr(event, "type", None)
            if kind == "text_delta" and event.delta:
                yield chunk({"content": event.delta})
            elif kind == "thinking_delta" and event.delta:
                yield chunk({"reasoning_content": event.delta})
            elif kind == "toolcall_end":
                tool = event.tool_call
                yield chunk({"tool_calls": [{
                    "index": tool_index,
                    "id": cv.client_tool_call_id(model, tool.id, prefix="call_", max_len=40),
                    "type": "function",
                    "function": {"name": tool.name, "arguments": cv.arguments_json(tool)},
                }]})
                tool_index += 1
            elif kind == "done":
                yield chunk({}, _FINISH.get(event.message.stop_reason, "stop"))
                if include_usage:
                    yield chunk({}, usage=_usage(event.message), choices=False)
    except GatewayError as error:
        yield f"data: {json.dumps(error_body(error), ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"
