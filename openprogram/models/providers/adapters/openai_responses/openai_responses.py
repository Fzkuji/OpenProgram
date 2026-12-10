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
from openprogram.models.providers.shared.validate_modalities import validate_input_modalities
from openprogram.models.providers.shared.simple_options import build_base_options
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
            client = _create_client(
                model, context, api_key, opts.get("headers"),
                conn_base_url=conn_base_url, conn_headers=conn_headers,
                session_id=opts.get("session_id"),
                idempotency_key=(
                    opts.get("idempotency_key")
                    if opts.get("supports_idempotency_key") else None
                ),
            )
            params = _build_params(model, context, opts)

            if opts.get("on_payload"):
                opts["on_payload"](params)
            from ...recording.capture import RESPONSES, capture_request
            capture_request(model, params, wire=RESPONSES)

            ev_stream.push({"type": "start", "partial": output})

            openai_stream = await client.responses.create(**params)
            # Per-minute headroom (``x-ratelimit-*``) the reply carries.
            from openprogram.models.providers.usage_port import observe_headers
            observe_headers(
                model.provider, api_key,
                getattr(getattr(openai_stream, "response", None), "headers", None),
                account=_conn.credential_id if _conn else None,
            )

            await process_responses_stream(
                openai_stream,
                output,
                ev_stream,
                model,
                service_tier=opts.get("service_tier"),
                apply_service_tier_pricing=_apply_service_tier_pricing,
                signal=opts.get("signal"),
            )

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

    headers: dict[str, str] = {
        **(getattr(model, "headers", None) or {}),
        **(options_headers or {}),
        **(conn_headers or {}),
    }

    # GitHub Copilot needs dynamic headers
    messages = context.messages
    has_images = has_copilot_vision_input(messages)
    copilot_headers = build_copilot_dynamic_headers(messages, has_images)

    # The credential's own base_url wins (e.g. an Aliyun Bailian api-key
    # carries its own endpoint) — else the catalog default.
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

    if opts.get("max_tokens"):
        params["max_output_tokens"] = opts["max_tokens"]
    if opts.get("temperature") is not None:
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

    params["store"] = False

    reasoning_effort = opts.get("reasoning_effort")
    reasoning_summary = opts.get("reasoning_summary")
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


def _apply_service_tier_pricing(usage: dict[str, Any], service_tier: str | None) -> None:
    """Apply service tier pricing adjustments (flex tier costs less for cached)."""
    if service_tier != "flex":
        return
    # Flex tier: cached tokens billed at lower rate (noop here since pricing is already handled)
    pass
