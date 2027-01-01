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
import threading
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
    claude_supports_context_editing,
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
_BETA_CONTEXT_MANAGEMENT = "context-management-2025-06-27"
_BETA_CONTEXT_1M = _BETA_CONTEXT_MANAGEMENT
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
# Mid-conversation effort updates via role:"system" turns with
# output_config.effort, avoiding top-level output_config mutation that breaks
# prompt-cache unit 0.
_BETA_MID_CONVERSATION_OUTPUT_CONFIG = "mid-conversation-output-config-2026-07-01"
#: The text beside a result made only of tool_reference blocks: a user
#: message may not end in one (Claude Code ``messages.ts``). Sent on every
#: request, so the bytes never change once sent.
TOOL_LOADED_TEXT = "Tool loaded."
_TOOL_SEARCH = "tool_search"

_MID_CONV_EFFORT_LOCK = threading.Lock()
_MID_CONV_EFFORT_REFUSED: set[tuple[str, str, str]] = set()
_BETA_GENERIC_400_RE = re.compile(
    r"anthropic-beta"
    r"|unexpected value.*beta"
    r"|extra inputs are not permitted"
    r"|extra_forbidden",
    re.I,
)
_MID_CONV_EFFORT_SPECIFIC_RE = re.compile(
    r"mid-conversation-output-config"
    r"|output_config"
    r"|messages\.\d+\.role"
    r"|role.*(?:must be|input should be|invalid).*(?:user|assistant)",
    re.I,
)
_MID_CONV_EFFORT_400_RE = re.compile(
    _MID_CONV_EFFORT_SPECIFIC_RE.pattern + "|" + _BETA_GENERIC_400_RE.pattern,
    re.I,
)

_CONTEXT_EDITS_LOCK = threading.Lock()
_CONTEXT_EDITS_REFUSED: set[tuple[str, str, str]] = set()
_CONTEXT_EDITS_SPECIFIC_RE = re.compile(
    r"context_management"
    r"|context-management-2025-06-27"
    r"|clear_tool_uses"
    r"|clear_thinking",
    re.I,
)
_CONTEXT_EDITS_400_RE = re.compile(
    _CONTEXT_EDITS_SPECIFIC_RE.pattern + "|" + _BETA_GENERIC_400_RE.pattern,
    re.I,
)
_DEFAULT_CONTEXT_EDIT_EXCLUDE_TOOLS: tuple[str, ...] = ("tool_search", "context_manage")
_DEFAULT_KEEP_TOOL_USES = 6
_DEFAULT_KEEP_THINKING_TURNS = 2


def _mid_conv_effort_key(model: Model, base_url: str | None = None) -> tuple[str, str, str]:
    url = (
        str(base_url or "").strip()
        or str(getattr(model, "base_url", None) or "").strip()
        or str(getattr(model, "baseUrl", None) or "").strip()
        or "https://api.anthropic.com"
    ).rstrip("/").lower()
    return (str(model.provider or "anthropic"), url, _strip_1m(str(model.id or "")))


def _is_first_party_anthropic_url(base_url: str | None) -> bool:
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
        and (parts.hostname or "").lower() == "api.anthropic.com"
        and port in (None, 443)
        and parts.username is None
        and parts.password is None
    )


def supports_mid_conversation_effort(
    model: Model,
    *,
    is_oauth: bool = False,
    base_url: str | None = None,
) -> bool:
    """Whether ``model`` can carry effort switches via mid-conversation
    ``role: system`` ``output_config.effort`` turns without mutating top-level
    ``output_config``."""
    if is_oauth or (model.provider or "anthropic") != "anthropic":
        return False
    url = base_url if base_url is not None else (
        getattr(model, "base_url", None) or getattr(model, "baseUrl", None)
    )
    if not _is_first_party_anthropic_url(url) or not _supports_adaptive_thinking(model.id):
        return False
    with _MID_CONV_EFFORT_LOCK:
        return _mid_conv_effort_key(model, url) not in _MID_CONV_EFFORT_REFUSED


def reset_mid_conversation_effort_fallback() -> None:
    """Clear per-process mid-conversation effort 400 fallback memory (for tests)."""
    with _MID_CONV_EFFORT_LOCK:
        _MID_CONV_EFFORT_REFUSED.clear()


def _note_mid_conversation_effort_refused(model: Model, base_url: str | None = None) -> None:
    with _MID_CONV_EFFORT_LOCK:
        _MID_CONV_EFFORT_REFUSED.add(_mid_conv_effort_key(model, base_url))


def _extract_400_text(exc: Exception, provider: str) -> str | None:
    """Return error text if ``exc`` is HTTP 400 / ``invalid_request_error``, else ``None``."""
    reported = _reported_error(exc, provider)
    status = getattr(reported, "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    err_type = ""
    err_msg = ""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            err_type = str(err.get("type") or "")
            err_msg = str(err.get("message") or "")
    if status != 400 and err_type != "invalid_request_error":
        return None
    return f"{exc}\n{err_msg}"


def _is_mid_conversation_effort_400(exc: Exception, provider: str) -> bool:
    """True when ``exc`` is an HTTP 400 / invalid_request_error indicating
    rejection of the mid-conversation output_config beta or system-turn shape."""
    text = _extract_400_text(exc, provider)
    return bool(text and _MID_CONV_EFFORT_400_RE.search(text))


def supports_context_editing(
    model: Model,
    *,
    is_oauth: bool = False,
    base_url: str | None = None,
) -> bool:
    """Whether ``model`` accepts first-party Anthropic server-side context edits
    (``clear_tool_uses_20250919``, ``clear_thinking_20251015``) via the
    ``context-management-2025-06-27`` beta.

    Never returns True for OAuth/subscription credentials, non-Anthropic
    providers, custom proxy base URLs, unsupported model families, or models
    that previously rejected context-management edits with HTTP 400.
    """
    if is_oauth or (model.provider or "anthropic") != "anthropic":
        return False
    url = base_url if base_url is not None else (
        getattr(model, "base_url", None) or getattr(model, "baseUrl", None)
    )
    if not _is_first_party_anthropic_url(url) or not claude_supports_context_editing(model.id):
        return False
    with _CONTEXT_EDITS_LOCK:
        return _mid_conv_effort_key(model, url) not in _CONTEXT_EDITS_REFUSED


def reset_context_editing_fallback() -> None:
    """Clear per-process context-editing 400 fallback memory (for tests)."""
    with _CONTEXT_EDITS_LOCK:
        _CONTEXT_EDITS_REFUSED.clear()


def _note_context_editing_refused(model: Model, base_url: str | None = None) -> None:
    with _CONTEXT_EDITS_LOCK:
        _CONTEXT_EDITS_REFUSED.add(_mid_conv_effort_key(model, base_url))


def _is_context_editing_400(exc: Exception, provider: str) -> bool:
    """True when ``exc`` is an HTTP 400 / invalid_request_error indicating
    rejection of ``context_management`` edits or the context-management beta."""
    text = _extract_400_text(exc, provider)
    return bool(text and _CONTEXT_EDITS_400_RE.search(text))


def _estimate_context_tokens(context: Context) -> int:
    """Fast local token estimate (no upward runtime imports) for threshold gating."""
    chars = len(context.system_prompt or "")
    extra_tokens = 0
    for msg in context.messages or ():
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            chars += len(content)
            continue
        for block in content or ():
            btype = getattr(block, "type", None)
            if btype == "text":
                chars += len(getattr(block, "text", "") or "")
            elif btype == "thinking":
                chars += len(getattr(block, "thinking", "") or "")
                chars += len(getattr(block, "thinking_signature", "") or "")
            elif btype == "compaction":
                chars += len(getattr(block, "content", "") or "")
            elif btype == "toolCall":
                chars += len(getattr(block, "name", "") or "")
                args = getattr(block, "arguments", None)
                if args:
                    chars += len(str(args))
            elif btype == "image":
                extra_tokens += 1600
            elif btype == "document":
                data = getattr(block, "data", None) or ""
                extra_tokens += max(1600, min(200_000, len(data) // 20))
    return (chars // 4) + extra_tokens


def _count_thinking_turns(messages: list[Any]) -> int:
    """Number of assistant turns in ``messages`` carrying at least one thinking block."""
    count = 0
    for msg in messages:
        if not isinstance(msg, AssistantMessage):
            continue
        if any(isinstance(b, ThinkingContent) for b in (msg.content or ())):
            count += 1
    return count


def _default_context_edit_trigger_tokens(model: Model) -> int:
    """Cache-preserving input-token threshold for server-side context edits.

    Placed at 75% of the effective auto-compact limit (e.g. 120K on a 200K
    window, 300K on a 1M window) so normal intra-epoch turns stay below the
    trigger and keep the prefix cache warm.
    """
    window = int(getattr(model, "context_window", None) or 200_000)
    if window <= 0:
        window = 200_000
    compact_limit = min(int(window * 0.80), 400_000) if window > 500_000 else int(window * 0.80)
    try:
        from openprogram.state.settings import auto_compact_tokens
        configured = int(auto_compact_tokens(window) or 0)
        if configured > 0:
            compact_limit = configured
    except Exception:
        _log.debug("failed reading auto_compact_tokens for context edit trigger", exc_info=True)
    raw_trigger = int(compact_limit * 0.75)
    upper = max(10_000, min(300_000, window - 16_000)) if window > 32_000 else max(1_000, int(window * 0.75))
    lower = min(50_000, upper)
    return max(lower, min(upper, raw_trigger))


def _resolve_context_edits_setting() -> Any:
    """Resolve global env / live setting for Anthropic context editing (default ``"off"``)."""
    env_raw = os.environ.get("OPENPROGRAM_ANTHROPIC_CONTEXT_EDITS")
    if env_raw is not None:
        norm = env_raw.strip().lower()
        if norm in {"0", "false", "no", "off", ""}:
            return "off"
        if norm in {"1", "true", "yes", "on", "auto"}:
            return "auto"
        if norm in {"tools_only", "tools"}:
            return "tools_only"
        return "off"
    try:
        from openprogram.state.settings import anthropic_context_edits_mode
        return anthropic_context_edits_mode()
    except Exception:
        return "off"


def _normalize_tool_uses_edit(raw: dict[str, Any], *, default_trigger: int) -> dict[str, Any]:
    """Validate and normalize a ``clear_tool_uses_20250919`` edit dict."""
    edit: dict[str, Any] = {"type": "clear_tool_uses_20250919"}

    trigger = raw.get("trigger")
    if isinstance(trigger, int) and not isinstance(trigger, bool) and trigger > 0:
        edit["trigger"] = {"type": "input_tokens", "value": trigger}
    elif isinstance(trigger, dict):
        ttype = trigger.get("type")
        tval = trigger.get("value")
        if ttype in ("input_tokens", "tool_uses") and isinstance(tval, int) and not isinstance(tval, bool) and tval > 0:
            edit["trigger"] = {"type": ttype, "value": tval}
    elif "trigger" not in raw:
        edit["trigger"] = {"type": "input_tokens", "value": default_trigger}

    keep = raw.get("keep")
    if isinstance(keep, int) and not isinstance(keep, bool) and keep >= 0:
        edit["keep"] = {"type": "tool_uses", "value": keep}
    elif isinstance(keep, dict):
        ktype = keep.get("type")
        kval = keep.get("value")
        if ktype == "tool_uses" and isinstance(kval, int) and not isinstance(kval, bool) and kval >= 0:
            edit["keep"] = {"type": "tool_uses", "value": kval}
    elif "keep" not in raw:
        edit["keep"] = {"type": "tool_uses", "value": _DEFAULT_KEEP_TOOL_USES}

    clear_at_least = raw.get("clear_at_least")
    if isinstance(clear_at_least, int) and not isinstance(clear_at_least, bool) and clear_at_least > 0:
        edit["clear_at_least"] = {"type": "input_tokens", "value": clear_at_least}
    elif isinstance(clear_at_least, dict):
        ctype = clear_at_least.get("type")
        cval = clear_at_least.get("value")
        if ctype == "input_tokens" and isinstance(cval, int) and not isinstance(cval, bool) and cval > 0:
            edit["clear_at_least"] = {"type": "input_tokens", "value": cval}

    exclude = raw.get("exclude_tools")
    if isinstance(exclude, (list, tuple, set)):
        clean_exclude = [str(name).strip() for name in exclude if isinstance(name, str) and name.strip()]
        if clean_exclude:
            edit["exclude_tools"] = clean_exclude

    clear_inputs = raw.get("clear_tool_inputs")
    if isinstance(clear_inputs, bool):
        edit["clear_tool_inputs"] = clear_inputs
    elif isinstance(clear_inputs, (list, tuple)):
        clean_inputs = [str(name).strip() for name in clear_inputs if isinstance(name, str) and name.strip()]
        if clean_inputs:
            edit["clear_tool_inputs"] = clean_inputs

    return edit


def _normalize_thinking_edit(
    raw: dict[str, Any],
    *,
    context: Context,
) -> dict[str, Any] | None:
    """Validate and normalize a ``clear_thinking_20251015`` edit dict.

    Supports an optional client-side ``trigger_tokens`` cache-preservation gate
    (not sent on the wire) so callers can keep prefix cache warm below a token
    threshold even though Anthropic's schema has no server-side trigger field
    on ``clear_thinking_20251015``.
    """
    gate = raw.get("trigger_tokens")
    if isinstance(gate, int) and not isinstance(gate, bool) and gate > 0:
        if _estimate_context_tokens(context) < gate:
            return None

    edit: dict[str, Any] = {"type": "clear_thinking_20251015"}
    keep = raw.get("keep")
    if keep == "all":
        edit["keep"] = {"type": "all"}
    elif isinstance(keep, int) and not isinstance(keep, bool) and keep >= 1:
        edit["keep"] = {"type": "thinking_turns", "value": keep}
    elif isinstance(keep, dict):
        ktype = keep.get("type")
        if ktype == "all":
            edit["keep"] = {"type": "all"}
        elif ktype == "thinking_turns":
            kval = keep.get("value")
            if isinstance(kval, int) and not isinstance(kval, bool) and kval >= 1:
                edit["keep"] = {"type": "thinking_turns", "value": kval}
    elif "keep" not in raw:
        edit["keep"] = {"type": "thinking_turns", "value": _DEFAULT_KEEP_THINKING_TURNS}
    return edit


def _build_context_management_edits(
    model: Model,
    context: Context,
    opts: SimpleStreamOptions,
    *,
    reasoning_enabled: bool,
    is_oauth: bool,
    base_url: str | None,
) -> list[dict[str, Any]]:
    """Build cache-safe ``clear_thinking_20251015`` / ``clear_tool_uses_20250919``
    edits for Anthropic ``context_management.edits``.

    Anthropic requires ``clear_thinking_20251015`` to precede
    ``clear_tool_uses_20250919`` and requires active thinking when clearing
    thinking blocks. Returns ``[]`` when disabled, unsupported, OAuth/proxy,
    or previously refused with HTTP 400.
    """
    explicit = opts.get("context_edits")
    if explicit is False:
        return []
    if isinstance(explicit, str) and explicit.strip().lower() in {"off", "false", "0", "no"}:
        return []

    spec = explicit if explicit is not None else _resolve_context_edits_setting()
    if not spec or (isinstance(spec, str) and spec.strip().lower() == "off"):
        return []
    if not supports_context_editing(model, is_oauth=is_oauth, base_url=base_url):
        return []

    default_trigger = _default_context_edit_trigger_tokens(model)
    default_clear_at_least = 16_384 if default_trigger >= 200_000 else 8_192

    thinking_edit: dict[str, Any] | None = None
    tool_uses_edit: dict[str, Any] | None = None

    if spec is True or (isinstance(spec, str) and spec.strip().lower() in {"auto", "tools_only", "tools"}):
        mode = "auto" if (spec is True or str(spec).strip().lower() == "auto") else "tools_only"
        tool_uses_edit = {
            "type": "clear_tool_uses_20250919",
            "trigger": {"type": "input_tokens", "value": default_trigger},
            "keep": {"type": "tool_uses", "value": _DEFAULT_KEEP_TOOL_USES},
            "clear_at_least": {"type": "input_tokens", "value": default_clear_at_least},
            "exclude_tools": list(_DEFAULT_CONTEXT_EDIT_EXCLUDE_TOOLS),
        }
        if (
            mode == "auto"
            and reasoning_enabled
            and _estimate_context_tokens(context) >= default_trigger
            and _count_thinking_turns(list(context.messages or ())) > _DEFAULT_KEEP_THINKING_TURNS
        ):
            thinking_edit = {
                "type": "clear_thinking_20251015",
                "keep": {"type": "thinking_turns", "value": _DEFAULT_KEEP_THINKING_TURNS},
            }
    elif isinstance(spec, dict):
        etype = spec.get("type")
        if etype == "clear_tool_uses_20250919":
            tool_uses_edit = _normalize_tool_uses_edit(spec, default_trigger=default_trigger)
        elif etype == "clear_thinking_20251015":
            if reasoning_enabled:
                thinking_edit = _normalize_thinking_edit(spec, context=context)
        else:
            raw_tools = spec.get("clear_tool_uses")
            if raw_tools is True:
                tool_uses_edit = _normalize_tool_uses_edit(
                    {
                        "clear_at_least": default_clear_at_least,
                        "exclude_tools": list(_DEFAULT_CONTEXT_EDIT_EXCLUDE_TOOLS),
                    },
                    default_trigger=default_trigger,
                )
            elif isinstance(raw_tools, dict):
                tool_uses_edit = _normalize_tool_uses_edit(raw_tools, default_trigger=default_trigger)

            raw_thinking = spec.get("clear_thinking")
            if reasoning_enabled:
                if raw_thinking is True:
                    thinking_edit = _normalize_thinking_edit({}, context=context)
                elif isinstance(raw_thinking, dict):
                    thinking_edit = _normalize_thinking_edit(raw_thinking, context=context)
    elif isinstance(spec, (list, tuple)):
        for item in spec:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "clear_thinking_20251015" and reasoning_enabled and thinking_edit is None:
                thinking_edit = _normalize_thinking_edit(item, context=context)
            elif itype == "clear_tool_uses_20250919" and tool_uses_edit is None:
                tool_uses_edit = _normalize_tool_uses_edit(item, default_trigger=default_trigger)

    edits: list[dict[str, Any]] = []
    if thinking_edit is not None:
        edits.append(thinking_edit)
    if tool_uses_edit is not None:
        edits.append(tool_uses_edit)
    return edits


def _resolve_mid_conversation_effort(
    model: Model,
    messages: list[Any],
    requested_effort: str,
) -> tuple[str, dict[int, str]]:
    """Resolve ``(top_level_effort, {msg_index: delta_effort})`` for adaptive thinking.

    Keeps top-level ``output_config.effort`` pinned to the active epoch's
    baseline effort and emits ``role: "system"`` effort delta turns right
    before each user message where effort changed. Falls back to top-level
    ``(requested_effort, {})`` when no baseline effort is known (single-turn
    requests or legacy conversations without recorded per-turn effort).
    """
    from openprogram.models.providers.settings.thinking_spec import translate_reasoning

    provider_id = model.provider or "anthropic"
    baseline: str | None = None
    running: str | None = None
    deltas: dict[int, str] = {}
    seen_assistant = False
    turn_has_user = False
    turn_has_effort = False
    last_user_idx: int | None = None

    for idx, msg in enumerate(messages):
        if isinstance(msg, AssistantMessage):
            if baseline is None and turn_has_user and not turn_has_effort:
                # An earlier completed turn had no recorded effort: we cannot
                # know what top-level effort it sent, so stay on top-level.
                return requested_effort, {}
            if baseline is not None:
                seen_assistant = True
            turn_has_user = False
            turn_has_effort = False
            continue
        if not isinstance(msg, UserMessage) or getattr(msg, "synthetic_note", False):
            continue
        turn_has_user = True
        last_user_idx = idx
        raw_effort = getattr(msg, "effort", None)
        if raw_effort is None:
            continue
        norm = str(raw_effort).strip().lower()
        if norm in ("off", "none"):
            # Toggling thinking off mutates top-level ``thinking`` anyway; any
            # later enabled turn establishes a fresh baseline.
            baseline = None
            running = None
            deltas.clear()
            seen_assistant = False
            turn_has_effort = True
            continue
        translated = translate_reasoning(provider_id, model.id, norm)
        if not isinstance(translated, str) or not translated:
            continue
        turn_has_effort = True
        if baseline is None:
            baseline = translated
            running = translated
        elif translated != running:
            deltas[idx] = translated
            running = translated

    if baseline is None or not seen_assistant:
        return requested_effort, {}

    if requested_effort != running:
        if last_user_idx is None:
            return requested_effort, {}
        deltas[last_user_idx] = requested_effort

    if not deltas:
        return requested_effort, {}
    return baseline, deltas


def _is_current_turn_effort_switch(messages: list[Any], deltas: dict[int, str]) -> bool:
    """True when ``deltas`` marks a switch on the current turn's initial user
    message (before any assistant reply for that turn has appeared)."""
    if not deltas:
        return False
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, AssistantMessage):
            return False
        if isinstance(msg, UserMessage) and not getattr(msg, "synthetic_note", False):
            return idx in deltas
    return False


def _with_effort_deltas(context: Context, deltas: dict[int, str]) -> Context:
    """Attach per-message ``effort_delta`` markers without mutating caller messages."""
    if not deltas:
        return context
    updated = list(context.messages)
    changed = False
    for idx, effort in deltas.items():
        if 0 <= idx < len(updated):
            msg = updated[idx]
            if isinstance(msg, UserMessage) and getattr(msg, "effort_delta", None) != effort:
                updated[idx] = msg.model_copy(update={"effort_delta": effort})
                changed = True
    return context.model_copy(update={"messages": updated}) if changed else context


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


def _partial_recovery_mod():
    from ...streams import partial_recovery

    return partial_recovery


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


def _local_anthropic_base_url(provider_id: str) -> tuple[bool, str | None]:
    """Return ``(is_local, resolved_base_url)`` outside the async stream body."""
    from ...catalog.local import is_local_provider
    if not is_local_provider(provider_id):
        return False, None
    from ...settings.storage import _resolve_base_url
    return True, _resolve_base_url(provider_id)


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
    context_management: bool = False,
    code_execution: bool = False,
    mcp_client: bool = False,
    files_api: bool = False,
    structured_output: bool = False,
    mid_conversation_output_config: bool = False,
    omit_api_key: bool = False,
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
    if not omit_api_key:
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
    # 1M context (via the model id's [1m] suffix) and server-side context edits
    # (clear_tool_uses_20250919 / clear_thinking_20251015) share the
    # context-management-2025-06-27 beta header; never duplicate it.
    if _wants_1m(model.id) or context_management:
        beta_features.append(_BETA_CONTEXT_MANAGEMENT)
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
    if mid_conversation_output_config:
        beta_features.append(_BETA_MID_CONVERSATION_OUTPUT_CONFIG)

    # The SDK's own retries are off: the credential layer
    # (``models/providers/streaming/credential_failover.py``) and the stream's re-send handle every
    # failure once, so a 429 is not retried on the same key behind their back.
    sdk_max_retries = 0

    # Regular API key auth (local Anthropic-compatible endpoints may omit x-api-key)
    default_headers: dict[str, Any] = {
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
    mid_conversation_effort: bool = False,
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
            delta_effort = getattr(msg, "effort_delta", None) if mid_conversation_effort else None
            if isinstance(msg.content, str):
                text = _sanitize_surrogates(msg.content)
                if text.strip():
                    if delta_effort:
                        result.append({"role": "system", "content": [], "output_config": {"effort": delta_effort}})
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
                    if delta_effort:
                        result.append({"role": "system", "content": [], "output_config": {"effort": delta_effort}})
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
    mid_conversation_effort: bool = False,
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
        key=("anthropic", model_key(model), is_oauth, references, compact, doc_mode, mid_conversation_effort),
        transform=lambda messages: _transform_segment(messages, model, _normalize_tool_call_id),
        convert=lambda messages, _before: _build_messages(
            of_messages(messages), is_oauth=is_oauth, references=references, compact=compact,
            accepts_image="image" in (getattr(model, "input", None) or ["text"]),
            accepts_document=accepts_document, model=model,
            mid_conversation_effort=mid_conversation_effort),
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


def _is_system_effort_turn(message: dict[str, Any]) -> bool:
    return (
        message.get("role") == "system"
        and not message.get("content")
        and isinstance(message.get("output_config"), dict)
    )


def _merge_adjacent_user_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One user message for two that follow each other with no reply between.

    A reply stopped before it said anything is not sent (``context.session_dag.render``),
    so the person's next message follows the one it answered; the API wants
    the roles to alternate. The blocks keep their order; a message holding
    tool results is left as it is. When a mid-conversation ``role: "system"``
    ``output_config`` turn sits between two mergeable user messages, it is
    hoisted ahead of the merged user message (replacing any earlier system
    ``output_config`` turn immediately before the first user message) so roles
    strictly alternate.
    """
    merged: list[dict[str, Any]] = []
    for message in messages:
        previous = merged[-1] if merged else None
        if (previous is not None and previous.get("role") == "user" and message.get("role") == "user"
                and not _has_tool_result(previous) and not _has_tool_result(message)):
            merged[-1] = {**previous, "content": [*previous["content"], *message["content"]]}
            continue
        if (
            message.get("role") == "user"
            and not _has_tool_result(message)
            and previous is not None
            and _is_system_effort_turn(previous)
            and len(merged) >= 2
            and merged[-2].get("role") == "user"
            and not _has_tool_result(merged[-2])
        ):
            sys_msg = merged.pop()
            prev_user = merged.pop()
            if merged and _is_system_effort_turn(merged[-1]):
                merged.pop()
            merged.append(sys_msg)
            merged.append({**prev_user, "content": [*prev_user["content"], *message["content"]]})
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
    _omit_local_key = False
    _is_local, _local_base_url = await asyncio.to_thread(_local_anthropic_base_url, model.provider)
    if _is_local and not api_key:
        # Sentinel prevents the Anthropic SDK from falling back to ANTHROPIC_API_KEY,
        # while extra_headers omits the X-Api-Key header on the wire.
        api_key = "openprogram-local-no-key"
        _omit_local_key = True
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

    is_oauth = (_conn.kind in ("oauth", "device_code", "import")) if _conn else (False if _omit_local_key else _is_oauth_token(api_key))
    base_url = (_conn.base_url if _conn and _conn.base_url else None) \
        or getattr(model, "base_url", None) or getattr(model, "baseUrl", None)
    if _is_local and _local_base_url:
        base_url = _local_base_url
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
    _first_party = _is_first_party_anthropic_url(base_url)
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
    reasoning_enabled = is_reasoning_enabled(opts.reasoning)
    _context_edits_list = _build_context_management_edits(
        model,
        context,
        opts,
        reasoning_enabled=reasoning_enabled,
        is_oauth=is_oauth,
        base_url=base_url,
    )
    _requested_adaptive_effort: str | None = None
    _mid_conv_top_effort: str | None = None
    _mid_conv_deltas: dict[int, str] = {}
    if reasoning_enabled and _supports_adaptive_thinking(model.id):
        from openprogram.models.providers.settings.thinking_spec import translate_reasoning

        _requested_adaptive_effort = translate_reasoning(
            model.provider or "anthropic", model.id, opts.reasoning,
        )
        if isinstance(_requested_adaptive_effort, str) and _requested_adaptive_effort:
            _resolved_top, _resolved_deltas = _resolve_mid_conversation_effort(
                model, list(context.messages), _requested_adaptive_effort,
            )
            if supports_mid_conversation_effort(model, is_oauth=is_oauth, base_url=base_url):
                _mid_conv_top_effort, _mid_conv_deltas = _resolved_top, _resolved_deltas
            elif _is_current_turn_effort_switch(list(context.messages), _resolved_deltas):
                # OAuth, custom base_url, or a model that previously rejected
                # the beta with HTTP 400: announce effort_switch only on the
                # initial request of the turn whose effort changed (never on
                # later tool rounds or unchanged subsequent turns).
                from openprogram.models.providers.usage_port import expect_break as _expect_break
                _expect_break(opts.session_id, "effort_switch")

    async def _assemble_request(
        *,
        use_mid_conv_effort: bool,
        use_context_edits: bool,
    ) -> tuple[Any, bool, dict[str, Any]]:
        mid_conv = bool(use_mid_conv_effort and _mid_conv_deltas)
        ctx_edits = list(_context_edits_list) if (use_context_edits and _context_edits_list) else []
        req_context = _with_effort_deltas(context, _mid_conv_deltas) if mid_conv else context
        req_client, req_is_oauth = _build_client(
            model, api_key,
            interleaved_thinking=True,
            fast=_fast,
            tool_search=_references,
            compact=_compact_on,
            context_management=bool(ctx_edits),
            code_execution=_ptc_on,
            mcp_client=bool(_mcp_servers),
            files_api=_files_api_on,
            structured_output=opts.response_format is not None,
            mid_conversation_output_config=mid_conv,
            options_headers=_merged_headers or None,
            is_oauth_override=is_oauth,
            base_url_override=base_url,
            omit_api_key=_omit_local_key,
        )

        messages, transformed_context = _request_messages(
            model, req_context, is_oauth=req_is_oauth, cache_control=cache_control,
            references=_references, compact=_compact_on,
            mid_conversation_effort=mid_conv)
        if _files_api_on:
            _attach_anthropic_files(messages, _files_raw)
        tools = _build_tools(
            transformed_context, is_oauth=req_is_oauth, model=model,
            strict=_anthropic_strict_on(model, req_is_oauth),
        )
        system = _build_system(transformed_context, is_oauth=req_is_oauth, cache_control=cache_control)
        _cap_breakpoints(system, tools, messages)

        max_tokens = opts.max_tokens if opts.max_tokens is not None else (model.max_tokens or 4096)

        req_params: dict[str, Any] = {
            # Strip the [1m] opt-in suffix — it's our marker, not a real id; the
            # 1M upgrade rides on the context-1m beta header set in _build_client.
            "model": _strip_1m(model.id),
            "messages": messages,
            "max_tokens": max_tokens,
            # Note: "stream": True is NOT passed to client.messages.stream() — the method itself streams
        }
        if _omit_local_key:
            req_params["extra_headers"] = {"X-Api-Key": _sdk().Omit()}

        if _fast:
            # SDK 不认识 speed 这个字段，走 extra_body 直入请求体。
            req_params.setdefault("extra_body", {})["speed"] = "fast"

        all_edits: list[dict[str, Any]] = list(ctx_edits)
        if _compact_on:
            compact_edit: dict[str, Any] = {"type": "compact_20260112"}
            if opts.get("compact_trigger"):
                compact_edit["trigger"] = opts.get("compact_trigger")
            if opts.get("pause_after_compaction") is not None:
                compact_edit["pause_after_compaction"] = bool(opts.get("pause_after_compaction"))
            all_edits.append(compact_edit)
        if all_edits:
            req_params.setdefault("extra_body", {})["context_management"] = {"edits": all_edits}

        if system:
            req_params["system"] = system

        if _ptc_on and not any(t.get("name") == "code_execution" for t in (tools or [])):
            tools = [*(tools or []), {"type": "code_execution_20250825", "name": "code_execution"}]
        if _ptc_on and isinstance(opts.get("container_id"), str) and opts.get("container_id", "").strip():
            req_params.setdefault("extra_body", {})["container"] = str(opts.get("container_id")).strip()
        if _mcp_servers:
            req_params.setdefault("extra_body", {})["mcp_servers"] = _mcp_servers

        if opts.get("web_search"):
            tools = [*(tools or []), dict(_WEB_SEARCH_TOOL)]

        if tools:
            req_params["tools"] = tools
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
                req_params["tool_choice"] = anthropic_choice

        # Temperature is incompatible with extended thinking and newer Claude models
        if opts.temperature is not None and not reasoning_enabled and not claude_sampling_refused(model.id):
            req_params["temperature"] = opts.temperature
        if opts.get("stop") and "api.x.ai" not in str(model.base_url or ""):
            # xAI's Messages API refuses any stop_sequences, as its chat API does
            req_params["stop_sequences"] = list(opts.stop)

        # Thinking configuration — reads from thinking.json via thinking_spec
        if reasoning_enabled:
            from openprogram.models.providers.settings.thinking_spec import (
                get_thinking_spec, thinks_on_its_own,
            )
            if _supports_adaptive_thinking(model.id):
                effort = _mid_conv_top_effort if mid_conv else _requested_adaptive_effort
                req_params["thinking"] = {"type": "adaptive"}
                req_params["output_config"] = {"effort": effort}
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
                req_params["max_tokens"] = eff_max
                if eff_budget > 0:
                    req_params["thinking"] = {"type": "enabled", "budget_tokens": eff_budget}
        elif (
            _first_party
            and (model.provider or "anthropic") == "anthropic"
            and getattr(model, "reasoning", False)
            and str(opts.reasoning or "").strip().lower() in ("off", "none")
        ):
            off_type = claude_disabled_thinking_type(model.id)
            if off_type:
                req_params["thinking"] = {"type": off_type}

        if opts.response_format is not None:
            req_params.setdefault("output_config", {})["format"] = {
                "type": "json_schema",
                "schema": opts.response_format.schema,
            }

        # Apply on_payload callback (mirrors TS: const nextParams = await options?.onPayload?.(params, model))
        if opts.get("on_payload"):
            req_params = await apply_on_payload(opts["on_payload"], req_params, model)

        return req_client, req_is_oauth, req_params

    _mid_conv_active = bool(_mid_conv_deltas)
    _context_edits_active = bool(_context_edits_list)
    _tentative_generic: str | None = None
    _ctx_confirmed_refused = False
    _mid_confirmed_refused = False
    _effort_break_announced = False
    client, is_oauth, params = await _assemble_request(
        use_mid_conv_effort=_mid_conv_active,
        use_context_edits=_context_edits_active,
    )

    def _commit_tentative_refusals() -> None:
        nonlocal _tentative_generic, _ctx_confirmed_refused, _mid_confirmed_refused
        if _tentative_generic in ("ctx", "both") and not _ctx_confirmed_refused:
            _note_context_editing_refused(model, base_url)
            _ctx_confirmed_refused = True
        if _tentative_generic in ("mid", "both") and not _mid_confirmed_refused:
            _note_mid_conversation_effort_refused(model, base_url)
            _mid_confirmed_refused = True
        _tentative_generic = None

    # Track partial state
    partial = AssistantMessage.empty(model)
    content_blocks: list[Any] = []
    block_index_map: dict[int, int] = {}  # anthropic index → content_blocks index
    tool_arg_buffers: dict[int, str] = {}
    server_arg_buffers: dict[int, str] = {}
    # Whether the reply said it was over: ``message_stop``, or a stop reason
    # for a compatible server that never sends one.
    ended = False
    open_text_cb_idx: int | None = None
    open_thinking_cb_idx: int | None = None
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
    accumulated_usage = Usage()
    continuations_used = 0
    base_messages: list[dict[str, Any]] | None = None
    beta_retries = 0

    _signal = getattr(opts, "signal", None)

    def _cancelled() -> bool:
        f = getattr(_signal, "is_set", None)
        return bool(_signal is not None and callable(f) and f())

    from ...recording.capture import ANTHROPIC, capture_request, reopen_slot
    capture_request(model, params, wire=ANTHROPIC)

    def _resume(next_params: dict[str, Any]) -> bool:
        from ...streaming.budget import provider_retry_attempts
        # A governed reservation pays for one request.
        if _cancelled() or provider_retry_attempts(2) == 1:
            return False
        capture_request(model, next_params, wire=ANTHROPIC)
        return True

    yield EventStart(type="start", partial=partial)

    while True:
        yielded_content = False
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
                        if block.type == "text" and open_text_cb_idx is not None:
                            cb_idx = open_text_cb_idx
                            block_index_map[ant_idx] = cb_idx
                            yielded_content = True
                            continue
                        if block.type != "text" and open_text_cb_idx is not None:
                            prev_txt = content_blocks[open_text_cb_idx]
                            yield EventTextEnd(
                                type="text_end",
                                content_index=open_text_cb_idx,
                                content=prev_txt.text if isinstance(prev_txt, TextContent) else "",
                                partial=partial,
                            )
                            open_text_cb_idx = None
                        cb_idx = len(content_blocks)
                        block_index_map[ant_idx] = cb_idx

                        if block.type == "text":
                            content_blocks.append(TextContent(type="text", text=""))
                            open_text_cb_idx = cb_idx
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yielded_content = True
                            yield EventTextStart(type="text_start", content_index=cb_idx, partial=partial)

                        elif block.type == "compaction":
                            initial_compact = _sanitize_surrogates(str(getattr(block, "content", "") or ""))
                            content_blocks.append(CompactionContent(type="compaction", content=initial_compact))
                            partial = partial.model_copy(update={"content": list(content_blocks)})

                        elif block.type == "thinking":
                            content_blocks.append(ThinkingContent(type="thinking", thinking=""))
                            open_thinking_cb_idx = cb_idx
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yielded_content = True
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
                            yielded_content = True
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
                            yielded_content = True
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
                            yielded_content = True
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
                                yielded_content = True
                                yield EventServerToolStart(type="servertool_start", content_index=target, partial=partial)
                            results, status = _web_search_results(raw_result.get("content"))
                            content_blocks[target] = content_blocks[target].model_copy(update={
                                "results": results, "status": status, "raw": raw_result,
                            })
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yielded_content = True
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
                                yielded_content = True
                                yield EventServerToolStart(type="servertool_start", content_index=target, partial=partial)
                            content_blocks[target] = content_blocks[target].model_copy(update={
                                "status": "completed", "raw": raw_result,
                            })
                            partial = partial.model_copy(update={"content": list(content_blocks)})
                            yielded_content = True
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
                                yielded_content = True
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
                                yielded_content = True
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
                                yielded_content = True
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
                            if open_text_cb_idx == cb_idx:
                                open_text_cb_idx = None
                            yield EventTextEnd(type="text_end", content_index=cb_idx, content=blk.text, partial=partial)
                        elif isinstance(blk, ThinkingContent):
                            if open_thinking_cb_idx == cb_idx:
                                open_thinking_cb_idx = None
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
                        cm_resp = getattr(final_msg, "context_management", None)
                        applied_edits = (
                            cm_resp.get("applied_edits")
                            if isinstance(cm_resp, dict)
                            else getattr(cm_resp, "applied_edits", None)
                        )
                        if applied_edits:
                            _log.debug(
                                "Anthropic context_management applied_edits for %s: %s",
                                model.id,
                                applied_edits,
                            )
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
                if continuations_used > 0:
                    usage = _partial_recovery_mod().accumulate_usage(accumulated_usage, usage)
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
                _commit_tentative_refusals()
                if stop_reason in ("error", "aborted"):
                    yield EventError(type="error", reason=stop_reason, error=final)
                else:
                    yield EventDone(type="done", reason=stop_reason, message=final)
                return

        except Exception as e:
            if yielded_content:
                _commit_tentative_refusals()
            if not yielded_content and not _cancelled() and beta_retries < 3 and (
                _context_edits_active or _mid_conv_active or _tentative_generic in ("ctx", "mid")
            ):
                err_text = _extract_400_text(e, model.provider)
                if err_text is not None:
                    ctx_specific = bool(_CONTEXT_EDITS_SPECIFIC_RE.search(err_text))
                    mid_specific = bool(_MID_CONV_EFFORT_SPECIFIC_RE.search(err_text))
                    beta_generic = bool(_BETA_GENERIC_400_RE.search(err_text))

                    retry_reason: str | None = None
                    if ctx_specific and _context_edits_active and not _ctx_confirmed_refused:
                        _note_context_editing_refused(model, base_url)
                        _ctx_confirmed_refused = True
                        _context_edits_active = False
                        if _tentative_generic == "mid":
                            _mid_conv_active = bool(_mid_conv_deltas) and not _mid_confirmed_refused
                        if _tentative_generic in ("ctx", "mid"):
                            _tentative_generic = None
                        retry_reason = "context_management edits rejected with HTTP 400"
                    elif mid_specific and _mid_conv_active and not _mid_confirmed_refused:
                        _note_mid_conversation_effort_refused(model, base_url)
                        _mid_confirmed_refused = True
                        if not _effort_break_announced:
                            from openprogram.models.providers.usage_port import expect_break as _expect_break
                            _expect_break(opts.session_id, "effort_switch")
                            _effort_break_announced = True
                        _mid_conv_active = False
                        if _tentative_generic == "ctx":
                            _context_edits_active = bool(_context_edits_list) and not _ctx_confirmed_refused
                        if _tentative_generic in ("ctx", "mid"):
                            _tentative_generic = None
                        retry_reason = "mid-conversation output_config rejected with HTTP 400"
                    elif beta_generic and not ctx_specific and not mid_specific:
                        if _tentative_generic is None:
                            if _context_edits_active:
                                _tentative_generic = "ctx"
                                _context_edits_active = False
                                retry_reason = "generic beta/schema HTTP 400; retrying without context edits"
                            elif _mid_conv_active:
                                _tentative_generic = "mid"
                                _mid_conv_active = False
                                if not _effort_break_announced:
                                    from openprogram.models.providers.usage_port import expect_break as _expect_break
                                    _expect_break(opts.session_id, "effort_switch")
                                    _effort_break_announced = True
                                retry_reason = "generic beta/schema HTTP 400; retrying without mid-conversation effort"
                        elif _tentative_generic == "ctx" and _mid_conv_active:
                            # Dropping context edits alone did not resolve the 400:
                            # restore context edits and probe dropping mid-conversation effort instead.
                            _tentative_generic = "mid"
                            _context_edits_active = not _ctx_confirmed_refused
                            _mid_conv_active = False
                            if not _effort_break_announced:
                                from openprogram.models.providers.usage_port import expect_break as _expect_break
                                _expect_break(opts.session_id, "effort_switch")
                                _effort_break_announced = True
                            retry_reason = "generic HTTP 400 persisted without context edits; retrying without mid-conversation effort"
                        elif _tentative_generic == "mid" and _context_edits_active:
                            _tentative_generic = "both"
                            _context_edits_active = False
                            _mid_conv_active = False
                            retry_reason = "generic HTTP 400 persisted; retrying without context edits or mid-conversation effort"

                    if retry_reason is not None:
                        beta_retries += 1
                        _log.info("Anthropic %s for %s", retry_reason, model.id)
                        partial = AssistantMessage.empty(model)
                        content_blocks.clear()
                        block_index_map.clear()
                        tool_arg_buffers.clear()
                        server_arg_buffers.clear()
                        open_text_cb_idx = None
                        open_thinking_cb_idx = None
                        ended = False
                        reopen_slot()
                        client, is_oauth, params = await _assemble_request(
                            use_mid_conv_effort=_mid_conv_active,
                            use_context_edits=_context_edits_active,
                        )
                        capture_request(model, params, wire=ANTHROPIC)
                        continue
            if partial_recovery_on and not _cancelled():
                pr = _partial_recovery_mod()
                failure_check = _reported_error(e, model.provider)
                max_cont = pr.max_continuations(opts)
                if (
                    continuations_used < max_cont
                    and pr.is_recoverable_partial_failure(failure_check)
                ):
                    partial_text = pr.extract_continuable_text(
                        content_blocks, min_chars=pr.min_partial_chars(opts),
                    )
                    if partial_text is not None:
                        if open_thinking_cb_idx is not None:
                            prev_think = content_blocks[open_thinking_cb_idx]
                            yield EventThinkingEnd(
                                type="thinking_end",
                                content_index=open_thinking_cb_idx,
                                content=prev_think.thinking if isinstance(prev_think, ThinkingContent) else "",
                                partial=partial,
                            )
                            open_thinking_cb_idx = None
                        accumulated_usage = pr.accumulate_usage(accumulated_usage, partial.usage)
                        partial = partial.model_copy(update={"usage": Usage()})
                        continuations_used += 1
                        if base_messages is None:
                            base_messages = list(params["messages"])
                        params = {
                            **params,
                            "messages": [
                                *base_messages,
                                {"role": "assistant", "content": [{"type": "text", "text": partial_text}]},
                                {"role": "user", "content": [{"type": "text", "text": pr.CONTINUATION_USER_PROMPT}]},
                            ],
                        }
                        block_index_map.clear()
                        tool_arg_buffers.clear()
                        server_arg_buffers.clear()
                        ended = False
                        _log.info(
                            "Anthropic partial recovery continuation %d/%d after %s (%d chars preserved)",
                            continuations_used, max_cont, type(e).__name__, len(partial_text),
                        )
                        capture_request(model, params, wire=ANTHROPIC)
                        continue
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
            return
