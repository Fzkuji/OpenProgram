"""A paired mesh node changes project documents or files only with ``write_files``,
and acts with owner authority over forwarded HTTP only with ``remote_exec``."""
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
from openprogram.state.mesh_state import (
    DEFAULT_PEER_PERMISSIONS,
    OWNER_AUTHORITY_PERMISSION,
    MeshStateStore,
)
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


def test_default_permissions_preview_an_earlier_version_by_its_bytes(mesh_documents):
    app, coordinator, store, _ = mesh_documents
    result = forward(coordinator, paired(store), app, "POST", "/api/documents/office-preview",
                     query=(("path", "a.rtf"),), body=rb"{\rtf1 Hello}")
    assert result["status"] == 200 and b"Hello" in base64.b64decode(result["body_b64"])


def test_default_permissions_look_up_a_selected_place(mesh_documents):
    app, coordinator, store, root = mesh_documents
    import json
    import zipfile

    space = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    with zipfile.ZipFile(root / "a.docx", "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{space}"><w:body><w:p><w:r><w:t>One</w:t></w:r></w:p></w:body></w:document>')
    query = (("project_id", "p1"), ("path", "a.docx"))

    def look_up(body: bytes):
        result = forward(coordinator, paired(store), app, "POST", "/api/documents/office-place", query=query, body=body)
        return result["status"], json.loads(base64.b64decode(result["body_b64"]))

    status, found = look_up(json.dumps({"paragraphs": ["One"], "before": [], "after": []}).encode())
    assert status == 200 and [place["place"] for place in found["places"]] == ["p1"] and found["certain"]
    assert found["revision"] == digest((root / "a.docx").read_bytes())
    for wrong in (b"[]", b"{", b"\xff"):
        assert look_up(wrong)[0] == 400


def test_default_permissions_still_read_a_document(mesh_documents):
    app, coordinator, store, _ = mesh_documents
    result = forward(coordinator, paired(store), app, "GET", "/api/documents/history", query=CONTENT_QUERY)
    assert result["status"] == 200, base64.b64decode(result["body_b64"])


def _word(path, text: str) -> str:
    import zipfile

    space = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{space}"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return str(path)


def status_of(call, *args, **kwargs) -> int:
    """The status of a response. The routes alone, without the app around them, raise a refusal."""
    from fastapi import HTTPException

    try:
        found = call(*args, **kwargs)
    except HTTPException as refused:
        return refused.status_code
    return found["status"] if isinstance(found, dict) else found[0]


def test_a_paired_computer_and_a_key_read_no_file_outside_the_projects(mesh_documents, tmp_path, monkeypatch):
    """The owner's page also reads knowledge folders, files opened from the file manager and the home folder."""
    from openprogram.state import opened_files
    from openprogram.state.knowledge import collections as knowledge

    app, coordinator, store, root = mesh_documents
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    (tmp_path / "Documents").mkdir()
    salary = _word(tmp_path / "Documents" / "salary.docx", "Salary")
    knowledge.add_sources(knowledge.create("Office").id, [str(tmp_path / "Documents"), str(root)])
    opened = _word(tmp_path / "opened.docx", "Opened")
    assert opened_files.remember(opened)
    plan = _word(root / "plan.docx", "Plan")
    home = types.SimpleNamespace(id="default", path=str(tmp_path), is_default=True, location_state="available", machine_id="")
    project = project_store.get_project("p1")
    monkeypatch.setattr(project_store, "get_project", {"p1": project, "default": home}.get)
    monkeypatch.setattr(project_store, "list_projects", lambda: [home, project])

    owner = {"speaker_kind": "owner", "authority_tier": "owner"}
    key = {"speaker_kind": "api_key", "authority_tier": "paired", "principal_id": "user/script", "scopes": ["*"]}
    peer = paired(store)
    reads = [("GET", "/api/documents/stat", b""), ("GET", "/api/documents/office-preview", b""),
             ("POST", "/api/documents/office-place", b"{}")]
    for path, expected in ((salary, 403), (opened, 403), (plan, 200)):
        query = (("path", path),)
        for method, route, body in reads:
            assert status_of(forward, coordinator, peer, app, method, route, query=query, body=body) == expected, (route, path)
            assert status_of(call_route, app, method, route, authority=key, query=query, body=body) == expected, (route, path)
            assert status_of(call_route, app, method, route, authority=owner, query=query, body=body) == 200, (route, path)
        for route in ("/api/file-raw", "/api/file-read"):
            assert status_of(call_route, app, "GET", route, authority=key, query=query) == expected, (route, path)
    # A project or folder that the route itself does not look at vouches for no file; the canvas is read by any path.
    for path in (salary, opened):
        for route in ("/api/file-raw", "/api/file-read", "/api/file-thumbnail", "/api/canvas"):
            named = (("path", path), ("project_id", "p1"), ("root", str(root)))
            assert status_of(call_route, app, "GET", route, authority=key, query=named) == 403, (route, path)
    at_home = (("project_id", "default"), ("path", "Documents/salary.docx"))
    for route in ("/api/documents/content", "/api/documents/office-preview", "/files/raw", "/api/file-page"):
        assert status_of(call_route, app, "GET", route, authority=key, query=at_home) == 403, route
    assert status_of(forward, coordinator, peer, app, "GET", "/api/documents/content", query=at_home) == 403


def test_a_paired_computer_and_a_key_learn_of_no_file_outside_the_projects(mesh_documents, tmp_path, monkeypatch):
    """The routes that name files answer a limited caller about the projects alone, and alike for a file that is there or not."""
    from openprogram.interfaces.server.routes.files import file_search
    from openprogram.state import directory_references

    app, coordinator, store, root = mesh_documents
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "salary.txt").write_text("1", encoding="utf-8")
    monkeypatch.setenv("OPENPROGRAM_PROJECT_ROOT", str(checkout))
    directory_references.add_reference("notes", str(checkout))
    home = types.SimpleNamespace(id="default", path=str(tmp_path), is_default=True, location_state="available", machine_id="")
    project = project_store.get_project("p1")
    monkeypatch.setattr(project_store, "get_project", {"p1": project, "default": home}.get)
    monkeypatch.setattr(project_store, "list_projects", lambda: [home, project])
    # A chat without a project works in the home folder, another in the project's.
    monkeypatch.setattr(file_search, "_chat_root", lambda session_id, project_id: {
        "default": tmp_path, "at-home": tmp_path, "p1": root, "in-project": root}.get(project_id or session_id))

    owner = {"speaker_kind": "owner", "authority_tier": "owner"}
    key = {"speaker_kind": "api_key", "authority_tier": "paired", "principal_id": "user/script", "scopes": ["*"]}

    def ask(authority, route, **query):
        return status_of(call_route, app, "GET", route, authority=authority, query=query.items())

    def told(authority, route, **query):
        return json.loads(call_route(app, "GET", route, authority=authority, query=query.items())[1])

    for asked, there, missing in (({}, "salary.txt", "none.txt"), ({"root": str(checkout)}, "salary.txt", "none.txt"),
                                  ({"project_id": "default"}, "checkout/salary.txt", "none.txt"),
                                  ({"session_id": "at-home"}, "checkout/salary.txt", "none.txt"),
                                  ({}, "notes/salary.txt", "notes/none.txt"),
                                  ({"project_id": "p1"}, str(checkout / "salary.txt"), str(checkout / "none.txt"))):
        for path in (there, missing):
            assert ask(key, "/api/file-resolve", path=path, **asked) == 403, (asked, path)
        assert ask(key, "/api/file-search", q="salary", **asked) == (200 if asked.get("project_id") == "p1" else 403), asked
    assert ask(owner, "/api/file-resolve", path="salary.txt") == ask(owner, "/api/file-resolve", path="notes/salary.txt") == 200

    salary = str(checkout / "salary.txt")
    assert told(key, "/api/file-paths", path=salary)["files"] == {salary: None}
    assert told(owner, "/api/file-paths", path=salary)["files"] == {salary: salary}
    # The forwarder looks at the last path only.
    monkeypatch.setattr(store, "list_unified_projects", lambda **_: [{"local": True, "workdir": str(root)}])
    kept = str(root / "a.txt")
    answer = forward(coordinator, paired(store), app, "GET", "/api/file-paths", query=(("path", salary), ("path", kept)))
    assert json.loads(base64.b64decode(answer["body_b64"]))["files"][salary] is None
    for asked in ({"project_id": "p1"}, {"session_id": "in-project"}):
        assert told(key, "/api/file-search", q="a.txt", **asked)["matches"] == [{"path": "a.txt", "is_dir": False}]
        assert told(key, "/api/file-search", q="notes/sal", **asked)["matches"] == []
        assert told(key, "/api/file-search", q="notes", **asked)["matches"] == []
        assert told(key, "/api/file-resolve", path="a.txt", **asked) == {"path": str(root / "a.txt"), "size": len(OLD)}
    assert [item["path"] for item in told(owner, "/api/file-search", q="notes", project_id="p1")["matches"]] == ["notes"]


def test_a_paired_computer_restores_no_file_of_the_home_project(mesh_documents, tmp_path, monkeypatch):
    app, coordinator, store, _ = mesh_documents
    home = types.SimpleNamespace(id="default", path=str(tmp_path), is_default=True, location_state="available", machine_id="")
    monkeypatch.setattr(project_store, "get_project", {"default": home}.get)
    restore = json.dumps({"project_id": "default", "path": "a.txt", "version": "v", "baseline_revision": digest(OLD),
                          "idempotency_key": str(uuid.uuid4())}).encode()
    path = "/api/documents/history/restore"
    assert status_of(forward, coordinator, paired(store, "write_files"), app, "POST", path, body=restore) == 403
    owner = {"speaker_kind": "owner", "authority_tier": "owner"}
    assert status_of(call_route, app, "POST", path, authority=owner, body=restore) == 400   # no such version


def test_a_paired_computer_reads_the_files_of_the_conversation_it_names(mesh_documents, tmp_path, monkeypatch):
    from openprogram.state import attachments

    app, coordinator, store, _ = mesh_documents
    folder = tmp_path / "conversation"
    (folder / "files").mkdir(parents=True)
    kept = _word(folder / "files" / "a.docx", "Kept")
    monkeypatch.setattr(attachments, "_session_repo_candidates", lambda sid: [folder.resolve()] if sid == "s1" else [])
    monkeypatch.setattr(attachments, "_chats_roots", lambda _state: [tmp_path.resolve()])
    for session, expected in (("s1", 200), ("s2", 403)):
        assert status_of(forward, coordinator, paired(store), app, "GET", "/api/documents/office-preview",
                         query=(("path", kept), ("session_id", session))) == expected, session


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


def test_office_install_rejection_blocks_scoped_callers():
    from starlette.requests import Request

    from openprogram.programs.applications.office_editor.host import office_install_rejection

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "path": "/api/documents/office-install",
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 18100),
        "state": {"authority": mesh_authority("files:write")},
    }
    rejection = office_install_rejection(Request(scope))
    assert rejection == {"available": False, "reason": "local_owner_required"}


def test_forwarded_chat_rewind_requires_write_files_unless_conversation_only(mesh_documents):
    app, coordinator, store, _ = mesh_documents
    peer = paired(store)
    body = json.dumps({
        "session_id": "s1",
        "msg_id": "m1",
        "plan_hash": "h1",
        "idempotency_key": "k1",
        "mode": "code_and_conversation",
    }).encode()
    with pytest.raises(PermissionError, match="write_files"):
        forward(coordinator, peer, app, "POST", "/api/chat/rewind",
                headers={"content-type": "application/json"}, body=body)

    # Route-level check also refuses a scoped caller lacking files:write.
    scoped_caller = {
        **mesh_authority("chat:write"),
        "speaker_id": "mesh:node-remote",
        "speaker_display": "remote",
        "interaction": "non-interactive",
    }
    status, raw = call_route(
        app,
        "POST",
        "/api/chat/rewind",
        authority=scoped_caller,
        headers={"content-type": "application/json"},
        body=body,
    )
    assert status == 403 and b"files:write" in raw, raw

    # Conversation-only mode passes the forwarder permission check (no file writes).
    conv_body = json.dumps({
        "session_id": "s1",
        "msg_id": "m1",
        "plan_hash": "h1",
        "idempotency_key": "k1",
        "mode": "conversation",
    }).encode()
    result = forward(coordinator, peer, app, "POST", "/api/chat/rewind",
                     headers={"content-type": "application/json"}, body=conv_body)
    assert result["status"] != 403, base64.b64decode(result["body_b64"])


@pytest.mark.parametrize(
    "path",
    [
        "/api/execution/exec-1/signal",
        "/api/sessions/s1/goal",
        "/api/sessions/s1/always-on/wake",
    ],
)
def test_forwarded_owner_actions_require_remote_exec(mesh_documents, path):
    app, coordinator, store, _ = mesh_documents
    with pytest.raises(PermissionError, match=OWNER_AUTHORITY_PERMISSION):
        forward(coordinator, paired(store), app, "POST", path,
                headers={"content-type": "application/json"}, body=b"{}")


def test_forwarded_http_binds_restricted_peer_authority_and_releases(mesh_documents):
    from fastapi import FastAPI

    from openprogram.runtime.permissions import authority as perm_authority

    _, coordinator, store, _ = mesh_documents
    seen: list[dict | None] = []
    probe = FastAPI()

    @probe.post("/api/chat/edit")
    async def _probe_edit():
        seen.append(perm_authority.restricted_mesh_peer_authority())
        return {"ok": True}

    res_default = forward(coordinator, paired(store), probe, "POST", "/api/chat/edit", body=b"{}")
    assert res_default["status"] == 200
    assert perm_authority.restricted_mesh_peer_authority() is None

    res_owner = forward(
        coordinator,
        paired(store, OWNER_AUTHORITY_PERMISSION),
        probe,
        "POST",
        "/api/chat/edit",
        body=b"{}",
    )
    assert res_owner["status"] == 200
    assert perm_authority.restricted_mesh_peer_authority() is None

    assert seen[0] is not None and seen[0]["authority_tier"] == "paired"
    assert seen[1] is None
