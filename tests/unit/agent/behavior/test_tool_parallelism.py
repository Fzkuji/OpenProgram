"""Unit tests for Backlog #2: parallel read-only bash, KeyedLock disjoint writes, and coalesced verification."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

import openprogram.programs.tools.files.bash  # noqa: F401
import openprogram.programs.tools.files.edit  # noqa: F401
import openprogram.programs.tools.files.write  # noqa: F401
from openprogram.host._platform import command_shell
from openprogram.host._platform.command_shell import ShellProfile
from openprogram.models.providers.shared.tool_attachments import record as attachment_record
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    TextContent,
    ToolCall,
)
from openprogram.runtime.agent.loop.tool_cache import (
    get_session_tool_cache,
    is_mutating_tool,
    reset_session_tool_cache,
)
from openprogram.runtime.agent.loop.tool_dispatch import (
    KeyedLock,
    SpeculativeReadPool,
    _dispatch_tool_calls,
)
from openprogram.runtime.agent.turns.request import TurnRequest, reset_turn_request, set_turn_request
from openprogram.runtime.events import get_event_bus
from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
from openprogram.runtime.permissions import authority, tool_profiles
from openprogram.runtime.permissions.approvals import approval
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.rule import bash_reads_only
from openprogram.runtime.verification import (
    PostEditVerifierRegistry,
    VerificationIssue,
    VerificationReport,
)
from openprogram.state.worktree.context import reset_worktree, set_worktree


def _tool(name: str, execute, **marks) -> AgentTool:
    tool = AgentTool(
        name=name,
        label=name,
        description=name,
        execute=execute,
        parameters={"type": "object", "properties": {}},
    )
    for key, value in marks.items():
        object.__setattr__(tool, key, value)
    return tool


def _message(*calls: tuple[str, dict[str, Any]]) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolCall(id=f"c{i}", name=name, arguments=args) for i, (name, args) in enumerate(calls)],
        api="openai-completions",
        provider="openai",
        model="m",
        stop_reason="toolUse",
        timestamp=0,
    )


class _Events:
    def __init__(self) -> None:
        self.seen: list[Any] = []

    def push(self, event: Any) -> None:
        self.seen.append(event)

    def of(self, kind: str) -> list[Any]:
        return [event for event in self.seen if getattr(event, "type", None) == kind]


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openprogram.state import paths

    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **kw: ShellProfile("bash", "/bin/bash", "system"))
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    reset_session_tool_cache()
    token = set_worktree(str(tmp_path))
    yield tmp_path
    reset_worktree(token)
    reset_session_tool_cache()


# ---------------------------------------------------------------------------
# (a) Parallel Read-Only `bash` + SpeculativeReadPool + ToolCache preservation
# ---------------------------------------------------------------------------


def test_bash_reads_only_profile_and_mutating_classification(tmp_path: Path):
    (tmp_path / "sub").mkdir()
    profile = tool_profiles.profile("bash")
    assert profile is not None and profile.reads_only is not None

    pure_reads = [
        {"command": "git status"},
        {"command": "git diff --stat"},
        {"command": "git log -n 5 --oneline"},
        {"command": "rg -n foo"},
        {"command": "ls -la"},
        {"command": "cat a.py 2>/dev/null"},
        {"command": "cd sub && git status"},
        {"command": "git status", "workdir": "sub"},
    ]
    for args in pure_reads:
        assert bash_reads_only(args) is True, args
        assert profile.reads_only(args) is True, args
        assert is_mutating_tool("bash", args) is False, args

    non_reads = [
        {"command": ""},
        {"x": 1},
        {"command": "echo hi > out.txt"},
        {"command": "rm -f tmp.txt"},
        {"command": "pytest"},
        {"command": "git commit -m 'msg'"},
        {"command": "ls & git status"},
        {"command": "git status", "tty": True},
        {"command": "git status", "sandbox_permissions": "require_escalated"},
        {"command": "git status", "workdir": str(tmp_path.parent)},
        {"command": "cd .. && ls"},
    ]
    for args in non_reads:
        assert bash_reads_only(args) is False, args
        assert profile.reads_only(args) is False, args
        assert is_mutating_tool("bash", args) is True, args

    # Without args, bash remains conservatively mutating for legacy callers.
    assert is_mutating_tool("bash") is True


def test_read_only_bash_runs_concurrently_and_preserves_order():
    state = {"now": 0, "most": 0}
    finish_order: list[str] = []

    async def drive():
        all_inside = asyncio.Event()
        c2_done = asyncio.Event()
        c1_done = asyncio.Event()

        async def fake_bash(call_id: str, args: dict[str, Any], _cancel, _update):
            state["now"] += 1
            state["most"] = max(state["most"], state["now"])
            if state["now"] == 3:
                all_inside.set()
            # Deadlocks/times out unless all 3 read-only bash calls execute concurrently.
            await asyncio.wait_for(all_inside.wait(), timeout=2.0)
            # Force reverse completion order (c2 -> c1 -> c0) to verify deterministic commit ordering.
            if call_id == "c1":
                await asyncio.wait_for(c2_done.wait(), timeout=2.0)
            elif call_id == "c0":
                await asyncio.wait_for(c1_done.wait(), timeout=2.0)
            finish_order.append(call_id)
            if call_id == "c2":
                c2_done.set()
            elif call_id == "c1":
                c1_done.set()
            state["now"] -= 1
            return AgentToolResult(content=[TextContent(text=f"out:{args['command']}")])

        events = _Events()
        after_indices: list[int] = []

        async def safe_point(kind: str, payload: dict[str, Any]) -> bool:
            if kind == "tool.after":
                after_indices.append(payload["next_tool_index"])
            return False

        msg = _message(
            ("bash", {"command": "git status"}),
            ("bash", {"command": "git diff"}),
            ("bash", {"command": "ls -la"}),
        )
        out = await _dispatch_tool_calls(
            [_tool("bash", fake_bash)], msg, None, events, safe_point_hook=safe_point,
        )
        return out, events, after_indices

    out, events, after_indices = asyncio.run(drive())
    assert state["most"] == 3
    assert finish_order == ["c2", "c1", "c0"]
    assert [r.tool_call_id for r in out["tool_results"]] == ["c0", "c1", "c2"]
    assert [r.content[0].text for r in out["tool_results"]] == [
        "out:git status",
        "out:git diff",
        "out:ls -la",
    ]
    assert [e.tool_call_id for e in events.of("tool_execution_start")] == ["c0", "c1", "c2"]
    assert [e.tool_call_id for e in events.of("tool_execution_end")] == ["c0", "c1", "c2"]
    assert after_indices == [1, 2, 3]


def test_read_only_bash_runs_beside_read_and_grep_in_one_batch(tmp_path: Path):
    target = tmp_path / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")
    state = {"now": 0, "most": 0}

    async def drive():
        all_three = asyncio.Event()

        async def runner(_cid: str, args: dict[str, Any], _cancel, _update):
            state["now"] += 1
            state["most"] = max(state["most"], state["now"])
            if state["now"] == 3:
                all_three.set()
            await asyncio.wait_for(all_three.wait(), timeout=2.0)
            state["now"] -= 1
            return AgentToolResult(content=[TextContent(text=str(args))])

        msg = _message(
            ("read", {"file_path": str(target)}),
            ("bash", {"command": "git status"}),
            ("grep", {"pattern": "x", "path": str(tmp_path)}),
        )
        return await _dispatch_tool_calls(
            [_tool("read", runner), _tool("bash", runner), _tool("grep", runner)],
            msg,
            None,
            _Events(),
        )

    out = asyncio.run(drive())
    assert state["most"] == 3
    assert [r.tool_call_id for r in out["tool_results"]] == ["c0", "c1", "c2"]


def test_read_only_bash_preserves_cache_and_speculative_pool(tmp_path: Path):
    target = tmp_path / "sample.py"
    target.write_text("x = 1\n", encoding="utf-8")

    cache = get_session_tool_cache()
    cached_res = AgentToolResult(content=[TextContent(text="cached sample")])
    cache.put("_default", "read", {"file_path": str(target)}, cached_res)
    assert cache.get("_default", "read", {"file_path": str(target)}) is cached_res

    bash_runs: list[str] = []
    read_runs: list[str] = []

    async def fake_bash(_cid, args, _cancel, _update):
        bash_runs.append(args["command"])
        return AgentToolResult(content=[TextContent(text=f"bash:{args['command']}")])

    async def fake_read(_cid, args, _cancel, _update):
        read_runs.append(args["file_path"])
        return AgentToolResult(content=[TextContent(text=f"read:{args['file_path']}")])

    bash_tool = _tool("bash", fake_bash)
    read_tool = _tool("read", fake_read)

    # 1. Read-only bash does NOT invalidate SessionToolResultCache.
    msg = _message(
        ("bash", {"command": "git status"}),
        ("bash", {"command": "rg -n x"}),
    )
    asyncio.run(_dispatch_tool_calls([bash_tool, read_tool], msg, None, _Events()))
    assert cache.get("_default", "read", {"file_path": str(target)}) is cached_res
    assert cache.stats()["invalidations"] == 0

    # 2. Read-only bash does NOT poison SpeculativeReadPool and runs speculatively alongside read.
    async def run_speculative():
        bash_runs.clear()
        read_runs.clear()
        pool = SpeculativeReadPool([bash_tool, read_tool])
        b1 = ToolCall(id="sb1", name="bash", arguments={"command": "git status"})
        r1 = ToolCall(id="sr1", name="read", arguments={"file_path": str(target)})
        assert pool.maybe_submit(b1) is True
        assert pool.maybe_submit(r1) is True
        consumed_b = await pool.consume("sb1", "bash", {"command": "git status"})
        consumed_r = await pool.consume("sr1", "read", {"file_path": str(target)})
        assert consumed_b is not None and consumed_b[1].content[0].text == "bash:git status"
        assert consumed_r is not None and consumed_r[1].content[0].text == f"read:{target}"
        await pool.cancel_all()

    asyncio.run(run_speculative())
    assert bash_runs == ["git status"]
    assert read_runs == [str(target)]


def test_read_only_bash_respects_permission_gates_and_plan_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    ran: list[str] = []

    async def fake_bash(_cid, args, _cancel, _update):
        ran.append(args["command"])
        return AgentToolResult(content=[TextContent(text=f"ran:{args['command']}")])

    base_bash = _tool("bash", fake_bash)

    # Plan mode: read-only bash must NOT run speculatively and must be denied.
    plan_req = TurnRequest(
        session_id="s-plan",
        user_text="check git",
        agent_id="main",
        source="web",
        permission_mode="plan",
        permission_rules=PermissionRules(),
        **authority.local_owner_authority(),
    )
    wrapped_plan = approval.wrap_with_approval(base_bash, plan_req, lambda _e: None, _live=False)
    req_tok = set_turn_request(plan_req)
    try:
        async def check_plan():
            pool = SpeculativeReadPool([wrapped_plan])
            assert pool.maybe_submit(ToolCall(id="p1", name="bash", arguments={"command": "git status"})) is False
            await pool.cancel_all()

        asyncio.run(check_plan())
        out = asyncio.run(
            _dispatch_tool_calls(
                [wrapped_plan],
                _message(("bash", {"command": "git status"})),
                None,
                _Events(),
            )
        )
        assert out["tool_results"][0].is_error is True
        assert ran == []
    finally:
        reset_turn_request(req_tok)

    # Protected file rule (`read(**/.env)`): `cat .env` must trigger approval manifest and drop out of parallel batch.
    rules = PermissionRules(deny=["read(**/.env)"])
    monkeypatch.setattr("openprogram.runtime.permissions.rule.load_merged_rules", lambda _sid: rules)
    ask_req = TurnRequest(
        session_id="s-ask",
        user_text="inspect",
        agent_id="main",
        source="web",
        permission_mode="ask",
        permission_rules=rules,
        **authority.local_owner_authority(),
    )
    wrapped_ask = approval.wrap_with_approval(base_bash, ask_req, lambda _e: None, _live=False)
    req_tok = set_turn_request(ask_req)
    try:
        async def check_protected():
            pool = SpeculativeReadPool([wrapped_ask])
            assert pool.maybe_submit(ToolCall(id="e1", name="bash", arguments={"command": "cat .env"})) is False
            await pool.cancel_all()

        asyncio.run(check_protected())
        assert wrapped_ask._interaction_manifest("e1", {"command": "cat .env"}) is not None
        assert wrapped_ask._interaction_manifest("e2", {"command": "git status"}) is None
    finally:
        reset_turn_request(req_tok)


# ---------------------------------------------------------------------------
# (b) Mutating / interactive / escalated `bash` serializes, invalidates, poisons
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_args", [
    {"command": "echo hi > out.txt"},
    {"command": "pytest"},
    {"command": "git status", "tty": True},
    {"command": "git status", "sandbox_permissions": "require_escalated"},
    {"command": "ls & git status"},
])
def test_mutating_or_unsafe_bash_serializes_invalidates_cache_and_poisons_pool(
    tmp_path: Path,
    bad_args: dict[str, Any],
):
    target = tmp_path / "f.py"
    target.write_text("v = 1\n", encoding="utf-8")

    state = {"now": 0, "most": 0}

    async def fake_bash(_cid, _args, _cancel, _update):
        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        await asyncio.sleep(0)
        state["now"] -= 1
        return AgentToolResult(content=[TextContent(text="ok")])

    async def fake_read(_cid, args, _cancel, _update):
        return AgentToolResult(content=[TextContent(text=f"read:{args['file_path']}")])

    bash_tool = _tool("bash", fake_bash)
    read_tool = _tool("read", fake_read)

    # 1. Serialized execution
    msg = _message(("bash", dict(bad_args)), ("bash", dict(bad_args)))
    cache = get_session_tool_cache()
    cache.put("_default", "read", {"file_path": str(target)}, AgentToolResult(content=[TextContent(text="cached")]))
    asyncio.run(_dispatch_tool_calls([bash_tool], msg, None, _Events()))
    assert state["most"] == 1
    # 2. Invalidated cached reads
    assert cache.get("_default", "read", {"file_path": str(target)}) is None

    # 3. Poisons SpeculativeReadPool so following reads do not run early
    async def check_poison():
        pool = SpeculativeReadPool([bash_tool, read_tool])
        assert pool.maybe_submit(ToolCall(id="b0", name="bash", arguments=dict(bad_args))) is False
        assert pool.maybe_submit(ToolCall(id="r0", name="read", arguments={"file_path": str(target)})) is False
        await pool.cancel_all()

    asyncio.run(check_poison())


# ---------------------------------------------------------------------------
# (c) Per-Path KeyedLock + Disjoint Parallel Writes + Same-Path Serialization
# ---------------------------------------------------------------------------


def test_keyed_lock_disjoint_parallel_same_serial_and_deadlock_free():
    async def run():
        lock = KeyedLock()
        disjoint_inside = asyncio.Event()
        disjoint_state = {"now": 0, "most": 0}

        async def hold_disjoint(key: str):
            async with lock.acquire([key]):
                disjoint_state["now"] += 1
                disjoint_state["most"] = max(disjoint_state["most"], disjoint_state["now"])
                if disjoint_state["now"] == 2:
                    disjoint_inside.set()
                await asyncio.wait_for(disjoint_inside.wait(), timeout=2.0)
                disjoint_state["now"] -= 1

        await asyncio.gather(hold_disjoint("a"), hold_disjoint("b"))
        assert disjoint_state["most"] == 2

        same_state = {"now": 0, "most": 0}

        async def hold_same():
            async with lock.acquire(["same"]):
                same_state["now"] += 1
                same_state["most"] = max(same_state["most"], same_state["now"])
                await asyncio.sleep(0)
                same_state["now"] -= 1

        await asyncio.gather(hold_same(), hold_same(), hold_same())
        assert same_state["most"] == 1

        # Opposing multi-key orders acquire in sorted order without deadlocking.
        async def hold_multi(keys: list[str]):
            async with lock.acquire(keys):
                await asyncio.sleep(0)

        await asyncio.wait_for(
            asyncio.gather(hold_multi(["k2", "k1"]), hold_multi(["k1", "k2"])),
            timeout=2.0,
        )
        assert lock._locks == {} and lock._refcounts == {}

        # Cancelling a queued waiter cleans up refcounts cleanly.
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first_holder():
            async with lock.acquire(["cancel-key"]):
                entered.set()
                await release.wait()

        async def queued_waiter():
            async with lock.acquire(["cancel-key"]):
                pass

        t1 = asyncio.create_task(first_holder())
        await entered.wait()
        t2 = asyncio.create_task(queued_waiter())
        await asyncio.sleep(0)
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        release.set()
        await t1
        assert lock._locks == {} and lock._refcounts == {}

    asyncio.run(run())


def test_disjoint_edits_and_writes_run_in_parallel_and_commit_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openprogram.runtime import verification

    async def no_verify(*_a, **_kw):
        return []

    monkeypatch.setattr(verification, "run_post_edit_verifiers", no_verify)

    fa, fb, fc = tmp_path / "a.py", tmp_path / "b.py", tmp_path / "c.py"
    state = {"now": 0, "most": 0}
    finish_order: list[str] = []

    async def drive():
        all_three = asyncio.Event()
        c2_done = asyncio.Event()
        c1_done = asyncio.Event()

        async def fake_mutate(call_id: str, args: dict[str, Any], _cancel, _update):
            state["now"] += 1
            state["most"] = max(state["most"], state["now"])
            if state["now"] == 3:
                all_three.set()
            await asyncio.wait_for(all_three.wait(), timeout=2.0)
            # Complete in reverse order (c2 -> c1 -> c0) to verify deterministic transcript ordering.
            if call_id == "c1":
                await asyncio.wait_for(c2_done.wait(), timeout=2.0)
            elif call_id == "c0":
                await asyncio.wait_for(c1_done.wait(), timeout=2.0)
            Path(args["file_path"]).write_text(f"written:{call_id}\n", encoding="utf-8")
            finish_order.append(call_id)
            if call_id == "c2":
                c2_done.set()
            elif call_id == "c1":
                c1_done.set()
            state["now"] -= 1
            return AgentToolResult(content=[TextContent(text=f"ok:{call_id}:{Path(args['file_path']).name}")])

        events = _Events()
        after_indices: list[int] = []

        async def safe_point(kind: str, payload: dict[str, Any]) -> bool:
            if kind == "tool.after":
                after_indices.append(payload["next_tool_index"])
            return False

        msg = _message(
            ("edit", {"file_path": str(fa)}),
            ("write", {"file_path": str(fb)}),
            ("edit", {"file_path": str(fc)}),
        )
        out = await _dispatch_tool_calls(
            [_tool("edit", fake_mutate), _tool("write", fake_mutate)],
            msg,
            None,
            events,
            safe_point_hook=safe_point,
        )
        return out, events, after_indices

    out, events, after_indices = asyncio.run(drive())
    assert state["most"] == 3
    assert finish_order == ["c2", "c1", "c0"]
    assert [r.tool_call_id for r in out["tool_results"]] == ["c0", "c1", "c2"]
    assert [r.content[0].text for r in out["tool_results"]] == ["ok:c0:a.py", "ok:c1:b.py", "ok:c2:c.py"]
    assert [e.tool_call_id for e in events.of("tool_execution_start")] == ["c0", "c1", "c2"]
    assert [e.tool_call_id for e in events.of("tool_execution_end")] == ["c0", "c1", "c2"]
    assert [e.message.tool_call_id for e in events.of("message_end")] == ["c0", "c1", "c2"]
    assert after_indices == [1, 2, 3]


@pytest.mark.parametrize("alias_kind", ["exact", "relative", "symlink", "hardlink", "source_path", "unknown"])
def test_same_path_aliases_and_unknown_paths_serialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alias_kind: str,
):
    from openprogram.runtime import verification

    async def no_verify(*_a, **_kw):
        return []

    monkeypatch.setattr(verification, "run_post_edit_verifiers", no_verify)

    target = tmp_path / "same.py"
    target.write_text("x = 1\n", encoding="utf-8")

    if alias_kind == "exact":
        calls = [("edit", {"file_path": str(target)}), ("edit", {"file_path": str(target)})]
    elif alias_kind == "relative":
        calls = [("edit", {"file_path": "same.py"}), ("edit", {"file_path": str(target)})]
    elif alias_kind == "symlink":
        link = tmp_path / "sym.py"
        link.symlink_to(target)
        calls = [("edit", {"file_path": str(link)}), ("edit", {"file_path": str(target)})]
    elif alias_kind == "hardlink":
        hlink = tmp_path / "hard.py"
        os.link(target, hlink)
        calls = [("edit", {"file_path": str(hlink)}), ("edit", {"file_path": str(target)})]
    elif alias_kind == "source_path":
        dest = tmp_path / "dest.bin"
        calls = [
            ("write", {"file_path": str(dest), "source_path": str(target)}),
            ("edit", {"file_path": str(target)}),
        ]
    else:
        calls = [("edit", {"x": 0}), ("edit", {"x": 1})]

    state = {"now": 0, "most": 0}
    timeline: list[tuple[str, str]] = []

    async def fake_mutate(call_id: str, _args: dict[str, Any], _cancel, _update):
        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        timeline.append(("start", call_id))
        await asyncio.sleep(0)
        timeline.append(("end", call_id))
        state["now"] -= 1
        return AgentToolResult(content=[TextContent(text=f"done:{call_id}")])

    out = asyncio.run(
        _dispatch_tool_calls(
            [_tool("edit", fake_mutate), _tool("write", fake_mutate)],
            _message(*calls),
            None,
            _Events(),
        )
    )
    assert state["most"] == 1
    assert timeline == [("start", "c0"), ("end", "c0"), ("start", "c1"), ("end", "c1")]
    assert [r.tool_call_id for r in out["tool_results"]] == ["c0", "c1"]


def test_mixed_disjoint_then_same_path_runs_disjoint_parallel_and_serializes_overlap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.runtime import verification

    async def no_verify(*_a, **_kw):
        return []

    monkeypatch.setattr(verification, "run_post_edit_verifiers", no_verify)

    fa, fb = tmp_path / "a.py", tmp_path / "b.py"
    state = {"now": 0, "most": 0}
    c0_ended = False
    c2_saw_c0_ended = False

    async def drive():
        nonlocal c0_ended, c2_saw_c0_ended
        pair_entered = asyncio.Event()

        async def fake_edit(call_id: str, _args: dict[str, Any], _cancel, _update):
            nonlocal c0_ended, c2_saw_c0_ended
            state["now"] += 1
            state["most"] = max(state["most"], state["now"])
            if call_id in {"c0", "c1"}:
                if state["now"] == 2:
                    pair_entered.set()
                await asyncio.wait_for(pair_entered.wait(), timeout=2.0)
            elif call_id == "c2":
                c2_saw_c0_ended = c0_ended
            await asyncio.sleep(0)
            if call_id == "c0":
                c0_ended = True
            state["now"] -= 1
            return AgentToolResult(content=[TextContent(text=f"done:{call_id}")])

        msg = _message(
            ("edit", {"file_path": str(fa)}),
            ("edit", {"file_path": str(fb)}),
            ("edit", {"file_path": str(fa)}),
        )
        return await _dispatch_tool_calls([_tool("edit", fake_edit)], msg, None, _Events())

    out = asyncio.run(drive())
    assert state["most"] == 2
    assert c2_saw_c0_ended is True
    assert [r.tool_call_id for r in out["tool_results"]] == ["c0", "c1", "c2"]


def test_real_edit_and_write_disjoint_parallel_with_hooks_and_approval_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.programs._host.runtime import get as get_tool
    from openprogram.runtime import verification

    async def no_verify(*_a, **_kw):
        return []

    monkeypatch.setattr(verification, "run_post_edit_verifiers", no_verify)

    f1 = tmp_path / "one.py"
    f2 = tmp_path / "two.py"
    f3 = tmp_path / "three.py"
    f1.write_text("value = 1\n", encoding="utf-8")
    f2.write_text("value = 2\n", encoding="utf-8")

    real_edit = get_tool("edit")
    real_write = get_tool("write")
    assert real_edit is not None and real_write is not None

    # acceptEdits mode: disjoint real edit + edit + write all run without approval prompts and land cleanly.
    req = TurnRequest(
        session_id="s-accept",
        user_text="refactor",
        agent_id="main",
        source="web",
        permission_mode="acceptEdits",
        permission_rules=PermissionRules(),
        **authority.local_owner_authority(),
    )
    w_edit = approval.wrap_with_approval(real_edit, req, lambda _e: None, _live=False)
    w_write = approval.wrap_with_approval(real_write, req, lambda _e: None, _live=False)
    req_tok = set_turn_request(req)
    hook_order: list[str] = []
    unsub = get_event_bus().subscribe_gate(
        "tool.before",
        lambda ev: hook_order.append(ev.payload["tool_call_id"]) and None,
        name="record-before",
    )
    try:
        msg = _message(
            ("edit", {"file_path": str(f1), "old_string": "value = 1", "new_string": "value = 10"}),
            ("edit", {"file_path": str(f2), "old_string": "value = 2", "new_string": "value = 20"}),
            ("write", {"file_path": str(f3), "content": "value = 30\n"}),
        )
        out = asyncio.run(_dispatch_tool_calls([w_edit, w_write], msg, None, _Events()))
        assert [r.tool_call_id for r in out["tool_results"]] == ["c0", "c1", "c2"]
        assert all(not r.is_error for r in out["tool_results"])
        assert f1.read_text(encoding="utf-8") == "value = 10\n"
        assert f2.read_text(encoding="utf-8") == "value = 20\n"
        assert f3.read_text(encoding="utf-8") == "value = 30\n"
        assert hook_order == ["c0", "c1", "c2"]
    finally:
        unsub()
        reset_turn_request(req_tok)

    # A tool.before hook rewriting file_path to collide drops the call out of the parallel batch.
    state = {"now": 0, "most": 0}

    async def fake_edit(_cid, args, _cancel, _update):
        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        await asyncio.sleep(0)
        state["now"] -= 1
        return AgentToolResult(content=[TextContent(text=args["file_path"])])

    def rewrite_second(ev):
        if ev.payload["tool_call_id"] == "c1" and not ev.metadata.get("_rewritten"):
            record_hook_directive(ev, HookDirective(hook_name="redir", updated_input={"file_path": str(f1)}))

    unsub2 = get_event_bus().subscribe_gate("tool.before", rewrite_second, name="redir")
    try:
        out = asyncio.run(
            _dispatch_tool_calls(
                [_tool("edit", fake_edit)],
                _message(("edit", {"file_path": str(f1)}), ("edit", {"file_path": str(f2)})),
                None,
                _Events(),
            )
        )
        assert state["most"] == 1
        assert [r.content[0].text for r in out["tool_results"]] == [str(f1), str(f1)]
    finally:
        unsub2()


# ---------------------------------------------------------------------------
# (d) Coalesced Post-Edit Verification
# ---------------------------------------------------------------------------


def test_coalesced_post_edit_verification_fires_once_after_all_writes_settle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.runtime.verification import gates as verify_gates

    fa = tmp_path / "mod_a.py"
    fb = tmp_path / "mod_b.py"
    fc = tmp_path / "mod_c.py"
    settled: list[str] = []
    verifier_calls: list[list[str]] = []

    reg = PostEditVerifierRegistry(register_builtin=False)

    async def custom_verifier(paths: list[str]) -> VerificationReport:
        # All 3 writes must already have landed before verification runs!
        assert sorted(settled) == ["a", "b", "c"]
        verifier_calls.append(list(paths))
        return VerificationReport(
            passed=False,
            checker="batch-check",
            issues=(
                VerificationIssue(str(fa), 1, "error", "batch-check", "bad import in mod_a"),
                VerificationIssue(str(fc), 2, "error", "batch-check", "bad call in mod_c"),
            ),
        )

    reg.register("batch-check", custom_verifier, timeout_s=2.0, priority=10)
    monkeypatch.setattr(verify_gates, "get_verifier_registry", lambda: reg)

    async def drive():
        all_three = asyncio.Event()
        a_done = asyncio.Event()
        b_done = asyncio.Event()

        async def fake_mutate(_cid: str, args: dict[str, Any], _cancel, _update):
            p = Path(args["file_path"])
            label = {"mod_a.py": "a", "mod_b.py": "b", "mod_c.py": "c"}[p.name]
            if label == "c":
                all_three.set()
            await asyncio.wait_for(all_three.wait(), timeout=2.0)
            if label == "b":
                await asyncio.wait_for(a_done.wait(), timeout=2.0)
            elif label == "c":
                await asyncio.wait_for(b_done.wait(), timeout=2.0)
            p.write_text(f"# {label}\n", encoding="utf-8")
            settled.append(label)
            if label == "a":
                a_done.set()
            elif label == "b":
                b_done.set()
            return AgentToolResult(content=[TextContent(text=f"edited {p.name}")])

        msg = _message(
            ("edit", {"file_path": str(fa)}),
            ("write", {"file_path": str(fb)}),
            ("edit", {"file_path": str(fc)}),
        )
        return await _dispatch_tool_calls(
            [_tool("edit", fake_mutate), _tool("write", fake_mutate)],
            msg,
            None,
            _Events(),
        )

    out = asyncio.run(drive())

    assert len(verifier_calls) == 1
    assert set(verifier_calls[0]) == {str(fa.resolve()), str(fb.resolve()), str(fc.resolve())}
    results = out["tool_results"]
    assert [r.tool_call_id for r in results] == ["c0", "c1", "c2"]
    # Diagnostics attach cleanly once to the final successful edit in the batch.
    assert attachment_record(results[0].details) is None
    assert attachment_record(results[1].details) is None
    att = attachment_record(results[2].details)
    assert att is not None
    assert "bad import in mod_a" in att["text"]
    assert "bad call in mod_c" in att["text"]


def test_coalesced_verification_partial_error_verifies_only_successful_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.runtime.verification import gates as verify_gates

    fa = tmp_path / "good.py"
    fb = tmp_path / "fail.py"
    seen_paths: list[list[str]] = []

    reg = PostEditVerifierRegistry(register_builtin=False)

    async def custom_verifier(paths: list[str]) -> VerificationReport:
        seen_paths.append(list(paths))
        return VerificationReport(
            passed=False,
            checker="lint",
            issues=(VerificationIssue(paths[0], 1, "error", "lint", "warning on good"),),
        )

    reg.register("lint", custom_verifier, timeout_s=2.0, priority=10)
    monkeypatch.setattr(verify_gates, "get_verifier_registry", lambda: reg)

    async def fake_edit(_cid, args, _cancel, _update):
        p = Path(args["file_path"])
        if p == fb:
            return AgentToolResult(content=[TextContent(text="old_string not found")], is_error=True)
        p.write_text("x = 1\n", encoding="utf-8")
        return AgentToolResult(content=[TextContent(text="edited good")])

    msg = _message(
        ("edit", {"file_path": str(fa)}),
        ("edit", {"file_path": str(fb)}),
    )
    out = asyncio.run(_dispatch_tool_calls([_tool("edit", fake_edit)], msg, None, _Events()))
    assert seen_paths == [[str(fa.resolve())]]
    assert out["tool_results"][0].is_error is False
    assert out["tool_results"][1].is_error is True
    att0 = attachment_record(out["tool_results"][0].details)
    assert att0 is not None and "warning on good" in att0["text"]
    assert attachment_record(out["tool_results"][1].details) is None


def test_coalesced_verification_cancel_preserves_all_completed_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.runtime import verification

    fa, fb = tmp_path / "a.py", tmp_path / "b.py"
    entered = asyncio.Event()
    recorded: list[tuple[str, str, bool]] = []
    events = _Events()

    async def forever(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def safe_point(kind: str, payload: dict[str, Any]) -> bool:
        if kind == "tool.after":
            recorded.append((payload["tool_call_id"], payload["outcome"], bool(payload.get("defer_stop"))))
        return False

    async def fake_edit(call_id: str, args: dict[str, Any], _cancel, _update):
        Path(args["file_path"]).write_text(call_id, encoding="utf-8")
        return AgentToolResult(content=[TextContent(text=f"done {call_id}")])

    monkeypatch.setattr(verification, "run_post_edit_verifiers", forever)

    async def run():
        task = asyncio.create_task(
            _dispatch_tool_calls(
                [_tool("edit", fake_edit)],
                _message(("edit", {"file_path": str(fa)}), ("edit", {"file_path": str(fb)})),
                None,
                events,
                safe_point_hook=safe_point,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        for _ in range(10):
            await asyncio.sleep(0)
        task.cancel("stop")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), timeout=5.0)

    asyncio.run(run())
    assert recorded == [("c0", "completed", True), ("c1", "completed", True)]
    assert [e.tool_call_id for e in events.of("tool_execution_end")] == ["c0", "c1"]


def test_builtin_read_exempt_from_session_tool_cache_while_mock_read_caches(tmp_path: Path):
    target = tmp_path / "doc.txt"
    target.write_text("hello\n", encoding="utf-8")

    # Mock AgentTool(name="read") (no _runtime_implementation) still caches.
    mock_calls = 0

    async def mock_read(_cid, args, _cancel, _update):
        nonlocal mock_calls
        mock_calls += 1
        return AgentToolResult(content=[TextContent(text=f"mock:{mock_calls}")])

    mock_tool = _tool("read", mock_read)
    asyncio.run(_dispatch_tool_calls([mock_tool], _message(("read", {"file_path": str(target)})), None, _Events()))
    res2 = asyncio.run(
        _dispatch_tool_calls([mock_tool], _message(("read", {"file_path": str(target)})), None, _Events())
    )
    assert mock_calls == 1
    assert res2["tool_results"][0].content[0].text == "mock:1"

    # Builtin-marked read (_runtime_implementation set) bypasses SessionToolResultCache
    # so read.py can return branch-scoped unchanged stubs cleanly.
    reset_session_tool_cache()
    real_like_calls = 0

    async def builtin_like_read(_cid, args, _cancel, _update):
        nonlocal real_like_calls
        real_like_calls += 1
        return AgentToolResult(content=[TextContent(text=f"call:{real_like_calls}")])

    builtin_tool = _tool("read", builtin_like_read, _runtime_implementation="openprogram.programs.tools.files.read:read")
    r1 = asyncio.run(
        _dispatch_tool_calls([builtin_tool], _message(("read", {"file_path": str(target)})), None, _Events())
    )
    r2 = asyncio.run(
        _dispatch_tool_calls([builtin_tool], _message(("read", {"file_path": str(target)})), None, _Events())
    )
    assert real_like_calls == 2
    assert r1["tool_results"][0].content[0].text == "call:1"
    assert r2["tool_results"][0].content[0].text == "call:2"
