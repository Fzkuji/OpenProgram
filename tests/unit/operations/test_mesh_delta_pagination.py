"""Unit and integration tests for byte-bounded mesh delta pagination and daemon error surfacing."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import request_usage_scope, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.operations.mesh.continuity import reset_mesh_continuity_hub
from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.state.mesh_state import (
    DEFAULT_DELTA_PAGE_MAX_BYTES,
    DEFAULT_PEER_PERMISSIONS,
    MeshStateStore,
    parse_delta_cursor,
)
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.session.session_store import shared as _session_store_shared


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_DISABLE_P2P_AUTOSTART", "1")
    monkeypatch.setattr(_session_store_shared, "_default_store", None)
    reset_mesh_continuity_hub()
    reset_api_key_store()
    yield
    reset_mesh_continuity_hub()
    reset_api_key_store()


def _wire_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _make_paired_nodes(tmp_path: Path):
    """Build two real FastAPI-backed mesh nodes enforcing _MAX_MESH_BODY_BYTES, with HTTP telemetry."""
    nodes_by_url: dict[str, dict[str, Any]] = {}
    recorded_delta_posts: list[dict[str, Any]] = []

    class _RecordingASGITransport(httpx.ASGITransport):
        def __init__(self, app: Any, target_url: str) -> None:
            super().__init__(app=app)
            self._target_url = target_url

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body_len = len(request.content or b"")
            resp = await super().handle_async_request(request)
            if request.url.path == "/api/mesh/sync/delta":
                recorded_delta_posts.append({
                    "target": self._target_url,
                    "bytes": body_len,
                    "status": resp.status_code,
                })
            return resp

    def _build(name: str, port: int) -> dict[str, Any]:
        store = MeshStateStore(db_path=tmp_path / f"{name}_mesh.sqlite")
        store.update_identity(display_name=f"Node-{name.upper()}")
        url = f"http://127.0.0.1:{port}"

        def _resolver(target: str) -> httpx.AsyncBaseTransport | None:
            clean = target.rstrip("/")
            target_node = nodes_by_url.get(clean)
            if target_node is None:
                return None
            return _RecordingASGITransport(target_node["wrapped"], clean)

        coord = MeshCoordinator(store=store, transport_resolver=_resolver, local_routes_provider=lambda: [url])
        app = FastAPI()
        app.state.mesh_coordinator = coord

        @app.middleware("http")
        async def _usage(request, call_next):
            with request_usage_scope(request.scope):
                return await call_next(request)

        _routes_mesh.register(app, coordinator=coord)
        raw = bytes.fromhex((f"{port:04x}" * 16)[:64])
        auth = OwnerAuthState.from_raw_token(
            raw,
            owner_principal_id=f"owner/install/{port:016x}",
            bind_host="127.0.0.1",
            port=port,
            allowed_origins=(),
        )
        wrapped = OwnerAuthMiddleware(app, auth, mesh_store=store)
        node = {
            "name": name,
            "url": url,
            "store": store,
            "coord": coord,
            "wrapped": wrapped,
            "node_id": store.get_identity().node_id,
        }
        nodes_by_url[url] = node
        return node

    node_a = _build("a", 18411)
    node_b = _build("b", 18412)
    id_a = node_a["store"].get_identity()
    id_b = node_b["store"].get_identity()
    tok_ab = f"opm1.{id_b.node_id}.secret_token_ab_1234567890abcdef"
    tok_ba = f"opm1.{id_a.node_id}.secret_token_ba_1234567890abcdef"
    node_a["store"].upsert_peer(
        node_id=id_b.node_id,
        mesh_id=id_a.mesh_id,
        display_name="Node-B",
        routes=[node_b["url"]],
        active_route=node_b["url"],
        inbound_token=tok_ba,
        outbound_token=tok_ab,
        permissions=DEFAULT_PEER_PERMISSIONS,
        status="online",
    )
    node_b["store"].upsert_peer(
        node_id=id_a.node_id,
        mesh_id=id_a.mesh_id,
        display_name="Node-A",
        routes=[node_a["url"]],
        active_route=node_a["url"],
        inbound_token=tok_ab,
        outbound_token=tok_ba,
        permissions=DEFAULT_PEER_PERMISSIONS,
        status="online",
    )
    return node_a, node_b, recorded_delta_posts


def test_parse_delta_cursor_accepts_legacy_and_structured_rejects_malformed() -> None:
    assert parse_delta_cursor(None) is None
    assert parse_delta_cursor([42, "msg-1"]) == {"phase": "messages", "after": [42, "msg-1"]}
    assert parse_delta_cursor({"phase": "crdt", "after": [7, "ns", "k"]}) == {
        "phase": "crdt",
        "after": [7, "ns", "k"],
    }
    assert parse_delta_cursor({"phase": "messages", "after": None}) == {"phase": "messages", "after": None}
    assert parse_delta_cursor({"phase": "sessions", "offset": 12}) == {"phase": "sessions", "offset": 12}

    for invalid in (
        "bad",
        [True, "msg"],
        [-1, "msg"],
        {"phase": "unknown"},
        {"phase": "sessions", "offset": True},
        {"phase": "sessions", "offset": -5},
        {"phase": "crdt", "after": [1, "only_two"]},
        {"phase": "messages", "after": [1, 2]},
    ):
        assert parse_delta_cursor(invalid) is None


def test_export_delta_snapshot_paginates_messages_crdt_and_bounds_oversized_items(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = MeshStateStore(db_path=tmp_path / "paginate.sqlite")
    nid = store.get_identity().node_id

    # Seed messages BEFORE CRDT entries so message lamport_ts < CRDT lamport_ts.
    for i in range(12):
        store.record_message(
            f"m_{i:02d}",
            session_id="sess-1",
            owner_node_id=nid,
            origin_node_id=nid,
            role="user",
            content=f"message-{i:02d}-" + ("x" * 2_000),
            status="delivered",
        )
    # Seed CRDT entries that will span multiple pages under max_bytes=10_000.
    for i in range(8):
        store.put_crdt("notes", f"k_{i:02d}", "v" * 2_000)

    # Oversized single CRDT entry (exceeds page budget) should be safely skipped with a warning.
    store.put_crdt("notes", "too_big", "Z" * 15_000)

    # Oversized single message (exceeds page budget) should be safely truncated on the wire copy.
    original_huge = "H" * 15_000
    store.record_message(
        "m_huge",
        session_id="sess-1",
        owner_node_id=nid,
        origin_node_id=nid,
        role="assistant",
        content=original_huge,
        status="delivered",
    )

    page_limit = 10_000
    cursor = None
    seen_msgs: dict[str, dict[str, Any]] = {}
    seen_crdt: dict[str, dict[str, Any]] = {}
    pages = 0

    with caplog.at_level(logging.WARNING, logger="openprogram.state.mesh_state"):
        while True:
            snap = store.export_delta_snapshot(
                since_lamport=0,
                delta_cursor=cursor,
                max_bytes=page_limit,
            )
            pages += 1
            assert _wire_bytes(snap) <= page_limit
            for m in snap["messages"]:
                seen_msgs[m["client_msg_id"]] = m
            for c in snap["crdt"]:
                seen_crdt[f"{c['namespace']}/{c['key']}"] = c
            if not snap["has_more"]:
                assert snap["next_cursor"] is None
                break
            assert snap["next_cursor"] is not None and snap["next_cursor"] != cursor
            cursor = snap["next_cursor"]
            assert pages < 30

    assert pages >= 5
    # All 12 normal messages + the bounded huge message were exported without dropping earlier-lamport rows.
    assert set(seen_msgs.keys()) == {*(f"m_{i:02d}" for i in range(12)), "m_huge"}
    assert "[truncated for mesh sync]" in seen_msgs["m_huge"]["content"]
    # Local database was never mutated by wire truncation.
    assert store.get_message("m_huge")["content"] == original_huge
    # All normal CRDT entries exported; oversized CRDT skipped with warning.
    assert set(seen_crdt.keys()) == {f"notes/k_{i:02d}" for i in range(8)}
    assert any("skipping oversized CRDT entry notes/too_big" in r.message for r in caplog.records)
    store.close()


def test_sync_with_peer_handles_over_1mib_outgoing_and_bidirectional_deltas_without_413(
    tmp_path: Path,
) -> None:
    node_a, node_b, posts = _make_paired_nodes(tmp_path)
    id_a = node_a["node_id"]
    id_b = node_b["node_id"]

    # Populate >1.6 MiB of messages on A and >1.2 MiB of messages on B (both exceed _MAX_MESH_BODY_BYTES = 1 MiB).
    chunk_a = "A" * 40_000
    for i in range(42):
        node_a["store"].record_message(
            f"a_big_{i:02d}",
            session_id="sess-large-a",
            owner_node_id=id_a,
            origin_node_id=id_a,
            role="user",
            content=f"msg-a-{i:02d}:{chunk_a}",
            status="delivered",
        )
    # Also add >700 KiB of CRDT entries on A so CRDT + messages exceed 1 MiB across both phases.
    for i in range(30):
        node_a["store"].put_crdt("bulk_crdt", f"entry_{i:02d}", {"idx": i, "blob": "C" * 24_000})

    chunk_b = "B" * 40_000
    for i in range(32):
        node_b["store"].record_message(
            f"b_big_{i:02d}",
            session_id="sess-large-b",
            owner_node_id=id_b,
            origin_node_id=id_b,
            role="assistant",
            content=f"msg-b-{i:02d}:{chunk_b}",
            status="delivered",
        )

    res = asyncio.run(node_a["coord"].sync_with_peer(id_b))
    assert res["ok"] is True

    # Every single HTTP POST to /api/mesh/sync/delta stayed safely below 1 MiB and returned 200 (zero HTTP 413).
    assert len(posts) >= 4
    assert all(p["status"] == 200 for p in posts), posts
    assert all(p["bytes"] <= DEFAULT_DELTA_PAGE_MAX_BYTES + 4_096 for p in posts), posts
    assert all(p["bytes"] < _routes_mesh._MAX_MESH_BODY_BYTES for p in posts), posts

    # Both peers converged completely across all pages!
    for i in range(42):
        rec = node_b["store"].get_message(f"a_big_{i:02d}")
        assert rec is not None and rec["content"].startswith(f"msg-a-{i:02d}:")
    crdt_by_key = {e.key: e for e in node_b["store"].list_crdt("bulk_crdt")}
    for i in range(30):
        entry = crdt_by_key.get(f"entry_{i:02d}")
        assert entry is not None and entry.value["idx"] == i
    for i in range(32):
        rec = node_a["store"].get_message(f"b_big_{i:02d}")
        assert rec is not None and rec["content"].startswith(f"msg-b-{i:02d}:")

    # Follow-up sync should be a single small no-op page because peer_version_vector converged.
    posts.clear()
    res2 = asyncio.run(node_a["coord"].sync_with_peer(id_b))
    assert res2["ok"] is True
    assert len(posts) == 1
    assert posts[0]["status"] == 200
    assert posts[0]["bytes"] < 32_768

    node_a["store"].close()
    node_b["store"].close()


def test_sync_with_peer_handles_single_oversized_over_1mib_message_without_413(
    tmp_path: Path,
) -> None:
    node_a, node_b, posts = _make_paired_nodes(tmp_path)
    id_a = node_a["node_id"]
    id_b = node_b["node_id"]

    # Single 1.3 MiB message alone exceeds _MAX_MESH_BODY_BYTES = 1 MiB.
    node_a["store"].record_message(
        "single_giant",
        session_id="sess-giant",
        owner_node_id=id_a,
        origin_node_id=id_a,
        role="user",
        content="G" * 1_350_000,
        status="delivered",
    )
    node_a["store"].record_message(
        "after_giant",
        session_id="sess-giant",
        owner_node_id=id_a,
        origin_node_id=id_a,
        role="assistant",
        content="still synced cleanly",
        status="delivered",
    )

    res = asyncio.run(node_a["coord"].sync_with_peer(id_b))
    assert res["ok"] is True
    assert all(p["status"] == 200 for p in posts), posts
    assert all(p["bytes"] < _routes_mesh._MAX_MESH_BODY_BYTES for p in posts), posts

    synced_giant = node_b["store"].get_message("single_giant")
    assert synced_giant is not None
    assert "[truncated for mesh sync]" in synced_giant["content"]
    synced_after = node_b["store"].get_message("after_giant")
    assert synced_after is not None and synced_after["content"] == "still synced cleanly"

    node_a["store"].close()
    node_b["store"].close()


def test_control_plane_daemon_syncs_over_1mib_session_store_and_surfaces_peer_errors(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    node_a, node_b, posts = _make_paired_nodes(tmp_path)
    id_b = node_b["node_id"]

    # Replicate the #66 scenario: a SessionStore with >1.4 MiB of local conversation messages
    # attached to node_a.coord and synced via ControlPlaneDaemons._sync_mesh_if_due().
    ss = SessionStore(root_path=tmp_path / "sessions_root")
    ss.create_session("sess-huge-backlog", "default", title="Large Backlog")
    for idx in range(36):
        ss.append_after_head(
            "sess-huge-backlog",
            {
                "id": f"turn_{idx:02d}",
                "role": "user" if idx % 2 == 0 else "assistant",
                "content": f"turn-{idx:02d}:" + ("M" * 42_000),
            },
        )
    node_a["coord"].set_session_store(ss)

    daemons = ControlPlaneDaemons(mesh_coordinator=node_a["coord"], mesh_sync_interval_s=0.1)

    async def _run_daemon_checks() -> None:
        try:
            report = await daemons.run_once()
            assert report.mesh_peers_synced == 1, report
            assert report.errors == (), report
            assert len(posts) >= 3
            assert all(p["status"] == 200 for p in posts), posts
            assert node_b["store"].get_message("ss:sess-huge-backlog:turn_35") is not None

            # Now simulate an unreachable/failing peer and confirm ok=False is surfaced + logged.
            async def _failing_sync_all() -> dict[str, Any]:
                return {
                    id_b: {"ok": False, "error": f"peer '{id_b}' unreachable: HTTP 503"},
                }

            node_a["coord"].sync_all_peers = _failing_sync_all  # type: ignore[method-assign]
            daemons._last_mesh_sync = -1e9
            with caplog.at_level(logging.WARNING, logger="openprogram.operations.worker.control_plane_daemons"):
                fail_report = await daemons.run_once()
            assert fail_report.mesh_peers_synced == 0
            assert any(f"mesh_sync({id_b}):" in err and "HTTP 503" in err for err in fail_report.errors), (
                fail_report.errors
            )
            assert any("mesh peer sync failed" in rec.message and id_b in rec.message for rec in caplog.records)
        finally:
            await daemons._leave_mesh()

    asyncio.run(_run_daemon_checks())
    node_a["store"].close()
    node_b["store"].close()


def test_http_delta_sync_preserves_crdt_and_messages_across_sessions_page_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: CRDT entries must not be dropped when page 0 spills inside sessions/projects."""
    from openprogram.operations.mesh import coordinator as _coord_mod

    monkeypatch.setattr(_routes_mesh, "DEFAULT_DELTA_PAGE_MAX_BYTES", 2_048)
    monkeypatch.setattr(_coord_mod, "DEFAULT_DELTA_PAGE_MAX_BYTES", 2_048)

    node_a, node_b, posts = _make_paired_nodes(tmp_path)
    id_b = node_b["node_id"]

    # Seed 10 sessions with equal updated_at (exercises deterministic ordering + multi-page sessions),
    # plus CRDT entries and messages on Node B so Node A pulls across sessions -> crdt -> messages.
    same_ts = 1_700_000_000.0
    node_b["store"].upsert_sessions(
        id_b,
        [
            {
                "session_id": f"sess-b-{i:02d}",
                "title": f"Session {i:02d} " + ("T" * 160),
                "last_message_preview": "P" * 160,
                "updated_at": same_ts,
            }
            for i in range(10)
        ],
    )
    node_b["store"].put_crdt("prefs", "theme", {"mode": "dark"})
    node_b["store"].put_crdt("prefs", "locale", {"lang": "en"})
    node_b["store"].record_message(
        "msg-after-sessions",
        session_id="sess-b-00",
        owner_node_id=id_b,
        origin_node_id=id_b,
        role="assistant",
        content="hello after sessions and crdt",
        status="delivered",
    )

    # Disable anti-entropy repair so delta pagination alone must deliver every session, CRDT, and message.
    orig_compute_ae = node_b["store"].compute_anti_entropy_buckets
    monkeypatch.setattr(
        node_b["store"],
        "compute_anti_entropy_buckets",
        lambda **kw: {**orig_compute_ae(**kw), "root_hash": ""},
    )

    res = asyncio.run(node_a["coord"].sync_with_peer(id_b))
    assert res["ok"] is True
    assert len(posts) >= 4
    assert all(p["status"] == 200 for p in posts), posts

    synced_sessions = {s["session_id"] for s in node_a["store"].list_unified_sessions()}
    assert {f"sess-b-{i:02d}" for i in range(10)}.issubset(synced_sessions)
    crdt_map = {e.key: e.value for e in node_a["store"].list_crdt("prefs")}
    assert crdt_map == {"theme": {"mode": "dark"}, "locale": {"lang": "en"}}
    msg = node_a["store"].get_message("msg-after-sessions")
    assert msg is not None and msg["content"] == "hello after sessions and crdt"

    node_a["store"].close()
    node_b["store"].close()


def test_push_only_continuation_does_not_skip_concurrent_remote_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: skip_snapshot acks must not advance peer_vec/sync_clock past concurrent remote writes."""
    node_a, node_b, _posts = _make_paired_nodes(tmp_path)
    id_a = node_a["node_id"]
    id_b = node_b["node_id"]

    # Node B starts with 1 message (fits on page 0 so in_done=True on page 0).
    node_b["store"].record_message(
        "b_initial",
        session_id="sess-b",
        owner_node_id=id_b,
        origin_node_id=id_b,
        role="user",
        content="initial from B",
        status="delivered",
    )

    # Node A has >1.2 MiB of outgoing messages spanning multiple push-only pages after page 0.
    for i in range(32):
        node_a["store"].record_message(
            f"a_push_{i:02d}",
            session_id="sess-a",
            owner_node_id=id_a,
            origin_node_id=id_a,
            role="user",
            content=f"push-{i:02d}:" + ("X" * 42_000),
            status="delivered",
        )

    # Disable anti-entropy so only delta pagination + peer_vec/sync_clock are exercised.
    orig_compute_ae = node_b["store"].compute_anti_entropy_buckets
    monkeypatch.setattr(
        node_b["store"],
        "compute_anti_entropy_buckets",
        lambda **kw: {**orig_compute_ae(**kw), "root_hash": ""},
    )

    # Inject a concurrent write on Node B right when Node A sends its first skip_snapshot continuation page.
    concurrent_state: dict[str, Any] = {"done": False, "ts": 0}
    orig_export_ack = node_b["store"].export_delta_ack

    def _export_ack_with_concurrent_write(**kw):
        if not concurrent_state["done"]:
            concurrent_state["done"] = True
            rec_c, _ = node_b["store"].record_message(
                "b_concurrent_during_push",
                session_id="sess-b",
                owner_node_id=id_b,
                origin_node_id=id_b,
                role="assistant",
                content="written concurrently on B while A pushed page 1+",
                status="delivered",
            )
            concurrent_state["ts"] = int(rec_c["lamport_ts"])
        return orig_export_ack(**kw)

    monkeypatch.setattr(node_b["store"], "export_delta_ack", _export_ack_with_concurrent_write)

    res1 = asyncio.run(node_a["coord"].sync_with_peer(id_b))
    assert res1["ok"] is True
    assert concurrent_state["done"] is True
    concurrent_ts = int(concurrent_state["ts"])
    assert concurrent_ts > 0

    # Node A must NOT have advanced peer_vec[id_b] or last_sync_clock to or past B's concurrent write.
    peer_b = node_a["store"].get_peer(id_b)
    assert peer_b is not None
    peer_vec_after_1 = node_a["store"].get_peer_version_vector(id_b)
    assert peer_vec_after_1.get(id_b, 0) < concurrent_ts
    assert peer_b.last_sync_clock < concurrent_ts
    assert node_a["store"].get_message("b_concurrent_during_push") is None

    # Next delta sync must fetch the concurrent write from B without relying on anti-entropy.
    res2 = asyncio.run(node_a["coord"].sync_with_peer(id_b))
    assert res2["ok"] is True
    fetched = node_a["store"].get_message("b_concurrent_during_push")
    assert fetched is not None and fetched["content"] == "written concurrently on B while A pushed page 1+"
    assert node_a["store"].get_peer_version_vector(id_b).get(id_b, 0) >= concurrent_ts

    node_a["store"].close()
    node_b["store"].close()


def test_relay_rpc_delta_sync_preserves_crdt_across_sessions_page_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: relay_rpc /api/mesh/sync/delta preserves CRDT across sessions -> crdt pages."""
    from openprogram.operations.mesh import coordinator as _coord_mod
    from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc
    from openprogram.operations.mesh.relay_tunnel import reset_mesh_relay_broker
    from openprogram.state import mesh_state as _mesh_state_mod

    monkeypatch.setattr(_mesh_state_mod, "DEFAULT_DELTA_PAGE_MAX_BYTES", 2_048)
    monkeypatch.setattr(_coord_mod, "DEFAULT_DELTA_PAGE_MAX_BYTES", 2_048)
    reset_mesh_relay_broker()

    store_a = MeshStateStore(db_path=tmp_path / "rel_a.sqlite")
    store_b = MeshStateStore(db_path=tmp_path / "rel_b.sqlite")
    mesh_id = store_a.get_identity().mesh_id
    store_b.update_identity(mesh_id=mesh_id)
    coord_a = MeshCoordinator(store=store_a)
    coord_b = MeshCoordinator(store=store_b)
    id_a = store_a.get_identity().node_id
    id_b = store_b.get_identity().node_id

    store_a.upsert_peer(
        node_id=id_b,
        mesh_id=mesh_id,
        display_name="Relay-B",
        routes=[],
        permissions=DEFAULT_PEER_PERMISSIONS,
        status="online",
    )
    store_b.upsert_peer(
        node_id=id_a,
        mesh_id=mesh_id,
        display_name="Relay-A",
        routes=[],
        permissions=DEFAULT_PEER_PERMISSIONS,
        status="online",
    )

    same_ts = 1_700_000_000.0
    store_b.upsert_sessions(
        id_b,
        [
            {
                "session_id": f"rel-sess-{i:02d}",
                "title": f"Relay Session {i:02d} " + ("R" * 160),
                "last_message_preview": "Q" * 160,
                "updated_at": same_ts,
            }
            for i in range(8)
        ],
    )
    store_b.put_crdt("relay_prefs", "accent", {"color": "blue"})
    store_b.record_message(
        "rel-msg-1",
        session_id="rel-sess-00",
        owner_node_id=id_b,
        origin_node_id=id_b,
        role="assistant",
        content="relay hello after sessions and crdt",
        status="delivered",
    )

    orig_compute_ae = store_b.compute_anti_entropy_buckets
    monkeypatch.setattr(
        store_b,
        "compute_anti_entropy_buckets",
        lambda **kw: {**orig_compute_ae(**kw), "root_hash": ""},
    )

    async def _run_relay() -> None:
        loop = asyncio.get_running_loop()
        ch_a = bootstrap_mesh_relay_rpc(coord_a, loop=loop, register_global_hook=False)
        ch_b = bootstrap_mesh_relay_rpc(coord_b, loop=loop, register_global_hook=False)
        ch_a.register_peer_key(
            id_b,
            ch_b.crypto.public_key_b64,
            key_announcement=ch_b.crypto.sign_key_announcement(),
        )
        ch_b.register_peer_key(
            id_a,
            ch_a.crypto.public_key_b64,
            key_announcement=ch_a.crypto.sign_key_announcement(),
        )
        try:
            res = await coord_a.sync_with_peer(id_b)
            assert res["ok"] is True
            assert res.get("transport") == "relay_rpc"
        finally:
            await ch_a.stop()
            await ch_b.stop()

    try:
        asyncio.run(_run_relay())
        synced_sessions = {s["session_id"] for s in store_a.list_unified_sessions()}
        assert {f"rel-sess-{i:02d}" for i in range(8)}.issubset(synced_sessions)
        crdt_map = {e.key: e.value for e in store_a.list_crdt("relay_prefs")}
        assert crdt_map == {"accent": {"color": "blue"}}
        msg = store_a.get_message("rel-msg-1")
        assert msg is not None and msg["content"] == "relay hello after sessions and crdt"
    finally:
        reset_mesh_relay_broker()
        store_a.close()
        store_b.close()
