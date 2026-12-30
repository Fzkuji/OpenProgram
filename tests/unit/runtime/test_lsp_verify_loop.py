"""Unit tests for unified post-edit LSP/syntax diagnostics, rewind sync, .venv resolution & polyglot PR gates."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

import openprogram.programs.tools.files.edit  # noqa: F401
import openprogram.programs.tools.files.write  # noqa: F401
from openprogram.host.lsp import client as lsp_client
from openprogram.host.lsp.client import LanguageServer, ServerSpec, ServerUnavailable
from openprogram.models.providers.shared.tool_attachments import record as attachment_record
from openprogram.models.providers.types import AssistantMessage, ToolCall
from openprogram.programs._host.runtime import get as get_tool
from openprogram.programs.tools.files import _post_edit_sync
from openprogram.runtime.agent.loop.tool_cache import reset_session_tool_cache
from openprogram.runtime.agent.loop.tool_dispatch import _dispatch_tool_calls
from openprogram.runtime.conversation.rewinds import revert as revert_mod
from openprogram.runtime.conversation.rewinds import rewind as rewind_mod
from openprogram.runtime.conversation.rewinds import rewind_marks
from openprogram.runtime.verification import gates as verify_gates
from openprogram.runtime.verification.gates import (
    PostEditVerifierRegistry,
    VerificationIssue,
    VerificationReport,
    defer_inline_post_edit_diagnostics,
    lsp_diagnostics_verifier,
    ruff_check_verifier,
    targeted_pytest_verifier,
    verify_repo_for_pr,
)
from openprogram.state.store.snapshot import read_tracking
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


def _bare_server(spec: ServerSpec, workspace: str) -> LanguageServer:
    srv = LanguageServer.__new__(LanguageServer)
    srv.spec = spec
    srv.workspace = workspace
    srv.process = SimpleNamespace(poll=lambda: None)
    srv._lock = threading.Lock()
    srv._next_id = 0
    srv._responses = {}
    srv._response_arrived = threading.Condition()
    srv._diagnostics = {}
    srv._diagnostic_versions = {}
    srv._last_diagnostics = {}
    srv._server_capabilities = {}
    srv._opened = set()
    srv._versions = {}
    srv._closed = False
    srv.last_used_at = time.monotonic()
    return srv


# ---------------------------------------------------------------------------
# 1. Single-emission post-edit diagnostics (no double-emission in tool_dispatch)
# ---------------------------------------------------------------------------


def test_single_emission_in_tool_dispatch_and_standalone_inline_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_session_tool_cache()
    monkeypatch.delenv("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", raising=False)
    monkeypatch.delenv("OPENPROGRAM_AUTO_VERIFY", raising=False)

    target = tmp_path / "broken.py"
    target.write_text("x = 1\n", encoding="utf-8")

    # 1. Direct standalone invocation outside tool_dispatch emits inline text once.
    tok = set_worktree(str(tmp_path))
    try:
        read_tracking.mark_seen(str(target), target.read_bytes())
        standalone = asyncio.run(
            get_tool("edit").execute(
                "direct-1",
                {"file_path": str(target), "old_string": "x = 1", "new_string": "def oops(:"},
                None,
                None,
            )
        )
        standalone_text = "".join(getattr(c, "text", "") for c in standalone.content)
        assert "[Post-edit diagnostics for broken.py" in standalone_text

        # 2. Inside tool_dispatch, inline text diagnostics are suppressed and emitted ONCE via attachment.
        target.write_text("x = 1\n", encoding="utf-8")
        read_tracking.mark_seen(str(target), target.read_bytes())
        reg = PostEditVerifierRegistry(register_builtin=True)
        monkeypatch.setattr(verify_gates, "get_verifier_registry", lambda: reg)
        monkeypatch.setattr(lsp_client, "get_warm_diagnostics", lambda *_a, **_k: [])

        out = asyncio.run(
            _dispatch_tool_calls(
                [get_tool("edit")],
                _message(("edit", {"file_path": str(target), "old_string": "x = 1", "new_string": "def oops(:"})),
                None,
                _Events(),
            )
        )
        res = out["tool_results"][0]
        res_text = "".join(getattr(c, "text", "") for c in res.content)
        assert "Edited " in res_text
        assert "[Post-edit diagnostics" not in res_text
        att = attachment_record(res.details)
        assert att is not None
        assert '<mechanical-verification checker="syntax">' in att["text"]
        assert "broken.py:1" in att["text"]
        assert att["text"].count("<mechanical-verification") == 1
    finally:
        read_tracking.clear_all() if hasattr(read_tracking, "clear_all") else None
        reset_worktree(tok)
        reset_session_tool_cache()


def test_coalesced_parallel_write_batch_emits_diagnostics_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_session_tool_cache()
    tok = set_worktree(str(tmp_path))
    fa = tmp_path / "good.py"
    fb = tmp_path / "bad.ts"
    reg = PostEditVerifierRegistry(register_builtin=True)
    verify_calls: list[list[str]] = []
    orig_verify = reg.verify_paths

    async def spy_verify(paths, *, timeout_s: float = 3.0):
        verify_calls.append(list(paths))
        return await orig_verify(paths, timeout_s=timeout_s)

    monkeypatch.setattr(reg, "verify_paths", spy_verify)
    monkeypatch.setattr(verify_gates, "get_verifier_registry", lambda: reg)
    monkeypatch.setattr(lsp_client, "get_warm_diagnostics", lambda *_a, **_k: [])
    try:
        out = asyncio.run(
            _dispatch_tool_calls(
                [get_tool("write")],
                _message(
                    ("write", {"file_path": str(fa), "content": "x = 1\n"}),
                    ("write", {"file_path": str(fb), "content": "export function broken( {\n"}),
                ),
                None,
                _Events(),
            )
        )
        results = out["tool_results"]
        assert len(verify_calls) == 1
        assert set(verify_calls[0]) == {str(fa.resolve()), str(fb.resolve())}
        # Neither tool text duplicates inline post-edit diagnostics.
        for r in results:
            txt = "".join(getattr(c, "text", "") for c in r.content)
            assert "[Post-edit diagnostics" not in txt
        # Single coalesced attachment on final edit carries the TS structural syntax error.
        assert attachment_record(results[0].details) is None
        att = attachment_record(results[1].details)
        assert att is not None
        assert "bad.ts" in att["text"]
    finally:
        read_tracking.clear_all() if hasattr(read_tracking, "clear_all") else None
        reset_worktree(tok)
        reset_session_tool_cache()


def test_defer_inline_post_edit_diagnostics_still_syncs_lsp_and_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "app.py"
    target.write_text("def broken(:\n", encoding="utf-8")
    events: list[tuple[str, Any]] = []
    monkeypatch.setattr("openprogram.host.lsp.sync_warm_file", lambda p, deleted=False: events.append(("lsp", (p, deleted))) or 1)
    monkeypatch.setattr("openprogram.state.code_index.notify_repo_file_changed", lambda p: events.append(("idx", p)) or 1)
    monkeypatch.setattr(
        "openprogram.host.backend.mesh.notify_local_workspace_mutated",
        lambda p: events.append(("mesh", p)),
    )

    with defer_inline_post_edit_diagnostics():
        note = _post_edit_sync.sync_after_file_mutation(str(target), op="edit", content="def broken(:\n")

    assert note == ""
    assert [kind for kind, _ in events] == ["lsp", "idx", "mesh"]


# ---------------------------------------------------------------------------
# 2. LSP version gating, pull diagnostics, 1.5s cap, relatedInformation, fallbacks & pythonPath
# ---------------------------------------------------------------------------


def test_lsp_publish_diagnostics_rejects_stale_versions_and_accepts_current_or_unversioned(tmp_path: Path) -> None:
    spec = ServerSpec("python", "pyright-langserver", ("--stdio",), "pip", (".py",))
    srv = _bare_server(spec, str(tmp_path))
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    uri = target.resolve().as_uri()
    srv._versions[uri] = 3

    # Stale version 2 must be ignored.
    srv._dispatch({
        "jsonrpc": "2.0",
        "method": "textDocument/publishDiagnostics",
        "params": {"uri": uri, "version": 2, "diagnostics": [{"severity": 1, "message": "stale error"}]},
    })
    assert uri not in srv._diagnostics

    # Current version 3 is accepted.
    srv._dispatch({
        "jsonrpc": "2.0",
        "method": "textDocument/publishDiagnostics",
        "params": {"uri": uri, "version": 3, "diagnostics": [{"severity": 1, "message": "fresh error"}]},
    })
    assert srv._diagnostics[uri] == [{"severity": 1, "message": "fresh error"}]
    assert srv._diagnostic_versions[uri] == 3

    # Unversioned notification remains backwards compatible.
    srv._dispatch({
        "jsonrpc": "2.0",
        "method": "textDocument/publishDiagnostics",
        "params": {"uri": uri, "diagnostics": [{"severity": 2, "message": "unversioned warning"}]},
    })
    assert srv._diagnostics[uri] == [{"severity": 2, "message": "unversioned warning"}]


def test_lsp_initialize_enables_related_info_and_pull_diagnostics(tmp_path: Path) -> None:
    spec = ServerSpec("python", "ruff", ("server",), "pip", (".py",))
    srv = _bare_server(spec, str(tmp_path))
    sent_requests: list[tuple[str, dict[str, Any]]] = []
    sent_notifs: list[tuple[str, dict[str, Any]]] = []

    def fake_request(method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
        sent_requests.append((method, params))
        if method == "initialize":
            return {"capabilities": {"diagnosticProvider": {"interFileDependencies": False}}}
        if method == "textDocument/diagnostic":
            return {
                "kind": "full",
                "items": [{
                    "severity": 1,
                    "range": {"start": {"line": 2, "character": 4}},
                    "source": "ruff",
                    "message": "Undefined name `foo`",
                    "relatedInformation": [{
                        "location": {"uri": "file:///tmp/defs.py", "range": {"start": {"line": 9, "character": 0}}},
                        "message": "defined here",
                    }],
                }],
            }
        return None

    srv.request = fake_request  # type: ignore[method-assign]
    srv.notify = lambda m, p: sent_notifs.append((m, p))  # type: ignore[method-assign]

    srv.initialize()
    init_caps = sent_requests[0][1]["capabilities"]["textDocument"]
    assert init_caps["publishDiagnostics"]["relatedInformation"] is True
    assert init_caps["publishDiagnostics"]["versionSupport"] is True
    assert "diagnostic" in init_caps
    assert srv.supports_pull_diagnostics() is True

    target = tmp_path / "mod.py"
    target.write_text("x = foo\n", encoding="utf-8")
    uri = srv.open_file(str(target))
    assert uri not in srv._diagnostics

    # get_warm_diagnostics triggers LSP 3.17 pull when server advertises diagnosticProvider.
    with lsp_client._servers_lock:
        lsp_client._servers[("python", str(tmp_path.resolve()))] = srv
    try:
        diags = lsp_client.get_warm_diagnostics(target, wait_s=1.2)
        assert len(diags) == 1
        assert diags[0]["message"] == "Undefined name `foo`"
        assert any(m == "textDocument/diagnostic" for m, _ in sent_requests)

        # lsp_diagnostics_verifier formats relatedInformation suffix cleanly.
        rep = lsp_diagnostics_verifier([str(target)], wait_s=1.2, wait_for_warming=False)
        assert not rep.passed
        assert "Undefined name `foo`" in rep.issues[0].message
        assert "related defs.py:10: defined here" in rep.issues[0].message
    finally:
        with lsp_client._servers_lock:
            lsp_client._servers.pop(("python", str(tmp_path.resolve())), None)


def test_lsp_pull_diagnostics_drops_stale_result_when_version_advances(tmp_path: Path) -> None:
    spec = ServerSpec("python", "ruff", ("server",), "pip", (".py",))
    srv = _bare_server(spec, str(tmp_path))
    srv._server_capabilities = {"diagnosticProvider": True}
    uri = (tmp_path / "mod.py").resolve().as_uri()
    srv._versions[uri] = 1

    def racing_request(method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
        assert method == "textDocument/diagnostic"
        srv._versions[uri] = 2  # Simulate concurrent edit bumping version mid-pull.
        return {"kind": "full", "items": [{"severity": 1, "message": "stale pull"}]}

    srv.request = racing_request  # type: ignore[method-assign]
    pulled = srv.pull_diagnostics(uri, timeout=1.0)
    assert pulled == [{"severity": 1, "message": "stale pull"}]
    # Stale pull response must NOT poison _diagnostics for version 2.
    assert uri not in srv._diagnostics


def test_lsp_warm_diagnostics_wait_cap_raised_to_1_5s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert lsp_client.MAX_WARM_DIAGNOSTICS_WAIT_S == 1.5
    seen_waits: list[float] = []

    def fake_warm(path, *, wait_s: float = 0.0):
        seen_waits.append(wait_s)
        return []

    monkeypatch.setattr("openprogram.host.lsp.get_warm_diagnostics", fake_warm)
    lsp_diagnostics_verifier([str(tmp_path / "a.py")], wait_s=1.2, wait_for_warming=False)
    assert seen_waits and seen_waits[0] > 0.9

    # Builtin post-edit warm LSP uses non-zero default wait budget (not 0.0).
    seen_waits.clear()
    monkeypatch.delenv("OPENPROGRAM_AUTO_VERIFY", raising=False)
    monkeypatch.delenv("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", raising=False)
    monkeypatch.delenv("OPENPROGRAM_POST_EDIT_LSP_WAIT_S", raising=False)
    verify_gates._run_builtin_warm_lsp([str(tmp_path / "a.py")])
    assert seen_waits and seen_waits[0] > 0.7


def test_lsp_fallback_server_discovery_and_workspace_venv_python_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "repo"
    (ws / ".git").mkdir(parents=True)
    bin_dir = ws / ".venv" / ("Scripts" if lsp_client.sys.platform == "win32" else "bin")
    bin_dir.mkdir(parents=True)
    py_exe = bin_dir / ("python.exe" if lsp_client.sys.platform == "win32" else "python")
    py_exe.write_text("", encoding="utf-8")

    # 1. workspace/configuration returns .venv pythonPath for Python LSP servers.
    py_spec = lsp_client.spec_for_file(str(ws / "app.py"))
    assert py_spec is not None and py_spec.binary == "pyright-langserver"
    srv = _bare_server(py_spec, str(ws))
    sent: list[dict[str, Any]] = []
    srv._send = lambda msg: sent.append(msg)  # type: ignore[method-assign]
    srv._dispatch({
        "jsonrpc": "2.0",
        "id": 7,
        "method": "workspace/configuration",
        "params": {"items": [{"section": "python"}, {"section": ""}, {"section": "python.analysis"}]},
    })
    assert sent[0]["result"] == [
        {"pythonPath": str(py_exe.resolve())},
        {"python": {"pythonPath": str(py_exe.resolve())}},
        {},
    ]

    # 2. Fallback discovery: pyright missing -> basedpyright -> ruff server.
    monkeypatch.setattr(
        lsp_client,
        "_find_program",
        lambda name: f"/usr/local/bin/{name}" if name == "basedpyright-langserver" else None,
    )
    resolved_bp = lsp_client._resolve_server_spec(py_spec, str(ws))
    assert resolved_bp is not None and resolved_bp.binary == "basedpyright-langserver"
    assert resolved_bp.arguments == ("--stdio",)

    monkeypatch.setattr(
        lsp_client,
        "_find_program",
        lambda name: f"/usr/local/bin/{name}" if name == "ruff" else None,
    )
    resolved_ruff = lsp_client._resolve_server_spec(py_spec, str(ws))
    assert resolved_ruff is not None and resolved_ruff.binary == "ruff"
    assert resolved_ruff.arguments == ("server",)

    # Local workspace .venv/bin/basedpyright-langserver wins over PATH ruff.
    local_bp = bin_dir / ("basedpyright-langserver.exe" if lsp_client.sys.platform == "win32" else "basedpyright-langserver")
    local_bp.write_text("", encoding="utf-8")
    resolved_local = lsp_client._resolve_server_spec(py_spec, str(ws))
    assert resolved_local is not None and resolved_local.binary == str(local_bp.resolve())

    # 3. TypeScript falls back to vtsls (from node_modules/.bin or PATH).
    ts_spec = lsp_client.spec_for_file(str(ws / "index.ts"))
    assert ts_spec is not None and ts_spec.binary == "typescript-language-server"
    monkeypatch.setattr(
        lsp_client,
        "_find_program",
        lambda name: f"/usr/local/bin/{name}" if name == "vtsls" else None,
    )
    resolved_vtsls = lsp_client._resolve_server_spec(ts_spec, str(ws))
    assert resolved_vtsls is not None and resolved_vtsls.binary == "vtsls"
    assert resolved_vtsls.arguments == ("--stdio",)

    # 4. When no primary or fallback binary exists, get_server reports primary install hint.
    local_bp.unlink()
    monkeypatch.setattr(lsp_client, "_find_program", lambda _name: None)
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ServerUnavailable, match="pyright-langserver"):
        lsp_client.get_server(str(ws / "app.py"))


def test_sync_warm_file_skips_watched_files_on_edit_and_sends_on_delete(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "sample.py"
    target.write_text("x = 1\n", encoding="utf-8")
    spec = ServerSpec("python", "pyright-langserver", ("--stdio",), "pip", (".py",))
    srv = _bare_server(spec, str(ws))
    methods: list[tuple[str, dict[str, Any]]] = []
    srv.notify = lambda m, p: methods.append((m, p))  # type: ignore[method-assign]

    with lsp_client._servers_lock:
        lsp_client._servers[("python", str(ws.resolve()))] = srv
    try:
        assert lsp_client.sync_warm_file(target, deleted=False) == 1
        assert [m for m, _ in methods] == ["textDocument/didOpen"]

        methods.clear()
        target.write_text("x = 2\n", encoding="utf-8")
        assert lsp_client.sync_warm_file(target, deleted=False) == 1
        assert [m for m, _ in methods] == ["textDocument/didChange"]

        methods.clear()
        assert lsp_client.sync_warm_file(target, deleted=True) == 1
        assert [m for m, _ in methods] == ["textDocument/didClose", "workspace/didChangeWatchedFiles"]
        assert methods[1][1]["changes"][0]["type"] == 3
    finally:
        with lsp_client._servers_lock:
            lsp_client._servers.pop(("python", str(ws.resolve())), None)


# ---------------------------------------------------------------------------
# 3. prewarm_workspace wired cleanly on project & session open
# ---------------------------------------------------------------------------


def test_prewarm_workspace_wired_on_project_and_session_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.interfaces.server.routes import project_folder, sessions

    repo = tmp_path / "my_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    bare = tmp_path / "bare_dir"
    bare.mkdir()

    prewarm_calls: list[tuple[str, bool]] = []
    idx_calls: list[str] = []
    monkeypatch.setattr(
        "openprogram.state.code_index_warmup.schedule_repo_index_warmup",
        lambda folder, **_kw: idx_calls.append(str(folder)) or True,
    )
    monkeypatch.setattr(
        "openprogram.host.lsp.prewarm_workspace",
        lambda folder, *, auto=False, **_kw: prewarm_calls.append((str(folder), auto)) or ["python"],
    )

    project_folder._warm_opened_project_folder(str(bare))
    sessions._schedule_session_code_index_warmup(str(bare))
    assert prewarm_calls == [] and idx_calls == []

    project_folder._warm_opened_project_folder(str(repo))
    sessions._schedule_session_code_index_warmup(str(repo))
    assert prewarm_calls == [(str(repo), True), (str(repo), True)]
    assert idx_calls == [str(repo), str(repo)]


def test_prewarm_workspace_auto_eligibility_and_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_tmp = tmp_path / "sys_tmp"
    fake_tmp.mkdir()
    repo = tmp_path / "workspace" / "poly"
    (repo / ".git").mkdir(parents=True)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "b.ts").write_text("export const b = 1;\n", encoding="utf-8")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "c.go").write_text("package pkg\n", encoding="utf-8")

    # Under real tmp_path, auto=True refuses to spawn background servers.
    warmed_calls: list[str] = []
    monkeypatch.setattr(
        lsp_client,
        "ensure_server_warming",
        lambda p, **_kw: warmed_calls.append(Path(p).name) or True,
    )
    assert lsp_client.prewarm_workspace(repo, auto=True) == []
    assert warmed_calls == []

    # Outside _temp_roots, auto=True warms eligible workspace once and deduplicates within cooldown.
    monkeypatch.setattr(lsp_client, "_temp_roots", lambda: (fake_tmp.resolve(),))
    lsp_client._prewarmed_workspaces.clear()
    try:
        first = lsp_client.prewarm_workspace(repo, auto=True)
        assert sorted(first) == ["python", "typescript"]
        assert "c.go" not in warmed_calls  # node_modules skipped
        second = lsp_client.prewarm_workspace(repo, auto=True)
        assert second == []  # cooldown deduplicated
    finally:
        lsp_client._prewarmed_workspaces.clear()


# ---------------------------------------------------------------------------
# 4. Post-rewind & post-revert LSP + RepoCodeIndex + read-baseline sync
# ---------------------------------------------------------------------------


def test_sync_restored_workspace_files_handles_restored_deleted_and_remote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = tmp_path / "kept.py"
    existing.write_text("x = 1\n", encoding="utf-8")
    removed = tmp_path / "deleted.py"

    lsp_calls: list[tuple[str, bool]] = []
    idx_calls: list[list[str]] = []
    monkeypatch.setattr("openprogram.host.lsp.sync_warm_file", lambda p, *, deleted=False: lsp_calls.append((str(p), deleted)) or 1)
    monkeypatch.setattr("openprogram.state.code_index.notify_repo_files_changed", lambda ps: idx_calls.append(list(ps)) or 1)

    rewind_marks.sync_restored_workspace_files([
        str(existing),
        str(removed),
        str(existing),  # duplicate ignored
        "mesh://node-1/proj/a.py",
        "machine://m1/home/a.py",
    ])

    assert lsp_calls == [(str(existing), False), (str(removed), True)]
    assert idx_calls == [[str(existing), str(removed)]]


def test_rewind_and_revert_sync_lsp_index_and_forget_read_baselines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restored = tmp_path / "mod.py"
    restored.write_text("v = 1\n", encoding="utf-8")
    deleted = tmp_path / "created_then_undone.py"

    events: list[tuple[str, Any]] = []
    monkeypatch.setattr(rewind_marks, "forget_read_baselines", lambda sid: events.append(("forget", sid)))
    monkeypatch.setattr(rewind_mod, "forget_read_baselines", lambda sid: events.append(("forget", sid)))
    monkeypatch.setattr(
        "openprogram.host.lsp.sync_warm_file",
        lambda p, *, deleted=False: events.append(("lsp", (str(p), deleted))) or 1,
    )
    monkeypatch.setattr(
        "openprogram.state.code_index.notify_repo_files_changed",
        lambda ps: events.append(("idx", list(ps))) or 1,
    )

    # 1. rewind_to committed -> syncs restored+deleted files and forgets read baselines; replayed skips.
    class _DummyCtx:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _FakeStore:
        def _open(self, _sid):
            return (None, None)

        def _session_dir(self, _sid):
            return tmp_path

        def _conversation_write_lock(self, _sid):
            return _DummyCtx()

        def _rewind_recovery_scope(self, _sid):
            return _DummyCtx()

        def get_session(self, _sid):
            return {"id": "s1", "head_id": "a1"}

        def get_node(self, _sid, _nid):
            return {"id": _nid}

        def merge_node(self, *_a, **_kw):
            return True

    fake_store = _FakeStore()
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: fake_store)

    committed = {"status": "committed", "replayed": False, "restored_paths": [str(restored), str(deleted)], "head_changed": False}
    monkeypatch.setattr(rewind_mod, "_rewind_to_locked", lambda *_a, **_kw: (committed, committed))
    rewind_mod.rewind_to("s1", "u1")
    assert events == [
        ("forget", "s1"),
        ("lsp", (str(restored), False)),
        ("lsp", (str(deleted), True)),
        ("idx", [str(restored), str(deleted)]),
    ]

    events.clear()
    replayed = {**committed, "replayed": True}
    monkeypatch.setattr(rewind_mod, "_rewind_to_locked", lambda *_a, **_kw: (replayed, replayed))
    rewind_mod.rewind_to("s1", "u1", idempotency_key="k1")
    assert events == []

    # 2. revert_turn & reapply_turn committed -> forget_read_baselines + LSP + index sync.
    class _FakeJournal:
        def __init__(self, _dir):
            self.unattributed = None

        def apply_history_operation(self, _aid, _direction, idempotency_key=None):
            return {"status": "committed", "replayed": False, "restored_paths": [str(restored), str(deleted)]}

        def list_mutations(self, _tid):
            return []

    monkeypatch.setattr("openprogram.state.store.snapshot.checkpoint.CheckpointStore", _FakeJournal)
    monkeypatch.setattr(
        "openprogram.runtime.conversation.rewinds.history_ownership.owned_change_set_closure",
        lambda _sid, _ids: {"status": "ready", "blockers": [], "linked": [], "owned_turn_ids": []},
    )
    monkeypatch.setattr(
        "openprogram.runtime.conversation.rewinds.history_ownership.unattributed_records",
        lambda *_a, **_kw: [],
    )

    events.clear()
    out_rev = revert_mod.revert_turn("s1", "a1")
    assert out_rev["status"] == "committed"
    assert events == [
        ("forget", "s1"),
        ("lsp", (str(restored), False)),
        ("lsp", (str(deleted), True)),
        ("idx", [str(restored), str(deleted)]),
    ]

    events.clear()
    out_reapply = revert_mod.reapply_turn("s1", "a1")
    assert out_reapply["status"] == "committed"
    assert events == [
        ("forget", "s1"),
        ("lsp", (str(restored), False)),
        ("lsp", (str(deleted), True)),
        ("idx", [str(restored), str(deleted)]),
    ]


# ---------------------------------------------------------------------------
# 5. Project .venv/PATH resolution for ruff & pytest + polyglot verify_repo_for_pr
# ---------------------------------------------------------------------------


def test_ruff_check_verifier_resolves_project_venv_virtual_env_path_then_sys_executable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "proj"
    (repo / "src").mkdir(parents=True)
    py_file = repo / "src" / "mod.py"
    py_file.write_text("x = 1\n", encoding="utf-8")

    bin_sub = "Scripts" if verify_gates.os.name == "nt" else "bin"
    exe_ext = ".exe" if verify_gates.os.name == "nt" else ""

    seen_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")

    # 1. Project .venv/bin/ruff takes highest priority.
    proj_ruff = repo / ".venv" / bin_sub / f"ruff{exe_ext}"
    proj_ruff.parent.mkdir(parents=True)
    proj_ruff.write_text("", encoding="utf-8")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "other_venv"))
    monkeypatch.setattr(verify_gates.shutil, "which", lambda _n: "/opt/homebrew/bin/ruff")

    assert ruff_check_verifier([str(py_file)], runner=fake_runner).passed
    assert seen_cmds[-1][0] == str(proj_ruff.resolve())
    assert seen_cmds[-1][1:3] == ["check", "--output-format"]

    # 2. Without project .venv/bin/ruff, VIRTUAL_ENV/bin/ruff wins over PATH.
    proj_ruff.unlink()
    env_ruff = tmp_path / "other_venv" / bin_sub / f"ruff{exe_ext}"
    env_ruff.parent.mkdir(parents=True)
    env_ruff.write_text("", encoding="utf-8")
    assert ruff_check_verifier([str(py_file)], runner=fake_runner).passed
    assert seen_cmds[-1][0] == str(env_ruff)

    # 3. Without VIRTUAL_ENV/bin/ruff, shutil.which("ruff") wins over python -m ruff.
    env_ruff.unlink()
    assert ruff_check_verifier([str(py_file)], runner=fake_runner).passed
    assert seen_cmds[-1][0] == "/opt/homebrew/bin/ruff"

    # 4. Without ruff on PATH, project .venv/bin/python -m ruff wins over sys.executable.
    monkeypatch.setattr(verify_gates.shutil, "which", lambda _n: None)
    proj_py = repo / ".venv" / bin_sub / f"python{exe_ext}"
    proj_py.write_text("", encoding="utf-8")
    assert ruff_check_verifier([str(py_file)], runner=fake_runner).passed
    assert seen_cmds[-1][:3] == [str(proj_py.resolve()), "-m", "ruff"]

    # 5. Without any project/env venv or PATH ruff, falls back to sys.executable -m ruff.
    proj_py.unlink()
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    assert ruff_check_verifier([str(py_file)], runner=fake_runner).passed
    assert seen_cmds[-1][:3] == [verify_gates.sys.executable, "-m", "ruff"]

    # 6. Linked git worktree resolves main checkout's .venv/bin/ruff when worktree has no .venv.
    main_repo = tmp_path / "main_repo"
    (main_repo / ".git" / "worktrees" / "wt1").mkdir(parents=True)
    main_ruff = main_repo / ".venv" / bin_sub / f"ruff{exe_ext}"
    main_ruff.parent.mkdir(parents=True)
    main_ruff.write_text("", encoding="utf-8")
    wt_repo = tmp_path / "wt1"
    wt_repo.mkdir()
    (wt_repo / ".git").write_text(f"gitdir: {main_repo / '.git' / 'worktrees' / 'wt1'}\n", encoding="utf-8")
    wt_py = wt_repo / "app.py"
    wt_py.write_text("x = 1\n", encoding="utf-8")
    assert ruff_check_verifier([str(wt_py)], runner=fake_runner).passed
    assert seen_cmds[-1][0] == str(main_ruff.resolve())


def test_targeted_pytest_verifier_resolves_project_venv_before_sys_executable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "proj"
    (repo / "tests").mkdir(parents=True)
    test_file = repo / "tests" / "test_demo.py"
    test_file.write_text("def test_ok(): assert True\n", encoding="utf-8")

    bin_sub = "Scripts" if verify_gates.os.name == "nt" else "bin"
    exe_ext = ".exe" if verify_gates.os.name == "nt" else ""

    seen: list[tuple[list[str], dict[str, Any]]] = []

    def fake_runner(cmd: list[str], **kw):
        seen.append((list(cmd), kw))
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    # 1. Project .venv/bin/pytest wins and sets PYTHONUTF8=1.
    proj_pytest = repo / ".venv" / bin_sub / f"pytest{exe_ext}"
    proj_pytest.parent.mkdir(parents=True)
    proj_pytest.write_text("", encoding="utf-8")
    assert targeted_pytest_verifier([str(test_file)], runner=fake_runner).passed
    assert seen[-1][0][0] == str(proj_pytest.resolve())
    assert seen[-1][1]["env"]["PYTHONUTF8"] == "1"

    # 2. Project .venv/bin/python -X utf8 -m pytest wins when pytest shim absent.
    proj_pytest.unlink()
    proj_py = repo / ".venv" / bin_sub / f"python{exe_ext}"
    proj_py.write_text("", encoding="utf-8")
    assert targeted_pytest_verifier([str(test_file)], runner=fake_runner).passed
    assert seen[-1][0][:5] == [str(proj_py.resolve()), "-X", "utf8", "-m", "pytest"]

    # 3. VIRTUAL_ENV/bin/pytest wins when project has no .venv.
    proj_py.unlink()
    env_pytest = tmp_path / "active_venv" / bin_sub / f"pytest{exe_ext}"
    env_pytest.parent.mkdir(parents=True)
    env_pytest.write_text("", encoding="utf-8")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "active_venv"))
    assert targeted_pytest_verifier([str(test_file)], runner=fake_runner).passed
    assert seen[-1][0][0] == str(env_pytest)

    # 4. Falls back to sys.executable -X utf8 -m pytest when no venv exists.
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    assert targeted_pytest_verifier([str(test_file)], runner=fake_runner).passed
    assert seen[-1][0][:5] == [verify_gates.sys.executable, "-X", "utf8", "-m", "pytest"]

    # 5. Missing pytest module in target interpreter fails open cleanly.
    def missing_pytest(_cmd, **_kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="No module named pytest")

    assert targeted_pytest_verifier([str(test_file)], runner=missing_pytest).passed


def test_verify_repo_for_pr_dispatches_polyglot_verifiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    py_f = tmp_path / "app.py"
    test_f = tmp_path / "test_app.py"
    ts_f = tmp_path / "web.ts"
    go_f = tmp_path / "srv.go"
    rs_f = tmp_path / "lib.rs"
    json_f = tmp_path / "cfg.json"
    toml_f = tmp_path / "cfg.toml"

    py_f.write_text("x = 1\n", encoding="utf-8")
    test_f.write_text("def test_a(): assert True\n", encoding="utf-8")
    ts_f.write_text("export const x: number = 1;\n", encoding="utf-8")
    go_f.write_text("package main\nfunc main() {}\n", encoding="utf-8")
    rs_f.write_text("pub fn ok() -> i32 { 1 }\n", encoding="utf-8")
    json_f.write_text('{"ok": true}\n', encoding="utf-8")
    toml_f.write_text('name = "demo"\n', encoding="utf-8")

    dispatched: list[str] = []

    def make_stub(name: str, *, fail_msg: str = ""):
        def _stub(paths: list[str], **_kw) -> VerificationReport:
            dispatched.append(name)
            if fail_msg:
                return VerificationReport(
                    passed=False,
                    checker=name,
                    issues=(VerificationIssue(paths[0], 1, "error", name, fail_msg),),
                )
            return VerificationReport(passed=True, checker=name)
        return _stub

    monkeypatch.setattr(verify_gates, "ruff_check_verifier", make_stub("ruff"))
    monkeypatch.setattr(verify_gates, "targeted_pytest_verifier", make_stub("pytest"))
    monkeypatch.setattr(verify_gates, "tsc_check_verifier", make_stub("tsc", fail_msg="TS2322: type mismatch"))
    monkeypatch.setattr(verify_gates, "go_vet_verifier", make_stub("go-vet"))
    monkeypatch.setattr(verify_gates, "cargo_check_verifier", make_stub("cargo-check"))

    all_paths = [str(p) for p in (py_f, test_f, ts_f, go_f, rs_f, json_f, toml_f)]
    res = verify_repo_for_pr(tmp_path, changed_paths=all_paths)
    assert sorted(dispatched) == ["cargo-check", "go-vet", "pytest", "ruff", "tsc"]
    assert res["passed"] is False
    assert any(f["checker"] == "tsc" and "TS2322" in f["issues"][0] for f in res["failures"])

    # Invalid JSON/TOML also fails syntax gate cleanly without relying on external tools.
    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{bad", encoding="utf-8")
    res_json = verify_repo_for_pr(tmp_path, changed_paths=[str(bad_json)])
    assert res_json["passed"] is False
    assert res_json["failures"][0]["checker"] == "syntax"
