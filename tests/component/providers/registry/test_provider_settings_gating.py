"""Provider-settings invariants: last-used-model gating, stale-model
clearing, toggle broadcasts, custom-provider add_mode.

These nail the cross-module rules from commits 66cb7f73 / cb78dde1 /
f09ed1c2 — disabling the current default must forget it everywhere, the
settings routes must gate the advertised default on the enabled set, and
every toggle path must broadcast so other tabs refetch. They regress the
moment someone refactors the routes without re-wiring the event bus or the
default-clearing helper.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.support.owner_client import owner_client


# ---- 3. GET /api/agent_settings gates on the enabled set ----------------

@pytest.fixture
def settings_client(monkeypatch):
    """Minimal app with just the runtime routes; server side effects
    stubbed so we exercise only the enabled-set gating."""
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.routes.execution import runtime as _runtime

    monkeypatch.setattr(_s, "_init_providers", lambda: None)
    monkeypatch.setattr(_s, "_get_thinking_config_for_model",
                        lambda p, m: None)
    _rm = _s.runtime_management
    monkeypatch.setattr(_rm, "_chat_provider", "openai")
    monkeypatch.setattr(_rm, "_chat_model", "gpt-5.5")
    # A new chat shows the last used model.
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.last_used.read_last_used_model",
        lambda: ("openai", "gpt-5.5"),
    )
    monkeypatch.setattr(_rm, "_exec_provider", "openai")
    monkeypatch.setattr(_rm, "_exec_model", "gpt-5.5")

    app = FastAPI()
    _runtime.register(app)
    return TestClient(app), _rm


def test_agent_settings_none_when_default_disabled(settings_client, monkeypatch):
    c, _rm = settings_client
    # Current default fell out of the enabled set → gate it to None.
    monkeypatch.setattr(_rm, "_default_is_enabled", lambda p, m: False)
    body = c.get("/api/agent_settings").json()
    assert body["chat"]["provider"] is None
    assert body["chat"]["model"] is None
    assert body["exec"]["provider"] is None
    assert body["exec"]["model"] is None


def test_agent_settings_kept_when_default_enabled(settings_client, monkeypatch):
    c, _rm = settings_client
    monkeypatch.setattr(_rm, "_default_is_enabled", lambda p, m: True)
    body = c.get("/api/agent_settings").json()
    assert body["chat"]["provider"] == "openai"
    assert body["chat"]["model"] == "gpt-5.5"


def test_agent_settings_in_worker_does_not_start_a_provider_probe(settings_client, monkeypatch):
    from openprogram.host.worker import lock
    from openprogram.interfaces.server import server

    client, rm = settings_client
    monkeypatch.setattr(lock, "this_process_is_the_worker", lambda: True)
    monkeypatch.setattr(server, "_init_providers", lambda: pytest.fail("the Worker already warms providers"))
    monkeypatch.setattr(rm, "_default_is_enabled", lambda *_: True)
    monkeypatch.setattr(rm, "_exec_provider", None)
    monkeypatch.setattr(rm, "_exec_model", None)
    body = client.get("/api/agent_settings").json()
    assert body["chat"]["model"] == "gpt-5.5"
    assert body["exec"]["provider"] is None
    # The session-loaded frame builds the same payload directly.
    from openprogram.interfaces.server.routes.execution.runtime import build_agent_settings_payload
    assert build_agent_settings_payload(server)["chat"] == body["chat"]


def test_worker_announces_the_first_execution_model_once(settings_client, monkeypatch):
    import json
    from types import SimpleNamespace
    from openprogram.host.worker import lock

    client, rm = settings_client
    sent = []
    monkeypatch.setattr(lock, "this_process_is_the_worker", lambda: True)
    monkeypatch.setattr(rm, "_providers_initialized", False)
    monkeypatch.setattr(rm, "_available_providers", {})
    for name in ("_chat_runtime", "_default_runtime", "_default_provider", "_exec_provider", "_exec_model"):
        monkeypatch.setattr(rm, name, None)
    monkeypatch.setattr(rm, "_default_is_enabled", lambda *_: True)
    monkeypatch.setattr(rm, "_probe_order", lambda: ["openai"])
    monkeypatch.setattr(rm, "_probe_one_provider", lambda p: (p, SimpleNamespace(model="gpt-5.5"), ["gpt-5.5"]))
    monkeypatch.setattr(rm, "_probe_rest_async", lambda **_: None)
    monkeypatch.setattr(rm, "_log", lambda *_: None)
    monkeypatch.setattr(rm, "_broadcast", lambda payload: sent.append(json.loads(payload)))
    rm._init_providers()
    rm._init_providers()
    assert sent == [{"type": "agent_settings_changed", "data": {}}]
    assert client.get("/api/agent_settings").json()["exec"]["model"] == "gpt-5.5"


def test_standalone_agent_settings_initializes_providers_off_event_loop(
    settings_client, monkeypatch,
):
    import asyncio
    from openprogram.host.worker import lock

    # A standalone web server has no Worker to perform the delayed probe.
    monkeypatch.setattr(lock, "this_process_is_the_worker", lambda: False)
    c, _rm = settings_client
    seen = {}

    def initialize():
        # The route builds its answer in a worker thread too, so a thread id
        # no longer tells the event loop apart: ask whether one runs here.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            seen["initialize"] = "worker thread"
        else:
            seen["initialize"] = "event loop"

    from openprogram.interfaces.server import server as _s

    monkeypatch.setattr(_s, "_init_providers", initialize)
    monkeypatch.setattr(_s, "_get_thinking_config_for_model", lambda _provider, _model: None)
    monkeypatch.setattr(_rm, "_default_is_enabled", lambda _p, _m: True)

    assert c.get("/api/agent_settings").status_code == 200
    assert seen["initialize"] == "worker thread"


# ---- 4. _clear_stale_defaults (providers.py) ----------------------------
# The helper is a closure inside providers.register, so we drive it through
# the toggle route that calls it rather than reaching into route globals.

@pytest.fixture
def providers_client(monkeypatch):
    """App with the providers routes; model-listing + event bus + agent
    manager all stubbed so toggles run without real state."""
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.routes.identity import providers as _providers
    from openprogram.models import listing as _mc

    # toggle_model / toggle_provider / delete_custom_provider return ok.
    monkeypatch.setattr(_mc, "toggle_model", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(_mc, "toggle_provider", lambda *a, **k: {"ok": True})
    from openprogram.models.providers.settings import storage as provider_storage
    monkeypatch.setattr(provider_storage, "delete_custom_provider",
                        lambda *a, **k: {"ok": True})

    frames = []
    monkeypatch.setattr(
        "openprogram.runtime.events.emit_ws_frame",
        lambda frame: frames.append(frame),
    )

    updates = []
    from openprogram.runtime.agent_registry import manager as _agents
    monkeypatch.setattr(_agents, "update",
                        lambda aid, patch: updates.append((aid, patch)))

    app = FastAPI()

    _providers.register(app)
    with owner_client(app) as client:
        yield client, _s.runtime_management, frames, updates


def test_unauthenticated_provider_toggle_is_refused_before_change(monkeypatch):
    from openprogram.interfaces.server.routes.identity import providers
    from openprogram.models import listing

    monkeypatch.setattr(listing, "toggle_provider", lambda *a, **kw: pytest.fail("unauthorized provider change"))
    app = FastAPI()
    providers.register(app)
    with TestClient(app) as client:
        response = client.post("/api/providers/openai/toggle", json={"enabled": False})
    assert response.status_code == 401 and response.json() == {"error": "unauthorized"}


def test_clear_stale_defaults_clears_disabled_default(providers_client, monkeypatch):
    c, _rm, frames, updates = providers_client
    monkeypatch.setattr(_rm, "_chat_provider", "openai")
    monkeypatch.setattr(_rm, "_chat_model", "gpt-5.5")
    # A new chat shows the last used model.
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.last_used.read_last_used_model",
        lambda: ("openai", "gpt-5.5"),
    )
    monkeypatch.setattr(_rm, "_exec_provider", "openai")
    monkeypatch.setattr(_rm, "_exec_model", "gpt-5.5")
    # Disabling made the current default fall out of the enabled set.
    monkeypatch.setattr(_rm, "_default_is_enabled", lambda p, m: False)

    r = c.post("/api/providers/openai/models/gpt-5.5/toggle",
               json={"enabled": False})
    assert r.status_code == 200
    # Globals nulled.
    assert _rm._chat_provider is None and _rm._chat_model is None
    assert _rm._exec_provider is None and _rm._exec_model is None
    # Default agent's agent.json model blanked.
    from openprogram.runtime.agent_registry import manager as _agents
    assert (_agents.DEFAULT_AGENT_ID,
            {"model": {"provider": "", "id": ""}}) in updates


def test_clear_stale_defaults_leaves_unrelated_default(providers_client, monkeypatch):
    c, _rm, frames, updates = providers_client
    monkeypatch.setattr(_rm, "_chat_provider", "openai")
    monkeypatch.setattr(_rm, "_chat_model", "gpt-5.5")
    # A new chat shows the last used model.
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.last_used.read_last_used_model",
        lambda: ("openai", "gpt-5.5"),
    )
    monkeypatch.setattr(_rm, "_exec_provider", "openai")
    monkeypatch.setattr(_rm, "_exec_model", "gpt-5.5")
    # The current default is still enabled — toggling an unrelated model
    # must not touch it.
    monkeypatch.setattr(_rm, "_default_is_enabled", lambda p, m: True)

    reply = c.post("/api/providers/anthropic/models/claude/toggle", json={"enabled": False})
    assert reply.status_code == 200
    assert _rm._chat_provider == "openai" and _rm._chat_model == "gpt-5.5"
    assert _rm._exec_provider == "openai"
    assert updates == []  # agent.json untouched


# ---- 5. toggle routes broadcast agent_settings_changed ------------------

@pytest.mark.parametrize("method,path", [
    ("post", "/api/providers/openai/toggle"),
    ("post", "/api/providers/openai/models/gpt-5.5/toggle"),
    ("delete", "/api/providers/custom/mine"),
])
def test_toggle_routes_broadcast_settings_changed(providers_client, monkeypatch,
                                                  method, path):
    c, _rm, frames, updates = providers_client
    # Default stays enabled so _clear_stale_defaults is a no-op and the
    # only frame is the broadcast we're asserting on.
    monkeypatch.setattr(_rm, "_default_is_enabled", lambda p, m: True)

    if method == "post":
        response = c.post(path, json={"enabled": True})
    else:
        response = c.delete(path)

    assert response.status_code == 200
    assert any(f.get("type") == "agent_settings_changed" for f in frames), frames


def test_rejects_a_non_boolean_toggle_before_changing_the_default(providers_client, monkeypatch):
    from openprogram.models import listing

    client, _, frames, updates = providers_client
    monkeypatch.setattr(listing, "toggle_provider", lambda *a, **kw: pytest.fail("invalid provider toggle"))
    reply = client.post("/api/providers/openai/toggle", json={"enabled": "false"})
    assert reply.status_code == 400 and not frames and not updates


def test_delete_custom_provider_no_broadcast_on_failure(providers_client, monkeypatch):
    c, _rm, frames, updates = providers_client
    from openprogram.models.providers.settings import storage as provider_storage
    monkeypatch.setattr(provider_storage, "delete_custom_provider",
                        lambda *a, **k: {"ok": False, "error": "not custom"})
    monkeypatch.setattr(_rm, "_default_is_enabled", lambda p, m: True)
    r = c.delete("/api/providers/custom/builtin")
    assert r.status_code == 400
    # Refusal → no settings-changed frame.
    assert not any(f.get("type") == "agent_settings_changed" for f in frames)


# ---- 6. a custom provider takes a pasted key ---------------------------

def test_a_custom_provider_offers_the_key_paste_box(monkeypatch):
    """A provider with no entry of its own (a custom one) is connected with
    an API key, so the web's add form shows the key-paste box."""
    from openprogram.models.auth.login.login_method_registry import default_method, login_method_payload

    monkeypatch.setattr(
        "openprogram.models.providers.settings.storage._is_custom_provider",
        lambda p: True,
    )
    assert default_method("mine") == "api_key"
    assert [m["id"] for m in login_method_payload("mine")] == ["api_key"]
