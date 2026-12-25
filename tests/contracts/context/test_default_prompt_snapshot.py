"""The default prefix — system prompt and resident tool schemas — is pinned.

Every request of a conversation starts with these bytes, so any growth of
them shows in review as a diff of the checked-in snapshots under
``prompt_snapshot/`` (DeepSeek Harness's ``system-prompt.expected.md`` and
``tool-schemas.expected.json``). The canonical Agent is environment
independent: fixed working directory, OS, shell, Programs folder and guide
path, no AGENTS.md, memory, installed skills, other saved Agents or outside
agent CLIs installed on this computer.

Regenerate after an intended change, then review the diff::

    OPENPROGRAM_UPDATE_PROMPT_SNAPSHOT=1 .venv/bin/python -m pytest -q \\
        tests/contracts/context/test_default_prompt_snapshot.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

SNAPSHOTS = Path(__file__).with_name("prompt_snapshot")
PROMPT_FILE = SNAPSHOTS / "system-prompt.expected.md"
TOOLS_FILE = SNAPSHOTS / "tool-schemas.expected.json"
TOKENS_FILE = SNAPSHOTS / "token-estimate.expected.json"
UPDATE = os.environ.get("OPENPROGRAM_UPDATE_PROMPT_SNAPSHOT") == "1"
HINT = ("the default prefix changed; review the diff, then regenerate with "
        "OPENPROGRAM_UPDATE_PROMPT_SNAPSHOT=1 (see this module's docstring)")

WORKDIR = "/workspace/project"
PROGRAMS = "/home/user/.openprogram/programs"
DOCS = PurePosixPath("/opt/openprogram/interfaces/server/_frontend/docs")
GUIDE = "/opt/openprogram/docs/capabilities/workflows/authoring.html"


@pytest.fixture
def canonical(monkeypatch):
    """Pin every input that differs between machines, users and days."""
    import importlib
    import platform

    from openprogram.host import machines
    from openprogram.runtime import extension_link, interface_link
    from openprogram.runtime.agent_registry import delegation
    from openprogram.runtime.context.prompt_assembly import agents_md, components, environment
    from openprogram.state.user import config as user_config
    from openprogram.state import paths, program_directory
    from openprogram.state.memory import policy
    from openprogram.state.worktree import context as worktree_context

    monkeypatch.setattr(user_config, "read_config", lambda: {})
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(machines, "current_environment", lambda: None)
    monkeypatch.setattr(environment, "_command_shell_note", lambda _env: " · Shell: bash (/bin/bash)")
    monkeypatch.setattr(worktree_context, "current_worktree_path", lambda: None)
    monkeypatch.setattr(paths, "get_default_workdir", lambda: WORKDIR)
    monkeypatch.setattr(environment, "_git_root", lambda _cwd: "")
    monkeypatch.setattr(components, "product_docs_dir", lambda: DOCS)
    monkeypatch.setattr(environment, "worktree_notice", lambda _cwd: "")
    monkeypatch.setattr(agents_md, "system_prompt_block", lambda: "")
    monkeypatch.setattr(policy, "prompt_for_agent", lambda _agent: "")
    monkeypatch.setattr(extension_link, "skills", lambda: None)
    monkeypatch.setattr(program_directory, "programs_root", lambda: PROGRAMS)
    monkeypatch.setattr(interface_link, "document_file", lambda name: f"/opt/openprogram/docs/{name}.html")
    monkeypatch.setattr(delegation, "delegatable", lambda: [])
    # Which outside agent CLIs (Codex, Claude Code, ...) this computer has.
    agent_tool = importlib.import_module("openprogram.programs.tools.agents.agent.agent.agent")
    monkeypatch.setattr(agent_tool, "outside_roster", lambda: [])


def _render() -> tuple[str, list[dict], dict]:
    from openprogram.programs import agent_tools, apply_default_deferral, split_tools_for_dispatch
    from openprogram.runtime.context.prompt_assembly.components import build_system_prompt
    from openprogram.runtime.context.token_accounting.budget import BudgetAllocator, _estimate_one_tool

    apply_default_deferral()
    # A turn has the search of knowledge collections only while there is one.
    tools = [tool for tool in agent_tools(toolset="full") if tool.name != "search_knowledge"]
    resident, _catalog = split_tools_for_dispatch(tools, loaded=())
    agent = SimpleNamespace(id="main", name="Assistant", identity=None,
                            system_prompt="", skills={}, always_on={})
    # A web conversation's own turn: the catalog rides beside its message.
    prompt = build_system_prompt(agent, channel="web", tools=tools, chat_delivery="",
                                 catalog_beside=True)
    schemas = [{"name": t.name, "description": t.description, "parameters": t.parameters}
               for t in resident]
    per_tool = {t.name: _estimate_one_tool(t, deferred=False)[0] for t in resident}
    prompt_tokens = BudgetAllocator._estimate_text(prompt)
    tool_tokens = sum(per_tool.values())
    tokens = {"system_prompt": prompt_tokens, "tool_schemas": tool_tokens,
              "total": prompt_tokens + tool_tokens, "resident_tools": len(resident),
              "per_tool": per_tool}
    return prompt, schemas, tokens


def _dump(value) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def test_default_prefix_matches_the_snapshot(canonical):
    prompt, schemas, tokens = _render()
    if UPDATE:
        SNAPSHOTS.mkdir(exist_ok=True)
        PROMPT_FILE.write_text(prompt + "\n", encoding="utf-8")
        TOOLS_FILE.write_text(_dump(schemas), encoding="utf-8")
        TOKENS_FILE.write_text(_dump(tokens), encoding="utf-8")
    assert prompt + "\n" == PROMPT_FILE.read_text(encoding="utf-8"), HINT
    assert _dump(schemas) == TOOLS_FILE.read_text(encoding="utf-8"), HINT


def test_default_prefix_token_estimate_is_recorded(canonical):
    """The recorded estimate uses the o200k tokenizer; without its vocabulary
    (an offline machine) the character estimate would differ."""
    from openprogram.runtime.context.token_accounting.tokens import _tiktoken_count

    if _tiktoken_count("probe") is None:
        pytest.skip("tiktoken vocabulary unavailable; the estimate would not be comparable")
    _prompt, _schemas, tokens = _render()
    assert _dump(tokens) == TOKENS_FILE.read_text(encoding="utf-8"), HINT


def test_snapshot_is_environment_independent(canonical):
    """The pinned text names no real home, user, date or checkout."""
    prompt, schemas, _tokens = _render()
    text = prompt + json.dumps(schemas)
    home = str(Path.home())
    assert home not in text
    assert str(Path(__file__).resolve().parents[3]) not in text
    assert prompt == _render()[0]
