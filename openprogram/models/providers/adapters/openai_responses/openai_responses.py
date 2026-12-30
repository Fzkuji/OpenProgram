"""
OpenAI Responses API provider.

Handles reasoning, prompt caching, service tiers, and GitHub Copilot integration.

Mirrors openai-responses.ts
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import json
import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

_log = logging.getLogger(__name__)

from openprogram.models.providers.shared.github_copilot_headers import build_copilot_dynamic_headers, has_copilot_vision_input
from openprogram.models.providers.shared.openai_responses import (
    convert_responses_messages,
    convert_responses_tools,
    read_responses_reply,
    with_reported_status,
)
from openprogram.models.providers.shared import responses_ws as _responses_ws
from openprogram.models.providers.shared.responses_ws import (
    responses_ws_enabled,
    try_open_responses_ws_turn,
)
from openprogram.models.providers.shared.request_body import prebuilt
from openprogram.models.providers.shared.validate_modalities import validate_input_modalities
from openprogram.models.providers.shared.simple_options import apply_on_payload, build_base_options
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.models.providers.streams.tool_arguments import read_tool_arguments

if TYPE_CHECKING:
    from openprogram.models.providers.types import Context, Model, SimpleStreamOptions

#: Providers that refuse a function tool named like their built-in search.
_ONE_TOOL_PER_NAME = frozenset({"xai", "xai-subscription"})


def _partial_recovery_mod():
    from openprogram.models.providers.streams import partial_recovery

    return partial_recovery


def stream_openai_responses(
    model: "Model",
    context: "Context",
    options: dict[str, Any] | None = None,
) -> EventStream:
    """Stream from the OpenAI Responses API."""
    opts = options or {}
    ev_stream: EventStream = EventStream()

    validate_input_modalities(model, context)

    async def _run() -> None:
        try:
            import openai  # noqa: F401 -- availability check before the request
        except ImportError:
            raise ImportError(
                "The OpenAI SDK is missing; reinstall the complete OpenProgram release."
            )

        from openprogram.models.providers.types import AssistantMessage

        # AssistantMessage object, NOT a dict — process_responses_stream
        # (and every consumer downstream) uses attribute access; the codex
        # provider is the reference shape.
        output = AssistantMessage.empty(model)

        try:
            # The credential chosen by the credential layer every adapter is
            # wrapped in (``models/providers/streaming/credential_failover.py``).
            _conn = opts.get("credential")
            api_key = opts.get("api_key") or ""
            conn_base_url = _conn.base_url if _conn and _conn.base_url else None
            conn_headers = _conn.headers if _conn else {}
            resolved_base_url, resolved_headers = _resolve_transport_config(
                model,
                context,
                api_key,
                opts.get("headers"),
                conn_base_url=conn_base_url,
                conn_headers=conn_headers,
                session_id=opts.get("session_id"),
                idempotency_key=(
                    opts.get("idempotency_key")
                    if opts.get("supports_idempotency_key") else None
                ),
            )
            params = _build_params(model, context, opts)

            if opts.get("on_payload"):
                params = await apply_on_payload(opts["on_payload"], params, model)
            from ...recording.capture import RESPONSES, capture_request
            capture_request(model, params, wire=RESPONSES)

            ev_stream.push({"type": "start", "partial": output})

            from openprogram.models.providers.types import Usage
            from openprogram.models.providers.usage_port import observe_headers

            _raw_pr = opts.get("partial_recovery")
            partial_recovery_on = (
                bool(_raw_pr)
                if isinstance(_raw_pr, bool)
                else (
                    str(_raw_pr).strip().lower() in ("1", "true", "yes", "on")
                    if _raw_pr is not None
                    else os.environ.get("OPENPROGRAM_PARTIAL_RECOVERY", "").strip().lower() in ("1", "true", "yes", "on")
                )
            )
            continuations_used = 0
            accumulated_usage = Usage()
            base_params = params
            base_input = list(params["input"]) if isinstance(params.get("input"), list) else None
            active_params = params
            _sig = opts.get("signal")

            async def _open_stream(req_params: dict[str, Any]) -> Any:
                stream_obj = None
                if responses_ws_enabled(getattr(model, "provider", None), resolved_base_url):
                    stream_obj = await try_open_responses_ws_turn(
                        base_url=resolved_base_url,
                        api_key=api_key,
                        headers=resolved_headers,
                        body=req_params,
                        signal=_sig,
                        on_headers=lambda hdrs: observe_headers(
                            model.provider,
                            api_key,
                            hdrs,
                            account=_conn.credential_id if _conn else None,
                        ),
                    )
                if stream_obj is None:
                    client = _create_client(
                        model, context, api_key, opts.get("headers"),
                        conn_base_url=conn_base_url, conn_headers=conn_headers,
                        session_id=opts.get("session_id"),
                        idempotency_key=(
                            opts.get("idempotency_key")
                            if opts.get("supports_idempotency_key") else None
                        ),
                    )
                    try:
                        stream_obj = await client.responses.create(**prebuilt(req_params))
                    except Exception as create_exc:
                        if "previous_response_id" not in req_params or not _is_stale_prev_response_err(create_exc):
                            raise
                        retry_params = dict(req_params)
                        retry_params.pop("previous_response_id", None)
                        retry_params["input"] = convert_responses_messages(model, context)
                        stream_obj = await client.responses.create(**prebuilt(retry_params))
                    # Per-minute headroom (``x-ratelimit-*``) the reply carries.
                    observe_headers(
                        model.provider, api_key,
                        getattr(getattr(stream_obj, "response", None), "headers", None),
                        account=_conn.credential_id if _conn else None,
                    )
                return stream_obj

            openai_stream = await _open_stream(active_params)

            if params.get("stream") is False and (
                params.get("background") or not hasattr(openai_stream, "__aiter__")
            ):
                from openprogram.models.providers.catalog.models import calculate_cost
                from openprogram.models.providers.shared.responses_ws import poll_background_response
                from openprogram.models.providers.types import (
                    TextContent,
                    ThinkingContent,
                    ToolCall,
                )

                raw_dict = (
                    openai_stream.model_dump()
                    if hasattr(openai_stream, "model_dump")
                    else (dict(openai_stream) if isinstance(openai_stream, dict) else {})
                )
                resp_id = str(getattr(openai_stream, "id", None) or raw_dict.get("id") or "").strip()
                status = str(getattr(openai_stream, "status", None) or raw_dict.get("status") or "").strip().lower()
                if resp_id and status not in {"completed", "failed", "cancelled", "incomplete"}:
                    raw_dict = await poll_background_response(
                        base_url=resolved_base_url,
                        api_key=api_key,
                        response_id=resp_id,
                        headers=resolved_headers,
                        signal=opts.get("signal"),
                    )
                    status = str(raw_dict.get("status") or "").strip().lower()
                if status in {"failed", "cancelled"}:
                    output.stop_reason = "aborted" if status == "cancelled" else "error"
                    raise RuntimeError(f"background response {resp_id or ''} ended with status={status}")
                eff_resp_id = str(raw_dict.get("id") or resp_id or "").strip()
                if eff_resp_id:
                    output.response_id = eff_resp_id
                saw_tool_call = False
                for item in raw_dict.get("output") or ():
                    if not isinstance(item, dict):
                        continue
                    itype = item.get("type")
                    if itype == "message":
                        for part in item.get("content") or ():
                            if isinstance(part, dict) and part.get("type") in {"output_text", "text"}:
                                txt = str(part.get("text") or "")
                                if txt:
                                    output.content.append(TextContent(type="text", text=txt))
                    elif itype == "function_call":
                        call_id = str(item.get("call_id") or "").strip()
                        item_id = str(item.get("id") or "").strip()
                        tc_id = f"{call_id}|{item_id}" if (call_id and item_id) else (call_id or item_id)
                        output.content.append(
                            ToolCall(
                                type="toolCall",
                                id=tc_id or "call_0",
                                name=str(item.get("name") or ""),
                                **read_tool_arguments(item.get("arguments")).fields(),
                            )
                        )
                        saw_tool_call = True
                    elif itype == "reasoning":
                        summary_parts = [
                            str(s.get("text") or "")
                            for s in (item.get("summary") or ())
                            if isinstance(s, dict) and s.get("text")
                        ]
                        r_txt = "\n".join(summary_parts).strip() or str(item.get("text") or "").strip()
                        if r_txt:
                            output.content.append(ThinkingContent(type="thinking", thinking=r_txt))
                if not output.content:
                    plain_text = _untyped_output_text(raw_dict)
                    if plain_text:
                        output.content.append(TextContent(type="text", text=plain_text))
                usage_raw = raw_dict.get("usage")
                if isinstance(usage_raw, dict):
                    details = usage_raw.get("input_tokens_details") or {}
                    cached_tok = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
                    in_tok = max(0, int(usage_raw.get("input_tokens") or 0) - cached_tok)
                    out_tok = max(0, int(usage_raw.get("output_tokens") or 0))
                    tot_tok = max(0, int(usage_raw.get("total_tokens") or (in_tok + out_tok + cached_tok)))
                    output.usage = Usage(
                        input=in_tok,
                        output=out_tok,
                        cache_read=cached_tok,
                        total_tokens=tot_tok,
                        tokens_reported=True,
                        requested_service_tier=opts.get("service_tier"),
                        service_tier=raw_dict.get("service_tier"),
                    )
                    calculate_cost(model, output.usage)
                if status == "incomplete":
                    output.stop_reason = "length"
                elif saw_tool_call:
                    output.stop_reason = "toolUse"
                else:
                    output.stop_reason = "stop"
                ev_stream.push({"type": "done", "reason": output.stop_reason, "message": output})
                ev_stream.end(output)
                return

            while True:
                try:
                    await read_responses_reply(
                        openai_stream,
                        output,
                        ev_stream,
                        model,
                        service_tier=opts.get("service_tier"),
                        apply_service_tier_pricing=_apply_service_tier_pricing,
                        signal=_sig,
                    )
                    break
                except Exception as stream_exc:
                    if _sig is not None and callable(getattr(_sig, "is_set", None)) and _sig.is_set():
                        raise
                    if not partial_recovery_on or base_input is None:
                        raise
                    pr = _partial_recovery_mod()
                    checked_exc = with_reported_status(stream_exc, model.provider)
                    max_cont = pr.max_continuations(opts)
                    if (
                        continuations_used >= max_cont
                        or not pr.is_recoverable_partial_failure(checked_exc)
                    ):
                        raise
                    partial_text = pr.extract_continuable_text(
                        output.content, min_chars=pr.min_partial_chars(opts),
                    )
                    if partial_text is None:
                        raise
                    # Close any still-open streaming dict blocks cleanly before resuming.
                    for idx, blk in enumerate(output.content):
                        if isinstance(blk, dict) and "index" in blk:
                            blk.pop("index", None)
                            if blk.get("type") == "text":
                                ev_stream.push({
                                    "type": "text_end",
                                    "content_index": idx,
                                    "content": blk.get("text", ""),
                                    "partial": output,
                                })
                            elif blk.get("type") == "thinking":
                                ev_stream.push({
                                    "type": "thinking_end",
                                    "content_index": idx,
                                    "content": blk.get("thinking", ""),
                                    "partial": output,
                                })
                    accumulated_usage = pr.accumulate_usage(accumulated_usage, output.usage)
                    output.usage = Usage()
                    continuations_used += 1
                    active_params = {
                        k: v for k, v in base_params.items() if k != "previous_response_id"
                    }
                    active_params["input"] = [
                        *base_input,
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": partial_text, "annotations": []}],
                        },
                        {
                            "role": "user",
                            "content": [{"type": "input_text", "text": pr.CONTINUATION_USER_PROMPT}],
                        },
                    ]
                    _log.info(
                        "OpenAI Responses partial recovery continuation %d/%d after %s (%d chars preserved)",
                        continuations_used, max_cont, type(stream_exc).__name__, len(partial_text),
                    )
                    capture_request(model, active_params, wire=RESPONSES)
                    openai_stream = await _open_stream(active_params)

            if output.stop_reason in ("aborted", "error"):
                raise RuntimeError("stream ended with error stop_reason")

            if continuations_used > 0:
                from openprogram.models.providers.catalog.models import calculate_cost

                pr = _partial_recovery_mod()
                output.content = pr.merge_adjacent_text_blocks(output.content)
                output.usage = pr.accumulate_usage(accumulated_usage, output.usage)
                calculate_cost(model, output.usage)
                _apply_service_tier_pricing(output.usage, output.usage.service_tier or opts.get("service_tier"))

            ev_stream.push({"type": "done", "reason": output.stop_reason, "message": output})
            ev_stream.end(output)

        except Exception as exc:
            for b in output.content:
                if isinstance(b, dict):
                    b.pop("index", None)
            # User cancel — finalize as "aborted" (anthropic's cancel
            # semantics), preserving whatever content already streamed.
            _sig = opts.get("signal")
            if _sig is not None and callable(getattr(_sig, "is_set", None)) and _sig.is_set():
                output.stop_reason = "aborted"
                output.error_message = str(exc)
                ev_stream.push({"type": "error", "reason": "aborted", "error": output})
                ev_stream.end(output)
                return
            exc = with_reported_status(exc, model.provider)
            output.stop_reason = "error"
            output.error_message = str(exc)
            # Use ev_stream.fail() so the consumer's `async for`
            # raises this exception instead of seeing a normal
            # stream end. Previously this provider pushed an "error"
            # event then ended cleanly, which made agent_loop see
            # the stream as successful and auto-retry forever (same
            # bug openai-codex had — see its provider for context).
            ev_stream.fail(exc)

    # Owned by the stream: closing it (a steer, a stop, the idle bound)
    # cancels the request instead of leaving it to wait on the socket.
    ev_stream.attach_producer(asyncio.ensure_future(_run()))
    return ev_stream


def stream_simple_openai_responses(
    model: "Model",
    context: "Context",
    options: "SimpleStreamOptions | None" = None,
) -> EventStream:
    """Simple interface for OpenAI Responses API streaming."""
    api_key = getattr(options, "api_key", None) if options else None
    if not api_key:
        raise ValueError(f"No API key for provider {model.provider}; add one with: "
                         f"openprogram providers keys {model.provider} add")

    base = build_base_options(model, options, api_key)
    base_dict = base.model_dump() if hasattr(base, "model_dump") else dict(base)
    if base.response_format is not None:
        base_dict["response_format"] = base.response_format

    reasoning = getattr(options, "reasoning", None) if options else None
    if reasoning in ("off", "none"):
        # Thinking off is sent as the provider's own "off" value
        # (``effort: "none"``); a model that rejects it sends nothing.
        from openprogram.models.providers.settings.thinking_spec import off_wire_value
        reasoning_effort = off_wire_value(
            model.provider or "openai", model.id, getattr(model, "api", None))
    elif reasoning:
        from openprogram.models.providers.settings.thinking_spec import translate_reasoning
        reasoning_effort = translate_reasoning(model.provider or "openai", model.id, reasoning)
    else:
        reasoning_effort = None

    return stream_openai_responses(model, context, {
        **base_dict,
        "reasoning_effort": reasoning_effort,
    })


def _resolve_transport_config(
    model: "Model",
    context: "Context",
    api_key: str,
    options_headers: dict[str, str] | None = None,
    conn_base_url: str | None = None,
    conn_headers: dict[str, str] | None = None,
    idempotency_key: str | None = None,
    session_id: str | None = None,
) -> tuple[str, dict[str, str]]:
    headers: dict[str, str] = {
        **(getattr(model, "headers", None) or {}),
        **(options_headers or {}),
        **(conn_headers or {}),
    }

    messages = context.messages
    has_images = has_copilot_vision_input(messages)
    copilot_headers = build_copilot_dynamic_headers(messages, has_images)

    base_url = conn_base_url or getattr(model, "base_url", None) or ""
    from ...shared.opencode_headers import opencode_headers
    headers.update(opencode_headers(model.provider, base_url, session_id))
    if getattr(model, "provider", None) == "xai-subscription":
        from openprogram.models.providers.adapters.xai_subscription.headers import (
            CLI_CHAT_PROXY_BASE_URL,
            grok_cli_headers,
        )
        base_url = CLI_CHAT_PROXY_BASE_URL
        headers.update(grok_cli_headers(model.id))
    if "copilot" in base_url.lower() or "githubcopilot" in base_url.lower():
        headers.update(copilot_headers)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return base_url, headers


def _create_client(
    model: "Model",
    context: "Context",
    api_key: str,
    options_headers: dict[str, str] | None = None,
    conn_base_url: str | None = None,
    conn_headers: dict[str, str] | None = None,
    idempotency_key: str | None = None,
    session_id: str | None = None,
) -> Any:
    import openai

    base_url, headers = _resolve_transport_config(
        model,
        context,
        api_key,
        options_headers,
        conn_base_url=conn_base_url,
        conn_headers=conn_headers,
        idempotency_key=idempotency_key,
        session_id=session_id,
    )

    # The SDK's own retries are off: the credential layer
    # (``models/providers/streaming/credential_failover.py``) and the stream's re-send see every
    # failure once.
    sdk_max_retries = 0

    # The shared managed client, on the process's connections. The SDK never
    # closes a client it was given.
    from ...http_transport.http_client import get_shared_async_client

    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    configured_origin = normalize_origin(base_url or "https://api.openai.com/v1")

    kwargs: dict[str, Any] = {
        "api_key": api_key or "dummy",
        "default_headers": headers if headers else None,
        "max_retries": sdk_max_retries,
        "http_client": get_shared_async_client(
            "openai-sdk",
            consumer="provider.openai.sdk",
            configured_origin=configured_origin,
            owner_exception=OwnerURLException(
                consumer="provider.openai.sdk", origin=configured_origin
            ),
        ),
    }
    if base_url:
        kwargs["base_url"] = base_url

    return openai.AsyncOpenAI(**{k: v for k, v in kwargs.items() if v is not None})


def _resolve_cache_retention(cache_retention: str | None) -> str:
    if cache_retention:
        return cache_retention
    if os.environ.get("PI_CACHE_RETENTION") == "long":
        return "long"
    return "short"


def _build_params(
    model: "Model",
    context: "Context",
    opts: dict[str, Any],
) -> dict[str, Any]:
    messages = convert_responses_messages(model, context)
    params: dict[str, Any] = {
        "model": model.id,
        "input": messages,
        "stream": True,
    }

    session_id = opts.get("session_id")
    cache_ret = opts.get("cache_retention")
    if cache_ret != "none":
        if session_id:
            params["prompt_cache_key"] = session_id
        else:
            from openprogram.models.providers.shared.cache_key import prefix_cache_key

            params["prompt_cache_key"] = prefix_cache_key(
                getattr(model, "provider", None),
                getattr(model, "id", None),
                getattr(context, "system_prompt", None),
                [getattr(t, "name", "") for t in (getattr(context, "tools", None) or ())],
            )
        if getattr(model, "provider", None) != "xai-subscription" and _resolve_cache_retention(cache_ret) == "long":
            params["prompt_cache_retention"] = "24h"

    reasoning_effort = opts.get("reasoning_effort")
    reasoning_summary = opts.get("reasoning_summary")
    is_openai_ep = (
        getattr(model, "provider", None) == "openai"
        or "api.openai.com" in str(getattr(model, "base_url", None) or "").lower()
    )
    if opts.get("max_tokens"):
        params["max_output_tokens"] = opts["max_tokens"]
    if opts.get("temperature") is not None and not (
        getattr(model, "reasoning", False)
        and is_openai_ep
        and reasoning_effort != "none"
    ):
        params["temperature"] = opts["temperature"]

    output = opts.get("response_format")
    if output is not None:
        format_payload = {
            "type": "json_schema",
            "name": output.name,
            "strict": output.strict,
            "schema": output.schema,
        }
        if output.description is not None:
            format_payload["description"] = output.description
        params["text"] = {"format": format_payload}

    tools = getattr(context, "tools", None)
    tool_list: list[dict[str, Any]] = (
        convert_responses_tools(tools, model.api, model.id) if tools else []
    )
    # Provider-side web search (docs/reference/design/providers/requests/web-search.html):
    # the model runs the search on OpenAI's side and the stream reports it as
    # web_search_call items, which the shared processor turns into
    # ServerToolUse blocks.
    if opts.get("web_search"):
        if getattr(model, "provider", None) in _ONE_TOOL_PER_NAME:
            # A conversation's own turn keeps the local ``web_search``
            # function in its array beside the provider's search and refuses
            # its calls (loop_runner). OpenAI takes both; xAI answers 400
            # "Duplicate tool names: web_search", so the function is left out.
            tool_list = [tool for tool in tool_list
                         if not (tool.get("type") == "function" and tool.get("name") == "web_search")]
        tool_list.append({"type": "web_search"})
    cu_opt = opts.get("computer_use")
    if cu_opt:
        cu_cfg = cu_opt if isinstance(cu_opt, dict) else {}
        tool_list.append({
            "type": "computer_use_preview",
            "display_width": int(cu_cfg.get("display_width") or 1024),
            "display_height": int(cu_cfg.get("display_height") or 768),
            "environment": str(cu_cfg.get("environment") or "browser"),
        })
        params.setdefault("truncation", "auto")
    if tool_list:
        params["tools"] = tool_list
        # Caller-set pick policy. The Responses API natively takes
        # "auto" / "required" / "none" and the forced-pick shape
        # {"type": "function", "name": X} — pass through verbatim.
        tool_choice = opts.get("tool_choice")
        if tool_choice is not None:
            params["tool_choice"] = tool_choice
        if opts.get("parallel_tool_calls") is False:
            params["parallel_tool_calls"] = False

    service_tier = opts.get("service_tier")
    if service_tier:
        params["service_tier"] = service_tier

    prev_rid = opts.get("previous_response_id")
    has_prev_rid = isinstance(prev_rid, str) and bool(prev_rid.strip())
    if has_prev_rid:
        params["previous_response_id"] = str(prev_rid).strip()
    is_background = bool(opts.get("background"))
    if is_background:
        params["background"] = True
        if opts.get("stream") is False:
            params["stream"] = False

    params["store"] = bool(opts.get("store")) if "store" in opts else (is_background or has_prev_rid)

    if getattr(model, "reasoning", False):
        if reasoning_effort == "none":
            # Thinking off: only the effort, a summary of nothing is noise.
            params["reasoning"] = {"effort": "none"}
        elif reasoning_effort or reasoning_summary:
            params["reasoning"] = {
                "effort": reasoning_effort or "medium",
                "summary": reasoning_summary or "auto",
            }
        # With ``store: false`` the server keeps no reasoning, so a reasoning
        # model always asks for it back encrypted, whatever the effort (as
        # Codex does); otherwise the next tool round loses it. ``include``
        # is a top-level field and never enters the input prefix.
        if getattr(model, "provider", None) != "xai-subscription":
            params["include"] = ["reasoning.encrypted_content"]

    return params


def _is_stale_prev_response_err(exc: BaseException) -> bool:
    low = str(exc or "").lower()
    status = getattr(exc, "status_code", None)
    return (
        status == 404
        or "previous_response_id" in low
        or "previous_response_not_found" in low
        or ("404" in low and "response" in low)
        or ("expired" in low and "response" in low)
    )


def _apply_service_tier_pricing(usage: dict[str, Any], service_tier: str | None) -> None:
    """Apply service tier pricing adjustments (flex tier costs less for cached)."""
    if service_tier != "flex":
        return
    # Flex tier: cached tokens billed at lower rate (noop here since pricing is already handled)
    pass


def _untyped_output_text(raw: dict[str, Any]) -> str:
    """The reply text of output items without typed content parts: a message
    whose content is a string or untyped blocks, or an item with its own ``text``."""
    parts: list[str] = []
    for item in raw.get("output") or ():
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("text"), str):
            parts.append(item["text"].strip())
        elif item.get("type") == "message" and item.get("role") != "user":
            content = item.get("content")
            if isinstance(content, str):
                parts.append(content.strip())
            elif isinstance(content, list):
                parts.extend(block["text"].strip() for block in content
                             if isinstance(block, dict) and isinstance(block.get("text"), str))
    return "\n\n".join(part for part in parts if part)


# ---------------------------------------------------------------------------
# OpenAI ``POST /responses/compact`` reactive fast-path
# ---------------------------------------------------------------------------

_RESPONSES_COMPACT_LOCK = threading.Lock()
_RESPONSES_COMPACT_REFUSED: set[tuple[str, str, str]] = set()
_COMPACTION_ITEM_TYPES = frozenset({"compaction", "compaction_summary"})
_RESPONSES_COMPACT_UNSUPPORTED_RE = re.compile(
    r"not supported"
    r"|unsupported"
    r"|unknown url"
    r"|invalid url"
    r"|not found"
    r"|not implemented"
    r"|method not allowed"
    r"|model_not_found"
    r"|does not support.*compact"
    r"|/responses/compact",
    re.I,
)
_DATA_URL_IMAGE_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.S)


@dataclass(frozen=True)
class ResponsesCompactionResult:
    """Parsed result of OpenAI ``POST /responses/compact``."""

    response_id: str | None
    messages: list[Any]
    raw_output: list[dict[str, Any]]
    compaction_count: int
    usage: Any | None = None
    sealer_model: str = ""


def _responses_compact_key(model: "Model", base_url: str | None = None) -> tuple[str, str, str]:
    eff_base = (
        str(base_url or "").strip()
        or str(getattr(model, "base_url", None) or "").strip()
        or "https://api.openai.com/v1"
    ).rstrip("/").lower()
    return (str(getattr(model, "provider", None) or "openai"), eff_base, str(getattr(model, "id", None) or ""))


def _is_first_party_openai_url(base_url: str | None) -> bool:
    raw = str(base_url or "").strip()
    if not raw:
        return True
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme.lower() == "https"
        and (parts.hostname or "").lower() == "api.openai.com"
        and port in (None, 443)
        and parts.username is None
        and parts.password is None
    )


def supports_responses_compact(
    model: "Model",
    *,
    base_url: str | None = None,
    allow_custom_base_url: bool = False,
) -> bool:
    """Whether ``model`` is eligible for OpenAI's ``POST /responses/compact``
    reactive fast-path.

    True only for first-party OpenAI Responses API models (``api == "openai-responses"``
    and ``provider == "openai"`` on ``api.openai.com``, unless
    ``allow_custom_base_url=True``) that have not previously refused
    ``/responses/compact`` in this process.
    """
    if getattr(model, "api", None) != "openai-responses":
        return False
    provider = str(getattr(model, "provider", None) or "").strip().lower()
    if provider != "openai":
        return False
    eff_base = base_url if base_url is not None else getattr(model, "base_url", None)
    if not allow_custom_base_url and not _is_first_party_openai_url(eff_base):
        return False
    with _RESPONSES_COMPACT_LOCK:
        return _responses_compact_key(model, eff_base) not in _RESPONSES_COMPACT_REFUSED


def reset_responses_compact_fallback() -> None:
    """Clear per-process ``/responses/compact`` refusal memory (for tests)."""
    with _RESPONSES_COMPACT_LOCK:
        _RESPONSES_COMPACT_REFUSED.clear()


def _note_responses_compact_refused(model: "Model", base_url: str | None = None) -> None:
    with _RESPONSES_COMPACT_LOCK:
        _RESPONSES_COMPACT_REFUSED.add(_responses_compact_key(model, base_url))


def build_responses_compact_payload(
    model: "Model",
    context: "Context",
    opts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the JSON request body for OpenAI ``POST /responses/compact``."""
    from openprogram.models.providers.request_hygiene.sanitize_unicode import sanitize_surrogates

    options = opts or {}
    input_items = convert_responses_messages(model, context, include_system_prompt=False)
    payload: dict[str, Any] = {
        "model": model.id,
        "input": input_items,
    }
    if context.system_prompt:
        payload["instructions"] = sanitize_surrogates(context.system_prompt)
    cache_ret = options.get("cache_retention")
    if cache_ret != "none":
        session_id = options.get("session_id")
        if session_id:
            payload["prompt_cache_key"] = str(session_id)
        if _resolve_cache_retention(cache_ret) == "long":
            payload["prompt_cache_retention"] = "24h"
    service_tier = options.get("service_tier")
    if service_tier in ("auto", "default", "flex", "priority"):
        payload["service_tier"] = service_tier
    return payload


def _parse_compact_content_parts(value: Any) -> list[Any]:
    from openprogram.models.providers.types import ImageContent, TextContent

    if isinstance(value, str):
        return [TextContent(text=value)] if value else []
    parts: list[Any] = []
    for part in value or ():
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "output_text", "text"):
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(TextContent(text=text))
        elif ptype == "input_image":
            raw_url = part.get("image_url")
            url = raw_url.get("url") if isinstance(raw_url, dict) else raw_url
            if isinstance(url, str):
                match = _DATA_URL_IMAGE_RE.match(url.strip())
                if match:
                    parts.append(ImageContent(mime_type=match.group(1), data=match.group(2)))
        elif ptype == "input_file":
            fname = str(part.get("filename") or "file").strip() or "file"
            parts.append(TextContent(text=f"[{fname} compacted]"))
    return parts


def parse_responses_compact_output(
    model: "Model",
    payload: Any,
) -> ResponsesCompactionResult:
    """Parse an OpenAI ``POST /responses/compact`` JSON body into internal messages.

    Encrypted ``compaction`` items are stored on an ``AssistantMessage`` as
    ``ThinkingContent(thinking="", thinking_signature=<json>, redacted=True)``
    so ``convert_responses_messages`` replays them verbatim to the same OpenAI
    Responses model while ``transform_messages`` drops them safely if the
    conversation later moves to a different model or provider.
    """
    from openprogram.models.providers.catalog.models import calculate_cost
    from openprogram.models.providers.types import (
        AssistantMessage,
        TextContent,
        ThinkingContent,
        ToolCall,
        ToolResultMessage,
        Usage,
        UserMessage,
    )

    if not isinstance(payload, dict):
        raise ValueError("/responses/compact returned a non-object JSON payload")
    raw_output = payload.get("output")
    if not isinstance(raw_output, list) or not raw_output:
        raise ValueError("/responses/compact returned an empty output list")

    now_ms = int(time.time() * 1000)
    messages: list[Any] = []
    pending_assistant: list[Any] = []
    tool_names: dict[str, str] = {}
    tool_ids: dict[str, str] = {}
    compaction_count = 0

    def _flush_assistant() -> None:
        if not pending_assistant:
            return
        has_tool_call = any(isinstance(b, ToolCall) for b in pending_assistant)
        messages.append(
            AssistantMessage(
                content=list(pending_assistant),
                api=model.api,
                provider=model.provider,
                model=model.id,
                usage=Usage(),
                stop_reason="toolUse" if has_tool_call else "stop",
                timestamp=now_ms,
            )
        )
        pending_assistant.clear()

    clean_output: list[dict[str, Any]] = []
    for item in raw_output:
        if not isinstance(item, dict):
            continue
        clean_output.append(item)
        kind = item.get("type") or ("message" if "role" in item else None)

        if kind == "message":
            role = item.get("role")
            parts = _parse_compact_content_parts(item.get("content"))
            if role in ("system", "developer"):
                continue
            if role == "assistant":
                msg_id = str(item.get("id") or "").strip() or None
                for part in parts:
                    if isinstance(part, TextContent):
                        pending_assistant.append(
                            part.model_copy(update={"text_signature": msg_id}) if msg_id else part
                        )
            elif parts:
                _flush_assistant()
                messages.append(UserMessage(content=parts, timestamp=now_ms))

        elif kind in _COMPACTION_ITEM_TYPES:
            sealed = item.get("encrypted_content")
            if not isinstance(sealed, str) or not sealed.strip():
                raise ValueError("/responses/compact compaction item missing encrypted_content")
            kept = {k: v for k, v in item.items() if k != "id" and v is not None}
            pending_assistant.append(
                ThinkingContent(
                    type="thinking",
                    thinking="",
                    thinking_signature=json.dumps(kept, ensure_ascii=False),
                    redacted=True,
                )
            )
            compaction_count += 1

        elif kind == "reasoning":
            summary = "\n\n".join(
                str(s.get("text") or "")
                for s in (item.get("summary") or ())
                if isinstance(s, dict) and s.get("text")
            ).strip()
            sealed = item.get("encrypted_content")
            if isinstance(sealed, str) and sealed.strip():
                kept = {k: v for k, v in item.items() if k != "id" and v is not None}
                pending_assistant.append(
                    ThinkingContent(
                        type="thinking",
                        thinking=summary,
                        thinking_signature=json.dumps(kept, ensure_ascii=False),
                        redacted=not bool(summary),
                    )
                )
            elif summary:
                pending_assistant.append(ThinkingContent(type="thinking", thinking=summary))

        elif kind == "function_call":
            call_id = str(item.get("call_id") or "").strip()
            item_id = str(item.get("id") or "").strip()
            tc_id = f"{call_id}|{item_id}" if (call_id and item_id) else (call_id or item_id or "call_0")
            name = str(item.get("name") or "").strip()
            if call_id:
                tool_ids[call_id] = tc_id
                if name:
                    tool_names[call_id] = name
            pending_assistant.append(
                ToolCall(
                    type="toolCall",
                    id=tc_id,
                    name=name,
                    **read_tool_arguments(item.get("arguments")).fields(),
                )
            )

        elif kind == "function_call_output":
            _flush_assistant()
            call_id = str(item.get("call_id") or "").strip()
            raw_out = item.get("output")
            if isinstance(raw_out, str):
                out_parts = [TextContent(text=raw_out)]
            else:
                out_parts = _parse_compact_content_parts(raw_out) or [TextContent(text="")]
            messages.append(
                ToolResultMessage(
                    tool_call_id=tool_ids.get(call_id, call_id),
                    tool_name=tool_names.get(call_id, ""),
                    content=out_parts,
                    is_error=False,
                    timestamp=now_ms,
                )
            )

    _flush_assistant()
    if not messages or compaction_count <= 0:
        raise ValueError("/responses/compact output contained no usable compaction items")

    usage_obj: Usage | None = None
    usage_raw = payload.get("usage")
    if isinstance(usage_raw, dict):
        details = usage_raw.get("input_tokens_details") or {}
        cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        total_in = int(usage_raw.get("input_tokens") or 0)
        in_tok = max(0, total_in - cached)
        out_tok = int(usage_raw.get("output_tokens") or 0)
        tot_tok = int(usage_raw.get("total_tokens") or (in_tok + out_tok + cached))
        usage_obj = Usage(
            input=in_tok,
            output=out_tok,
            cache_read=cached,
            total_tokens=tot_tok,
            tokens_reported=usage_raw.get("input_tokens") is not None,
        )
        calculate_cost(model, usage_obj)

    resp_id = str(payload.get("id") or "").strip() or None
    sealer = f"{model.provider}/{model.id}" if getattr(model, "provider", None) else str(model.id)
    return ResponsesCompactionResult(
        response_id=resp_id,
        messages=messages,
        raw_output=clean_output,
        compaction_count=compaction_count,
        usage=usage_obj,
        sealer_model=sealer,
    )


def _record_compact_usage_sync(model: "Model", usage: Any) -> None:
    from openprogram.models.providers import usage_port
    from openprogram.models.providers.types import AssistantMessage

    msg = AssistantMessage(
        content=[],
        api=model.api,
        provider=model.provider,
        model=model.id,
        usage=usage,
        stop_reason="stop",
        timestamp=int(time.time() * 1000),
    )
    with usage_port.usage_scope(call_kind="compaction", call_label="responses_compact"):
        usage_port.record_message(model, msg)


def _is_responses_compact_unsupported(status_code: int, payload: Any, text: str) -> bool:
    if status_code in (404, 405, 501):
        return True
    if status_code != 400:
        return False
    err_msg = ""
    err_code = ""
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            err_msg = str(err.get("message") or "")
            err_code = str(err.get("code") or "")
    combined = f"{err_code} {err_msg} {text}"
    return bool(_RESPONSES_COMPACT_UNSUPPORTED_RE.search(combined))


async def _await_with_cancel(coro: Any, *, timeout_s: float, signal: Any) -> Any:
    """Await ``coro`` with ``timeout_s`` while polling caller ``signal``."""
    task = asyncio.ensure_future(coro)
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    try:
        while True:
            if signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set():
                task.cancel()
                raise asyncio.CancelledError("responses compact cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                task.cancel()
                raise TimeoutError(f"POST /responses/compact timed out after {timeout_s}s")
            wait_step = min(remaining, 0.25) if signal is not None else remaining
            done, _ = await asyncio.wait({task}, timeout=wait_step)
            if task in done:
                return task.result()
    except BaseException:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        raise


async def compact_via_responses_api(
    model: "Model",
    context: "Context",
    options: "SimpleStreamOptions | dict[str, Any] | None" = None,
    *,
    timeout_s: float = 45.0,
    allow_custom_base_url: bool = False,
    record_usage: bool = True,
) -> ResponsesCompactionResult | None:
    """Invoke OpenAI ``POST /responses/compact`` as a reactive fast-path.

    Returns a :class:`ResponsesCompactionResult` on success, or ``None`` when
    the model/credential is ineligible, the endpoint rejects compaction
    (remembered per process on 400/404/405/501), or the call times out or
    errors — allowing callers to fall back seamlessly to CLM-Epoch Hybrid /
    local text summarization. Caller cancellation still raises
    :class:`asyncio.CancelledError`.
    """
    opts: dict[str, Any] = (
        dict(options)
        if isinstance(options, dict)
        else (
            {
                "api_key": getattr(options, "api_key", None),
                "credential": getattr(options, "credential", None),
                "headers": getattr(options, "headers", None),
                "session_id": getattr(options, "session_id", None),
                "cache_retention": getattr(options, "cache_retention", None),
                "service_tier": getattr(options, "service_tier", None),
                "signal": getattr(options, "signal", None),
            }
            if options is not None
            else {}
        )
    )
    signal = opts.get("signal")
    if signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set():
        raise asyncio.CancelledError("responses compact cancelled")

    conn = opts.get("credential")
    if conn is not None and getattr(conn, "kind", None) in ("oauth", "device_code", "import"):
        return None
    api_key = str(opts.get("api_key") or "").strip()
    if not api_key:
        return None

    conn_base_url = conn.base_url if conn and getattr(conn, "base_url", None) else None
    conn_headers = conn.headers if conn and getattr(conn, "headers", None) else {}
    resolved_base_url, resolved_headers = _resolve_transport_config(
        model,
        context,
        api_key,
        opts.get("headers"),
        conn_base_url=conn_base_url,
        conn_headers=conn_headers,
        session_id=opts.get("session_id"),
    )
    if not supports_responses_compact(
        model,
        base_url=resolved_base_url or getattr(model, "base_url", None),
        allow_custom_base_url=allow_custom_base_url,
    ):
        return None

    body = build_responses_compact_payload(model, context, opts)
    if not body.get("input"):
        return None

    eff_base, client, req_headers = _responses_ws._responses_http_client(
        resolved_base_url or getattr(model, "base_url", None),
        api_key,
        resolved_headers,
    )
    eff_timeout = max(1.0, float(timeout_s))

    try:
        reply = await _await_with_cancel(
            client.post(
                f"{eff_base}/responses/compact",
                json=body,
                headers=req_headers,
                timeout=eff_timeout,
            ),
            timeout_s=eff_timeout,
            signal=signal,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - caller falls back to local compaction
        _log.warning("POST /responses/compact failed for %s; falling back: %s", model.id, exc)
        return None

    status = int(getattr(reply, "status_code", 0) or 0)
    raw_text = str(getattr(reply, "text", "") or "")
    try:
        payload = reply.json()
    except ValueError:
        payload = None

    if status < 200 or status >= 300:
        if _is_responses_compact_unsupported(status, payload, raw_text):
            _note_responses_compact_refused(model, eff_base)
            _log.info(
                "POST /responses/compact unsupported for %s (HTTP %d); remembering fallback",
                model.id,
                status,
            )
        else:
            _log.warning(
                "POST /responses/compact returned HTTP %d for %s; falling back: %s",
                status,
                model.id,
                raw_text[:200],
            )
        return None

    try:
        result = parse_responses_compact_output(model, payload)
    except ValueError as exc:
        _log.warning("POST /responses/compact returned unusable output for %s: %s", model.id, exc)
        return None

    if record_usage and result.usage is not None:
        try:
            _record_compact_usage_sync(model, result.usage)
        except Exception:  # noqa: BLE001 - telemetry never fails compaction
            _log.debug("failed recording /responses/compact usage", exc_info=True)

    return result
