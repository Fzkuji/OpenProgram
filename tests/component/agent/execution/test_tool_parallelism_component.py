"""Component tests for real bash/edit/write parallelism, checkpoints, permissions, and coalesced verification."""
from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

import openprogram.programs.tools.files.bash  # noqa: F401
import openprogram.programs.tools.files.edit  # noqa: F401
import openprogram.programs.tools.files.write  # noqa: F401
from openprogram.models.providers.shared.tool_attachments import record as attachment_record
from openprogram.models.providers.types import AssistantMessage, ToolCall
from openprogram.programs._host.runtime import get as get_tool
from openprogram.runtime.agent.loop.tool_cache import reset_session_tool_cache
from openprogram.runtime.agent.loop.tool_dispatch import _dispatch_tool_calls
from openprogram.runtime.agent.turns.request import TurnRequest, reset_turn_request, set_turn_request
from openprogram.runtime.permissions import authority
from openprogram.runtime.permissions.approvals import approval
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.verification import PostEditVerifierRegistry
from openprogram.state.store.snapshot import read_tracking
from openprogram.state.store.snapshot.checkpoint import helpers as checkpoint_helpers
from openprogram.state.worktree.context import reset_worktree, set_worktree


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


def test_real_bash_parallel_read_only_skips_checkpoint_and_runs_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.host.machines import get_active_backend

    reset_session_tool_cache()
    token = set_worktree(str(tmp_path))
    bash_tool = get_tool("bash")
    assert bash_tool is not None

    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta\n", encoding="utf-8")

    checkpoint_calls: list[str] = []
    monkeypatch.setattr(
        checkpoint_helpers,
        "prepare_bash_checkpoint",
        lambda *_a, **_kw: checkpoint_calls.append("prepare") or None,
    )
    monkeypatch.setattr(
        checkpoint_helpers,
        "record_bash_mutations",
        lambda *_a, **_kw: checkpoint_calls.append("record"),
    )

    backend = get_active_backend()
    orig_run = backend.run
    lock = threading.Lock()
    active = {"now": 0, "most": 0}
    barrier = threading.Barrier(2, timeout=3.0)

    def timed_run(cmd: str, *args: Any, **kwargs: Any):
        with lock:
            active["now"] += 1
            active["most"] = max(active["most"], active["now"])
        try:
            if "cat " in cmd:
                barrier.wait()
            return orig_run(cmd, *args, **kwargs)
        finally:
            with lock:
                active["now"] -= 1

    monkeypatch.setattr(backend, "run", timed_run)
    monkeypatch.setattr(sys.modules["openprogram.programs.tools.files.bash.bash"], "get_active_backend", lambda: backend)
    try:
        out = asyncio.run(
            _dispatch_tool_calls(
                [bash_tool],
                _message(
                    ("bash", {"command": "cat a.txt"}),
                    ("bash", {"command": "cat b.txt"}),
                ),
                None,
                _Events(),
            )
        )
        assert active["most"] == 2
        assert checkpoint_calls == []
        assert [r.tool_call_id for r in out["tool_results"]] == ["c0", "c1"]
        assert "alpha" in out["tool_results"][0].content[0].text
        assert "beta" in out["tool_results"][1].content[0].text

        # Mutating bash still runs serially and invokes checkpoint hooks.
        active["now"] = 0
        active["most"] = 0
        out_mut = asyncio.run(
            _dispatch_tool_calls(
                [bash_tool],
                _message(
                    ("bash", {"command": "echo one > m1.txt"}),
                    ("bash", {"command": "echo two > m2.txt"}),
                ),
                None,
                _Events(),
            )
        )
        assert active["most"] == 1
        assert checkpoint_calls == ["prepare", "record", "prepare", "record"]
        assert all(not r.is_error for r in out_mut["tool_results"])
        assert (tmp_path / "m1.txt").read_text(encoding="utf-8").strip() == "one"
        assert (tmp_path / "m2.txt").read_text(encoding="utf-8").strip() == "two"
    finally:
        reset_worktree(token)
        reset_session_tool_cache()


def test_real_disjoint_edits_with_session_checkpoints_auto_mode_and_coalesced_syntax_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.runtime.verification import gates as verify_gates
    from openprogram.state import paths as state_paths
    from openprogram.state.store import _current_turn_id, _store
    from openprogram.state.store.session import SessionStore
    from openprogram.state.store.snapshot import project_snapshots
    from openprogram.state.store.snapshot.checkpoint.store import CheckpointStore

    monkeypatch.setattr(project_snapshots, "mode", lambda: project_snapshots.SCAN)
    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    reset_session_tool_cache()

    work = tmp_path / "repo"
    work.mkdir()
    fa = work / "alpha.py"
    fb = work / "beta.py"
    fc = work / "gamma.py"
    fa.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    fb.write_text("def beta():\n    return 2\n", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    sid = "sess-disjoint-writes"
    turn_id = "turn-1"
    store._session_dir(sid).mkdir(parents=True, exist_ok=True)
    shim = type("Shim", (), {"session_id": sid, "store": store})()

    real_edit = get_tool("edit")
    real_write = get_tool("write")
    assert real_edit is not None and real_write is not None

    # Use builtin syntax verifier on a fresh registry and count invocations.
    reg = PostEditVerifierRegistry(register_builtin=True)
    verify_calls: list[list[str]] = []
    orig_verify = reg.verify_paths

    async def spy_verify(paths, *, timeout_s: float = 3.0):
        verify_calls.append(list(paths))
        return await orig_verify(paths, timeout_s=timeout_s)

    monkeypatch.setattr(reg, "verify_paths", spy_verify)
    monkeypatch.setattr(verify_gates, "get_verifier_registry", lambda: reg)

    req = TurnRequest(
        session_id=sid,
        user_text="update modules",
        agent_id="main",
        source="web",
        permission_mode="auto",
        permission_rules=PermissionRules(),
        **authority.local_owner_authority(),
    )
    w_edit = approval.wrap_with_approval(real_edit, req, lambda _e: None, _live=False)
    w_write = approval.wrap_with_approval(real_write, req, lambda _e: None, _live=False)

    wt_tok = set_worktree(str(work))
    req_tok = set_turn_request(req)
    store_tok = _store.set(shim)
    turn_tok = _current_turn_id.set(turn_id)
    try:
        # Establish read baselines for existing files before editing (real edit contract).
        read_tracking.mark_seen(str(fa), fa.read_bytes(), session_id=sid)
        read_tracking.mark_seen(str(fb), fb.read_bytes(), session_id=sid)

        msg = _message(
            ("edit", {"file_path": str(fa), "old_string": "return 1", "new_string": "return 10"}),
            ("edit", {"file_path": str(fb), "old_string": "return 2", "new_string": "return 20"}),
            ("write", {"file_path": str(fc), "content": "def broken(:\n    pass\n"}),
        )
        out = asyncio.run(_dispatch_tool_calls([w_edit, w_write], msg, None, _Events()))
        results = out["tool_results"]
        assert [r.tool_call_id for r in results] == ["c0", "c1", "c2"]
        assert all(not r.is_error for r in results)
        assert fa.read_text(encoding="utf-8") == "def alpha():\n    return 10\n"
        assert fb.read_text(encoding="utf-8") == "def beta():\n    return 20\n"
        assert fc.read_text(encoding="utf-8") == "def broken(:\n    pass\n"

        # Coalesced verification ran ONCE across all 3 touched files.
        assert len(verify_calls) == 1
        assert set(verify_calls[0]) == {str(fa.resolve()), str(fb.resolve()), str(fc.resolve())}
        att = attachment_record(results[2].details)
        assert att is not None and "gamma.py" in att["text"]

        # File-history checkpoints recorded all 3 mutations cleanly with zero corruption.
        history = CheckpointStore(store._session_dir(sid)).list_file_history(turn_id)
        recorded_names = {Path(str(row.get("path") or "")).name for row in history}
        assert recorded_names == {"alpha.py", "beta.py", "gamma.py"}
    finally:
        _current_turn_id.reset(turn_tok)
        _store.reset(store_tok)
        reset_turn_request(req_tok)
        reset_worktree(wt_tok)
        read_tracking.forget_session(sid)
        reset_session_tool_cache()


def test_ask_mode_disjoint_edits_pause_serially_for_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    reset_session_tool_cache()

    fa, fb = tmp_path / "a.py", tmp_path / "b.py"
    fa.write_text("a = 1\n", encoding="utf-8")
    fb.write_text("b = 1\n", encoding="utf-8")

    real_edit = get_tool("edit")
    assert real_edit is not None

    req = TurnRequest(
        session_id="s-ask-edits",
        user_text="edit files",
        agent_id="main",
        source="web",
        permission_mode="ask",
        permission_rules=PermissionRules(),
        **authority.local_owner_authority(),
    )
    w_edit = approval.wrap_with_approval(real_edit, req, lambda _e: None, _live=False)

    waits_published: list[str] = []

    async def safe_point(kind: str, payload: dict[str, Any]) -> bool:
        if kind == "tool.before" and payload.get("pre_wait") is not None:
            waits_published.append(payload["tool_call_id"])
            return True  # pause at approval safe point
        return False

    wt_tok = set_worktree(str(tmp_path))
    req_tok = set_turn_request(req)
    try:
        out = asyncio.run(
            _dispatch_tool_calls(
                [w_edit],
                _message(
                    ("edit", {"file_path": str(fa), "old_string": "a = 1", "new_string": "a = 2"}),
                    ("edit", {"file_path": str(fb), "old_string": "b = 1", "new_string": "b = 2"}),
                ),
                None,
                _Events(),
                safe_point_hook=safe_point,
            )
        )
        assert out["stop_at_safe_point"] is True
        # Must pause on the first approval without speculatively preparing or executing the second!
        assert waits_published == ["c0"]
        assert fa.read_text(encoding="utf-8") == "a = 1\n"
        assert fb.read_text(encoding="utf-8") == "b = 1\n"
    finally:
        reset_turn_request(req_tok)
        reset_worktree(wt_tok)
        reset_session_tool_cache()
