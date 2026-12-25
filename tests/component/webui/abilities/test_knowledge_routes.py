"""The knowledge routes: what the Knowledge page, the message box and the settings of projects and Agents use."""
from __future__ import annotations

import pytest

from openprogram.state.knowledge import collections as store


@pytest.fixture
def updated(monkeypatch):
    """The collections whose update began; none is read here."""
    from openprogram.operations import knowledge_updates

    begun = []
    monkeypatch.setattr(knowledge_updates, "update_soon", lambda ids, every=False: begun.append((*ids, every)))
    return begun


@pytest.fixture
def client(tmp_path, monkeypatch, updated):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.catalog import knowledge
    from openprogram.runtime.permissions import authority

    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    authority._reset_owner_cache_for_tests()
    app = FastAPI()
    knowledge.register(app)
    return TestClient(app)


def test_a_collection_from_its_first_source_to_its_removal(client, tmp_path, updated):
    assert client.get("/api/knowledge").json() == {"collections": [], "removed": [], "unreadable": [], "kept_days": 30}
    (tmp_path / "a.md").write_text("The warehouse", encoding="utf-8")
    missing = client.post("/api/knowledge", json={"name": "K", "targets": [str(tmp_path / "none")]})
    assert missing.status_code == 400 and missing.json()["code"] == "no_such_path"
    assert client.get("/api/knowledge").json()["collections"] == []

    made = client.post("/api/knowledge", json={"name": "K", "description": "d", "targets": [str(tmp_path / "a.md")]}).json()
    assert made["sources"][0]["state"] == "waiting" and made["sources"][0]["kept"] is False
    assert updated == [(made["id"], False)]
    again = client.post("/api/knowledge", json={"name": "k"})
    assert again.status_code == 409 and again.json()["code"] == "name_taken"

    at = f"/api/knowledge/{made['id']}"
    changed = client.patch(at, json={"name": "Rules", "everywhere": False, "agents": ["main"]}).json()
    assert (changed["name"], changed["everywhere"], changed["agents"], changed["description"]) == ("Rules", False, ["main"], "d")
    assert client.put(f"{at}/members", json={"kind": "projects", "member": "p", "used": True}).json()["projects"] == ["p"]

    noted = client.post(f"{at}/notes", json={"text": "The lift is broken"}).json()
    note = f"{at}/notes/{noted['source']}"
    assert client.get(note).json()["text"] == "The lift is broken\n"
    read = client.get(note).json()["version"]
    assert client.put(note, json={"text": "It works", "title": "Lift", "version": read}).json()["sources"][1]["title"] == "Lift"
    # A second window that read the note before is told, and nothing is replaced.
    late = client.put(note, json={"text": "Still broken", "title": "Lift", "version": read})
    assert (late.status_code, late.json()["code"]) == (409, "note_changed")
    assert client.get(note).json()["text"] == "It works\n"
    sent = client.post(f"{at}/files?name=b.txt", content=b"sent").json()["sources"][2]
    assert (sent["title"], sent["kept"]) == ("b.txt", True)
    assert not list(store.root().glob(".upload-*"))
    assert len(client.delete(f"{at}/sources/{sent['id']}").json()["sources"]) == 2

    assert client.post(f"{at}/update").status_code == 200 and updated[-1] == (made["id"], True)
    assert client.delete(f"{at}/update").json() == {"cancelled": False}
    assert client.delete(at).json()["removed"]["name"] == "Rules"
    assert client.get(at).status_code == 404
    assert client.post(f"{at}/restore").json()["name"] == "Rules"
    client.delete(at)
    assert client.delete(at, params={"forever": True}).json() == {"deleted": True}
    assert client.get("/api/knowledge").json()["removed"] == []


def test_documents_their_passages_and_a_search(client, tmp_path):
    from openprogram.programs.tools.knowledge.collections.updating import update

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("The warehouse is in Leipzig", encoding="utf-8")
    (tmp_path / "docs" / "b.pdf").write_bytes(b"%PDF-1.4 nothing")
    made = client.post("/api/knowledge", json={"name": "K", "targets": [str(tmp_path / "docs")]}).json()
    at = f"/api/knowledge/{made['id']}"
    assert client.get(f"{at}/documents").json() == {"total": 0, "documents": []}
    update(made["id"])
    assert client.get(at).json()["status"] == "attention"
    listed = client.get(f"{at}/documents").json()
    assert listed["total"] == 2
    (bad,) = client.get(f"{at}/documents", params={"problems": True}).json()["documents"]
    assert bad["title"] == "b.pdf" and bad["state"] == "damaged"
    assert (bad["reason"].partition(",")[0], bad["reason_zh"]) == ("it is not a PDF file", "不是 PDF 文件，或文件已损坏")
    passages = client.get(f"{at}/documents/{listed['documents'][0]['id']}").json()
    assert passages["passages"][0]["content"] == "The warehouse is in Leipzig"
    assert client.get(f"{at}/documents/999").status_code == 404
    (hit,) = client.get("/api/knowledge/search", params={"q": "leipzig"}).json()["hits"]
    assert (hit["title"], hit["place"], hit["state"]) == ("a.md", {"line": 1, "end_line": 1}, "same")


def test_what_a_conversation_searches(client):
    from openprogram.runtime.context.session_database import default_db

    everybody, chosen = store.create("A"), store.create("B", everywhere=False)
    shown = client.get("/api/knowledge/use").json()
    assert shown["choice"] is None and shown["default"] == [everybody.id] and len(shown["collections"]) == 2
    refused = client.put("/api/knowledge/use", json={"session_id": "none", "choice": []})
    assert refused.status_code == 404
    default_db().create_session("s1", "main")
    assert client.put("/api/knowledge/use", json={"session_id": "s1", "choice": [chosen.id]}).json() == {"choice": [chosen.id]}
    assert client.get("/api/knowledge/use", params={"session_id": "s1"}).json()["choice"] == [chosen.id]
    from openprogram.runtime.conversation.session_settings import knowledge
    assert [one.name for one in knowledge.used("s1")] == ["B"]
    client.put("/api/knowledge/use", json={"session_id": "s1", "choice": []})
    assert knowledge.used("s1") == []
    client.put("/api/knowledge/use", json={"session_id": "s1", "choice": None})
    assert [one.name for one in knowledge.used("s1")] == ["A"]


def test_a_limited_identity_gets_none_of_it(client, monkeypatch):
    from openprogram.interfaces.server.routes.catalog import project_scope

    monkeypatch.setattr(project_scope, "_limited", lambda _request: True)
    made = store.create("K")
    for method, path in (("get", "/api/knowledge"), ("get", f"/api/knowledge/{made.id}"), ("get", "/api/knowledge/use"),
                         ("get", "/api/knowledge/search?q=a"), ("get", f"/api/knowledge/{made.id}/documents"),
                         ("post", "/api/knowledge"), ("post", f"/api/knowledge/{made.id}/files?name=a"),
                         ("delete", f"/api/knowledge/{made.id}"), ("put", "/api/knowledge/use")):
        assert getattr(client, method)(path).status_code == 403, path
