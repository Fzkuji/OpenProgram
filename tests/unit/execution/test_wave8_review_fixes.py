"""Targeted regression tests verifying all Commit 8F fixes for Wave-8 review findings."""
from __future__ import annotations

from types import SimpleNamespace
import urllib.request

import pytest

from openprogram.host.backend.docker import DockerBackend, reap_idle_containers
from openprogram.interfaces.cli import worker_client
from openprogram.models.providers.streaming.budget import (
    forward_usage_to_spend_breaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.usage.event import UsageEvent
from openprogram.runtime.conversation.peer_agents.team_coordinator import TeamCoordinator
from openprogram.runtime.conversation.turn_runtime import install_pre_finish_verification_gate
from openprogram.runtime.events import EventBus
from openprogram.runtime.verification.gates import lsp_diagnostics_verifier
from openprogram.state.store.project.work_board import ProjectWorkBoard


def test_spend_breaker_reads_usage_event_cost_total_dedups_and_guards_nan():
    reset_spend_circuit_breaker()
    try:
        ev = UsageEvent(
            event_id="ev-cost-1",
            session_id="sess-cost",
            cost_total=0.25,
            reservation_id="res-1",
        )
        forward_usage_to_spend_breaker(ev)
        # Re-forwarding same event_id/reservation_id does not double-count.
        forward_usage_to_spend_breaker(ev)
        sb = get_spend_circuit_breaker()
        assert sb.snapshot()["global_spend_usd"] == pytest.approx(0.25)

        sb.record_spend(float("nan"))
        sb.record_spend(float("inf"))
        sb.record_spend(True)  # type: ignore[arg-type]
        assert sb.snapshot()["global_spend_usd"] == pytest.approx(0.25)
    finally:
        reset_spend_circuit_breaker()


def test_install_pre_finish_verification_gate_env_var(monkeypatch):
    bus = EventBus()
    monkeypatch.setenv("OPENPROGRAM_PRE_FINISH_VERIFY", "1")
    unreg = install_pre_finish_verification_gate(bus=bus)
    assert callable(unreg)
    unreg()


def test_cli_worker_client_handles_ndjson(monkeypatch):
    class _FakeResp:
        status = 200
        headers = {"Content-Type": "application/x-ndjson; charset=utf-8"}

        def read(self) -> bytes:
            return b'{"a":1}\n{"b":2}\n'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, _req, timeout=120):
            return _FakeResp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_kw: _FakeOpener())
    ep = SimpleNamespace(base_url="http://127.0.0.1:18100", authorization_header="Bearer tok", host="127.0.0.1:18100", scheme="http")
    st, payload = worker_client.request(ep, "GET", "/api/execution/e1/trajectory?format=jsonl")
    assert st == 200
    assert isinstance(payload, str)
    assert len(payload.splitlines()) == 2


def test_team_coordinator_hydrates_newest_messages_and_live_count(tmp_path):
    board = ProjectWorkBoard(tmp_path / "board.sqlite")
    coord = TeamCoordinator("proj", board, max_messages=3)
    for i in range(6):
        coord.post_message("coder", f"msg-{i}")
    reloaded = TeamCoordinator("proj", board, max_messages=3)
    status = reloaded.team_status()
    assert status["message_count"] == 6
    assert [m.body for m in reloaded._messages] == ["msg-3", "msg-4", "msg-5"]


def test_docker_finite_cpus_and_unnamed_container_reap():
    backend = DockerBackend(cpus=float("inf"))
    flags = backend._resource_flags()
    assert "--cpus" not in flags

    calls: list[list[str]] = []

    def _fake_runner(argv, **_kw):
        calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stdout="cid-anon\t\t2020-01-01 00:00:00 +0000 UTC\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    reaped = reap_idle_containers(idle_seconds=60.0, runner=_fake_runner, now=1577840000.0)
    assert reaped == ["cid-anon"]


def test_lsp_diagnostics_verifier_defaults_safely(tmp_path):
    p = tmp_path / "sample.py"
    p.write_text("x = 1\n", encoding="utf-8")
    report = lsp_diagnostics_verifier([str(p)])
    assert report.passed is True
