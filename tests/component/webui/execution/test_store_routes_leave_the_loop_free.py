"""Webhook, trigger, analytics, firewall and MCP routes wait for their stores in threads.

Every request runs under ``tests/support/loop_guard.py`` without a baseline,
with each store opened anew by the first request that needs it.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.server.routes.catalog import mcp
from openprogram.interfaces.server.routes.execution import webhooks
from openprogram.interfaces.server.routes.identity import security
from openprogram.interfaces.server.routes.settings import analytics
from openprogram.operations.telemetry.prompt_rollouts import reset_prompt_rollout_manager
from openprogram.operations.telemetry.trace_store import get_trace_analytics_store, reset_trace_analytics_store
from openprogram.runtime.events.triggers import reset_trigger_store
from openprogram.runtime.events.webhooks import get_webhook_store, reset_webhook_store
from openprogram.runtime.execution.workflow_engine import reset_workflow_engine
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state import paths
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.org_hierarchy import get_org_hierarchy_store, reset_org_hierarchy_store
from openprogram.state.safeguards.mcp_supply_chain import reset_mcp_supply_chain_store
from openprogram.state.safeguards.taint_ledger import reset_taint_ledger
from tests.support import loop_guard

OWNER = owner_authority("owner/install/0123456789abcdef")
_RESETS = (reset_webhook_store, reset_trigger_store, reset_trace_analytics_store, reset_prompt_rollout_manager,
           reset_taint_ledger, reset_mcp_supply_chain_store, reset_org_hierarchy_store, reset_audit_chain_store,
           reset_workflow_engine)


def _key(**bound) -> dict:
    """The authority of an API key, bound to a workspace or to an organization."""
    return {**OWNER, "speaker_kind": "api_key", "speaker_id": "key", "authority_tier": "paired",
            "role": "member", "scopes": ["webhooks:*", "webhooks:read", "webhooks:write",
                                         "triggers:read", "triggers:write"], **bound}


@pytest.fixture
def call(tmp_path, monkeypatch):
    """``call(method, path, body, authority)`` answers with (status, JSON)."""
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    for reset in _RESETS:
        reset()
    routes = FastAPI()
    for module in (webhooks, analytics, mcp):
        module.register(routes)
    routes.include_router(security.router)
    speaker = {"authority": OWNER}

    async def app(scope, receive, send):
        if scope["type"] == "http":
            scope["state"] = dict(speaker)
        await routes(scope, receive, send)

    with TestClient(app) as client:
        def ask(method: str, path: str, body=None, authority: dict = OWNER):
            speaker["authority"] = authority
            answer = client.request(method, path, json=body)
            return answer.status_code, answer.json()

        ask.app = app
        yield ask
    for reset in _RESETS:
        reset()


def test_no_route_waits_for_a_store_on_the_loop(call):
    with loop_guard.watching() as reached:
        status, made = call("POST", "/api/webhooks", {"url": "https://example.com/hook"})
        assert status == 201, made
        assert call("GET", "/api/webhooks")[1]["webhooks"]
        assert call("GET", "/api/webhooks/dlq")[0] == 200
        assert call("POST", "/api/webhooks/dlq/none/replay")[0] == 404
        assert call("DELETE", f"/api/webhooks/{made['webhook']['webhook_id']}")[0] == 200
        status, made = call("POST", "/api/triggers", {"name": "t", "workflow_name": "w"})
        assert status == 201, made
        trigger = made["trigger"]["trigger_id"]
        assert call("GET", "/api/triggers")[1]["triggers"]
        assert call("POST", f"/hooks/triggers/{trigger}", {"a": 1})[0] == 401
        assert call("GET", "/api/triggers/dlq")[0] == 200
        assert call("POST", "/api/triggers/dlq/none/replay")[0] == 404
        assert call("DELETE", f"/api/triggers/{trigger}")[0] == 200

        assert call("GET", "/api/analytics/traces")[0] == 200
        assert call("GET", "/api/analytics/traces/failure-clusters")[0] == 200
        assert call("GET", "/api/analytics/traces/none/tree")[0] == 404
        assert call("POST", "/api/analytics/traces/none/feedback", {"rating": "up"})[0] == 404
        assert call("POST", "/api/analytics/traces/none/replay", {})[0] == 404
        assert call("POST", "/api/analytics/prompts", {"name": "p", "version": "1", "template": "x"})[0] == 201
        assert call("GET", "/api/analytics/prompts")[1]["prompts"]
        assert call("GET", "/api/analytics/models/health")[0] == 200
        assert call("PUT", "/api/analytics/prompts/p/templates/1", {"template_body": "x"})[0] == 200
        assert call("PUT", "/api/analytics/prompts/p/rollout", {"baseline_version": 1})[0] == 200
        assert call("POST", "/api/analytics/prompts/p/resolve", {"sticky_key": "k"})[0] == 200

        assert call("GET", "/api/security/taint/sessions")[0] == 200
        assert call("GET", "/api/security/taint/sessions/none")[0] == 404
        assert call("PUT", "/api/security/taint/policy", {})[0] == 200
        assert call("GET", "/api/security/taint/policy")[0] == 200
        assert call("GET", "/api/mcp/pins")[0] == 200
        assert call("PUT", "/api/mcp/pins/policy", {"mode": "tofu"})[0] == 200
        assert call("POST", "/api/mcp/pins/server/tool/approve", {})[0] == 404

        assert call("PUT", "/api/mcp/roots", {"roots": ["file:///tmp/a"]})[1]["roots"]
        server = {"name": "s", "type": "local", "command": ["none"], "enabled": False}
        assert call("POST", "/api/mcp/servers", server)[0] == 201
        assert call("POST", "/api/mcp/servers", server)[0] == 409
        assert call("PATCH", "/api/mcp/servers/s", {"timeout_seconds": 5})[0] == 200
        assert call("GET", "/api/mcp/catalog/diff")[0] == 200
        assert call("POST", "/api/mcp/servers/s/auth/clear")[0] == 200
        assert call("POST", "/api/mcp/apps/resource", {"session_id": "none", "server": "s", "uri": "ui://a"})[0] == 404
        assert call("DELETE", "/api/mcp/servers/s")[0] == 200
    assert not (found := loop_guard.waits(reached)), "\n".join(map(str, found))


def test_two_servers_added_at_once_are_both_saved(call, monkeypatch):
    """The loop ran one read and write after the other; in threads they overlap."""
    load = mcp.load_configs_with_revision

    def slow_load(**named):
        loaded = load(**named)
        time.sleep(0.05)
        return loaded

    async def started(cfg, **_named):
        return {"name": cfg.name}

    monkeypatch.setattr(mcp, "load_configs_with_revision", slow_load)
    monkeypatch.setattr(mcp, "add_server", started)

    async def both():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(call.app), base_url="http://test") as client:
            return await asyncio.gather(*(client.post("/api/mcp/servers", json={
                "name": name, "type": "local", "command": ["none"]}) for name in ("a", "b", "c")))

    assert [answer.status_code for answer in asyncio.run(both())] == [201] * 3
    assert {cfg.name for cfg in load(include_disabled=True)[0]} == {"a", "b", "c"}


def test_nothing_comes_between_a_servers_file_and_its_start(call, monkeypatch):
    """With an import between them, a deletion found nothing to stop, and the deleted server was started."""
    from openprogram.extensions.mcp import registry

    with pytest.raises(StopIteration) as answered:
        mcp._loaded_registry().send(None)  # a loaded module is answered without giving up the loop
    assert answered.value.value is registry

    order = []
    load, change = mcp._loaded_registry, mcp._change_config

    async def loading():
        order.append("registry")
        return await load()

    monkeypatch.setattr(mcp, "_loaded_registry", loading)
    monkeypatch.setattr(mcp, "_change_config", lambda made: order.append("file") or change(made))
    server = {"name": "s", "type": "local", "command": ["none"], "enabled": False}
    assert call("POST", "/api/mcp/servers", server)[0] == 201
    assert order[:2] == ["registry", "file"]
    order.clear()
    assert call("DELETE", "/api/mcp/servers/s")[0] == 200
    assert order[:2] == ["registry", "file"]
    assert registry.get_client("s") is None


@pytest.mark.parametrize("other", ["roots", "patch"])
def test_a_server_is_added_while_another_request_changes_the_file(call, monkeypatch, other):
    """The other request wrote between the read and the write, and the addition was refused as a conflict."""
    server = {"type": "local", "command": ["none"], "enabled": False}
    assert call("POST", "/api/mcp/servers", {"name": "old", **server})[0] == 201
    load, reading = mcp.load_configs_with_revision, []

    def slow_load(**named):
        loaded = load(**named)
        if mcp._config_change.locked() and not reading:
            reading.append(True)
            time.sleep(0.3)
        return loaded

    monkeypatch.setattr(mcp, "load_configs_with_revision", slow_load)

    async def both():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(call.app), base_url="http://test") as client:
            added = asyncio.create_task(client.post("/api/mcp/servers", json={"name": "new", **server}))
            while not reading:
                await asyncio.sleep(0.001)
            if other == "roots":
                await client.put("/api/mcp/roots", json={"roots": ["file:///tmp/a"]})
            else:
                await client.patch("/api/mcp/servers/old", json={"timeout_seconds": 5})
            return (await added).status_code

    assert asyncio.run(both()) == 201
    assert "new" in {cfg.name for cfg in load(include_disabled=True)[0]}


def test_a_key_of_an_organization_has_only_its_own_webhooks_and_triggers(call):
    """A key that names an organization and no workspace had those of every other one."""
    hierarchy = get_org_hierarchy_store()
    for name in ("ours", "theirs"):
        hierarchy.create_org(name, name=name)
        hierarchy.create_workspace(f"{name}-ws", org_id=name, name=name)
    key = _key(org_id="ours", workspace_id=None)
    ids = {}
    for name in ("ours", "theirs"):
        ids[name] = call("POST", "/api/webhooks", {
            "url": "https://example.com/hook", "workspace_id": f"{name}-ws"})[1]["webhook"]["webhook_id"]

    for path, body in (("/api/webhooks", {"url": "https://example.com/hook"}), ("/api/triggers", {"workflow_name": "w"})):
        assert call("POST", path, {**body, "workspace_id": "theirs-ws"}, key)[0] == 403
        assert call("POST", path, {**body, "workspace_id": "ours-ws"}, key)[0] == 201
    listed = call("GET", "/api/webhooks", None, key)[1]["webhooks"]
    assert {hook["workspace_id"] for hook in listed} == {"ours-ws"}
    assert call("GET", "/api/webhooks?workspace_id=theirs-ws", None, key)[1]["webhooks"] == []
    assert call("DELETE", f"/api/webhooks/{ids['theirs']}", None, key)[0] == 403
    assert call("DELETE", f"/api/webhooks/{ids['ours']}", None, key)[0] == 200
    assert len(get_webhook_store().list_subscriptions(workspace_id="theirs-ws")) == 1


def test_a_replay_asks_for_the_scope_to_chat_before_it_runs(call):
    get_trace_analytics_store().record_trace(trace_id="t", workspace_id="default", model="m",
                                             metadata={"input_preview": "hello"}, status="completed")
    status, planned = call("POST", "/api/analytics/traces/t/replay", {})
    assert status == 200 and planned["dry_run"] and planned["input_preview"] == "hello"
    reader = _key(workspace_id="default", scopes=["analytics:read", "analytics:write"])
    assert call("POST", "/api/analytics/traces/t/replay", {"dry_run": False}, reader)[0] == 403
