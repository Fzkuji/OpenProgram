"""Wave 19B tests: Symmetric N-computer mesh federation, transitive auto-mesh, CRDT sync, outbox & any-node messaging."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import request_usage_scope, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.state.mesh_state import MeshStateStore


@dataclass
class _NodeHarness:
    name: str
    base_url: str
    store: MeshStateStore
    coord: MeshCoordinator
    app: FastAPI
    wrapped: Any
    auth_state: OwnerAuthState
    owner_hdr: dict[str, str]
    offline: bool = False


def _build_node(
    name: str,
    port: int,
    tmp_path: Path,
    nodes_by_url: dict[str, _NodeHarness],
) -> _NodeHarness:
    store = MeshStateStore(db_path=tmp_path / f"{name}_mesh.sqlite")
    store.update_identity(display_name=f"Computer-{name.upper()}")
    base_url = f"http://127.0.0.1:{port}"

    def _resolve_transport(url: str) -> httpx.AsyncBaseTransport | None:
        target = nodes_by_url.get(url.rstrip("/"))
        if target is None or target.offline:
            class _OfflineTransport(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    raise httpx.ConnectError("node offline", request=request)
            return _OfflineTransport()
        return httpx.ASGITransport(app=target.wrapped)

    coord = MeshCoordinator(
        store=store,
        transport_resolver=_resolve_transport,
        local_routes_provider=lambda: [base_url],
    )
    handled_msgs: list[tuple[str, str]] = []
    coord.set_local_handler(
        lambda sid, txt, _proj: (handled_msgs.append((sid, txt)) or f"{name}-executed:{txt}")
    )

    app = FastAPI()
    app.state.mesh_coordinator = coord
    app.state.handled_msgs = handled_msgs

    @app.middleware("http")
    async def _attach_usage(request, call_next):
        with request_usage_scope(request.scope):
            return await call_next(request)

    @app.get("/api/secrets/ping")
    async def _secrets():
        return JSONResponse({"secret": "top-secret"})

    _routes_mesh.register(app, coordinator=coord)
    raw = bytes.fromhex((f"{port:04x}" * 16)[:64])
    auth_state = OwnerAuthState.from_raw_token(
        raw,
        owner_principal_id=f"owner/install/{port:016x}",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=(),
    )
    wrapped = OwnerAuthMiddleware(app, auth_state, mesh_store=store)
    node = _NodeHarness(
        name=name,
        base_url=base_url,
        store=store,
        coord=coord,
        app=app,
        wrapped=wrapped,
        auth_state=auth_state,
        owner_hdr={"Authorization": f"Bearer {auth_state.token}"},
    )
    nodes_by_url[base_url] = node
    return node


def test_three_computer_symmetric_mesh_transitive_join_messaging_crdt_outbox_and_revocation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path / "data"))
    reset_api_key_store()

    nodes: dict[str, _NodeHarness] = {}
    node_a = _build_node("a", 18301, tmp_path, nodes)
    node_b = _build_node("b", 18302, tmp_path, nodes)
    node_c = _build_node("c", 18303, tmp_path, nodes)
    all_nodes = (node_a, node_b, node_c)

    async def _scenario() -> None:
        ca = httpx.AsyncClient(transport=httpx.ASGITransport(app=node_a.wrapped), base_url=node_a.base_url, headers=node_a.owner_hdr)
        cb = httpx.AsyncClient(transport=httpx.ASGITransport(app=node_b.wrapped), base_url=node_b.base_url, headers=node_b.owner_hdr)
        cc = httpx.AsyncClient(transport=httpx.ASGITransport(app=node_c.wrapped), base_url=node_c.base_url, headers=node_c.owner_hdr)
        try:
            # Publish initial local projects + sessions on each computer (A and B share same repo_fingerprint!)
            assert (await ca.post("/api/mesh/projects/publish", json={"project_id": "proj-core", "name": "OpenProgram Core", "workdir": "/Users/alice/core", "repo_fingerprint": "git:openprogram-core"})).status_code == 200
            assert (await ca.post("/api/mesh/sessions/publish", json={"session_id": "sess-on-a", "project_id": "proj-core", "title": "Architecture Design"})).status_code == 200

            assert (await cb.post("/api/mesh/projects/publish", json={"project_id": "proj-core", "name": "OpenProgram Core", "workdir": "/home/bob/core", "repo_fingerprint": "git:openprogram-core"})).status_code == 200
            assert (await cb.post("/api/mesh/sessions/publish", json={"session_id": "sess-on-b", "project_id": "proj-core", "title": "GPU Kernel Bench"})).status_code == 200

            assert (await cc.post("/api/mesh/projects/publish", json={"project_id": "proj-web", "name": "Web Studio", "workdir": "/Users/carol/web"})).status_code == 200
            assert (await cc.post("/api/mesh/sessions/publish", json={"session_id": "sess-on-c", "project_id": "proj-web", "title": "UI Polish"})).status_code == 200

            # 1) Symmetric Mutual Pairing: A <-> B
            pair_ab = await ca.post("/api/mesh/pairings", json={"label": "MacBook B"})
            assert pair_ab.status_code == 200
            join_b = await cb.post("/api/mesh/join", json={"link": pair_ab.json()["link"]})
            assert join_b.status_code == 200

            # Both A and B mutually see each other and share the exact same mesh_id
            id_a = (await ca.get("/api/mesh/status")).json()["identity"]
            id_b = (await cb.get("/api/mesh/status")).json()["identity"]
            assert id_a["mesh_id"] == id_b["mesh_id"]
            assert any(p["node_id"] == id_b["node_id"] for p in (await ca.get("/api/mesh/peers")).json()["peers"])
            assert any(p["node_id"] == id_a["node_id"] for p in (await cb.get("/api/mesh/peers")).json()["peers"])

            # 2) Transitive N-node Auto-Mesh: C pairs ONLY with B -> automatically establishes C <-> A!
            pair_bc = await cb.post("/api/mesh/pairings", json={"label": "Workstation C", "auto_mesh": True})
            assert pair_bc.status_code == 200
            join_c = await cc.post("/api/mesh/join", json={"link": pair_bc.json()["link"]})
            assert join_c.status_code == 200
            assert id_a["node_id"] in join_c.json()["introduced_peers"]

            id_c = (await cc.get("/api/mesh/status")).json()["identity"]
            assert id_c["mesh_id"] == id_a["mesh_id"]

            # Sync C once with all peers so all 3 catalogs converge identically
            await ca.post("/api/mesh/sync/trigger")
            await cb.post("/api/mesh/sync/trigger")
            await cc.post("/api/mesh/sync/trigger")

            for cli in (ca, cb, cc):
                peers = (await cli.get("/api/mesh/peers")).json()["peers"]
                assert len(peers) == 2
                projs = (await cli.get("/api/mesh/projects")).json()["projects"]
                assert len(projs) == 3
                # Cross-machine linked repo detection works identically on every computer
                linked = [p for p in projs if p.get("repo_fingerprint") == "git:openprogram-core"]
                assert len(linked) == 2
                assert len(linked[0]["linked_nodes"]) == 2
                sessions = (await cli.get("/api/mesh/sessions")).json()["sessions"]
                assert {s["session_id"] for s in sessions} == {"sess-on-a", "sess-on-b", "sess-on-c"}

            # 3) Identical Any-Computer Messaging: User on C sends message to A's session -> executes ONCE on A & live-fans to B & C!
            msg_r = await cc.post(
                "/api/mesh/messages",
                json={"session_id": "sess-on-a", "content": "deploy preview", "client_msg_id": "msg-uniq-1"},
            )
            assert msg_r.status_code == 200
            assert msg_r.json()["status"] == "delivered"
            assert msg_r.json()["message"]["reply_text"] == "a-executed:deploy preview"
            assert node_a.app.state.handled_msgs == [("sess-on-a", "deploy preview")]

            # Idempotent retry does NOT re-execute on Node A
            dup_r = await cc.post(
                "/api/mesh/messages",
                json={"session_id": "sess-on-a", "content": "deploy preview", "client_msg_id": "msg-uniq-1"},
            )
            assert dup_r.status_code == 200
            assert dup_r.json()["deduplicated"] is True
            assert len(node_a.app.state.handled_msgs) == 1

            # Node B received the live event push and also holds the delivered message locally
            b_msgs = (await cb.get("/api/mesh/sessions/sess-on-a/messages")).json()["messages"]
            assert any(m["client_msg_id"] == "msg-uniq-1" and m["reply_text"] == "a-executed:deploy preview" for m in b_msgs)
            b_sse = await cb.get("/api/mesh/events?once=true")
            assert "mesh.message_delivered" in b_sse.text

            # 4) CRDT LWW Shared State Sync + Cross-Node Unified Search
            assert (await ca.put("/api/mesh/state/memory/release_target", json={"value": "2026-Q1"})).status_code == 200
            assert (await cb.put("/api/mesh/state/memory/release_target", json={"value": "2026-Q2"})).status_code == 200
            await ca.post("/api/mesh/sync/trigger")
            await cb.post("/api/mesh/sync/trigger")
            await cc.post("/api/mesh/sync/trigger")
            vals = {
                n.name: [e.value for e in n.store.list_crdt(namespace="memory") if e.key == "release_target"][0]
                for n in all_nodes
            }
            # Higher Lamport clock from B wins deterministically across all 3 computers
            assert vals == {"a": "2026-Q2", "b": "2026-Q2", "c": "2026-Q2"}

            search_c = (await cc.post("/api/mesh/search", json={"query": "GPU"})).json()
            assert any(s["session_id"] == "sess-on-b" for s in search_c["sessions"])

            # 5) Offline Resilience & Outbox Auto-Flush
            node_b.offline = True
            queued_r = await ca.post(
                "/api/mesh/messages",
                json={"session_id": "sess-on-b", "content": "offline catchup", "client_msg_id": "msg-offline-1"},
            )
            assert queued_r.status_code == 200
            assert queued_r.json()["status"] == "queued"
            assert (await ca.get("/api/mesh/status")).json()["queued_outbox"] == 1

            # Node B comes back online -> sync/flush delivers queued message!
            node_b.offline = False
            flush_r = await ca.post("/api/mesh/outbox/flush")
            assert flush_r.status_code == 200
            assert flush_r.json()["flushed"] == 1
            assert ("sess-on-b", "offline catchup") in node_b.app.state.handled_msgs

            # 6) Security: opm1. peer token cannot access non-mesh endpoints + cycle guard + cluster-wide revocation
            peer_tok_b_on_a = node_b.store.get_peer(id_a["node_id"]).outbound_token
            assert peer_tok_b_on_a and peer_tok_b_on_a.startswith("opm1.")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=node_a.wrapped),
                base_url=node_a.base_url,
                headers={"Authorization": f"Bearer {peer_tok_b_on_a}"},
            ) as peer_cli:
                assert (await peer_cli.get("/api/secrets/ping")).status_code == 403
                loop_r = await peer_cli.post(
                    "/api/mesh/messages",
                    headers={"X-OpenProgram-Mesh-Path": id_a["node_id"]},
                    json={"session_id": "sess-on-a", "content": "loop"},
                )
                assert loop_r.status_code == 400 and "loop" in loop_r.json()["error"]

            # Cluster-wide revocation of C initiated from A propagates to B immediately!
            peer_tok_c_on_a = node_c.store.get_peer(id_a["node_id"]).outbound_token
            peer_tok_c_on_b = node_c.store.get_peer(id_b["node_id"]).outbound_token
            rev_r = await ca.delete(f"/api/mesh/peers/{id_c['node_id']}?reason=retired")
            assert rev_r.status_code == 200
            assert id_b["node_id"] in rev_r.json()["propagated_to"]

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=node_a.wrapped), base_url=node_a.base_url) as rev_a:
                assert (await rev_a.get("/api/mesh/status", headers={"Authorization": f"Bearer {peer_tok_c_on_a}"})).status_code == 401
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=node_b.wrapped), base_url=node_b.base_url) as rev_b:
                assert (await rev_b.get("/api/mesh/status", headers={"Authorization": f"Bearer {peer_tok_c_on_b}"})).status_code == 401

            # 7) SDK v2 async parity against Node A
            class _ASGIAdapter:
                def __init__(self, c: httpx.AsyncClient) -> None:
                    self._c = c

                async def http(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
                    resp = await self._c.request(method, path, json=body)
                    resp.raise_for_status()
                    return resp.json()

            sdk = AsyncOpenProgram(url=node_a.base_url, token=node_a.auth_state.token)
            monkeypatch.setattr(sdk, "_connected", lambda: asyncio.sleep(0, result=_ASGIAdapter(ca)))
            assert (await sdk.get_mesh_status())["identity"]["node_id"] == id_a["node_id"]
            assert any(p["owner_node_id"] == id_a["node_id"] for p in await sdk.list_mesh_projects())
            crdt_out = await sdk.put_mesh_state("prefs", "theme", "dark")
            assert crdt_out["value"] == "dark"
            search_sdk = await sdk.search_mesh("GPU")
            assert any(s["session_id"] == "sess-on-b" for s in search_sdk["sessions"])
        finally:
            await ca.aclose()
            await cb.aclose()
            await cc.aclose()
            for n in all_nodes:
                n.store.close()

    asyncio.run(_scenario())

    # Sync wrapper parity check
    for m in (
        "get_mesh_status",
        "create_mesh_pairing",
        "join_mesh",
        "list_mesh_peers",
        "revoke_mesh_peer",
        "list_mesh_projects",
        "list_mesh_sessions",
        "send_mesh_message",
        "put_mesh_state",
        "search_mesh",
    ):
        assert callable(getattr(OpenProgram, m))
