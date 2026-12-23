"""Memory sync runs AFTER the turn it is meant to count.

``write`` is the "a turn finished" trigger in
docs/reference/design/memory/overview.html. The provider deliberately
reads the turn back out of the session store rather than trusting the
arguments — the store is durable and ordered, which is what the write
cursor needs. That makes *when* the hook fires load-bearing: called
before the assistant row is persisted, the threshold check counts a
turn that is missing its reply, and every reply lands one turn late.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import AsyncGenerator
from unittest.mock import patch

import pytest

from openprogram.runtime.conversation import turn_runtime as D
from openprogram.runtime.agent.turns import request as agent_turn_request
from openprogram.runtime.context.session_database import SessionDB
from openprogram.models.providers.types import (
    AssistantMessage,
    AssistantMessageEvent,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    Model,
    TextContent,
    Usage,
)

REPLY = "the answer is 42"


def _msg(text: str = "") -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text)] if text else [],
        api="completion", provider="openai", model="stub",
        timestamp=int(time.time() * 1000), usage=Usage(),
    )


async def _stream(model, context, options) -> AsyncGenerator[AssistantMessageEvent, None]:
    yield EventStart(partial=_msg(""))
    yield EventTextStart(content_index=0, partial=_msg(""))
    yield EventTextDelta(content_index=0, delta=REPLY, partial=_msg(REPLY))
    yield EventTextEnd(content_index=0, content=REPLY, partial=_msg(REPLY))
    final = _msg(REPLY)
    final.usage = Usage(input_tokens=1, output_tokens=1)
    yield EventDone(reason="stop", message=final)


@pytest.fixture
def tmp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionDB:
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    return db


@pytest.fixture(autouse=True)
def stub_model(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(D, "_resolve_model", lambda profile, override=None: Model(
        id="stub", name="stub", api="completion", provider="openai",
        base_url="https://api.openai.com/v1",
    ))
    monkeypatch.setattr(D, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "", "tools": [],
    })


def _run_turn(text: str, *, session_id: str, advance_head: bool = True):
    orig = D._run_loop_blocking

    def _wrapped(*, req, history, on_event, cancel_event, stream_fn=None, **_extra):
        return orig(req=req, history=history, on_event=on_event,
                    cancel_event=cancel_event, stream_fn=_stream)

    with patch.object(D, "_run_loop_blocking", _wrapped):
        return D.process_user_turn(agent_turn_request.TurnRequest(
            session_id=session_id, user_text=text, agent_id="main",
            source="tui", advance_head=advance_head,
        ))


@pytest.fixture
def spy(tmp_db: SessionDB, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """A memory provider that snapshots the session store the moment
    ``write`` fires — the view the real provider goes on to read."""
    calls: list[dict] = []

    class _Provider:
        def search(self, _text, **_kw): return ""
        def system_prompt(self): return ""

        def write(self, messages=None, *, session_id="", force=False):
            calls.append({
                "messages": messages, "force": force,
                "branch": tmp_db.get_branch(session_id),
            })

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: _Provider())
    return calls


def _texts(branch: list[dict], role: str) -> list[str]:
    return [
        m.get("content") or "" for m in branch
        if m.get("role") == role and (m.get("content") or "").strip()
    ]


def test_this_turns_reply_is_already_in_the_store(spy: list[dict]):
    """The regression: the reply must count toward THIS turn's
    threshold check, not the next one's."""
    _run_turn("what is the answer", session_id="sync1")

    D._memory_jobs.join()
    assert len(spy) == 1, "one memory offer per finished turn"
    branch = spy[0]["branch"]
    assert "what is the answer" in _texts(branch, "user")
    assert REPLY in _texts(branch, "assistant"), (
        "write fired while the assistant row was still the empty "
        "placeholder — the reply would be counted a turn late"
    )


def test_the_hook_leaves_the_turns_text_to_the_store(spy: list[dict]):
    """The text is not passed in. The provider reads the branch back
    out of the session store, and gets no ``force`` from this path."""
    _run_turn("what is the answer", session_id="sync2")

    D._memory_jobs.join()
    assert spy[0]["messages"] is None
    assert spy[0]["force"] is False


def test_no_session_id_no_memory_call(monkeypatch: pytest.MonkeyPatch):
    """Nothing to count a turn against — the hook stays out of it."""
    def _boom():
        raise AssertionError("memory must not be consulted without a session")

    monkeypatch.setattr("openprogram.state.memory.get_backend", _boom)
    D._memory_write("")


def test_next_turn_finishes_while_previous_memory_write_waits(tmp_db, monkeypatch):
    from threading import Event
    from contextvars import ContextVar

    started, release, finished = Event(), Event(), Event()
    scope = ContextVar("test_scope", default=None)
    seen = []

    def slow_write(sid):
        seen.append((sid, scope.get()))
        started.set()
        release.wait(5)
        if len(seen) == 2:
            finished.set()

    monkeypatch.setattr(D, "_memory_write", slow_write)
    token = scope.set("first")
    try:
        _run_turn("first", session_id="slow")
        assert started.wait(2)
        scope.set("second")
        _run_turn("second", session_id="slow")
        assert seen == [("slow", "first")]
        assert len(_texts(tmp_db.get_branch("slow"), "assistant")) == 2
    finally:
        release.set()
        scope.reset(token)
    assert finished.wait(2)
    assert seen[-1] == ("slow", "second")


def test_no_turn_waits_for_the_side_work_of_the_turns_before_it(tmp_db, monkeypatch):
    """Title, branch label, topics and memory all wait on their model. Turns
    go on, and the waiting work does not grow with them."""
    from collections import Counter
    from threading import Event, Lock

    from openprogram.models.providers.streaming import background_llm
    from openprogram.runtime.conversation import topics
    from openprogram.runtime.conversation.turn_runtime import titles

    release, lock, waiting, given_up = Event(), Lock(), Counter(), []

    def held(kind, answer=None):
        def wait(*_args, **_kwargs):
            with lock:
                waiting[kind] += 1
            if not release.wait(30):
                given_up.append(kind)
            return answer
        return wait

    monkeypatch.setattr(titles, "generate_title_for_messages", held("title"))
    monkeypatch.setattr(background_llm, "build_background_llm", lambda **_kw: held("branch label"))
    monkeypatch.setattr(topics, "sort_asks", held("topics", True))
    monkeypatch.setattr(D, "_memory_write", held("memory"))
    turns = 20
    try:
        for i in range(turns):
            _run_turn(f"step {i}", session_id="side")
        assert len(_texts(tmp_db.get_branch("side"), "assistant")) == turns
        assert not given_up, "a turn ended only after this gave up waiting"
        # Titles and labels are asked for at turns 1, 6 and 16 only, topics and
        # memory have one worker per conversation.
        assert waiting == {"title": 3, "branch label": 3, "topics": 1, "memory": 1}
    finally:
        release.set()
    D._memory_jobs.join()
    assert waiting["memory"] == turns, "every turn is still offered to memory, in order"


def test_blocked_writer_does_not_stall_another_session(tmp_db, monkeypatch):
    from threading import Event

    started, release, other = Event(), Event(), Event()

    def write(sid):
        if sid == "busy":
            started.set()
            release.wait(8)
        else:
            other.set()

    monkeypatch.setattr(D, "_memory_write", write)
    try:
        _run_turn("first", session_id="busy")
        assert started.wait(2)
        _run_turn("independent", session_id="free")
        assert other.wait(2)
    finally:
        release.set()
        D._memory_jobs.join()


def test_failed_head_commit_never_offers_memory(tmp_db, monkeypatch):
    def fail(**kwargs):
        raise RuntimeError("head commit failed")

    seen = []
    monkeypatch.setattr(D, "finalize_turn", fail)
    monkeypatch.setattr(D, "_memory_write", seen.append)
    with pytest.raises(RuntimeError, match="head commit failed"):
        _run_turn("no commit", session_id="broken")
    D._memory_jobs.join()
    assert seen == []


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_full_queue_yields_between_sessions_and_recovers_from_writer_error(failure):
    from threading import Event

    jobs = D.SessionJobs(workers=1, capacity=2)
    started, release, recovered = Event(), Event(), Event()
    order = []

    def blocked(sid):
        order.append(sid)
        started.set()
        release.wait(5)
        raise failure("provider failed")

    def next_job(sid):
        order.append(sid)
        recovered.set()

    try:
        assert jobs.submit("busy", blocked)
        assert started.wait(2)
        assert jobs.submit("busy", next_job)
        assert jobs.submit("waiting", order.append)
        assert not jobs.submit("overflow", order.append)
    finally:
        release.set()
    assert recovered.wait(2)
    jobs.join()
    assert order == ["busy", "waiting", "busy"]


def test_non_advancing_foreground_reply_finishes_before_memory(tmp_db, monkeypatch):
    from threading import Event

    started, release = Event(), Event()

    def write(sid):
        started.set()
        release.wait(5)

    monkeypatch.setattr(D, "_memory_write", write)
    try:
        _run_turn("no head change", session_id="neutral", advance_head=False)
        assert started.wait(2)
        assert tmp_db.get_session("neutral")["status"] == "done"
    finally:
        release.set()
        D._memory_jobs.join()
