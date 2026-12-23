"""A turn that a kill ends after any of its writes goes on from there as if it had not ended.

One real turn runs with a scripted model: reads, calls that change something,
counted failures, a result with details and a message of the user in between.
After each write the files of the conversation are copied, which is what a kill
leaves there. Each copy is opened on its own and asked what a resumed turn
begins with.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.models.providers.types import AgentTool, AgentToolResult, Context, TextContent
from openprogram.runtime.conversation.checkpoint import AgentContinuation
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.turn_record import (
    TURN_REF,
    TurnRecord,
    interrupted_outcome,
    READ_ONLY_TOOLS,
    latest_place,
    load_turn,
)
from openprogram.state.store.record import Record
from openprogram.state.store.session.conversation import Conversation
from openprogram.state.store.session.session_store import SessionStore
from tests.component.agent.execution import test_agent_continuation_real
from tests.component.agent.execution.test_agent_continuation_real import _chat, _wait
from tests.component.agent.execution.test_streaming_steer import _steer
from tests.component.providers.scripted_provider import ScriptedProvider, ScriptedText, ScriptedToolCall

real_agent_chat = test_agent_continuation_real.real_agent_chat

DETAILS = {"kind": "a picture", "sizes": [1, 2, 3]}


class Watched:
    """What the turn did, and a copy of the conversation after each write."""

    def __init__(self, h: Any, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.h, self.folder = h, folder
        self.provider = ScriptedProvider()
        self.started: list[str] = []            # calls whose tool has begun
        self.facts: dict[int, tuple] = {0: ({}, {}, [])}    # the counters after so many results
        self.copies: list[SimpleNamespace] = []
        self.over = False
        self.gate, self.reached = threading.Event(), threading.Event()
        monkeypatch.setattr(h.provider, "stream_simple", self.provider.stream_simple)
        monkeypatch.setattr("openprogram.runtime.conversation.turn_runtime.loop_runner._resolve_tools",
                            lambda *_a, **_k: [self.tool(name) for name in ("read", "bash", "render")])
        monkeypatch.setattr(TurnRecord, "record_tool_result", self.counted(TurnRecord.record_tool_result))
        monkeypatch.setattr(Conversation, "writing", self.copied(Conversation.writing))

    def tool(self, name: str) -> AgentTool:
        async def execute(call_id: str, args: Mapping[str, Any], _cancel: Any, _update: Any) -> AgentToolResult:
            self.started.append(call_id)
            if args.get("wait"):
                self.reached.set()
                while not self.gate.is_set():
                    await asyncio.sleep(0)
            if args.get("fail"):
                raise RuntimeError("no such file")
            return AgentToolResult(content=[TextContent(text=f"{call_id} of {name}")], details=DETAILS if name == "render" else None)
        return AgentTool(name=name, label=name, description=name, execute=execute, parameters={
            "type": "object", "properties": {"fail": {"type": "boolean"}, "wait": {"type": "boolean"}, "n": {"type": "integer"}}})

    def counted(self, record_result: Any) -> Any:
        def record(turn: TurnRecord, *args: Any, **more: Any) -> None:
            # The write inside is copied before the counters are known here.
            state = more["repeat_failures"], more["failure_results"], [*more["loaded_deferred_tools"]]
            done = sum(call.result is not None for decision in turn.state.decisions for call in decision.steps.values())
            self.facts[done + 1] = state
            record_result(turn, *args, **more)
        return record

    def copied(self, writing: Any) -> Any:
        depth, one = threading.local(), threading.Lock()

        @contextmanager
        def write(conversation: Conversation, *args: Any, **more: Any) -> Any:
            depth.now = getattr(depth, "now", 0) + 1
            try:
                with writing(conversation, *args, **more) as w:
                    yield w
            finally:
                depth.now -= 1
            if not depth.now and not self.over:
                with one:
                    self.copy(Path(conversation.record.folder))
        return write

    def copy(self, source: Path) -> None:
        to = self.folder / str(len(self.copies)) / "conversations" / source.name
        started = list(self.started)
        to.mkdir(parents=True)
        for name in ("record.sqlite", "record.sqlite-wal"):
            shutil.copyfile(source / name, to / name)
        self.copies.append(SimpleNamespace(root=self.folder / str(len(self.copies)), started=started, asked=self.provider.call_count))


def _tail(context: Context) -> list[dict[str, Any]]:
    """The messages of the turn itself in a request: what follows the user's message it answers."""
    messages = [message.model_dump(mode="json") for message in context.messages]
    first = next(at for at, message in enumerate(messages) if message["role"] == "user")
    return [_said(message) for message in messages[first + 1:]]


def _said(message: Mapping[str, Any]) -> dict[str, Any]:
    kept = {key: message.get(key) for key in ("role", "content", "tool_call_id", "tool_name", "is_error", "details", "stop_reason")}
    return {key: value for key, value in kept.items() if value is not None}


def _resumed(copy: SimpleNamespace, execution_id: str) -> tuple[Any, list[dict[str, Any]]] | None:
    """The state a resumed turn begins with and the messages it sends of itself."""
    store = SessionStore(copy.root)
    try:
        if store.get_session("agent-continuation") is None or (
                place := latest_place("agent-continuation", execution_id, sessions=store)) is None:
            return None
        state = load_turn("agent-continuation", place, sessions=store)
        if state.last is None:
            return state, []
        going_on = AgentContinuation.from_checkpoint(
            store=None, sessions=store, checkpoint=SimpleNamespace(execution_id=execution_id, state_refs={TURN_REF: place}),
            request=SimpleNamespace(session_id="agent-continuation", user_msg_id=state.turn["user_message_id"]))
        results = [result for result in going_on.tool_results if result is not going_on.interrupted_result]
        cut = state.interrupted_step()
        assert (going_on.interrupted_result is not None) == (cut is not None and interrupted_outcome(cut[1]) == "report")
        sent = [*going_on.prior_messages(), going_on.assistant_message, *results, *going_on.steer_messages()]
        return state, [_said(message.model_dump(mode="json")) for message in sent]
    finally:
        store.close()


@pytest.fixture
def watched(real_agent_chat, tmp_path, monkeypatch):
    return Watched(real_agent_chat, tmp_path / "copies", monkeypatch)


def test_a_kill_after_any_write_leaves_what_the_next_request_needs(watched):
    h, model = watched.h, watched.provider
    model.add_response(ScriptedText("I look."), ScriptedToolCall("read", {"n": 1}, "c1"), ScriptedToolCall("bash", {"fail": True}, "c2"))
    model.add_response(ScriptedToolCall("bash", {"fail": True}, "c3"), ScriptedToolCall("render", {"wait": True}, "c4"))
    model.add_response(ScriptedText("Again."), ScriptedToolCall("bash", {"n": 2}, "c5"))
    model.add_response(ScriptedText("Done."))
    execution = _chat(h)
    _wait(watched.reached.is_set, detail=lambda: h.activation_errors)
    _steer(h, h.store.get_execution(execution.execution_id), "steer-1", "look at the other one too")
    watched.gate.set()
    ended = _wait(lambda: (item if (item := h.store.get_execution(execution.execution_id)).status in {
        ExecutionStatus.COMPLETED, ExecutionStatus.FAILED} else None), detail=lambda: h.activation_errors)
    assert ended.status is ExecutionStatus.COMPLETED, h.activation_errors
    _wait(lambda: not h.server._is_run_active(h.session_id))
    watched.over = True
    assert watched.started == ["c1", "c2", "c3", "c4", "c5"]

    requests = [_tail(call.context) for call in model.calls]
    whole = [*requests[-1], {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}]
    for before, after in zip(requests, requests[1:], strict=False):
        assert after[:len(before)] == before
    assert any(message["role"] == "user" and "look at the other one too" in str(message["content"]) for message in whole)

    seen, moments = 0, set()
    for copy in watched.copies:
        found = _resumed(copy, execution.execution_id)
        if found is None:
            assert not copy.started
            continue
        state, sent = found
        assert [_plain(message) for message in sent] == [_plain(message) for message in whole[:len(sent)]]
        assert len(sent) >= seen
        seen = len(sent)
        finished = [message["tool_call_id"] for message in sent if message["role"] == "toolResult"]
        assert (state.repeat_failures, state.failure_results, state.loaded_deferred_tools) == watched.facts[len(finished)]
        cut = state.interrupted_step()
        for call in copy.started:
            if call in finished:
                continue
            step = state.last.steps[call]
            if step.tool_name in READ_ONLY_TOOLS:
                continue
            # It may have changed something, so that must be known before it ran.
            assert step.started is not None
        if cut is not None:
            assert cut[1].tool_call_id not in finished
            assert interrupted_outcome(cut[1]) == ("rerun" if cut[1].tool_name in READ_ONLY_TOOLS else "report")
        moments.add((len(finished), cut[1].tool_call_id if cut else None, sent[-1]["role"] if sent else None))
    assert seen == len(whole) or seen == len(whole) - 1
    assert {cut for _done, cut, _role in moments} >= {"c2", "c3", "c4", "c5", None}
    assert {done for done, _cut, _role in moments} == {0, 1, 2, 3, 4, 5}
    assert _request_of_the_record(h, state.turn["assistant_message_id"]) == [_plain(message) for message in whole]


#: What the end of one response with three calls, their starts and their results add to the journal of the record.
JOURNAL = 60_000


def test_a_response_with_three_calls_writes_little(watched):
    h, model = watched.h, watched.provider
    # Not the first response: with that one the prompt and the tools are kept, once for all requests.
    model.add_response(ScriptedToolCall("bash", {}, "c"))
    model.add_response(ScriptedText("I look."), *(ScriptedToolCall("bash", {"n": n}, f"c{n}") for n in range(3)))
    model.add_response(ScriptedText("Done."))
    execution = _chat(h)
    _wait(lambda: h.store.get_execution(execution.execution_id).status is ExecutionStatus.COMPLETED, detail=lambda: h.activation_errors)
    _wait(lambda: not h.server._is_run_active(h.session_id))
    watched.over = True
    # From the text of the response, which has its own limit, to the last of its results.
    sizes = [(copy.root / "conversations" / h.session_id / "record.sqlite-wal").stat().st_size
             for copy in watched.copies if copy.asked == 2]
    assert len(sizes) == 1 + 1 + 2 * 3
    assert sizes[-1] - sizes[0] <= JOURNAL


def _plain(message: Mapping[str, Any]) -> tuple:
    """What a message says, without the marks a request adds."""
    said = []
    for part in message.get("content") or ():
        if isinstance(part, str):
            said.append(part)
        elif part.get("type") == "text":
            said.append(part["text"])
        elif part.get("type") == "toolCall":
            said.append((part["id"], part["name"], part["arguments"]))
    if message["role"] == "toolResult":
        return ("toolResult", message["tool_call_id"], *said)
    return (message["role"], *said)


def _request_of_the_record(h: Any, reply_id: str) -> list[tuple]:
    """The same messages as ``Record.request`` gives them."""
    folder = h.sessions._session_dir(h.session_id)
    reply = list(Record(folder).request(reply_id))[-1]
    found: list[tuple] = []
    said: list[Any] = []
    results: list[tuple] = []
    for part in reply.parts:
        if part.type in ("text", "thinking"):
            said.append(part.text)
        elif part.type == "call":
            said.append((part.node.attrs["tool_call_id"], part.node.name, json.loads(part.node.seen_input)))
            results.append(("toolResult", part.node.attrs["tool_call_id"], part.seen))
        elif part.type == "steer":
            found.append(("user", part.text))
        elif part.type == "round":
            found += [("assistant", *said), *results]
            said, results = [], []
    return found
