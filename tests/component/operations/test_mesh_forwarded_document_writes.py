"""A paired mesh node changes a project's documents only with ``write_files``."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import types
import uuid
from urllib.parse import urlencode

import pytest

from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.state.mesh_state import DEFAULT_PEER_PERMISSIONS, MeshStateStore
from openprogram.state.store.project import project_store
from openprogram.state.store.project.identity import capture_directory_identity

OLD, NEW = b"old bytes", b"new bytes"


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def mesh_documents(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.txt").write_bytes(OLD)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    project = types.SimpleNamespace(id="p1", path=str(root),
                                    location_state="available", is_default=False,
                                    **capture_directory_identity(root))
    monkeypatch.setattr(project_store, "get_project", lambda key: project if key == "p1" else None)
    from openprogram.interfaces.server.server import create_app
    app = create_app()
    store = MeshStateStore(db_path=tmp_path / "mesh.db")
    store.update_identity(display_name="local", mesh_id="m-doc")
    yield app, MeshCoordinator(store=store), store, root
    store.close()


def paired(store: MeshStateStore, *extra: str):
    return store.upsert_peer(
        node_id="node-remote", mesh_id="m-doc", display_name="remote", routes=["http://127.0.0.1:18101"],
        permissions=[*DEFAULT_PEER_PERMISSIONS, *extra])


def forward(coordinator, peer, app, method, path, *, query=(), headers=None, body=b""):
    return asyncio.run(coordinator.handle_forwarded_http(peer, {
        "method": method, "path": path, "query": [list(pair) for pair in query],
        "headers": headers or {}, "body_b64": base64.b64encode(body).decode("ascii"),
    }, app=app))


def put_headers() -> dict[str, str]:
    return {"X-Baseline-Revision": digest(OLD), "Idempotency-Key": str(uuid.uuid4())}


CONTENT_QUERY = (("project_id", "p1"), ("path", "a.txt"))


def test_default_permissions_do_not_publish_a_document(mesh_documents):
    app, coordinator, store, root = mesh_documents
    peer = paired(store)
    assert "send_messages" in peer.permissions and "write_files" not in peer.permissions
    with pytest.raises(PermissionError, match="write_files"):
        forward(coordinator, peer, app, "PUT", "/api/documents/content",
                query=CONTENT_QUERY, headers=put_headers(), body=NEW)
    assert (root / "a.txt").read_bytes() == OLD


@pytest.mark.parametrize("path", ["/api/documents/history/restore", "/api/documents/office-install"])
def test_default_permissions_do_not_reach_the_other_document_writes(mesh_documents, path):
    app, coordinator, store, _ = mesh_documents
    with pytest.raises(PermissionError, match="write_files"):
        forward(coordinator, paired(store), app, "POST", path, body=b"{}")


def test_default_permissions_still_read_a_document(mesh_documents):
    app, coordinator, store, _ = mesh_documents
    result = forward(coordinator, paired(store), app, "GET", "/api/documents/history", query=CONTENT_QUERY)
    assert result["status"] == 200, base64.b64decode(result["body_b64"])


def test_write_files_publishes_a_document(mesh_documents):
    app, coordinator, store, root = mesh_documents
    result = forward(coordinator, paired(store, "write_files"), app, "PUT", "/api/documents/content",
                     query=CONTENT_QUERY, headers=put_headers(), body=NEW)
    assert result["status"] == 200, base64.b64decode(result["body_b64"])
    assert (root / "a.txt").read_bytes() == NEW


def call_route(app, method, path, *, authority, query=(), headers=None, body=b""):
    """One request to the routes themselves, as a caller the middleware already identified."""
    sent, messages = False, []

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode("ascii"),
        "query_string": urlencode(list(query)).encode("ascii"), "root_path": "",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 0), "server": ("127.0.0.1", 18100),
        "state": {"authority": authority},
    }
    async def run():
        # FastAPI's own middleware supplies this stack; the router alone needs it given.
        async with contextlib.AsyncExitStack() as stack:
            scope["fastapi_middleware_astack"] = stack
            await app.router(scope, receive, send)

    asyncio.run(run())
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, raw


def mesh_authority(*scopes: str) -> dict:
    return {"kind": "paired", "speaker_kind": "mesh_peer", "authority_tier": "paired",
            "principal_id": "mesh-peer/node-remote", "peer_node_id": "node-remote",
            "scopes": list(scopes), "workspace_id": "default"}


def test_the_routes_refuse_a_scoped_caller_without_files_write(mesh_documents):
    app, _, _, root = mesh_documents
    authority = mesh_authority("projects:read", "sessions:read", "files:read", "chat:write")
    status, raw = call_route(app, "PUT", "/api/documents/content", authority=authority,
                             query=CONTENT_QUERY, headers=put_headers(), body=NEW)
    assert status == 403, raw
    assert (root / "a.txt").read_bytes() == OLD
    restore = json.dumps({"project_id": "p1", "path": "a.txt", "version": "v", "baseline_revision": digest(OLD),
                          "idempotency_key": str(uuid.uuid4())}).encode()
    status, raw = call_route(app, "POST", "/api/documents/history/restore", authority=authority, body=restore)
    assert status == 403, raw


def test_the_routes_accept_a_scoped_caller_with_files_write(mesh_documents):
    app, _, _, root = mesh_documents
    status, raw = call_route(app, "PUT", "/api/documents/content", authority=mesh_authority("files:write"),
                             query=CONTENT_QUERY, headers=put_headers(), body=NEW)
    assert status == 200, raw
    assert (root / "a.txt").read_bytes() == NEW
