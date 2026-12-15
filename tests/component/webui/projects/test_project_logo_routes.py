"""Component tests for project logo HTTP routes and WS metadata."""
from __future__ import annotations

import base64

import pytest
from fastapi import FastAPI
from tests.support.owner_client import owner_client

from openprogram.interfaces.server.remote_machines import links as remote_links
from openprogram.interfaces.server.routes import projects as project_routes
from openprogram.interfaces.server.websocket_actions import project as project_ws
from openprogram.state.store.project import project_store as store


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "projects_dir", lambda: tmp_path / "projects")
    monkeypatch.setattr(store, "_registry_path", lambda: tmp_path / "projects" / "projects.json")
    monkeypatch.setattr(store, "_snapshot", None, raising=False)
    (tmp_path / "projects").mkdir(parents=True, exist_ok=True)
    proj_dir = tmp_path / "demo"
    proj_dir.mkdir()
    store._write_registry({
        "default": {"id": "default", "name": "Home", "path": str(tmp_path), "is_default": True},
        "demo": {"id": "demo", "name": "Demo", "path": str(proj_dir)},
    })

    app = FastAPI()
    project_routes.register(app)
    return owner_client(app)


def test_logo_capabilities_and_empty_logo_404(app_client, monkeypatch):
    import openprogram.models.gateway.image_models as image_models

    monkeypatch.setattr(image_models, "drawer", lambda: "")
    monkeypatch.setattr(image_models, "image_models", lambda: [])

    resp = app_client.get("/api/projects/logo-capabilities")
    assert resp.status_code == 200
    assert resp.json()["available"] is False
    assert resp.json()["models"] == []

    missing = app_client.get("/api/projects/demo/logo")
    assert missing.status_code == 404


def test_generate_serve_batch_and_delete_project_logo(app_client, monkeypatch):
    import openprogram.models.gateway.image_models as image_models
    import openprogram.models.gateway.media as media
    import openprogram.models.providers.streaming.background_llm as bg

    monkeypatch.setattr(image_models, "drawer", lambda: "openai/gpt-image-1")
    monkeypatch.setattr(
        image_models,
        "image_models",
        lambda: [{"id": "openai/gpt-image-1", "name": "GPT Image 1 · OpenAI", "images": True}],
    )
    monkeypatch.setattr(bg, "build_background_llm", lambda **_kw: None)

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"flat-logo"
    b64 = base64.b64encode(png_bytes).decode("ascii")

    async def fake_draw(body, *, harness):
        return {"model": body["model"], "data": [{"b64_json": b64}]}

    monkeypatch.setattr(media, "draw", fake_draw)

    broadcasts: list[str] = []
    import openprogram.interfaces.server.server as srv
    monkeypatch.setattr(srv, "_broadcast", broadcasts.append)

    caps = app_client.get("/api/projects/logo-capabilities")
    assert caps.status_code == 200
    assert caps.json()["available"] is True
    assert caps.json()["default_model"] == "openai/gpt-image-1"

    gen = app_client.post("/api/projects/demo/logo/generate", json={"hint": "lightning bolt"})
    assert gen.status_code == 200
    body = gen.json()
    assert body["ok"] is True
    assert body["project"]["logo_url"] == body["logo_url"]
    assert len(broadcasts) == 1

    # Serving returns the image with its security headers. A protected response
    # is no-store whatever the route asks for: the owner middleware sets it.
    img = app_client.get(body["logo_url"])
    assert img.status_code == 200
    assert img.content == png_bytes
    assert img.headers["content-type"] == "image/png"
    assert img.headers["x-content-type-options"] == "nosniff"
    assert img.headers["content-security-policy"] == "sandbox"
    assert img.headers["cache-control"] == "no-store"

    # WS project dict carries logo_url; remote_projects strips it.
    ws_dict = project_ws._project_dict(store.get_project("demo"))
    assert ws_dict["logo_url"] == body["logo_url"]
    with remote_links._lock:
        old_projects = dict(remote_links._projects)
        remote_links._projects["m1"] = [ws_dict]
    try:
        remote_list = remote_links.remote_projects(set())
        assert remote_list[0]["logo_url"] == ""
        assert remote_list[0]["logo_version"] == ""
    finally:
        with remote_links._lock:
            remote_links._projects.clear()
            remote_links._projects.update(old_projects)

    # Delete removes logo and broadcasts change.
    deleted = app_client.delete("/api/projects/demo/logo")
    assert deleted.status_code == 200
    assert deleted.json()["project"]["logo_url"] == ""
    assert app_client.get("/api/projects/demo/logo").status_code == 404

    # Batch generate fills missing logo.
    batch = app_client.post("/api/projects/logos/generate-all", json={"overwrite": False})
    assert batch.status_code == 200
    assert batch.json()["generated"] == ["demo"]
