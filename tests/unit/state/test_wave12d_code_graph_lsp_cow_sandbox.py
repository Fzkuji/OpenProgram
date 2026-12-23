"""Wave 12D tests: pooled multi-lang code-graph + hybrid BM25/PageRank, auto-LSP sync, and CoW sandbox fork + PTY."""
from __future__ import annotations

import asyncio
from pathlib import Path
import shlex
from types import SimpleNamespace
import sys
import httpx

from openprogram.host.backend.docker import DockerBackend
from openprogram.host.backend.local import LocalBackend
from openprogram.host.backend.remote_sandbox import RemoteSandboxBackend
from openprogram.host.backend.sandbox_snapshots import (
    LocalCowSandboxDriver,
    PtySessionStream,
    SandboxSnapshotRegistry,
    get_sandbox_snapshot_registry,
    reset_sandbox_snapshot_registry,
)
from openprogram.host.lsp import client as lsp_client
from openprogram.host.lsp.client import ServerSpec, path_to_uri
from openprogram.programs.tools.code.repo_graph import _repo_code_graph_impl
from openprogram.programs.tools.code.semble.shared import (
    clear_repo_code_index_cache,
    get_repo_code_index,
)
from openprogram.programs.tools.files.apply_patch import execute as apply_patch_execute
from openprogram.programs.tools.files.edit import edit as edit_tool
from openprogram.programs.tools.files.write import execute as write_execute
from openprogram.runtime.context.prompt_assembly.components import (
    _REPO_MAP_CACHE as _PROMPT_REPO_MAP_CACHE,
    _build_repo_map,
)
from openprogram.runtime.execution import AttemptStore, ExecutionCheckpointStore, ExecutionStore
from openprogram.runtime.execution.counterfactual import fork_execution_live
from openprogram.state.code_index import (
    _REPO_MAP_CACHE as _INDEX_RENDER_CACHE,
    clear_repo_map_cache,
    close_pooled_repo_indices,
    get_pooled_repo_index,
    notify_repo_file_changed,
)


def _setup_state_env(monkeypatch, tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    return state_dir


def test_multilang_extraction_pagerank_hybrid_search_and_warm_pool(monkeypatch, tmp_path: Path):
    _setup_state_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "core_engine.ts").write_text(
        "export class TokenRouter {\n"
        "  routeRequest(model: string): string { return model; }\n"
        "}\n"
        "export const computeAffinity = (key: string) => key;\n",
        encoding="utf-8",
    )
    (repo / "src" / "gateway.ts").write_text(
        'import { TokenRouter, computeAffinity } from "./core_engine";\n'
        "export function handleGateway(k: string): string {\n"
        "  const r = new TokenRouter();\n"
        "  computeAffinity(k);\n"
        "  return r.routeRequest(k);\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "worker.go").write_text(
        'package main\nimport (\n  "fmt"\n)\n'
        "type WorkerPool struct{}\n"
        "func (w *WorkerPool) DispatchJob(id string) {\n"
        "  fmt.Println(id)\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "engine.rs").write_text(
        "use std::collections::HashMap;\n"
        "pub struct LeaseGuard;\n"
        "impl LeaseGuard {\n"
        "  pub fn acquire_lease(&self) -> bool { true }\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "Main.java").write_text(
        "import java.util.List;\n"
        "public class BillingLedger {\n"
        "  public void finalizePeriod(String ws) {}\n"
        "}\n",
        encoding="utf-8",
    )

    try:
        idx1 = get_pooled_repo_index(repo, refresh=True)
        idx2 = get_repo_code_index(repo, refresh=False)
        assert idx1 is idx2

        # Prompt assembly reuses the exact same warm pooled instance
        monkeypatch.setenv("OPENPROGRAM_AUTO_REPO_MAP", "1")
        _PROMPT_REPO_MAP_CACHE.clear()
        monkeypatch.chdir(repo)
        block = _build_repo_map(SimpleNamespace(workdir=str(repo)))
        assert "<repo-map>" in block
        assert "TokenRouter" in block

        # Multi-language symbol extraction checks
        ts_hits = idx1.search_symbols("routeRequest")
        assert any(s["relpath"] == "src/core_engine.ts" and s["qualname"] == "TokenRouter.routeRequest" for s in ts_hits)
        go_hits = idx1.search_symbols("DispatchJob")
        assert any(s["relpath"] == "worker.go" and s["qualname"] == "WorkerPool.DispatchJob" and s["kind"] == "method" for s in go_hits)
        rs_hits = idx1.search_symbols("acquire_lease")
        assert any(s["relpath"] == "engine.rs" and s["qualname"] == "LeaseGuard.acquire_lease" for s in rs_hits)
        java_hits = idx1.search_symbols("finalizePeriod")
        assert any(s["relpath"] == "Main.java" and s["qualname"] == "BillingLedger.finalizePeriod" for s in java_hits)

        # PageRank ranks imported core_engine higher than peripheral files
        ranks = idx1.compute_pagerank()
        assert ranks["src/core_engine.ts"] > ranks["Main.java"]

        # Hybrid search (BM25 + PageRank) via index and tool impl
        hyb = idx1.hybrid_search("TokenRouter route")
        assert hyb and hyb[0]["relpath"] == "src/core_engine.ts"
        tool_res = _repo_code_graph_impl("hybrid_search", "acquire lease", root=str(repo), allowed_root=str(repo))
        assert tool_res["count"] >= 1
        assert tool_res["symbols"][0]["name"] == "acquire_lease"

        # Render cache populated, then surgical notify_repo_file_changed refreshes & invalidates cache
        _ = idx1.render_repo_map()
        assert any(k[0] == str(repo.resolve()) for k in _INDEX_RENDER_CACHE)
        (repo / "src" / "core_engine.ts").write_text(
            "export class TokenRouter {\n"
            "  routeRequest(model: string): string { return model; }\n"
            "  newPinnedRoute(): void {}\n"
            "}\n",
            encoding="utf-8",
        )
        updated = notify_repo_file_changed(repo / "src" / "core_engine.ts")
        assert updated == 1
        assert not any(k[0] == str(repo.resolve()) for k in _INDEX_RENDER_CACHE)
        assert any(s["name"] == "newPinnedRoute" for s in idx1.search_symbols("newPinnedRoute"))
    finally:
        clear_repo_map_cache()
        _PROMPT_REPO_MAP_CACHE.clear()
        clear_repo_code_index_cache()
        close_pooled_repo_indices()


def test_auto_warm_lsp_sync_on_edit_write_and_apply_patch(monkeypatch, tmp_path: Path):
    _setup_state_env(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "app.py"
    target.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    # Warm pooled code index on same workspace
    idx = get_pooled_repo_index(ws, refresh=True)

    # Inject fake running warm LSP server into client._servers (never spawns cold binary)
    notifications: list[tuple[str, dict]] = []
    fake_uri = path_to_uri(str(target))

    class _FakeServer:
        spec = ServerSpec("python", "pyright-langserver", ("--stdio",), "pip", (".py",))
        workspace = str(ws)
        process = SimpleNamespace(poll=lambda: None)
        _diagnostics = {fake_uri: [{"message": "stale error"}]}
        _opened = set()
        _versions = {}
        last_used_at = 0.0

        def touch(self):
            return None

        def notify(self, method: str, params: dict) -> None:
            notifications.append((method, params))

        def open_file(self, file_path: str) -> str:
            uri = path_to_uri(file_path)
            version = self._versions.get(uri, 0) + 1
            method = "textDocument/didChange" if uri in self._opened else "textDocument/didOpen"
            text = Path(file_path).read_text(encoding="utf-8")
            self._diagnostics.pop(uri, None)
            self.notify(method, {"textDocument": {"uri": uri, "version": version}, "text": text})
            self._opened.add(uri)
            self._versions[uri] = version
            return uri

        def close_file(self, file_path: str) -> bool:
            uri = path_to_uri(file_path)
            was = uri in self._opened
            if was:
                self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
            self._opened.discard(uri)
            self._versions.pop(uri, None)
            self._diagnostics.pop(uri, None)
            return was

    fake_srv = _FakeServer()
    try:
        with lsp_client._servers_lock:
            lsp_client._servers[("python", str(ws.resolve()))] = fake_srv

        # Bypass sandbox path refusal in unit test by permitting tmp_path via resolve/validate
        monkeypatch.setattr("openprogram.host.sandbox.validate_write_path", lambda _p: None)

        # 1. edit_tool triggers didOpen + didChangeWatchedFiles + clears stale diagnostics + reindexes RepoCodeIndex
        res_edit = asyncio.run(
            edit_tool.execute(
                "tc_edit_1",
                {
                    "file_path": str(target),
                    "old_string": "return 'hi'",
                    "new_string": "def added_fn():\n    return 'hello'",
                },
                None,
                None,
            )
        )
        assert "Edited" in str(res_edit.content[0].text)
        assert fake_uri not in fake_srv._diagnostics
        assert [m for m, _ in notifications[:2]] == ["textDocument/didOpen", "workspace/didChangeWatchedFiles"]

        # 2. write_execute on existing file triggers didChange (version 2)
        notifications.clear()
        res_write = write_execute(str(target), content="def second_fn():\n    return 2\n")
        assert "Wrote" in res_write
        assert [m for m, _ in notifications] == ["textDocument/didChange", "workspace/didChangeWatchedFiles"]
        assert fake_srv._versions[fake_uri] == 2
        assert any(s["name"] == "second_fn" for s in idx.search_symbols("second_fn"))

        # 3. apply_patch Update + Delete File triggers didChange then didClose
        notifications.clear()
        patch_upd = (
            "*** Begin Patch\n"
            f"*** Update File: {target}\n"
            "@@\n"
            " def second_fn():\n"
            "-    return 2\n"
            "+    return 3\n"
            "*** End Patch\n"
        )
        res_patch = apply_patch_execute(patch_upd)
        assert "Updated" in res_patch
        assert any(m == "textDocument/didChange" for m, _ in notifications)

        notifications.clear()
        patch_del = f"*** Begin Patch\n*** Delete File: {target}\n*** End Patch\n"
        res_del = apply_patch_execute(patch_del)
        assert "Deleted" in res_del
        assert [m for m, _ in notifications] == ["textDocument/didClose", "workspace/didChangeWatchedFiles"]
        assert idx.search_symbols("second_fn") == []
    finally:
        with lsp_client._servers_lock:
            lsp_client._servers.pop(("python", str(ws.resolve())), None)
        clear_repo_map_cache()
        close_pooled_repo_indices()


def test_cow_sandbox_snapshot_fork_pty_and_counterfactual_lineage(monkeypatch, tmp_path: Path):
    _setup_state_env(monkeypatch, tmp_path)
    src_ws = tmp_path / "workspace"
    src_ws.mkdir()
    (src_ws / "hello.txt").write_text("baseline", encoding="utf-8")

    # 1. LocalCowSandboxDriver snapshot + fork isolation
    reg = SandboxSnapshotRegistry(tmp_path / "snaps.sqlite")
    driver = LocalCowSandboxDriver()
    try:
        snap_info = driver.snapshot(
            src_ws,
            tmp_path / "snap1",
            execution_id="exec_0",
            checkpoint_id="ckpt_0",
            registry=reg,
        )
        assert Path(snap_info["snapshot_dir"], "hello.txt").read_text(encoding="utf-8") == "baseline"
        fork_info = driver.fork(
            snap_info["snapshot_dir"],
            tmp_path / "fork1",
            parent_snapshot_id=snap_info["snapshot_id"],
            execution_id="exec_1",
            registry=reg,
        )
        # Mutating forked workspace never mutates snapshot or baseline
        (Path(fork_info["target_dir"]) / "hello.txt").write_text("forked-mutation", encoding="utf-8")
        assert (src_ws / "hello.txt").read_text(encoding="utf-8") == "baseline"
        assert Path(snap_info["snapshot_dir"], "hello.txt").read_text(encoding="utf-8") == "baseline"
        latest = reg.latest_for_execution("exec_1")
        assert latest is not None and latest.parent_snapshot_id == snap_info["snapshot_id"]
    finally:
        reg.close()

    # 2. LocalBackend & PtySessionStream async interactive streaming
    local_spec = LocalBackend().pty_stream_spec(
        f"{shlex.quote(sys.executable)} -c \"import sys; line=sys.stdin.readline(); print('ECHO:' + line.strip())\"",
        cols=100,
        rows=30,
        cwd=str(src_ws),
    )
    assert local_spec["mode"] == "local_pty"

    async def _run_pty():
        stream = PtySessionStream(
            local_spec["argv"], cwd=str(src_ws), cols=100, rows=30, env=local_spec.get("env"))
        await stream.start()
        try:
            resized = await stream.resize(132, 42)
            assert isinstance(resized, bool)
            await stream.write(b"ping123\n")
            chunks: list[bytes] = []
            async for chunk in stream.stream_chunks(poll_timeout_s=0.15):
                chunks.append(chunk)
                if b"ECHO:ping123" in b"".join(chunks):
                    break
            assert b"ECHO:ping123" in b"".join(chunks)
        finally:
            await stream.close()

    asyncio.run(_run_pty())

    # 3. DockerBackend.fork + pty_stream_spec & RemoteSandboxBackend.fork + fork_execution_live
    store = ExecutionStore(tmp_path / "execs.sqlite")
    try:
        store.create_revision(manifest={"workflow": "cow"}, revision_id="rev_cow")
        exec_rec = store.create_execution(
            session_id="sess-cow",
            revision_id="rev_cow",
        )
        att, exec_rec = AttemptStore(store).lease(
            exec_rec.execution_id, expected_version=exec_rec.status_version, owner_id="owner-cow"
        )
        att, exec_rec = AttemptStore(store).activate(
            att.attempt_id, generation=att.generation, expected_execution_version=exec_rec.status_version
        )
        ckpt, exec_rec = ExecutionCheckpointStore(store).publish(
            exec_rec.execution_id,
            expected_version=exec_rec.status_version,
            revision_id="rev_cow",
            parent_checkpoint_id=None,
            frontier=[],
            state_refs={},
            completed_actions=[],
            effect_receipts=[],
            child_frontier={},
            pending_command_ids=[],
            created_by_attempt_id=att.attempt_id,
        )

        # Docker fork
        docker_parent = DockerBackend(image="ubuntu:24.04", container="op-test-c1", org_id="org-1")
        fake_runner = lambda cmd, **_kw: SimpleNamespace(
            returncode=0,
            stdout="sha256:abc123\n" if cmd[:2] == ["docker", "commit"] else "",
            stderr="",
        )
        snap_doc = docker_parent.snapshot(name="snap-docker-0", runner=fake_runner, execution_id=exec_rec.execution_id, checkpoint_id=ckpt.checkpoint_id)
        assert snap_doc["image"] == "snap-docker-0"
        assert get_sandbox_snapshot_registry().get("snap-docker-0") is not None
        docker_child = docker_parent.fork("snap-docker-0", container_name="op-test-c1-fork")
        assert docker_child.image == "snap-docker-0"
        assert docker_child.forked_from_snapshot == "snap-docker-0"
        assert docker_child.pty_stream_spec()["mode"] == "docker_exec_pty"

        # RemoteSandboxBackend fork + pty_stream_spec via fork_execution_live
        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/snapshot":
                return httpx.Response(200, json={"snapshot_id": "rsnap_99"})
            if request.url.path == "/fork":
                return httpx.Response(200, json={"sandbox_id": "rsbx_fork_1"})
            return httpx.Response(404, json={"error": "not found"})

        remote_parent = RemoteSandboxBackend(
            "http://127.0.0.1:9999",
            sandbox_id="rsbx_base",
            allow_private=True,
            transport=httpx.MockTransport(_handler),
        )
        assert remote_parent.pty_stream_spec()["mode"] == "remote_ws"

        forked_handles: list[RemoteSandboxBackend] = []
        res = asyncio.run(
            fork_execution_live(
                exec_rec.execution_id,
                store=store,
                fork_at_step=0,
                mode="continue",
                sandbox_backend=remote_parent,
                on_sandbox_forked=forked_handles.append,
            )
        )
        assert res["baseline_sandbox_snapshot_id"] == "snap-docker-0"
        assert res["sandbox_fork"]["forked"] is True
        assert res["sandbox_fork"]["sandbox_ref"] == "rsbx_fork_1"
        assert res["sandbox_fork"]["pty_stream_spec"]["mode"] == "remote_ws"
        assert len(forked_handles) == 1
        assert forked_handles[0].sandbox_id == "rsbx_fork_1"

        child_snaps = get_sandbox_snapshot_registry().list_for_execution(res["branch_execution_id"])
        assert len(child_snaps) == 1
        assert child_snaps[0].parent_snapshot_id == "snap-docker-0"
    finally:
        reset_sandbox_snapshot_registry()
        if hasattr(store, "close"):
            store.close()
