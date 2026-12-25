"""Bidirectional Claude-Code JSON hook protocol helpers.

Supports structured JSON directives returned on hook stdout (command hooks) or
response bodies (HTTP hooks):

- ``decision`` / ``hookSpecificOutput.permissionDecision``:
  ``"allow" | "deny" | "ask" | "continue"``
- ``updatedInput`` / ``hookSpecificOutput.updatedInput``: rewritten tool inputs (<= 64 KiB JSON)
- ``additionalContext`` / ``hookSpecificOutput.additionalContext``: extra context injected on tool result
- ``systemMessage``: supervisor/system guidance injected alongside the result
- ``continue`` (bool) & ``stopReason``: halt loop/tool cleanly when ``False``
- ``suppressOutput`` (bool): mask normal tool output when ``True``
- ``hookSpecificOutput.updatedToolOutput`` (``updatedMCPToolOutput``): after a tool ran, the
  text the model reads instead of its result
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import threading
from typing import Any, Literal, Sequence

_log = logging.getLogger(__name__)

MAX_UPDATED_INPUT_BYTES = 64 * 1024
MAX_HOOK_CONTEXT_CHARS = 16_000

_DIRECTIVE_LOCK = threading.Lock()
_METADATA_KEY = "_hook_directives"

_DECISION_PRECEDENCE: dict[str, int] = {
    "continue": 0,
    "allow": 1,
    "ask": 2,
    "deny": 3,
}


@dataclass(frozen=True)
class HookDirective:
    """Normalized bidirectional hook directive emitted by one hook invocation."""

    decision: Literal["allow", "deny", "ask", "continue"] = "continue"
    reason: str | None = None
    updated_input: dict[str, Any] | None = None
    additional_context: str | None = None
    system_message: str | None = None
    continue_run: bool = True
    stop_reason: str | None = None
    suppress_output: bool = False
    hook_name: str = ""
    updated_output: str | None = None


def _output_text(raw: Any) -> str | None:
    """A replaced tool result as text: a string, content blocks, or a command's ``stdout`` and ``stderr``."""
    if raw is None or isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        blocks = [block for block in raw if isinstance(block, dict) and isinstance(block.get("text"), str)]
        if len(blocks) == len(raw):
            return "\n".join(block["text"] for block in blocks)
    if isinstance(raw, dict) and isinstance(raw.get("stdout"), str):
        return "\n".join(part for part in (raw["stdout"], raw.get("stderr")) if isinstance(part, str) and part)
    return json.dumps(raw, ensure_ascii=False)


def _bounded_str(raw: Any, limit: int = MAX_HOOK_CONTEXT_CHARS) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = raw.strip()
    if not clean:
        return None
    if len(clean) > limit:
        return clean[:limit] + "\n...(truncated)"
    return clean


def _safe_updated_input(raw: Any, *, hook_name: str = "") -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        _log.warning("hook %s returned non-dict updatedInput; ignored", hook_name or "<unknown>")
        return None
    try:
        serialized = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        _log.warning("hook %s returned unserializable updatedInput; ignored", hook_name or "<unknown>")
        return None
    if len(serialized) > MAX_UPDATED_INPUT_BYTES:
        _log.warning(
            "hook %s updatedInput exceeded %d bytes (%d bytes); ignored",
            hook_name or "<unknown>",
            MAX_UPDATED_INPUT_BYTES,
            len(serialized),
        )
        return None
    return dict(raw)


def parse_hook_json_output(raw: str, *, hook_name: str = "") -> HookDirective | None:
    """Parse structured JSON hook output; returns ``None`` when non-JSON or empty."""
    text = str(raw or "").strip()
    if not text or not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    specific = data.get("hookSpecificOutput")
    specific_dict = specific if isinstance(specific, dict) else {}

    decision: Literal["allow", "deny", "ask", "continue"] = "continue"
    raw_perm = str(specific_dict.get("permissionDecision") or "").strip().lower()
    raw_dec = str(data.get("decision") or "").strip().lower()
    if raw_perm in {"allow", "deny", "ask"}:
        decision = raw_perm  # type: ignore[assignment]
    elif raw_dec in {"block", "deny"} or data.get("ok") is False:
        decision = "deny"
    elif raw_dec == "allow" or data.get("ok") is True:
        decision = "allow"
    elif raw_dec == "ask":
        decision = "ask"

    reason = _bounded_str(
        specific_dict.get("permissionDecisionReason") or data.get("reason"),
        limit=2000,
    )
    if decision == "deny" and reason is None:
        reason = "denied by hook"

    raw_updated = (
        specific_dict.get("updatedInput")
        if "updatedInput" in specific_dict
        else data.get("updatedInput")
    )
    updated_input = _safe_updated_input(raw_updated, hook_name=hook_name)

    ctx_parts = [
        part
        for part in (
            _bounded_str(data.get("additionalContext")),
            _bounded_str(specific_dict.get("additionalContext")),
        )
        if part
    ]
    additional_context = _bounded_str("\n\n".join(dict.fromkeys(ctx_parts))) if ctx_parts else None
    system_message = _bounded_str(data.get("systemMessage"))

    continue_run = True
    if data.get("continue") is False:
        continue_run = False
    stop_reason = _bounded_str(data.get("stopReason"), limit=2000)
    suppress_output = bool(data.get("suppressOutput") is True)
    updated_output = _output_text(
        specific_dict.get("updatedToolOutput", specific_dict.get("updatedMCPToolOutput")))

    return HookDirective(
        decision=decision,
        reason=reason,
        updated_input=updated_input,
        additional_context=additional_context,
        system_message=system_message,
        continue_run=continue_run,
        stop_reason=stop_reason,
        suppress_output=suppress_output,
        hook_name=str(hook_name or ""),
        updated_output=updated_output,
    )


def record_hook_directive(ev: Any, directive: HookDirective) -> None:
    """Attach a parsed :class:`HookDirective` onto an event's metadata."""
    meta = getattr(ev, "metadata", None)
    if not isinstance(meta, dict):
        return
    with _DIRECTIVE_LOCK:
        bucket = meta.setdefault(_METADATA_KEY, [])
        if isinstance(bucket, list):
            bucket.append(directive)


def get_hook_directives(ev: Any) -> list[HookDirective]:
    """Return recorded :class:`HookDirective` instances on ``ev``."""
    meta = getattr(ev, "metadata", None)
    if not isinstance(meta, dict):
        return []
    with _DIRECTIVE_LOCK:
        raw = meta.get(_METADATA_KEY)
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, HookDirective)]


def merge_hook_directives(directives: Sequence[HookDirective]) -> HookDirective:
    """Merge multiple hook directives deterministically with strict safety precedence."""
    if not directives:
        return HookDirective()

    best_decision: Literal["allow", "deny", "ask", "continue"] = "continue"
    reasons: list[str] = []
    merged_input: dict[str, Any] = {}
    has_updated_input = False
    add_contexts: list[str] = []
    sys_msgs: list[str] = []
    continue_run = True
    stop_reason: str | None = None
    suppress_output = False
    names: list[str] = []

    for d in directives:
        if _DECISION_PRECEDENCE[d.decision] > _DECISION_PRECEDENCE[best_decision]:
            best_decision = d.decision
        if d.reason:
            reasons.append(d.reason)
        if isinstance(d.updated_input, dict):
            has_updated_input = True
            merged_input.update(d.updated_input)
        if d.additional_context:
            add_contexts.append(d.additional_context)
        if d.system_message:
            sys_msgs.append(d.system_message)
        if not d.continue_run:
            continue_run = False
            if stop_reason is None and d.stop_reason:
                stop_reason = d.stop_reason
        if d.suppress_output:
            suppress_output = True
        if d.hook_name:
            names.append(d.hook_name)

    safe_input = _safe_updated_input(merged_input, hook_name=", ".join(names)) if has_updated_input else None
    merged_reason = "; ".join(dict.fromkeys(reasons)) if reasons else None
    merged_ctx = _bounded_str("\n\n".join(add_contexts)) if add_contexts else None
    merged_sys = _bounded_str("\n\n".join(sys_msgs)) if sys_msgs else None

    return HookDirective(
        decision=best_decision,
        reason=merged_reason,
        updated_input=safe_input,
        additional_context=merged_ctx,
        system_message=merged_sys,
        continue_run=continue_run,
        stop_reason=stop_reason,
        suppress_output=suppress_output,
        hook_name=", ".join(dict.fromkeys(names)),
        updated_output=next((d.updated_output for d in reversed(directives) if d.updated_output is not None), None),
    )


__all__ = [
    "HookDirective",
    "MAX_HOOK_CONTEXT_CHARS",
    "MAX_UPDATED_INPUT_BYTES",
    "get_hook_directives",
    "merge_hook_directives",
    "parse_hook_json_output",
    "record_hook_directive",
]
