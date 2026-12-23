"""Whose conversation a request names is asked of the mesh's database, never on the event loop."""
from __future__ import annotations

import asyncio
import threading

import anyio
import pytest

from openprogram.runtime.permissions.authority import owner_authority
from openprogram.interfaces.server.remote_machines import forward, mesh_bridge
from openprogram.interfaces.server.remote_machines.http_proxy import RemoteMachineHttpProxyMiddleware
from openprogram.state import mesh_state
from tests.support import loop_guard


class _Page:
    async def send_text(self, text: str) -> None:
        raise AssertionError(text)


@pytest.fixture
def mesh(tmp_path, monkeypatch):
    store = mesh_state.MeshStateStore(tmp_path / "mesh.db")
    store.upsert_peer(node_id="mac-b", mesh_id=store.get_identity().mesh_id, display_name="B",
                      routes=["http://192.0.2.1:18100"])  # A mesh is in use while a computer is paired.
    monkeypatch.setattr(mesh_state, "_DEFAULT_STORE", store)
    monkeypatch.setattr(mesh_state, "get_mesh_state_store", lambda *_a, **_k: store)
    asked = []
    look_up = store.resolve_session_owner
    monkeypatch.setattr(store, "resolve_session_owner", lambda sid: asked.append(sid) or look_up(sid))
    return asked


def test_a_websocket_command_and_an_api_call_ask_the_mesh_in_a_thread(mesh):
    answered = []

    async def app(scope, receive, send):
        answered.append(scope["path"])

    async def both():
        assert await forward.forward(_Page(), {"action": "load_session", "session_id": "s1"}) is False
        # A command that names no conversation needs no lookup.
        assert await forward.forward(_Page(), {"action": "list_projects"}) is False
        await RemoteMachineHttpProxyMiddleware(app)(
            {"type": "http", "method": "GET", "path": "/api/session/s2/activity/runs",
             "query_string": b"", "headers": [],
             "state": {"authority": owner_authority("owner/install/0123456789abcdef")}}, None, None)

    with loop_guard.watching() as reached:
        asyncio.run(both())
    assert set(mesh) == {"s1", "s2"} and answered == ["/api/session/s2/activity/runs"]
    assert [site for site in loop_guard.waits(reached) if site[1].endswith(" database")] == []


def test_without_a_mesh_no_thread_is_taken(monkeypatch):
    monkeypatch.setattr(mesh_bridge, "_known_unused", lambda: True)
    monkeypatch.setattr(anyio.to_thread, "run_sync", lambda *_a, **_k: pytest.fail("a thread for a lookup in memory"))
    assert asyncio.run(mesh_bridge.find_owner(lambda value, *, other: (value, other), 1, other=2)) == (1, 2)


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_the_lookup_takes_a_thread_on_either_loop(monkeypatch, backend):
    """The HTTP middleware is also run where asyncio is not the loop."""
    pytest.importorskip(backend)
    monkeypatch.setattr(mesh_bridge, "_known_unused", lambda: False)
    assert anyio.run(mesh_bridge.find_owner, threading.current_thread, backend=backend) is not threading.main_thread()
