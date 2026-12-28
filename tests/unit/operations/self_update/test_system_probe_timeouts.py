"""Unit tests for system_probe WebSocket close_timeout budgeting and wall-clock jitter handling."""
from __future__ import annotations

from contextlib import contextmanager
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from openprogram.operations.self_update.types import UpdatePhase, UpdateRecord, UpdateRequest, UpdateState
from openprogram.operations.self_update.verification import system_probe
from openprogram.operations.self_update.verification.system_probe import (
    ProbeTarget,
    SystemProbeError,
    _CLOCK_JITTER_TOLERANCE_SECONDS,
    _WS_CLOSE_TIMEOUT_MIN_SECONDS,
    _WS_TIMEOUT_MAX_SECONDS,
    _is_fresh_observation,
    _probe_system,
    _ws_close_timeout,
)


def _sample_record(candidate_sha: str = "2" * 40) -> UpdateRecord:
    req = UpdateRequest(
        update_id="su_timeout_test",
        session_id="sess",
        origin_turn_id="u1",
        origin_assistant_id="a1",
        agent_id="main",
        repo="/tmp/repo",
        worktree_id="wt",
        base_sha="1" * 40,
        candidate_sha=candidate_sha,
        changed_paths=("feature.py",),
        pre_update_evidence=("tests:pass",),
        goal="Probe timeout unit test",
        assertions=("Probe passes",),
    )
    state = UpdateState(
        update_id=req.update_id,
        phase=UpdatePhase.VERIFYING,
        revision=1,
        updated_at=0.0,
        attempt=1,
    )
    return UpdateRecord(request=req, state=state)


@pytest.mark.parametrize(
    ("remaining_seconds", "expected"),
    [
        (60.0, _WS_TIMEOUT_MAX_SECONDS),
        (5.0, 5.0),
        (3.25, 3.25),
        (1.0, 1.0),
        (0.4, _WS_CLOSE_TIMEOUT_MIN_SECONDS),
        (0.05, _WS_CLOSE_TIMEOUT_MIN_SECONDS),
    ],
)
def test_ws_close_timeout_bounds_remaining_budget(remaining_seconds: float, expected: float) -> None:
    assert _ws_close_timeout(remaining_seconds) == pytest.approx(expected)


def test_is_fresh_observation_tolerates_small_jitter_and_backward_wall_step() -> None:
    # Normal monotonic window
    assert _is_fresh_observation(1000.05, before_wall=1000.0, after_wall=1000.1, elapsed_monotonic=0.1) is True

    # Small negative / positive jitter inside tolerance
    assert _is_fresh_observation(
        1000.0 - (_CLOCK_JITTER_TOLERANCE_SECONDS * 0.5),
        before_wall=1000.0,
        after_wall=1000.02,
        elapsed_monotonic=0.02,
    ) is True
    assert _is_fresh_observation(
        1000.02 + (_CLOCK_JITTER_TOLERANCE_SECONDS * 0.5),
        before_wall=1000.0,
        after_wall=1000.02,
        elapsed_monotonic=0.02,
    ) is True

    # Non-monotonic NTP backward step during request (after_wall < before_wall)
    assert _is_fresh_observation(
        999.94,
        before_wall=1000.0,
        after_wall=999.95,
        elapsed_monotonic=0.04,
    ) is True
    assert _is_fresh_observation(
        1000.02,
        before_wall=1000.0,
        after_wall=999.95,
        elapsed_monotonic=0.04,
    ) is True


@pytest.mark.parametrize(
    "bad_observed",
    [
        None,
        True,
        False,
        "1000.0",
        float("nan"),
        float("inf"),
        float("-inf"),
        # Real staleness (1s and 60s old)
        999.0,
        940.0,
        # Forged future timestamp (1s and 60s ahead)
        1001.1,
        1060.0,
    ],
)
def test_is_fresh_observation_rejects_stale_future_and_invalid_values(bad_observed: Any) -> None:
    assert _is_fresh_observation(
        bad_observed,
        before_wall=1000.0,
        after_wall=1000.05,
        elapsed_monotonic=0.05,
    ) is False


def _stub_probe_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    checked_at_fn,
    ws_capture: dict[str, Any],
    port: int = 18999,
    revision: str = "2" * 40,
    pid: int = 4242,
    owner: str = "owner/install/0123456789abcdef",
) -> None:
    from openprogram.host.security import backend_endpoint, safe_http
    from openprogram.operations.diagnostics import checks as doctor_checks
    from websockets.sync import client as ws_client

    origin = f"http://127.0.0.1:{port}"
    token = "A" * 43
    access = SimpleNamespace(port=port, effective_origins=frozenset({origin}))

    monkeypatch.setattr("openprogram.state.paths.get_active_profile", lambda: None)
    monkeypatch.setattr(backend_endpoint, "read_active_web_access", lambda _sd=None: access)
    monkeypatch.setattr(backend_endpoint, "read_web_token", lambda _sd=None: token)
    monkeypatch.setattr(system_probe, "_instance_owner", lambda _target: owner)
    monkeypatch.setattr(system_probe, "_instance_worker_pid", lambda _target: pid)

    doctor_rows = [{"id": fn.__name__, "ok": True} for fn in doctor_checks.CHECKS]

    class _FakeStreamResponse:
        def __init__(self, url: str, status_code: int, body: bytes, headers: dict[str, str]) -> None:
            self.status_code = status_code
            self.headers = headers
            self.request = httpx.Request("GET", url)
            self._body = body

        def iter_bytes(self, chunk_size: int = 8192):
            del chunk_size
            yield self._body

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class _FakeSafeClient:
        def stream(self, _method: str, url: str, *, headers=None, params=None, timeout=None, follow_redirects=False):
            del headers, timeout, follow_redirects
            path = url.removeprefix(origin)
            if path == "/api/auth/challenge":
                proof = backend_endpoint.create_owner_challenge_proof(
                    token=token,
                    nonce=str((params or {}).get("nonce") or ""),
                    revision=str((params or {}).get("revision") or ""),
                )
                return _FakeStreamResponse(url, 200, json.dumps({"proof": proof}).encode(), {"content-type": "application/json"})
            if path == "/api/diagnostics":
                payload = {
                    "status": "ok",
                    "database_ok": True,
                    "revision": revision,
                    "installed_revision": revision,
                    "principal_id": owner,
                    "worker_pid": pid,
                    "registered_tool_count": 3,
                    "checked_at": checked_at_fn(),
                }
                return _FakeStreamResponse(url, 200, json.dumps(payload).encode(), {"content-type": "application/json"})
            if path == "/healthz":
                return _FakeStreamResponse(url, 200, json.dumps({"status": "ok"}).encode(), {"content-type": "application/json"})
            if path == "/chat":
                return _FakeStreamResponse(url, 200, b'<script src="/_next/app.js"></script>', {"content-type": "text/html"})
            if path == "/api/doctor":
                return _FakeStreamResponse(
                    url,
                    200,
                    json.dumps({"all_ok": True, "results": doctor_rows}).encode(),
                    {"content-type": "application/json"},
                )
            raise AssertionError(f"unexpected path: {path}")

    @contextmanager
    def _fake_safe_client(*_a, **_kw):
        yield _FakeSafeClient()

    class _FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class _FakeWS:
        def send(self, msg: str) -> None:
            ws_capture["sent"] = msg

        def recv(self, timeout=None) -> str:
            ws_capture["recv_timeout"] = timeout
            return json.dumps({"type": "pong"})

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _fake_connect(uri: str, **kwargs):
        ws_capture["uri"] = uri
        ws_capture.update(kwargs)
        return _FakeWS()

    monkeypatch.setattr(safe_http, "safe_client", _fake_safe_client)
    monkeypatch.setattr(system_probe.socket, "create_connection", lambda addr, timeout=None: ws_capture.update({"sock_timeout": timeout}) or _FakeSock())
    monkeypatch.setattr(ws_client, "connect", _fake_connect)


@pytest.mark.parametrize(
    ("probe_timeout", "expected_open", "expected_close"),
    [
        (60.0, 5.0, 5.0),
        (3.0, 3.0, 3.0),
        (0.4, 0.4, 1.0),
    ],
)
def test_probe_system_propagates_bounded_ws_close_timeout(
    monkeypatch: pytest.MonkeyPatch,
    probe_timeout: float,
    expected_open: float,
    expected_close: float,
) -> None:
    now_wall = 1_700_000_000.0
    now_mono = 500.0
    monkeypatch.setattr(system_probe.time, "time", lambda: now_wall)
    monkeypatch.setattr(system_probe.time, "monotonic", lambda: now_mono)

    ws_capture: dict[str, Any] = {}
    _stub_probe_runtime(monkeypatch, checked_at_fn=lambda: now_wall, ws_capture=ws_capture)

    gate = _probe_system(
        _sample_record(),
        "2" * 40,
        probe_timeout,
        require_loaded=True,
        target=ProbeTarget(port=18999),
    )
    assert gate["candidate_sha"] == "2" * 40
    assert ws_capture["open_timeout"] == pytest.approx(expected_open)
    assert ws_capture["close_timeout"] == pytest.approx(expected_close)
    assert ws_capture["sent"] == "ping"


def test_probe_system_accepts_small_clock_jitter_and_backward_step_but_rejects_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Backward wall-clock step between before_wall and after_wall during /api/diagnostics.
    wall_calls = iter([1000.0, 999.92, 1000.0, 999.92, 1000.0])
    mono_val = [100.0]

    def _step_wall() -> float:
        return next(wall_calls, 1000.0)

    def _tick_mono() -> float:
        mono_val[0] += 0.01
        return mono_val[0]

    monkeypatch.setattr(system_probe.time, "time", _step_wall)
    monkeypatch.setattr(system_probe.time, "monotonic", _tick_mono)

    ws_capture: dict[str, Any] = {}
    _stub_probe_runtime(monkeypatch, checked_at_fn=lambda: 999.90, ws_capture=ws_capture)

    gate = _probe_system(
        _sample_record(),
        "2" * 40,
        30.0,
        require_loaded=True,
        target=ProbeTarget(port=18999),
    )
    assert gate["worker_pid"] == 4242

    # 2) Real stale timestamp (2 seconds old) must still fail identity stage.
    monkeypatch.setattr(system_probe.time, "time", lambda: 1000.0)
    monkeypatch.setattr(system_probe.time, "monotonic", lambda: 200.0)
    ws_capture_stale: dict[str, Any] = {}
    _stub_probe_runtime(monkeypatch, checked_at_fn=lambda: 998.0, ws_capture=ws_capture_stale)

    with pytest.raises(SystemProbeError, match="identity"):
        _probe_system(
            _sample_record(),
            "2" * 40,
            30.0,
            require_loaded=True,
            target=ProbeTarget(port=18999),
        )

    # 3) Future timestamp (2 seconds ahead) must still fail identity stage.
    ws_capture_future: dict[str, Any] = {}
    _stub_probe_runtime(monkeypatch, checked_at_fn=lambda: 1002.0, ws_capture=ws_capture_future)

    with pytest.raises(SystemProbeError, match="identity"):
        _probe_system(
            _sample_record(),
            "2" * 40,
            30.0,
            require_loaded=True,
            target=ProbeTarget(port=18999),
        )
