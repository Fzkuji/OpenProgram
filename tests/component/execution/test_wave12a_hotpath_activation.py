"""Wave 12A tests: hot-path activation for verified PR gates and memory in the prompt."""
from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from openprogram.interfaces.server.websocket_actions.folder_git import (
    handle_git_create_pr,
)
from openprogram.runtime.context.prompt_assembly import components as prompt_components
from openprogram.runtime.execution.store.shared import _construct_store


class _FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.frames.append(json.loads(payload))


def _git(cwd, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    _construct_store.cache_clear()
    yield
    _construct_store.cache_clear()


def test_folder_git_verified_pr_gate_blocks_broken_syntax_and_allows_clean(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "pr_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    bad_file = repo / "mod.py"
    bad_file.write_text("def broken(:\n    pass\n", encoding="utf-8")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "broken")

    from openprogram.state.worktree import folder_git

    called = {"pr": 0}

    def _fake_create_pr(path, base=None):
        called["pr"] += 1
        return {"url": "https://example.test/pr/1", "number": 1, "existing": False}

    monkeypatch.setattr(folder_git, "create_pull_request", _fake_create_pr)

    ws = _FakeWS()
    asyncio.run(handle_git_create_pr(ws, {"path": str(repo), "verified": True}))
    assert called["pr"] == 0
    assert len(ws.frames) == 1
    frame = ws.frames[0]
    assert frame["type"] == "git_pr_created"
    assert frame["data"]["ok"] is False
    assert frame["data"]["code"] == "verification_failed"
    assert frame["data"]["verification"]["passed"] is False

    # Fix syntax and verify via env flag OPENPROGRAM_VERIFIED_PR_GATE=1
    bad_file.write_text("def fixed():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "fix syntax")
    monkeypatch.setenv("OPENPROGRAM_VERIFIED_PR_GATE", "1")
    ws2 = _FakeWS()
    asyncio.run(handle_git_create_pr(ws2, {"path": str(repo)}))
    assert called["pr"] == 1
    assert ws2.frames[0]["data"]["ok"] is True
    assert ws2.frames[0]["data"]["verification"]["passed"] is True
    assert ws2.frames[0]["data"]["url"] == "https://example.test/pr/1"


def test_l1_memory_injects_markdown_memory_without_legacy_facts_db_and_respects_off_mode(
    tmp_path, monkeypatch
) -> None:
    # A leftover legacy facts.db file must never be injected into system prompts
    # as a <verified-facts> block alongside Markdown MEMORY.md.
    stale_db = tmp_path / "memory" / "facts.db"
    stale_db.parent.mkdir(parents=True, exist_ok=True)
    stale_db.write_bytes(b"legacy-facts-placeholder")

    from openprogram.state.memory import policy as mem_policy

    def _fake_prompt(agent) -> str:
        raw = agent.get("memory") if isinstance(agent, dict) else None
        if isinstance(raw, dict) and raw.get("mode") == "off":
            return ""
        return "## Notes\nBase note"

    monkeypatch.setattr(mem_policy, "prompt_for_agent", _fake_prompt)
    rendered = prompt_components._build_memory(
        {"id": "main", "memory": {"mode": "read_write", "read_spaces": ["global"], "write_space": "global"}}
    )
    assert "## Notes\nBase note" in rendered
    assert "<verified-facts>" not in rendered

    off_rendered = prompt_components._build_memory(
        {"id": "main", "memory": {"mode": "off", "read_spaces": ["global"], "write_space": "global"}}
    )
    assert off_rendered == ""
    assert "<verified-facts>" not in off_rendered
