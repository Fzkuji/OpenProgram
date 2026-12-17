"""
OpenAI Responses API provider.

Handles reasoning, prompt caching, service tiers, and GitHub Copilot integration.

Mirrors openai-responses.ts
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

from openprogram.models.providers.shared.github_copilot_headers import build_copilot_dynamic_headers, has_copilot_vision_input
from openprogram.models.providers.shared.openai_responses import (
    convert_responses_messages,
    convert_responses_tools,
    process_responses_stream,
)
from openprogram.models.providers.shared.responses_ws import (
    compact_responses,
    responses_ws_enabled,
    try_open_responses_ws_turn,
)
from openprogram.models.providers.shared.validate_modalities import validate_input_modalities
from openprogram.models.providers.shared.simple_options import apply_on_payload, build_base_options
from openprogram.models.providers.streams.event_stream import EventStream

if TYPE_CHECKING:
    from openprogram.models.providers.types import Context, Model, SimpleStreamOptions

#: Providers that refuse a function tool named like their built-in search.
_ONE_TOOL_PER_NAME = frozenset({"xai", "xai-subscription"})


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

            openai_stream = None
            from openprogram.models.providers.usage_port import observe_headers

            if responses_ws_enabled(getattr(model, "provider", None), resolved_base_url):
                openai_stream = await try_open_responses_ws_turn(
                    base_url=resolved_base_url,
                    api_key=api_key,
                    headers=resolved_headers,
                    body=params,
                    signal=opts.get("signal"),
                    on_headers=lambda hdrs: observe_headers(
                        model.provider,
                        api_key,
                        hdrs,
                        account=_conn.credential_id if _conn else None,
                    ),
                )
            if openai_stream is None:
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
                    openai_stream = await client.responses.create(**params)
                except Exception as create_exc:
                    if "previous_response_id" not in params or not _is_stale_prev_response_err(create_exc):
                        raise
                    retry_params = dict(params)
                    retry_params.pop("previous_response_id", None)
                    retry_params["input"] = convert_responses_messages(model, context)
                    openai_stream = await client.responses.create(**retry_params)
                # Per-minute headroom (``x-ratelimit-*``) the reply carries.
                observe_headers(
                    model.provider, api_key,
                    getattr(getattr(openai_stream, "response", None), "headers", None),
                    account=_conn.credential_id if _conn else None,
                )

            if params.get("stream") is False and (
                params.get("background") or not hasattr(openai_stream, "__aiter__")
            ):
                import json as _json
                from openprogram.models.providers.catalog.models import calculate_cost
                from openprogram.models.providers.shared.responses_ws import poll_background_response
                from openprogram.models.providers.types import (
                    TextContent,
                    ThinkingContent,
                    ToolCall,
                    Usage,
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
                        raw_args = item.get("arguments")
                        parsed_args: dict[str, Any] = {}
                        if isinstance(raw_args, dict):
                            parsed_args = raw_args
                        elif isinstance(raw_args, str) and raw_args.strip():
                            try:
                                maybe_dict = _json.loads(raw_args)
                                if isinstance(maybe_dict, dict):
                                    parsed_args = maybe_dict
                            except ValueError:
                                parsed_args = {}
                        output.content.append(
                            ToolCall(
                                type="toolCall",
                                id=tc_id or "call_0",
                                name=str(item.get("name") or ""),
                                arguments=parsed_args,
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
                    norm_bg = normalize_responses_compaction_result(raw_dict)
                    summary_txt = str(norm_bg.get("summary_text") or "").strip()
                    if summary_txt:
                        output.content.append(TextContent(type="text", text=summary_txt))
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

            try:
                await process_responses_stream(
                    openai_stream,
                    output,
                    ev_stream,
                    model,
                    service_tier=opts.get("service_tier"),
                    apply_service_tier_pricing=_apply_service_tier_pricing,
                    signal=opts.get("signal"),
                )
            finally:
                aclose = getattr(openai_stream, "aclose", None)
                if callable(aclose):
                    await aclose()

            if output.stop_reason in ("aborted", "error"):
                raise RuntimeError("stream ended with error stop_reason")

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

    # Shared hardened httpx client: unified proxy semantics + keepalive,
    # one connection pool per event loop (the SDK never closes
    # externally-supplied clients).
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


async def compact_openai_responses(
    model: "Model",
    context: "Context",
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compress conversation history via OpenAI ``POST /responses/compact``."""
    opts = options or {}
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
    )
    items = convert_responses_messages(model, context)
    return await compact_responses(
        base_url=resolved_base_url,
        api_key=api_key,
        model_id=model.id,
        input_items=items,
        instructions=getattr(context, "system_prompt", None),
        headers=resolved_headers,
    )


def normalize_responses_compaction_result(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Extract portable ``summary_text``, ``output_items``, and ``usage`` from ``/responses/compact`` output."""
    if not isinstance(raw, dict):
        return {"summary_text": "", "output_items": [], "encrypted_items": [], "usage": {}}
    output_items = raw.get("output") if isinstance(raw.get("output"), list) else []
    clean_items = [dict(item) for item in output_items if isinstance(item, dict)]
    usage = dict(raw.get("usage")) if isinstance(raw.get("usage"), dict) else {}
    parts: list[str] = []
    encrypted_items: list[dict[str, Any]] = []
    for item in clean_items:
        itype = str(item.get("type") or "")
        if itype == "compaction" and isinstance(item.get("encrypted_content"), str) and item["encrypted_content"]:
            # Never fabricate placeholder prose as summary_text (would replace history on fallback).
            encrypted_items.append(item)
        elif isinstance(item.get("text"), str) and item["text"].strip():
            parts.append(item["text"].strip())
        elif itype == "message":
            content = item.get("content")
            if isinstance(content, str) and content.strip():
                parts.append(content.strip())
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str) and block["text"].strip():
                        parts.append(block["text"].strip())
    summary_text = str(raw.get("summary_text") or "").strip() or "\n\n".join(parts)
    return {
        "summary_text": summary_text,
        "output_items": clean_items,
        "encrypted_items": encrypted_items,
        "usage": usage,
    }
