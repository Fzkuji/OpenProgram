"""Wave 12D tests: pooled multi-lang code-graph + hybrid BM25/PageRank, and auto-LSP sync."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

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

        # 1. edit_tool triggers didOpen (no redundant didChangeWatchedFiles) + clears stale diagnostics + reindexes RepoCodeIndex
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
        assert [m for m, _ in notifications] == ["textDocument/didOpen"]

        # 2. write_execute on existing file triggers didChange (version 2) without redundant didChangeWatchedFiles
        notifications.clear()
        res_write = write_execute(str(target), content="def second_fn():\n    return 2\n")
        assert "Wrote" in res_write
        assert [m for m, _ in notifications] == ["textDocument/didChange"]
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
