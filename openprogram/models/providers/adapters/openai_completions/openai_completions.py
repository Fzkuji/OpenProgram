"""
OpenAI Chat Completions API provider — mirrors packages/ai/src/providers/openai-completions.ts
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, AsyncGenerator

_log = logging.getLogger(__name__)

# Seconds to keep reading after finish_reason for a usage-only chunk.
USAGE_DRAIN_S = 1.5


def _partial_recovery_mod():
    from ...streams import partial_recovery

    return partial_recovery



def _sdk():
    """The ``openai`` SDK, imported when a request first needs it.

    The provider catalog imports this module in every process to register
    the provider; the SDK takes 0.25 s to import and is used only by a
    request through this adapter, so a command or a turn on another
    provider does not pay for it.
    """
    try:
        import openai
    except ImportError as exc:  # pragma: no cover - base dependency, normally present
        raise ImportError(
            "The 'openai' Python SDK is required to use the OpenAI "
            "(Chat Completions) provider. It ships as a base dependency, so "
            "this means the installation is incomplete; reinstall the "
            "complete OpenProgram release."
        ) from exc
    return openai


def __getattr__(name: str):
    # ``_openai`` read from outside the module is the SDK itself.
    if name == "_openai":
        return _sdk()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

from ...types import (
    AssistantMessage,
    AssistantMessageEvent,
    AudioContent,
    Context,
    EventDone,
    EventError,
    EventRetry,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    EventThinkingDelta,
    EventThinkingEnd,
    EventThinkingStart,
    EventToolCallDelta,
    EventToolCallEnd,
    EventToolCallStart,
    ImageContent,
    Model,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ...streams.cancelable_stream import iter_until_cancelled
from ...streams.stream_idle import (
    StreamIdleTimeout,
    event_idle_timeout_s,
    idle_bounded_open,
)
from ...failures.errors import classify_error
from ...streams.json_parse import parse_partial_json
from ...streams.think_tag_stream import InlineThinkStreamParser
from ...streams.tool_arguments import ReadArguments, read_tool_arguments
from ...streams.stream_retry import PROVIDER_STREAM_MAX_ATTEMPTS, stream_backoff_seconds
from ...request_hygiene.sanitize_unicode import sanitize_surrogates
from ...shared.request_body import prebuilt
from ...shared.wire_history import WireForm, model_key, of_messages, wire_items
from ...shared.simple_options import apply_on_payload
from ...shared.transform_messages import (
    sanitize_tool_call_id as _sanitize_tool_call_id,
    transform_segment as _transform_segment,
)
from ...shared.validate_modalities import validate_input_modalities


def _usage_from_chunk(u: Any) -> Usage:
    """Parse a completions-API usage payload into our Usage.

    Cached-prefix tokens arrive in two wire conventions — OpenAI-style
    ``prompt_tokens_details.cached_tokens`` and DeepSeek-style top-level
    ``prompt_cache_hit_tokens``. Both report ``prompt_tokens`` INCLUSIVE
    of the cached part, so split it out (same semantics as
    openai_responses.py). Reasoning tokens are already included in billable
    ``completion_tokens`` and must not be subtracted a second time.
    """
    usage = Usage(
        tokens_reported=all(getattr(u, key, None) is not None for key in ("prompt_tokens", "completion_tokens")),
        input=getattr(u, "prompt_tokens", 0) or 0,
        output=getattr(u, "completion_tokens", 0) or 0,
        total_tokens=getattr(u, "total_tokens", 0) or 0,
    )
    pd = getattr(u, "prompt_tokens_details", None)
    cached = (getattr(pd, "cached_tokens", 0) or 0) if pd else 0
    if not cached:
        cached = getattr(u, "prompt_cache_hit_tokens", 0) or 0
    if cached:
        usage.cache_read = cached
        usage.input = max(0, usage.input - cached)
    ticks = getattr(u, "cost_in_usd_ticks", None)
    if isinstance(ticks, (int, float)) and ticks >= 0:
        usage.provider_cost_usd = ticks / 10_000_000_000
    return usage


def _uses_developer_role(model: Model) -> bool:
    """Check if model uses 'developer' role instead of 'system'.

    Only OpenAI's own reasoning models take the system prompt as a
    'developer' message. Third-party OpenAI-compatible endpoints
    (deepseek, groq, ...) reject unknown roles with a 400
    (`unknown variant 'developer'`), which killed every turn that had
    a system prompt — i.e. exactly the turns where tools were enabled,
    since the tool inventory rides the system prompt.
    """
    if not getattr(model, "reasoning", False):
        return False
    provider = (getattr(model, "provider", "") or "").lower()
    base_url = (getattr(model, "base_url", "") or "").lower()
    return provider == "openai" or "api.openai.com" in base_url


def _uses_max_completion_tokens(model: Model) -> bool:
    """Check if model uses max_completion_tokens instead of max_tokens.

    Local OpenAI-compatible servers (Ollama, LM Studio, llama.cpp, vLLM,
    custom local servers) expect standard ``max_tokens`` even for reasoning
    models, whereas OpenAI-family cloud reasoning endpoints expect
    ``max_completion_tokens``.
    """
    if not getattr(model, "reasoning", False):
        return False
    from ...catalog.local import is_local_provider
    if is_local_provider(getattr(model, "provider", "") or ""):
        return False
    return True


def _completions_tool_call_id(id_: str) -> str:
    """Tool-call id as sent to a Chat Completions endpoint.

    History from the Responses path stores composite ids
    (``call_x|fc_y``); the ``fc_`` item-id half is Responses-only, so
    keep just the call half. Official Chat Completions caps tool_call_id
    at 40 chars — anything longer or with illegal characters is hashed
    deterministically, so the assistant/tool pair stays matched (both
    sides route through this same function).
    """
    return _sanitize_tool_call_id(id_, max_len=40, strip_item_id=True)


# Chat Completions endpoints stream a model's reasoning in one of these
# fields (DeepSeek, Kimi, GLM and vLLM: reasoning_content; OpenRouter and
# others: reasoning; some llama.cpp builds: reasoning_text).
_REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")


def _reasoning_delta(delta: Any) -> tuple[str | None, str]:
    """The field a streamed delta carries reasoning in, and that text."""
    for field in _REASONING_FIELDS:
        value = getattr(delta, field, None)
        if isinstance(value, str) and value:
            return field, value
    return None, ""


def _requires_reasoning_content(model: Model) -> bool:
    """DeepSeek's thinking mode wants ``reasoning_content`` on every replayed
    assistant message, empty when that message had none."""
    base_url = (getattr(model, "base_url", "") or "").lower()
    return bool(getattr(model, "reasoning", False)) and (
        model.provider == "deepseek" or "deepseek.com" in base_url)


def _replay_reasoning(entry: dict[str, Any], msg: AssistantMessage, model: Model) -> None:
    """Send a same-model assistant message's reasoning back with it.

    Thinking models plan across tool calls; dropping their earlier reasoning
    makes every round start the plan over. ``transform_messages`` has
    already turned another model's reasoning into text, so the thinking
    blocks left here are this model's own. They go back in the field they
    arrived in (as Pi, KimiCode and Maka do)."""
    blocks = [b for b in msg.content if isinstance(b, ThinkingContent)
              and not b.redacted and b.thinking.strip()]
    if blocks:
        field = blocks[0].reasoning_field
        if field not in _REASONING_FIELDS:
            field = "reasoning_content"
        entry[field] = "\n".join(sanitize_surrogates(b.thinking) for b in blocks)
    if _requires_reasoning_content(model):
        entry.setdefault("reasoning_content", "")


def _request_messages(model: Model, context: Context) -> list[dict[str, Any]]:
    """The request's messages. The ones before the open step are those earlier
    requests were given (``shared.wire_history``)."""
    return wire_items(context.messages, WireForm(
        key=("completions", model_key(model)),
        transform=lambda messages: _transform_segment(messages, model),
        convert=lambda messages, _before: _build_messages(of_messages(messages), model),
    ), lead=_build_messages(Context(system_prompt=context.system_prompt, messages=[]), model))


def _build_messages(context: Context, model: Model) -> list[dict[str, Any]]:
    """Convert Context messages to OpenAI Chat Completions format."""
    result: list[dict[str, Any]] = []

    if context.system_prompt:
        role = "developer" if _uses_developer_role(model) else "system"
        result.append({"role": role, "content": sanitize_surrogates(context.system_prompt)})

    # Tool messages carry text only, so a run's images and audio follow it as
    # one user message, each kind only when the model accepts it.
    accepts = set(model.input or ["text"])
    attached: list[dict[str, Any]] = []

    def flush() -> None:
        if attached:
            result.append({"role": "user", "content": [
                {"type": "text", "text": "Attached media from tool results:"}, *attached]})
            attached.clear()

    for msg in context.messages:
        if not isinstance(msg, ToolResultMessage):
            flush()
        if isinstance(msg, UserMessage):
            if isinstance(msg.content, str):
                if msg.content.strip():
                    result.append({"role": "user", "content": sanitize_surrogates(msg.content)})
            else:
                content_blocks: list[dict[str, Any]] = []
                for block in msg.content:
                    if isinstance(block, TextContent):
                        if block.text.strip():
                            content_blocks.append({"type": "text", "text": sanitize_surrogates(block.text)})
                    elif isinstance(block, ImageContent):
                        content_blocks.append({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{block.mime_type};base64,{block.data}",
                            },
                        })
                if content_blocks:
                    result.append({"role": "user", "content": content_blocks})

        elif isinstance(msg, AssistantMessage):
            tool_calls = [c for c in msg.content if isinstance(c, ToolCall)]
            text_parts = [c for c in msg.content if isinstance(c, TextContent)]
            text = " ".join(sanitize_surrogates(t.text) for t in text_parts) if text_parts else None

            if tool_calls:
                tc_list = [
                    {
                        "id": _completions_tool_call_id(tc.id),
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": sanitize_surrogates(json.dumps(tc.arguments or {})),
                        },
                    }
                    for tc in tool_calls
                ]
                entry: dict[str, Any] = {"role": "assistant", "tool_calls": tc_list}
                if text:
                    entry["content"] = text
                _replay_reasoning(entry, msg, model)
                result.append(entry)
            else:
                entry = {"role": "assistant", "content": text or ""}
                _replay_reasoning(entry, msg, model)
                if (text or "").strip() or any(
                    str(entry.get(k) or "").strip() for k in _REASONING_FIELDS
                ):
                    result.append(entry)

        elif isinstance(msg, ToolResultMessage):
            content_text = " ".join(
                sanitize_surrogates(b.text) for b in msg.content if isinstance(b, TextContent)
            )
            result.append({
                "role": "tool",
                "tool_call_id": _completions_tool_call_id(msg.tool_call_id),
                "content": content_text,
            })
            for block in msg.content:
                if isinstance(block, ImageContent) and "image" in accepts:
                    attached.append({"type": "image_url",
                                     "image_url": {"url": f"data:{block.mime_type};base64,{block.data}"}})
                elif isinstance(block, AudioContent) and "audio" in accepts:
                    attached.append({"type": "input_audio",
                                     "input_audio": {"data": block.data, "format": _audio_format(block.mime_type)}})

    flush()
    return result


def _audio_format(mime_type: str) -> str:
    """The ``input_audio`` format name for a MIME type: audio/wav -> wav."""
    sub = (mime_type or "").split("/")[-1].lower()
    return {"mpeg": "mp3", "x-wav": "wav", "wave": "wav"}.get(sub, sub or "wav")


def _build_tools(context: Context, model: Model) -> list[dict[str, Any]] | None:
    if not context.tools:
        return None
    # Schema dialect + strict flag are decided by the unified
    # ``providers.schema`` layer, keyed on (api, model, provider_id).
    # Cloud Chat Completions resolves to openai_strict + strict:true;
    # local OpenAI-compatible servers default to passthrough without
    # sending proprietary ``strict`` unless OPENPROGRAM_STRICT_TOOLS=1.
    from openprogram.models.providers.catalog.local import is_local_provider
    from openprogram.models.providers.schema import normalize_for, wants_strict_flag
    api = model.api
    mid = model.id
    pid = getattr(model, "provider", None)
    local = is_local_provider(pid or "")
    out: list[dict[str, Any]] = []
    for tool in context.tools:
        strict = wants_strict_flag(api, mid, tool.parameters, provider_id=pid)
        fn_obj: dict[str, Any] = {
            "name": tool.name,
            "description": tool.description,
            "parameters": normalize_for(api, tool.parameters, mid, provider_id=pid),
        }
        if not local or strict:
            fn_obj["strict"] = strict
        out.append({"type": "function", "function": fn_obj})
    return out


async def stream_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """Stream a response from the OpenAI Chat Completions API."""
    _sdk()
    opts = options or SimpleStreamOptions()

    from openprogram.models.auth.provider_policy import require_supported_provider
    require_supported_provider(model.provider)
    validate_input_modalities(model, context)

    # The SDK's own retries are off: the credential layer
    # (``models/providers/streaming/credential_failover.py``) and the stream's re-send see every
    # failure once.
    sdk_max_retries = 0

    # The credential chosen for this request by the credential layer every
    # adapter is wrapped in; ``None`` for a caller's own key or a provider
    # without stored credentials (a local server).
    _conn = getattr(opts, "credential", None)
    _cred_id: str | None = _conn.credential_id if _conn else None
    _client_api_key = opts.api_key

    # The credential's own base_url wins (e.g. an Aliyun Bailian api_key
    # carries its own endpoint) — else the catalog default, unless that
    # default is just the stock OpenAI endpoint (None lets the SDK use its
    # own default rather than us hardcoding it here).
    base_url = (_conn.base_url if _conn and _conn.base_url else None) \
        or (model.base_url if model.base_url != "https://api.openai.com/v1" else None)
    extra_headers = {**(opts.headers or {}), **(_conn.headers if _conn else {})}
    from ...shared.opencode_headers import opencode_headers
    extra_headers.update(opencode_headers(model.provider, base_url, opts.session_id))
    if opts.get("supports_idempotency_key") and opts.get("idempotency_key"):
        extra_headers["Idempotency-Key"] = opts["idempotency_key"]

    # SuperGrok / X Premium+ OAuth is not an api.x.ai key. Force the
    # official CLI chat proxy + identity headers even if an older
    # login seeded models at api.x.ai.
    if model.provider == "xai-subscription":
        from openprogram.models.providers.adapters.xai_subscription.headers import (
            CLI_CHAT_PROXY_BASE_URL,
            grok_cli_headers,
        )
        base_url = CLI_CHAT_PROXY_BASE_URL
        extra_headers.update(grok_cli_headers(model.id))

    if model.provider == "github-copilot" or "copilot" in (base_url or "").lower():
        from openprogram.models.providers.shared.github_copilot_headers import (
            build_copilot_dynamic_headers,
            has_copilot_vision_input,
        )
        extra_headers.update(
            build_copilot_dynamic_headers(
                context.messages, has_copilot_vision_input(context.messages)
            )
        )

    request_headers = {}
    from ...catalog.local import is_local_provider
    if is_local_provider(model.provider):
        from ...settings.storage import _resolve_base_url
        base_url = _resolve_base_url(model.provider) or base_url
        if not _client_api_key:
            # Explicit SDK value prevents fallback to OPENAI_API_KEY.
            _client_api_key = "openprogram-local-no-key"
            # The SDK validates explicit omission in per-request headers.
            request_headers["Authorization"] = _sdk().Omit()
    if not _client_api_key:
        # No key in the AuthStore. Fail here with a precise message —
        # NEVER hand api_key=None to the SDK, which would silently
        # fall back to the OPENAI_API_KEY env var (wrong key, wrong
        # provider, misleading 401s).
        from ...failures.errors import ErrorReason, LLMError
        raise LLMError(
            message=(
                f"No API key configured for provider '{model.provider}'. "
                f"Add one in Settings → Model Services, or run: "
                f"openprogram providers keys {model.provider} add"
            ),
            reason=ErrorReason.AUTHENTICATION,
            retryable=False,
            provider=model.provider,
            model=model.id,
        )

    # The shared managed client, on the process's connections. The SDK never
    # closes a client it was given.
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    from ...http_transport.http_client import get_shared_async_client

    configured_url = base_url or "https://api.openai.com/v1"
    configured_origin = normalize_origin(configured_url)

    client = _sdk().AsyncOpenAI(
        api_key=_client_api_key,
        base_url=base_url,
        default_headers=extra_headers or None,
        max_retries=sdk_max_retries,
        http_client=get_shared_async_client(
            "openai-sdk",
            consumer="provider.openai.sdk",
            configured_origin=configured_origin,
            owner_exception=OwnerURLException(
                consumer="provider.openai.sdk", origin=configured_origin
            ),
        ),
    )

    messages = _request_messages(model, context)
    tools = _build_tools(context, model)

    params: dict[str, Any] = {
        "model": model.id,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if request_headers:
        params["extra_headers"] = request_headers

    if opts.max_tokens:
        if _uses_max_completion_tokens(model):
            params["max_completion_tokens"] = opts.max_tokens
        else:
            params["max_tokens"] = opts.max_tokens

    prov_low = str(getattr(model, "provider", None) or "").strip().lower()
    url_low = str(configured_url or getattr(model, "base_url", None) or "").strip().lower()
    is_openai_ep = prov_low == "openai" or "api.openai.com" in url_low

    # Non-reasoning models reject the reasoning_effort parameter.
    if opts.reasoning and getattr(model, "reasoning", False):
        from openprogram.models.providers.settings.thinking_spec import translate_reasoning
        effort = translate_reasoning(
            model.provider or "openai", model.id, opts.reasoning)
        if effort is not None:
            params["reasoning_effort"] = effort

    if opts.temperature is not None and not (
        getattr(model, "reasoning", False)
        and is_openai_ep
        and params.get("reasoning_effort") != "none"
    ):
        params["temperature"] = opts.temperature
    if opts.get("stop") and "api.x.ai" not in str(model.base_url or ""):
        # xAI's chat API refuses any stop ("does not support parameter
        # stop"); the reply runs on and max_tokens still bounds it
        params["stop"] = list(opts.stop)

    output = opts.response_format
    if output is not None:
        schema_payload = {
            "name": output.name,
            "strict": output.strict,
            "schema": output.schema,
        }
        if output.description is not None:
            schema_payload["description"] = output.description
        params["response_format"] = {
            "type": "json_schema",
            "json_schema": schema_payload,
        }

    if tools:
        params["tools"] = tools
        # Caller-set pick policy. Chat Completions takes "auto" /
        # "required" / "none" verbatim; the framework's forced-pick
        # shape {"type": "function", "name": X} maps to the nested
        # {"function": {"name": X}} form this API expects.
        tool_choice = opts.get("tool_choice")
        if tool_choice is not None:
            if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
                params["tool_choice"] = {
                    "type": "function",
                    "function": {"name": tool_choice.get("name")},
                }
            else:
                params["tool_choice"] = tool_choice
        if opts.get("parallel_tool_calls") is False:
            params["parallel_tool_calls"] = False

    # Per-request speed / priority tier ("priority" = the Fast mode,
    # "flex" = cheaper-slower). The Responses path already forwards
    # this; mirror it here so Chat Completions honours the same knob.
    service_tier = opts.get("service_tier")
    if service_tier:
        params["service_tier"] = service_tier

    # Prompt-cache routing & extended retention for OpenAI / OpenRouter / vLLM / SGLang.
    import os as _os

    raw_cache_ret = opts.get("cache_retention")
    if raw_cache_ret:
        eff_cache_ret = str(raw_cache_ret).strip().lower()
    elif _os.environ.get("PI_CACHE_RETENTION", "").strip().lower() == "long":
        eff_cache_ret = "long"
    else:
        eff_cache_ret = "short"
    if eff_cache_ret != "none" and (is_openai_ep or prov_low in {"openrouter", "vllm", "sglang"}):
        sess_key = opts.get("session_id")
        if not sess_key:
            from openprogram.models.providers.shared.cache_key import prefix_cache_key

            sess_key = prefix_cache_key(
                getattr(model, "provider", None),
                getattr(model, "id", None),
                getattr(context, "system_prompt", None),
                [getattr(t, "name", "") for t in (getattr(context, "tools", None) or ())],
            )
        params["prompt_cache_key"] = sess_key
        if is_openai_ep and eff_cache_ret == "long":
            params["prompt_cache_retention"] = "24h"

    partial = AssistantMessage.empty(model)
    content_blocks: list[Any] = []
    text_index = -1
    thinking_index = -1
    thinking_open = False
    tool_indices: dict[str, int] = {}
    tool_arg_buffers: dict[str, str] = {}
    usage = Usage()
    actual_tier = None
    finish_reason = None
    think_parser = InlineThinkStreamParser()
    # After finish_reason, Grok/xAI often keep SSE open for a usage
    # chunk or [DONE] that never arrives. Hang here = text done, UI
    # still running. Drain usage briefly, then stop.
    finished_at = None

    _signal = getattr(opts, "signal", None)

    def _user_cancelled() -> bool:
        f = getattr(_signal, "is_set", None)
        return bool(_signal is not None and callable(f) and f())

    def _stop() -> bool:
        if _user_cancelled():
            return True
        if finished_at is not None and (time.monotonic() - finished_at) >= USAGE_DRAIN_S:
            return True
        return False

    # The caller's last word on the body (the Anthropic adapter's hook too):
    # the gateway names a model's upstream at OpenRouter here
    if opts.get("on_payload"):
        params = await apply_on_payload(opts["on_payload"], params, model)

    from ...recording.capture import COMPLETIONS, capture_request
    capture_request(model, params, wire=COMPLETIONS)

    yield EventStart(type="start", partial=partial)

    try:
        from ...streaming.budget import provider_retry_attempts
        attempts = provider_retry_attempts(PROVIDER_STREAM_MAX_ATTEMPTS)
        _attempt = 0
        transport_reserved = 0
        # Set while the endpoint is unreachable and retries are spent: the
        # request waits for the network instead of failing the turn.
        network_wait: dict[str, float] | None = None
        blocks_finalized = False
        _raw_pr = opts.get("partial_recovery")
        partial_recovery_on = (
            bool(_raw_pr)
            if isinstance(_raw_pr, bool)
            else (
                str(_raw_pr).strip().lower() in ("1", "true", "yes", "on")
                if _raw_pr is not None
                else _os.environ.get("OPENPROGRAM_PARTIAL_RECOVERY", "").strip().lower() in ("1", "true", "yes", "on")
            )
        )
        accumulated_usage = Usage()
        continuations_used = 0
        base_messages: list[dict[str, Any]] | None = None

        def _emit_thinking_piece(field: str | None, piece: str) -> list[AssistantMessageEvent]:
            nonlocal text_index, thinking_index, thinking_open, partial
            out_events: list[AssistantMessageEvent] = []
            if text_index >= 0:
                out_events.append(EventTextEnd(
                    type="text_end",
                    content_index=text_index,
                    content=content_blocks[text_index].text,
                    partial=partial,
                ))
                text_index = -1
            if thinking_index == -1:
                thinking_index = len(content_blocks)
                thinking_open = True
                content_blocks.append(ThinkingContent(
                    type="thinking", thinking="", reasoning_field=field))
                partial = partial.model_copy(update={"content": list(content_blocks)})
                out_events.append(EventThinkingStart(type="thinking_start", content_index=thinking_index, partial=partial))

            content_blocks[thinking_index] = ThinkingContent(
                type="thinking",
                thinking=content_blocks[thinking_index].thinking + piece,
                reasoning_field=content_blocks[thinking_index].reasoning_field,
            )
            partial = partial.model_copy(update={"content": list(content_blocks)})
            out_events.append(EventThinkingDelta(
                type="thinking_delta",
                content_index=thinking_index,
                delta=piece,
                partial=partial,
            ))
            return out_events

        def _emit_text_piece(piece: str) -> list[AssistantMessageEvent]:
            nonlocal text_index, thinking_index, thinking_open, partial
            out_events: list[AssistantMessageEvent] = []
            if thinking_open and thinking_index >= 0:
                out_events.append(EventThinkingEnd(
                    type="thinking_end",
                    content_index=thinking_index,
                    content=content_blocks[thinking_index].thinking,
                    partial=partial,
                ))
                thinking_open = False
                thinking_index = -1

            if text_index == -1:
                text_index = len(content_blocks)
                content_blocks.append(TextContent(type="text", text=""))
                partial = partial.model_copy(update={"content": list(content_blocks)})
                out_events.append(EventTextStart(type="text_start", content_index=text_index, partial=partial))

            content_blocks[text_index] = TextContent(
                type="text",
                text=content_blocks[text_index].text + piece,
            )
            partial = partial.model_copy(update={"content": list(content_blocks)})
            out_events.append(EventTextDelta(
                type="text_delta",
                content_index=text_index,
                delta=piece,
                partial=partial,
            ))
            return out_events

        def _finalize_open_blocks():
            nonlocal blocks_finalized, thinking_open, thinking_index
            if blocks_finalized:
                return []
            blocks_finalized = True
            end_events: list[AssistantMessageEvent] = []
            for kind, piece in think_parser.flush():
                if not piece:
                    continue
                if kind == "thinking":
                    end_events.extend(_emit_thinking_piece(None, piece))
                else:
                    end_events.extend(_emit_text_piece(piece))
            if thinking_open and thinking_index >= 0:
                end_events.append(EventThinkingEnd(
                    type="thinking_end",
                    content_index=thinking_index,
                    content=content_blocks[thinking_index].thinking,
                    partial=partial,
                ))
                thinking_open = False
                thinking_index = -1
            if text_index >= 0:
                end_events.append(EventTextEnd(
                    type="text_end",
                    content_index=text_index,
                    content=content_blocks[text_index].text,
                    partial=partial,
                ))
            for idx_key, idx in tool_indices.items():
                raw = tool_arg_buffers.get(idx_key, "{}")
                if finish_reason in (None, "length"):
                    # Cut off with the reply, whose calls are dropped below.
                    parsed = parse_partial_json(raw)
                    read = ReadArguments(parsed if isinstance(parsed, dict) else {})
                else:
                    read = read_tool_arguments(raw)
                tc = content_blocks[idx]
                content_blocks[idx] = ToolCall(
                    type="toolCall",
                    id=tc.id,
                    name=tc.name,
                    **read.fields(),
                )
                end_events.append(EventToolCallEnd(
                    type="toolcall_end",
                    content_index=idx,
                    tool_call=content_blocks[idx],
                    partial=partial.model_copy(update={"content": list(content_blocks)}),
                ))
            return end_events

        while True:
            try:
                # Response headers or a chunk that never come end the
                # attempt as a retryable StreamIdleTimeout, retried below.
                idle_s = event_idle_timeout_s()
                async with await idle_bounded_open(
                    client.chat.completions.create(**prebuilt(params)), idle_s,
                    label=model.provider,
                ) as stream:
                    # Per-minute headroom (``x-ratelimit-*``) the reply carries.
                    from openprogram.models.providers.usage_port import observe_headers
                    observe_headers(
                        model.provider, _client_api_key,
                        getattr(getattr(stream, "response", None), "headers", None),
                        account=_cred_id,
                    )
                    async for chunk in iter_until_cancelled(
                        stream, _stop, idle_s=idle_s, label=f"{model.provider} chunk",
                    ):
                        actual_tier = getattr(chunk, "service_tier", None) or actual_tier
                        # Process usage from chunks
                        if chunk.usage:
                            usage = _usage_from_chunk(chunk.usage)

                        if not chunk.choices:
                            if finished_at is not None:
                                break
                            continue

                        delta = chunk.choices[0].delta
                        chunk_finish_reason = chunk.choices[0].finish_reason
                        # Keep an explicit terminal reason across trailing
                        # usage/empty choices chunks. A later None must not
                        # turn a real length/tool_calls finish into a stop.
                        if chunk_finish_reason is not None:
                            finish_reason = chunk_finish_reason

                        # Reasoning arrives in one of several fields; the
                        # block records which, so the history sends it back
                        # in the same field (_build_messages).
                        reasoning_field, reasoning_content = _reasoning_delta(delta)
                        if reasoning_content:
                            think_parser.disable()
                            for ev in _emit_thinking_piece(reasoning_field, reasoning_content):
                                yield ev

                        # Text delta (also parses leading inline <think>/<thought> tags
                        # when a local server streams reasoning inside delta.content).
                        if delta.content:
                            for kind, piece in think_parser.feed(delta.content):
                                if not piece:
                                    continue
                                if kind == "thinking":
                                    for ev in _emit_thinking_piece(None, piece):
                                        yield ev
                                else:
                                    for ev in _emit_text_piece(piece):
                                        yield ev

                        # Tool call deltas
                        if delta.tool_calls:
                            for tc_delta in delta.tool_calls:
                                tc_id = tc_delta.id or ""
                                idx_key = str(tc_delta.index)

                                if idx_key not in tool_indices:
                                    idx = len(content_blocks)
                                    tool_indices[idx_key] = idx
                                    tool_arg_buffers[idx_key] = ""
                                    content_blocks.append(ToolCall(
                                        type="toolCall",
                                        id=tc_id or f"call_{idx}",
                                        name=tc_delta.function.name or "",
                                        arguments={},
                                    ))
                                    partial = partial.model_copy(update={"content": list(content_blocks)})
                                    yield EventToolCallStart(type="toolcall_start", content_index=idx, partial=partial)

                                if tc_delta.function and tc_delta.function.arguments:
                                    tool_arg_buffers[idx_key] += tc_delta.function.arguments
                                    partial = partial.model_copy(update={"content": list(content_blocks)})
                                    yield EventToolCallDelta(
                                        type="toolcall_delta",
                                        content_index=tool_indices[idx_key],
                                        delta=tc_delta.function.arguments,
                                        partial=partial,
                                    )

                        if chunk_finish_reason:
                            for ev in _finalize_open_blocks():
                                partial = ev.partial
                                yield ev

                            # finish_reason is the end of choices. Do not wait
                            # forever for [DONE] — that left Grok turns running
                            # after the last token. Keep a short drain for the
                            # trailing include_usage chunk.
                            if chunk.usage:
                                break
                            finished_at = time.monotonic()

                if transport_reserved:
                    from ...failures.recovery import current_recovery
                    recovery = current_recovery.get()
                    if recovery is not None:
                        recovery.refund("transport", transport_reserved)
                # Opt-in partial continuation on silent EOF truncation before finish_reason.
                if (
                    partial_recovery_on
                    and finish_reason is None
                    and not _user_cancelled()
                ):
                    pr = _partial_recovery_mod()
                    max_cont = pr.max_continuations(opts)
                    if continuations_used < max_cont:
                        partial_text = pr.extract_continuable_text(
                            content_blocks, min_chars=pr.min_partial_chars(opts),
                        )
                        if partial_text is not None:
                            accumulated_usage = pr.accumulate_usage(accumulated_usage, usage)
                            usage = Usage()
                            continuations_used += 1
                            if base_messages is None:
                                base_messages = list(params["messages"])
                            params = {
                                **params,
                                "messages": [
                                    *base_messages,
                                    {"role": "assistant", "content": partial_text},
                                    {"role": "user", "content": pr.CONTINUATION_USER_PROMPT},
                                ],
                            }
                            if thinking_open and thinking_index >= 0:
                                yield EventThinkingEnd(
                                    type="thinking_end",
                                    content_index=thinking_index,
                                    content=content_blocks[thinking_index].thinking,
                                    partial=partial,
                                )
                                thinking_open = False
                            thinking_index = -1
                            finish_reason = None
                            finished_at = None
                            blocks_finalized = False
                            _log.info(
                                "OpenAI Completions partial recovery continuation %d/%d after silent EOF (%d chars preserved)",
                                continuations_used, max_cont, len(partial_text),
                            )
                            capture_request(model, params, wire=COMPLETIONS)
                            continue
                break
            except Exception as e:
                committed = any(
                    not isinstance(b, ThinkingContent) for b in content_blocks
                )
                if partial_recovery_on and committed and not _user_cancelled():
                    pr = _partial_recovery_mod()
                    max_cont = pr.max_continuations(opts)
                    if (
                        continuations_used < max_cont
                        and pr.is_recoverable_partial_failure(e)
                    ):
                        partial_text = pr.extract_continuable_text(
                            content_blocks, min_chars=pr.min_partial_chars(opts),
                        )
                        if partial_text is not None:
                            accumulated_usage = pr.accumulate_usage(accumulated_usage, usage)
                            usage = Usage()
                            continuations_used += 1
                            if base_messages is None:
                                base_messages = list(params["messages"])
                            params = {
                                **params,
                                "messages": [
                                    *base_messages,
                                    {"role": "assistant", "content": partial_text},
                                    {"role": "user", "content": pr.CONTINUATION_USER_PROMPT},
                                ],
                            }
                            if thinking_open and thinking_index >= 0:
                                yield EventThinkingEnd(
                                    type="thinking_end",
                                    content_index=thinking_index,
                                    content=content_blocks[thinking_index].thinking,
                                    partial=partial,
                                )
                                thinking_open = False
                            thinking_index = -1
                            finish_reason = None
                            finished_at = None
                            blocks_finalized = False
                            _log.info(
                                "OpenAI Completions partial recovery continuation %d/%d after %s (%d chars preserved)",
                                continuations_used, max_cont, type(e).__name__, len(partial_text),
                            )
                            capture_request(model, params, wire=COMPLETIONS)
                            continue
                if not isinstance(e, (_sdk().APIError, StreamIdleTimeout)):
                    raise
                _, retryable = classify_error(e)
                # "Committed" means user-visible output (text / tool calls).
                # Thinking-only content is safe to discard and regenerate —
                # xAI reasoning models routinely die mid-thinking with a
                # retryable "Internal error during token generation", and
                # treating that half-thinking as committed turned every such
                # blip into a dead turn. The UI reconciles on turn_end with
                # the provider's final content list, so the retried stream's
                # thinking replaces the discarded prefix.
                # A status the provider answered with (a limit, a refusal, a
                # server error) is the credential layer's to wait out, retry
                # or switch (models/providers/streaming/credential_failover.py); this loop re-sends
                # only what failed in transport.
                answered = getattr(e, "status_code", None) is not None
                if committed or not retryable or answered or _user_cancelled():
                    raise
                from ...failures.recovery import reserve_recovery, current_recovery
                from ...http_transport.deadline import expired as _dl_expired, remaining as _dl_remaining
                from ...streams.stream_retry import (
                    _sleep_unless_aborted,
                    is_network_unreachable,
                    network_wait_allowed,
                    network_wait_delay,
                    network_wait_started,
                    retry_after_beyond_cap,
                    retry_error_text,
                )
                retry_after = getattr(e, "retry_after_s", None) or None
                if _dl_expired() or retry_after_beyond_cap(retry_after):
                    e.transport_exhausted = True
                    raise
                unreachable = is_network_unreachable(e)
                if network_wait is not None and not unreachable:
                    # The network answered: the outage spent those retries,
                    # so this failure starts a fresh budget.
                    recovery = current_recovery.get()
                    if recovery is not None:
                        recovery.refund("transport", transport_reserved)
                    transport_reserved = 0
                    network_wait = None
                    _attempt = 0
                    _log.info("network wait: network is back")
                if network_wait is None:
                    if _attempt >= attempts - 1 or not reserve_recovery("transport"):
                        if (
                            not unreachable
                            or not network_wait_allowed(attempts)
                            or network_wait_delay(network_wait_started(), 0) is None
                        ):
                            e.transport_exhausted = True
                            raise
                        network_wait = {"started": network_wait_started(), "probes": 0}
                        _log.info(
                            "network wait: endpoint unreachable — %s; waiting for the network", e,
                        )
                    else:
                        transport_reserved += 1
                had_emitted = (
                    bool(content_blocks)
                    or thinking_index >= 0
                    or text_index >= 0
                    or bool(tool_indices)
                )
                if network_wait is not None:
                    sleep_s = network_wait_delay(network_wait["started"], int(network_wait["probes"]))
                    if sleep_s is None:
                        e.transport_exhausted = True
                        raise
                    network_wait["probes"] += 1
                    retry_event = EventRetry(
                        attempt=int(network_wait["probes"]), max_attempts=None,
                        reason="network_wait", delay_ms=round(sleep_s * 1000),
                        error=retry_error_text(e),
                        restart=True if had_emitted else None,
                    )
                else:
                    sleep_s = stream_backoff_seconds(_attempt, retry_after)
                    left = _dl_remaining()
                    if left is not None and left <= sleep_s:
                        e.transport_exhausted = True
                        raise
                    recovery = current_recovery.get()
                    if recovery is not None:
                        recovery.started(provider=model.provider, model=model.id, retry_reason="transport")
                    retry_event = EventRetry(
                        attempt=_attempt + 2, max_attempts=attempts,
                        reason="transport", delay_ms=round(sleep_s * 1000),
                        error=retry_error_text(e),
                        restart=True if had_emitted else None,
                    )
                    _log.info(
                        "stream retry: attempt %s/%s after %.1fs — %s",
                        _attempt + 1, attempts, sleep_s, e,
                    )
                    _attempt += 1
                # Reset per-attempt stream state so the retry starts clean.
                content_blocks = []
                text_index = -1
                thinking_index = -1
                thinking_open = False
                tool_indices = {}
                tool_arg_buffers = {}
                blocks_finalized = False
                usage = Usage()
                actual_tier = None
                finish_reason = None
                finished_at = None
                partial = AssistantMessage.empty(model)
                think_parser = InlineThinkStreamParser()
                yield retry_event
                await _sleep_unless_aborted(sleep_s, _user_cancelled)

        for ev in _finalize_open_blocks():
            partial = ev.partial
            yield ev

        # Build final message
        stop_reason_map = {
            "stop": "stop", "length": "length", "tool_calls": "toolUse",
            "function_call": "toolUse", "content_filter": "error",
        }
        # Missing/unknown termination is incomplete. A nominal stop with
        # only thinking is also incomplete. Return a length continuation to
        # the agent loop so each paid request retains its own usage record.
        stop_reason = stop_reason_map.get(finish_reason, "length")
        if stop_reason == "stop" and not any(
            not isinstance(block, ThinkingContent) for block in content_blocks
        ):
            stop_reason = "length"
        if stop_reason == "length" and tool_indices:
            content_blocks = [b for b in content_blocks if not isinstance(b, ToolCall)]
            tool_indices.clear()
        if tool_indices and stop_reason == "stop":
            stop_reason = "toolUse"

        if _user_cancelled():
            stop_reason = "aborted"

        if continuations_used > 0:
            pr = _partial_recovery_mod()
            content_blocks = pr.merge_adjacent_text_blocks(content_blocks)
            usage = pr.accumulate_usage(accumulated_usage, usage)

        from ...catalog.models import calculate_cost
        usage.requested_service_tier = opts.get("service_tier")
        usage.service_tier = actual_tier
        calculate_cost(model, usage)
        final = AssistantMessage(
            role="assistant",
            content=content_blocks,
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=usage,
            stop_reason=stop_reason,
            timestamp=int(time.time() * 1000),
        )
        
        # EventDone only accepts "stop", "length", "toolUse"
        # For "error" or "aborted", emit EventError instead
        if stop_reason in ("error", "aborted"):
            yield EventError(type="error", reason=stop_reason, error=final)
        else:
            yield EventDone(type="done", reason=stop_reason, message=final)

    except _sdk().APIError:
        # Re-raise so the classification layer (_build_llm_error /
        # should_failover / retry) sees the real exception — yielding
        # EventError here made agent_loop treat the failure as a normal
        # terminal message and the error was never classified.
        raise
    except Exception as e:
        if not _user_cancelled():
            raise  # same rationale as the APIError branch above
        # User cancel that surfaced as an exception — finalize as
        # "aborted", not an error, preserving streamed content.
        error_msg = AssistantMessage(
            role="assistant",
            content=content_blocks or [TextContent(type="text", text="")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=usage,
            stop_reason="aborted",
            error_message=str(e),
            timestamp=int(time.time() * 1000),
        )
        yield EventError(type="error", reason="aborted", error=error_msg)
