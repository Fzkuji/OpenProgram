"""``openprogram approvals decide``: the Worker that has the waiting run takes the answer."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.host.security import backend_endpoint
from openprogram.host.worker import process
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_approvals
from openprogram.runtime.permissions.approvals import escalation

ARGS = SimpleNamespace(approvals_verb="decide", wait_id="wait_1", decision="approve", scope="once", reason="", json=False)
ANSWER = {"decision": "approve", "scope": "once", "reason": ""}
DONE = {"wait_id": "wait_1", "status": "resolved", "outcome": "answered"}


@pytest.fixture
def stored(monkeypatch):
    calls: list = []
    router = SimpleNamespace(resolve_durable_wait=lambda wait_id, **answer: calls.append((wait_id, answer)) or DONE)
    monkeypatch.setattr(escalation, "get_approval_escalation_router", lambda: router)
    return calls


def test_a_running_worker_gets_the_answer(monkeypatch, stored):
    sent: list = []
    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", object)
    monkeypatch.setattr(worker_client, "request", lambda _to, method, path, body, **_: sent.append((method, path, body)) or (200, DONE))
    assert dispatch_approvals(ARGS, None) == 0
    assert (sent, stored) == ([("POST", "/api/approvals/wait_1/decide", ANSWER)], [])


@pytest.mark.parametrize("reply", [(0, None), (409, {"error": "already terminal"})])
def test_an_answer_the_worker_did_not_take_is_not_stored_beside_it(monkeypatch, stored, reply):
    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", object)
    monkeypatch.setattr(worker_client, "request", lambda *_a, **_k: reply)
    assert dispatch_approvals(ARGS, None) == 1
    assert stored == []


def test_a_worker_that_could_not_be_authenticated_still_owns_the_wait(monkeypatch, stored):
    def changed():
        raise backend_endpoint.OwnerAuthError("active Web state changed while resolving")

    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", changed)
    monkeypatch.setattr(process, "current_worker_pid", lambda: 123)
    assert dispatch_approvals(ARGS, None) == 1
    assert stored == []


def test_without_a_worker_the_answer_is_stored(monkeypatch, stored):
    def missing():
        raise backend_endpoint.OwnerAuthError("not running")

    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", missing)
    monkeypatch.setattr(process, "current_worker_pid", lambda: None)
    assert dispatch_approvals(ARGS, None) == 0
    assert stored == [("wait_1", ANSWER)]
