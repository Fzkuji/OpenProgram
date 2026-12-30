"""Unit tests for event-driven ``wait_agents`` barrier and read-only specialist presets."""
from __future__ import annotations

import asyncio
import importlib
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    TextContent,
    ToolCall,
)
from openprogram.programs.tools.agents.agent.job_output.job_output import (
    _wait_agents_impl,
    wait_agents,
)
from openprogram.runtime.agent.loop.streaming import EventStream
from openprogram.runtime.agent.loop.tool_dispatch import _execute_tool_calls
from openprogram.runtime.agent_registry import builtin_agents, delegation, manager
from openprogram.runtime.jobs.runner.service import JobRunner
from openprogram.runtime.jobs.types import Job, JobStatus, is_terminal
from openprogram.state.subagent_envelope import (
    READ_ONLY_DENIED_TOOLS,
    SubagentBudgetEnvelope,
    SubagentEnvelopeTracker,
    bind_subagent_envelope,
    clear_envelope_trackers,
    current_subagent_envelope,
    get_envelope_tracker,
    narrow_envelope,
)


class _EventedFakeRunner:
    """In-memory JobRunner harness exercising the real event-barrier methods."""

    await_jobs = JobRunner.await_jobs
    await_jobs_async = JobRunner.await_jobs_async
    subscribe_job_events = JobRunner.subscribe_job_events
    _notify_job_waiters = JobRunner._notify_job_waiters

    def __init__(self, jobs: dict[str, Job] | None = None) -> None:
        self._lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._terminal_waiters: dict[int, tuple[frozenset[str] | None, Any]] = {}
        self._terminal_waiter_seq = 0
        self.jobs: dict[str, Job] = dict(jobs or {})
        self.stopped: dict[str, Any] = {}
        self.get_job_calls: list[str] = []

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            self.get_job_calls.append(job_id)
            return self.jobs.get(job_id)

    def list_jobs(
        self,
        session_id: str | None = None,
        *,
        status_filter: set[JobStatus] | None = None,
        limit: int | None = None,
    ) -> list[Job]:
        with self._lock:
            rows = [
                j
                for j in self.jobs.values()
                if (not session_id or j.parent_session_id == session_id)
                and (status_filter is None or j.status in status_filter)
            ]
        if limit is not None:
            rows = rows[:limit]
        return rows

    def stopped_execution(self, job_id: str) -> Any:
        with self._lock:
            return self.stopped.get(job_id)

    def _local_owner_will_project_completed(self, _job_id: str) -> bool:
        return False

    def complete(
        self,
        job_id: str,
        *,
        status: JobStatus = JobStatus.COMPLETED,
        result_text: str | None = None,
        error: str | None = None,
        reason_code: str | None = None,
    ) -> None:
        with self._lock:
            job = self.jobs[job_id]
            job.status = status
            if result_text is not None:
                job.result_text = result_text
            if error is not None:
                job.error = error
            if reason_code is not None:
                job.reason_code = reason_code
            job.completed_at = time.time()
        self._notify_job_waiters(job_id)

    def mark_stopped(
        self,
        job_id: str,
        status_value: str = "paused",
        reason_code: str = "wait_open",
    ) -> None:
        with self._lock:
            self.stopped[job_id] = SimpleNamespace(
                status=SimpleNamespace(value=status_value),
                reason_code=reason_code,
            )
        self._notify_job_waiters(job_id)


def _make_job(
    job_id: str,
    *,
    session_id: str = "s1",
    status: JobStatus = JobStatus.RUNNING,
    label: str = "",
    result_text: str | None = None,
    error: str | None = None,
) -> Job:
    return Job(
        id=job_id,
        parent_session_id=session_id,
        prompt=f"task {job_id}",
        agent_id="main",
        label=label or job_id,
        status=status,
        wait=False,
        result_text=result_text,
        error=error,
        head_id=f"head_{job_id}" if is_terminal(status) else None,
        started_at=time.time(),
        completed_at=time.time() if is_terminal(status) else None,
    )


# ---------------------------------------------------------------------------
# 1. Event-driven wait_agents barrier unit tests
# ---------------------------------------------------------------------------


def test_wait_agents_wakes_immediately_on_first_of_n_completion(monkeypatch):
    consumed: list[str] = []
    monkeypatch.setattr("openprogram.runtime.jobs.notices.consume", lambda job: consumed.append(job.id))
    monkeypatch.setattr("openprogram.state.memory.policy.consume_node", lambda _sid, _hid: None)
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )

    runner = _EventedFakeRunner({
        "j1": _make_job("j1", label="alpha"),
        "j2": _make_job("j2", label="beta"),
        "j3": _make_job("j3", label="gamma"),
    })

    async def _run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.02, lambda: runner.complete("j2", result_text="beta done"))
        t0 = time.monotonic()
        res = await _wait_agents_impl(
            ids=["j1", "j2", "j3"],
            timeout_ms=5_000,
            wait_all=False,
            runner=runner,
        )
        return res, time.monotonic() - t0

    res, elapsed = asyncio.run(_run())
    assert elapsed < 1.5, f"expected immediate wakeup, took {elapsed:.3f}s"
    assert not res.is_error
    assert res.details["wake_reason"] == "completed"
    assert [item["job_id"] for item in res.details["completed"]] == ["j2"]
    assert res.details["completed"][0]["result_text"] == "beta done"
    assert [item["job_id"] for item in res.details["still_running"]] == ["j1", "j3"]
    assert consumed == ["j2"]
    text = res.content[0].text
    assert 'id="j2"' in text and "beta done" in text and "j1" in text and "j3" in text


def test_wait_agents_wait_all_waits_for_every_job(monkeypatch):
    consumed: list[str] = []
    monkeypatch.setattr("openprogram.runtime.jobs.notices.consume", lambda job: consumed.append(job.id))
    monkeypatch.setattr("openprogram.state.memory.policy.consume_node", lambda _sid, _hid: None)
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )

    runner = _EventedFakeRunner({
        "j1": _make_job("j1", label="first"),
        "j2": _make_job("j2", label="second"),
        "j3": _make_job("j3", label="third"),
    })

    async def _run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.01, lambda: runner.complete("j1", result_text="r1"))
        loop.call_later(0.02, lambda: runner.complete("j2", status=JobStatus.ERRORED, error="boom"))
        loop.call_later(0.03, lambda: runner.complete("j3", result_text="r3"))
        t0 = time.monotonic()
        res = await _wait_agents_impl(
            ids=["j1", "j2", "j3"],
            timeout_ms=5_000,
            wait_all=True,
            runner=runner,
        )
        return res, time.monotonic() - t0

    res, elapsed = asyncio.run(_run())
    assert elapsed < 1.5
    assert not res.is_error
    assert res.details["wake_reason"] == "all_completed"
    assert [item["job_id"] for item in res.details["completed"]] == ["j1", "j2", "j3"]
    assert res.details["still_running"] == []
    assert consumed == ["j1", "j2", "j3"]


def test_wait_agents_wakes_immediately_on_steer_and_cancel_events(monkeypatch):
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )
    runner = _EventedFakeRunner({"j1": _make_job("j1")})

    async def _run_steer():
        loop = asyncio.get_running_loop()
        steer_ev = asyncio.Event()
        loop.call_later(0.02, steer_ev.set)
        t0 = time.monotonic()
        res = await _wait_agents_impl(
            ids=["j1"],
            timeout_ms=5_000,
            wait_all=False,
            steer_event=steer_ev,
            runner=runner,
        )
        return res, time.monotonic() - t0

    res_steer, elapsed_steer = asyncio.run(_run_steer())
    assert elapsed_steer < 1.5
    assert res_steer.details["wake_reason"] == "steer"
    assert [item["job_id"] for item in res_steer.details["still_running"]] == ["j1"]

    async def _run_cancel():
        loop = asyncio.get_running_loop()
        cancel_ev = asyncio.Event()
        loop.call_later(0.02, cancel_ev.set)
        t0 = time.monotonic()
        res = await _wait_agents_impl(
            ids=["j1"],
            timeout_ms=5_000,
            wait_all=False,
            cancel=cancel_ev,
            runner=runner,
        )
        return res, time.monotonic() - t0

    res_cancel, elapsed_cancel = asyncio.run(_run_cancel())
    assert elapsed_cancel < 1.5
    assert res_cancel.details["wake_reason"] == "cancelled"
    assert [item["job_id"] for item in res_cancel.details["still_running"]] == ["j1"]


def test_wait_agents_timeout_returns_partial_status_and_zero_timeout_peeks(monkeypatch):
    monkeypatch.setattr("openprogram.runtime.jobs.notices.consume", lambda _job: None)
    monkeypatch.setattr("openprogram.state.memory.policy.consume_node", lambda _sid, _hid: None)
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )

    runner = _EventedFakeRunner({
        "j_done": _make_job("j_done", status=JobStatus.COMPLETED, result_text="ready"),
        "j_slow": _make_job("j_slow", status=JobStatus.RUNNING),
    })

    res = asyncio.run(
        _wait_agents_impl(ids=["j_done", "j_slow"], timeout_ms=40, wait_all=True, runner=runner)
    )
    assert not res.is_error
    assert res.details["wake_reason"] == "timeout"
    assert [item["job_id"] for item in res.details["completed"]] == ["j_done"]
    assert [item["job_id"] for item in res.details["still_running"]] == ["j_slow"]

    t0 = time.monotonic()
    peek = asyncio.run(
        _wait_agents_impl(ids=["j_slow"], timeout_ms=0, wait_all=False, runner=runner)
    )
    assert (time.monotonic() - t0) < 0.5
    assert peek.details["wake_reason"] == "timeout"
    assert [item["job_id"] for item in peek.details["still_running"]] == ["j_slow"]


def test_wait_agents_handles_unknown_finished_stopped_discovery_and_ownership(monkeypatch):
    monkeypatch.setattr("openprogram.runtime.jobs.notices.consume", lambda _job: None)
    monkeypatch.setattr("openprogram.state.memory.policy.consume_node", lambda _sid, _hid: None)
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )

    runner = _EventedFakeRunner({
        "j_done": _make_job("j_done", status=JobStatus.COMPLETED, result_text="already done"),
        "j_run": _make_job("j_run", status=JobStatus.RUNNING),
        "j_paused": _make_job("j_paused", status=JobStatus.RUNNING),
    })
    runner.mark_stopped("j_paused", status_value="paused", reason_code="wait_open")

    # 1) All unknown IDs -> immediate error with unknown list
    t0 = time.monotonic()
    res_unknown = asyncio.run(
        _wait_agents_impl(ids=["j_missing_1", "j_missing_2"], timeout_ms=5_000, runner=runner)
    )
    assert (time.monotonic() - t0) < 0.5
    assert res_unknown.is_error
    assert res_unknown.details["wake_reason"] == "unknown"
    assert res_unknown.details["unknown"] == ["j_missing_1", "j_missing_2"]

    # 2) Mix of already-finished + running + unknown -> immediate completion
    res_mix = asyncio.run(
        _wait_agents_impl(ids=["j_done", "j_run", "j_missing"], timeout_ms=5_000, runner=runner)
    )
    assert not res_mix.is_error
    assert res_mix.details["wake_reason"] == "completed"
    assert [i["job_id"] for i in res_mix.details["completed"]] == ["j_done"]
    assert [i["job_id"] for i in res_mix.details["still_running"]] == ["j_run"]
    assert res_mix.details["unknown"] == ["j_missing"]

    # 3) Stopped/paused job wakes barrier immediately
    res_paused = asyncio.run(
        _wait_agents_impl(ids=["j_paused", "j_run"], timeout_ms=5_000, runner=runner)
    )
    assert res_paused.details["wake_reason"] == "completed"
    assert [i["job_id"] for i in res_paused.details["stopped"]] == ["j_paused"]

    # 4) ids=None auto-discovers active jobs; empty returns no_active_jobs
    empty_runner = _EventedFakeRunner({})
    res_empty = asyncio.run(
        _wait_agents_impl(ids=None, timeout_ms=5_000, session_id="s1", runner=empty_runner)
    )
    assert not res_empty.is_error
    assert res_empty.details["wake_reason"] == "no_active_jobs"

    # 5) Ownership denial fails closed
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda jid, tool: f"[{tool} error] job {jid} was not dispatched by this session",
    )
    res_denied = asyncio.run(
        _wait_agents_impl(ids=["j_done"], timeout_ms=5_000, runner=runner)
    )
    assert res_denied.is_error
    assert "was not dispatched by this session" in res_denied.content[0].text


def test_wait_agents_zero_busy_polling(monkeypatch):
    """Neither time.sleep nor asyncio.sleep is called, and get_job is O(1) — not polled."""
    monkeypatch.setattr("openprogram.runtime.jobs.notices.consume", lambda _job: None)
    monkeypatch.setattr("openprogram.state.memory.policy.consume_node", lambda _sid, _hid: None)
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )

    runner = _EventedFakeRunner({"j1": _make_job("j1")})

    async def _run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, lambda: runner.complete("j1", result_text="event woke"))

        def _forbid_sleep(*_a, **_kw):
            raise AssertionError("busy polling via time.sleep is forbidden")

        async def _forbid_async_sleep(*_a, **_kw):
            raise AssertionError("busy polling via asyncio.sleep is forbidden")

        monkeypatch.setattr(time, "sleep", _forbid_sleep)
        monkeypatch.setattr(asyncio, "sleep", _forbid_async_sleep)
        return await _wait_agents_impl(ids=["j1"], timeout_ms=3_000, runner=runner)

    res = asyncio.run(_run())
    assert res.details["wake_reason"] == "all_completed"
    # Initial check + post-wakeup check = at most 2 reads (NOT a polling loop).
    assert len(runner.get_job_calls) <= 2, f"unexpected polling reads: {len(runner.get_job_calls)}"


# ---------------------------------------------------------------------------
# 2. Built-in read-only specialist presets (explorer & verifier)
# ---------------------------------------------------------------------------


def test_explorer_and_verifier_presets_definitions_tools_and_model_tier(monkeypatch):
    assert {"explorer", "verifier"} <= set(builtin_agents.BUILTIN_IDS)
    assert set(builtin_agents.SPECIALIST_PRESETS) == {"explorer", "verifier"}

    explorer = builtin_agents.specialist_preset("explorer")
    verifier = builtin_agents.specialist_preset("verifier")
    assert explorer is not None and verifier is not None
    assert builtin_agents.specialist_preset("EXPLORER") is explorer
    assert builtin_agents.specialist_preset("Verifier") is verifier
    assert builtin_agents.specialist_preset("nonexistent") is None

    # Explorer has fast search/read tools including semble_search, zero write tools
    assert {"read", "grep", "glob", "list", "semble_search", "repo_code_graph"} <= set(explorer.allowed_tools)
    assert not (set(explorer.allowed_tools) & delegation.WRITE_TOOLS)
    assert not (set(explorer.allowed_tools) & READ_ONLY_DENIED_TOOLS)

    # Verifier has read/diff/code inspection tools, structured PASS/FAIL prompt, zero write tools
    assert {"read", "grep", "glob", "list", "semble_search", "lsp_diagnostics"} <= set(verifier.allowed_tools)
    assert not (set(verifier.allowed_tools) & delegation.WRITE_TOOLS)
    assert not (set(verifier.allowed_tools) & READ_ONLY_DENIED_TOOLS)
    assert "PASS" in verifier.system_prompt and "FAIL" in verifier.system_prompt
    assert verifier.web_search is False

    # Neither writes files -> background spawns share folder without forced git worktree
    for preset in (explorer, verifier):
        spec = builtin_agents.specialist_preset_spec(preset)
        assert delegation.writes_files(spec) is False
        assert delegation.isolation_for(spec, requested="", background=True) == ("", False)

    # Explorer uses utility tier when configured; verifier inherits caller's model
    utility_spec = manager.AgentSpec(
        id="utility",
        model=manager.AgentModelRef(provider="p", id="fast-small"),
    )
    monkeypatch.setattr(manager, "get", lambda aid: utility_spec if aid == "utility" else None)
    assert delegation.delegate_model(builtin_agents.specialist_preset_spec(explorer), caller_agent="main") == "p/fast-small"
    assert delegation.delegate_model(builtin_agents.specialist_preset_spec(verifier), caller_agent="main") is None


@pytest.mark.parametrize("preset_name", ["explorer", "verifier"])
def test_preset_security_envelope_blocks_mutations_in_real_tool_dispatch(preset_name: str):
    preset = builtin_agents.specialist_preset(preset_name)
    assert preset is not None
    env = builtin_agents.specialist_preset_envelope(preset)
    assert env.read_only is True

    tracker = SubagentEnvelopeTracker(env, execution_id=f"exec-{preset_name}")
    for ok_tool in ("read", "grep", "glob", "list", "semble_search", "lsp_diagnostics", "tool_search"):
        assert tracker.check_tool_allowed(ok_tool) is None, (preset_name, ok_tool)
    for bad_tool in (
        "write", "edit", "multi_edit", "apply_patch", "delete",
        "bash", "execute_code", "ptc_execute", "write_stdin",
        "worktree_merge", "agent", "send_message", "computer_use",
    ):
        denial = tracker.check_tool_allowed(bad_tool, is_known_read_only=True)
        assert denial is not None, f"{preset_name} must deny {bad_tool}"

    # Escalation attempt via budget narrowing cannot escape read_only or add write tools
    escalated = narrow_envelope(
        env,
        SubagentBudgetEnvelope(read_only=False, allowed_tools=("write", "edit", "bash", "read")),
    )
    assert escalated is not None
    assert escalated.read_only is True
    assert escalated.allowed_tools == ("read",)
    esc_tracker = SubagentEnvelopeTracker(escalated)
    assert esc_tracker.check_tool_allowed("write") is not None
    assert esc_tracker.check_tool_allowed("bash") is not None
    assert esc_tracker.check_tool_allowed("read") is None

    # End-to-end enforcement inside real _execute_tool_calls: edit/write/bash never run!
    executed: list[str] = []

    async def _run_tool(name: str):
        executed.append(name)
        return AgentToolResult(content=[TextContent(text=f"ran {name}")], details={})

    tools = [
        AgentTool(
            name=name, label=name, description=name,
            parameters={"type": "object", "properties": {}},
            execute=lambda _cid, _args, _s=None, _u=None, n=name: _run_tool(n),
        )
        for name in ("read", "write", "edit", "bash")
    ]
    asst = AssistantMessage(
        content=[
            ToolCall(id="c_read", name="read", arguments={}),
            ToolCall(id="c_write", name="write", arguments={}),
            ToolCall(id="c_edit", name="edit", arguments={}),
            ToolCall(id="c_bash", name="bash", arguments={}),
        ],
        api="openai-responses",
        provider="openai",
        model="gpt-test",
        stop_reason="toolUse",
        timestamp=1000,
    )

    with bind_subagent_envelope(tracker):
        out = asyncio.run(
            _execute_tool_calls(tools, asst, None, EventStream(), None, {}, None, round_id="r1")
        )
    results = {r.tool_call_id: r for r in out["tool_results"]}
    assert executed == ["read"]
    assert results["c_read"].is_error is False
    for blocked_id in ("c_write", "c_edit", "c_bash"):
        assert results[blocked_id].is_error is True


def test_agent_tool_preset_and_agent_selection_with_backwards_compatibility(monkeypatch):
    clear_envelope_trackers()
    agent_mod = importlib.import_module("openprogram.programs.tools.agents.agent.agent.agent")
    monkeypatch.setattr(agent_mod, "_resolve_parent", lambda: ("sess-1", "msg-1", "main"))
    monkeypatch.setattr("openprogram.runtime.permissions.authority.authority_from_message", lambda *_a: {})
    monkeypatch.setattr("openprogram.runtime.agent_registry.manager.list_all", lambda: [])
    monkeypatch.setattr("openprogram.runtime.agent_registry.manager.get", lambda _aid: None)
    monkeypatch.setattr("openprogram.runtime.agent_registry.markdown_imports.list_imports", lambda: [])

    # 1) Unknown preset rejected cleanly
    err_unknown = agent_mod._agent_impl("check files", preset="unknown_role")
    assert err_unknown.startswith("[agent error] unknown preset")
    assert "explorer" in err_unknown and "verifier" in err_unknown

    # 2) Conflicting preset + agent rejected cleanly
    err_conflict = agent_mod._agent_impl("check files", preset="explorer", agent="verifier")
    assert err_conflict.startswith("[agent error] preset='explorer'")

    # 3) preset="verifier" works with bare registry, attaches profile_snapshot + read_only envelope, blocks escalation
    captured: list[dict[str, Any]] = []

    def _fake_sync_turn(*_args, **kwargs):
        active_env = current_subagent_envelope()
        captured.append({
            "mode": "sync",
            "agent_id": kwargs.get("agent_id"),
            "profile_snapshot": kwargs.get("profile_snapshot"),
            "envelope": active_env.envelope if active_env is not None else None,
        })
        if callable(kwargs.get("on_accepted")):
            kwargs["on_accepted"](SimpleNamespace(id="job_sync_1"))
        return SimpleNamespace(head_id="h1", final_text="Verdict: PASS", error=None, failed=False)

    def _fake_async_turn(*_args, **kwargs):
        jid = kwargs.get("job_id") or "job_bg_1"
        tracker = get_envelope_tracker(jid)
        captured.append({
            "mode": "bg",
            "agent_id": kwargs.get("agent_id"),
            "profile_snapshot": kwargs.get("profile_snapshot"),
            "envelope": tracker.envelope if tracker is not None else None,
        })
        return jid

    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn", _fake_sync_turn)
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn_async", _fake_async_turn)
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.write_attach_placeholder_for_spawn", lambda **_kw: "id")
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.write_attach_pointer_for_spawn", lambda **_kw: None)

    out_ver = agent_mod._agent_impl(
        "audit diff",
        preset="verifier",
        isolation="none",
        budget={"read_only": False, "max_turns": 3, "allowed_tools": ["read", "bash"]},
    )
    assert "Verdict: PASS" in out_ver
    assert captured[-1]["agent_id"] == "verifier"
    assert captured[-1]["profile_snapshot"] is not None
    assert "PASS" in captured[-1]["profile_snapshot"]["system_prompt"]
    assert captured[-1]["envelope"].read_only is True
    assert captured[-1]["envelope"].max_turns == 3
    assert captured[-1]["envelope"].allowed_tools == ("read",)

    # 4) Background preset="explorer" registers read_only envelope on tracker
    out_exp_bg = agent_mod._agent_impl(
        "find auth code",
        preset="explorer",
        run_in_background=True,
        isolation="none",
    )
    assert out_exp_bg.startswith("[agent started in background]")
    assert captured[-1]["mode"] == "bg"
    assert captured[-1]["agent_id"] == "explorer"
    assert captured[-1]["envelope"].read_only is True
    assert "semble_search" in captured[-1]["envelope"].allowed_tools

    # 5) Canonical agent="explorer" also activates preset envelope even when registry has other saved agents
    custom_spec = manager.AgentSpec(id="researcher", name="Researcher")
    monkeypatch.setattr("openprogram.runtime.agent_registry.manager.list_all", lambda: [custom_spec])
    out_canon = agent_mod._agent_impl("explore repo", agent="explorer", isolation="none")
    assert "Verdict: PASS" in out_canon
    assert captured[-1]["agent_id"] == "explorer"
    assert captured[-1]["envelope"].read_only is True

    # 6) Saved explorer/verifier with delegation="off" is refused even via preset=
    disabled_explorer = manager.AgentSpec(
        id="explorer",
        name="Explorer",
        delegation="off",
        tools={"mode": "selected", "allowed": ["read", "grep"]},
    )
    monkeypatch.setattr(
        "openprogram.runtime.agent_registry.manager.get",
        lambda aid: disabled_explorer if aid == "explorer" else None,
    )
    refused_preset = agent_mod._agent_impl("explore repo", preset="explorer", isolation="none")
    assert refused_preset.startswith("[agent error]")
    assert "not offered to other agents" in refused_preset
    monkeypatch.setattr("openprogram.runtime.agent_registry.manager.get", lambda _aid: None)

    # 7) Backwards compatibility: custom agent + explicit read_only envelope still work normally
    out_custom = agent_mod._agent_impl(
        "custom task",
        agent="researcher",
        isolation="none",
        budget={"read_only": True, "max_turns": 2},
    )
    assert "Verdict: PASS" in out_custom
    assert captured[-1]["agent_id"] == "researcher"
    assert captured[-1]["profile_snapshot"] is None
    assert captured[-1]["envelope"].read_only is True
    assert captured[-1]["envelope"].max_turns == 2

    # 7) @function wrapper accepts preset= parameter cleanly
    wrapped = asyncio.run(
        agent_mod.agent.execute("call-preset-1", {"prompt": "check", "preset": "verifier", "isolation": "none"}, None, None)
    )
    assert not wrapped.is_error
    assert "Verdict: PASS" in wrapped.content[0].text


# ---------------------------------------------------------------------------
# 3. Deferred prefix budget test
# ---------------------------------------------------------------------------


def test_wait_agents_is_deferred_with_zero_resident_prefix_delta():
    from openprogram.programs import (
        DEFERRED_DEFAULT_TOOLS,
        DEFAULT_TOOLS,
        RESIDENT_TOOLS,
        agent_tools,
        apply_default_deferral,
        get_agent_tool,
        split_tools_for_dispatch,
    )

    apply_default_deferral()
    assert get_agent_tool("wait_agents") is wait_agents
    assert "wait_agents" in DEFAULT_TOOLS
    assert "wait_agents" in DEFERRED_DEFAULT_TOOLS
    assert "wait_agents" not in RESIDENT_TOOLS

    resident, catalog = split_tools_for_dispatch(agent_tools(toolset="full"), loaded=())
    assert "wait_agents" not in {t.name for t in resident}
    assert "wait_agents" in {name for name, _ in catalog}


def test_retire_external_waiter_wakes_await_jobs_async_immediately():
    """Retiring a local entry whose terminal job was projected externally wakes await_jobs_async immediately."""
    class _RetiringRunner(_EventedFakeRunner):
        _local_owner_will_project_completed = JobRunner._local_owner_will_project_completed
        retire_external_waiter = JobRunner.retire_external_waiter

        def __init__(self, jobs: dict[str, Job]) -> None:
            super().__init__(jobs)
            self._jobs: dict[str, dict[str, Any]] = {}
            self._done_events: dict[str, threading.Event] = {}

    job = _make_job("j_ext", status=JobStatus.COMPLETED, result_text="external done")
    runner = _RetiringRunner({"j_ext": job})
    # Simulate local entry present with future=None while external worker already projected COMPLETED.
    done_ev = threading.Event()
    runner._jobs["j_ext"] = {"event": threading.Event(), "future": None, "session_id": "s1"}
    runner._done_events["j_ext"] = done_ev
    assert runner._local_owner_will_project_completed("j_ext") is True

    async def _run():
        loop = asyncio.get_running_loop()
        loop.call_later(0.02, lambda: runner.retire_external_waiter("j_ext"))
        t0 = time.monotonic()
        outcome = await runner.await_jobs_async(["j_ext"], timeout=5.0, wait_all=True)
        return outcome, time.monotonic() - t0

    outcome, elapsed = asyncio.run(_run())
    assert elapsed < 1.5, f"retire_external_waiter did not wake waiter promptly ({elapsed:.3f}s)"
    assert done_ev.is_set()
    assert outcome["wake_reason"] == "all_completed"
    assert [j.id for j in outcome["completed"]] == ["j_ext"]


def test_worker_runner_await_jobs_strips_unpicklable_events_and_roundtrips_pickle(monkeypatch):
    """WorkerRunner.await_jobs strips local asyncio/threading Events so SubprocessWorkerCalls pickle succeeds."""
    import pickle
    from openprogram.runtime.jobs.runner.worker_runner import WorkerRunner

    monkeypatch.setattr("openprogram.runtime.jobs.notices.consume", lambda _job: None)
    monkeypatch.setattr("openprogram.state.memory.policy.consume_node", lambda _sid, _hid: None)
    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )

    done_job = _make_job("j_rpc", status=JobStatus.COMPLETED, result_text="rpc result")
    seen_payloads: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _PickleCheckingCalls:
        def call(self, target: str, method: str, *args: Any, **kwargs: Any) -> Any:
            # Must survive real SubprocessWorkerCalls pickle.dumps((args, kwargs)).
            wire = pickle.dumps((target, method, args, kwargs))
            _t, _m, u_args, u_kwargs = pickle.loads(wire)
            seen_payloads.append((u_args, u_kwargs))
            assert method == "await_jobs"
            result = {
                "wake_reason": "all_completed",
                "completed": [done_job],
                "stopped": [],
                "still_running": [],
                "unknown": [],
                "elapsed_ms": 1,
            }
            return pickle.loads(pickle.dumps(result))

    worker_runner = WorkerRunner(_PickleCheckingCalls())  # type: ignore[arg-type]

    async def _run():
        # Create an *awaited* asyncio.Event (which holds an unpicklable _asyncio.Future waiter)
        # AND a threading.Event (unpicklable _thread.lock).
        cancel_ev = asyncio.Event()
        waiter_task = asyncio.create_task(cancel_ev.wait())
        await asyncio.sleep(0)  # yield so cancel_ev._waiters holds the live Future!
        steer_ev = threading.Event()
        try:
            with pytest.raises(TypeError):
                pickle.dumps(cancel_ev)
            with pytest.raises(TypeError):
                pickle.dumps(steer_ev)
            return await _wait_agents_impl(
                ids=["j_rpc"],
                timeout_ms=5_000,
                wait_all=True,
                cancel=cancel_ev,
                steer_event=steer_ev,
                execution_id="exec_parent_rpc",
                runner=worker_runner,
            )
        finally:
            waiter_task.cancel()
            try:
                await waiter_task
            except asyncio.CancelledError:
                pass

    res = asyncio.run(_run())
    assert not res.is_error
    assert res.details["wake_reason"] == "all_completed"
    assert [i["job_id"] for i in res.details["completed"]] == ["j_rpc"]
    assert len(seen_payloads) == 1
    u_args, u_kwargs = seen_payloads[0]
    assert u_args == (("j_rpc",),)
    assert u_kwargs["execution_id"] == "exec_parent_rpc"
    assert u_kwargs["wait_all"] is True
    assert "cancel_event" not in u_kwargs and "steer_event" not in u_kwargs
