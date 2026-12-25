"""The setup of other agents in a home folder of its own, for tests of the setup import."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from openprogram.operations import app_import

KEY = "ghp_" + "a1B2" * 10


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "home"
    root.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(root))
    monkeypatch.setenv("APPDATA", str(root / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(root / "AppData" / "Local"))
    monkeypatch.setenv("HERMES_HOME", str(root / ".hermes"))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "CURSOR_CONFIG_DIR", "XDG_CONFIG_HOME", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.state import paths
    state = tmp_path / "state"
    state.mkdir()
    from openprogram.state.safeguards import extension_supply_chain

    # This module took the function by name when it was first imported.
    for module in (paths, extension_supply_chain):
        monkeypatch.setattr(module, "get_state_dir", lambda: state)
    return root


@pytest.fixture
def state(home) -> Path:
    from openprogram.state import paths
    return paths.get_state_dir()


def _items() -> dict[str, dict]:
    return {item["id"]: item for item in app_import.scan()["items"]}


def _statuses(outcome: dict) -> dict[str, str]:
    return {r["id"]: r["status"] for r in outcome["results"]}


def _digests(root: Path) -> dict[str, str]:
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}


def _claude(home: Path) -> None:
    _write(home / ".claude.json", json.dumps({"mcpServers": {
        "github": {"command": "npx", "args": ["server-github"], "env": {"GITHUB_TOKEN": KEY}}}}))
    _write(home / ".claude" / "settings.json", json.dumps({
        "editorMode": "vim", "outputStyle": "Terse",
        "permissions": {"deny": ["Bash(git push:*)"], "allow": ["Bash(ls:*)", "Read(x)"]}}))
    _write(home / ".claude" / "skills" / "tidy" / "SKILL.md", "---\nname: tidy\ndescription: Tidies.\n---\nTidy.\n")
    _write(home / ".claude" / "skills" / "tidy" / "run.sh", f'#!/bin/sh\nAPI_KEY="{KEY}"\n')
    _write(home / ".claude" / "commands" / "git" / "commit.md", "Commit $ARGUMENTS\n")
    _write(home / ".claude" / "CLAUDE.md", "Answer briefly.\r\n@extra.md\r\n")
    _write(home / ".claude" / "extra.md", "Use tabs.\n")
    _write(home / ".claude" / "output-styles" / "terse.md", "Be terse.\n")
