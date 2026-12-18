"""The port answers before the services a first page does not need; requests needing them wait.

``runner._before_bind`` is all that runs between taking the profile and
binding; the provider runtime, the channels' links and the Job runner start in
``runner._after_bind`` once the port answers. WebSocket actions other than the
first page's wait for ``services_ready`` until then.
"""
from __future__ import annotations

import ast
import asyncio
import inspect

from openprogram.interfaces.server import server  # noqa: F401 - loads the dispatch module in order
from openprogram.interfaces.server.server_runtime import first_page
from openprogram.operations.worker import runner, services_ready


def _names(function) -> set[str]:
    """Every name, attribute and imported module a function's body mentions."""
    tree = ast.parse(inspect.getsource(function))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


AFTER_BIND = {"initialize_provider_runtime", "get_runner", "get_job_runner",
              "openprogram.interfaces.channels", "openprogram.interfaces.speech",
              "openprogram.programs._host.watcher"}


def test_nothing_started_after_the_bind_runs_before_it():
    assert not _names(runner._before_bind) & AFTER_BIND


def test_the_worker_binds_between_the_two():
    source = inspect.getsource(runner.run_foreground)
    order = [source.index(text) for text in (
        "_before_bind()", "services_ready.begin()", "start_web(port=port", "wait_for_server_ready(",
        "_after_bind()", "channels.start_watcher()")]
    assert order == sorted(order)
    assert not _names(runner.run_foreground) & {"initialize_provider_runtime", "openprogram.programs._host.watcher"}
    assert {"initialize_provider_runtime", "get_runner"} <= _names(runner._after_bind)


def test_the_programs_watcher_starts_after_the_first_page():
    source = inspect.getsource(runner._start_programs_watcher)
    assert source.index("first_page.wait(") < source.index("openprogram.programs._host.watcher")


class _FakeWS:
    scope: dict = {"state": {}}

    async def send_text(self, text):  # pragma: no cover - not reached
        raise AssertionError(text)


def test_actions_wait_for_the_services_and_the_first_page_does_not(monkeypatch):
    handled = []

    async def handler(ws, cmd):
        handled.append(cmd["action"])

    monkeypatch.setitem(server.WS_ACTIONS, "probe_needs_services", handler)
    monkeypatch.setitem(server.WS_ACTIONS, "list_sessions", handler)
    monkeypatch.setattr(
        "openprogram.operations.self_update.verification.ui_checks.permits_ws_command",
        lambda ws, cmd: True)
    assert "probe_needs_services" not in first_page.BEFORE_SERVICES

    async def scenario():
        services_ready.begin()
        waiting = asyncio.ensure_future(server._handle_ws_command(_FakeWS(), {"action": "probe_needs_services"}))
        await server._handle_ws_command(_FakeWS(), {"action": "list_sessions"})
        await asyncio.sleep(0.05)
        assert handled == ["list_sessions"]
        assert not waiting.done()
        services_ready.mark_ready()
        await asyncio.wait_for(waiting, 2)
        assert handled == ["list_sessions", "probe_needs_services"]

    try:
        asyncio.run(scenario())
    finally:
        services_ready.mark_ready()


def test_a_process_that_never_begins_is_ready():
    assert services_ready.is_ready()
    assert asyncio.run(services_ready.ready(timeout=0.01)) is True
