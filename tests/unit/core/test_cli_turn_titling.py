"""CLI chat turn aligns with the unified two-phase session naming.

The CLI runs each turn as a bare ``rt.exec`` and persists via
``webui.persistence`` (a facade over ``default_db()``). Previously it
stamped ``title=message[:50]`` plus a permanent ``_titled=True`` lock,
which opted CLI sessions out of LLM renaming forever.

After the fix the CLI:
  * creates the session with an empty title (no ``_titled`` lock), and
  * calls ``_maybe_auto_title`` so phase 1 stamps a truncated
    placeholder and phase 2 (background, LLM) can rename later — the
    same hook the dispatcher's ``finalize_turn`` uses.

These tests mock ``build_background_llm`` to None so the phase-2 daemon
thread no-ops; we assert phase-1 behavior synchronously.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.interfaces.cli.repl.turn import _run_turn_with_history
from openprogram.runtime.context.session_database import SessionDB


@pytest.fixture
def tmp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionDB:
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    return db


@pytest.fixture(autouse=True)
def _stub_runtime_and_llm(monkeypatch: pytest.MonkeyPatch):
    # rt.exec returns a fixed reply; no real provider call.
    fake_rt = SimpleNamespace(
        exec=lambda *, content, toolset="full", **kwargs: "ack",
        on_stream=None,
    )
    monkeypatch.setattr(
        "openprogram.runtime.agent_registry.runtime_registry.get_runtime_for",
        lambda agent: fake_rt,
    )
    monkeypatch.setattr(
        "openprogram.runtime.context.prompt_assembly.components.build_system_prompt",
        lambda agent: "",
    )
    # Phase-2 LLM unavailable → background thread no-ops, leaving the
    # phase-1 truncated title in place for a deterministic assertion.
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.background_llm.build_background_llm",
        lambda: None,
    )


def _agent():
    return SimpleNamespace(id="main")


def test_cli_first_turn_stamps_phase1_title_no_lock(tmp_db: SessionDB) -> None:
    _run_turn_with_history(_agent(), "s1", "What is the weather today?")

    sess = tmp_db.get_session("s1")
    assert sess is not None
    # Phase 1: truncated placeholder from the first user message.
    assert sess["title"] == "What is the weather today?"
    # Phase-2 ownership flag set; legacy lock must NOT be set so the
    # session stays eligible for LLM renaming.
    assert sess["extra_meta"].get("_auto_titled") is True
    assert sess["extra_meta"].get("_titled") is not True


def test_cli_first_turn_truncates_long_message(tmp_db: SessionDB) -> None:
    _run_turn_with_history(_agent(), "s1", "x" * 200)

    sess = tmp_db.get_session("s1")
    assert sess["title"].endswith("…")
    assert len(sess["title"]) == 51  # 50 chars + ellipsis


def test_cli_does_not_relock_existing_session(tmp_db: SessionDB) -> None:
    # User renamed and locked the session out-of-band.
    tmp_db.create_session("s1", "main")
    tmp_db.update_session("s1", title="Custom Title", _user_titled=True)

    _run_turn_with_history(_agent(), "s1", "completely different topic")

    sess = tmp_db.get_session("s1")
    assert sess["title"] == "Custom Title"


def test_cli_repl_turn_provides_tools_for_non_streaming_and_streaming(
    tmp_db: SessionDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import time

    from rich.console import Console

    from openprogram import Runtime
    from openprogram.models.providers.types import (
        AssistantMessage,
        EventDone,
        EventStart,
        EventTextEnd,
        EventTextStart,
        Model,
        TextContent,
    )
    from openprogram.runtime.agent.runtime.shared import _current_stream_fn

    seen_tools: list[list[str]] = []

    async def stream_fn(model, context, options=None):
        seen_tools.append([t.name for t in (context.tools or ())])
        final = AssistantMessage(
            content=[TextContent(text="ok")],
            api="completion",
            provider="callable",
            model="fake",
            stop_reason="stop",
            timestamp=int(time.time() * 1000),
        )
        yield EventStart(partial=final)
        yield EventTextStart(content_index=0, partial=final)
        yield EventTextEnd(content_index=0, content="ok", partial=final)
        yield EventDone(reason="stop", message=final)

    rt = Runtime(model="default")
    rt.api_model = Model(
        id="fake",
        name="fake",
        api="completion",
        provider="callable",
        base_url="",
    )
    monkeypatch.setattr(
        "openprogram.runtime.agent_registry.runtime_registry.get_runtime_for",
        lambda agent: rt,
    )

    token = _current_stream_fn.set(stream_fn)
    try:
        # 1. Non-streaming REPL / --print path (no console)
        _run_turn_with_history(_agent(), "s-repl-plain", "list files")
        assert len(seen_tools) == 1
        assert "read" in seen_tools[0]

        # 2. Streaming REPL path (Rich Console)
        console = Console(file=io.StringIO(), force_terminal=False)
        _run_turn_with_history(_agent(), "s-repl-stream", "list files", console=console)
        assert len(seen_tools) == 2
        assert "read" in seen_tools[1]

        # 3. Agent with tools={"mode": "none"} still opts out cleanly
        no_tools_agent = SimpleNamespace(id="chat-only", tools={"mode": "none"})
        _run_turn_with_history(no_tools_agent, "s-repl-none", "hello")
        assert seen_tools[2] == []
    finally:
        _current_stream_fn.reset(token)
        rt.close()
