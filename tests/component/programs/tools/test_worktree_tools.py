"""Unit tests for the worktree-aware behaviour of bash / edit / write /
read tools.

The actual decorator binding is exercised by importing the underlying
function bodies directly — bypassing @function's AgentTool wrapper —
because the wrapper expects an Agent runtime + a tool_call envelope.
What we care about here is that the path / cwd resolution helpers
work right when the ``_current_worktree_path`` ContextVar is set.
"""
from __future__ import annotations

import os

import pytest

from openprogram.state.worktree.context import (
    clear_worktree,
    current_worktree_path,
    set_worktree,
)
from openprogram.state.worktree.path_resolve import resolve_path


@pytest.fixture
def worktree_root(tmp_path):
    root = tmp_path / "wt-root"
    root.mkdir()
    (root / "inside.txt").write_text("hello\n")
    token = set_worktree(str(root))
    yield root
    try:
        from openprogram.state.worktree.context import reset_worktree
        reset_worktree(token)
    except Exception:
        clear_worktree()


def test_resolve_relative_path_uses_worktree(worktree_root):
    p, warn = resolve_path("inside.txt")
    assert p == os.path.join(str(worktree_root), "inside.txt")
    assert warn is None


def test_resolve_absolute_inside_worktree_no_warning(worktree_root):
    abs_path = str(worktree_root / "inside.txt")
    p, warn = resolve_path(abs_path)
    assert p == abs_path
    assert warn is None


def test_resolve_absolute_outside_worktree_warns(worktree_root, tmp_path):
    other = tmp_path / "other.txt"
    other.write_text("x")
    p, warn = resolve_path(str(other))
    assert p == str(other)
    assert warn is not None
    assert "outside worktree" in warn


def test_resolve_relative_escaping_worktree_warns(worktree_root):
    p, warn = resolve_path("../escaped.txt")
    # Path is still resolved (warn-not-block)
    assert "../escaped.txt" not in p
    # But the result lives outside the worktree.
    assert warn is not None
    assert "outside worktree" in warn


def test_resolve_no_worktree_no_change():
    clear_worktree()
    p, warn = resolve_path("/some/abs/path")
    assert p == "/some/abs/path"
    assert warn is None
    p, warn = resolve_path("rel/path")
    assert p == "rel/path"
    assert warn is None


def _exec_tool(tool, **args) -> str:
    """Drive an AgentTool through its async ``execute`` path and
    flatten the TextContent results to a single string. Useful so
    tests don't have to know AgentTool internals."""
    import asyncio
    res = asyncio.run(tool.execute("test-call", args, None, None))
    parts: list[str] = []
    for block in (res.content or []):
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(text)
    return "\n".join(parts)


def test_bash_uses_worktree_cwd(worktree_root, monkeypatch):
    """When the worktree ContextVar is set, bash's backend.run is
    called with cwd=<worktree_path>."""
    # Force-load the inner submodule and grab it via sys.modules —
    # the parent package's __init__.py re-exports the AgentTool under
    # the same attribute name (bash.bash), so a plain import returns
    # the wrapper, not the file module.
    import sys
    import openprogram.programs.tools.files.bash.bash  # noqa: F401
    bash_inner = sys.modules["openprogram.programs.tools.files.bash.bash"]

    seen_kwargs: dict = {}

    class FakeBackend:
        backend_id = "local"

        def run(self, command, timeout, cwd=None):
            seen_kwargs["cwd"] = cwd
            from openprogram.host.backend.base import RunResult
            return RunResult(0, f"cwd={cwd}", "")

    monkeypatch.setattr(
        bash_inner, "get_active_backend", lambda: FakeBackend()
    )
    from openprogram.programs.tools.files.bash import bash as bash_tool
    out = _exec_tool(bash_tool, command="pwd")
    assert seen_kwargs["cwd"] == str(worktree_root)
    assert "exit_code=0" in out


def test_write_resolves_relative_inside_worktree(worktree_root):
    from openprogram.programs.tools.files.write import write as write_tool
    out = _exec_tool(write_tool, file_path="new.txt", content="abc")
    assert "Wrote 3 bytes" in out
    target = worktree_root / "new.txt"
    assert target.exists()
    assert target.read_text() == "abc"


def test_read_resolves_relative_inside_worktree(worktree_root):
    from openprogram.programs.tools.files.read import read as read_tool
    out = _exec_tool(read_tool, file_path="inside.txt")
    assert "hello" in out
    assert str(worktree_root) in out  # header echoes resolved abs path


def test_edit_resolves_relative_inside_worktree(worktree_root):
    from openprogram.programs.tools.files.edit import edit as edit_tool
    out = _exec_tool(
        edit_tool, file_path="inside.txt",
        old_string="hello", new_string="world",
    )
    assert "1 replacement" in out
    assert (worktree_root / "inside.txt").read_text() == "world\n"


def test_write_outside_worktree_is_blocked_when_the_sandbox_is_on(worktree_root, tmp_path):
    # The sandbox is off by default; a conversation turns it on with its
    # Sandbox switch, which the turn binds as its policy.
    from openprogram.host.sandbox import is_available, turn_policy
    if not is_available():
        pytest.skip("default sandbox backend is unavailable")
    from openprogram.programs.tools.files.write import write as write_tool
    target = tmp_path / "elsewhere.txt"
    with turn_policy(session_enabled=True):
        out = _exec_tool(write_tool, file_path=str(target), content="x")
    assert "Sandbox is on and path is outside writable roots" in out
    assert not target.exists()


def test_clear_worktree_returns_to_default():
    set_worktree("/tmp/some-wt")
    assert current_worktree_path() == "/tmp/some-wt"
    clear_worktree()
    assert current_worktree_path() is None


def test_resolve_path_exempts_session_files_and_installed_skills_without_weakening_outside_checks(
    worktree_root, tmp_path, monkeypatch, caplog,
):
    import logging

    from openprogram.extensions.skills import loader as skill_loader
    from openprogram.runtime.execution.run_control.binding import (
        reset_current_session_id,
        set_current_session_id,
    )
    from openprogram.state.worktree import path_resolve

    state_dir = tmp_path / "state"
    fake_home = tmp_path / "home"
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # Current session's own files/ directory vs another session's files/ and record.sqlite.
    sid = "sess_current"
    own_files = state_dir / "conversations" / sid / "files"
    own_files.mkdir(parents=True)
    own_img = own_files / "shot.png"
    own_img.write_bytes(b"png")
    own_db = state_dir / "conversations" / sid / "record.sqlite"
    own_db.write_bytes(b"sqlite")

    other_files = state_dir / "conversations" / "sess_other" / "files"
    other_files.mkdir(parents=True)
    other_img = other_files / "other.png"
    other_img.write_bytes(b"png")

    # Installed skill directories: OpenProgram user skills, plugin skills, and ~/.codex/skills.
    user_skill = state_dir / "skills" / "my-skill" / "SKILL.md"
    user_skill.parent.mkdir(parents=True)
    user_skill.write_text("# skill\n")

    plugin_skills_root = tmp_path / "plugin-skills"
    plugin_skill = plugin_skills_root / "helper" / "SKILL.md"
    plugin_skill.parent.mkdir(parents=True)
    plugin_skill.write_text("# plugin\n")
    skill_loader.register_plugin_skills("test-plugin", plugin_skills_root)

    codex_skill = fake_home / ".codex" / "skills" / "research" / "SKILL.md"
    codex_skill.parent.mkdir(parents=True)
    codex_skill.write_text("# codex skill\n")

    codex_auth = fake_home / ".codex" / "auth.json"
    codex_auth.write_text("{}")

    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text("secret")
    escape_link = own_files / "escape.txt"
    escape_link.symlink_to(outside_secret)
    skill_escape_link = user_skill.parent / "escape.txt"
    skill_escape_link.symlink_to(outside_secret)

    sid_tok = set_current_session_id(sid)
    try:
        with caplog.at_level(logging.WARNING, logger=path_resolve.__name__):
            # Expected non-worktree paths stay quiet (no warning string, no WARNING log).
            for expected_ok in (own_img, user_skill, plugin_skill, codex_skill):
                resolved, warn = resolve_path(str(expected_ok))
                assert resolved == str(expected_ok)
                assert warn is None, f"expected no warning for {expected_ok}"
            assert caplog.records == []

            # Real out-of-worktree / cross-session / symlink-escape / credential paths STILL warn!
            for must_warn in (other_img, own_db, codex_auth, escape_link, skill_escape_link, outside_secret):
                caplog.clear()
                resolved, warn = resolve_path(str(must_warn))
                assert resolved == str(must_warn)
                assert warn is not None and "outside worktree" in warn, f"expected warning for {must_warn}"
                assert len(caplog.records) == 1
    finally:
        reset_current_session_id(sid_tok)
        skill_loader.unregister_plugin_skills("test-plugin")
