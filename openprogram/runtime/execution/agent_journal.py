"""What an Agent turn has done, as lines in its session's log.

A turn appends one line for each model decision, each tool it starts and each
tool result. Nothing else is written while it runs, and resuming a turn reads
these lines back. A checkpoint is only a pointer to a position here.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from typing import Any, Mapping

from openprogram.runtime.execution.tool_identity import validate_call_ids

AGENT_STATE_SCHEMA_VERSION = 1

DECISION = "turn.decision"
SNAPSHOT = "turn.snapshot"
TOOL_STARTED = "turn.tool_started"
TOOL_RESULT = "turn.tool_result"
TOOL_SUSPENDED = "turn.tool_suspended"
STEER = "turn.steer"

INTERRUPTED_TOOL_TEXT = (
    "This tool call was interrupted and it is unknown whether it finished. "
    "Check the current state before deciding what to do next."
)
_READ_ONLY_TOOLS = frozenset({
    "read", "glob", "grep", "list", "lsp_definition", "lsp_diagnostics", "lsp_references",
    "lsp_hover", "lsp_symbols", "lsp_call_hierarchy", "dependency_docs",
    "semble_search", "semble_find_related", "read_conversation", "read_mcp_resource",
    "list_mcp_resources", "list_mcp_prompts", "get_mcp_prompt", "list_agents", "list_jobs",
    "job_output", "task_list", "get_goal", "help",
})
_FILE_EDIT_TOOLS = frozenset({"write", "edit"})


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _file_evidence(path: str) -> str | None:
    """Require a stable, regular file. A failed observation never proves equality."""
    try:
        before = os.stat(path)
        if not stat.S_ISREG(before.st_mode):
            return None
        # A FIFO replacing a checked path must not block turn recovery.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as handle:
            if not os.path.samestat(before, os.fstat(fd)):
                return None
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        after = os.stat(path)
        if not os.path.samestat(before, after) or (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return None
        return _digest([os.path.realpath(path), after.st_dev, after.st_ino,
                        after.st_mtime_ns, after.st_ctime_ns, digest])
    except (OSError, ValueError):
        return None


def _edit_evidence(arguments: Mapping[str, Any]) -> dict[str, str]:
    from openprogram.host.machines.remote import remote_fs
    from openprogram.state.worktree.path_resolve import resolve_path

    if remote_fs() is not None:
        return {}
    targets = [arguments.get("file_path") or arguments.get("path")]
    if arguments.get("source_path") is not None:
        targets.append(arguments["source_path"])
    evidence = {}
    for raw in targets:
        if not isinstance(raw, str) or not raw or raw.strip().startswith("mesh://"):
            return {}
        path = resolve_path(raw)[0]
        if not os.path.isabs(path) or not (digest := _file_evidence(path)):
            return {}
        evidence[path] = digest
    return evidence


def _decision_calls(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    calls = [dict(item) for item in message.get("content") or ()
             if isinstance(item, Mapping) and item.get("type") == "toolCall"]
    validate_call_ids(call.get("id") for call in calls)
    return calls


def _sessions():
    from openprogram.runtime.context.session_database import default_db

    return default_db()


class AgentJournal:
    """Appends one execution's records and keeps their fold in ``state``."""

    def __init__(self, session_id: str, execution_id: str, *, state: "JournalState | None" = None,
                 position: int = 0, source: Mapping[str, Any] | None = None, sessions=None):
        self.session_id = session_id
        self.execution_id = execution_id
        self.position = position
        self.source = dict(source) if source else None
        self.state = state if state is not None else JournalState(execution_id=execution_id)
        self._sessions = sessions
        self._snapshot_digest = _digest(self.state.snapshot) if self.state.snapshot else None

    def _append(self, kind: str, data: Mapping[str, Any]) -> None:
        _validate_record(self.state, kind, data)
        record = {"execution_id": self.execution_id, "position": self.position + 1, **data}
        sessions = self._sessions if self._sessions is not None else _sessions()
        sessions.append_turn_record(self.session_id, kind, record)
        self.position += 1
        apply_journal_record(self.state, {"type": kind, "data": record})

    def record_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        digest = _digest(snapshot)
        if digest != self._snapshot_digest:
            self._snapshot_digest = digest
            self._append(SNAPSHOT, {"snapshot": dict(snapshot)})

    def record_decision(self, message: Mapping[str, Any], *, action_id: str, turn: Mapping[str, Any],
                        loaded_deferred_tools=()) -> None:
        self._append(DECISION, {
            "message": dict(message), "action_id": action_id, "turn": dict(turn),
            "loaded_deferred_tools": list(loaded_deferred_tools),
        })

    def record_tool_started(self, tool_call_id: str, tool_name: str, arguments: Mapping[str, Any],
                            *, resumes: bool = False) -> None:
        """``resumes``: the tool keeps its own record of the steps it finished,
        and goes on from there when it runs again."""
        data: dict[str, Any] = {"tool_call_id": tool_call_id, "tool_name": tool_name}
        if resumes:
            data["resumes"] = True
        if tool_name in _FILE_EDIT_TOOLS:
            data["file_evidence"] = _edit_evidence(arguments)
        self._append(TOOL_STARTED, data)

    def record_tool_result(self, tool_call_id: str, result: Mapping[str, Any], *, is_error: bool,
                           outcome: str | None, repeat_failures: Mapping[str, int],
                           loaded_deferred_tools=(),
                           failure_results: Mapping[str, Mapping[str, str]] | None = None) -> None:
        self._append(TOOL_RESULT, {
            "tool_call_id": tool_call_id, "result": dict(result), "is_error": is_error, "outcome": outcome,
            "repeat_failures": dict(repeat_failures), "loaded_deferred_tools": list(loaded_deferred_tools),
            **({"failure_results": {key: dict(kept) for key, kept in failure_results.items()}}
               if failure_results else {}),
        })

    def record_tool_suspended(self, tool_call_id: str) -> None:
        """The tool stopped at a durable boundary and resumes by running again."""
        self._append(TOOL_SUSPENDED, {"tool_call_id": tool_call_id})

    def record_steer(self, command_id: str, message_id: str, message: Mapping[str, Any]) -> None:
        self._append(STEER, {"command_id": command_id, "message_id": message_id, "message": dict(message)})

    def pointer(self) -> dict[str, Any]:
        value: dict[str, Any] = {"execution_id": self.execution_id, "position": self.position}
        if self.source:
            value["source"] = dict(self.source)
        return value


@dataclass
class ToolStep:
    tool_call_id: str
    tool_name: str = ""
    started: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    is_error: bool = False
    outcome: str | None = None


@dataclass
class Decision:
    action_id: str
    message: dict[str, Any]
    tool_calls: list[dict[str, Any]]
    steps: dict[str, ToolStep] = field(default_factory=dict)
    steers_after: list[dict[str, Any]] = field(default_factory=list)
    execution_id: str = ""
    position: int = 0

    @property
    def failed(self) -> bool:
        """The provider answered with an error, so nothing was decided."""
        return self.message.get("stop_reason") == "error"


@dataclass
class JournalState:
    """One turn folded from its records."""

    execution_id: str = ""
    position: int = 0
    turn: dict[str, Any] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    decisions: list[Decision] = field(default_factory=list)
    steers_before: list[dict[str, Any]] = field(default_factory=list)
    repeat_failures: dict[str, int] = field(default_factory=dict)
    failure_results: dict[str, dict[str, str]] = field(default_factory=dict)
    loaded_deferred_tools: list[str] = field(default_factory=list)

    @property
    def last(self) -> Decision | None:
        return self.decisions[-1] if self.decisions else None

    @property
    def has_decision(self) -> bool:
        return bool(self.decisions)

    def tool_results(self) -> list[dict[str, Any]]:
        """The current decision's results, in the order its calls were made."""
        decision = self.last
        if decision is None:
            return []
        results = []
        for call in decision.tool_calls:
            step = decision.steps.get(str(call.get("id")))
            if step is None or step.result is None:
                break
            results.append(step.result)
        return results

    def interrupted_step(self) -> tuple[int, ToolStep] | None:
        """The call that was started and never reported back, if there is one."""
        decision = self.last
        if decision is None:
            return None
        for index, call in enumerate(decision.tool_calls):
            step = decision.steps.get(str(call.get("id")))
            if step is None:
                return None
            if step.result is None:
                return (index, step) if step.started is not None else None
        return None

    def display_blocks(self) -> list[dict[str, Any]]:
        """Every text, thinking and tool card this turn has produced.

        Each decision is one provider response, and its first card is marked
        ``round_start`` as the live turn marks it (``turn_runtime.loop_runner``).
        A resumed turn is stored with these cards, and the next turn renders
        its earlier responses from the marks the way they were sent
        (``context/session_dag/render.py``), so the cached prefix holds.
        """
        blocks: list[dict[str, Any]] = []
        for decision in self.decisions:
            first = len(blocks)
            for item in decision.message.get("content") or ():
                if not isinstance(item, Mapping):
                    continue
                kind = item.get("type")
                if kind == "text" and isinstance(item.get("text"), str) and item["text"]:
                    blocks.append(_signed({"type": "text", "text": item["text"]}, item.get("text_signature")))
                elif kind == "thinking" and (item.get("thinking") or item.get("thinking_signature")):
                    # A reasoning item with no summary is still sent back
                    # (its signature), as the live turn's card keeps it.
                    block = _signed({"type": "thinking", "text": str(item.get("thinking") or "")},
                                    item.get("thinking_signature"))
                    if item.get("redacted"):
                        block["redacted"] = True
                    field = item.get("reasoning_field")
                    if block["text"] and isinstance(field, str) and field:
                        block["reasoning_field"] = field
                    blocks.append(block)
                elif kind == "toolCall":
                    block = {
                        "type": "tool", "tool": item.get("name"), "tool_call_id": item.get("id"),
                        "input": json.dumps(item.get("arguments") or {}, default=str),
                    }
                    step = decision.steps.get(str(item.get("id")))
                    if step is not None and step.result is not None:
                        block.update(result=_result_text(step.result), is_error=step.is_error,
                                     outcome=step.outcome)
                    blocks.append(block)
            if len(blocks) > first:
                blocks[first]["round_start"] = True
        return blocks


def _signed(block: dict[str, Any], signature: Any) -> dict[str, Any]:
    """``block`` with the provider's signature, as ``turn_runtime.loop_runner`` stores it."""
    if isinstance(signature, str) and signature:
        block["signature"] = signature
    return block


def _result_text(result: Mapping[str, Any]) -> str:
    return "\n".join(
        str(item.get("text") or "") for item in (result.get("content") or ())
        if isinstance(item, Mapping) and item.get("type") == "text"
    )


def _validate_record(state: JournalState, kind: str, data: Mapping[str, Any]) -> None:
    if kind == DECISION:
        _decision_calls(data.get("message") or {})
    if kind not in {TOOL_STARTED, TOOL_RESULT, TOOL_SUSPENDED}:
        return
    decision = state.last
    call_id = data.get("tool_call_id")
    if decision is None or not any(call["id"] == call_id for call in decision.tool_calls):
        raise ValueError("tool call ID is absent from the current decision")
    step = decision.steps.get(call_id)
    if step is not None and step.result is not None:
        raise ValueError("cannot change a completed tool call")
    if kind == TOOL_RESULT and (data.get("result") or {}).get("tool_call_id") != call_id:
        raise ValueError("tool receipt does not match the call")


def apply_journal_record(state: JournalState, record: Mapping[str, Any]) -> None:
    data = record.get("data") or {}
    kind = record.get("type")
    _validate_record(state, kind, data)
    state.position = max(state.position, int(data.get("position") or 0))
    if kind == SNAPSHOT:
        state.snapshot = dict(data.get("snapshot") or {})
    elif kind == DECISION:
        message = dict(data.get("message") or {})
        calls = _decision_calls(message)
        if state.last is not None and state.last.failed:
            # The model was asked again, with any steering that came in between.
            steers = state.decisions.pop().steers_after
            (state.last.steers_after if state.last else state.steers_before).extend(steers)
        state.decisions.append(Decision(
            str(data.get("action_id") or ""), message, calls,
            execution_id=str(data.get("execution_id") or ""), position=int(data.get("position") or 0)))
        state.turn = dict(data.get("turn") or state.turn)
        state.loaded_deferred_tools = list(data.get("loaded_deferred_tools") or ())
    elif kind in {TOOL_STARTED, TOOL_RESULT, TOOL_SUSPENDED} and state.decisions:
        tool_call_id = str(data.get("tool_call_id") or "")
        step = state.decisions[-1].steps.setdefault(tool_call_id, ToolStep(tool_call_id))
        if kind == TOOL_STARTED:
            step.tool_name = str(data.get("tool_name") or "")
            step.started = dict(data)
        elif kind == TOOL_SUSPENDED:
            step.started = None
        else:
            step.result = dict(data.get("result") or {})
            step.is_error = bool(data.get("is_error"))
            step.outcome = data.get("outcome")
            state.repeat_failures = dict(data.get("repeat_failures") or {})
            state.failure_results = dict(data.get("failure_results") or {})
            state.loaded_deferred_tools = list(data.get("loaded_deferred_tools") or ())
    elif kind == STEER:
        target = state.decisions[-1].steers_after if state.decisions else state.steers_before
        if not any(item.get("command_id") == data.get("command_id") for item in target):
            target.append(dict(data))


def _records_for(session_id: str, pointer: Mapping[str, Any], sessions) -> list[dict]:
    source = pointer.get("source")
    records = _records_for(session_id, source, sessions) if isinstance(source, Mapping) else []
    position = int(pointer.get("position") or 0)
    own = [record for record in sessions.read_turn_records(session_id, str(pointer["execution_id"]))
           if int((record.get("data") or {}).get("position") or 0) <= position]
    own.sort(key=lambda record: int(record["data"]["position"]))
    return records + own


def load_journal(session_id: str, pointer: Mapping[str, Any], *, sessions=None) -> JournalState:
    """Fold the records a pointer names, following a branch back to its source."""
    state = JournalState(execution_id=str(pointer["execution_id"]))
    for record in _records_for(session_id, pointer, sessions if sessions is not None else _sessions()):
        apply_journal_record(state, record)
    state.position = int(pointer.get("position") or state.position)
    return state


def latest_pointer(session_id: str, execution_id: str, base: Mapping[str, Any] | None = None,
                   *, sessions=None) -> dict[str, Any] | None:
    """A pointer to all the execution recorded, on top of a published ``base``."""
    store = sessions if sessions is not None else _sessions()
    records = store.read_turn_records(session_id, execution_id)
    if not records:
        return dict(base) if base else None
    pointer: dict[str, Any] = {
        "execution_id": execution_id,
        "position": max(int((record.get("data") or {}).get("position") or 0) for record in records),
    }
    if base:
        source = base.get("source") if base.get("execution_id") == execution_id else base
        if source:
            pointer["source"] = dict(source)
    return pointer


def manifest_fields(state: JournalState, pointer: Mapping[str, Any], *,
                    waiting_on: str | None = None,
                    restart_window_seconds: int = 0) -> tuple[str, tuple[dict, ...], dict[str, Any]]:
    """(safe point kind, frontier, state refs) naming where this turn stands."""
    decision = state.last
    if decision is None:
        raise ValueError("a turn with no model decision has no position to publish")
    next_tool_index = len(state.tool_results())
    phase = "after_provider" if waiting_on or not next_tool_index else "after_tool"
    kind = ("agent.wait.before_tool" if waiting_on else
            "agent.provider.decision.after" if phase == "after_provider" else "agent.tool.action.after")
    step_id = f"wait:{waiting_on}" if waiting_on else f"{phase}:{decision.action_id}:{next_tool_index}"
    frontier = ({"step_id": step_id, "phase": phase, "branch_id": "main"},)
    return kind, frontier, {
        "agent_journal": dict(pointer),
        "restart_window_seconds": restart_window_seconds,
        "agent_position": {
            "safe_point": {"kind": kind, "step_id": step_id, "phase": phase},
            "frontier": [dict(item) for item in frontier],
            "turn": dict(state.turn),
            "current_decision": {
                "provider_action_id": decision.action_id,
                "tool_call_ids": [str(call.get("id")) for call in decision.tool_calls],
            },
            "next_tool_index": next_tool_index,
        },
    }


def interrupted_outcome(step: ToolStep) -> str:
    """What to do about a tool that started and never reported back.

    ``rerun`` when running it again is harmless, goes on where it stopped, or
    when all file evidence is intact. Otherwise ``report`` and let the model look.
    """
    started = step.started or {}
    if step.tool_name in _READ_ONLY_TOOLS or started.get("resumes"):
        return "rerun"
    evidence = started.get("file_evidence")
    if step.tool_name in _FILE_EDIT_TOOLS and isinstance(evidence, dict) and evidence:
        if all(isinstance(path, str) and digest and _file_evidence(path) == digest
               for path, digest in evidence.items()):
            return "rerun"
    return "report"
