"""The routine routes: what the Skills page reads, changes, schedules, shares and imports."""
from __future__ import annotations

import pytest


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import openprogram.state.paths as paths
    from openprogram.interfaces.server.routes.catalog import routines as route, skills as skills_route
    from openprogram.runtime.permissions import authority

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    monkeypatch.setenv("OPENPROGRAM_SCHEDULER_PATH", str(tmp_path / "scheduler" / "tasks.json"))
    monkeypatch.chdir(tmp_path)
    app = FastAPI()
    skills_route.register(app)
    route.register(app)
    return TestClient(app)


def _save(**parts):
    from openprogram.extensions.skills import routines

    return routines.save(routines.Routine(**{
        "title": "Client invoice", "description": "Bills a client.", "inputs": [{"name": "client"}],
        "steps": ["Bill {client}."], **parts}))


def test_a_routine_is_read_changed_run_scheduled_and_removed(client):
    assert client.get("/api/routines").json() == {"routines": []}
    _save()
    shown = client.get("/api/routines/client-invoice").json()
    assert shown["steps"] == ["Bill {client}."] and shown["schedule"] is None and shown["secrets"] == []

    changed = client.put("/api/routines/client-invoice", json={
        "sha256": shown["sha256"], "routine": {"title": "Invoice", "checks": ["It is sent."]}}).json()
    assert (changed["slug"], changed["title"], changed["steps"], changed["checks"]) == (
        "client-invoice", "Invoice", ["Bill {client}."], ["It is sent."])
    late = client.put("/api/routines/client-invoice", json={"sha256": shown["sha256"], "routine": {"steps": ["x"]}})
    assert late.status_code == 409 and late.json()["code"] == "changed"

    assert changed["previous"] is True and shown["previous"] is False
    assert client.post("/api/routines/client-invoice/restore").json()["checks"] == []
    assert client.post("/api/routines/client-invoice/restore").json()["checks"] == ["It is sent."]

    refused = client.post("/api/routines/client-invoice/run", json={"inputs": {}})
    assert refused.status_code == 400 and refused.json()["code"] == "missing_input"
    assert refused.json()["error_zh"] == "Invoice 需要填写 client。"
    assert "- client: Ada" in client.post(
        "/api/routines/client-invoice/run", json={"inputs": {"client": "Ada"}}).json()["message"]

    planned = client.put("/api/routines/client-invoice/schedule",
                         json={"cron": "0 9 * * 1", "inputs": {"client": "Ada"}}).json()
    assert planned["schedule"]["inputs"] == {"client": "Ada"}
    assert client.get("/api/routines").json()["routines"][0]["schedule"]["cron"] == "0 9 * * 1"
    assert client.delete("/api/routines/client-invoice/schedule").json()["schedule"] is None

    file = client.get("/api/routines/client-invoice/file")
    assert "client-invoice.routine.md" in file.headers["content-disposition"]
    assert client.delete("/api/routines/client-invoice").json() == {"ok": True}
    assert client.get("/api/routines/client-invoice").status_code == 404
    assert client.get("/api/routines/client-invoice/file").status_code == 404

    preview = client.post("/api/routines/import", json={"text": file.text, "file": "x.routine.md"}).json()
    assert preview["title"] == "Invoice" and preview["saved_already"] is False and preview["hidden"] == 0
    odd = client.post("/api/routines/import", json={"text": file.text.replace("Bill ", "Bill\u200b "), "file": "x.md"}).json()
    assert odd["hidden"] == 1 and odd["text"] == preview["text"]
    assert client.get("/api/routines").json() == {"routines": []}
    saved = client.post("/api/routines/import", json={"text": file.text, "save": True}).json()
    assert saved["slug"] == "invoice"
    again = client.post("/api/routines/import", json={"text": file.text, "save": True})
    assert again.status_code == 409 and again.json()["code"] == "exists"


def test_a_file_the_form_cannot_show_whole_is_changed_as_text(client):
    from openprogram.extensions.skills import routines

    path = _save().path
    path.write_text(path.read_text(encoding="utf-8").replace("## Steps\n", "## Steps\n\nfirst read this\n"),
                    encoding="utf-8")
    refused = client.put("/api/routines/client-invoice", json={"routine": {"steps": ["x"]}})
    assert refused.json()["code"] == "unread"
    text = path.read_text(encoding="utf-8").replace("Bill {client}.", "Bill {client} twice.")
    assert client.put("/api/routines/client-invoice", json={"text": text}).json()["unread"] == ["first read this"]
    assert routines.found("client-invoice").routine.steps == ["Bill {client} twice."]


def test_deleting_the_skill_ends_the_schedule(client):
    from openprogram.extensions.skills import routines
    from openprogram.runtime.scheduler import service

    routines.schedule(_save(), "0 9 * * 1", {"client": "Ada"})
    assert client.delete("/api/skills/routines/client-invoice").status_code == 200
    assert service.list_tasks() == [] and routines.saved_routines() == []


def test_a_scoped_identity_is_refused(client, monkeypatch):
    from openprogram.interfaces.server.routes.catalog import project_scope

    _save()
    monkeypatch.setattr(project_scope, "_limited", lambda _request: True)
    for method, path in (("GET", ""), ("GET", "/client-invoice"), ("GET", "/client-invoice/file"),
                         ("PUT", "/client-invoice"), ("DELETE", "/client-invoice"), ("POST", "/client-invoice/run"),
                         ("POST", "/client-invoice/restore"), ("PUT", "/client-invoice/schedule"), ("DELETE", "/client-invoice/schedule"),
                         ("POST", "/import")):
        assert client.request(method, f"/api/routines{path}").status_code == 403
