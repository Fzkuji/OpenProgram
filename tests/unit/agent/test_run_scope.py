"""Tests for openprogram.run_scope, OPENPROGRAM_TRACE_DIR, and `openprogram trace show`."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import openprogram
from openprogram import Agent, Runtime, run_scope
from openprogram.interfaces.cli.application import _dispatch_trace_command
from openprogram.interfaces.cli.parser import build_parser
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextEnd,
    EventTextStart,
    Model,
    TextContent,
    Usage,
    UsageCost,
)
from openprogram.runtime.agent.scopes.runtime import execution_scope
from openprogram.runtime.agent.turns.request import current_turn_request
from openprogram.state.store import SessionStore, _store


def _make_fake_runtime(model_name: str = "fake"):
    runtime = Runtime(model="default")
    runtime.api_model = Model(
        id=model_name,
        name=model_name,
        api="completion",
        provider="callable",
        base_url="",
    )
    return runtime


def _make_stream_fn(reply_text: str = "ok", *, input_tokens: int = 12, output_tokens: int = 8):
    async def stream_fn(model, context, options=None):
        usage = Usage(
            input=input_tokens,
            output=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost=UsageCost(total=0.001),
        )
        msg = AssistantMessage(
            content=[TextContent(text=reply_text)],
            api="completion",
            provider="callable",
            model=getattr(model, "id", "fake"),
            usage=usage,
            stop_reason="stop",
            timestamp=int(time.time() * 1000),
        )
        yield EventStart(partial=msg)
        yield EventTextStart(content_index=0, partial=msg)
        yield EventTextEnd(content_index=0, content=reply_text, partial=msg)
        yield EventDone(reason="stop", message=msg)

    return stream_fn


def test_run_scope_reuses_single_runtime_across_consecutive_agent_calls(monkeypatch):
    created = []

    def fake_create_runtime(*, provider=None, model=None, **kwargs):
        rt = _make_fake_runtime(model or "fake")
        created.append((provider, model, rt))
        return rt

    monkeypatch.setattr(
        "openprogram.runtime.agent.runtime.factory.create_runtime",
        fake_create_runtime,
    )

    writer = Agent(instructions="Write concisely.")
    reviewer = Agent(instructions="Review concisely.")
    stream = _make_stream_fn("done")

    with run_scope(model="anthropic/claude-sonnet-4-6") as run:
        assert run.trace_path is None
        r1 = writer("draft 1", stream_fn=stream)
        r2 = reviewer("review 1", stream_fn=stream)
        r3 = writer("draft 2", stream_fn=stream)

    assert (r1, r2, r3) == ("done", "done", "done")
    assert len(created) == 1
    assert created[0][:2] == ("anthropic", "claude-sonnet-4-6")
    assert created[0][2]._closed is True


def test_run_scope_preserves_caller_owned_runtime():
    caller_rt = _make_fake_runtime()
    stream = _make_stream_fn("kept")

    with run_scope(runtime=caller_rt) as run:
        assert run.runtime is caller_rt
        helper = Agent(instructions="Echo.")
        assert helper("hi", stream_fn=stream) == "kept"
        assert helper("again", stream_fn=stream) == "kept"

    assert caller_rt._closed is False
    caller_rt.close()


def test_run_scope_trace_dir_persists_dag_and_allows_reopening(tmp_path):
    trace_dir = tmp_path / "traces"
    stream = _make_stream_fn("summarized", input_tokens=30, output_tokens=15)

    class PipelineAgent(Agent):
        method_options = {
            "summarize": {"name": "summarize", "tool": True},
        }

        def summarize(self, text, runtime=None):
            return runtime.exec(text, stream_fn=stream)

    worker = PipelineAgent(instructions="Summarize")
    caller_rt = _make_fake_runtime()
    try:
        with run_scope(trace_dir=trace_dir, session_id="job-1", runtime=caller_rt) as run:
            assert run.trace_path == trace_dir
            assert run.session_id == "job-1"
            req = current_turn_request.get()
            assert req is not None and req.agent_id == "standalone" and req.source == "python"
            assert worker.summarize("alpha") == "summarized"
            assert worker("beta", stream_fn=stream) == "summarized"

        assert trace_dir.is_dir()
        assert (trace_dir / "conversations" / "job-1" / "record.sqlite").is_file()

        # Reopening the same trace_dir + session_id appends cleanly without error.
        with run_scope(trace_dir=trace_dir, session_id="job-1", runtime=caller_rt) as resumed:
            assert resumed.trace_path == trace_dir
            assert resumed.session_id == "job-1"
            assert worker.summarize("gamma") == "summarized"

        reopened = SessionStore(trace_dir)
        try:
            nodes = reopened.get_nodes("job-1")
            code_nodes = [n for n in nodes if n.is_code()]
            llm_nodes = [n for n in nodes if n.is_llm()]
            assert [n.name for n in code_nodes] == ["summarize", "summarize"]
            assert len(llm_nodes) == 3
            assert llm_nodes[0].caller == code_nodes[0].id
            assert llm_nodes[2].caller == code_nodes[1].id
            assert llm_nodes[0].metadata["usage"]["input_tokens"] == 30
            assert llm_nodes[0].metadata["usage"]["output_tokens"] == 15
        finally:
            reopened.close()
    finally:
        caller_rt.close()


def test_openprogram_trace_dir_env_for_run_scope_and_execution_scope(tmp_path, monkeypatch):
    env_dir = tmp_path / "env_traces"
    monkeypatch.setenv("OPENPROGRAM_TRACE_DIR", str(env_dir))
    caller_rt = _make_fake_runtime()
    stream = _make_stream_fn("env-ok", input_tokens=20, output_tokens=5)

    try:
        with run_scope(runtime=caller_rt) as run:
            assert run.trace_path == env_dir
            helper = Agent(instructions="Test")
            assert helper("call 1", stream_fn=stream) == "env-ok"

        assert env_dir.is_dir()
        # Bare Agent(...) uses execution_scope and inherits OPENPROGRAM_TRACE_DIR.
        bare = Agent(instructions="Bare", runtime=caller_rt)
        assert bare("call 2", stream_fn=stream) == "env-ok"

        # Explicit trace_dir=False overrides OPENPROGRAM_TRACE_DIR and cleans up temp dir.
        temp_roots = []
        with run_scope(trace_dir=False, runtime=caller_rt) as ephemeral:
            assert ephemeral.trace_path is None
            temp_roots.append(Path(ephemeral.store.root_path))
            assert temp_roots[0].is_dir()
            assert bare("call 3", stream_fn=stream) == "env-ok"
        assert not temp_roots[0].exists()

        # Verify persisted sessions exist for both run_scope and execution_scope calls.
        reopened = SessionStore(env_dir)
        try:
            sessions = reopened.list_sessions(include_archived=True, limit=100)
            assert len(sessions) == 2
            total_llm = sum(
                len([n for n in reopened.get_nodes(s["id"]) if n.is_llm()])
                for s in sessions
            )
            assert total_llm == 2
        finally:
            reopened.close()
    finally:
        caller_rt.close()


def test_default_scope_without_trace_dir_deletes_temp_dir(monkeypatch):
    monkeypatch.delenv("OPENPROGRAM_TRACE_DIR", raising=False)
    caller_rt = _make_fake_runtime()
    stream = _make_stream_fn("temp-ok")

    try:
        with run_scope(runtime=caller_rt) as run:
            assert run.trace_path is None
            temp_root = Path(run.store.root_path)
            assert temp_root.is_dir()
            assert Agent(instructions="Temp", runtime=caller_rt)("hi", stream_fn=stream) == "temp-ok"
        assert not temp_root.exists()
        assert _store.get() is None

        # execution_scope without env keeps identical ephemeral temp dir cleanup.
        with execution_scope(runtime=caller_rt):
            exec_root = Path(_store.get().store.root_path)
            assert exec_root.is_dir()
        assert not exec_root.exists()
    finally:
        caller_rt.close()


def test_trace_show_cli_prints_call_tree_and_usage(tmp_path, capsys):
    trace_dir = tmp_path / "cli_traces"
    stream = _make_stream_fn("cli-ok", input_tokens=40, output_tokens=10)

    class CliTestAgent(Agent):
        method_options = {
            "analyze": {"name": "analyze", "tool": True},
        }

        def analyze(self, text, runtime=None):
            return runtime.exec(text, stream_fn=stream)

    agent_inst = CliTestAgent(instructions="Analyze")
    caller_rt = _make_fake_runtime()
    try:
        with run_scope(trace_dir=trace_dir, session_id="sess-a", runtime=caller_rt):
            assert agent_inst.analyze("one") == "cli-ok"
            assert agent_inst("two", stream_fn=stream) == "cli-ok"
    finally:
        caller_rt.close()

    # Stamp explicit cost on one llm node to verify cost aggregation alongside tokens.
    store = SessionStore(trace_dir)
    try:
        llm_nodes = [n for n in store.get_nodes("sess-a") if n.is_llm()]
        store.update_node(
            "sess-a",
            llm_nodes[0].id,
            metadata={"usage": {**llm_nodes[0].metadata["usage"], "cost_usd": 0.0025}},
        )
    finally:
        store.close()

    parser = build_parser()
    text_args = parser.parse_args(["trace", "show", str(trace_dir)])
    with pytest.raises(SystemExit) as exit_info:
        _dispatch_trace_command(text_args)
    assert exit_info.value.code == 0
    out_text = capsys.readouterr().out
    assert "sess-a" in out_text
    assert "[code] analyze" in out_text
    assert "[llm]" in out_text
    assert "status=completed" in out_text
    assert "input_tokens=80" in out_text
    assert "output_tokens=20" in out_text
    assert "total_tokens=100" in out_text
    assert "$0.0025" in out_text

    json_args = parser.parse_args(["trace", "show", str(trace_dir), "--session", "sess-a", "--json"])
    with pytest.raises(SystemExit) as json_exit:
        _dispatch_trace_command(json_args)
    assert json_exit.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_count"] == 1
    assert payload["usage"]["input_tokens"] == 80
    assert payload["usage"]["output_tokens"] == 20
    assert payload["usage"]["total_tokens"] == 100
    assert payload["usage"]["cost_usd"] == pytest.approx(0.0025)
    assert payload["usage"]["llm_calls"] == 2
    assert payload["usage"]["code_calls"] == 1
    nodes = payload["sessions"][0]["nodes"]
    code_node = next(n for n in nodes if n["role"] == "code")
    child_llm = next(n for n in nodes if n["caller"] == code_node["id"])
    assert code_node["depth"] == 0
    assert child_llm["depth"] == 1
    assert child_llm["status"] == "completed"


def test_trace_show_cli_handles_missing_and_empty_dirs(tmp_path, capsys):
    parser = build_parser()

    missing_dir = tmp_path / "does_not_exist"
    missing_args = parser.parse_args(["trace", "show", str(missing_dir)])
    with pytest.raises(SystemExit) as missing_exit:
        _dispatch_trace_command(missing_args)
    assert missing_exit.value.code == 1
    assert "does not exist" in capsys.readouterr().err
    assert not missing_dir.exists()

    empty_dir = tmp_path / "empty_traces"
    empty_dir.mkdir()
    empty_args = parser.parse_args(["trace", "show", str(empty_dir)])
    with pytest.raises(SystemExit) as empty_exit:
        _dispatch_trace_command(empty_args)
    assert empty_exit.value.code == 1
    assert "no trace sessions" in capsys.readouterr().err.lower()
