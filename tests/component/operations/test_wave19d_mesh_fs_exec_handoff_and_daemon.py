"""Wave 19D tests: Multi-computer confined FS, 1-hop relay, audited remote exec, atomic session/git handoff, ControlPlaneDaemons mesh sync & SDK v2 parity."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import request_usage_scope, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_exec as _routes_mesh_exec
from openprogram.operations.mesh.continuity import reset_mesh_continuity_hub
from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.mesh_state import DEFAULT_PEER_PERMISSIONS, MeshStateStore
from openprogram.state.store.session.session_store import shared as _session_store_shared


@dataclass
class _MeshNode:
    name: str
    url: str
    store: MeshStateStore
    coord: MeshCoordinator
    wrapped: Any
    owner_hdr: dict[str, str]
    handled: list[tuple[str, str]]


def _init_git_repo(repo_dir: Path, initial_files: dict[str, str]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in initial_files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@openprogram.local"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True)


def _make_3node_mesh(tmp_path: Path):
    nodes_by_url: dict[str, _MeshNode] = {}
    blocked_edges: set[tuple[str, str]] = set()
    offline_urls: set[str] = set()

    def _build(name: str, port: int) -> _MeshNode:
        store = MeshStateStore(db_path=tmp_path / f"{name}_mesh.sqlite")
        store.update_identity(display_name=f"Computer-{name.upper()}")
        url = f"http://127.0.0.1:{port}"

        def _resolver(target: str) -> httpx.AsyncBaseTransport | None:
            clean = target.rstrip("/")
            if clean in offline_urls or (url, clean) in blocked_edges or clean not in nodes_by_url:
                class _Offline(httpx.AsyncBaseTransport):
                    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                        raise httpx.ConnectError("edge blocked or offline", request=request)
                return _Offline()
            return httpx.ASGITransport(app=nodes_by_url[clean].wrapped)

        coord = MeshCoordinator(store=store, transport_resolver=_resolver, local_routes_provider=lambda: [url])
        handled: list[tuple[str, str]] = []
        coord.set_local_handler(lambda sid, txt, _proj: (handled.append((sid, txt)) or f"{name}-executed:{txt}"))

        app = FastAPI()
        app.state.mesh_coordinator = coord

        @app.middleware("http")
        async def _usage(request, call_next):
            with request_usage_scope(request.scope):
                return await call_next(request)

        _routes_mesh.register(app, coordinator=coord)
        _routes_mesh_exec.register(app, coordinator=coord)
        raw = bytes.fromhex((f"{port:04x}" * 16)[:64])
        auth_state = OwnerAuthState.from_raw_token(
            raw,
            owner_principal_id=f"owner/install/{port:016x}",
            bind_host="127.0.0.1",
            port=port,
            allowed_origins=(),
        )
        wrapped = OwnerAuthMiddleware(app, auth_state, mesh_store=store)
        node = _MeshNode(
            name=name,
            url=url,
            store=store,
            coord=coord,
            wrapped=wrapped,
            owner_hdr={"Authorization": f"Bearer {auth_state.token}"},
            handled=handled,
        )
        nodes_by_url[url] = node
        return node

    a = _build("a", 18231)
    b = _build("b", 18232)
    c = _build("c", 18233)
    return a, b, c, blocked_edges, offline_urls


@pytest.fixture
def _isolated_mesh_test_state(monkeypatch: pytest.MonkeyPatch):
    """Isolate process-global stores and continuity hub before and after the test."""
    monkeypatch.setattr(_session_store_shared, "_default_store", None)
    reset_mesh_continuity_hub()
    reset_api_key_store()
    reset_dlp_engine()
    reset_audit_chain_store()
    yield
    get_dlp_engine().delete_policy(workspace_id="default")
    reset_dlp_engine()
    reset_mesh_continuity_hub()
    reset_api_key_store()
    reset_audit_chain_store()


def test_wave19d_mesh_fs_exec_handoff_daemon_and_sdk_e2e(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _isolated_mesh_test_state: None,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-be-scrubbed")

    node_a, node_b, node_c, blocked_edges, offline_urls = _make_3node_mesh(tmp_path)
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _init_git_repo(repo_a, {"src/app.py": "print('v1')\n", "secrets.txt": "token=sk-proj-1234567890abcdef\n"})
    _init_git_repo(repo_b, {"src/app.py": "print('v1')\n", "secrets.txt": "token=sk-proj-1234567890abcdef\n"})

    # Outside symlink escape inside repo_b
    outside_secret = tmp_path / "outside_host_secret.txt"
    outside_secret.write_text("TOP_SECRET_HOST", encoding="utf-8")
    escape_link = repo_b / "escape_link.txt"
    escape_link.symlink_to(outside_secret)

    # Enable DLP redaction on workspace
    get_dlp_engine().set_policy(
        DLPPolicy.from_dict({
            "enabled": True,
            "mode": "redact",
            "custom_patterns": [["sk_proj", r"sk-proj-[A-Za-z0-9]{10,}"]],
        }),
        workspace_id="default",
    )

    async def _scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=node_a.wrapped), base_url=node_a.url) as cli_a, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=node_b.wrapped), base_url=node_b.url) as cli_b, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=node_c.wrapped), base_url=node_c.url) as cli_c:

            # Publish matching fingerprint repos on A & B
            assert (
                await cli_a.post(
                    "/api/mesh/projects/publish",
                    headers=node_a.owner_hdr,
                    json={"project_id": "proj-shared", "name": "SharedApp", "workdir": str(repo_a), "repo_fingerprint": "fp-shared-1"},
                )
            ).status_code == 200
            assert (
                await cli_b.post(
                    "/api/mesh/projects/publish",
                    headers=node_b.owner_hdr,
                    json={"project_id": "proj-shared", "name": "SharedApp", "workdir": str(repo_b), "repo_fingerprint": "fp-shared-1"},
                )
            ).status_code == 200

            # Symmetric pairing A <-> B, then transitive C -> A -> full 3-node mesh!
            code_b = (await cli_b.post("/api/mesh/pairings", headers=node_b.owner_hdr, json={})).json()["code"]
            await node_a.coord.join_remote(node_b.url, code_b)
            code_a = (await cli_a.post("/api/mesh/pairings", headers=node_a.owner_hdr, json={})).json()["code"]
            join_c = await node_c.coord.join_remote(node_a.url, code_a)
            assert len(node_c.store.list_peers()) == 2
            assert node_b.store.get_identity().node_id in join_c["introduced_peers"]

            id_a = node_a.store.get_identity().node_id
            id_b = node_b.store.get_identity().node_id
            id_c = node_c.store.get_identity().node_id

            # 1) Remote FS read/list/stat/grep + DLP redaction + traversal/symlink rejection + 1-hop relay!
            r_list = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/list",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": "src"},
            )
            assert r_list.status_code == 200
            assert any(e["name"] == "app.py" for e in r_list.json()["entries"])

            r_read = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/read",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": "secrets.txt"},
            )
            assert r_read.status_code == 200
            assert "sk-proj-" not in r_read.json()["content"]

            r_grep = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/grep",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": ".", "pattern": "v1"},
            )
            assert r_grep.status_code == 200 and len(r_grep.json()["matches"]) >= 1

            # Traversal & symlink escape blocked!
            r_trav = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/read",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": "../outside_host_secret.txt"},
            )
            assert r_trav.status_code == 400  # relayed denial wrapped cleanly or 403/400 on target

            r_sym = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/read",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": "escape_link.txt"},
            )
            assert r_sym.status_code in (400, 403)

            # Direct local check confirms strict 403 on symlink escape & traversal directly on B
            r_sym_b = await cli_b.post(
                f"/api/mesh/nodes/{id_b}/files/read",
                headers=node_b.owner_hdr,
                json={"project_id": "proj-shared", "path": "escape_link.txt"},
            )
            assert r_sym_b.status_code == 403

            # 1-hop relay: block direct A -> B edge, verify A still reads B via C!
            blocked_edges.add((node_a.url, node_b.url))
            r_relay = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/stat",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": "src/app.py"},
            )
            assert r_relay.status_code == 200 and r_relay.json()["exists"] is True
            blocked_edges.clear()

            # 2) Write & remote_exec fail closed without explicit grant + AuditChainStore denial log
            denied_write = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/write",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": "src/new.txt", "content": "hi"},
            )
            assert denied_write.status_code == 400
            denied_exec = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/exec",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "command": [sys.executable, "-c", "print(1)"]},
            )
            assert denied_exec.status_code == 400
            audit_rows = get_audit_chain_store().query(category="mesh", limit=20)
            assert any(a.outcome == "denied" and "remote_exec" in a.action for a in audit_rows)

            # Grant A explicit write_files + remote_exec on Node B
            assert (
                await cli_b.patch(
                    f"/api/mesh/peers/{id_a}/permissions",
                    headers=node_b.owner_hdr,
                    json={"permissions": [*DEFAULT_PEER_PERMISSIONS, "write_files", "remote_exec"]},
                )
            ).status_code == 200

            ok_write = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/files/write",
                headers=node_a.owner_hdr,
                json={"project_id": "proj-shared", "path": "src/remote_written.txt", "content": "from-computer-a"},
            )
            assert ok_write.status_code == 200
            assert (repo_b / "src/remote_written.txt").read_text(encoding="utf-8") == "from-computer-a"

            # Remote command execution scrubs OPENAI_API_KEY and records durable mesh_exec_jobs
            exec_res = await cli_a.post(
                f"/api/mesh/nodes/{id_b}/exec",
                headers=node_a.owner_hdr,
                json={
                    "project_id": "proj-shared",
                    "command": [
                        sys.executable,
                        "-c",
                        "import os; print('EXEC_OK:' + str('OPENAI_API_KEY' in os.environ))",
                    ],
                },
            )
            assert exec_res.status_code == 200
            job = exec_res.json()["job"]
            assert job["status"] == "completed" and "EXEC_OK:False" in job["stdout"]
            get_job = await cli_a.get(
                f"/api/mesh/nodes/{id_b}/exec/{job['job_id']}",
                headers=node_a.owner_hdr,
            )
            assert get_job.status_code == 200 and get_job.json()["job"]["job_id"] == job["job_id"]

            # 3) Atomic Session + Git Worktree Handoff (A -> B, broadcast to C!)
            # Create a session on A with messages + dirty uncommitted git edit in repo_a
            assert (
                await cli_a.post(
                    "/api/mesh/sessions/publish",
                    headers=node_a.owner_hdr,
                    json={"session_id": "sess-handoff", "project_id": "proj-shared", "title": "Auth Refactor"},
                )
            ).status_code == 200
            m1 = await cli_a.post(
                "/api/mesh/messages",
                headers=node_a.owner_hdr,
                json={"session_id": "sess-handoff", "mesh_project_id": f"{id_a}:proj-shared", "content": "start work"},
            )
            assert m1.status_code == 200 and len(node_a.handled) == 1
            (repo_a / "src/app.py").write_text("print('v2-handed-off')\n", encoding="utf-8")

            ho = await cli_a.post(
                "/api/mesh/sessions/sess-handoff/handoff",
                headers=node_a.owner_hdr,
                json={"target_node_id": id_b, "include_git_diff": True, "apply_patch": True},
            )
            assert ho.status_code == 200
            assert ho.json()["patch_applied"] is True
            assert "v2-handed-off" in (repo_b / "src/app.py").read_text(encoding="utf-8")
            # Every node (A, B, C) now sees Node B as the owner!
            assert node_a.store.resolve_session_owner("sess-handoff") == id_b
            assert node_b.store.resolve_session_owner("sess-handoff") == id_b
            assert node_c.store.resolve_session_owner("sess-handoff") == id_b
            assert len(node_b.store.list_messages("sess-handoff")) >= 1

            # Next message sent from Computer C routes automatically to Computer B!
            m2 = await cli_c.post(
                "/api/mesh/messages",
                headers=node_c.owner_hdr,
                json={"session_id": "sess-handoff", "content": "continue on B"},
            )
            assert m2.status_code == 200
            assert ("sess-handoff", "continue on B") in node_b.handled
            assert ("sess-handoff", "continue on B") not in node_a.handled

            # 4) ControlPlaneDaemons background mesh auto-sync & outbox drain
            offline_urls.add(node_b.url)
            q_resp = await cli_a.post(
                "/api/mesh/messages",
                headers=node_a.owner_hdr,
                json={
                    "session_id": "sess-handoff",
                    "content": "queued while B slept",
                    "client_msg_id": "msg-daemon-flush-1",
                    "queue_if_offline": True,
                },
            )
            assert q_resp.json()["status"] == "queued"

            offline_urls.discard(node_b.url)
            daemons = ControlPlaneDaemons(
                mesh_coordinator=node_a.coord,
                mesh_sync_interval_s=0.1,
            )
            try:
                report = await daemons.run_once()
                assert report.mesh_peers_synced >= 1, f"sync failed: {report}"
                assert report.mesh_outbox_flushed >= 1
                assert ("sess-handoff", "queued while B slept") in node_b.handled
                # Second daemon tick should NOT duplicate execution
                report2 = await daemons.run_once()
                assert report2.mesh_outbox_flushed == 0
                assert sum(1 for s, t in node_b.handled if (s, t) == ("sess-handoff", "queued while B slept")) == 1
            finally:
                await daemons._leave_mesh()

            # 5) SDK v2 async parity
            class _ASGIAdapter:
                def __init__(self, c: httpx.AsyncClient, hdrs: dict[str, str]) -> None:
                    self._c = c
                    self._hdrs = hdrs

                async def http(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
                    resp = await self._c.request(method, path, json=body, headers=self._hdrs)
                    return resp.json()

            sdk = AsyncOpenProgram(url=node_a.url, token="dummy")
            monkeypatch.setattr(sdk, "_connected", lambda: asyncio.sleep(0, result=_ASGIAdapter(cli_a, node_a.owner_hdr)))
            sdk_stat = await sdk.mesh.nodes.file_op(id_b, "stat", project_id="proj-shared", path="src/app.py")
            assert sdk_stat["exists"] is True
            sdk_exec = await sdk.mesh.nodes.exec(id_b, project_id="proj-shared", command=[sys.executable, "-c", "print('sdk_exec')"])
            assert "sdk_exec" in sdk_exec["job"]["stdout"]
            assert (await sdk.mesh.nodes.get_exec_job(id_b, sdk_exec["job"]["job_id"]))["job_id"] == sdk_exec["job"]["job_id"]
            handoffs = await sdk.mesh.handoffs.list(session_id="sess-handoff")
            assert len(handoffs) >= 1 and handoffs[0]["to_node_id"] == id_b
            assert id_c != id_a

    asyncio.run(_scenario())

    # Sync wrapper parity
    for method_name in (
        "mesh_node_file_op",
        "mesh_node_exec",
        "mesh_get_exec_job",
        "mesh_handoff_session",
        "mesh_list_handoffs",
    ):
        assert callable(getattr(OpenProgram, method_name))
