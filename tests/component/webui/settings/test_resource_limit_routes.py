from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.support.owner_client import owner_client


def test_session_resource_limit_route_returns_effective_dto_and_requires_owner(tmp_path, monkeypatch):
    from openprogram.runtime.context.session_database import SessionDB
    db = SessionDB(tmp_path / "sessions")
    db.create_session("s1", "main")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.runtime.permissions.authority.owner_principal_id", lambda: "owner/id")
    app = FastAPI()
    from openprogram.interfaces.server.routes.settings.config import register
    register(app)
    claimed_owner = {"speaker_kind":"owner", "speaker_id":"owner/local", "speaker_display":"Owner", "authority_tier":"owner", "interaction":"interactive", "principal_id":"owner/id"}
    # A caller without the owner's credential is refused, whatever its body claims.
    assert TestClient(app).put("/api/sessions/s1/resource-limits", json={"limits": {"max_total_tokens": 9}, "base_revision": "x", "authority": claimed_owner}).status_code == 401
    client = owner_client(app)
    assert client.put("/api/sessions/s1/resource-limits", json={}).status_code == 400
    assert client.put("/api/sessions/missing/resource-limits", json={"limits": {}, "base_revision": "x"}).status_code == 404
    denied = client.put("/api/sessions/s1/resource-limits", json={"limits": {"max_total_tokens": 9}, "base_revision": "x", "authority": {}})
    assert denied.status_code == 403
    assert client.put("/api/sessions/s1/resource-limits", json={"limits": {"max_total_tokens": 9}, "base_revision": "x", "authority": claimed_owner}).status_code == 403
    assert client.get("/api/sessions/missing/resource-limits").status_code == 404
