"""Regression tests for Memory vNext architecture cleanup and I/O primitives."""
from __future__ import annotations

import ast
import asyncio
import os
import shutil
import stat
from pathlib import Path

import pytest

from openprogram.state.memory import _io
from openprogram.state.memory.management.transaction import (
    TransactionError,
    session_write_lock,
    workspace_write_lock,
)
from openprogram.state.memory.runtime.state import RuntimeState, RuntimeStateStore
from openprogram.state.memory.workspace_layout import runtime_dir


def test_memory_package_has_zero_runtime_imports_and_removed_legacy_files() -> None:
    root = Path(__file__).resolve().parents[3] / "openprogram" / "state" / "memory"
    assert not (root / "facts.py").exists()
    assert not (root / "knowledge_graph.py").exists()
    assert not (root / "retrieval" / "config.py").exists()
    assert not (root / "management" / "retrying.py").exists()

    violations: list[str] = []
    for py_file in sorted(root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("openprogram.runtime"):
                        violations.append(f"{py_file}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("openprogram.runtime"):
                    violations.append(f"{py_file}:{node.lineno} from {mod}")
    assert violations == []


def test_io_primitives_enforce_0600_and_bounded_session_locks(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()

    # RuntimeStateStore.save must write 0o600, not 0o644.
    state_store = RuntimeStateStore(mem_dir)
    state_store.save(RuntimeState(local_batches=2))
    if os.name != "nt":
        assert stat.S_IMODE(state_store.path.stat().st_mode) == 0o600

    # workspace_write_lock enforces 0o600 and supports reentrancy.
    with workspace_write_lock(mem_dir):
        with workspace_write_lock(mem_dir):
            lock_file = runtime_dir(mem_dir) / "write.lock"
            assert lock_file.is_file()
            if os.name != "nt":
                assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600

    # session_write_lock bounds files to a fixed slot pool (never leaks 1 file/session).
    for idx in range(100):
        with session_write_lock(mem_dir, f"sess-{idx}"):
            pass
    slot_files = list(runtime_dir(mem_dir).glob("writer-slot-*.lock"))
    assert 1 <= len(slot_files) <= 64
    assert list(runtime_dir(mem_dir).glob("writer-[0-9a-f][0-9a-f][0-9a-f]*.lock")) == []

    # Re-entering same session_write_lock on same thread raises retryable CONCURRENT_UPDATE.
    with session_write_lock(mem_dir, "dup-session"):
        with pytest.raises(TransactionError) as exc_info:
            with session_write_lock(mem_dir, "dup-session"):
                pass
        assert exc_info.value.code == "CONCURRENT_UPDATE"
        assert exc_info.value.retryable is True

    # run_git executes cleanly with deadline support.
    res = _io.run_git(mem_dir, "--version", timeout_s=5.0, check=True)
    assert res.returncode == 0
    assert "git version" in res.stdout.lower()


def test_check_edits_validates_without_copytree_and_preserves_stage_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chats,
) -> None:
    from openprogram.state.memory.chat_references import link
    from openprogram.state.memory.management import MemoryWorkspace

    root = tmp_path / "memory"
    (root / "topics").mkdir(parents=True)
    in_batch = chats.say("chk", "m1", "Owner uses Rust")
    ws = MemoryWorkspace(root, allowed_new_source_refs={in_batch})
    try:
        baseline = ws.baseline()
        valid_text = (
            f"# Stack\n\nOwner uses Rust.[^e1]\n\n"
            f"[^e1]: Time: `2026-08-10`; Sources: [rust]({link(in_batch)})\n"
        )
        topic = ws.stage_dir / "topics" / "stack.md"
        topic.write_text(valid_text, encoding="utf-8")

        def _forbid_copytree(*_args, **_kwargs):
            raise AssertionError("check_edits must not copytree the workspace to /tmp")

        monkeypatch.setattr(shutil, "copytree", _forbid_copytree)
        assert ws.check_edits(baseline) is None
        # Staged file bytes must remain unmodified after check_edits (no IDs mutated in place).
        assert topic.read_text(encoding="utf-8") == valid_text

        # Invalid edit fails check and still preserves staged file bytes for repair.
        broken_text = "# Stack\n\nUncited claim.\n"
        topic.write_text(broken_text, encoding="utf-8")
        err = ws.check_edits(baseline)
        assert err is not None
        assert "cites no chat message" in err
        assert topic.read_text(encoding="utf-8") == broken_text
    finally:
        ws.close()


def test_the_tier_of_a_turn_reaches_its_memory_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.models.providers.types import Model, UserMessage
    from openprogram.runtime.agent.loop import streaming
    from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
    from openprogram.runtime.agent.turns.request import (
        TurnRequest,
        reset_turn_request,
        set_turn_request,
    )
    import openprogram.state.memory as mem_pkg

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    search_calls: list[tuple[str, str, str | None]] = []

    class _SpyBackend:
        def search(self, query: str, *, session_id: str = "", tier: str | None = None) -> str:
            search_calls.append((query, session_id, tier))
            return ""

    monkeypatch.setattr(mem_pkg, "get_backend", lambda: _SpyBackend())
    model = Model(id="m1", name="m1", api="openai-completions", provider="openai", base_url="http://localhost")
    cfg = AgentLoopConfig(
        model=model,
        convert_to_llm=lambda msgs: msgs,
        session_id="sess-proj",
        recall=True,
    )
    ctx = AgentContext(
        system_prompt="sys",
        messages=[UserMessage(content="Where is the deployment script?", timestamp=1)],
    )
    tok = set_turn_request(TurnRequest(
        session_id="sess-proj",
        user_text="Where is the deployment script?",
        agent_id="main",
        source="telegram",
        authority_tier="paired",
    ))
    try:
        asyncio.run(streaming._prepare_llm_messages(ctx, cfg, None, None))
    finally:
        reset_turn_request(tok)

    assert search_calls == [("Where is the deployment script?", "sess-proj", "paired")]
