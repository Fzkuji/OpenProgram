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


def test_the_choice_is_passed_on_and_new_servers_are_started(monkeypatch):
    asked, started = [], []

    async def start(names):
        started.extend(names)

    def bring(items, with_secrets):
        asked.append((items, with_secrets))
        return {"results": [{"id": "a", "kind": "mcp", "status": "added", "target": "github"}], "servers": ["github"]}

    monkeypatch.setattr(routes, "_scan", lambda: {"items": [], "unreadable": []})
    monkeypatch.setattr(routes, "_bring", bring)
    monkeypatch.setattr(routes, "_start_servers", start)
    with _client(monkeypatch) as client:
        assert client.get("/api/app-import").json() == {"items": [], "unreadable": []}
        answer = client.post("/api/app-import", json={"items": ["a", "b"], "with_secrets": ["b"]})
        assert answer.json()["servers"] == ["github"]
        client.get("/api/app-import")  # The start runs on the loop, beside the answer.
    assert asked == [(["a", "b"], ["b"])] and started == ["github"]


def test_a_request_without_items_is_refused(monkeypatch):
    client = _client(monkeypatch)
    for body in ({}, {"items": []}, {"items": "a"}, {"items": ["a"], "with_secrets": "a"}, []):
        assert client.post("/api/app-import", json=body).status_code == 400
