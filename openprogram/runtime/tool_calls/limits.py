"""What narrows the calls of a turn beyond their permission.

A loaded skill may name the only tools its work uses (``allowed-tools``), and
a sub-agent runs inside an envelope: tools it may use, and a budget of calls,
tokens, time and money. Both hold for every call the turn makes, so they are
checked on the host's side of a call and not by whoever makes it.
"""
from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from openprogram.models.providers.types import ToolCall
from openprogram.runtime.permissions import refusal
from openprogram.runtime.permissions.tool_profiles import READ_ONLY_TOOLS

_log = logging.getLogger(__name__)


def reads_only(tool: Any, args: Any) -> bool:
    """Whether ``tool`` called with ``args`` changes nothing, so it may run beside other reads."""
    if tool is None:
        return False
    said = _profile_says("reads_only", tool, args)
    return said if said is not None else (getattr(tool, "name", "") or "") in READ_ONLY_TOOLS


def runs_beside_others(tool: Any, args: Any) -> bool:
    """Whether a call may run at the same time as others of its message: a read, or a lookup its tool declares."""
    return reads_only(tool, args) or (
        tool is not None and bool(_profile_says("runs_beside_others", tool, args)))


def _profile_says(question: str, tool: Any, args: Any) -> bool | None:
    """The tool's own answer to a yes-or-no ``question`` of its profile, or ``None`` when it has none."""
    name = getattr(tool, "name", "") or ""
    try:
        from openprogram.runtime.permissions import tool_profiles

        # A tool can be replaced under a read-only name. Explicit write
        # declarations take precedence over both kinds of parallelism.
        if "write" in (getattr(tool, "_path_params", None) or {}).values():
            return False
        profile = tool_profiles.profile(name)
        arg_map = args if isinstance(args, dict) else {}
        if profile is not None:
            if profile.file_changes is not None:
                return False
            if profile.written_paths is not None and profile.written_paths(arg_map):
                return False
        ask = getattr(profile, question, None)
        if ask is not None:
            return bool(ask(arg_map))
    except Exception:
        _log.debug("%s check failed for tool %s", question, name, exc_info=True)
        return False
    return None


def resolve_current_session_id() -> str | None:
    """The session a skill's tool list is kept under: loading a skill, checking a call and clearing it agree."""
    with contextlib.suppress(Exception):
        from openprogram.models.usage.context import current_usage_context

        sid = str(current_usage_context().session_id or "").strip()
        if sid:
            return sid
    with contextlib.suppress(Exception):
        from openprogram.runtime.permissions import session_facts

        sid = str(session_facts.facts().current_session_id() or "").strip()
        return sid or None
    return None


def _envelope() -> Any:
    """The envelope of the sub-agent this code runs in, if it runs in one."""
    from openprogram.runtime.execution.run_control import get_current_execution_id
    from openprogram.state.subagent_envelope import current_subagent_envelope, get_envelope_tracker

    tracker = current_subagent_envelope()
    if tracker is None:
        execution_id = get_current_execution_id()
        if execution_id:
            tracker = get_envelope_tracker(str(execution_id))
    return tracker


def _canonical_name(tool: Any) -> str | None:
    return str(getattr(tool, "name", "") or "").strip() if tool is not None else None


def _outside_skill(
    tool: Any,
    tool_call: ToolCall,
    runs: str | Sequence[str] | None = None,
    *,
    args: Any = None,
    outer_allows: bool = True,
) -> str | None:
    from openprogram.runtime.permissions import tool_profiles
    from openprogram.runtime.security.taint import check_active_skill_tool_allowed

    raw_args = args if isinstance(args, Mapping) else (
        tool_call.arguments if isinstance(tool_call.arguments, Mapping) else {}
    )
    eff_args: dict[str, Any] = dict(raw_args)
    if runs and not outer_allows:
        unwrapped = tool_profiles.unwrap_proxy(tool_call.name, eff_args)
        if unwrapped is not None and isinstance(unwrapped[2], Mapping):
            eff_args = dict(unwrapped[2])
    return check_active_skill_tool_allowed(
        resolve_current_session_id(),
        tool_call.name,
        canonical_name=_canonical_name(tool),
        runs=runs,
        args=eff_args,
        outer_allows=outer_allows,
    )


def hold_to_limits(
    tool: Any,
    tool_call: ToolCall,
    args: Any,
    *,
    checked: bool,
    runs: str | Sequence[str] | None = None,
    outer_allows: bool = True,
) -> None:
    """Refuse a call the active skill or the envelope leaves out; count the rest against the envelope.

    ``checked`` says ``args`` passed the tool's schema: only then can they
    show that a call reads and nothing more. ``runs`` is the tool this call
    runs: both names are looked up, and it stays one call. When ``outer_allows``
    is False (generic proxy such as ``tool_search(call=...)``), the outer
    proxy's presence on an allowlist cannot authorize ``runs``.
    """
    why = _outside_skill(tool, tool_call, runs, args=args, outer_allows=outer_allows)
    if why is not None:
        raise refusal.hook(tool_call.name, tool_call.arguments, why, hook_name="skill_allowed_tools")
    envelope = _envelope()
    if envelope is None:
        return
    name = _canonical_name(tool)
    why = envelope.check_tool_allowed(
        tool_call.name,
        canonical_name=name,
        runs=runs,
        is_known_read_only=checked and reads_only(tool, args),
        outer_allows=outer_allows,
    )
    if why is None:
        why = envelope.try_consume_tool_call(name or tool_call.name)
    if why is not None:
        raise refusal.hook(tool_call.name, tool_call.arguments, why, hook_name="subagent_envelope")


def leaves_read_uncounted(tool: Any, tool_call: ToolCall) -> bool:
    """Whether skill and envelope let this read through and keep no count it would be missing from."""
    from openprogram.runtime.permissions import tool_profiles

    if tool is not None and tool_profiles.named_call(tool.name, tool_call.arguments) is not None:
        return False
    if _outside_skill(tool, tool_call) is not None:
        return False
    envelope = _envelope()
    if envelope is None:
        return True
    return (
        envelope.check_tool_allowed(
            tool_call.name, canonical_name=_canonical_name(tool), is_known_read_only=True,
        ) is None
        and envelope.check_budget() is None
        and getattr(envelope.envelope, "max_tool_calls", None) is None
    )


def wants_approval(tool: Any, args: Any) -> bool:
    """Whether the tool itself asks for approval of this call, by a flag or by looking at ``args``."""
    for attribute in ("_requires_approval", "requires_approval"):
        policy = getattr(tool, attribute, None)
        if callable(policy):
            answer = policy(**args) if isinstance(args, dict) else policy(args)
            policy = answer[0] if isinstance(answer, tuple) and answer else answer
        if policy:
            return True
    return False


def refused_unasked(tool: Any, request: Any, call_id: str, args: Any) -> refusal.Refusal | None:
    """What keeps a call from running when nobody can be asked about it, or ``None`` when it may run.

    For a call made by code, or a read started before its message has ended.
    Permission must already be ``allow``, and the tool must not show the user
    a question of its own.
    """
    from openprogram.runtime.permissions.policy import permission_decision

    decision = permission_decision(tool, request, args)
    if decision.refusal is not None:
        return decision.refusal
    if decision.outcome != "allow":
        return refusal.code_cannot_ask(
            tool.name, args, layer=decision.layer, code=decision.code,
            needs="Auto review" if decision.outcome == "auto" else "the user's approval",
        )
    manifest = getattr(tool, "_interaction_manifest", None)
    if callable(manifest) and manifest(call_id, args) is not None:
        return refusal.code_cannot_ask(
            tool.name, args, layer="mode", code="NEEDS_ANSWER", needs="an answer from the user",
        )
    return None
