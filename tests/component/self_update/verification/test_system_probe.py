"""Real owner-auth HTTP and WebSocket observations, without another worker."""
import atexit
import contextlib
from dataclasses import replace
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from starlette.middleware.gzip import GZipMiddleware

from openprogram.operations.self_update import SelfUpdateStore, UpdateRequest, UpdatePhase
from tests.component.agent import async_job_support as _async_job_support
from tests.support.state_backend import isolated_state_backend

# Shared pytest fixtures, bound at module level so pytest collects them here.
store_fixture = _async_job_support.store_fixture


class _SharedListener:
    """One Uvicorn TCP listener reused across tests; each test mounts its own isolated ASGI app."""

    def __init__(self) -> None:
        self.port: int = 0
        self._app = None
        self._server = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> int:
        with self._lock:
            if self._server is not None and self._thread is not None and self._thread.is_alive():
                return self.port
            import asyncio
            import uvicorn
            from tests.component.webui.owner_auth import test_web_owner_auth_listener as listener

            self.port = listener._free_port()

            async def dispatch(scope, receive, send):
                app = self._app
                if app is None:
                    raise RuntimeError("No active ASGI app bound to shared test listener")
                return await app(scope, receive, send)

            config = uvicorn.Config(
                dispatch,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                access_log=False,
                proxy_headers=False,
                lifespan="off",
            )
            server = uvicorn.Server(config)
            thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
            thread.start()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not server.started:
                time.sleep(0.01)
            assert server.started, "uvicorn did not bind in time"
            self._server, self._thread = server, thread
            return self.port

    @contextlib.contextmanager
    def mount(self, app):
        self._app = app
        try:
            yield self.port
        finally:
            self._app = None

    def close(self) -> None:
        with self._lock:
            server, thread = self._server, self._thread
            self._server = self._thread = None
            self._app = None
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=10.0)


_SHARED_LISTENER = _SharedListener()
atexit.register(_SHARED_LISTENER.close)


@pytest.fixture(scope="module", autouse=True)
def _close_shared_listener():
    yield
    _SHARED_LISTENER.close()


def probe_system(record):
    """Observe this profile's worker for the candidate of ``record``."""
    from openprogram.operations.self_update.verification.system_probe import ProbeTarget, probe_instance
    return probe_instance(record, ProbeTarget(), revision=record.request.candidate_sha)


@pytest.fixture
def live(tmp_path, monkeypatch):
    # Other modules bind this fixture as live or http_live. Its isolation
    # must follow the fixture without depending on their local fixture names.
    with isolated_state_backend():
        yield from _live(tmp_path, monkeypatch)


def _live(tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification import system_probe
    from openprogram.interfaces.server.routes.settings import system as system_routes
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
    from openprogram.operations.diagnostics import checks as doctor

    profile = tmp_path / "profile"
    port = _SHARED_LISTENER.start()
    owner = "owner/install/0123456789abcdef"
    flags = {"doctor": True, "web": True, "ws": True, "pid": os.getpid()}
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: profile)
    monkeypatch.setattr("openprogram.runtime.permissions.authority.owner_principal_id", lambda: owner)
    monkeypatch.setattr("openprogram.operations.worker.lifecycle.current_worker_pid", lambda: flags["pid"])
    monkeypatch.setattr(system_probe, "_PORT", port)
    monkeypatch.setattr(system_routes, "_HEAD_SHA", "2" * 40)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: SimpleNamespace(list_sessions=lambda **_: []))
    monkeypatch.setattr(doctor, "run_checks", lambda: [
        {"id": fn.__name__, "ok": flags["doctor"], "label": fn.__name__, "detail": "test"} for fn in doctor.CHECKS
    ])
    app = FastAPI()
    system_routes.register(app)
    @app.middleware("http")
    async def echoed_credential(request, call_next):
        response = await call_next(request)
        if request.url.path == "/api/diagnostics" and flags.get("echo_secret"):
            data = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
            secret = request.headers["authorization"] if flags["echo_secret"] == "owner" else flags["echo_secret"]
            if flags["echo_field"] == "body":
                return JSONResponse({**data, "echoed": secret})
            return JSONResponse(data, headers={"content-type": "application/json; echoed=" + secret})
        return response
    @app.get("/chat")
    async def chat():
        return HTMLResponse(('<script src="/_next/test.js"></script>' + flags.get("padding", "")) if flags["web"] else "unavailable", status_code=200 if flags["web"] else 503)
    @app.websocket("/ws")
    async def websocket(ws: WebSocket):
        await ws.accept()
        await ws.send_text(json.dumps({"type": "functions_list"}))
        assert await ws.receive_text() == "ping"
        await ws.send_text(json.dumps({"type": "pong" if flags["ws"] else "failure"}))
        await ws.close()
    # Like the served App: the managed client asks for gzip, so every body is compressed.
    app.add_middleware(GZipMiddleware, minimum_size=1)
    state = OwnerAuthState.start(state_dir=profile, bind_host="127.0.0.1", port=port, allowed_origins=(), raw_token=bytes(range(32)), owner_principal_id=owner)
    authenticated_app = OwnerAuthMiddleware(app, auth_state=state)
    async def controlled_redirect(scope, receive, send):
        if scope["type"] == "http":
            flags.setdefault("requests", []).append(scope["path"])
            if scope["path"] == flags.get("redirect_entry"):
                return await RedirectResponse("/redirect-target", status_code=302)(scope, receive, send)
        return await authenticated_app(scope, receive, send)
    store = SelfUpdateStore()
    request = UpdateRequest(update_id="su_probe", session_id="s", origin_turn_id="u", origin_assistant_id="a", agent_id="main",
                            repo=str(tmp_path), worktree_id="wt", base_sha="1" * 40, candidate_sha="2" * 40,
                            changed_paths=("feature.py",), pre_update_evidence=("tests:pass",), goal="Fix feature", assertions=("Feature works",))
    store.create(request)
    for phase in (UpdatePhase.BUILDING, UpdatePhase.READY, UpdatePhase.ACTIVATING):
        store.transition(request.update_id, phase)
    try:
        with _SHARED_LISTENER.mount(controlled_redirect):
            yield store.load(request.update_id), flags, state
    finally:
        state.close()


def test_real_probes_produce_a_gate_accepted_by_startup(live):
    from openprogram.operations.self_update.control.recovery import _check_gate
    record, _, state = live
    gate = probe_system(record)
    _check_gate(replace(record, state=replace(record.state, detail={"system_gate": gate})))
    assert gate["worker_pid"] == os.getpid()
    assert state.token not in json.dumps(gate)


@pytest.mark.parametrize("failed", ["doctor", "web", "ws"])
def test_failed_observation_never_produces_a_pass(live, failed):
    from openprogram.operations.self_update.verification.system_probe import SystemProbeError
    record, flags, state = live
    flags[failed] = False
    with pytest.raises(SystemProbeError) as error:
        probe_system(record)
    assert state.token not in str(error.value)


def _other_instance(tmp_path, monkeypatch, state, **extra):
    """The same live listener, reached as another instance's port and state directory.

    The other instance's directory is its own, as it is for a real one: this
    process's state directory stays the listener's, so nothing running here
    (a turn, a job dispatcher left by an earlier test) can write the owner
    or worker lock the probe compares against.
    """
    import shutil
    from openprogram.operations.self_update.verification import system_probe
    profile = tmp_path / "other-instance"
    profile.mkdir(mode=0o700)
    shutil.copytree(tmp_path / "profile" / "web", profile / "web")
    (profile / "owner.json").write_text(json.dumps({"version": 1, "principal_id": "owner/install/0123456789abcdef"}))
    (profile / "worker.lock").write_text(str(os.getpid()))
    port = system_probe._PORT
    monkeypatch.setattr(system_probe, "_PORT", 1)
    monkeypatch.setattr("openprogram.operations.worker.lifecycle.current_worker_pid", lambda: None)
    monkeypatch.setattr("openprogram.runtime.permissions.authority.owner_principal_id", lambda: "someone-else")
    return system_probe.ProbeTarget(port=port, state_dir=profile, **extra)


def test_another_instance_is_probed_by_its_port_and_state_directory(live, tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification.system_probe import probe_instance
    record, _, state = live
    target = _other_instance(tmp_path, monkeypatch, state)
    gate = probe_instance(record, target, revision="2" * 40, require_loaded=False)
    assert gate["candidate_sha"] == "2" * 40 and gate["worker_pid"] == os.getpid()


def test_the_token_can_be_supplied(live, tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification.system_probe import probe_instance
    from openprogram.operations.self_update.verification.system_probe import SystemProbeError
    record, _, state = live
    target = _other_instance(tmp_path, monkeypatch, state, token="A" * 43)
    with pytest.raises(SystemProbeError, match="owner_auth"):
        probe_instance(record, target, require_loaded=False)


def test_regression_rule_a_row_that_was_ok_must_stay_ok(live, tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification import system_probe
    record, flags, state = live
    flags["doctor"] = False
    target = _other_instance(tmp_path, monkeypatch, state, doctor_baseline={"check_python": True})
    from openprogram.operations.diagnostics import checks as doctor
    monkeypatch.setattr(doctor, "run_checks", lambda: [
        {"id": "check_python", "ok": False, "label": "x", "detail": "x"},
        {"id": "check_login", "ok": False, "label": "x", "detail": "x"}])
    with pytest.raises(system_probe.SystemProbeError, match="doctor"):
        system_probe.probe_instance(record, target, require_loaded=False)


def test_regression_rule_a_row_already_failing_does_not_block(live, tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification import system_probe
    from openprogram.operations.diagnostics import checks as doctor
    record, _, state = live
    baseline = {"check_python": True, "check_login": False}
    target = _other_instance(tmp_path, monkeypatch, state, doctor_baseline=baseline)
    monkeypatch.setattr(doctor, "run_checks", lambda: [
        {"id": "check_python", "ok": True, "label": "x", "detail": "x"},
        {"id": "check_login", "ok": False, "label": "x", "detail": "x"}])
    assert system_probe.probe_instance(record, target, require_loaded=False)["checks"]


def test_doctor_baseline_records_each_row(live, tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification import system_probe
    from openprogram.operations.diagnostics import checks as doctor
    record, _, state = live
    target = _other_instance(tmp_path, monkeypatch, state)
    monkeypatch.setattr(doctor, "run_checks", lambda: [
        {"id": "check_python", "ok": True, "label": "x", "detail": "x"},
        {"id": "check_login", "ok": False, "label": "x", "detail": "x"}])
    assert system_probe.doctor_baseline(record, target) == {"check_python": True, "check_login": False}


def test_an_instance_that_cannot_be_observed_gives_no_baseline(live, tmp_path):
    from openprogram.operations.self_update.verification import system_probe
    record, _, _ = live
    target = system_probe.ProbeTarget(port=9, state_dir=tmp_path / "nowhere")
    assert system_probe.doctor_baseline(record, target, timeout=2) == {}


def test_wrong_candidate_is_rejected_by_real_hmac_challenge(live):
    from openprogram.operations.self_update.verification.system_probe import SystemProbeError
    record, _, _ = live
    with pytest.raises(SystemProbeError, match="owner_auth"):
        probe_system(replace(record, request=replace(record.request, candidate_sha="3" * 40)))


def test_instance_switch_during_doctor_is_rejected(live, monkeypatch):
    from openprogram.operations.self_update.verification.system_probe import SystemProbeError
    from openprogram.operations.diagnostics import checks as doctor
    record, flags, _ = live
    original = doctor.run_checks
    def switch():
        flags["pid"] = -1
        return original()
    monkeypatch.setattr(doctor, "run_checks", switch)
    with pytest.raises(SystemProbeError, match="identity"):
        probe_system(record)


@pytest.mark.parametrize("empty", [True, False])
def test_empty_or_incomplete_doctor_is_not_success(live, monkeypatch, empty):
    from openprogram.operations.self_update.verification.system_probe import SystemProbeError
    from openprogram.operations.diagnostics import checks as doctor
    record, _, _ = live
    rows = doctor.run_checks()
    monkeypatch.setattr(doctor, "run_checks", lambda: [] if empty else rows[:-1])
    with pytest.raises(SystemProbeError, match="doctor"):
        probe_system(record)
