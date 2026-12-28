"""
Anthropic Messages API provider — mirrors packages/ai/src/providers/anthropic.ts

Full parity including:
- API-key authentication
- Cache control retention (ephemeral / 1h)
- Beta headers: fine-grained-tool-streaming + interleaved-thinking
- sanitize_surrogates on all text content
- Empty content block filtering
- Usage capture from message_start event (not just end)
- All stop reasons: pause_turn, sensitive, refusal
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import TYPE_CHECKING, Any, AsyncGenerator, Callable, Optional
from urllib.parse import urlsplit

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    import anthropic


from ...types import (
    AssistantMessage,
    AssistantMessageEvent,
    CompactionContent,
    Context,
    Citation,
    DocumentContent,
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
    ImageContent,
    Model,
    ServerToolUse,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
    is_reasoning_enabled,
)
from ...streams.cancelable_stream import iter_until_cancelled
from ...streams.json_parse import parse_streaming_json
from ...streams.tool_arguments import ReadArguments, read_tool_arguments
from ...streams.stream_retry import ReportedStreamError, StreamTruncated
from ...request_hygiene.sanitize_unicode import sanitize_surrogates
from ...shared.transform_messages import (
    sanitize_tool_call_id as _sanitize_tool_call_id,
    transform_segment as _transform_segment,
)
from ...shared.document_delivery import (
    DOCUMENT_OMITTED,
    document_allowed_for_model,
    document_delivery_mode,
)
from ...shared.media_budget import IMAGE_OMITTED
from ...shared.message_history import history
from ...shared.request_body import prebuilt
from ...shared.simple_options import (
    apply_on_payload,
    claude_sampling_refused,
    claude_disabled_thinking_type,
    claude_supports_adaptive_thinking,
    claude_supports_threshold_compaction,
)
from ...shared.tool_attachments import AttachmentMessage
from ...shared.validate_modalities import validate_input_modalities
from ...shared.wire_history import WireForm, items_where, model_key, of_messages, wire_items


def _sdk():
    """The ``anthropic`` SDK, imported when a client is first built.

    The provider catalog imports this module in every process to register
    the provider; the SDK takes 0.4 s to import and is used only by a
    request to this provider, so a command or a turn on another provider
    does not pay for it.
    """
    try:
        import anthropic
    except ImportError as exc:  # pragma: no cover - base dependency, normally present
        raise ImportError(
            "The 'anthropic' Python SDK is required to use the Anthropic "
            "provider. Reinstall the complete OpenProgram release."
        ) from exc
    return anthropic

# Anthropic beta features
_BETA_FINE_GRAINED = "fine-grained-tool-streaming-2025-05-14"
_BETA_INTERLEAVED = "interleaved-thinking-2025-05-14"
# 1M context window — opt-in via the model id's ``[1m]`` suffix.
#
# CRITICAL: use ``context-management-2025-06-27``, NOT the older
# ``context-1m-2025-08-07``. They route the SAME 1M window through
# DIFFERENT billing paths:
#   * context-1m-2025-08-07  → the API pay-as-you-go path. On a Claude
#     SUBSCRIPTION this bills against usage credits (real money) and 429s
#     "Usage credits are required for long context requests" once the
#     credit limit is hit.
#   * context-management-2025-06-27 → the path the official Claude Code
#     CLI sends (verified by capturing its requests). On a subscription
#     the 1M window is included — it runs even with usage credits
#     exhausted, no per-token surcharge.
# Sending the wrong one is what billed $1.98 for a single 1M probe.
_BETA_CONTEXT_1M = "context-management-2025-06-27"
# Claude 的高速档（Opus 4.6+）：请求体 speed:"fast" + 本 beta 头。订阅
# 账户没充 usage credits 时 Anthropic 会 429（"Usage credits are
# required for fast mode"）——如实透传给界面，不代表模型不支持。
_BETA_FAST = "fast-mode-2026-02-01"
# Loading a searched tool by ``tool_reference`` (the "anthropic-reference"
# form, settings/tool_search_spec.py). Claude Code sends the first on the
# first-party API and the second on Vertex and Bedrock.
_BETA_TOOL_SEARCH = "advanced-tool-use-2025-11-20"
_BETA_TOOL_SEARCH_3P = "tool-search-tool-2025-10-19"
_BETA_COMPACT = "compact-2026-01-12"
_BETA_CODE_EXECUTION = "code-execution-2025-08-25"
_BETA_MCP_CLIENT = "mcp-client-2025-11-20"
_BETA_FILES_API = "files-api-2025-04-14"
#: The text beside a result made only of tool_reference blocks: a user
#: message may not end in one (Claude Code ``messages.ts``). Sent on every
#: request, so the bytes never change once sent.
TOOL_LOADED_TEXT = "Tool loaded."
_TOOL_SEARCH = "tool_search"


def _wants_1m(model_id: str) -> bool:
    """True when the model id carries the ``[1m]`` opt-in suffix."""
    return "[1m]" in (model_id or "")


def _strip_1m(model_id: str) -> str:
    """The bare model id the Anthropic API expects — without ``[1m]``."""
    return (model_id or "").replace("[1m]", "")
# Strict tool use (grammar-constrained tool inputs). Requires this beta
# header + a recent model (Sonnet 4.5+ / Opus 4.1+ / Haiku 4.5+);
# enables the SAME schema subset as OpenAI strict mode.
_BETA_STRUCTURED_OUTPUTS = "structured-outputs-2025-11-13"


def _anthropic_strict_on(model: "Model", is_oauth: bool) -> bool:
    """Whether to use Anthropic strict tool use for this request.

    Gated three ways: the global ``OPENPROGRAM_STRICT_TOOLS`` toggle +
    model version (Sonnet 4.5+/Opus 4.1+/Haiku 4.5+) — both via the
    unified ``schema.wants_strict_flag`` — and API-key authentication.
    """
    if is_oauth:
        return False
    from openprogram.models.providers.schema import wants_strict_flag
    return wants_strict_flag(getattr(model, "api", None), getattr(model, "id", None))


def _observe_api_key_limits(model: Any, ant_stream: Any, *, is_oauth: bool,
                            base_url: Optional[str], account: Optional[str], api_key: str) -> None:
    """Keep the ``anthropic-ratelimit-*`` headroom of an official API-key reply.

    Only the official API with an API key: a sign-in token's limits and an
    Anthropic-compatible host's headers are not read.
    """
    if is_oauth or model.provider != "anthropic":
        return
    host = (base_url or "https://api.anthropic.com").rstrip("/")
    if host not in ("https://api.anthropic.com", "https://api.anthropic.com/v1"):
        return
    response = getattr(ant_stream, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return
    from openprogram.models.providers.usage_port import observe_headers
    observe_headers(model.provider, api_key, headers, account=account)


def _is_oauth_token(api_key: str) -> bool:
    """Check if the API key is an OAuth token (sk-ant-oat prefix)."""
    return "sk-ant-oat" in api_key


def _sanitize_surrogates(text: str) -> str:
    """
    Remove lone surrogate characters that would cause JSON encoding failures.
    Mirrors sanitizeSurrogates() in TypeScript.
    """
    # Replace lone surrogates (U+D800–U+DFFF) with U+FFFD
    return text if text.isascii() else re.sub(r"[\ud800-\udfff]", "\ufffd", text)



# Stop reason mapping from Anthropic to pi_ai (matches TS exactly)
_STOP_REASON_MAP = {
    "end_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "toolUse",
    # Seen here only when the turn was not continued (:class:`_ReplyStream`):
    # the answer is unfinished.
    "pause_turn": "length",
    "sensitive": "error",
    "refusal": "error",
    "stop_sequence": "stop",
}


# The status the API documents for each error type. An ``error`` event inside
# an open stream carries the type alone; the response's status is 200.
_ERROR_TYPE_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}


def _reported_error(exc: Exception, provider: str) -> Exception:
    """``exc``, or for an ``error`` event of an open stream the failure with its real status."""
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int) or status >= 400:
        return exc
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    known = _ERROR_TYPE_STATUS.get(str(error.get("type") or "")) if isinstance(error, dict) else None
    return exc if known is None else ReportedStreamError(str(exc), known, provider=provider)


def _normalize_tool_call_id(id_: str, model: Model, source: AssistantMessage) -> str:
    """Normalize tool call IDs for Anthropic (max 64 chars, alphanum + _ -)."""
    return _sanitize_tool_call_id(id_, max_len=64, strip_item_id=True)


def _supports_adaptive_thinking(model_id: str) -> bool:
    """Check if model supports adaptive thinking (Opus 4.6+, Sonnet 4.6+, Claude 5.x+)."""
    return claude_supports_adaptive_thinking(model_id)


def _supports_server_compaction(model_id: str) -> bool:
    """Check if model accepts the threshold compaction edit (compact-2026-01-12)."""
    return claude_supports_threshold_compaction(model_id)


def _get_cache_control(base_url: str | None, cache_retention: str | None = None) -> dict | None:
    """
    Build cache_control dict for Anthropic API.
    Uses ephemeral; 1h TTL only for an endpoint in cache.json's
    ``long_ttl_endpoints`` (api.anthropic.com) and long retention.
    TTL value + eligible endpoints come from the provider's cache.json spec
    (see providers/settings/cache_spec.py) rather than being hardcoded here.
    """
    from openprogram.models.providers.settings.cache_spec import get_cache_spec, ttl_for_retention

    retention = cache_retention or "short"
    if retention == "none":
        return None
    spec = get_cache_spec("anthropic")
    ttl = ttl_for_retention("anthropic", retention)
    # Long TTL only applies on endpoints the spec marks eligible.
    if ttl is not None:
        endpoints = spec.get("long_ttl_endpoints") or []
        if not (base_url and any(e in base_url for e in endpoints)):
            ttl = None
    result: dict[str, Any] = {"type": "ephemeral"}
    if ttl:
        result["ttl"] = ttl
    return result


def _attach_anthropic_files(messages: list[dict[str, Any]], files: Any) -> bool:
    """Append Anthropic Files API blocks to the final user turn; returns True if any added."""
    if not isinstance(files, (list, tuple)) or not files:
        return False
    blocks: list[dict[str, Any]] = []
    for item in files:
        if isinstance(item, str) and item.strip():
            blocks.append({"type": "document", "source": {"type": "file", "file_id": item.strip()}})
        elif isinstance(item, dict):
            fid = str(item.get("file_id") or item.get("id") or "").strip()
            if not fid:
                continue
            mtype = str(item.get("media_type") or item.get("mime_type") or "").lower()
            btype = "image" if mtype.startswith("image/") else "document"
            blk: dict[str, Any] = {"type": btype, "source": {"type": "file", "file_id": fid}}
            if item.get("title"):
                blk["title"] = str(item["title"])
            if item.get("cache_control") and isinstance(item["cache_control"], dict):
                blk["cache_control"] = item["cache_control"]
            blocks.append(blk)
    if not blocks:
        return False
    if messages and messages[-1].get("role") == "user":
        content = messages[-1].setdefault("content", [])
        if isinstance(content, list):
            content.extend(blocks)
            return True
    messages.append({"role": "user", "content": blocks})
    return True


def _build_client(
    model: Model,
    api_key: str,
    interleaved_thinking: bool = True,
    options_headers: dict[str, str] | None = None,
    is_oauth_override: bool | None = None,
    base_url_override: str | None = None,
    fast: bool = False,
    tool_search: bool = False,
    compact: bool = False,
    code_execution: bool = False,
    mcp_client: bool = False,
    files_api: bool = False,
    structured_output: bool = False,
) -> tuple["anthropic.AsyncAnthropic", bool]:
    """
    Build the Anthropic async client with appropriate headers.
    Mirrors createClient() in TypeScript.

    ``is_oauth_override`` / ``base_url_override``: when the caller already
    resolved a :class:`~openprogram.auth.resolver.ResolvedConnection`, it
    knows definitively whether this is oauth/device_code/import and
    what base_url the credential carries — pass those through instead of
    re-deriving them here (sniffing the ``sk-ant-oat`` prefix is a fallback
    for callers that haven't gone through the resolver).

    Returns (client, is_oauth_token).
    """
    _anthropic = _sdk()
    from openprogram.models.auth.provider_policy import require_api_key
    require_api_key(api_key, is_subscription=bool(is_oauth_override))
    is_oauth = False
    base_url = base_url_override \
        or getattr(model, "base_url", None) or getattr(model, "baseUrl", None)
    model_headers = model.headers or {}

    # Adaptive thinking models don't use the interleaved-thinking beta (it's deprecated for them)
    needs_interleaved_beta = interleaved_thinking and not _supports_adaptive_thinking(model.id)

    beta_features = [_BETA_FINE_GRAINED]
    if needs_interleaved_beta:
        beta_features.append(_BETA_INTERLEAVED)
    # Strict tool use / native JSON structured outputs share this beta header.
    from openprogram.models.providers.schema import anthropic_supports_strict

    if _anthropic_strict_on(model, is_oauth) or (
        structured_output and not is_oauth and anthropic_supports_strict(getattr(model, "id", None))
    ):
        beta_features.append(_BETA_STRUCTURED_OUTPUTS)
    # 1M context — opt-in via the model id's [1m] suffix. The bare id is
    # sent in the request body (see _build_params); here we just flip the
    # beta header on.
    if _wants_1m(model.id):
        beta_features.append(_BETA_CONTEXT_1M)
    if fast:
        beta_features.append(_BETA_FAST)
    if tool_search:
        beta_features.append(_tool_search_beta(base_url))
    if compact:
        beta_features.append(_BETA_COMPACT)
    if code_execution:
        beta_features.append(_BETA_CODE_EXECUTION)
        if not tool_search:
            beta_features.append(_tool_search_beta(base_url))
    if mcp_client:
        beta_features.append(_BETA_MCP_CLIENT)
    if files_api:
        beta_features.append(_BETA_FILES_API)

    # The SDK's own retries are off: the credential layer
    # (``models/providers/streaming/credential_failover.py``) and the stream's re-send handle every
    # failure once, so a 429 is not retried on the same key behind their back.
    sdk_max_retries = 0

    # Regular API key auth
    default_headers = {
        "accept": "application/json",
        "anthropic-beta": ",".join(beta_features),
        **model_headers,
        **(options_headers or {}),
    }
    from openprogram.models.auth.provider_policy import require_api_headers
    require_api_headers(default_headers)
    client = _anthropic.AsyncAnthropic(
        api_key=api_key,
        base_url=base_url,
        default_headers=default_headers,
        max_retries=sdk_max_retries,
        http_client=_shared_http_client(base_url),
    )

    return client, is_oauth


def _tool_search_beta(base_url: str | None) -> str:
    """The tool-search beta for this endpoint: Vertex takes the third-party
    name, the first-party API the other (``CC/utils/betas.ts``)."""
    host = (base_url or "").lower()
    if "aiplatform.googleapis.com" in host or "vertex" in host:
        return _BETA_TOOL_SEARCH_3P
    return _BETA_TOOL_SEARCH


def _compacted(message: Any) -> bool:
    return isinstance(message, AssistantMessage) and any(
        isinstance(block, CompactionContent) for block in message.content or ())


def _uses_references(model: Model, context: Context) -> bool:
    """Whether this request loads searched tools by ``tool_reference``: the
    model takes the "anthropic-reference" form and the request offers the
    loader."""
    from openprogram.models.providers.settings.tool_search_spec import model_tool_search_form

    return model_tool_search_form(model) == "anthropic-reference" and any(
        getattr(t, "name", None) == _TOOL_SEARCH for t in (context.tools or ()))


def _reference_records(msg: Any) -> list[dict[str, Any]]:
    """The load records a tool result sends as ``tool_reference`` blocks: a
    ``tool_search`` result that loaded something. Any other result (no
    match, an error, a stopped call, a guide's old record) is sent as text."""
    if not isinstance(msg, ToolResultMessage) or msg.tool_name != _TOOL_SEARCH or msg.is_error:
        return []
    from openprogram.models.providers.shared.tool_loads import load_records

    return load_records(msg.details)


def _loads_noted(messages: list[Any]) -> list[tuple[str, dict[str, Any] | None]]:
    """The tools ``messages`` load, in order: ``(name, definition)`` for one a
    ``tool_search`` result references, ``(name, None)`` for one a compaction
    summary carries."""
    from openprogram.models.providers.shared.tool_loads import carried_records

    noted: list[tuple[str, dict[str, Any] | None]] = []
    for msg in messages:
        if getattr(msg, "role", None) in ("user", "assistant"):
            noted.extend((entry["name"], None) for entry in carried_records(msg))
        noted.extend((entry["name"], entry["definition"]) for entry in _reference_records(msg))
    return noted


def _deferred_tools(context: Context, loads: list[list[tuple[str, dict[str, Any] | None]]]) -> Context:
    """``context`` with the tools its searches loaded sent as deferred items.
    ``loads`` is what :func:`_loads_noted` says of the conversation's parts.

    Each tool a ``tool_search`` result references is appended after the
    others with ``defer_loading``, in the order the history first loaded
    it, with the definition its load record kept: the array only grows at
    its end, and an entry never changes once sent. A tool a compaction
    summary carries stays an ordinary item (the first request after a
    summary is where the array may take a new shape).
    """
    from openprogram.models.providers.types import Tool as _Tool

    referenced: dict[str, dict[str, Any]] = {}
    carried: set[str] = set()
    for name, definition in (load for part in loads for load in part):
        if definition is None:
            carried.add(name)
        else:
            referenced.setdefault(name, definition)
    deferred = {name: definition for name, definition in referenced.items() if name not in carried}
    if not deferred:
        return context
    tools = [t for t in (context.tools or []) if t.name not in deferred]
    tools += [_Tool(name=name, description=definition.get("description") or "",
                    parameters=dict(definition.get("parameters") or {}), defer_loading=True)
              for name, definition in deferred.items()]
    return context.model_copy(update={"tools": tools})


def _shared_http_client(base_url: str | None = None):
    """The shared httpx client the Anthropic SDK sends through.

    ``AsyncAnthropic`` would otherwise make one of its own, whose connections
    belong to the event loop of one turn and are lost with it. This one's
    belong to the process (``http_transport/connections.py``).
    Policy and construction failures propagate so the SDK cannot fall back to
    its unmanaged default transport.
    """
    from openprogram.models.providers.http_transport.http_client import get_shared_async_client
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    configured_origin = normalize_origin(base_url or "https://api.anthropic.com")
    return get_shared_async_client(
        "anthropic",
        consumer="provider.anthropic.sdk",
        configured_origin=configured_origin,
        owner_exception=OwnerURLException(
            consumer="provider.anthropic.sdk", origin=configured_origin
        ),
    )


def _convert_tool_result_block(
    tr_msg: ToolResultMessage,
    is_oauth: bool = False,
    references: bool = False,
    *,
    accepts_image: bool = True,
) -> dict[str, Any]:
    """Convert a single ToolResultMessage to an Anthropic tool_result block.

    With ``references`` a search that loaded tools is sent as
    ``tool_reference`` blocks only, never with text in the same result; its
    text stays on the node for the page and for a model without the form.
    """
    records = _reference_records(tr_msg) if references else []
    if records:
        return {
            "type": "tool_result",
            "tool_use_id": tr_msg.tool_call_id,
            "content": [{"type": "tool_reference", "tool_name": entry["name"]} for entry in records],
            "is_error": False,
        }
    cblocks: list[dict[str, Any]] = []
    for block in tr_msg.content:
        if isinstance(block, TextContent):
            text = sanitize_surrogates(block.text)
            cblocks.append({"type": "text", "text": text})
        elif isinstance(block, ImageContent):
            if accepts_image:
                cblocks.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": block.mime_type,
                        "data": block.data,
                    },
                })
            else:
                cblocks.append({"type": "text", "text": IMAGE_OMITTED})
    return {
        "type": "tool_result",
        "tool_use_id": tr_msg.tool_call_id,
        "content": cblocks,
        "is_error": tr_msg.is_error,
    }


# Provider-side web search (docs/reference/design/providers/requests/web-search.html).
_WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search"}


def _block_dict(value: Any) -> dict[str, Any]:
    """An SDK content block (or dict) as a plain dict, nulls dropped."""
    if isinstance(value, dict):
        data = value
    else:
        dump = getattr(value, "model_dump", None)
        data = dump(mode="json") if callable(dump) else dict(getattr(value, "__dict__", {}))
    return {k: v for k, v in data.items() if v is not None}


def _web_search_results(content: Any) -> tuple[list[dict[str, Any]], str]:
    """``([{"url", "title"}], status)`` from a web_search_tool_result's content."""
    if isinstance(content, list):
        results = []
        for item in content:
            item = _block_dict(item)
            if item.get("url"):
                results.append({"url": item["url"], "title": item.get("title") or item["url"]})
        return results, "completed"
    # {"type": "web_search_tool_result_error", "error_code": ...}
    return [], "failed"


def _server_tool_use_blocks(block: ServerToolUse) -> list[dict[str, Any]]:
    """Replay a provider-executed search as server_tool_use + its result.

    The result's search hits carry ``encrypted_content`` the API requires
    back verbatim, so only a block that kept the provider's own result
    (``raw``) can be replayed; without it the pair is dropped.
    """
    raw = block.raw if isinstance(block.raw, dict) else None
    if not block.id or raw is None or raw.get("type") != "web_search_tool_result":
        return []
    return [
        {
            "type": "server_tool_use",
            "id": block.id,
            "name": block.name or "web_search",
            "input": block.input or {},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": block.id,
            "content": raw.get("content", []),
        },
    ]


def _build_messages(
    context: Context,
    is_oauth: bool = False,
    cache_control: dict | None = None,
    references: bool = False,
    compact: bool = False,
    accepts_image: bool = True,
    accepts_document: bool = True,
    model: Model | None = None,
) -> list[dict[str, Any]]:
    """
    Convert Context messages to Anthropic API format.
    Batches consecutive toolResult messages into a single user message.
    ``references`` sends a search's loads as ``tool_reference`` blocks.
    """
    result: list[dict[str, Any]] = []
    all_msgs = context.messages
    i = 0

    while i < len(all_msgs):
        msg = all_msgs[i]

        if isinstance(msg, UserMessage):
            if isinstance(msg.content, str):
                text = _sanitize_surrogates(msg.content)
                if text.strip():
                    block: dict[str, Any] = {"type": "text", "text": text}
                    result.append({"role": "user", "content": [block]})
            else:
                content_blocks: list[dict[str, Any]] = []
                for block in msg.content:
                    if isinstance(block, TextContent):
                        text = sanitize_surrogates(block.text)
                        if text.strip():
                            tblock: dict[str, Any] = {"type": "text", "text": text}
                            if getattr(block, "cache_control", None):
                                tblock["cache_control"] = block.cache_control
                            content_blocks.append(tblock)
                    elif isinstance(block, ImageContent):
                        iblock: dict[str, Any] = {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": block.mime_type,
                                "data": block.data,
                            },
                        }
                        if getattr(block, "cache_control", None):
                            iblock["cache_control"] = block.cache_control
                        content_blocks.append(iblock)
                    elif isinstance(block, DocumentContent):
                        doc_ok = accepts_document and (
                            document_allowed_for_model(block, model)
                            if model is not None
                            else bool(block.data and block.mime_type == "application/pdf")
                        )
                        if doc_ok:
                            dblock: dict[str, Any] = {
                                "type": "document",
                                "source": {
                                    "type": "base64",
                                    "media_type": block.mime_type,
                                    "data": block.data,
                                },
                            }
                            doc_title = getattr(block, "title", None) or getattr(block, "filename", None)
                            if doc_title:
                                dblock["title"] = sanitize_surrogates(str(doc_title))
                            if getattr(block, "cache_control", None):
                                dblock["cache_control"] = block.cache_control
                            content_blocks.append(dblock)
                        else:
                            content_blocks.append({"type": "text", "text": DOCUMENT_OMITTED})
                if content_blocks:
                    result.append({"role": "user", "content": content_blocks})

        elif isinstance(msg, AssistantMessage):
            content_blocks = []
            for block in msg.content:
                if isinstance(block, TextContent):
                    text = sanitize_surrogates(block.text)
                    if text:
                        content_blocks.append({"type": "text", "text": text})
                elif isinstance(block, ThinkingContent):
                    sig = str(getattr(block, "thinking_signature", None) or "").strip()
                    if getattr(block, "redacted", False):
                        # Redacted block: send back only when opaque data is present
                        if sig:
                            content_blocks.append({
                                "type": "redacted_thinking",
                                "data": sig,
                            })
                    elif not block.thinking.strip():
                        pass  # Skip empty thinking blocks
                    elif sig:
                        content_blocks.append({
                            "type": "thinking",
                            "thinking": block.thinking,
                            "signature": sig,
                        })
                    else:
                        # Un-signed interrupted/failover thought: degrade cleanly so Anthropic accepts it.
                        content_blocks.append({
                            "type": "text",
                            "text": f"<thought>\n{sanitize_surrogates(block.thinking)}\n</thought>",
                        })
                elif isinstance(block, CompactionContent):
                    if compact:
                        content_blocks.append({
                            "type": "compaction",
                            "content": sanitize_surrogates(block.content),
                        })
                    else:
                        text = sanitize_surrogates(block.content)
                        if text.strip():
                            content_blocks.append({"type": "text", "text": text})
                elif isinstance(block, ToolCall):
                    tc_name = block.name
                    content_blocks.append({
                        "type": "tool_use",
                        "id": block.id,
                        "name": tc_name,
                        "input": block.arguments,
                    })
                elif isinstance(block, ServerToolUse):
                    # Same-API blocks only (transform_messages drops the rest);
                    # never paired with a tool_result from the user side.
                    content_blocks.extend(_server_tool_use_blocks(block))
            if content_blocks:
                result.append({"role": "assistant", "content": content_blocks})

        elif isinstance(msg, ToolResultMessage):
            # Batch consecutive toolResult messages into a single user message
            tool_results: list[dict[str, Any]] = [
                _convert_tool_result_block(msg, is_oauth, references, accepts_image=accepts_image)
            ]

            j = i + 1
            while j < len(all_msgs) and isinstance(all_msgs[j], ToolResultMessage):
                tool_results.append(
                    _convert_tool_result_block(all_msgs[j], is_oauth, references, accepts_image=accepts_image)
                )
                j += 1
            # A result sent as references alone drops its text; what the
            # search said beyond its loads goes beside it (``tool_loads.NOTE``).
            if references:
                from openprogram.models.providers.shared.tool_loads import search_note
                for sent in all_msgs[i:j]:
                    note = search_note(sent.details) if _reference_records(sent) else ""
                    if note:
                        tool_results.append({"type": "text", "text": sanitize_surrogates(note)})
            # The instructions those calls brought along go after the
            # results, in the same user message (``tool_attachments``).
            while j < len(all_msgs) and isinstance(all_msgs[j], AttachmentMessage):
                for block in all_msgs[j].content:
                    if isinstance(block, TextContent) and block.text.strip():
                        tblock = {"type": "text", "text": sanitize_surrogates(block.text)}
                        if getattr(block, "cache_control", None):
                            tblock["cache_control"] = block.cache_control
                        tool_results.append(tblock)
                j += 1
            if (any(_has_reference(block) for block in tool_results)
                    and not any(block.get("type") == "text" for block in tool_results)):
                # A message may not end in a result of references alone.
                tool_results.append({"type": "text", "text": TOOL_LOADED_TEXT})

            result.append({"role": "user", "content": tool_results})
            i = j
            continue

        i += 1

    result = _merge_adjacent_user_messages(result)
    _mark_final_message(result, cache_control)
    return result


def _request_messages(
    model: Model,
    context: Context,
    *,
    is_oauth: bool,
    cache_control: dict | None,
    references: bool,
    compact: bool,
) -> tuple[list[dict[str, Any]], Context]:
    """The request's messages, and ``context`` with the tools as they are sent.

    The messages before the open step are the ones earlier requests were
    given (``shared.wire_history``). The breakpoints go on afterwards: they
    move with every step.
    """
    from openprogram.models.providers.settings.cache_policy import apply_cache_policy

    doc_mode = document_delivery_mode()
    accepts_document = (
        doc_mode != "path_only"
        and "document" in (getattr(model, "input", None) or ["text"])
    )
    form = WireForm(
        key=("anthropic", model_key(model), is_oauth, references, compact, doc_mode),
        transform=lambda messages: _transform_segment(messages, model, _normalize_tool_call_id),
        convert=lambda messages, _before: _build_messages(
            of_messages(messages), is_oauth=is_oauth, references=references, compact=compact,
            accepts_image="image" in (getattr(model, "input", None) or ["text"]),
            accepts_document=accepts_document, model=model),
        opens=lambda message: message["role"] == "assistant",
        note=_loads_noted if references else None,
    )
    # Same lifetime as the system and final breakpoints: a 1h marker after a
    # 5m one is rejected, and only some endpoints take 1h.
    ttl_seconds = 3600 if (cache_control or {}).get("ttl") == "1h" else None

    def marked(messages: list[Any]) -> list[Any]:
        return apply_cache_policy(of_messages(messages), "anthropic", ttl_seconds=ttl_seconds).messages

    messages = wire_items(context.messages, form, mark=marked if cache_control is not None else None)
    context = Context(system_prompt=context.system_prompt, messages=[], tools=context.tools)
    if references:
        context = _deferred_tools(context, messages.notes)
    if cache_control is not None:
        # Auto cache-breakpoint policy (opencode port): mark the last tool and
        # the latest user message, preserving any caller-placed markers, within
        # the 4-breakpoint budget. cache_control still covers the system block
        # and the request's last block.
        context = apply_cache_policy(context, "anthropic", ttl_seconds=ttl_seconds)
    _mark_final_message(messages, cache_control)
    return messages, context


def _merge_adjacent_user_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One user message for two that follow each other with no reply between.

    A reply stopped before it said anything is not sent (``context.session_dag.render``),
    so the person's next message follows the one it answered; the API wants
    the roles to alternate. The blocks keep their order; a message holding
    tool results is left as it is.
    """
    merged: list[dict[str, Any]] = []
    for message in messages:
        previous = merged[-1] if merged else None
        if (previous is not None and previous.get("role") == "user" and message.get("role") == "user"
                and not _has_tool_result(previous) and not _has_tool_result(message)):
            merged[-1] = {**previous, "content": [*previous["content"], *message["content"]]}
            continue
        merged.append(message)
    return merged


def _has_reference(block: Any) -> bool:
    return (isinstance(block, dict) and block.get("type") == "tool_result"
            and any(isinstance(item, dict) and item.get("type") == "tool_reference"
                    for item in block.get("content") or []))


def _has_tool_result(message: dict[str, Any]) -> bool:
    return any(isinstance(b, dict) and b.get("type") == "tool_result" for b in message.get("content") or [])


# Anthropic rejects a request with more than four cache breakpoints.
_MAX_BREAKPOINTS = 4


def _mark_final_message(messages: list[dict[str, Any]], cache_control: dict | None) -> None:
    """Put the provider-default breakpoint on the last block of the request.

    The final message is a user turn: the person's message on the first
    round of a turn, a batch of tool results on every later round. Marking it
    every time caches the whole history, so the next round reads everything up
    to here and pays only for what it adds. A message the caller already
    marked keeps its own breakpoint."""
    if not cache_control or not messages or messages[-1].get("role") != "user":
        return
    content = messages[-1]["content"]
    if not content or any(isinstance(b, dict) and "cache_control" in b for b in content):
        return
    last = content[-1]
    if isinstance(last, dict) and last.get("type") in ("text", "image", "tool_result", "document"):
        content[-1] = {**last, "cache_control": cache_control}


def _has_breakpoint(message: dict[str, Any]) -> bool:
    return any(isinstance(b, dict) and "cache_control" in b for b in message.get("content") or [])


def _cap_breakpoints(system: list[dict[str, Any]] | None, tools: list[dict[str, Any]] | None,
                     messages: list[dict[str, Any]]) -> None:
    """Make the breakpoints a request Anthropic accepts, whoever placed them.

    The request's own order is the cache prefix order (tools, system,
    messages). At most four breakpoints: the earliest message breakpoints are
    dropped first, then system, then tools, so the final message breakpoint
    (which covers the most) stays. A 1h breakpoint may not follow a 5m one."""
    marked_tools = [b for b in (tools or []) if "cache_control" in b]
    marked_system = [b for b in (system or []) if "cache_control" in b]
    in_messages: list[dict[str, Any]] = []
    for at, _ in items_where(messages, _has_breakpoint):
        # The item may be kept for the next request: the copy is changed.
        content = [dict(b) if isinstance(b, dict) and "cache_control" in b else b
                   for b in messages[at]["content"]]
        messages[at] = {**messages[at], "content": content}
        in_messages.extend(b for b in content if isinstance(b, dict) and "cache_control" in b)
    excess = len(marked_tools) + len(marked_system) + len(in_messages) - _MAX_BREAKPOINTS
    if excess > 0:
        for block in in_messages[:-1]:
            if excess <= 0:
                break
            del block["cache_control"]
            excess -= 1
    if excess > 0:
        for block in marked_system:
            if excess <= 0:
                break
            del block["cache_control"]
            excess -= 1
    if excess > 0:
        for block in marked_tools:
            if excess <= 0:
                break
            del block["cache_control"]
            excess -= 1
    if excess > 0 and in_messages:
        del in_messages[-1]["cache_control"]
    short_seen = False
    for block in marked_tools + marked_system + in_messages:
        control = block.get("cache_control")
        if not control:
            continue
        if control.get("ttl") != "1h":
            short_seen = True
        elif short_seen:
            # A new dict: the caller's own cache_control stays untouched.
            block["cache_control"] = {k: v for k, v in control.items() if k != "ttl"}


def _build_tools(
    context: Context,
    is_oauth: bool = False,
    model: "Model | None" = None,
    strict: bool = False,
) -> list[dict[str, Any]] | None:
    """Convert Context tools to Anthropic API format.

    Schema goes through the unified ``_schema`` dialect layer: when
    ``strict`` is on (recent model + beta header set by the caller) it
    resolves to the ``openai_strict`` shape Anthropic strict tool use
    requires (additionalProperties:false + all-required), and each tool
    gets ``strict: true`` unless it contains dynamic mapping keys. Mappings
    retain their canonical schema without the strict flag.
    """
    if not context.tools:
        return None
    from openprogram.models.providers.schema import normalize, normalize_for, wants_strict_flag
    api = getattr(model, "api", None)
    mid = getattr(model, "id", None)
    tools = []
    for tool in context.tools:
        name = tool.name
        entry: dict[str, Any] = {
            "name": name,
            "description": tool.description,
            "input_schema": (
                normalize_for(api, tool.parameters, mid)
                if strict
                else normalize(tool.parameters, "passthrough")
            ),
        }
        if strict and wants_strict_flag(api, mid, tool.parameters):
            entry["strict"] = True
        if getattr(tool, "defer_loading", False):
            entry["defer_loading"] = True
        allowed_callers = getattr(tool, "allowed_callers", None)
        if isinstance(allowed_callers, (list, tuple)):
            clean_callers = [str(c) for c in allowed_callers if isinstance(c, str) and c]
            if clean_callers:
                entry["allowed_callers"] = clean_callers
        # Pass through a tool-level cache breakpoint (set by cache_policy or the
        # caller). Anthropic accepts cache_control on a tool definition.
        if getattr(tool, "cache_control", None):
            entry["cache_control"] = tool.cache_control
        tools.append(entry)
    return tools


def _build_system(
    context: Context,
    is_oauth: bool,
    cache_control: dict | None,
) -> list[dict[str, Any]] | None:
    """Build system prompt blocks for the Messages API."""
    blocks: list[dict[str, Any]] = []

    if context.system_prompt:
        sp_block: dict[str, Any] = {
            "type": "text",
            "text": _sanitize_surrogates(context.system_prompt),
        }
        if cache_control:
            sp_block["cache_control"] = cache_control
        blocks.append(sp_block)

    return blocks if blocks else None


#: How often one reply may resume a paused turn. The API pauses after ten
#: calls of its own tools, so this allows about sixty of them.
MAX_PAUSE_CONTINUATIONS = 5


class _ReplyStream:
    """One reply, as the events of every response it takes.

    When the API's own tools (web search, code execution) run for long it ends
    the response with ``pause_turn`` and goes on once the conversation is sent
    again with that response's content, unchanged, as its last message. A
    ``server_tool_use`` whose result is still to come is in there, which the
    stored reply cannot replay, so the turn is resumed here. ``resume`` is
    called before each further request; ``False`` ends the reply as it is.
    """

    def __init__(self, client: Any, params: dict[str, Any], resume: Callable[[dict[str, Any]], bool]) -> None:
        self._client = client
        self._params = params
        self._resume = resume
        self._manager: Any = None
        self._stream: Any = None
        self._earlier: list[Any] = []

    @property
    def response(self) -> Any:
        return getattr(self._stream, "response", None)

    async def __aenter__(self) -> "_ReplyStream":
        await self._open()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        manager, self._manager = self._manager, None
        if manager is not None:
            await manager.__aexit__(*exc)

    async def _open(self) -> None:
        manager = self._client.messages.stream(**prebuilt(self._params))
        self._stream = await manager.__aenter__()
        self._manager = manager

    async def __aiter__(self) -> AsyncGenerator[Any, None]:
        while True:
            paused = False
            async for event in self._stream:
                if getattr(event, "type", "") == "message_delta":
                    paused = getattr(getattr(event, "delta", None), "stop_reason", None) == "pause_turn"
                yield event
            if not paused or len(self._earlier) >= MAX_PAUSE_CONTINUATIONS:
                return
            message = await self._stream.get_final_message()
            content = [
                {key: value for key, value in _block_dict(block).items()
                 # The SDK's own additions to a block it accumulated.
                 if key != "parsed_output" and not key.startswith("_")}
                for block in message.content
            ]
            params = {**self._params, "messages": [
                *self._params["messages"], {"role": "assistant", "content": content}]}
            container = _block_dict(getattr(message, "container", None) or {}).get("id")
            if container:
                params["extra_body"] = {**(params.get("extra_body") or {}), "container": container}
            if not content or not self._resume(params):
                return
            self._earlier.append(message.usage)
            self._params = params
            await self.__aexit__(None, None, None)
            await self._open()

    async def get_final_message(self) -> Any:
        return await self._stream.get_final_message()

    def with_earlier(self, usage: Usage) -> Usage:
        """``usage`` of the last response with that of the ones before it."""
        for spent in self._earlier:
            for name, field in (("input", "input_tokens"), ("output", "output_tokens"),
                                ("cache_read", "cache_read_input_tokens"),
                                ("cache_write", "cache_creation_input_tokens")):
                more = getattr(spent, field, 0) or 0
                setattr(usage, name, getattr(usage, name) + more)
                usage.total_tokens += more
        return usage


async def stream_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """
    Stream a response from the Anthropic Messages API.
    Yields AssistantMessageEvents and stores the final AssistantMessage.
    Supports cache control and model capability headers.
    """
    opts = options or SimpleStreamOptions()

    validate_input_modalities(model, context)

    from openprogram.models.auth.provider_policy import require_supported_provider
    require_supported_provider(model.provider)
    # The credential this request goes out with, chosen by the credential
    # layer every adapter is wrapped in (``models/providers/streaming/credential_failover.py``); its
    # own base URL and headers win over the catalogue's.
    _conn = getattr(opts, "credential", None)
    api_key = opts.api_key or ""
    if not api_key:
        # No credential anywhere — fail precisely instead of sending an
        # empty x-api-key header (a misleading upstream 401).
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

    is_oauth = (_conn.kind in ("oauth", "device_code", "import")) if _conn else _is_oauth_token(api_key)
    base_url = (_conn.base_url if _conn and _conn.base_url else None) \
        or getattr(model, "base_url", None) or getattr(model, "baseUrl", None)
    from openprogram.models.providers.settings.cache_spec import with_lifetime_setting
    retention = with_lifetime_setting(getattr(opts, "cache_retention", None))
    cache_control = _get_cache_control(base_url, retention)

    _merged_headers = {**(getattr(opts, "headers", None) or {}), **(_conn.headers if _conn else {})}
    from ...shared.opencode_headers import opencode_headers
    _merged_headers.update(opencode_headers(model.provider, base_url, opts.session_id))
    # 高速档：composer 的 fast 开关随消息带 service_tier；模型声明了
    # fast 才透传（Claude 线上形态 = speed:"fast" + fast-mode beta 头）。
    _fast = getattr(opts, "service_tier", None) in ("priority", "fast") and bool(getattr(model, "fast", False))
    _references = _uses_references(model, context)
    _first_party = (not base_url) or ((urlsplit(str(base_url)).hostname or "").lower() == "api.anthropic.com")
    _ptc_on = (not is_oauth) and _first_party and (
        bool(opts.get("programmatic_tool_calling"))
        or any(bool(getattr(t, "allowed_callers", None)) for t in (context.tools or ()))
    )
    _mcp_servers_raw = opts.get("mcp_servers")
    _mcp_servers: list[dict[str, Any]] = []
    if not is_oauth and _first_party and isinstance(_mcp_servers_raw, (list, tuple)) and _mcp_servers_raw:
        from openprogram.host.security.url_policy import URLTrustClass, evaluate_url

        for entry in _mcp_servers_raw:
            if not isinstance(entry, dict) or entry.get("type") != "url" or not str(entry.get("name") or "").strip():
                raise ValueError("Anthropic mcp_servers entries must be dicts with type='url' and non-empty name")
            srv_url = str(entry.get("url") or "").strip()
            await asyncio.to_thread(
                evaluate_url,
                "provider.anthropic.mcp",
                "POST",
                srv_url,
                trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
                allowed_schemes=frozenset({"https"}),
                allowed_methods=frozenset({"POST"}),
            )
            _mcp_servers.append(dict(entry))
    _files_raw = opts.get("file_ids") if opts.get("file_ids") is not None else opts.get("files")
    _files_api_on = (not is_oauth) and _first_party and bool(isinstance(_files_raw, (list, tuple)) and _files_raw)
    _has_compaction = bool(history(context.messages).where(_compacted)[0])
    _compact_on = (
        (not is_oauth)
        and _first_party
        and _supports_server_compaction(model.id)
        and (
            _has_compaction
            or bool(opts.get("server_compaction"))
            or bool(opts.get("compact_trigger"))
            or os.environ.get("OPENPROGRAM_ANTHROPIC_SERVER_COMPACT", "").strip().lower() in {"1", "true", "yes", "on"}
        )
    )
    client, is_oauth = _build_client(
        model, api_key,
        interleaved_thinking=True,
        fast=_fast,
        tool_search=_references,
        compact=_compact_on,
        code_execution=_ptc_on,
        mcp_client=bool(_mcp_servers),
        files_api=_files_api_on,
        structured_output=opts.response_format is not None,
        options_headers=_merged_headers or None,
        is_oauth_override=is_oauth,
        base_url_override=base_url,
    )

    messages, transformed_context = _request_messages(
        model, context, is_oauth=is_oauth, cache_control=cache_control,
        references=_references, compact=_compact_on)
    if _files_api_on:
        _attach_anthropic_files(messages, _files_raw)
    tools = _build_tools(
        transformed_context, is_oauth=is_oauth, model=model,
        strict=_anthropic_strict_on(model, is_oauth),
    )
    system = _build_system(transformed_context, is_oauth=is_oauth, cache_control=cache_control)
    _cap_breakpoints(system, tools, messages)

    max_tokens = opts.max_tokens if opts.max_tokens is not None else (model.max_tokens or 4096)

    params: dict[str, Any] = {
        # Strip the [1m] opt-in suffix — it's our marker, not a real id; the
        # 1M upgrade rides on the context-1m beta header set in _build_client.
        "model": _strip_1m(model.id),
        "messages": messages,
        "max_tokens": max_tokens,
        # Note: "stream": True is NOT passed to client.messages.stream() — the method itself streams
    }

    if _fast:
        # SDK 不认识 speed 这个字段，走 extra_body 直入请求体。
        params.setdefault("extra_body", {})["speed"] = "fast"

    if _compact_on:
        compact_edit: dict[str, Any] = {"type": "compact_20260112"}
        if opts.get("compact_trigger"):
            compact_edit["trigger"] = opts.get("compact_trigger")
        if opts.get("pause_after_compaction") is not None:
            compact_edit["pause_after_compaction"] = bool(opts.get("pause_after_compaction"))
        params.setdefault("extra_body", {})["context_management"] = {"edits": [compact_edit]}

    if system:
        params["system"] = system

    if _ptc_on and not any(t.get("name") == "code_execution" for t in (tools or [])):
        tools = [*(tools or []), {"type": "code_execution_20250825", "name": "code_execution"}]
    if _ptc_on and isinstance(opts.get("container_id"), str) and opts.get("container_id", "").strip():
        params.setdefault("extra_body", {})["container"] = str(opts.get("container_id")).strip()
    if _mcp_servers:
        params.setdefault("extra_body", {})["mcp_servers"] = _mcp_servers

    if opts.get("web_search"):
        tools = [*(tools or []), dict(_WEB_SEARCH_TOOL)]

    if tools:
        params["tools"] = tools
        # Caller-set pick policy, mapped to Anthropic's shapes:
        # "required" → {"type": "any"}; the framework's forced-pick
        # {"type": "function", "name": X} → {"type": "tool", "name": X};
        # "auto"/"none" → {"type": <verbatim>}. parallel_tool_calls=False
        # rides on the tool_choice object as disable_parallel_tool_use.
        tool_choice = opts.get("tool_choice")
        anthropic_choice = None
        if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
            anthropic_choice = {"type": "tool", "name": tool_choice.get("name")}
        elif tool_choice == "required":
            anthropic_choice = {"type": "any"}
        elif tool_choice in ("auto", "none"):
            anthropic_choice = {"type": tool_choice}
        if opts.get("parallel_tool_calls") is False:
            if anthropic_choice is None:
                anthropic_choice = {"type": "auto"}
            if anthropic_choice["type"] != "none":
                anthropic_choice["disable_parallel_tool_use"] = True
        if anthropic_choice is not None:
            params["tool_choice"] = anthropic_choice

    reasoning_enabled = is_reasoning_enabled(opts.reasoning)
    # Temperature is incompatible with extended thinking and newer Claude models
    if opts.temperature is not None and not reasoning_enabled and not claude_sampling_refused(model.id):
        params["temperature"] = opts.temperature
    if opts.get("stop") and "api.x.ai" not in str(model.base_url or ""):
        # xAI's Messages API refuses any stop_sequences, as its chat API does
        params["stop_sequences"] = list(opts.stop)

    # Thinking configuration — reads from thinking.json via thinking_spec
    if reasoning_enabled:
        from openprogram.models.providers.settings.thinking_spec import (
            get_thinking_spec, thinks_on_its_own, translate_reasoning,
        )
        if _supports_adaptive_thinking(model.id):
            effort = translate_reasoning(model.provider or "anthropic", model.id, opts.reasoning)
            params["thinking"] = {"type": "adaptive"}
            params["output_config"] = {"effort": effort}
        elif thinks_on_its_own(model.provider or ""):
            pass  # MiniMax reasons as it likes: a budget or an effort changes nothing
        else:
            from openprogram.models.providers.shared.simple_options import fit_thinking_budget_and_max_tokens

            spec = get_thinking_spec(model.provider or "anthropic")
            budget = (spec.get("budget_map") or {}).get(opts.reasoning, 8192)
            if hasattr(opts, "thinking_budgets") and opts.thinking_budgets:
                custom = getattr(opts.thinking_budgets, opts.reasoning, None)
                if custom is not None:
                    budget = custom
            eff_max, eff_budget = fit_thinking_budget_and_max_tokens(
                max_tokens, model.max_tokens or max_tokens, int(budget or 0)
            )
            params["max_tokens"] = eff_max
            max_tokens = eff_max
            if eff_budget > 0:
                params["thinking"] = {"type": "enabled", "budget_tokens": eff_budget}
    elif (
        _first_party
        and (model.provider or "anthropic") == "anthropic"
        and getattr(model, "reasoning", False)
        and str(opts.reasoning or "").strip().lower() in ("off", "none")
    ):
        off_type = claude_disabled_thinking_type(model.id)
        if off_type:
            params["thinking"] = {"type": off_type}

    if opts.response_format is not None:
        params.setdefault("output_config", {})["format"] = {
            "type": "json_schema",
            "schema": opts.response_format.schema,
        }

    # Track partial state
    partial = AssistantMessage.empty(model)
    content_blocks: list[Any] = []
    block_index_map: dict[int, int] = {}  # anthropic index → content_blocks index
    tool_arg_buffers: dict[int, str] = {}
    server_arg_buffers: dict[int, str] = {}
    # Whether the reply said it was over: ``message_stop``, or a stop reason
    # for a compatible server that never sends one.
    ended = False

    _signal = getattr(opts, "signal", None)

    def _cancelled() -> bool:
        f = getattr(_signal, "is_set", None)
        return bool(_signal is not None and callable(f) and f())

    # Apply on_payload callback (mirrors TS: const nextParams = await options?.onPayload?.(params, model))
    if opts.get("on_payload"):
        params = await apply_on_payload(opts["on_payload"], params, model)

    from ...recording.capture import ANTHROPIC, capture_request
    capture_request(model, params, wire=ANTHROPIC)

    def _resume(next_params: dict[str, Any]) -> bool:
        from ...streaming.budget import provider_retry_attempts
        # A governed reservation pays for one request.
        if _cancelled() or provider_retry_attempts(2) == 1:
            return False
        capture_request(model, next_params, wire=ANTHROPIC)
        return True

    yield EventStart(type="start", partial=partial)

    try:
        async with _ReplyStream(client, params, _resume) as ant_stream:
            _observe_api_key_limits(model, ant_stream, is_oauth=is_oauth, base_url=base_url,
                                    account=_conn.credential_id if _conn else None, api_key=api_key)
            # <=250ms cancel poll — do not wait for the next token.
            async for event in iter_until_cancelled(ant_stream, _cancelled):
                # Dispatch on the SSE protocol field, NOT the Python class
                # name. SDK 0.91 renamed the high-level stop events
                # (ContentBlockStopEvent → ParsedContentBlockStopEvent), so a
                # __name__ match silently skipped content_block_stop — the
                # tool-arg buffer was never parsed back into ToolCall.arguments
                # and every streamed tool call arrived with arguments={}.
                # event.type ("message_start", "content_block_stop", ...) is
                # the wire-format name and stable across SDK versions; the
                # SDK's convenience events (TextEvent "text", InputJsonEvent
                # "input_json", ...) keep distinct types so nothing double-fires.
                event_type = getattr(event, "type", "") or ""

                if event_type == "message_start":
                    ended = False
                    # Capture initial token counts and container metadata from message_start
                    usage_data = getattr(event, "message", {})
                    updates: dict[str, Any] = {}
                    msg_container = getattr(usage_data, "container", None)
                    if msg_container is None and isinstance(usage_data, dict):
                        msg_container = usage_data.get("container")
                    if isinstance(msg_container, dict) and isinstance(msg_container.get("id"), str) and msg_container["id"].strip():
                        updates["container_id"] = msg_container["id"].strip()
                    elif getattr(msg_container, "id", None):
                        cid = str(getattr(msg_container, "id", "") or "").strip()
                        if cid:
                            updates["container_id"] = cid
                    if hasattr(usage_data, "usage"):
                        u = usage_data.usage
                        inp = getattr(u, "input_tokens", 0) or 0
                        out = getattr(u, "output_tokens", 0) or 0
                        cr = getattr(u, "cache_read_input_tokens", 0) or 0
                        cw = getattr(u, "cache_creation_input_tokens", 0) or 0
                        updates["usage"] = Usage(
                            input=inp,
                            output=out,
                            cache_read=cr,
                            cache_write=cw,
                            total_tokens=inp + out + cr + cw,
                            tokens_reported=getattr(u, "input_tokens", None) is not None,
                        )
                    if updates:
                        partial = partial.model_copy(update=updates)

                elif event_type == "content_block_start":
                    block = event.content_block
                    ant_idx = event.index
                    cb_idx = len(content_blocks)
                    block_index_map[ant_idx] = cb_idx

                    if block.type == "text":
                        content_blocks.append(TextContent(type="text", text=""))
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventTextStart(type="text_start", content_index=cb_idx, partial=partial)

                    elif block.type == "compaction":
                        initial_compact = _sanitize_surrogates(str(getattr(block, "content", "") or ""))
                        content_blocks.append(CompactionContent(type="compaction", content=initial_compact))
                        partial = partial.model_copy(update={"content": list(content_blocks)})

                    elif block.type == "thinking":
                        content_blocks.append(ThinkingContent(type="thinking", thinking=""))
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventThinkingStart(type="thinking_start", content_index=cb_idx, partial=partial)

                    elif block.type == "redacted_thinking":
                        # Opaque encrypted thinking block — preserve signature, no delta events
                        data = getattr(block, "data", "")
                        redacted_block = ThinkingContent(
                            type="thinking",
                            thinking="[Reasoning redacted]",
                            thinking_signature=data,
                            redacted=True,
                        )
                        content_blocks.append(redacted_block)
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventThinkingStart(type="thinking_start", content_index=cb_idx, partial=partial)
                        # Immediately emit end — no delta events for redacted blocks
                        yield EventThinkingEnd(type="thinking_end", content_index=cb_idx, content="[Reasoning redacted]", partial=partial)

                    elif block.type == "tool_use":
                        tc_name = block.name
                        raw_caller = getattr(block, "caller", None)
                        caller_dict = _block_dict(raw_caller) if raw_caller is not None else None
                        # Empty at Anthropic, whose arguments follow as deltas. A server
                        # that speaks its protocol may send them whole and no delta.
                        whole = getattr(block, "input", None)
                        tc = ToolCall(
                            type="toolCall",
                            id=block.id,
                            name=tc_name,
                            arguments=whole if isinstance(whole, dict) else {},
                            caller=caller_dict if isinstance(caller_dict, dict) and caller_dict else None,
                        )
                        content_blocks.append(tc)
                        tool_arg_buffers[cb_idx] = ""
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventToolCallStart(type="toolcall_start", content_index=cb_idx, partial=partial)

                    elif block.type == "server_tool_use":
                        initial = getattr(block, "input", None)
                        stu = ServerToolUse(
                            id=block.id,
                            name=getattr(block, "name", None) or "web_search",
                            input=initial if isinstance(initial, dict) else {},
                            status="searching",
                        )
                        content_blocks.append(stu)
                        server_arg_buffers[cb_idx] = ""
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventServerToolStart(type="servertool_start", content_index=cb_idx, partial=partial)

                    elif block.type == "web_search_tool_result":
                        # Not a block of its own: it completes the matching
                        # server_tool_use, which then ends.
                        block_index_map.pop(ant_idx, None)
                        raw_result = _block_dict(block)
                        use_id = raw_result.get("tool_use_id")
                        target = next(
                            (i for i, b in enumerate(content_blocks)
                             if isinstance(b, ServerToolUse) and b.id == use_id),
                            -1,
                        )
                        if target < 0:
                            content_blocks.append(ServerToolUse(
                                id=use_id or "", name="web_search", status="searching",
                            ))
                            target = len(content_blocks) - 1
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventServerToolStart(type="servertool_start", content_index=target, partial=partial)
                        results, status = _web_search_results(raw_result.get("content"))
                        content_blocks[target] = content_blocks[target].model_copy(update={
                            "results": results, "status": status, "raw": raw_result,
                        })
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventServerToolEnd(
                            type="servertool_end",
                            content_index=target,
                            server_tool=content_blocks[target],
                            partial=partial,
                        )

                    elif block.type == "code_execution_tool_result":
                        block_index_map.pop(ant_idx, None)
                        raw_result = _block_dict(block)
                        use_id = raw_result.get("tool_use_id")
                        target = next(
                            (i for i, b in enumerate(content_blocks)
                             if isinstance(b, ServerToolUse) and b.id == use_id),
                            -1,
                        )
                        if target < 0:
                            content_blocks.append(ServerToolUse(
                                id=use_id or "", name="code_execution", status="searching",
                            ))
                            target = len(content_blocks) - 1
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventServerToolStart(type="servertool_start", content_index=target, partial=partial)
                        content_blocks[target] = content_blocks[target].model_copy(update={
                            "status": "completed", "raw": raw_result,
                        })
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventServerToolEnd(
                            type="servertool_end",
                            content_index=target,
                            server_tool=content_blocks[target],
                            partial=partial,
                        )

                elif event_type == "content_block_delta":
                    delta = event.delta
                    ant_idx = event.index
                    cb_idx = block_index_map.get(ant_idx, -1)
                    if cb_idx < 0 or cb_idx >= len(content_blocks):
                        continue

                    if delta.type == "text_delta":
                        blk = content_blocks[cb_idx]
                        if isinstance(blk, TextContent):
                            text = _sanitize_surrogates(delta.text)
                            content_blocks[cb_idx] = blk.model_copy(update={"text": blk.text + text})
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventTextDelta(type="text_delta", content_index=cb_idx, delta=text, partial=partial)

                    elif delta.type == "compaction_delta":
                        blk = content_blocks[cb_idx]
                        if isinstance(blk, CompactionContent):
                            raw_delta = getattr(delta, "content", None) or getattr(delta, "text", None) or ""
                            text = _sanitize_surrogates(str(raw_delta))
                            if text:
                                content_blocks[cb_idx] = blk.model_copy(update={"content": blk.content + text})
                                partial = partial.model_copy(update={"content": list(content_blocks)})

                    elif delta.type == "thinking_delta":
                        blk = content_blocks[cb_idx]
                        if isinstance(blk, ThinkingContent):
                            content_blocks[cb_idx] = blk.model_copy(
                                update={"thinking": blk.thinking + delta.thinking},
                            )
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventThinkingDelta(type="thinking_delta", content_index=cb_idx, delta=delta.thinking, partial=partial)

                    elif delta.type == "citations_delta":
                        blk = content_blocks[cb_idx]
                        cit = _block_dict(getattr(delta, "citation", None) or {})
                        if isinstance(blk, TextContent) and cit.get("url"):
                            content_blocks[cb_idx] = blk.model_copy(update={"citations": [
                                *(blk.citations or []),
                                Citation(url=cit["url"], title=cit.get("title")),
                            ]})
                            partial = partial.model_copy(update={"content": list(content_blocks)})

                    elif delta.type == "input_json_delta" and cb_idx in server_arg_buffers:
                        server_arg_buffers[cb_idx] += delta.partial_json

                    elif delta.type == "input_json_delta":
                        if cb_idx in tool_arg_buffers:
                            tool_arg_buffers[cb_idx] += delta.partial_json
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yield EventToolCallDelta(type="toolcall_delta", content_index=cb_idx, delta=delta.partial_json, partial=partial)

                    elif delta.type == "signature_delta":
                        blk = content_blocks[cb_idx]
                        if isinstance(blk, ThinkingContent):
                            sig = getattr(blk, "thinking_signature", "") or ""
                            content_blocks[cb_idx] = blk.model_copy(
                                update={"thinking_signature": sig + delta.signature},
                            )
                            partial = partial.model_copy(update={"content": list(content_blocks)})

                elif event_type == "content_block_stop":
                    ant_idx = event.index
                    cb_idx = block_index_map.get(ant_idx, -1)
                    if cb_idx < 0 or cb_idx >= len(content_blocks):
                        continue

                    blk = content_blocks[cb_idx]
                    if isinstance(blk, ServerToolUse):
                        raw_input = server_arg_buffers.pop(cb_idx, "")
                        if raw_input:
                            parsed_input = parse_streaming_json(raw_input)
                            if isinstance(parsed_input, dict):
                                content_blocks[cb_idx] = blk.model_copy(update={"input": parsed_input})
                                partial = partial.model_copy(update={"content": list(content_blocks)})
                        # servertool_end waits for its web_search_tool_result.
                    elif isinstance(blk, TextContent):
                        yield EventTextEnd(type="text_end", content_index=cb_idx, content=blk.text, partial=partial)
                    elif isinstance(blk, ThinkingContent):
                        yield EventThinkingEnd(type="thinking_end", content_index=cb_idx, content=blk.thinking, partial=partial)
                    elif isinstance(blk, ToolCall):
                        raw = tool_arg_buffers.pop(cb_idx, "")
                        read = read_tool_arguments(raw) if raw else ReadArguments(blk.arguments)
                        content_blocks[cb_idx] = blk.model_copy(update=read.fields())
                        partial = partial.model_copy(update={"content": list(content_blocks)})
                        yield EventToolCallEnd(
                            type="toolcall_end",
                            content_index=cb_idx,
                            tool_call=content_blocks[cb_idx],
                            partial=partial,
                        )

                elif event_type == "message_delta":
                    delta = getattr(event, "delta", None)
                    if delta:
                        stop_reason_raw = getattr(delta, "stop_reason", None)
                        if stop_reason_raw:
                            ended = True
                            stop_reason = _STOP_REASON_MAP.get(stop_reason_raw, "stop")
                            partial = partial.model_copy(update={"stop_reason": stop_reason})
                        delta_container = getattr(delta, "container", None)
                        if delta_container is None and isinstance(delta, dict):
                            delta_container = delta.get("container")
                        cid = (
                            delta_container.get("id")
                            if isinstance(delta_container, dict)
                            else getattr(delta_container, "id", None)
                        )
                        if isinstance(cid, str) and cid.strip():
                            partial = partial.model_copy(update={"container_id": cid.strip()})

                    # Update usage if present
                    usage_update = getattr(event, "usage", None)
                    if usage_update:
                        cur = partial.usage
                        inp = getattr(usage_update, "input_tokens", None)
                        out = getattr(usage_update, "output_tokens", None)
                        cr = getattr(usage_update, "cache_read_input_tokens", None)
                        cw = getattr(usage_update, "cache_creation_input_tokens", None)
                        new_inp = inp if inp is not None else cur.input
                        new_out = out if out is not None else cur.output
                        new_cr = cr if cr is not None else cur.cache_read
                        new_cw = cw if cw is not None else cur.cache_write
                        partial = partial.model_copy(update={
                            "usage": Usage(
                                input=new_inp,
                                output=new_out,
                                cache_read=new_cr,
                                cache_write=new_cw,
                                total_tokens=new_inp + new_out + new_cr + new_cw,
                                tokens_reported=bool(cur.tokens_reported or (inp is not None or out is not None)),
                            )
                        })

                elif event_type == "message_stop":
                    ended = True

            # Get final message from stream. Skipped when cancelled —
            # get_final_message() would drain the rest of the stream,
            # defeating the mid-stream break above.
            container_id = getattr(partial, "container_id", None)
            if _cancelled():
                usage = partial.usage
                stop_reason = partial.stop_reason
            else:
                try:
                    final_msg = await ant_stream.get_final_message()
                    u = final_msg.usage
                    cr = getattr(u, "cache_read_input_tokens", 0) or 0
                    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
                    usage = Usage(
                        input=u.input_tokens,
                        output=u.output_tokens,
                        cache_read=cr,
                        cache_write=cw,
                        total_tokens=(u.input_tokens or 0) + (u.output_tokens or 0) + cr + cw,
                        tokens_reported=(
                            getattr(u, "input_tokens", None) is not None
                            and getattr(u, "output_tokens", None) is not None
                        ),
                    )
                    ended = ended or bool(final_msg.stop_reason)
                    stop_reason = _STOP_REASON_MAP.get(final_msg.stop_reason or "end_turn", "stop")
                    if not container_id:
                        fc = getattr(final_msg, "container", None)
                        fc_id = fc.get("id") if isinstance(fc, dict) else getattr(fc, "id", None)
                        if isinstance(fc_id, str) and fc_id.strip():
                            container_id = fc_id.strip()
                except Exception:
                    _log.debug("anthropic get_final_message fallback to partial", exc_info=True)
                    usage = partial.usage
                    stop_reason = partial.stop_reason

            # Check cancellation
            if _cancelled():
                stop_reason = "aborted"
            elif not ended:
                raise StreamTruncated("Anthropic stream ended before message_stop", provider=model.provider)

            usage = ant_stream.with_earlier(usage)
            from ...catalog.models import calculate_cost
            usage.requested_service_tier = "priority" if _fast else None
            calculate_cost(model, usage)
            final = AssistantMessage(
                role="assistant",
                content=content_blocks,
                api=model.api,
                provider=model.provider,
                model=model.id,
                usage=usage,
                stop_reason=stop_reason,
                container_id=container_id,
                timestamp=int(time.time() * 1000),
            )

            # EventDone only accepts "stop", "length", "toolUse"
            # For "error" or "aborted", emit EventError instead
            if stop_reason in ("error", "aborted"):
                yield EventError(type="error", reason=stop_reason, error=final)
            else:
                yield EventDone(type="done", reason=stop_reason, message=final)

    except Exception as e:
        if not _cancelled():
            # Re-raise so the classification layer (_build_llm_error /
            # should_failover / retry) sees the real exception. Yielding
            # EventError here made agent_loop treat the failure as a normal
            # terminal message — the error was never classified, so
            # retry/failover could never trigger.
            failure = _reported_error(e, model.provider)
            if failure is not e:
                raise failure from e
            raise
        # User cancel that surfaced as an exception (e.g. the connection
        # torn down mid-read) — finalize as "aborted", not an error.
        error_msg = AssistantMessage(
            role="assistant",
            content=content_blocks or [TextContent(type="text", text="")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=Usage(),
            stop_reason="aborted",
            error_message=str(e),
            timestamp=int(time.time() * 1000),
        )
        yield EventError(type="error", reason="aborted", error=error_msg)
