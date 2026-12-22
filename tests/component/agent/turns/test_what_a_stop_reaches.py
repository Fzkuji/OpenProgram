"""What a stop of a chat turn reaches, and what it leaves alone.

A run ends when whoever started it wants it to end. The turn has its own stop,
which a script's ``cancel_scope`` around it becomes. Everything else that can
be cancelled in the same process is not the turn's end: the Worker closing (a
durable safe point decides where the turn rests), work a tool had started
itself, the provider's own connection. And what the turn calls after its reply
is stored is not stopped with it.
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from openprogram import cancel_scope
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextStart,
    Model,
    TextContent,
    ToolCall,
    Usage,
)
from openprogram.programs._host import runtime as registry
from openprogram.programs._host.runtime import function
from openprogram.runtime.agent import tool_execution
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation import memory_agent, run_control
from openprogram.runtime.conversation import turn_runtime as turns
from openprogram.runtime.execution.run_control import reset_current_session_id, set_current_session_id
from openprogram.runtime.execution.run_control.wakeups import set_and_fire
from openprogram.runtime.permissions.authority import local_owner_authority


def _model(*_args, **_kwargs) -> Model:
    return Model(id="stub", name="stub", api="completion", provider="openai", base_url="https://invalid.test/v1")


def _message(*content) -> AssistantMessage:
    calls = any(isinstance(item, ToolCall) for item in content)
    return AssistantMessage(
        content=[TextContent(text=item) if isinstance(item, str) else item for item in content],
        api="completion", provider="openai", model="stub", usage=Usage(input=5, output=2),
        stop_reason="toolUse" if calls else "stop", timestamp=0,
    )


def _answers(*replies, seen=None):
    """A model that answers ``replies`` in turn; ``seen`` collects the tool results of each request."""
    left = list(replies)

    async def stream(model, context, options=None):
        if seen is not None:
            seen.append(["".join(getattr(part, "text", "") for part in message.content)
                         for message in context.messages if getattr(message, "role", "") == "toolResult"])
        reply = left.pop(0)
        yield EventStart(partial=reply)
        yield EventDone(reason=reply.stop_reason, message=reply)

    return stream


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionDB:
    store = SessionDB(tmp_path / "sessions-git")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr(turns, "_resolve_model", _model)
    store.create_session("c1", "main", title="t")
    return store


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch):
    """Register the test's own tools, and give the turn exactly those."""
    saved = (dict(registry._registry), {k: set(v) for k, v in registry._toolset_membership.items()})
    registry._registry.clear()
    registry._toolset_membership.clear()
    tool_execution._cache.clear()
    monkeypatch.setattr("openprogram.programs._exposed_set", lambda: None)
    monkeypatch.setattr(turns, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "be brief", "tools": sorted(registry._registry)})
    yield function
    registry._registry.clear()
    registry._toolset_membership.clear()
    tool_execution._cache.clear()
    registry._registry.update(saved[0])
    registry._toolset_membership.update(saved[1])


def _turn(monkeypatch, stream, *, cancel_event=None, on_event=None):
    run = turns._run_loop_blocking
    monkeypatch.setattr(turns, "_run_loop_blocking", lambda **kwargs: run(**{**kwargs, "stream_fn": stream}))
    return turns.process_user_turn(
        TurnRequest(session_id="c1", user_text="question", agent_id="main", source="tui",
                    permission_mode="bypass", **local_owner_authority()),
        cancel_event=cancel_event, on_event=on_event,
    )


def _reply(db: SessionDB) -> dict:
    return [message for message in db.get_messages("c1") if message["role"] == "assistant"][-1]


@pytest.mark.parametrize("cut_by", ["the user", "the worker closing"])
def test_the_memory_writer_a_cut_turn_calls_runs_to_its_end(db, tools, monkeypatch, cut_by):
    """A returned partial reply is offered after commit, independent of its stop signal."""
    stop, wrote, finished, frames = threading.Event(), [], [], []
    finish = turns.finalize_turn
    monkeypatch.setattr(turns, "finalize_turn", lambda *a, **k: (finished.append(1), finish(*a, **k))[1])
    monkeypatch.setattr(memory_agent, "_default_model", _model)

    class Memory:
        def search(self, _text, **_kw):
            return ""

        def system_prompt(self):
            return ""

        def write(self, messages=None, *, session_id="", force=False):
            agent = memory_agent.OpenProgramAgent(stream_fn=_answers(_message("[]")))
            wrote.append(agent.run(prompt="what is new", system_prompt="", cwd=Path.cwd()).text)

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Memory())

    async def half_a_story(model, context, options=None):
        yield EventStart(partial=_message())
        yield EventTextStart(content_index=0, partial=_message(""))
        yield EventTextDelta(content_index=0, delta="Once upon", partial=_message("Once upon"))
        if cut_by == "the user":
            set_and_fire(stop)
            await asyncio.Event().wait()
        run_control.begin_worker_shutdown()
        yield EventDone(reason="stop", message=_message("Once upon"))

    # As the production driver does around the whole turn.
    run_control.register_cancel_event("c1", stop)
    bound = set_current_session_id("c1")
    try:
        result = _turn(monkeypatch, half_a_story, cancel_event=stop, on_event=frames.append)
        turns._memory_jobs.join()
    finally:
        reset_current_session_id(bound)
        run_control.unregister_cancel_event("c1", stop)
        run_control.reset_worker_shutdown()

    assert wrote == ["[]"]
    assert finished == [1]
    assert result.final_text == "Once upon"
    assert result.stopped is (cut_by == "the user")
    assert any((frame.get("data") or {}).get("type") == "result" for frame in frames)


def test_a_worker_that_begins_to_close_does_not_cut_a_turn_between_two_steps(db, tools, monkeypatch):
    """Where a turn rests for a restart is the safe points' decision, not the loop's."""
    ran, asked = [], []

    @tools(name="look", description="Look")
    def look(path: str) -> str:
        """Look."""
        ran.append(path)
        run_control.begin_worker_shutdown()
        return f"saw {path}"

    try:
        result = _turn(monkeypatch, _answers(
            _message("Let me look.", ToolCall(id="1", name="look", arguments={"path": "a"}),
                     ToolCall(id="2", name="look", arguments={"path": "b"})),
            _message("The full answer."), seen=asked))
    finally:
        run_control.reset_worker_shutdown()

    assert ran == ["a", "b"]
    assert asked == [[], ["saw a", "saw b"]]
    assert (result.final_text, result.stopped, result.failed) == ("Let me look.\n\nThe full answer.", False, False)


@pytest.mark.parametrize("own_stop", [True, False], ids=["with a stop of its own", "with none"])
def test_a_script_that_stops_around_a_turn_stops_it_as_the_user_does(db, tools, monkeypatch, own_stop):
    """No further step, and what the turn had said is kept."""
    stop, ran = threading.Event(), []

    @tools(name="look", description="Look")
    def look(path: str) -> str:
        """Look."""
        ran.append(path)
        stop.set()
        return f"saw {path}"

    with cancel_scope(stop):
        result = _turn(monkeypatch, _answers(
            _message("Let me look.", ToolCall(id="1", name="look", arguments={"path": "a"}),
                     ToolCall(id="2", name="look", arguments={"path": "b"})),
            _message("The full answer.")), cancel_event=threading.Event() if own_stop else None)

    reply = _reply(db)
    assert ran == ["a"]
    assert (result.final_text, result.stopped) == ("Let me look.", True)
    assert (reply["content"], reply["status"]) == ("Let me look.", "cancelled")


def test_a_tool_whose_own_work_was_cancelled_has_failed_and_the_turn_goes_on(db, tools, monkeypatch):
    asked = []

    @tools(name="fetch", description="Fetch")
    async def fetch(path: str) -> str:
        """Fetch."""
        connection = asyncio.ensure_future(asyncio.Event().wait())
        asyncio.get_running_loop().call_soon(connection.cancel)
        await connection
        return "never"

    result = _turn(monkeypatch, _answers(
        _message("Let me look.", ToolCall(id="1", name="fetch", arguments={"path": "a"})),
        _message("It could not be fetched."), seen=asked))

    assert asked == [[], ["fetch did not finish: work it had started itself was cancelled."]]
    assert (result.final_text, result.stopped, result.failed) == (
        "Let me look.\n\nIt could not be fetched.", False, False)
    assert _reply(db)["status"] == "completed"


def test_a_reply_whose_own_connection_was_cancelled_has_failed(db, tools, monkeypatch):
    """It is not a finished reply that happens to say nothing more."""
    async def cut(model, context, options=None):
        yield EventStart(partial=_message())
        yield EventTextStart(content_index=0, partial=_message(""))
        yield EventTextDelta(content_index=0, delta="Once upon", partial=_message("Once upon"))
        raise asyncio.CancelledError()

    result = _turn(monkeypatch, cut)

    assert (result.stopped, result.failed) == (False, True)
    assert "was cancelled" in result.error
    assert _reply(db)["status"] not in ("completed", "cancelled")
