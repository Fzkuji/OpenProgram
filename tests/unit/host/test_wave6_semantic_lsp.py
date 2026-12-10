"""Unit tests for Wave 6C: Semantic LSP expansion and lifecycle management."""
from __future__ import annotations

import time
from types import SimpleNamespace

from openprogram.host.lsp import (
    LanguageServer,
    ServerSpec,
    client as lsp_client_mod,
    list_server_specs,
    register_server_spec,
    shutdown_idle_servers,
)
from openprogram.host.lsp.client import spec_for_file
from openprogram.programs.tools.code.lsp.lsp_call_hierarchy.lsp_call_hierarchy import (
    _call_hierarchy_impl,
)
from openprogram.programs.tools.code.lsp.lsp_hover.lsp_hover import _hover_impl
from openprogram.programs.tools.code.lsp.lsp_symbols.lsp_symbols import _symbols_impl


def test_expanded_language_specs_custom_registration_and_idle_eviction(tmp_path):
    assert spec_for_file("main.go").language_id == "go"
    assert spec_for_file("lib.rs").language_id == "rust"
    assert spec_for_file("engine.cpp").language_id == "cpp"
    assert spec_for_file("App.java").language_id == "java"

    custom = ServerSpec(
        language_id="zig",
        binary="zls",
        arguments=(),
        install_hint="install zls",
        extensions=(".zig",),
    )
    try:
        register_server_spec(custom)
        assert any(s.language_id == "zig" for s in list_server_specs())
        assert spec_for_file("mod.zig").binary == "zls"
    finally:
        with lsp_client_mod._servers_lock:
            lsp_client_mod._custom_specs.pop("zig", None)

    # Idle eviction stops old servers while leaving active servers alive.
    stopped: list[str] = []

    class _FakeIdleServer:
        def __init__(self, name: str, age_s: float) -> None:
            self.name = name
            self.last_used_at = time.monotonic() - age_s

        def stop(self) -> None:
            stopped.append(self.name)

    idle = _FakeIdleServer("old", 120.0)
    fresh = _FakeIdleServer("fresh", 1.0)
    lsp_client_mod._servers[("go", str(tmp_path / "a"))] = idle  # type: ignore[assignment]
    lsp_client_mod._servers[("rust", str(tmp_path / "b"))] = fresh  # type: ignore[assignment]
    try:
        evicted = shutdown_idle_servers(60.0)
        assert evicted == [("go", str(tmp_path / "a"))]
        assert stopped == ["old"]
        assert ("rust", str(tmp_path / "b")) in lsp_client_mod._servers
    finally:
        lsp_client_mod._servers.clear()


def test_semantic_lsp_client_and_tools(tmp_path, monkeypatch):
    sample = tmp_path / "mod.py"
    sample.write_text("def greet(name: str) -> str:\n    return name\n", encoding="utf-8")
    calls: list[tuple[str, dict]] = []

    fake_proc = SimpleNamespace(stdin=True, stdout=None, poll=lambda: None, terminate=lambda: None, wait=lambda **_k: 0)
    # Bypass background thread startup by instantiating via __new__ on LanguageServer.
    srv = LanguageServer.__new__(LanguageServer)
    srv.spec = spec_for_file(str(sample))
    srv.workspace = str(tmp_path)
    srv.process = fake_proc
    srv._opened = set()
    srv._versions = {}
    srv._diagnostics = {}
    srv.last_used_at = time.monotonic()

    def _fake_request(method: str, params: dict, timeout: float = 30.0):
        calls.append((method, params))
        if method == "textDocument/hover":
            return {"contents": {"kind": "markdown", "value": "(function) def greet(name: str) -> str"}}
        if method == "textDocument/documentSymbol":
            return [
                {
                    "name": "greet",
                    "kind": 12,
                    "detail": "(name: str) -> str",
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 15}},
                }
            ]
        if method == "workspace/symbol":
            return [
                {
                    "name": "greet",
                    "kind": 12,
                    "location": {"uri": sample.as_uri(), "range": {"start": {"line": 0, "character": 0}}},
                }
            ]
        if method == "textDocument/prepareCallHierarchy":
            return [{"name": "greet", "uri": sample.as_uri()}]
        if method == "callHierarchy/incomingCalls":
            return [
                {
                    "from": {
                        "name": "caller_fn",
                        "uri": sample.as_uri(),
                        "selectionRange": {"start": {"line": 1, "character": 4}},
                    }
                }
            ]
        return []

    import importlib

    hover_mod = importlib.import_module("openprogram.programs.tools.code.lsp.lsp_hover.lsp_hover")
    sym_mod = importlib.import_module("openprogram.programs.tools.code.lsp.lsp_symbols.lsp_symbols")
    ch_mod = importlib.import_module(
        "openprogram.programs.tools.code.lsp.lsp_call_hierarchy.lsp_call_hierarchy"
    )

    monkeypatch.setattr(srv, "request", _fake_request)
    fake_prepare = lambda _f: (srv, sample.as_uri(), "")  # noqa: E731
    monkeypatch.setattr(hover_mod, "prepare", fake_prepare)
    monkeypatch.setattr(sym_mod, "prepare", fake_prepare)
    monkeypatch.setattr(ch_mod, "prepare", fake_prepare)

    assert "(function) def greet" in _hover_impl(str(sample), 1, 5)
    assert "[Function] greet (line 1)" in _symbols_impl(str(sample))
    assert "mod.py:1" in _symbols_impl(str(sample), query="greet")
    assert "caller_fn (mod.py:2)" in _call_hierarchy_impl(str(sample), 1, 5, direction="incoming")
    assert any(m == "textDocument/hover" for m, _ in calls)
    assert any(m == "callHierarchy/incomingCalls" for m, _ in calls)


def test_lsp_quoting_case_insensitive_overrides_and_symbol_edge_cases(tmp_path, monkeypatch):
    import importlib
    from openprogram.host.lsp import unregister_server_spec

    # 1. Case-insensitive extension lookup and overriding + unregistering built-in spec.
    assert spec_for_file("MOD.PY").language_id == "python"
    stopped_overrides: list[str] = []
    cached_dummy = SimpleNamespace(
        process=SimpleNamespace(poll=lambda: None),
        stop=lambda: stopped_overrides.append("stopped"),
    )
    lsp_client_mod._servers[("python", str(tmp_path))] = cached_dummy  # type: ignore[assignment]
    custom_py = ServerSpec(
        language_id="python",
        binary="/opt/Custom Tools/py server",
        arguments=("--stdio", "--arg with space"),
        install_hint="custom",
        extensions=(".PY",),
    )
    try:
        register_server_spec(custom_py)
        assert stopped_overrides == ["stopped"]
        assert ("python", str(tmp_path)) not in lsp_client_mod._servers
        resolved = spec_for_file("script.py")
        assert resolved is not None and resolved.binary == "/opt/Custom Tools/py server"

        # 2. _start uses shlex.join quoting on binary and args with spaces.
        seen_cmds: list[str] = []
        import openprogram.host.backend.local as local_backend

        def _fake_invocation(command: str, cwd: str | None = None):
            seen_cmds.append(command)
            raise RuntimeError("stop-before-spawn")

        monkeypatch.setattr(local_backend, "_invocation", _fake_invocation)
        try:
            lsp_client_mod._start(custom_py, str(tmp_path))
        except lsp_client_mod.ServerUnavailable:
            pass
        assert seen_cmds == ["'/opt/Custom Tools/py server' --stdio '--arg with space'"]
    finally:
        assert unregister_server_spec("python") is True
        assert unregister_server_spec("python") is False
        assert spec_for_file("script.py").binary == "pyright-langserver"
        lsp_client_mod._servers.clear()

    # 3. Extended _SYMBOL_KIND (Struct, TypeParameter), non-dict skipping, and jdt:// URIs.
    sample = tmp_path / "Main.java"
    sample.write_text("class Main {}", encoding="utf-8")
    srv = LanguageServer.__new__(LanguageServer)
    srv.spec = spec_for_file(str(sample))
    srv.workspace = str(tmp_path)
    srv.process = SimpleNamespace(stdin=True, stdout=None, poll=lambda: None)
    srv._opened = set()
    srv._versions = {}
    srv._diagnostics = {}
    srv.last_used_at = time.monotonic()

    def _edge_request(method: str, params: dict, timeout: float = 30.0):
        if method == "textDocument/documentSymbol":
            return [
                {"name": "Point", "kind": 23, "range": {"start": {"line": 0}}},
                {"name": "T", "kind": 26, "range": {"start": {"line": 1}}},
            ]
        if method == "workspace/symbol":
            return [
                "not-a-dict",
                {"name": "String", "kind": 5, "location": {"uri": "jdt://contents/java.base/String.class", "range": {"start": {"line": 9}}}},
            ]
        if method == "textDocument/prepareCallHierarchy":
            return [{"name": "run", "uri": sample.as_uri()}]
        if method == "callHierarchy/incomingCalls":
            return [{"from": {"name": "println", "uri": "jdt://contents/java.base/PrintStream.class", "selectionRange": {"start": {"line": 19}}}}]
        return []

    sym_mod = importlib.import_module("openprogram.programs.tools.code.lsp.lsp_symbols.lsp_symbols")
    ch_mod = importlib.import_module("openprogram.programs.tools.code.lsp.lsp_call_hierarchy.lsp_call_hierarchy")
    monkeypatch.setattr(srv, "request", _edge_request)
    monkeypatch.setattr(sym_mod, "prepare", lambda _f: (srv, sample.as_uri(), ""))
    monkeypatch.setattr(ch_mod, "prepare", lambda _f: (srv, sample.as_uri(), ""))

    doc_out = _symbols_impl(str(sample))
    assert "[Struct] Point" in doc_out
    assert "[TypeParameter] T" in doc_out
    ws_out = _symbols_impl(str(sample), query="String")
    assert "jdt://contents/java.base/String.class:10" in ws_out
    ch_out = _call_hierarchy_impl(str(sample), 1, 1, direction="incoming")
    assert "jdt://contents/java.base/PrintStream.class:20" in ch_out

    # 4. All three tools expose @function metadata cleanly.
    from openprogram.programs.tools.code.lsp.lsp_hover import lsp_hover
    from openprogram.programs.tools.code.lsp.lsp_symbols import lsp_symbols
    from openprogram.programs.tools.code.lsp.lsp_call_hierarchy import lsp_call_hierarchy

    for tool_obj, expected_name in (
        (lsp_hover, "lsp_hover"),
        (lsp_symbols, "lsp_symbols"),
        (lsp_call_hierarchy, "lsp_call_hierarchy"),
    ):
        assert tool_obj.name == expected_name
        assert callable(tool_obj.execute)
