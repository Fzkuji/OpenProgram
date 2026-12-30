"""What an Agent turn has done, in the record of its conversation.

A turn writes the end of each response of the model, each tool it starts and
each result into its reply (``state/store/session/record_turns.py``). Nothing
is kept beside that: a turn that goes on reads its own reply back, and a
checkpoint is only a place in it.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from openprogram.runtime.execution.tool_identity import validate_call_ids
from openprogram.state.store.record.database import Purged
from openprogram.state.store.session import record_turns

AGENT_STATE_SCHEMA_VERSION = 2
#: The place in the turn a checkpoint names, in its ``state_refs``.
TURN_REF = "agent_turn"

INTERRUPTED_TOOL_TEXT = (
    "This tool call was interrupted and it is unknown whether it finished. "
    "Check the current state before deciding what to do next."
)
READ_ONLY_TOOLS = frozenset({
    "read", "glob", "grep", "list", "lsp_definition", "lsp_diagnostics", "lsp_references",
    "lsp_hover", "lsp_symbols", "lsp_call_hierarchy", "lsp_implementation",
    "pr_list", "pr_read", "pr_diff", "pr_checks", "dependency_docs",
    "semble_search", "semble_find_related", "read_conversation", "read_mcp_resource", "search_knowledge",
    "list_mcp_resources", "list_mcp_prompts", "get_mcp_prompt", "list_agents", "list_jobs",
    "job_output", "task_list", "get_goal", "help", "research_sources",
})
_FILE_EDIT_TOOLS = frozenset({"write", "edit"})


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _items(message: Mapping[str, Any]) -> list[Any]:
    """The typed content of an assistant message."""
    from pydantic import TypeAdapter

    from openprogram.models.providers.types import AssistantMessage

    return TypeAdapter(AssistantMessage.model_fields["content"].annotation).validate_python(message.get("content") or [])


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


# The blocks of a response


def block_of_item(item: Any) -> dict[str, Any] | None:
    """The card of one item of a message's content; ``None`` for one that is not shown."""
    kind = getattr(item, "type", None)
    if kind == "text":
        text = getattr(item, "text", "") or ""
        if not text:
            return None
        block = _signed({"type": "text", "text": text}, getattr(item, "text_signature", None))
        from openprogram.state.messages.provider_search import text_citations
        if citations := text_citations(item):
            block["citations"] = citations
        return block
    if kind == "serverToolUse":
        # A search the provider ran: shown and kept like a tool card, never executed here.
        from openprogram.state.messages.provider_search import server_tool_card
        card = server_tool_card(item)
        return card if card.get("tool_call_id") else None
    if kind == "thinking":
        text = getattr(item, "thinking", "") or ""
        signature = getattr(item, "thinking_signature", None)
        if not text and not signature:
            return None
        # The signature is what the provider takes back (a Responses reasoning
        # item with its encrypted content), also of an item with no summary:
        # every later request sends it again, so the next turn's prefix is the
        # bytes this turn sent (context/session_dag/render.py).
        block = _signed({"type": "thinking", "text": text}, signature)
        if getattr(item, "redacted", None):
            block["redacted"] = True
        # Chat Completions reasoning has no signature; the field it came in
        # is what sends it back, every later turn too, so the prefix holds.
        name = getattr(item, "reasoning_field", None)
        if text and isinstance(name, str) and name:
            block["reasoning_field"] = name
        return block
    if kind == "toolCall":
        arguments = getattr(item, "arguments", None)
        try:
            sent = json.dumps(arguments, default=str) if arguments is not None else None
        except (TypeError, ValueError):
            sent = None
        return {"type": "tool", "tool": getattr(item, "name", None), "tool_call_id": getattr(item, "id", None), "input": sent}
    return None


def _signed(block: dict[str, Any], signature: Any) -> dict[str, Any]:
    if isinstance(signature, str) and signature:
        block["signature"] = signature
    return block


class TurnRecord:
    """Writes one execution's turn and keeps what it reads as in ``state``."""

    def __init__(self, session_id: str, execution_id: str, *, state: "TurnState | None" = None, sessions=None):
        self.session_id = session_id
        self.execution_id = execution_id
        self.state = state if state is not None else TurnState(execution_id=execution_id)
        self._sessions = sessions

    @property
    def sessions(self):
        return self._sessions if self._sessions is not None else _sessions()

    @property
    def reply_id(self) -> str:
        return str(self.state.turn.get("assistant_message_id") or "")

    @property
    def position(self) -> str:
        """What tells this place from every other one of the execution."""
        return f"{self.reply_id}/{self.state.parts}/{len(self.state.tool_results())}"

    def _write(self, step: Callable[[Any, int], Any], *, reply_id: str | None = None, durable: bool = True) -> Any:
        reply = reply_id or self.reply_id

        def write(w: Any) -> Any:
            number = w.find(reply)
            if number is None:
                raise KeyError(f"reply {reply} is not in conversation {self.session_id}")
            return step(w, number)

        return self.sessions.write_turn(self.session_id, reply, write, durable=durable)

    def begin_attempt(self) -> None:
        """Take away what an attempt that died left behind the place this one goes on from: half a
        response, or one that failed and is asked again. A message of the user stays."""
        state = self.state
        self._write(lambda w, reply: record_turns.go_back(w, reply, state.parts if state.again is None else state.again))
        state.again = None

    def record_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        """What the next response is asked with; it is stored with that one."""
        self.state.snapshot = dict(snapshot)

    def record_decision(self, message: Mapping[str, Any], *, action_id: str, turn: Mapping[str, Any],
                        loaded_deferred_tools=(),
                        shown: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None) -> None:
        """The end of a response. ``shown`` gives its blocks what the reply's writer knows of them besides."""
        message = dict(message)
        calls = _decision_calls(message)
        cards = [block_of_item(item) for item in _items(message)]
        blocks = [dict(card) for card in cards if card is not None]
        if shown is not None:
            blocks = shown(blocks)
        about = record_turns.fields_of_message(message, cards)
        about.update(action_id=action_id, execution=self.execution_id)
        if loaded := list(loaded_deferred_tools):
            about["loaded"] = loaded
        if message.get("stop_reason") == "error":
            about["failed"] = True
        reply_id = str(turn["assistant_message_id"])

        def end(w: Any, reply: int) -> tuple[int, list[int]]:
            if self.state.snapshot:
                about["snapshot"] = record_turns.keep_snapshot(w, self.state.snapshot)
            record_turns.keep_turn(w, reply, self.execution_id, turn)
            return record_turns.end_response(w, reply, reply_id, blocks, about)

        parts, numbers = self._write(end, reply_id=reply_id)
        state = self.state
        if state.last is not None and state.last.failed:
            _drop_failed(state)
        state.decisions.append(Decision(
            action_id, message, calls, {str(call["id"]): ToolStep(str(call["id"]), str(call.get("name") or ""), number=number)
                                        for call, number in zip(calls, numbers, strict=True)},
            execution_id=self.execution_id))
        state.turn, state.parts, state.loaded_deferred_tools = dict(turn), parts, loaded

    def _step(self, tool_call_id: str) -> "ToolStep":
        step = self.state.last.steps.get(tool_call_id) if self.state.last is not None else None
        if step is None:
            raise ValueError("tool call ID is absent from the current decision")
        if step.result is not None:
            raise ValueError("cannot change a completed tool call")
        return step

    def record_tool_started(self, tool_call_id: str, tool_name: str, arguments: Mapping[str, Any],
                            *, resumes: bool = False) -> None:
        """``resumes``: the tool keeps its own record of the steps it finished,
        and goes on from there when it runs again.

        A tool that may change something runs only once this is on the disk:
        whoever finds it without a result knows that its outcome is unknown.
        """
        step = self._step(tool_call_id)
        facts: dict[str, Any] = {}
        if resumes:
            facts["resumes"] = True
        if tool_name in _FILE_EDIT_TOOLS:
            facts["file_evidence"] = _edit_evidence(arguments)
        self._write(lambda w, _reply: record_turns.start_call(w, step.number, facts), durable=tool_name not in READ_ONLY_TOOLS)
        step.started = {"tool_call_id": tool_call_id, "tool_name": tool_name, **facts}

    def record_tool_result(self, tool_call_id: str, result: Mapping[str, Any], *, is_error: bool,
                           outcome: str | None, repeat_failures: Mapping[str, int],
                           loaded_deferred_tools=(),
                           failure_results: Mapping[str, Mapping[str, str]] | None = None,
                           write_call: Callable[[], None] | None = None) -> None:
        """The end of a call, in one step with its node, which ``write_call`` writes for the readers of the conversation."""
        step = self._step(tool_call_id)
        result = dict(result)
        if result.get("tool_call_id") != tool_call_id:
            raise ValueError("tool receipt does not match the call")
        loaded = list(loaded_deferred_tools)
        failures = {"counts": dict(repeat_failures), "results": {key: dict(kept) for key, kept in (failure_results or {}).items()}}
        facts = {"outcome": outcome, "loaded": loaded if loaded != self.state.loaded_deferred_tools else None,
                 # An empty count is a fact too: this call ended the row of failures.
                 "failures": failures if failures != self.state.failures() else None}

        def end(w: Any, _reply: int) -> None:
            if write_call is not None:
                write_call()
            record_turns.end_call(w, step.number, result, facts)

        self._write(end)
        step.result, step.is_error, step.outcome = result, is_error, outcome
        state = self.state
        state.repeat_failures, state.failure_results, state.loaded_deferred_tools = failures["counts"], failures["results"], loaded

    def call_id(self, tool_call_id: str) -> str:
        """The id the node of a call of the last response has."""
        number = self._step(tool_call_id).number
        return self.sessions.read_turn(self.session_id, lambda db, _files: db.execute(
            "SELECT id FROM node WHERE n=?", (number,)).fetchone()[0])

    def record_tool_suspended(self, tool_call_id: str, waits_for: str | None = None) -> None:
        """The tool resumes by running again: it stopped at a durable boundary, or, with the kind of the wait it
        ``waits_for``, it has not begun."""
        step = self._step(tool_call_id)
        self._write(lambda w, _reply: record_turns.suspend_call(w, step.number, waits_for))
        step.started = None

    def record_steer(self, command_id: str, message_id: str, message: Mapping[str, Any], *, turn: Mapping[str, Any]) -> None:
        """A message that arrived during the turn, which the conversation already has, is given to the model next."""
        def write(w: Any, reply: int) -> bool:
            number = w.find(message_id)
            if number is None:
                raise KeyError(f"message {message_id} is not in conversation {self.session_id}")
            return record_turns.steer(w, reply, number, message)

        if self._write(write, reply_id=str(turn["assistant_message_id"])):
            state = self.state
            (state.last.steers_after if state.last else state.steers_before).append(
                {"command_id": command_id, "message_id": message_id, "message": dict(message)})
            state.parts += 1

    def record_note(self, text: str, *, turn: Mapping[str, Any]) -> None:
        """An unshown runtime note given to the model between responses of this turn."""
        if not text:
            return
        self._write(lambda w, reply: record_turns.runtime_note(w, reply, text),
                    reply_id=str(turn["assistant_message_id"]))
        state = self.state
        (state.last.notes_after if state.last else state.notes_before).append(text)
        state.parts += 1

    def place(self) -> dict[str, Any]:
        last = self.state.last
        calls = [last.steps[str(call["id"])] for call in last.tool_calls] if last is not None else []
        return _place(self.execution_id, self.state.turn, self.state.parts, calls)


def _place(execution_id: str, turn: Mapping[str, Any], parts: int, calls: Any) -> dict[str, Any]:
    """How far a turn had come: the parts of its reply, how many calls of the last response had finished,
    and which of the others had started, so that their outcome is unknown."""
    return {"execution_id": execution_id, "turn": dict(turn), "parts": parts, "answered": record_turns.answered(calls),
            "open": [at for at, call in enumerate(calls) if call.result is None and call.started is not None]}


@dataclass
class ToolStep:
    tool_call_id: str
    tool_name: str = ""
    #: The number of the node of the call.
    number: int = 0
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
    notes_after: list[str] = field(default_factory=list)
    execution_id: str = ""
    #: How many parts the reply had before it.
    begins: int = 0

    @property
    def failed(self) -> bool:
        """The provider answered with an error, so nothing was decided."""
        return self.message.get("stop_reason") == "error"


@dataclass
class TurnState:
    """One turn as its reply records it."""

    execution_id: str = ""
    #: How many parts of the reply the turn goes on from.
    parts: int = 0
    #: The number of the first part of a failed response after which the model is asked again.
    again: int | None = None
    turn: dict[str, Any] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    decisions: list[Decision] = field(default_factory=list)
    steers_before: list[dict[str, Any]] = field(default_factory=list)
    notes_before: list[str] = field(default_factory=list)
    repeat_failures: dict[str, int] = field(default_factory=dict)
    failure_results: dict[str, dict[str, str]] = field(default_factory=dict)
    loaded_deferred_tools: list[str] = field(default_factory=list)

    def failures(self) -> dict[str, Any]:
        return {"counts": self.repeat_failures, "results": self.failure_results}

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
        """Every text, thinking and tool card this turn has produced."""
        blocks: list[dict[str, Any]] = []
        pending_notes = list(self.notes_before)
        for decision in self.decisions:
            first = len(blocks)
            for item in _items(decision.message):
                block = block_of_item(item)
                if block is None:
                    continue
                step = decision.steps.get(str(block.get("tool_call_id"))) if block["type"] == "tool" else None
                if step is not None and step.result is not None:
                    block.update(result=record_turns.text_of_result(step.result), is_error=step.is_error, outcome=step.outcome)
                blocks.append(block)
            if len(blocks) > first:
                # The next turn renders each response the way it was sent
                # (``context/session_dag/render.py``), so the cached prefix holds.
                blocks[first]["round_start"] = True
                if decision.message.get("stop_reason") == "aborted":
                    for card in blocks[first:]:
                        if card.get("type") in ("text", "tool"):
                            card["aborted"] = True
                if pending_notes:
                    blocks[first]["runtime_notes"] = list(pending_notes)
                    pending_notes.clear()
            if decision.notes_after:
                pending_notes.extend(decision.notes_after)
        return blocks


def load_turn(session_id: str, place: Mapping[str, Any], *, sessions=None) -> TurnState:
    """The turn as it stood at a place."""
    store = sessions if sessions is not None else _sessions()
    turn = dict(place.get("turn") or {})
    state = TurnState(execution_id=str(place["execution_id"]), turn=turn, parts=int(place["parts"]))
    found = store.read_turn(session_id, lambda db, files: record_turns.read_reply(
        db, files, str(turn.get("assistant_message_id") or ""), parts=state.parts, answered=int(place["answered"]),
        started=place["open"], again=bool(place.get("again"))))
    if found is not None:
        state.again = found.again
        _fold(state, found)
    return state


def place_to_ask_again(state: TurnState, place: Mapping[str, Any]) -> dict[str, Any]:
    """The place before the response that failed at the end of ``state``, which stood at ``place``.

    It says the same before and after the attempt that begins there took the
    failed response away: it names the calls of the response before, and no
    part that a later response may get the number of.
    """
    failed = state.last
    assert failed is not None and failed.failed
    before = state.decisions[-2] if len(state.decisions) > 1 else None
    calls = [before.steps[str(call["id"])] for call in before.tool_calls] if before is not None else []
    # A message or runtime note after it stays where it is, and what comes next gets a number behind that one.
    parts = int(place["parts"]) if (failed.steers_after or failed.notes_after) else failed.begins
    return {**_place(str(place["execution_id"]), state.turn, parts, calls), "again": True}


def _drop_failed(state: TurnState) -> None:
    """The model was asked again, with any steering or runtime notes that came in between."""
    failed = state.decisions.pop()
    (state.last.steers_after if state.last else state.steers_before).extend(failed.steers_after)
    (state.last.notes_after if state.last else state.notes_before).extend(failed.notes_after)


def _fold(state: TurnState, found: record_turns.TurnRecords) -> None:
    state.snapshot, state.steers_before, state.notes_before = (
        found.snapshot, list(found.steers_before), list(found.notes_before),
    )
    for ended in found.rounds:
        if state.last is not None and state.last.failed:
            _drop_failed(state)
        about = ended.about
        steps = {call.tool_call_id: ToolStep(call.tool_call_id, call.name, call.n, call.started, call.result, call.is_error, call.outcome)
                 for call in ended.calls}
        state.decisions.append(Decision(
            str(about.get("action_id") or ""), ended.message, _decision_calls(ended.message), steps,
            list(ended.steers), list(ended.notes), str(about.get("execution") or ""), ended.first))
        state.loaded_deferred_tools = list(about.get("loaded") or ())
        for call in ended.calls:
            if call.result is None:
                continue
            if "failures" in call.facts:
                state.repeat_failures = dict(call.facts["failures"].get("counts") or {})
                state.failure_results = dict(call.facts["failures"].get("results") or {})
            if "loaded" in call.facts:
                state.loaded_deferred_tools = list(call.facts["loaded"])


def latest_place(session_id: str, execution_id: str, base: Mapping[str, Any] | None = None,
                 *, sessions=None) -> dict[str, Any] | None:
    """The end of what an execution recorded; ``base`` is where a branch began or a checkpoint stood."""
    store = sessions if sessions is not None else _sessions()

    def read(db: Any, files: Any) -> dict[str, Any] | None:
        turn = record_turns.turn_of(db, execution_id)
        if not turn:
            return None
        found = record_turns.read_reply(db, files, str(turn["assistant_message_id"]))
        return _place(execution_id, turn, found.parts, found.rounds[-1].calls if found.rounds else ())

    return store.read_turn(session_id, read) or (dict(base) if base else None)


def begin_branch(session_id: str, source: Mapping[str, Any], *, execution_id: str, turn: Mapping[str, Any], sessions=None) -> None:
    """Give the reply of a branch what the turn it came from had done where it forked, and nothing after that."""
    store = sessions if sessions is not None else _sessions()
    reply_id = str(turn["assistant_message_id"])

    def write(w: Any) -> None:
        reply, origin = w.find(reply_id), w.find(str((source.get("turn") or {}).get("assistant_message_id")))
        if reply is None or origin is None:
            raise KeyError(f"the reply of a branch or of its source is not in conversation {session_id}")
        if record_turns.is_begun(w, reply):
            return      # an earlier attempt of the branch did it
        record_turns.copy_up_to(w, origin, int(source["parts"]), int(source["answered"]), source["open"], reply, reply_id)
        record_turns.keep_turn(w, reply, execution_id, turn)

    store.write_turn(session_id, reply_id, write)


def rounds_of(session_id: str, executions, *, sessions=None) -> list[record_turns.RoundRecord]:
    """The responses these executions recorded, in all the replies they wrote. A purged reply says nothing more."""
    def read(db: Any, files: Any) -> list[record_turns.RoundRecord]:
        found: list[record_turns.RoundRecord] = []
        for reply in record_turns.replies_of(db, executions):
            try:
                rounds = record_turns.read_reply(db, files, reply).rounds
            except Purged:
                continue
            found += [ended for ended in rounds if ended.about.get("execution") in executions]
        return found

    store = sessions if sessions is not None else _sessions()
    return store.read_turn(session_id, read) or []


text_of_result = record_turns.text_of_result


def manifest_fields(state: TurnState, place: Mapping[str, Any], *,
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
        TURN_REF: dict(place),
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
    if step.tool_name in READ_ONLY_TOOLS or started.get("resumes"):
        return "rerun"
    evidence = started.get("file_evidence")
    if step.tool_name in _FILE_EDIT_TOOLS and isinstance(evidence, dict) and evidence:
        if all(isinstance(path, str) and digest and _file_evidence(path) == digest
               for path, digest in evidence.items()):
            return "rerun"
    return "report"
