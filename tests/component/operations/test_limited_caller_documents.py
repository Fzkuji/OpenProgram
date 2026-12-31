"""What a caller who is not the owner may read and change of the owner's files: the MCP sign-in creates such callers."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import types
import uuid
from urllib.parse import urlencode

import pytest

from openprogram.state.store.project import project_store
from openprogram.state.store.project.identity import capture_directory_identity

OLD, NEW = b"old bytes", b"new bytes"
OWNER = {"speaker_kind": "owner", "authority_tier": "owner"}
CONTENT_QUERY = (("project_id", "p1"), ("path", "a.txt"))


def client(*scopes: str) -> dict:
    """The authority a token of the MCP sign-in gives."""
    return {"speaker_kind": "oauth_client", "speaker_id": "client", "speaker_display": "oauth:client",
            "principal_id": "oauth/client", "authority_tier": "paired", "interaction": "api", "role": "paired",
            "scopes": list(scopes), "workspace_id": "default", "org_id": None, "client_id": "client"}


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def documents(tmp_path, monkeypatch):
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
    return create_app(), root


def put_headers() -> dict[str, str]:
    return {"X-Baseline-Revision": digest(OLD), "Idempotency-Key": str(uuid.uuid4())}


CONTENT_QUERY = (("project_id", "p1"), ("path", "a.txt"))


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


def test_a_limited_caller_previews_an_earlier_version_by_its_bytes(documents):
    app, _ = documents
    status, raw = call_route(app, "POST", "/api/documents/office-preview", authority=client("files:read"),
                             query=(("path", "a.rtf"),), body=rb"{\rtf1 Hello}")
    assert status == 200 and b"Hello" in raw


def test_a_limited_caller_looks_up_a_selected_place(documents):
    app, root = documents
    _word(root / "a.docx", "One")
    query = (("project_id", "p1"), ("path", "a.docx"))

    def look_up(body: bytes):
        status, raw = call_route(app, "POST", "/api/documents/office-place", authority=client("files:read"), query=query, body=body)
        return status, json.loads(raw)

    status, found = look_up(json.dumps({"paragraphs": ["One"], "before": [], "after": []}).encode())
    assert status == 200 and [place["place"] for place in found["places"]] == ["p1"] and found["certain"]
    assert found["revision"] == digest((root / "a.docx").read_bytes())
    for wrong in (b"[]", b"{", b"\xff"):
        assert look_up(wrong)[0] == 400


def test_a_limited_caller_reads_the_history_of_a_document(documents):
    app, _ = documents
    status, raw = call_route(app, "GET", "/api/documents/history", authority=client("files:read"), query=CONTENT_QUERY)
    assert status == 200, raw


def test_a_limited_caller_reads_no_file_outside_the_projects(documents, tmp_path, monkeypatch):
    """The owner's page also reads knowledge folders, files opened from the file manager and the home folder."""
    from openprogram.state import opened_files
    from openprogram.state.knowledge import collections as knowledge

    app, root = documents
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

    limited = client("*")
    reads = [("GET", "/api/documents/stat", b""), ("GET", "/api/documents/office-preview", b""),
             ("POST", "/api/documents/office-place", b"{}")]
    for path, expected in ((salary, 403), (opened, 403), (plan, 200)):
        query = (("path", path),)
        for method, route, body in reads:
            assert status_of(call_route, app, method, route, authority=limited, query=query, body=body) == expected, (route, path)
            assert status_of(call_route, app, method, route, authority=OWNER, query=query, body=body) == 200, (route, path)
        for route in ("/api/file-raw", "/api/file-read"):
            assert status_of(call_route, app, "GET", route, authority=limited, query=query) == expected, (route, path)
    # A project or folder that the route itself does not look at vouches for no file; the canvas is read by any path.
    for path in (salary, opened):
        for route in ("/api/file-raw", "/api/file-read", "/api/file-thumbnail", "/api/canvas"):
            named = (("path", path), ("project_id", "p1"), ("root", str(root)))
            assert status_of(call_route, app, "GET", route, authority=limited, query=named) == 403, (route, path)
    at_home = (("project_id", "default"), ("path", "Documents/salary.docx"))
    for route in ("/api/documents/content", "/api/documents/office-preview", "/files/raw", "/api/file-page"):
        assert status_of(call_route, app, "GET", route, authority=limited, query=at_home) == 403, route


def test_a_limited_caller_learns_of_no_file_outside_the_projects(documents, tmp_path, monkeypatch):
    """The routes that name files answer a limited caller about the projects alone, and alike for a file that is there or not."""
    from openprogram.interfaces.server.routes.files import file_search
    from openprogram.state import directory_references

    app, root = documents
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

    limited = client("*")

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
            assert ask(limited, "/api/file-resolve", path=path, **asked) == 403, (asked, path)
        assert ask(limited, "/api/file-search", q="salary", **asked) == (200 if asked.get("project_id") == "p1" else 403), asked
    assert ask(OWNER, "/api/file-resolve", path="salary.txt") == ask(OWNER, "/api/file-resolve", path="notes/salary.txt") == 200

    salary = str(checkout / "salary.txt")
    assert told(limited, "/api/file-paths", path=salary)["files"] == {salary: None}
    assert told(OWNER, "/api/file-paths", path=salary)["files"] == {salary: salary}
    for asked in ({"project_id": "p1"}, {"session_id": "in-project"}):
        assert told(limited, "/api/file-search", q="a.txt", **asked)["matches"] == [{"path": "a.txt", "is_dir": False}]
        assert told(limited, "/api/file-search", q="notes/sal", **asked)["matches"] == []
        assert told(limited, "/api/file-search", q="notes", **asked)["matches"] == []
        assert told(limited, "/api/file-resolve", path="a.txt", **asked) == {"path": str(root / "a.txt"), "size": len(OLD)}
    assert [item["path"] for item in told(OWNER, "/api/file-search", q="notes", project_id="p1")["matches"]] == ["notes"]


def test_a_limited_caller_restores_no_file_of_the_home_project(documents, tmp_path, monkeypatch):
    app, _ = documents
    home = types.SimpleNamespace(id="default", path=str(tmp_path), is_default=True, location_state="available", machine_id="")
    monkeypatch.setattr(project_store, "get_project", {"default": home}.get)
    restore = json.dumps({"project_id": "default", "path": "a.txt", "version": "v", "baseline_revision": digest(OLD),
                          "idempotency_key": str(uuid.uuid4())}).encode()
    path = "/api/documents/history/restore"
    assert status_of(call_route, app, "POST", path, authority=client("files:write"), body=restore) == 403
    assert status_of(call_route, app, "POST", path, authority=OWNER, body=restore) == 400   # no such version


def test_a_limited_caller_reads_the_files_of_the_conversation_it_names(documents, tmp_path, monkeypatch):
    from openprogram.state import attachments

    app, _ = documents
    folder = tmp_path / "conversation"
    (folder / "files").mkdir(parents=True)
    kept = _word(folder / "files" / "a.docx", "Kept")
    monkeypatch.setattr(attachments, "_session_repo_candidates", lambda sid: [folder.resolve()] if sid == "s1" else [])
    monkeypatch.setattr(attachments, "_chats_roots", lambda _state: [tmp_path.resolve()])
    for session, expected in (("s1", 200), ("s2", 403)):
        assert status_of(call_route, app, "GET", "/api/documents/office-preview", authority=client("files:read"),
                         query=(("path", kept), ("session_id", session))) == expected, session


def test_the_routes_refuse_a_scoped_caller_without_files_write(documents):
    app, root = documents
    authority = client("projects:read", "sessions:read", "files:read", "chat:write")
    status, raw = call_route(app, "PUT", "/api/documents/content", authority=authority,
                             query=CONTENT_QUERY, headers=put_headers(), body=NEW)
    assert status == 403, raw
    assert (root / "a.txt").read_bytes() == OLD
    restore = json.dumps({"project_id": "p1", "path": "a.txt", "version": "v", "baseline_revision": digest(OLD),
                          "idempotency_key": str(uuid.uuid4())}).encode()
    status, raw = call_route(app, "POST", "/api/documents/history/restore", authority=authority, body=restore)
    assert status == 403, raw


def test_the_routes_accept_a_scoped_caller_with_files_write(documents):
    app, root = documents
    status, raw = call_route(app, "PUT", "/api/documents/content", authority=client("files:write"),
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
        "state": {"authority": client("files:write")},
    }
    rejection = office_install_rejection(Request(scope))
    assert rejection == {"available": False, "reason": "local_owner_required"}


def test_a_rewind_that_changes_files_needs_files_write(documents):
    app, _ = documents
    for mode, refused in (("code_and_conversation", True), ("conversation", False)):
        body = json.dumps({"session_id": "s1", "msg_id": "m1", "plan_hash": "h1", "idempotency_key": "k1", "mode": mode}).encode()
        status, raw = call_route(app, "POST", "/api/chat/rewind", authority=client("chat:write"),
                                 headers={"content-type": "application/json"}, body=body)
        assert (status == 403 and b"files:write" in raw) is refused, (mode, status, raw)
