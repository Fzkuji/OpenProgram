"""The probes that say whether the server runs and whether it takes work."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.state.backend_adapter import get_state_backend_adapter, reset_state_backend_adapter


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave17a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_state_backend_adapter()
    yield
    reset_state_backend_adapter()


def test_wave17a_k8s_live_and_deep_ready_probes(monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()
    _routes_system.register(app)
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    live_r = client.get("/healthz/live")
    assert live_r.status_code == 200 and live_r.json()["status"] == "alive"
    assert live_r.headers.get("cache-control") == "no-store"

    for ep in ("/healthz/ready", "/readyz"):
        ready_r = client.get(ep)
        assert ready_r.status_code == 200 and ready_r.json()["status"] == "ready"
        assert ready_r.json()["checks"]["state_backend"] is True

    # State backend outage -> 503 on readiness without leaking the error, while /healthz/live stays 200
    adapter = get_state_backend_adapter()
    monkeypatch.setattr(adapter, "get", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("secret://user:pwd@store")))
    fail_kv = client.get("/readyz")
    assert fail_kv.status_code == 503 and fail_kv.json()["checks"]["state_backend"] is False
    assert "secret://" not in fail_kv.text
    assert client.get("/healthz/live").status_code == 200

    # Drain state -> 503 status == draining
    monkeypatch.undo()
    drain = _routes_system.get_drain_state()
    drain.begin_drain()
    try:
        dr_r = client.get("/healthz/ready")
        assert dr_r.status_code == 503 and dr_r.json()["status"] == "draining"
    finally:
        drain.reset()


def test_only_a_signed_in_caller_sees_the_details_of_a_probe():
    app = FastAPI()
    _routes_system.register(app)
    auth_state = _auth_state()
    client = TestClient(OwnerAuthMiddleware(app, auth_state=auth_state), base_url="http://127.0.0.1:18100")

    assert client.get("/healthz/live").json() == {"status": "alive"}
    anyone = client.get("/healthz/ready").json()
    assert "inflight" not in anyone and "worker_fleet" not in anyone["checks"]
    owner = client.get("/healthz/ready", headers={"Authorization": f"Bearer {auth_state.token}"}).json()
    assert "inflight" in owner and "worker_fleet" in owner["checks"]
