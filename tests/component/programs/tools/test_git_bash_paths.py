"""The file tools take the paths a command prints in Git Bash, and no walk enters a directory link."""
from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest

from openprogram.host._platform.command_shell import msys_path
from openprogram.host._platform.filesystem import link_directory
from openprogram.programs.tools.files.apply_patch import execute as apply_patch
from openprogram.programs.tools.files.edit import edit
from openprogram.programs.tools.files.glob import glob_tool
from openprogram.programs.tools.files.grep import grep
from openprogram.programs.tools.files.list import list_dir
from openprogram.programs.tools.files.read import execute as read_file
from openprogram.programs.tools.files.write import execute as write_file

windows = pytest.mark.skipif(os.name != "nt", reason="Git Bash paths name a Windows drive")


def _call(tool, **arguments):
    """A registered tool's text answer, through the function the tool runs."""
    import asyncio

    result = asyncio.run(tool.execute("call", arguments, None, None))
    return "".join(block.text for block in result.content)


@pytest.fixture
def project(tmp_path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "main.py").write_text("needle = 1\n", encoding="utf-8")
    return folder


@pytest.fixture
def without_rg(monkeypatch):
    for name in ("grep", "glob"):
        monkeypatch.setattr(importlib.import_module(f"openprogram.programs.tools.files.{name}"), "ripgrep", lambda: None)


@windows
def test_a_file_named_as_git_bash_prints_it_is_written_read_and_edited(project):
    target = project / "new" / "file.py"
    printed = msys_path(str(target))
    assert printed.startswith("/")
    assert write_file(printed, "one\n") == f"Wrote 4 bytes to {target}"
    assert target.read_text() == "one\n"
    assert "one" in read_file(printed)
    assert _call(edit, file_path=printed, old_string="one", new_string="two").startswith(f"Edited {target}")
    assert target.read_text() == "two\n"


@windows
def test_the_file_tools_and_a_command_mean_the_same_tmp(allow_writes_below):
    from openprogram.host._platform import command_shell
    from openprogram.host._platform.process_ownership import run_with_deadline
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.policy import match_rule

    shell = command_shell.host_shell()
    if shell.kind != "git-bash":
        pytest.skip("commands do not run in Git Bash here")

    def bash(command: str) -> str:
        return run_with_deadline([shell.path, "-c", command], timeout=60, text=True, check=True).stdout.strip()

    folder = bash("mktemp -d /tmp/openprogram-test-XXXXXX")
    try:
        assert folder.startswith("/tmp/")
        native = bash(f"cygpath -w {folder}")
        allow_writes_below(native)
        bash(f"printf 'from bash' > {folder}/a.txt")
        assert "from bash" in read_file(f"{folder}/a.txt")
        assert write_file(f"{folder}/b.txt", "from write").startswith("Wrote")
        assert bash(f"cat {folder}/b.txt") == "from write"
        for rule in ("read(/tmp/**)", f"read({native}\\**)"):
            for called in (f"{folder}/a.txt", f"{native}\\a.txt"):
                for behavior in ("deny", "ask", "allow"):
                    assert match_rule(PermissionRules(**{behavior: [rule]}), "read", {"file_path": called})[0] == behavior
    finally:
        bash(f"rm -rf {folder}")


@windows
def test_a_patch_takes_a_git_bash_path(project):
    printed = msys_path(str(project))
    result = apply_patch(f"*** Begin Patch\n*** Add File: {printed}/added.txt\n+text\n*** End Patch")
    assert not result.startswith("Error"), result
    assert (project / "added.txt").read_text() == "text\n"


@windows
def test_a_folder_named_as_git_bash_prints_it_is_searched_and_listed(project, without_rg):
    printed = msys_path(str(project))
    assert "main.py" in _call(list_dir, path=printed)
    assert str(project / "main.py") in _call(glob_tool, pattern="*.py", path=printed)
    assert str(project / "main.py") in _call(grep, pattern="needle", path=printed)


@windows
def test_a_command_starts_in_a_git_bash_workdir(project):
    from openprogram.host.backend.workdir import prepare_command

    _command, cwd, reported = prepare_command(
        "pwd", msys_path(str(project)), backend_id="local", worktree=str(project.parent))
    assert reported == os.path.realpath(project) and cwd is not None


@windows
def test_a_relative_and_a_git_bash_path_name_one_file_in_a_bound_folder(project):
    from openprogram.state.worktree import path_resolve
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    token = set_worktree(str(project))
    try:
        assert path_resolve.resolve_path(msys_path(str(project / "main.py"))) == (str(project / "main.py"), None)
        outside, warning = path_resolve.resolve_path(msys_path(str(project.parent / "x.py")))
    finally:
        reset_worktree(token)
    assert outside == str(project.parent / "x.py") and warning


@windows
def test_a_cached_read_by_a_git_bash_path_watches_the_real_file(project):
    from openprogram.runtime.agent.loop.tool_cache import _extract_paths

    target = project / "main.py"
    assert _extract_paths({"file_path": msys_path(str(target))}) == (target.resolve(),)


@windows
def test_a_reply_link_to_a_git_bash_path_opens_the_file(project):
    from openprogram.state.attachments import resolve_session_attachment

    target = project / "main.py"
    assert resolve_session_attachment(msys_path(str(target)), None, [project.resolve()]) == target.resolve()


@windows
def test_a_file_on_a_share_of_this_computer_is_the_local_file(project):
    drive, rest = os.path.splitdrive(str(project / "main.py"))
    assert "needle" in read_file(f"\\\\localhost\\{drive[0]}${rest}")
    from openprogram.state.worktree import path_resolve
    assert path_resolve.resolve_path(f"//127.0.0.1/{drive[0]}${rest}")[0] == str(project / "main.py")


@windows
@pytest.mark.parametrize("name, arguments", [
    ("lsp_definition", {"line": 1, "column": 1}), ("lsp_hover", {"line": 1, "column": 1}),
    ("lsp_references", {"line": 1, "column": 1}), ("lsp_call_hierarchy", {"line": 1, "column": 1}),
    ("lsp_symbols", {}), ("lsp_diagnostics", {}),
])
def test_a_language_server_opens_the_file_a_git_bash_path_names(project, monkeypatch, name, arguments):
    import importlib

    from openprogram.programs.tools.code.lsp import shared

    target, opened = str(project / "main.py"), []

    class Server:
        workspace = str(project)

        def open_file(self, path):
            opened.append(path)
            return Path(path).as_uri()

        def request(self, method, params):
            return []

        def call_hierarchy(self, uri, position, direction):
            return []

        def hover(self, uri, position):
            return None

        def document_symbols(self, uri):
            return []

        def wait_for_diagnostics(self, uri):
            return [{"message": "x", "range": {"start": {"line": 0, "character": 3}}}]

    monkeypatch.setattr(shared, "get_server", lambda path: Server())
    tool = getattr(importlib.import_module(f"openprogram.programs.tools.code.lsp.{name}.{name}"), name)
    answer = _call(tool, file=msys_path(target), **arguments)
    assert opened == [target], answer
    if name == "lsp_diagnostics":
        assert "1:4 error: x" in answer


@windows
def test_related_code_is_found_from_a_git_bash_file_path(project, monkeypatch):
    import importlib
    from contextlib import nullcontext
    from types import SimpleNamespace

    module = importlib.import_module("openprogram.programs.tools.code.semble.semble_find_related.semble_find_related")
    chunk = SimpleNamespace(file_path="main.py", start_line=1, end_line=1)
    index = SimpleNamespace(chunks=[chunk], find_related=lambda anchor, top_k: [anchor])
    monkeypatch.setattr(module, "current_index", lambda root: nullcontext(index))
    monkeypatch.setattr(module, "_format_results", lambda results: f"{len(results)} found")
    printed = msys_path(str(project / "main.py"))
    assert _call(module.semble_find_related, file_path=printed, line=1, path=str(project)) == "1 found"


@windows
def test_a_browser_upload_takes_a_git_bash_path(project):
    from openprogram.programs.applications.browser.file_inputs import file_payload

    payload, problem = file_payload(msys_path(str(project / "main.py")))
    assert problem is None and payload["buffer"] == (project / "main.py").read_bytes()


@pytest.fixture
def linked(project, tmp_path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "other.py").write_text("needle = 2\n", encoding="utf-8")
    (project / "node_modules").mkdir()
    (project / "node_modules" / "own.py").write_text("needle = 3\n", encoding="utf-8")
    link_directory(outside, project / "linked")
    link_directory(outside, project / "node_modules" / "peer")
    link_directory(project / "node_modules", project / "node_modules" / "itself")
    return project


def test_glob_without_rg_enters_no_directory_link(linked, without_rg):
    assert "other.py" not in _call(glob_tool, pattern="**/*.py", path=str(linked))
    everything = _call(glob_tool, pattern="**/*.py", path=str(linked), include_ignored=True)
    assert "own.py" in everything and "main.py" in everything
    assert "other.py" not in everything and "itself" not in everything
    named = _call(glob_tool, pattern="node_modules/**/*.py", path=str(linked))
    assert "own.py" in named and "other.py" not in named and "itself" not in named


def test_grep_without_rg_enters_no_directory_link(linked, without_rg):
    found = _call(grep, pattern="needle", path=str(linked))
    assert "main.py" in found and "other.py" not in found


def test_the_checkpoint_and_index_scans_enter_no_directory_link(linked):
    from openprogram.state.code_index import RepoCodeIndex
    from openprogram.state.store.snapshot.checkpoint.helpers import _scan_bash_workdir

    scanned, truncated = _scan_bash_workdir(linked)
    assert [Path(path).name for path in scanned] == ["main.py"] and not truncated
    index = RepoCodeIndex(linked)
    try:
        found = index._iter_source_files(max_files=50, max_bytes=10_000)
    finally:
        index.close()
    assert [entry[0] for entry in found] == ["main.py"]
