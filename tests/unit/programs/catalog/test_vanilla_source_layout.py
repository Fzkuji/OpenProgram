from __future__ import annotations

from pathlib import Path

import openprogram


EXPECTED_SOURCES = {
    "files": {
        # changing is no tool: the tools that change files go through it.
        "apply_patch", "bash", "changing", "edit", "glob", "grep", "list",
        "read", "terminal_use", "translate_document", "worktree", "write", "write_stdin",
    },
    "web": {
        "dependency_docs", "image_analyze", "image_generate", "pdf", "project_preview",
        "web_fetch", "web_search",
    },
    "knowledge": {"collections", "context_manage", "memory", "read_conversation", "research"},
    "planning": {"goal", "open_work", "plan_mode", "todo", "work_board"},
    "agents": {"agent", "mixture_of_agents", "send_message", "speculative_solve"},
    # routine_command is no tool: it answers the /routine command.
    "jobs": {"cron", "routine", "routine_command"},
    # repo_index is no tool: it re-exports state.code_index for its old importers.
    "code": {"execute_code", "lsp", "ptc_execute", "repo_graph", "repo_index", "semble"},
    "interaction": {"always_on_preference", "always_on_report", "always_on_schedule", "ask_user", "canvas", "chat_send", "clarify", "secure_input", "send_file", "workbench"},
    "runtime": {"framework", "help", "mcp_meta", "plugin", "program", "resource", "skill"},
    "computer_use": {"computer_use", "sandbox_visual"},
    "system": {"self_update"},
}


def test_shipped_vanilla_sources_use_physical_purpose_directories() -> None:
    root = Path(openprogram.__file__).resolve().parent / "programs/tools"

    categories = {
        child.name
        for child in root.iterdir()
        if child.is_dir() and not child.name.startswith("_")
    }
    assert categories == set(EXPECTED_SOURCES)

    for category, expected in EXPECTED_SOURCES.items():
        sources = {
            child.stem
            for child in (root / category).iterdir()
            if not child.name.startswith("_")
            and (child.is_dir() or child.suffix == ".py")
        }
        assert sources == expected

    assert not (root / "web/browser").exists()
    assert not (root / "web/agent_browser.py").exists()
    assert not (root / "browser").exists()


def test_single_file_tools_are_modules_and_multi_file_tools_are_packages() -> None:
    root = Path(openprogram.__file__).resolve().parent / "programs/tools"

    assert (root / "files/read.py").is_file()
    assert not (root / "files/read").exists()
    application = root.parent / "applications/browser"
    assert (application / "tabs.py").is_file()
    assert not (application / "engine").exists()
    assert not (application / "web_use").exists()
