"""/api/app-import: the owner's alone, and the servers it adds are started."""
from __future__ import annotations

from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.interfaces.server.routes.settings import app_import as routes


def _client(monkeypatch, *, owner: bool = True) -> TestClient:
    from fastapi.responses import JSONResponse

    refused = None if owner else JSONResponse({"error": "forbidden"}, status_code=403)
    monkeypatch.setattr(routes, "require_owner_route", lambda request, scope: ({}, refused))
    app = FastAPI()
    routes.register(app)
    return TestClient(app)


def test_only_the_owner_reads_and_imports(monkeypatch):
    monkeypatch.setattr(routes, "_scan", lambda: (_ for _ in ()).throw(AssertionError("read")))
    client = _client(monkeypatch, owner=False)
    assert client.get("/api/app-import").status_code == 403
    assert client.post("/api/app-import", json={"items": ["a"]}).status_code == 403
    assert client.post("/api/app-import/preview", json={"id": "a"}).status_code == 403
    assert client.get("/api/app-import/history").status_code == 403
    assert client.post("/api/app-import/undo", json={}).status_code == 403


def test_the_choice_is_passed_on_and_new_servers_are_started(monkeypatch):
    asked, started = [], []

    async def start(names):
        started.extend(names)

    def bring(items, with_secrets, conversations):
        asked.append((items, with_secrets, conversations))
        return {"results": [{"id": "a", "kind": "mcp", "status": "added", "target": "github"}], "servers": ["github"]}

    monkeypatch.setattr(routes, "_scan", lambda: {"items": [], "unreadable": []})
    monkeypatch.setattr(routes, "_bring", bring)
    monkeypatch.setattr(routes, "_start_servers", start)
    with _client(monkeypatch) as client:
        assert client.get("/api/app-import").json() == {"items": [], "unreadable": []}
        answer = client.post("/api/app-import", json={"items": ["a", "b"], "with_secrets": ["b"]})
        assert answer.json()["servers"] == ["github"]
        client.get("/api/app-import")  # The start runs on the loop, beside the answer.
    assert asked == [(["a", "b"], ["b"], [])] and started == ["github"]


def test_an_item_is_previewed_and_an_import_is_undone(monkeypatch):
    from openprogram.operations import app_import

    started, deleted = [], []

    async def start(names):
        started.extend(names)

    async def delete(ids):
        deleted.extend(ids)
        return len(ids) - 1

    def preview(ident):
        if ident != "a":
            raise LookupError(ident)
        return {"id": ident, "parts": []}

    def undo(run):
        if run == "gone":
            raise LookupError("there is no such import")
        return {"run": run, "results": [], "servers": ["github"], "conversations": ["s1", "s2"], "conversations_kept": 1}

    monkeypatch.setattr(app_import, "preview", preview)
    monkeypatch.setattr(app_import, "history", lambda: [{"id": "r"}])
    monkeypatch.setattr(app_import, "undo", undo)
    monkeypatch.setattr(routes, "_start_servers", start)
    monkeypatch.setattr(routes, "_delete_conversations", delete)
    with _client(monkeypatch) as client:
        assert client.post("/api/app-import/preview", json={"id": "a"}).json() == {"id": "a", "parts": []}
        assert client.post("/api/app-import/preview", json={"id": "b"}).status_code == 404
        assert client.post("/api/app-import/preview", json={}).status_code == 400
        assert client.get("/api/app-import/history").json() == {"runs": [{"id": "r"}]}
        answer = client.post("/api/app-import/undo", json={"run": "r"}).json()
        assert answer["conversations_deleted"] == 1 and answer["conversations_kept"] == 2
        assert client.post("/api/app-import/undo", json={"run": "gone"}).status_code == 404
        client.get("/api/app-import/history")
    assert started == ["github"] and deleted == ["s1", "s2"]


def test_what_the_command_changed_is_loaded_into_the_worker(monkeypatch):
    import asyncio

    from openprogram.interfaces.server import server
    from openprogram.operations import import_loading

    started, deleted, told = [], [], []

    async def start(names):
        started.extend(names)

    async def delete(ids):
        deleted.extend(ids)

    monkeypatch.setattr(routes, "_start_servers", start)
    monkeypatch.setattr(routes, "_delete_conversations", delete)
    monkeypatch.setattr(routes, "_announce", told.extend)
    _client(monkeypatch)

    async def serve():
        monkeypatch.setattr(server, "_loop", asyncio.get_running_loop())
        await asyncio.to_thread(import_loading.load, {
            "results": [{"status": "undone", "kind": "mcp"}, {"status": "kept", "kind": "skill"}],
            "servers": ["github"], "conversations": ["s1"]})
        await asyncio.sleep(0.05)

    asyncio.run(serve())
    assert started == ["github"] and deleted == ["s1"] and told == [{"status": "undone", "kind": "mcp"}]


def test_a_request_without_items_is_refused(monkeypatch):
    client = _client(monkeypatch)
    for body in ({}, {"items": []}, {"items": "a"}, {"items": ["a"], "with_secrets": "a"}, []):
        assert client.post("/api/app-import", json=body).status_code == 400


def test_a_look_that_fails_says_why(monkeypatch):
    def refused():
        raise PermissionError("config.toml")

    monkeypatch.setattr(routes, "_scan", refused)
    monkeypatch.setattr(routes, "_history", refused)
    client = _client(monkeypatch)
    for path in ("/api/app-import", "/api/app-import/history"):
        answer = client.get(path)
        assert (answer.status_code, answer.json()) == (500, {"error": "PermissionError: config.toml"})


def test_project_setting_import_announces_project_and_rule_updates(monkeypatch):
    from types import SimpleNamespace

    from openprogram.interfaces.server.websocket_actions import project as project_ws
    from openprogram.interfaces.server.websocket_actions.session import permission_rules as rules_ws
    from openprogram.operations.app_import import writers

    projects_notified = []
    broadcasts = []
    monkeypatch.setattr(project_ws, "_projects_changed", lambda: projects_notified.append(True))
    monkeypatch.setattr(rules_ws, "_broadcast_permission_rules", lambda pid, is_global=False: broadcasts.append((pid, is_global)))
    monkeypatch.setattr(writers, "project_at", lambda folder: SimpleNamespace(id="proj-1") if folder == "/work/app" else None)

    routes._announce([{"kind": "setting", "status": "added", "folder": "/work/app"}])
    assert projects_notified == [True]
    assert broadcasts == [("", True), ("proj-1", False)]
