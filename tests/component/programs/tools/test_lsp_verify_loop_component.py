"""Component tests for LSP 3.17 pull/version protocol, .venv config, and polyglot git PR gates."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from openprogram.host._platform.process_ownership import ProcessTreeOwner
from openprogram.host.lsp import client as lsp_client
from openprogram.host.lsp.client import LanguageServer, ServerSpec
from openprogram.runtime.verification import gates as verify_gates
from openprogram.runtime.verification.gates import (
    VerificationIssue,
    VerificationReport,
    _git_changed_worktree_paths,
    lsp_diagnostics_verifier,
    verify_repo_for_pr,
)


FAKE_VERSIONED_PUSH_SERVER = textwrap.dedent('''
    import json, sys, time

    def send(payload):
        body = json.dumps(payload).encode("utf-8")
        sys.stdout.buffer.write(
            f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body
        )
        sys.stdout.buffer.flush()

    def read():
        headers = {}
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                return None
            line = line.strip()
            if not line:
                break
            name, _, value = line.partition(b":")
            headers[name.strip().lower()] = value.strip()
        length = int(headers.get(b"content-length", 0))
        return json.loads(sys.stdin.buffer.read(length).decode("utf-8")) if length else None

    seen_config = None
    seen_init_caps = None

    while True:
        msg = read()
        if msg is None:
            break
        method = msg.get("method")
        if method == "initialize":
            seen_init_caps = msg["params"]["capabilities"]
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}})
        elif method == "textDocument/didOpen":
            send({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "workspace/configuration",
                "params": {"items": [{"section": "python"}]},
            })
            cfg_reply = read()
            seen_config = cfg_reply.get("result")
            uri = msg["params"]["textDocument"]["uri"]
            send({
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {
                    "uri": uri,
                    "version": msg["params"]["textDocument"]["version"],
                    "diagnostics": [{
                        "severity": 1,
                        "range": {"start": {"line": 0, "character": 0}},
                        "source": "fake-push",
                        "message": "v1 diagnostic",
                    }],
                },
            })
        elif method == "textDocument/didChange":
            uri = msg["params"]["textDocument"]["uri"]
            ver = msg["params"]["textDocument"]["version"]
            # Emit a stale N-1 notification first, then the current version after 0.65s (> old 0.5s cap).
            send({
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {
                    "uri": uri,
                    "version": ver - 1,
                    "diagnostics": [{
                        "severity": 1,
                        "range": {"start": {"line": 0, "character": 0}},
                        "source": "fake-push",
                        "message": "stale N-1 diagnostic",
                    }],
                },
            })
            time.sleep(0.65)
            send({
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {
                    "uri": uri,
                    "version": ver,
                    "diagnostics": [{
                        "severity": 1,
                        "range": {"start": {"line": 1, "character": 2}},
                        "source": "fake-push",
                        "message": f"v{ver} fresh diagnostic",
                    }],
                },
            })
        elif method == "custom/inspect":
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {"config": seen_config, "init_caps": seen_init_caps},
            })
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
        elif method == "exit":
            break
''')


FAKE_PULL_ONLY_SERVER = textwrap.dedent('''
    import json, sys

    def send(payload):
        body = json.dumps(payload).encode("utf-8")
        sys.stdout.buffer.write(
            f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body
        )
        sys.stdout.buffer.flush()

    def read():
        headers = {}
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                return None
            line = line.strip()
            if not line:
                break
            name, _, value = line.partition(b":")
            headers[name.strip().lower()] = value.strip()
        length = int(headers.get(b"content-length", 0))
        return json.loads(sys.stdin.buffer.read(length).decode("utf-8")) if length else None

    while True:
        msg = read()
        if msg is None:
            break
        method = msg.get("method")
        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "capabilities": {
                        "diagnosticProvider": {"interFileDependencies": False, "workspaceDiagnostics": False},
                    },
                },
            })
        elif method == "textDocument/diagnostic":
            uri = msg["params"]["textDocument"]["uri"]
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "kind": "full",
                    "items": [{
                        "severity": 1,
                        "range": {"start": {"line": 0, "character": 4}},
                        "source": "fake-pull",
                        "message": "pull-only type mismatch",
                        "relatedInformation": [{
                            "location": {"uri": uri, "range": {"start": {"line": 4, "character": 0}}},
                            "message": "declared as int",
                        }],
                    }],
                },
            })
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
        elif method == "exit":
            break
''')


def _spawn_fake_lsp(tmp_path: Path, script_source: str, workspace: Path) -> LanguageServer:
    script = tmp_path / "fake_lsp.py"
    script.write_text(script_source, encoding="utf-8")
    tree = ProcessTreeOwner()
    process = tree.popen(
        [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    spec = ServerSpec(
        language_id="python",
        binary="fake-py-lsp",
        arguments=(),
        install_hint="none",
        extensions=(".py",),
    )
    server = LanguageServer(spec, str(workspace), process, tree)
    server.initialize()
    return server


def test_real_lsp_version_gating_1_5s_wait_and_venv_python_path(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    bin_dir = ws / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    bin_dir.mkdir(parents=True)
    py_exe = bin_dir / ("python.exe" if sys.platform == "win32" else "python")
    py_exe.write_text("", encoding="utf-8")
    target = ws / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")

    server = _spawn_fake_lsp(tmp_path, FAKE_VERSIONED_PUSH_SERVER, ws)
    with lsp_client._servers_lock:
        lsp_client._servers[("python", str(ws.resolve()))] = server
    try:
        uri = server.open_file(str(target))
        v1 = server.wait_for_diagnostics(uri, timeout=5.0)
        assert [d["message"] for d in v1] == ["v1 diagnostic"]

        inspected = server.request("custom/inspect", {})
        assert inspected["config"] == [{"pythonPath": str(py_exe.resolve())}]
        assert inspected["init_caps"]["textDocument"]["publishDiagnostics"]["relatedInformation"] is True

        # Edit bumps version to 2; server sends stale version 1 immediately and version 2 at 0.65s.
        # Old 0.5s cap or missing version check would return stale/empty; new 1.5s cap gets v2!
        target.write_text("x = 1\ny: int = 'bad'\n", encoding="utf-8")
        assert lsp_client.sync_warm_file(target, deleted=False) == 1
        diags = lsp_client.get_warm_diagnostics(target, wait_s=1.4)
        assert [d["message"] for d in diags] == ["v2 fresh diagnostic"]
    finally:
        with lsp_client._servers_lock:
            lsp_client._servers.pop(("python", str(ws.resolve())), None)
        server.stop()


def test_real_lsp_3_17_pull_only_diagnostics_round_trip(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "pull_mod.py"
    target.write_text("x: int = 'oops'\n", encoding="utf-8")

    server = _spawn_fake_lsp(tmp_path, FAKE_PULL_ONLY_SERVER, ws)
    with lsp_client._servers_lock:
        lsp_client._servers[("python", str(ws.resolve()))] = server
    try:
        assert server.supports_pull_diagnostics() is True
        assert lsp_client.sync_warm_file(target, deleted=False) == 1
        rep = lsp_diagnostics_verifier([str(target)], wait_s=1.2, wait_for_warming=False)
        assert not rep.passed
        assert len(rep.issues) == 1
        assert "pull-only type mismatch" in rep.issues[0].message
        assert "related pull_mod.py:5: declared as int" in rep.issues[0].message
    finally:
        with lsp_client._servers_lock:
            lsp_client._servers.pop(("python", str(ws.resolve())), None)
        server.stop()


def test_polyglot_git_changed_paths_and_verify_repo_for_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "poly_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# poly\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    subprocess.run(["git", "checkout", "-b", "feat/poly"], cwd=repo, check=True, capture_output=True)
    (repo / "web.ts").write_text("export const v: number = 1;\n", encoding="utf-8")
    (repo / "srv.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    (repo / "lib.rs").write_text("pub fn f() -> i32 { 1 }\n", encoding="utf-8")
    (repo / "cfg.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
    (repo / "cfg.toml").write_text('name = "poly"\n', encoding="utf-8")
    (repo / "node_modules" / "dep").mkdir(parents=True)
    (repo / "node_modules" / "dep" / "ignored.ts").write_text("export const x = (\n", encoding="utf-8")
    subprocess.run(["git", "add", "web.ts", "srv.go", "lib.rs", "cfg.json", "cfg.toml"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "add polyglot files"], cwd=repo, check=True, capture_output=True)

    # Clean worktree diffs main...HEAD and collects all polyglot files while excluding node_modules.
    changed = _git_changed_worktree_paths(repo, base_branch="main")
    names = {Path(p).name for p in changed}
    assert names == {"web.ts", "srv.go", "lib.rs", "cfg.json", "cfg.toml"}

    # verify_repo_for_pr dispatches tsc, go_vet, and cargo_check on this non-Python PR branch!
    called: list[str] = []
    monkeypatch.setattr(
        verify_gates,
        "tsc_check_verifier",
        lambda paths, **_kw: called.append("tsc") or VerificationReport(passed=True, checker="tsc"),
    )
    monkeypatch.setattr(
        verify_gates,
        "go_vet_verifier",
        lambda paths, **_kw: called.append("go-vet")
        or VerificationReport(
            passed=False,
            checker="go-vet",
            issues=(VerificationIssue(str(repo / "srv.go"), 2, "error", "go-vet", "unreachable code"),),
        ),
    )
    monkeypatch.setattr(
        verify_gates,
        "cargo_check_verifier",
        lambda paths, **_kw: called.append("cargo-check") or VerificationReport(passed=True, checker="cargo-check"),
    )

    gate = verify_repo_for_pr(repo, base_branch="main")
    assert sorted(called) == ["cargo-check", "go-vet", "tsc"]
    assert gate["passed"] is False
    assert any(f["checker"] == "go-vet" and "unreachable code" in f["issues"][0] for f in gate["failures"])
