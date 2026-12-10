"""tool.before gate — a thin shell over the bus's gate dispatch.

``register_tool_gate`` / ``decide_tool_gate`` / ``ToolGateDenied`` keep
their public signatures (agent_loop calls them);
internally they are the ``tool.before`` slot of ``EventBus.subscribe_gate``
/ ``emit_gate``. Semantics unchanged:

* gates must be fast — this is the synchronous hot path; no LLM calls, no
  slow IO (docs/reference/design/proactive/execution-model.html §2).
* every gate is asked; any deny reason blocks the tool, reasons merge.
* a raising gate is fail-open (stderr).
* subagents are covered too: the ask sits outside the permission_mode
  approval wrapper, so ``permission_mode="bypass"`` cannot turn it off.
"""
from __future__ import annotations

from typing import Callable

from openprogram.runtime.events.bus import Event, get_event_bus

# gate 函数：拿到 tool.before 事件，返回 None（放行）或 deny 理由字符串。
ToolGate = Callable[[Event], "str | None"]


class ToolGateDenied(Exception):
    """Raised by a plugin's gate handler to deny the event with this reason."""


def register_tool_gate(
    gate: ToolGate,
    *,
    name: str | None = None,
    fail_closed: bool = False,
) -> Callable[[], None]:
    """Register a ``tool.before`` gate on the process bus. Returns an
    unregister function."""
    return get_event_bus().subscribe_gate(
        "tool.before", gate, name=name, fail_closed=fail_closed,
    )


def decide_tool_gate_detail(event: Event) -> tuple[str | None, str | None]:
    """Ask every gate; return ``(merged_reason, merged_hook_names)`` or ``(None, None)``."""
    outcome = get_event_bus().emit_gate(event)
    if outcome.allowed:
        return None, None
    sources = ", ".join(s for s in outcome.sources if s)
    return "; ".join(outcome.reasons), (sources or None)


async def decide_tool_gate_detail_async(
    event: Event,
    *,
    timeout_s: float | None = None,
) -> tuple[str | None, str | None]:
    """Asynchronous variant of :func:`decide_tool_gate_detail`."""
    outcome = await get_event_bus().emit_gate_async(event, timeout_s=timeout_s)
    if outcome.allowed:
        return None, None
    sources = ", ".join(s for s in outcome.sources if s)
    return "; ".join(outcome.reasons), (sources or None)


def decide_tool_gate(event: Event) -> "str | None":
    """Ask every gate; return the merged deny reason, or None to allow."""
    reason, _ = decide_tool_gate_detail(event)
    return reason
