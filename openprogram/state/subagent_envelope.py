"""Budget-isolated subagent execution envelopes and hierarchical spend rollup."""
from __future__ import annotations

from collections import OrderedDict
import contextlib
import contextvars
from dataclasses import dataclass, fields
import math
import threading
import time
from typing import Any, Callable, Iterator

READ_ONLY_DENIED_TOOLS: frozenset[str] = frozenset({
    "bash",
    "write",
    "edit",
    "multi_edit",
    "apply_patch",
    "delete",
    "execute_code",
    "ptc_execute",
    "worktree_merge",
    "terminal_use",
    "write_stdin",
    "project_preview",
    "worktree_create",
    "worktree_discard",
    "worktree_keep",
    "notebook_edit",
    "translate_document",
    "self_update",
    "plugin",
    "skill",
    "resource",
    "framework",
    "chat_send",
    "send_file",
    "always_on_schedule",
    "always_on_preference",
    "always_on_report",
    "create_goal",
    "update_goal",
    "computer_use",
    "send_message",
    "close_agent",
    "archive_agent",
    "agent",
    "pr_review",
    "pr_reply_thread",
    "lsp_rename",
})

READ_ONLY_ALLOWED_TOOLS: frozenset[str] = frozenset({
    "read",
    "glob",
    "grep",
    "list",
    "repo_code_graph",
    "lsp_definition",
    "lsp_references",
    "lsp_diagnostics",
    "lsp_hover",
    "lsp_symbols",
    "lsp_call_hierarchy",
    "lsp_implementation",
    "pr_list",
    "pr_read",
    "pr_diff",
    "pr_checks",
    "dependency_docs",
    "semble_search",
    "semble_find_related",
    "list_agents",
    "read_conversation",
    "search_knowledge",
    "list_jobs",
    "job_output",
    "wait_agents",
    "web_search",
    "web_fetch",
    "tool_search",
})

_MAX_TRACKERS = 512
_TRACKER_LOCK = threading.Lock()
_TRACKERS: OrderedDict[str, "SubagentEnvelopeTracker"] = OrderedDict()
_ACTIVE_ENVELOPE: contextvars.ContextVar["SubagentEnvelopeTracker | None"] = contextvars.ContextVar(
    "active_subagent_envelope",
    default=None,
)


def _norm_tools(raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)):
        items = [s.strip().lower() for s in str(raw).split(",") if s.strip()]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(s).strip().lower() for s in raw if str(s).strip()]
    else:
        raise ValueError("tool filter list must be a list or tuple of tool names")
    return tuple(dict.fromkeys(items))


def _pos_float(raw: Any, name: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be a positive number, not bool")
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{name} must be finite and > 0")
    return val


def _pos_int(raw: Any, name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be a positive integer, not bool")
    val = int(raw)
    if val <= 0:
        raise ValueError(f"{name} must be > 0")
    return val


def _min_opt(a: Any, b: Any) -> Any:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


@dataclass(frozen=True)
class SubagentBudgetEnvelope:
    """Declarative resource and capability limits for a subagent execution."""

    max_cost_usd: float | None = None
    max_tokens: int | None = None
    max_turns: int | None = None
    max_tool_calls: int | None = None
    max_wall_seconds: float | None = None
    allowed_tools: tuple[str, ...] | None = None
    denied_tools: tuple[str, ...] = ()
    read_only: bool = False

    def restricted_fields(self) -> tuple[str, ...]:
        """The explicit restrictions an outside agent could break, including an
        allowed list containing no tools. Not the cost limit: what an outside
        agent spends is unknown, and an unknown cost blocks nothing."""
        return tuple(field.name for field in fields(self)
                     if field.name != "max_cost_usd" and getattr(self, field.name) != field.default)

    @classmethod
    def from_dict(cls, raw: Any) -> "SubagentBudgetEnvelope":
        if not isinstance(raw, dict):
            raise ValueError("budget envelope must be a dict")
        allowed = _norm_tools(raw.get("allowed_tools"))
        denied = _norm_tools(raw.get("denied_tools")) or ()
        return cls(
            max_cost_usd=_pos_float(raw.get("max_cost_usd"), "max_cost_usd"),
            max_tokens=_pos_int(raw.get("max_tokens"), "max_tokens"),
            max_turns=_pos_int(raw.get("max_turns"), "max_turns"),
            max_tool_calls=_pos_int(raw.get("max_tool_calls"), "max_tool_calls"),
            max_wall_seconds=_pos_float(raw.get("max_wall_seconds"), "max_wall_seconds"),
            allowed_tools=allowed,
            denied_tools=denied,
            read_only=bool(raw.get("read_only", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_cost_usd": self.max_cost_usd,
            "max_tokens": self.max_tokens,
            "max_turns": self.max_turns,
            "max_tool_calls": self.max_tool_calls,
            "max_wall_seconds": self.max_wall_seconds,
            "allowed_tools": list(self.allowed_tools) if self.allowed_tools is not None else None,
            "denied_tools": list(self.denied_tools),
            "read_only": self.read_only,
        }


def narrow_envelope(
    parent: SubagentBudgetEnvelope | None,
    child: SubagentBudgetEnvelope | None,
) -> SubagentBudgetEnvelope | None:
    """Monotonically narrow *child* against *parent* so a child cannot escalate limits."""
    if parent is None:
        return child
    if child is None:
        return parent

    if parent.allowed_tools is not None and child.allowed_tools is not None:
        parent_set = set(parent.allowed_tools)
        allowed: tuple[str, ...] | None = tuple(t for t in child.allowed_tools if t in parent_set)
    elif parent.allowed_tools is not None:
        allowed = parent.allowed_tools
    else:
        allowed = child.allowed_tools

    denied = tuple(dict.fromkeys((*parent.denied_tools, *child.denied_tools)))

    return SubagentBudgetEnvelope(
        max_cost_usd=_min_opt(parent.max_cost_usd, child.max_cost_usd),
        max_tokens=_min_opt(parent.max_tokens, child.max_tokens),
        max_turns=_min_opt(parent.max_turns, child.max_turns),
        max_tool_calls=_min_opt(parent.max_tool_calls, child.max_tool_calls),
        max_wall_seconds=_min_opt(parent.max_wall_seconds, child.max_wall_seconds),
        allowed_tools=allowed,
        denied_tools=denied,
        read_only=bool(parent.read_only or child.read_only),
    )


class SubagentEnvelopeTracker:
    """Thread-safe runtime enforcement & usage tracking for one subagent envelope."""

    def __init__(
        self,
        envelope: SubagentBudgetEnvelope,
        *,
        execution_id: str | None = None,
        parent: "SubagentEnvelopeTracker | None" = None,
        workspace_id: str | None = None,
        clock: Any = time.monotonic,
    ) -> None:
        self.envelope = narrow_envelope(parent.envelope, envelope) if parent else envelope
        self.execution_id = str(execution_id or "").strip() or None
        self.parent = parent
        self.workspace_id = str(workspace_id).strip() if isinstance(workspace_id, str) and workspace_id.strip() else None
        self._clock = clock
        # Every mutation of the hierarchy is one check-and-charge operation.
        # Unrelated executions have independent locks.
        self._lock = parent._lock if parent else threading.Lock()
        self._ancestors = (parent, *parent._ancestors) if parent else ()
        self.started_at = float(clock())
        self.turns_used = 0
        self.tool_calls_used = 0
        self.tokens_used = 0
        self.cost_usd_used = 0.0
        self.exhausted_reason: str | None = None
        self.finished = False
        self.lease_generation: int | None = None
        self._authorize: Callable[[str], str | None] | None = None
        self._wall_deadline: float | None = None

    def bind_claim(
        self, *, envelope: SubagentBudgetEnvelope, lease_generation: int,
        authorize: Callable[[str], str | None], turns_used: int,
        tool_calls_used: int, wall_deadline: float | None,
    ) -> None:
        """Attach the durable Job authority to this attempt's local tracker."""
        with self._lock:
            self.envelope = narrow_envelope(self.envelope, envelope)
            self.lease_generation = lease_generation
            self._authorize = authorize
            self.turns_used = max(self.turns_used, turns_used)
            self.tool_calls_used = max(self.tool_calls_used, tool_calls_used)
            self._wall_deadline = wall_deadline

    def mark_finished(self) -> None:
        with self._lock:
            self.finished = True
            self._authorize = None

    def check_tool_allowed(
        self,
        tool_name: str,
        *,
        canonical_name: str | None = None,
        runs: str | tuple[str, ...] | list[str] | None = None,
        is_known_read_only: bool = False,
        outer_allows: bool = True,
    ) -> str | None:
        """Return denial reason if *tool_name* (or resolved alias) is disallowed by this or any parent envelope.

        ``runs`` is the tool (or chained sequence of tools) a call of this one runs:
        the call is denied when any hop is denied, and allowed when any hop is on the
        allow list (unless ``outer_allows=False``, as for a generic proxy like
        ``tool_search(call=...)``, where only the inner ``runs`` hops can satisfy
        ``read_only`` or ``allowed_tools``).
        """
        names: list[str] = []
        raw_clean = str(tool_name or "").strip().lower()
        if raw_clean:
            names.append(raw_clean)
        can_clean = str(canonical_name or "").strip().lower()
        if can_clean and can_clean not in names:
            names.append(can_clean)
        raw_runs = (runs,) if isinstance(runs, str) else tuple(runs or ())
        runs_names: list[str] = []
        for item in raw_runs:
            item_clean = str(item or "").strip().lower()
            if item_clean:
                if item_clean not in runs_names:
                    runs_names.append(item_clean)
                if item_clean not in names:
                    names.append(item_clean)
        if not names:
            return "empty tool name denied by subagent envelope"

        allow_check_names = runs_names if (runs_names and not outer_allows) else names
        shown_name = runs_names[-1] if (runs_names and not outer_allows) else (can_clean or raw_clean)

        env = self.envelope
        if env.read_only:
            for nm in names:
                if nm in READ_ONLY_DENIED_TOOLS:
                    return f"tool {nm!r} is forbidden inside read_only subagent envelope"
            if not is_known_read_only:
                if runs_names and not outer_allows:
                    disallowed = next((nm for nm in runs_names if nm not in READ_ONLY_ALLOWED_TOOLS), None)
                    if disallowed is not None:
                        return f"tool {disallowed!r} is not on read_only allowlist inside subagent envelope"
                elif not any(nm in READ_ONLY_ALLOWED_TOOLS for nm in names):
                    return f"tool {shown_name!r} is not on read_only allowlist inside subagent envelope"
        for nm in names:
            if nm in env.denied_tools:
                return f"tool {nm!r} is explicitly denied by subagent envelope"
        if env.allowed_tools is not None and not any(nm in env.allowed_tools for nm in allow_check_names):
            return f"tool {shown_name!r} is not in subagent envelope allowed_tools"
        if self.parent is not None:
            return self.parent.check_tool_allowed(
                tool_name,
                canonical_name=canonical_name,
                runs=runs,
                is_known_read_only=is_known_read_only,
                outer_allows=outer_allows,
            )
        return None

    def _check_budget_locked(self, ts: float, operation: str | None) -> str | None:
        env = self.envelope
        reason: str | None = None
        if self._wall_deadline is not None and time.time() >= self._wall_deadline:
            reason = "max_wall_seconds exceeded"
        elif env.max_wall_seconds is not None and (ts - self.started_at) >= env.max_wall_seconds:
            reason = f"max_wall_seconds ({env.max_wall_seconds:g}s) exceeded"
        elif operation != "tool" and env.max_turns is not None and self.turns_used >= env.max_turns:
            reason = f"max_turns ({env.max_turns}) reached"
        elif operation != "turn" and env.max_tool_calls is not None and self.tool_calls_used >= env.max_tool_calls:
            reason = f"max_tool_calls ({env.max_tool_calls}) reached"
        elif env.max_tokens is not None and self.tokens_used >= env.max_tokens:
            reason = f"max_tokens ({env.max_tokens}) exceeded"
        elif env.max_cost_usd is not None and self.cost_usd_used >= env.max_cost_usd:
            reason = f"max_cost_usd (${env.max_cost_usd:.4f}) exceeded"
        if reason is not None:
            self.exhausted_reason = reason
            return reason
        return None

    def _consume(self, operation: str | None, now: float | None) -> str | None:
        with self._lock:
            if self.finished:
                return "Subagent execution has ended"
            chain = (self, *self._ancestors)
            for tracker in chain:
                ts = float(tracker._clock()) if now is None else float(now)
                reason = tracker._check_budget_locked(ts, operation)
                if reason is not None:
                    return reason
            if self._authorize is not None and operation is not None:
                reason = self._authorize(operation)
                if reason is not None:
                    self.exhausted_reason = reason
                    return reason
            for tracker in chain:
                if operation == "turn":
                    tracker.turns_used += 1
                elif operation == "tool":
                    tracker.tool_calls_used += 1
        return None

    def check_budget(self, now: float | None = None) -> str | None:
        """Return the first exhausted limit without consuming capacity."""
        return self._consume(None, now)

    def remaining_wall_seconds(self) -> float | None:
        """Time still available across the entire chain, including queue time."""
        with self._lock:
            remaining = []
            for tracker in (self, *self._ancestors):
                if tracker.envelope.max_wall_seconds is not None:
                    elapsed = float(tracker._clock()) - tracker.started_at
                    remaining.append(max(0.0, tracker.envelope.max_wall_seconds - elapsed))
                if tracker._wall_deadline is not None:
                    remaining.append(max(0.0, tracker._wall_deadline - time.time()))
            return min(remaining, default=None)

    def try_consume_turn(self, now: float | None = None) -> str | None:
        """A final text response can still run when no tool operations remain."""
        return self._consume("turn", now)

    def try_consume_tool_call(self, tool_name: str = "", now: float | None = None) -> str | None:
        """Allow a tool selected by the final permitted model turn."""
        return self._consume("tool", now)

    def record_turn(self) -> None:
        with self._lock:
            for tracker in (self, *self._ancestors):
                tracker.turns_used += 1

    def record_tool_call(self, tool_name: str = "") -> None:
        with self._lock:
            for tracker in (self, *self._ancestors):
                tracker.tool_calls_used += 1

    def record_usage(self, *, tokens: int = 0, cost_usd: float = 0.0) -> None:
        add_tok = max(0, int(tokens or 0))
        add_cost = max(0.0, float(cost_usd or 0.0))
        with self._lock:
            for tracker in (self, *self._ancestors):
                tracker.tokens_used += add_tok
                tracker.cost_usd_used += add_cost

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            elapsed = max(0.0, float(self._clock()) - self.started_at)
            return {
                "execution_id": self.execution_id,
                "workspace_id": self.workspace_id,
                "envelope": self.envelope.to_dict(),
                "usage": {
                    "turns_used": self.turns_used,
                    "tool_calls_used": self.tool_calls_used,
                    "tokens_used": self.tokens_used,
                    "cost_usd_used": round(self.cost_usd_used, 6),
                    "elapsed_seconds": round(elapsed, 4),
                },
                "exhausted_reason": self.exhausted_reason,
            }


def current_subagent_envelope() -> SubagentEnvelopeTracker | None:
    """Return the active :class:`SubagentEnvelopeTracker` for the current execution context."""
    return _ACTIVE_ENVELOPE.get()


@contextlib.contextmanager
def bind_subagent_envelope(
    tracker: SubagentEnvelopeTracker | None,
) -> Iterator[SubagentEnvelopeTracker | None]:
    """Bind *tracker* in ContextVars for the duration of a subagent execution."""
    if tracker is None:
        yield None
        return
    token = _ACTIVE_ENVELOPE.set(tracker)
    try:
        yield tracker
    finally:
        _ACTIVE_ENVELOPE.reset(token)


def register_envelope_tracker(
    execution_id: str,
    tracker: SubagentEnvelopeTracker,
) -> None:
    clean_id = str(execution_id or "").strip()
    if not clean_id:
        return
    with _TRACKER_LOCK:
        _TRACKERS[clean_id] = tracker
        _TRACKERS.move_to_end(clean_id)
        if len(_TRACKERS) > _MAX_TRACKERS:
            # The retention target only applies to diagnostics. Evicting
            # an active tracker would silently disable the execution's limits.
            finished_keys = [k for k, v in _TRACKERS.items() if k != clean_id and v.finished]
            for fk in finished_keys:
                if len(_TRACKERS) <= _MAX_TRACKERS:
                    break
                _TRACKERS.pop(fk, None)


def get_envelope_tracker(execution_id: str) -> SubagentEnvelopeTracker | None:
    clean_id = str(execution_id or "").strip()
    if not clean_id:
        return None
    with _TRACKER_LOCK:
        tracker = _TRACKERS.get(clean_id)
        if tracker is not None:
            _TRACKERS.move_to_end(clean_id)
        return tracker


def clear_envelope_trackers() -> None:
    with _TRACKER_LOCK:
        _TRACKERS.clear()


__all__ = [
    "READ_ONLY_ALLOWED_TOOLS",
    "READ_ONLY_DENIED_TOOLS",
    "SubagentBudgetEnvelope",
    "SubagentEnvelopeTracker",
    "bind_subagent_envelope",
    "clear_envelope_trackers",
    "current_subagent_envelope",
    "get_envelope_tracker",
    "narrow_envelope",
    "register_envelope_tracker",
]
