from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_enabled_model_listing_runs_outside_the_event_loop():
    import inspect

    from openprogram.interfaces.server.routes.identity.providers import register

    app = FastAPI()
    register(app)
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", "") == "/api/models/enabled"
    )

    assert not inspect.iscoroutinefunction(endpoint)


def test_memory_settings_scope_skips_dynamic_provider_and_tool_rows(monkeypatch):
    from openprogram.interfaces.server.routes.settings.config import register

    monkeypatch.setattr("openprogram.state.config.read_config", lambda: {})
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.registry.check_providers",
        lambda: (_ for _ in ()).throw(
            AssertionError("memory settings must not inspect providers")
        ),
    )
    monkeypatch.setattr(
        "openprogram.programs.list_registered_agent_tools",
        lambda: (_ for _ in ()).throw(
            AssertionError("memory settings must not enumerate tools")
        ),
    )
    app = FastAPI()
    register(app)

    response = TestClient(app).get("/api/settings?scope=memory")

    assert response.status_code == 200
    assert response.json()["settings"]
    assert all(
        row["key"].startswith("memory.")
        for row in response.json()["settings"]
    )


def test_editor_settings_scope_returns_only_the_editor_rows(monkeypatch):
    from openprogram.interfaces.server.routes.settings.config import register

    monkeypatch.setattr("openprogram.state.config.read_config", lambda: {"editor": {"vim_mode": True}})
    app = FastAPI()
    register(app)

    response = TestClient(app).get("/api/settings?scope=editor")

    assert response.status_code == 200
    assert [(row["key"], row["value"]) for row in response.json()["settings"]] == [
        ("editor.vim_mode", True),
    ]


def test_settings_route_rejects_unavailable_embedding_method(monkeypatch):
    import asyncio

    from openprogram.interfaces.server.routes.settings.config import register

    saved = []
    inside_worker = False

    async def fake_to_thread(func, *args, **kwargs):
        nonlocal inside_worker
        inside_worker = True
        try:
            return func(*args, **kwargs)
        finally:
            inside_worker = False

    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)
    monkeypatch.setattr(
        "openprogram.state.memory.retrieval.embedding.default_model_is_available",
        lambda: saved.append(("validate", inside_worker)) or False,
    )
    monkeypatch.setattr(
        "openprogram.state.config.update_config", lambda mutator: saved.append(mutator),
    )
    app = FastAPI()
    register(app)

    response = TestClient(app).post(
        "/api/settings",
        json={"key": "memory.retrieval.method", "value": "hybrid"},
    )

    assert response.status_code == 400
    assert "not available" in response.json()["error"]
    assert saved == [("validate", True)]


def test_settings_route_reports_intel_macos_embedding_limitation(monkeypatch):
    import platform
    import sys

    from openprogram.interfaces.server.routes.settings.config import register

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(
        "openprogram.state.config.update_config",
        lambda _mutator: (_ for _ in ()).throw(
            AssertionError("an unavailable embedding method must not persist")
        ),
    )
    app = FastAPI()
    register(app)

    response = TestClient(app).post(
        "/api/settings",
        json={"key": "memory.retrieval.method", "value": "hybrid"},
    )

    assert response.status_code == 400
    assert "Intel macOS" in response.json()["error"]
    assert "use BM25" in response.json()["error"]


def test_settings_route_accepts_agent_recall_without_embedding(monkeypatch):
    from openprogram.interfaces.server.routes.settings.config import register

    saved = []
    monkeypatch.setattr(
        "openprogram.state.memory.retrieval.embedding.default_model_is_available",
        lambda: (_ for _ in ()).throw(
            AssertionError("Agent recall must not probe embedding")
        ),
    )
    monkeypatch.setattr(
        "openprogram.state.config.update_config", lambda mutator: saved.append(mutator),
    )
    app = FastAPI()
    register(app)

    response = TestClient(app).post(
        "/api/settings",
        json={"key": "memory.retrieval.method", "value": "agent"},
    )

    assert response.status_code == 200
    assert response.json()["value"] == "agent"
    assert len(saved) == 1
