"""Wave 25B Tests: Post-Edit AST/JSON/TOML & Warm-LSP Diagnostics, Parallel LSP & Cross-File Tool Cache."""
from __future__ import annotations

import asyncio
from pathlib import Path
import threading
from typing import Any

import pytest

import openprogram.programs.tools.files.apply_patch  # noqa: F401
import openprogram.programs.tools.files.edit  # noqa: F401
import openprogram.programs.tools.files.write  # noqa: F401
from openprogram.host.lsp import client as lsp_client_mod
from openprogram.host.lsp.client import ServerSpec, get_warm_diagnostics
from openprogram.programs._host.runtime import get as get_tool
from openprogram.runtime.agent.loop.tool_cache import (
    SessionToolResultCache,
    is_mutating_tool,
)
from openprogram.runtime.agent.loop.tool_dispatch import _DEFAULT_PARALLEL_READ_ONLY_TOOLS


def _run_tool(name: str, args: dict[str, Any]) -> str:
    result = asyncio.run(get_tool(name).execute("call-w25b", args, None, None))
    return "".join(getattr(c, "text", "") for c in result.content)


@pytest.fixture
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openprogram.state.store.snapshot import read_tracking as _rt
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    monkeypatch.delenv("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", raising=False)
    token = set_worktree(str(tmp_path))
    yield tmp_path
    _rt.clear_all() if hasattr(_rt, "clear_all") else None
    reset_worktree(token)


# ---------------------------------------------------------------------------
# 1 & 2. Instant Post-Edit AST / JSON / TOML & Opt-Out Diagnostics Feedback
# ---------------------------------------------------------------------------


def test_wave25b_post_edit_syntax_diagnostics_on_write_edit_and_apply_patch(
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Clean .py/.json/.toml writes produce ZERO extra diagnostic output
    py_path = worktree / "mod.py"
    r_clean = _run_tool("write", {"file_path": str(py_path), "content": "def add(a: int, b: int) -> int:\n    return a + b\n"})
    assert "Wrote " in r_clean and "Post-edit diagnostics" not in r_clean

    json_path = worktree / "cfg.json"
    r_jclean = _run_tool("write", {"file_path": str(json_path), "content": '{"ok": true}\n'})
    assert "Wrote " in r_jclean and "Post-edit diagnostics" not in r_jclean

    toml_path = worktree / "cfg.toml"
    r_tclean = _run_tool("write", {"file_path": str(toml_path), "content": 'name = "openprogram"\n'})
    assert "Wrote " in r_tclean and "Post-edit diagnostics" not in r_tclean

    # Introducing a Python SyntaxError via edit immediately reports exact line/col
    r_err = _run_tool(
        "edit",
        {"file_path": str(py_path), "old_string": "    return a + b", "new_string": "    return (a + "},
    )
    assert "[Post-edit diagnostics for mod.py (1 issue(s)):]" in r_err
    assert "[error] (syntax):" in r_err
    assert "line 2:" in r_err

    # Fixing it via edit clears diagnostics back to clean output
    r_fixed = _run_tool(
        "edit",
        {"file_path": str(py_path), "old_string": "    return (a + ", "new_string": "    return a + b"},
    )
    assert "Post-edit diagnostics" not in r_fixed

    # Invalid JSON via write & invalid TOML via apply_patch both surface immediate diagnostics
    r_jerr = _run_tool("write", {"file_path": str(json_path), "content": '{"ok": }\n'})
    assert "[Post-edit diagnostics for cfg.json (1 issue(s)):]" in r_jerr
    assert "[error] (json):" in r_jerr

    patch_bad_toml = (
        "*** Begin Patch\n"
        f"*** Update File: {toml_path}\n"
        "@@\n"
        '-name = "openprogram"\n'
        '+name = [unterminated\n'
        "*** End Patch"
    )
    r_terr = _run_tool("apply_patch", {"patch": patch_bad_toml})
    assert "[Post-edit diagnostics for cfg.toml (1 issue(s)):]" in r_terr
    assert "[error] (toml):" in r_terr

    # apply_patch Add File with invalid Python syntax surfaces diagnostics
    added_py = worktree / "bad_added.py"
    r_add_bad = _run_tool(
        "apply_patch",
        {
            "patch": (
                "*** Begin Patch\n"
                f"*** Add File: {added_py}\n"
                "+def broken(:\n"
                "+    pass\n"
                "*** End Patch"
            )
        },
    )
    assert "[Post-edit diagnostics for bad_added.py (1 issue(s)):]" in r_add_bad

    # OPENPROGRAM_POST_EDIT_DIAGNOSTICS=0 cleanly suppresses inline diagnostics
    monkeypatch.setenv("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", "0")
    r_suppressed = _run_tool("write", {"file_path": str(worktree / "sup.py"), "content": "def f(:\n"})
    assert "Post-edit diagnostics" not in r_suppressed


# ---------------------------------------------------------------------------
# 3. Warm LSP Condition-Synchronized Diagnostics in Post-Edit Flow
# ---------------------------------------------------------------------------


def test_wave25b_warm_lsp_diagnostics_surfaced_with_errors_before_warnings(worktree: Path) -> None:
    target = worktree / "typed.py"
    target.write_text("x: int = 1\n", encoding="utf-8")
    from openprogram.state.store.snapshot import read_tracking as _rt

    _rt.mark_seen(str(target))
    target_uri = target.resolve().as_uri()

    class _FakeWarmLSP:
        def __init__(self, ws: Path) -> None:
            self.workspace = str(ws)
            self.spec = ServerSpec(
                language_id="python",
                binary="pyright",
                arguments=(),
                install_hint="install pyright",
                extensions=(".py",),
            )
            self.process = None
            self._response_arrived = threading.Condition()
            self._diagnostics: dict[str, list[dict[str, Any]]] = {}
            self._opened: set[str] = set()
            self._closed = False

        def open_file(self, file_path: str) -> str:
            uri = Path(file_path).resolve().as_uri()
            with self._response_arrived:
                self._diagnostics.pop(uri, None)
                self._opened.add(uri)
            return uri

        def close_file(self, _file_path: str) -> bool:
            return True

        def notify(self, method: str, params: dict[str, Any]) -> None:
            if method == "workspace/didChangeWatchedFiles":
                with self._response_arrived:
                    self._diagnostics[target_uri] = [
                        {
                            "severity": 2,
                            "range": {"start": {"line": 0, "character": 0}},
                            "source": "pyright",
                            "message": "Unused variable warning",
                        },
                        {
                            "severity": 1,
                            "range": {"start": {"line": 1, "character": 8}},
                            "source": "pyright",
                            "message": 'Expression of type "str" cannot be assigned to "int"',
                        },
                    ]
                    self._response_arrived.notify_all()

    fake = _FakeWarmLSP(worktree)
    with lsp_client_mod._servers_lock:
        lsp_client_mod._servers[("python", str(worktree.resolve()))] = fake  # type: ignore[assignment]
    try:
        r_edit = _run_tool(
            "edit",
            {"file_path": str(target), "old_string": "x: int = 1", "new_string": 'x: int = 1\ny: int = "bad"'},
        )
        assert "[Post-edit diagnostics for typed.py (2 issue(s)):]" in r_edit
        err_pos = r_edit.index("[error] (pyright):")
        warn_pos = r_edit.index("[warning] (pyright):")
        assert err_pos < warn_pos
        assert "line 2:9 [error] (pyright):" in r_edit
        assert len(get_warm_diagnostics(target, wait_s=0.05)) == 2
    finally:
        with lsp_client_mod._servers_lock:
            lsp_client_mod._servers.pop(("python", str(worktree.resolve())), None)


# ---------------------------------------------------------------------------
# 4 & 5. Parallel LSP Dispatch & Cross-File Semantic Tool Cache Invalidation
# ---------------------------------------------------------------------------


def test_wave25b_parallel_lsp_dispatch_and_cross_file_tool_cache_invalidation(worktree: Path) -> None:
    assert {"lsp_definition", "lsp_diagnostics", "lsp_references", "repo_index"} <= _DEFAULT_PARALLEL_READ_ONLY_TOOLS
    assert is_mutating_tool("terminal_use")
    assert is_mutating_tool("execute_code")
    assert is_mutating_tool("ptc_execute")

    foo = worktree / "foo.py"
    bar = worktree / "bar.py"
    foo.write_text("x = 1\n", encoding="utf-8")
    bar.write_text("y = 2\n", encoding="utf-8")

    cache = SessionToolResultCache(max_entries=32)
    cache.put("s1", "read", {"file_path": str(bar)}, "bar_content")
    cache.put("s1", "lsp_diagnostics", {"file": str(bar)}, "bar_diags")
    cache.put("s1", "repo_code_graph", {"action": "call_graph", "query": "fn"}, {"nodes": []})

    assert cache.get("s1", "read", {"file_path": str(bar)}) == "bar_content"
    assert cache.get("s1", "lsp_diagnostics", {"file": str(bar)}) == "bar_diags"

    # Mutating foo.py must invalidate cross-file semantic caches (lsp_diagnostics, repo_code_graph)
    # on bar.py WITHOUT evicting pure single-file read(bar.py)!
    removed = cache.invalidate_for_tool_call("s1", "edit", {"file_path": str(foo)})
    assert removed == 2
    assert cache.get("s1", "lsp_diagnostics", {"file": str(bar)}) is None
    assert cache.get("s1", "repo_code_graph", {"action": "call_graph", "query": "fn"}) is None
    assert cache.get("s1", "read", {"file_path": str(bar)}) == "bar_content"

    # Running terminal_use or execute_code invalidates the whole session
    assert cache.invalidate_for_tool_call("s1", "execute_code", {"code": "print(1)"}) == 1
    assert cache.get("s1", "read", {"file_path": str(bar)}) is None
