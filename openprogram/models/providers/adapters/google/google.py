"""
Google Generative AI provider — mirrors packages/ai/src/providers/google.ts

Uses the new google-genai SDK (google.genai) which supersedes the deprecated
google.generativeai package.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from typing import Any, AsyncGenerator

from ...streams.cancelable_stream import iter_until_cancelled
from ...shared.google import (
    build_function_calling_config,
    convert_messages,
    google_search_applies,
    grounding_citations,
    grounding_search_blocks,
)
from ...shared.simple_options import apply_on_payload
from ...shared.validate_modalities import validate_input_modalities
from ...shared.wire_history import WireItems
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

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Message conversion
# ---------------------------------------------------------------------------

def _build_contents(context: Context, model: Model) -> list[dict[str, Any]]:
    """The conversation as ``generateContent`` takes it.

    The messages go through the shared Gemini conversion
    (``shared.google.convert_messages``), the one the subscription
    adapter sends too: it runs ``transform_messages`` (kept media and its
    size bound, instructions after tool results, tool call ids) and puts
    a tool result's pictures in its function response, so a request built
    from history carries what the turn carried.

    The result is the body's own ``contents``, spelled as the SDK's models
    write it, so it is sent without them (:func:`_open_stream`).
    """
    return convert_messages(model, context, _as_the_sdk_writes)


def _as_the_sdk_writes(contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turns with their binary fields spelled as the SDK's models write them."""
    for content in contents:
        for part in content["parts"]:
            if "inlineData" in part:
                part["inlineData"] = {**part["inlineData"], "data": _url_safe(part["inlineData"]["data"])}
            if "thoughtSignature" in part:
                part["thoughtSignature"] = _url_safe(part["thoughtSignature"])
            pictures = (part.get("functionResponse") or {}).get("parts")
            if pictures:
                part["functionResponse"] = {**part["functionResponse"], "parts": [
                    {"inline_data": {"mime_type": picture["inlineData"]["mimeType"],
                                     "data": _url_safe(picture["inlineData"]["data"])}}
                    for picture in pictures]}
    return contents


def _url_safe(data: str) -> str:
    """Base64 in the padded URL-safe alphabet, which the SDK writes bytes in."""
    return data.replace("+", "-").replace("/", "_") + "=" * (-len(data) % 4)


async def _open_stream(client: Any, model_id: str, contents: Any, config: Any) -> Any:
    """Open the reply to ``contents``.

    The SDK turns typed contents into its models and back, block by block,
    and again on every chunk of the reply, so its cost grows with the
    conversation. A finished body is merged into the request as it is
    instead, over a placeholder the SDK requires (the rule of
    ``shared.request_body``).
    """
    from google.genai import types as gtypes

    if (isinstance(config, gtypes.GenerateContentConfig) and isinstance(contents, list) and contents
            and (isinstance(contents, WireItems) or all(isinstance(item, dict) for item in contents))):
        options = config.http_options or gtypes.HttpOptions()
        extra = {"contents": [*contents], **(options.extra_body or {})}
        config = config.model_copy(update={"http_options": options.model_copy(update={"extra_body": extra})})
        contents = [gtypes.Content(role="user", parts=[gtypes.Part(text="")])]
    return await client.aio.models.generate_content_stream(model=model_id, contents=contents, config=config)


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

    model_id_low = (getattr(model, "id", None) or "").lower()
    is_gemini_3 = "gemini-3" in model_id_low
    is_gemini_3_pro = is_gemini_3 and "-pro" in model_id_low
    # generateContent rejects mixing built-in server tools (code_execution / url_context)
    # with function_declarations; function tools take precedence when present.
    can_combine_builtin = not context.tools

    raw_ce = opts.get("code_execution")
    ce_enabled = (
        bool(raw_ce)
        if raw_ce is not None
        else os.environ.get("OPENPROGRAM_GEMINI_CODE_EXECUTION", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    if ce_enabled and hasattr(gtypes, "ToolCodeExecution") and can_combine_builtin:
        tools = [*(tools or []), gtypes.Tool(code_execution=gtypes.ToolCodeExecution())]

    if opts.get("url_context") and hasattr(gtypes, "UrlContext") and can_combine_builtin:
        tools = [*(tools or []), gtypes.Tool(url_context=gtypes.UrlContext())]

    cu_opt = opts.get("computer_use")
    if cu_opt and hasattr(gtypes, "ComputerUse"):
        cu_cfg = cu_opt if isinstance(cu_opt, dict) else {}
        cu_env = str(cu_cfg.get("environment") or "ENVIRONMENT_BROWSER")
        cu_kw: dict[str, Any] = {"environment": cu_env}
        excl = cu_cfg.get("excluded_predefined_functions")
        if isinstance(excl, (list, tuple)) and excl:
            cu_kw["excluded_predefined_functions"] = [str(x) for x in excl]
        tools = [*(tools or []), gtypes.Tool(computer_use=gtypes.ComputerUse(**cu_kw))]

    # Thinking budget / level + thought streaming
    # Gemini 2.5 Pro and Gemini 3 models are thinking-only and reject
    # thinking_budget=0 with HTTP 400; omit thinking_config when off/unset on those.
    supports_thinking = bool(getattr(model, "reasoning", True))
    thinking_only = "2.5-pro" in model_id_low or is_gemini_3
    raw_reasoning = opts.reasoning
    if supports_thinking and is_reasoning_enabled(raw_reasoning):
        if is_gemini_3:
            from openprogram.models.providers.settings.thinking_spec import translate_reasoning

            if isinstance(raw_reasoning, bool):
                r_key = "medium"
            elif isinstance(raw_reasoning, int):
                r_key = "low" if raw_reasoning <= 4096 else "high"
            elif isinstance(raw_reasoning, str):
                r_key = raw_reasoning.strip().lower()
            else:
                r_key = "medium"
            translated_lvl = translate_reasoning(model.provider or "google", model.id, r_key)
            lvl_name = str(translated_lvl or ("high" if is_gemini_3_pro else "medium")).upper()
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
    tool_config: Any = None
    if tools and opts.get("tool_choice") is not None:
        fc_cfg = build_function_calling_config(opts.get("tool_choice"))
        if fc_cfg is not None:
            tool_config = gtypes.ToolConfig(
                function_calling_config=gtypes.FunctionCallingConfig(
                    mode=fc_cfg["mode"],
                    allowed_function_names=fc_cfg.get("allowedFunctionNames"),
                )
            )
    return gtypes.GenerateContentConfig(
        system_instruction=context.system_prompt or None,
        max_output_tokens=opts.max_tokens or None,
        temperature=opts.temperature,
        stop_sequences=list(opts.stop) if opts.get("stop") else None,
        tools=tools,
        tool_config=tool_config,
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
_GEMINI_CACHE_KV_NS = "gemini_cached_contents"


def _resolve_gemini_cache_adapter() -> Any | None:
    try:
        from openprogram.state.backend_adapter import (
            distributed_coordination_enabled,
            get_state_backend_adapter,
        )

        if distributed_coordination_enabled():
            return get_state_backend_adapter()
    except Exception:
        return None
    return None


def _kv_get_gemini_cache(adapter: Any, kv_key: str) -> tuple[str, float] | None:
    try:
        raw = adapter.get(_GEMINI_CACHE_KV_NS, kv_key)
    except Exception:
        return None
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        obj = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    name = str(obj.get("name") or "").strip()
    expires_wall = obj.get("expires_at")
    if not name or not isinstance(expires_wall, (int, float)):
        return None
    remaining = float(expires_wall) - time.time()
    if remaining <= 30.0:
        return None
    return name, remaining


def _kv_set_gemini_cache(adapter: Any, kv_key: str, cache_name: str, ttl_s: float) -> None:
    try:
        payload = json.dumps(
            {"name": cache_name, "expires_at": time.time() + ttl_s},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        adapter.set(_GEMINI_CACHE_KV_NS, kv_key, payload, ttl_s=float(ttl_s))
    except Exception:
        _log.debug("gemini cache KV set skipped", exc_info=True)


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
        "response_json_schema": getattr(config, "response_json_schema", None),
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
    kv_key = f"{hashlib.sha256(repr(key).encode('utf-8')).hexdigest()[:32]}"
    now = time.monotonic()
    with _GEMINI_CACHE_LOCK:
        hit = _GEMINI_CACHED_CONTENTS.get(key)
        if hit is not None and hit[1] - 30.0 > now:
            _GEMINI_CACHED_CONTENTS.move_to_end(key)
            cache_name = hit[0]
        else:
            cache_name = ""

    adapter = _resolve_gemini_cache_adapter() if not cache_name else None
    if not cache_name and adapter is not None:
        kv_hit = await asyncio.to_thread(_kv_get_gemini_cache, adapter, kv_key)
        if kv_hit is not None:
            cache_name, remaining_s = kv_hit
            with _GEMINI_CACHE_LOCK:
                _GEMINI_CACHED_CONTENTS[key] = (cache_name, time.monotonic() + remaining_s)
                _GEMINI_CACHED_CONTENTS.move_to_end(key)
                while len(_GEMINI_CACHED_CONTENTS) > _MAX_GEMINI_CACHE_ENTRIES:
                    _GEMINI_CACHED_CONTENTS.popitem(last=False)

    if not cache_name:
        from google.genai import types as gtypes

        ttl_s = 3600 if opts.get("cache_retention") == "long" else 300
        create_cfg = gtypes.CreateCachedContentConfig(
            system_instruction=sys_text or None,
            tools=getattr(config, "tools", None),
            tool_config=getattr(config, "tool_config", None),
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
        kv_adapter = adapter or _resolve_gemini_cache_adapter()
        if kv_adapter is not None:
            await asyncio.to_thread(_kv_set_gemini_cache, kv_adapter, kv_key, cache_name, float(ttl_s))

    config.cached_content = cache_name
    config.system_instruction = None
    config.tools = None
    config.tool_config = None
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
    # ``None`` until the reply names a finish or block reason: a stream that
    # ends without one was cut off.
    terminal_reason: str | None = None
    grounding: Any = None
    url_ctx: Any = None
    last_code_exec_idx: int | None = None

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

    def _merge_terminal_reason(current: str | None, new: str) -> str:
        priority = {"stop": 0, "length": 1, "error": 2}
        return new if current is None or priority.get(new, 0) > priority.get(current, 0) else current

    payload: dict[str, Any] = {"model": model.id, "contents": contents, "config": config}
    if opts.get("on_payload"):
        payload = await apply_on_payload(opts["on_payload"], payload, model)
        contents = payload.get("contents", contents)
        config = payload.get("config", config)

    from ...recording.capture import GOOGLE, capture_request
    capture_request(model, payload, wire=GOOGLE)

    yield EventStart(type="start", partial=partial)

    try:
        stream = await _open_stream(client, model.id, contents, config)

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
                if getattr(candidate, "url_context_metadata", None) is not None:
                    url_ctx = candidate.url_context_metadata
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
                        ts_b64 = _retain_thought_signature(None, getattr(part, "thought_signature", None))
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

                    executable_code = getattr(part, "executable_code", None)
                    if executable_code is not None:
                        if current_block is not None:
                            if isinstance(current_block, TextContent):
                                yield EventTextEnd(type="text_end", content_index=_block_index(), content=current_block.text, partial=partial)
                            elif isinstance(current_block, ThinkingContent):
                                yield EventThinkingEnd(type="thinking_end", content_index=_block_index(), content=current_block.thinking, partial=partial)
                            current_block = None
                        lang_raw = getattr(executable_code, "language", "PYTHON")
                        lang = str(getattr(lang_raw, "value", lang_raw) or "PYTHON")
                        code_txt = str(getattr(executable_code, "code", "") or "")
                        ec_id = str(getattr(executable_code, "id", None) or f"ce_{uuid.uuid4().hex[:8]}")
                        ts_b64 = _retain_thought_signature(None, getattr(part, "thought_signature", None))
                        raw_ec = {"executable_code": {"id": ec_id, "language": lang, "code": code_txt}}
                        if ts_b64:
                            raw_ec["thought_signature"] = ts_b64
                        st = ServerToolUse(
                            type="serverToolUse",
                            id=ec_id,
                            name="code_execution",
                            input={"language": lang, "code": code_txt},
                            status="searching",
                            raw=raw_ec,
                        )
                        content_blocks.append(st)
                        last_code_exec_idx = len(content_blocks) - 1
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventServerToolStart(type="servertool_start", content_index=last_code_exec_idx, partial=partial)
                        continue

                    code_exec_res = getattr(part, "code_execution_result", None)
                    if code_exec_res is not None:
                        if current_block is not None:
                            if isinstance(current_block, TextContent):
                                yield EventTextEnd(type="text_end", content_index=_block_index(), content=current_block.text, partial=partial)
                            elif isinstance(current_block, ThinkingContent):
                                yield EventThinkingEnd(type="thinking_end", content_index=_block_index(), content=current_block.thinking, partial=partial)
                            current_block = None
                        outcome_raw = getattr(code_exec_res, "outcome", "")
                        outcome = str(getattr(outcome_raw, "value", outcome_raw) or "")
                        out_txt = str(getattr(code_exec_res, "output", "") or "")
                        res_id = str(getattr(code_exec_res, "id", None) or "")
                        ok = "OK" in outcome.upper()
                        res_entry: dict[str, Any] = {"outcome": outcome, "output": out_txt}
                        if res_id:
                            res_entry["id"] = res_id
                        ts_b64 = _retain_thought_signature(None, getattr(part, "thought_signature", None))
                        if (
                            last_code_exec_idx is not None
                            and 0 <= last_code_exec_idx < len(content_blocks)
                            and isinstance(content_blocks[last_code_exec_idx], ServerToolUse)
                        ):
                            prev_st = content_blocks[last_code_exec_idx]
                            prev_raw = dict(prev_st.raw) if isinstance(prev_st.raw, dict) else {}
                            prev_raw["code_execution_result"] = res_entry
                            if ts_b64 and "thought_signature" not in prev_raw:
                                prev_raw["thought_signature"] = ts_b64
                            updated_st = prev_st.model_copy(
                                update={
                                    "status": "completed" if ok else "failed",
                                    "results": [*list(prev_st.results or ()), res_entry],
                                    "raw": prev_raw,
                                }
                            )
                            content_blocks[last_code_exec_idx] = updated_st
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventServerToolEnd(
                                type="servertool_end",
                                content_index=last_code_exec_idx,
                                server_tool=updated_st,
                                partial=partial,
                            )
                        else:
                            raw_res: dict[str, Any] = {"code_execution_result": res_entry}
                            if ts_b64:
                                raw_res["thought_signature"] = ts_b64
                            st = ServerToolUse(
                                type="serverToolUse",
                                id=res_id or f"cer_{uuid.uuid4().hex[:8]}",
                                name="code_execution",
                                input={},
                                status="completed" if ok else "failed",
                                results=[res_entry],
                                raw=raw_res,
                            )
                            content_blocks.append(st)
                            idx = len(content_blocks) - 1
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventServerToolStart(type="servertool_start", content_index=idx, partial=partial)
                            yield EventServerToolEnd(type="servertool_end", content_index=idx, server_tool=st, partial=partial)
                        last_code_exec_idx = None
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

        if terminal_reason is None:
            if _cancelled():
                from openprogram.models.providers.failures.errors import StreamAborted
                raise StreamAborted("stream cancelled by caller signal")
            from openprogram.models.providers.streams.stream_retry import StreamTruncated
            raise StreamTruncated("Gemini stream ended before a finish reason", provider=model.provider)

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

        if (
            last_code_exec_idx is not None
            and 0 <= last_code_exec_idx < len(content_blocks)
            and isinstance(content_blocks[last_code_exec_idx], ServerToolUse)
        ):
            st_open = content_blocks[last_code_exec_idx]
            if st_open.status == "searching":
                st_done = st_open.model_copy(update={"status": "completed"})
                content_blocks[last_code_exec_idx] = st_done
                partial = partial.model_copy(update={"content": list(content_blocks)})
                yield EventServerToolEnd(
                    type="servertool_end",
                    content_index=last_code_exec_idx,
                    server_tool=st_done,
                    partial=partial,
                )
            last_code_exec_idx = None

        # One ServerToolUse per grounding query. Never a ToolCall: the
        # provider already ran the search, so it cannot flip stop_reason.
        for search in grounding_search_blocks(grounding):
            server_tool = ServerToolUse.model_validate(search)
            content_blocks.append(server_tool)
            partial = partial.model_copy(update={"content": list(content_blocks)})
            idx = len(content_blocks) - 1
            yield EventServerToolStart(type="servertool_start", content_index=idx, partial=partial)
            yield EventServerToolEnd(type="servertool_end", content_index=idx, server_tool=server_tool, partial=partial)

        raw_url_meta = getattr(url_ctx, "url_metadata", None) if url_ctx is not None else None
        if raw_url_meta:
            url_results = [
                {
                    "url": str(getattr(m, "retrieved_url", "") or ""),
                    "status": str(
                        getattr(getattr(m, "url_retrieval_status", None), "value", getattr(m, "url_retrieval_status", ""))
                        or ""
                    ),
                }
                for m in raw_url_meta
            ]
            url_tool = ServerToolUse(
                type="serverToolUse",
                id=f"uc_{uuid.uuid4().hex[:8]}",
                name="url_context",
                input={},
                status="completed",
                results=url_results,
                raw={"url_metadata": url_results},
            )
            content_blocks.append(url_tool)
            partial = partial.model_copy(update={"content": list(content_blocks)})
            idx = len(content_blocks) - 1
            yield EventServerToolStart(type="servertool_start", content_index=idx, partial=partial)
            yield EventServerToolEnd(type="servertool_end", content_index=idx, server_tool=url_tool, partial=partial)

        has_tool_calls = any(isinstance(b, ToolCall) for b in content_blocks)
        stop_reason = (
            "toolUse" if has_tool_calls and terminal_reason == "stop" else terminal_reason
        )
        final_content = (
            content_blocks
            if terminal_reason == "stop"
            else [block for block in content_blocks if not isinstance(block, ToolCall)]
        )

        from ...catalog.models import calculate_cost
        calculate_cost(model, usage_final)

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


def _gemini_api_base_url() -> tuple[str, str]:
    """The Gemini API base URL google-genai picks for an API key on its own
    (GOOGLE_GEMINI_BASE_URL when set, else the public endpoint), and its origin."""
    from openprogram.host.security.url_policy import normalize_origin

    base_url = (
        os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip()
        or "https://generativelanguage.googleapis.com"
    )
    return base_url, normalize_origin(base_url)


DEFAULT_GEMINI_LIVE_MODEL = "gemini-live-1"
DEFAULT_GEMINI_LIVE_API_VERSION = "v1beta"


async def open_gemini_live_session(
    model_id: str = DEFAULT_GEMINI_LIVE_MODEL,
    *,
    api_key: str | None = None,
    config: dict[str, Any] | None = None,
    api_version: str = DEFAULT_GEMINI_LIVE_API_VERSION,
) -> Any:
    """Open an async Gemini Live bidirectional multimodal session context manager."""
    from google import genai

    from openprogram.host.security.url_policy import OwnerURLException
    from openprogram.models.providers.http_transport.http_client import build_google_http_options

    eff_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    base_url, origin = _gemini_api_base_url()
    # The SDK's HTTP calls go through the managed clients; the Live session
    # itself is a websocket to the same base URL, outside them.
    http_options = build_google_http_options(
        origin, owner_exception=OwnerURLException(consumer="provider.google.sdk", origin=origin)
    )
    http_options.base_url = base_url
    http_options.api_version = api_version or DEFAULT_GEMINI_LIVE_API_VERSION
    client = genai.Client(api_key=eff_key, http_options=http_options)
    live_cfg = dict(config or {"response_modalities": ["AUDIO"]})
    return client.aio.live.connect(model=model_id, config=live_cfg)


async def generate_veo_video(
    prompt: str,
    *,
    model_id: str = "veo-3.0-generate-preview",
    api_key: str | None = None,
    config: dict[str, Any] | None = None,
    poll_interval_s: float = 5.0,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
    """Generate video with Google Veo via ``client.aio.models.generate_videos`` and bounded polling."""
    from google import genai

    from openprogram.host.security.url_policy import OwnerURLException
    from openprogram.models.providers.http_transport.http_client import build_google_http_options

    eff_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    base_url, origin = _gemini_api_base_url()
    http_options = build_google_http_options(
        origin, owner_exception=OwnerURLException(consumer="provider.google.sdk", origin=origin)
    )
    http_options.base_url = base_url
    client = genai.Client(api_key=eff_key, http_options=http_options)
    op = await client.aio.models.generate_videos(
        model=model_id,
        prompt=str(prompt),
        config=dict(config) if isinstance(config, dict) else None,
    )
    deadline = time.monotonic() + max(5.0, float(timeout_s))
    step_s = max(0.5, min(30.0, float(poll_interval_s)))
    while not getattr(op, "done", False):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Veo video generation timed out after {timeout_s}s")
        await asyncio.sleep(step_s)
        op = await client.aio.operations.get(op)
    resp = getattr(op, "response", None) or getattr(op, "result", None)
    raw_videos = getattr(resp, "generated_videos", None) or ()
    videos = [
        {
            "uri": getattr(getattr(v, "video", None), "uri", None),
            "mime_type": getattr(getattr(v, "video", None), "mime_type", None),
        }
        for v in raw_videos
    ]
    return {"ok": True, "model": model_id, "videos": videos}
