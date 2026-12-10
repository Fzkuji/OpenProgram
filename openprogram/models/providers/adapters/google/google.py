"""
Google Generative AI provider — mirrors packages/ai/src/providers/google.ts

Uses the new google-genai SDK (google.genai) which supersedes the deprecated
google.generativeai package.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
import threading
import time
import uuid
from typing import Any, AsyncGenerator

from ...streams.cancelable_stream import iter_until_cancelled
from ...shared.google import (
    convert_messages,
    google_search_applies,
    grounding_citations,
    grounding_search_blocks,
)
from ...shared.validate_modalities import validate_input_modalities
from ...types import (
    AssistantMessage,
    AssistantMessageEvent,
    Citation,
    Context,
    EventDone,
    EventError,
    EventServerToolEnd,
    EventServerToolStart,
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
    Model,
    ServerToolUse,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    Usage,
    is_reasoning_enabled,
)


# ---------------------------------------------------------------------------
# Message conversion
# ---------------------------------------------------------------------------

def _build_contents(context: Context, model: Model) -> list[Any]:
    """Convert Context messages to google.genai Content objects.

    The messages go through the shared Gemini conversion
    (``shared.google.convert_messages``), the one the subscription
    adapter sends too: it runs ``transform_messages`` (kept media and its
    size bound, instructions after tool results, tool call ids) and puts
    a tool result's pictures in its function response, so a request built
    from history carries what the turn carried. The SDK reads its
    camelCase dicts and base64 data as they are.
    """
    from google.genai import types as gtypes

    return [gtypes.Content.model_validate(content) for content in convert_messages(model, context)]


def _build_config(
    model: Model,
    context: Context,
    opts: SimpleStreamOptions,
) -> Any:
    """Build GenerateContentConfig from options and context."""
    from google.genai import types as gtypes

    tools: list[Any] | None = None
    if context.tools:
        # The genai SDK's ``parameters=`` kwarg is Gemini's OpenAPI-3.0
        # subset slot (``parameters_json_schema=`` is the separate
        # fuller-mode kwarg). It rejects ``additionalProperties`` /
        # ``anyOf`` / ``$schema`` / … — so run through the
        # ``gemini_openapi`` dialect, which strips all of them. (Was
        # only popping ``$schema`` here, under-cleaning everything else.)
        from openprogram.models.providers.schema import normalize
        func_decls = []
        for tool in context.tools:
            params = normalize(tool.parameters, "gemini_openapi")
            func_decls.append(
                gtypes.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description,
                    parameters=params,
                )
            )
        tools = [gtypes.Tool(function_declarations=func_decls)]

    # Google Search grounding. Function tools win when both are present
    # (see google_search_applies): the combination is rejected there.
    if opts.get("web_search") and google_search_applies(bool(tools)):
        tools = [*(tools or []), gtypes.Tool(google_search=gtypes.GoogleSearch())]

    # Thinking budget / level + thought streaming
    # Gemini 2.5 Pro and Gemini 3 models are thinking-only and reject
    # thinking_budget=0 with HTTP 400; omit thinking_config when off/unset on those.
    model_id_low = (getattr(model, "id", None) or "").lower()
    is_gemini_3 = "gemini-3" in model_id_low
    is_gemini_3_pro = is_gemini_3 and "-pro" in model_id_low
    supports_thinking = bool(getattr(model, "reasoning", True))
    thinking_only = "2.5-pro" in model_id_low or is_gemini_3
    raw_reasoning = opts.reasoning
    if supports_thinking and is_reasoning_enabled(raw_reasoning):
        if is_gemini_3:
            if isinstance(raw_reasoning, bool):
                r_key = "medium"
            elif isinstance(raw_reasoning, int):
                r_key = "low" if raw_reasoning <= 4096 else "high"
            elif isinstance(raw_reasoning, str):
                r_key = raw_reasoning.strip().lower()
            else:
                r_key = "medium"
            if is_gemini_3_pro:
                lvl_name = "LOW" if r_key in {"minimal", "low"} else "HIGH"
            else:
                _level_map = {
                    "minimal": "MINIMAL",
                    "low": "LOW",
                    "medium": "MEDIUM",
                    "high": "HIGH",
                    "xhigh": "HIGH",
                    "max": "HIGH",
                }
                lvl_name = _level_map.get(r_key, "MEDIUM")
            lvl = getattr(gtypes.ThinkingLevel, lvl_name, gtypes.ThinkingLevel.HIGH if is_gemini_3_pro else gtypes.ThinkingLevel.MEDIUM)
            thinking_config: Any = gtypes.ThinkingConfig(
                thinking_level=lvl,
                include_thoughts=True,
            )
        else:
            if isinstance(raw_reasoning, int) and not isinstance(raw_reasoning, bool):
                budget: Any = max(0, raw_reasoning)
            elif isinstance(raw_reasoning, str):
                from openprogram.models.providers.settings.thinking_spec import translate_reasoning
                budget = translate_reasoning(model.provider or "google", model.id, raw_reasoning)
            else:
                budget = 8192
            thinking_config = gtypes.ThinkingConfig(
                thinking_budget=budget if isinstance(budget, int) else 8192,
                include_thoughts=True,
            )
    elif thinking_only or not supports_thinking:
        thinking_config = None
    else:
        # thinking_budget=0 disables thinking on models that support it;
        # on non-thinking models this field is silently ignored.
        thinking_config = gtypes.ThinkingConfig(thinking_budget=0)

    output = opts.response_format
    return gtypes.GenerateContentConfig(
        system_instruction=context.system_prompt or None,
        max_output_tokens=opts.max_tokens or None,
        temperature=opts.temperature,
        stop_sequences=list(opts.stop) if opts.get("stop") else None,
        tools=tools,
        thinking_config=thinking_config,
        response_mime_type="application/json" if output is not None else None,
        response_json_schema=output.schema if output is not None else None,
    )


# ---------------------------------------------------------------------------
# stream_simple — main streaming entry point
# ---------------------------------------------------------------------------

def _map_finish_reason(reason: Any) -> str:
    value = str(getattr(reason, "value", reason) or "").upper().rsplit(".", 1)[-1]
    if value == "MAX_TOKENS":
        return "length"
    if value in {
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "MALFORMED_FUNCTION_CALL",
        "IMAGE_SAFETY",
    }:
        return "error"
    return "stop"

_GEMINI_CACHE_LOCK = threading.Lock()
_GEMINI_CACHED_CONTENTS: OrderedDict[tuple[str, str, str, str], tuple[str, float]] = OrderedDict()
_GEMINI_CACHE_UNSUPPORTED: set[tuple[str, str, str]] = set()
_MAX_GEMINI_CACHE_ENTRIES = 64
_MIN_GEMINI_CACHE_CHARS = 16_000


def _is_permanent_cache_unsupported_error(exc: Exception) -> bool:
    """Return True only when the endpoint explicitly rejects cachedContent (not 429/5xx/network)."""
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return False
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(status, int):
        if status in {408, 425, 429} or 500 <= status < 600:
            return False
        if status in {400, 404, 405, 501}:
            return True
    msg = f"{type(exc).__name__} {exc}".lower()
    if any(tok in msg for tok in ("resource_exhausted", "unavailable", "deadline", "timed out", "rate limit", "429", "502", "503", "504")):
        return False
    return any(
        tok in msg
        for tok in (
            "invalid_argument",
            "failed_precondition",
            "unimplemented",
            "unsupported",
            "cachedcontent",
            "cached_content",
            "minimum token",
            "too small",
        )
    )


async def _maybe_attach_cached_content(
    client: Any,
    model: Model,
    context: Context,
    opts: SimpleStreamOptions,
    config: Any,
    configured_origin: str,
) -> Any:
    """Create/reuse Gemini explicit ``cachedContent`` for large static prefixes when enabled."""
    if opts.get("cache_retention") == "none" or opts.get("web_search"):
        return config
    if os.environ.get("OPENPROGRAM_GEMINI_EXPLICIT_CACHE", "1").strip().lower() in {"0", "false", "off"}:
        return config
    sys_text = str(context.system_prompt or "")
    tool_specs = [
        {
            "name": str(getattr(t, "name", "") or ""),
            "description": str(getattr(t, "description", "") or ""),
            "parameters": getattr(t, "parameters", None) or {},
        }
        for t in (context.tools or ())
    ]
    serialized_tools = json.dumps(tool_specs, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    if len(sys_text) + len(serialized_tools) < _MIN_GEMINI_CACHE_CHARS:
        return config

    model_id = str(getattr(model, "id", "") or "")
    if not model_id or getattr(config, "tools", None) is None and not sys_text:
        return config
    api_key_hash = hashlib.sha256(str(opts.get("api_key") or getattr(opts, "api_key", None) or "").encode("utf-8")).hexdigest()[:16]
    unsupported_key = (model_id, configured_origin, api_key_hash)
    with _GEMINI_CACHE_LOCK:
        if unsupported_key in _GEMINI_CACHE_UNSUPPORTED:
            return config

    digest_payload = {
        "model": model_id,
        "system": sys_text,
        "tools": tool_specs,
        "response_mime_type": getattr(config, "response_mime_type", None),
        "response_schema": getattr(config, "response_schema", None),
        "tool_config": getattr(config, "tool_config", None),
    }
    digest_src = json.dumps(
        digest_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    digest = hashlib.sha256(digest_src).hexdigest()[:24]
    key = (model_id, configured_origin, api_key_hash, digest)
    now = time.monotonic()
    with _GEMINI_CACHE_LOCK:
        hit = _GEMINI_CACHED_CONTENTS.get(key)
        if hit is not None and hit[1] - 30.0 > now:
            _GEMINI_CACHED_CONTENTS.move_to_end(key)
            cache_name = hit[0]
        else:
            cache_name = ""

    if not cache_name:
        from google.genai import types as gtypes

        ttl_s = 3600 if opts.get("cache_retention") == "long" else 300
        create_cfg = gtypes.CreateCachedContentConfig(
            system_instruction=sys_text or None,
            tools=getattr(config, "tools", None),
            ttl=f"{ttl_s}s",
        )
        try:
            created = await client.aio.caches.create(model=model_id, config=create_cfg)
            cache_name = str(getattr(created, "name", "") or "")
        except Exception as exc:
            if _is_permanent_cache_unsupported_error(exc):
                with _GEMINI_CACHE_LOCK:
                    if len(_GEMINI_CACHE_UNSUPPORTED) < 256:
                        _GEMINI_CACHE_UNSUPPORTED.add(unsupported_key)
            return config
        if not cache_name:
            return config
        with _GEMINI_CACHE_LOCK:
            _GEMINI_CACHED_CONTENTS[key] = (cache_name, now + ttl_s)
            _GEMINI_CACHED_CONTENTS.move_to_end(key)
            while len(_GEMINI_CACHED_CONTENTS) > _MAX_GEMINI_CACHE_ENTRIES:
                _GEMINI_CACHED_CONTENTS.popitem(last=False)

    config.cached_content = cache_name
    config.system_instruction = None
    config.tools = None
    return config


async def stream_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """Stream a response from the Google Generative AI API using google.genai SDK."""
    validate_input_modalities(model, context)
    try:
        from google import genai
    except ImportError:
        raise ImportError(
            "The Google GenAI SDK is missing; reinstall the complete OpenProgram release."
        )

    opts = options or SimpleStreamOptions()
    api_key = opts.api_key
    if not api_key:
        raise ValueError(f"No API key for provider {model.provider}; add one with: "
                         f"openprogram providers keys {model.provider} add")

    # The SDK's own retries are off (one attempt): the credential layer
    # (``models/providers/streaming/credential_failover.py``) and the stream's re-send see every
    # failure once.
    from google.genai.types import HttpRetryOptions
    from openprogram.models.providers.http_transport.http_client import build_google_http_options
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    sdk_attempts = 1
    base_url = (getattr(model, "base_url", None) or "").strip()
    is_vertex = (
        getattr(model, "provider", None) == "google-vertex"
        or "aiplatform.googleapis.com" in base_url.lower()
    )
    if is_vertex and api_key and api_key != "<authenticated>":
        configured_origin = normalize_origin(
            base_url or "https://aiplatform.googleapis.com"
        )
        client_kwargs: dict[str, Any] = {"vertexai": True, "api_key": api_key}
    elif is_vertex:
        project = (
            os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GCLOUD_PROJECT")
            or os.environ.get("GOOGLE_VERTEX_PROJECT")
            or ""
        ).strip() or None
        location = (
            os.environ.get("GOOGLE_CLOUD_LOCATION")
            or os.environ.get("GOOGLE_VERTEX_LOCATION")
            or ""
        ).strip() or "global"
        base_origin = normalize_origin(base_url) if base_url else ""
        if base_origin and base_origin != "https://aiplatform.googleapis.com":
            configured_origin = base_origin
        elif location != "global":
            configured_origin = f"https://{location}-aiplatform.googleapis.com"
        else:
            configured_origin = "https://aiplatform.googleapis.com"
        client_kwargs = {"vertexai": True, "project": project, "location": location}
    else:
        configured_origin = normalize_origin(
            base_url or "https://generativelanguage.googleapis.com"
        )
        client_kwargs = {"api_key": api_key}

    http_options = build_google_http_options(
        configured_origin,
        owner_exception=OwnerURLException(
            consumer="provider.google.sdk", origin=configured_origin
        ),
        retry_options=HttpRetryOptions(
            attempts=sdk_attempts,
            initial_delay=1.0,
            max_delay=30.0,
            exp_base=2.0,
            jitter=0.25,
            http_status_codes=[429, 500, 502, 503, 504],
        ),
    )
    client = genai.Client(**client_kwargs, http_options=http_options)

    contents = _build_contents(context, model)
    config = _build_config(model, context, opts)
    config = await _maybe_attach_cached_content(client, model, context, opts, config, configured_origin)

    partial = AssistantMessage.empty(model)
    content_blocks: list[Any] = []
    current_block: TextContent | ThinkingContent | None = None
    usage_final = Usage()
    terminal_reason = "stop"
    grounding: Any = None

    _signal = getattr(opts, "signal", None)

    def _cancelled() -> bool:
        f = getattr(_signal, "is_set", None)
        return bool(_signal is not None and callable(f) and f())

    def _block_index() -> int:
        return len(content_blocks) - 1

    def _is_thinking_part(part: Any) -> bool:
        return getattr(part, "thought", False) is True

    def _retain_thought_signature(existing: str | None, new_sig: Any) -> str | None:
        if new_sig:
            import base64
            if isinstance(new_sig, bytes):
                return base64.b64encode(new_sig).decode("ascii")
            return str(new_sig)
        return existing

    def _merge_terminal_reason(current: str, new: str) -> str:
        priority = {"stop": 0, "length": 1, "error": 2}
        return new if priority.get(new, 0) > priority.get(current, 0) else current

    from ...recording.capture import GOOGLE, capture_request
    capture_request(model, {"model": model.id, "contents": contents, "config": config}, wire=GOOGLE)

    yield EventStart(type="start", partial=partial)

    try:
        stream = await client.aio.models.generate_content_stream(
            model=model.id,
            contents=contents,
            config=config,
        )

        async for chunk in iter_until_cancelled(stream, _cancelled):
            # Caller cancel (Stop button): raising abandons the SDK stream;
            # the except below finalizes the turn as "aborted".
            if _cancelled():
                from openprogram.models.providers.failures.errors import StreamAborted
                raise StreamAborted("stream cancelled by caller signal")
            if chunk.usage_metadata is not None:
                um = chunk.usage_metadata
                usage_final = Usage(
                    tokens_reported=um.prompt_token_count is not None and um.candidates_token_count is not None,
                    input=max(0, (um.prompt_token_count or 0) - (um.cached_content_token_count or 0)),
                    cache_read=um.cached_content_token_count or 0,
                    output=(um.candidates_token_count or 0) + (um.thoughts_token_count or 0),
                    total_tokens=um.total_token_count or 0,
                )
                partial.usage = usage_final

            prompt_feedback = getattr(chunk, "prompt_feedback", None)
            block_reason = getattr(prompt_feedback, "block_reason", None)
            if block_reason is not None and str(
                getattr(block_reason, "value", block_reason)
            ) != "BLOCKED_REASON_UNSPECIFIED":
                terminal_reason = _merge_terminal_reason(terminal_reason, "error")

            for candidate in (chunk.candidates or []):
                finish_reason = getattr(candidate, "finish_reason", None)
                if finish_reason is not None:
                    terminal_reason = _merge_terminal_reason(
                        terminal_reason,
                        _map_finish_reason(finish_reason),
                    )
                if getattr(candidate, "grounding_metadata", None) is not None:
                    grounding = candidate.grounding_metadata
                if not candidate.content or not candidate.content.parts:
                    continue
                for part in candidate.content.parts:
                    # Handle function_call parts
                    fc = getattr(part, "function_call", None)
                    if fc:
                        # Close current block
                        if current_block is not None:
                            if isinstance(current_block, TextContent):
                                yield EventTextEnd(type="text_end", content_index=_block_index(), content=current_block.text, partial=partial)
                            elif isinstance(current_block, ThinkingContent):
                                yield EventThinkingEnd(type="thinking_end", content_index=_block_index(), content=current_block.thinking, partial=partial)
                            current_block = None

                        idx = len(content_blocks)
                        args = dict(fc.args) if fc.args else {}
                        ts_b64: str | None = None
                        ts_raw = getattr(part, "thought_signature", None)
                        if ts_raw:
                            import base64
                            if isinstance(ts_raw, bytes):
                                ts_b64 = base64.b64encode(ts_raw).decode("ascii")
                            elif isinstance(ts_raw, str):
                                ts_b64 = ts_raw
                        fc_id = getattr(fc, "id", None) or f"call_{uuid.uuid4().hex[:8]}_{idx}_{fc.name}"
                        tc = ToolCall(
                            type="toolCall",
                            id=fc_id,
                            name=fc.name,
                            arguments=args,
                            thought_signature=ts_b64,
                        )
                        content_blocks.append(tc)
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventToolCallStart(type="toolcall_start", content_index=idx, partial=partial)
                        yield EventToolCallDelta(type="toolcall_delta", content_index=idx, delta=json.dumps(args), partial=partial)
                        yield EventToolCallEnd(type="toolcall_end", content_index=idx, tool_call=tc, partial=partial)
                        continue

                    # Handle text/thinking parts
                    part_text = getattr(part, "text", None)
                    if part_text is not None:
                        is_thinking = _is_thinking_part(part)

                        # Check if we need to switch block type
                        if (current_block is None or
                            (is_thinking and not isinstance(current_block, ThinkingContent)) or
                            (not is_thinking and not isinstance(current_block, TextContent))):

                            # Close previous block
                            if current_block is not None:
                                if isinstance(current_block, TextContent):
                                    yield EventTextEnd(type="text_end", content_index=_block_index(), content=current_block.text, partial=partial)
                                elif isinstance(current_block, ThinkingContent):
                                    yield EventThinkingEnd(type="thinking_end", content_index=_block_index(), content=current_block.thinking, partial=partial)

                            # Start new block
                            if is_thinking:
                                current_block = ThinkingContent(type="thinking", thinking="")
                                content_blocks.append(current_block)
                                partial = partial.model_copy(update={"content": list(content_blocks)})
                                yield EventThinkingStart(type="thinking_start", content_index=_block_index(), partial=partial)
                            else:
                                current_block = TextContent(type="text", text="")
                                content_blocks.append(current_block)
                                partial = partial.model_copy(update={"content": list(content_blocks)})
                                yield EventTextStart(type="text_start", content_index=_block_index(), partial=partial)

                        # Append to current block
                        if isinstance(current_block, ThinkingContent):
                            current_block = ThinkingContent(
                                type="thinking",
                                thinking=current_block.thinking + part_text,
                                thinking_signature=_retain_thought_signature(
                                    getattr(current_block, "thinking_signature", None),
                                    getattr(part, "thought_signature", None),
                                ),
                            )
                            content_blocks[_block_index()] = current_block
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventThinkingDelta(type="thinking_delta", content_index=_block_index(), delta=part_text, partial=partial)
                        elif isinstance(current_block, TextContent):
                            current_block = TextContent(type="text", text=current_block.text + part_text)
                            content_blocks[_block_index()] = current_block
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventTextDelta(type="text_delta", content_index=_block_index(), delta=part_text, partial=partial)

        # Grounding citations land on the last text block before its text_end.
        if grounding is not None:
            text_indexes = [i for i, b in enumerate(content_blocks) if isinstance(b, TextContent)]
            if text_indexes:
                citations = grounding_citations(
                    grounding, "".join(content_blocks[i].text for i in text_indexes),
                )
                if citations:
                    last = text_indexes[-1]
                    content_blocks[last] = content_blocks[last].model_copy(
                        update={"citations": [Citation.model_validate(c) for c in citations]},
                    )
                    if current_block is not None and last == _block_index():
                        current_block = content_blocks[last]
                    partial = partial.model_copy(update={"content": list(content_blocks)})

        # Close final block
        if current_block is not None:
            if isinstance(current_block, TextContent):
                yield EventTextEnd(type="text_end", content_index=_block_index(), content=current_block.text, partial=partial)
            elif isinstance(current_block, ThinkingContent):
                yield EventThinkingEnd(type="thinking_end", content_index=_block_index(), content=current_block.thinking, partial=partial)

        # One ServerToolUse per grounding query. Never a ToolCall: the
        # provider already ran the search, so it cannot flip stop_reason.
        for search in grounding_search_blocks(grounding):
            server_tool = ServerToolUse.model_validate(search)
            content_blocks.append(server_tool)
            partial = partial.model_copy(update={"content": list(content_blocks)})
            idx = len(content_blocks) - 1
            yield EventServerToolStart(type="servertool_start", content_index=idx, partial=partial)
            yield EventServerToolEnd(type="servertool_end", content_index=idx, server_tool=server_tool, partial=partial)

        has_tool_calls = any(isinstance(b, ToolCall) for b in content_blocks)
        stop_reason = (
            "toolUse" if has_tool_calls and terminal_reason == "stop" else terminal_reason
        )
        final_content = (
            content_blocks
            if terminal_reason == "stop"
            else [block for block in content_blocks if not isinstance(block, ToolCall)]
        )

        final = AssistantMessage(
            role="assistant",
            content=final_content,
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=usage_final,
            stop_reason=stop_reason,
            timestamp=int(time.time() * 1000),
        )
        if stop_reason == "error":
            yield EventError(type="error", reason="error", error=final)
        else:
            yield EventDone(type="done", reason=stop_reason, message=final)

    except Exception as e:
        if not _cancelled():
            # Raise so the classification layer (the re-send of a dropped
            # connection, failover, retry) sees the real exception. An error
            # event here reads as a terminal message and is never classified.
            raise
        # User cancel is not an error: finalize as "aborted" (anthropic's
        # cancel semantics), preserving whatever content already streamed.
        stop = "aborted"
        error_msg = AssistantMessage(
            role="assistant",
            content=content_blocks or [TextContent(type="text", text="")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=usage_final,
            stop_reason=stop,
            error_message=str(e),
            timestamp=int(time.time() * 1000),
        )
        yield EventError(type="error", reason=stop, error=error_msg)
