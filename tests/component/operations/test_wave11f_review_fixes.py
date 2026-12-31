"""What a limited caller may see and decide, addresses that are never reached, and records kept beside a call."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.host.sandbox.network_policy import public_addresses
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.execution import approvals as approvals_routes
from openprogram.interfaces.server.routes.execution import events_stream as sse_routes
from openprogram.interfaces.server.routes.identity import audit as audit_routes
from openprogram.interfaces.server.routes.settings import system as system_routes
import openprogram.interfaces.server.server  # noqa: F401 - break circular import before server_runtime
from openprogram.interfaces.server.server_runtime.broadcasts import _ws_allows_broadcast
from openprogram.models.providers.failures.failover import failover_stream_fn
from openprogram.models.providers.streaming.routing import (
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.runtime.agent.loop.tool_cache import SessionToolResultCache
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store
from openprogram.state.code_index import RepoCodeIndex
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_audit_chain_store()
    reset_adaptive_model_router()
    yield
    reset_audit_chain_store()
    reset_adaptive_model_router()


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def test_a_limited_caller_gets_neither_the_whole_audit_chain_nor_another_workspace(limited_sign_in):  # noqa: F811
    app = FastAPI()
    audit_routes.register(app)
    system_routes.register(app)

    with TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100") as client:
        client_a = limited_sign_in("events:read", "audit:read", workspace_id="ws_a")
        # A caller of one workspace cannot verify the global audit chain.
        assert client.get("/api/audit/verify", headers=client_a).status_code == 403

        # The filters of both event streams hold for it.
        state = {"authority": {"speaker_kind": "oauth_client", "workspace_id": "ws_a", "scopes": ["events:read"]}}
        assert sse_routes._sse_workspace_filter(state) == "ws_a"
        fake_ws = SimpleNamespace(scope={"state": state})
        assert _ws_allows_broadcast(fake_ws, {}, "s1", workspace_id="ws_b") is False
        assert _ws_allows_broadcast(fake_ws, {}, "s1", workspace_id="ws_a") is True

        # A header given twice is refused, not a failure.
        assert client.get("/v1/models", headers=[("x-api-key", "a"), ("x-api-key", "b")]).status_code == 401

        # Without read:* it cannot read the contracts.
        assert client.get("/api/system/contracts/openapi", headers=client_a).status_code == 403


def _open_approval(tmp_path, monkeypatch):
    """A run that waits for an approval, in the store the routes read."""
    store = ExecutionStore(tmp_path / "exec.db")
    store.create_revision(manifest={"workflow": "w"}, revision_id="rev_1")
    ex = store.create_execution(session_id="sess_ws_b", revision_id="rev_1")
    attempts = AttemptStore(store)
    att, ex = attempts.lease(ex.execution_id, expected_version=ex.status_version, owner_id="o1")
    att, ex = attempts.activate(att.attempt_id, generation=att.generation, expected_execution_version=ex.status_version)
    wait = DurableWaitStore(store).open_wait(
        execution_id=ex.execution_id,
        attempt_id=att.attempt_id,
        generation=att.generation,
        kind="approval",
        request={"prompt": "Allow?", "workspace_id": "ws_b"},
        policy_snapshot={"version": 1, "kind": "approval", "mode": "live", "producer_id": "p1", "allowed_scopes": ["once"]},
        expires_at=9999999999.0,
    )
    import openprogram.runtime.execution as exec_pkg

    monkeypatch.setattr(exec_pkg, "default_store", lambda: store)
    return wait


def test_an_approval_is_decided_by_the_owner_and_not_from_another_workspace(monkeypatch, tmp_path, limited_sign_in):  # noqa: F811
    wait = _open_approval(tmp_path, monkeypatch)
    app = FastAPI()
    approvals_routes.register(app)
    state = _auth_state()
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url="http://127.0.0.1:18100") as client:
        foreign = limited_sign_in("approvals:read", "approvals:write", "executions:read", "executions:write", workspace_id="ws_a")
        assert client.get("/api/approvals/pending", headers=foreign).json()["approvals"] == []
        decide = f"/api/approvals/{wait.wait_id}/decide"
        assert client.post(decide, headers=foreign, json={"decision": "approve"}).status_code == 403

        answer = client.post(decide, headers={"Authorization": f"Bearer {state.token}"}, json={"decision": "approve"})
        assert answer.status_code == 200, answer.text
    chain = get_audit_chain_store()
    assert chain.verify_chain().valid is True
    assert any(e.action == "approval.decided" for e in chain.query(category="approval"))


@pytest.mark.parametrize("address", ["::ffff:127.0.0.1", "100.64.0.1"])
def test_a_mapped_loopback_and_a_shared_address_are_not_public(address):
    with pytest.raises(PermissionError):
        public_addresses([(2, 1, 6, "", (address, 443))])


def test_a_tool_that_may_write_clears_the_results_kept_for_its_session(tmp_path):
    c = SessionToolResultCache()
    c.put("s1", "read", {"path": str(tmp_path / "a.txt")}, "cached")
    assert c.get("s1", "read", {"path": str(tmp_path / "a.txt")}) == "cached"
    assert c.invalidate_for_tool_call("s1", "custom_mcp_writer", {}, force=True) == 1
    assert c.get("s1", "read", {"path": str(tmp_path / "a.txt")}) is None
    assert c.get(None, "read", {}) is None


def test_a_call_without_fallbacks_is_measured_by_the_router():
    wrapped = failover_stream_fn(lambda m, c, o: "ok", [])
    model = SimpleNamespace(provider="openai", id="gpt-4o-mini")
    assert wrapped(model, {}, {}) == "ok"
    snap = get_adaptive_model_router().snapshot()
    assert len(snap) == 1 and snap[0]["model_id"] == "gpt-4o-mini"


def test_the_repository_map_names_files_of_the_same_name(tmp_path):
    (tmp_path / "pkg_a").mkdir()
    (tmp_path / "pkg_b").mkdir()
    (tmp_path / "pkg_a" / "shared.py").write_text("def a(): pass\n", encoding="utf-8")
    (tmp_path / "pkg_b" / "shared.py").write_text("def b(): pass\n", encoding="utf-8")
    (tmp_path / "pkg_a" / "__init__.py").write_text("from .shared import a\n", encoding="utf-8")
    ridx = RepoCodeIndex(tmp_path)
    try:
        ridx.refresh()
        rendered = ridx.render_repo_map(max_tokens=400)
        assert "shared.py" in rendered
    finally:
        ridx.close()
