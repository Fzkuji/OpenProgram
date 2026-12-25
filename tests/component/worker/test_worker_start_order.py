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
import json
import threading

import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server import server  # noqa: F401 - loads the dispatch module in order
from openprogram.interfaces.server.server_runtime import first_page, websocket_dispatch
from openprogram.operations.worker import runner, services_ready
from tests.support.owner_client import OWNER_SCOPE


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


def test_the_job_runner_starts_after_the_first_page():
    """Its start reads every conversation that ran a Job; with no page it waits briefly."""
    source = inspect.getsource(runner._after_bind)
    assert source.index("initialize_provider_runtime()") < source.index("first_page.wait(") < source.index("get_runner()")
    assert first_page.SERVICES_UNOPENED_SECONDS + first_page.SERVICES_SETTLE_SECONDS <= first_page.UNOPENED_SECONDS


def test_the_folder_line_of_the_first_page_needs_no_service():
    assert "git_folder_status" in first_page.BEFORE_SERVICES


class _FakeWS:
    scope = OWNER_SCOPE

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


class _Page:
    """One connection's socket: what the page sends, and what it is sent."""

    client = None

    def __init__(self):
        self.scope = {"state": dict(OWNER_SCOPE["state"])}
        self.headers: dict = {}
        self.sent: list[str] = []
        self.frames: asyncio.Queue = asyncio.Queue()

    async def accept(self, *args, **kwargs):
        pass

    async def send_text(self, text):
        self.sent.append(json.loads(text)["type"])

    async def receive_text(self):
        frame = await self.frames.get()
        if frame is None:
            raise WebSocketDisconnect(1000)
        return json.dumps(frame)

    def send(self, *actions):
        for action in actions:
            self.frames.put_nowait({"action": action} if isinstance(action, str) else action)


async def _until(condition, seconds=5.0):
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "not reached in time"
        await asyncio.sleep(0.005)


@pytest.fixture
def page_socket(monkeypatch):
    """The real connection handler with recorded actions; ``scenario(page, handled)`` drives it."""
    handled: list[str] = []
    running: list[str] = []

    def record(name):
        async def handler(ws, cmd):
            assert not running, f"{name} ran beside {running}"
            running.append(name)
            await asyncio.sleep(0.01)
            running.remove(name)
            handled.append(name)
        return handler

    for name in ("probe_first", "probe_second", "changes_since", "list_sessions", "load_session"):
        monkeypatch.setitem(server.WS_ACTIONS, name, record(name))
    monkeypatch.setattr(
        "openprogram.operations.self_update.verification.ui_checks.permits_ws_command",
        lambda ws, cmd: True)
    monkeypatch.setattr(server, "_get_provider_info", lambda: {})
    monkeypatch.setattr(server, "_discover_functions", lambda: [])
    first_page.reset()

    def run(scenario):
        async def main():
            page = _Page()
            connection = asyncio.ensure_future(websocket_dispatch._websocket_handler(page))
            try:
                await scenario(page, handled)
            finally:
                page.send(None)
                await asyncio.wait_for(connection, 5)

        try:
            asyncio.run(main())
        finally:
            services_ready.mark_ready()
            first_page.reset()

    return run


def test_a_frame_that_needs_the_services_does_not_hold_the_first_page(page_socket):
    """The page's list and conversation waited 4 to 6 s behind one it had sent before them."""
    async def scenario(page, handled):
        services_ready.begin()
        page.send("probe_first", "list_sessions", "probe_second", "load_session")
        await _until(lambda: "load_session" in handled)
        assert handled == ["list_sessions", "load_session"]
        services_ready.mark_ready()
        await _until(lambda: len(handled) == 4)
        assert handled[2:] == ["probe_first", "probe_second"], "the frames that waited keep their order"

    page_socket(scenario)


def test_frames_after_the_services_are_up_stay_behind_the_ones_that_waited(page_socket):
    async def scenario(page, handled):
        services_ready.begin()
        page.send("probe_first", "probe_second")
        await asyncio.sleep(0.05)
        assert handled == []
        services_ready.mark_ready()
        page.send("list_sessions")
        await _until(lambda: len(handled) == 3)
        assert handled == ["probe_first", "probe_second", "list_sessions"]

    page_socket(scenario)


def test_a_frame_that_waited_still_runs_when_its_page_leaves(page_socket):
    """A message sent before the services are up is not lost with the window."""
    seen = []

    async def scenario(page, handled):
        seen.append(handled)
        services_ready.begin()
        page.send("probe_first", None)
        await asyncio.sleep(0.05)
        assert handled == []
        services_ready.mark_ready()

    page_socket(scenario)
    assert seen[0] == ["probe_first"]


def test_a_page_is_answered_before_the_functions_are_known(page_socket, monkeypatch):
    """The first function list of a start imports every Program (0.5 to 1.7 s)."""
    known = threading.Event()
    asked = threading.Event()
    monkeypatch.setattr(server, "_discover_functions", lambda: asked.set() or known.wait(5) or [])

    async def scenario(page, handled):
        try:
            page.send("list_sessions")
            await _until(lambda: "list_sessions" in handled)
            assert "functions_list" not in page.sent
            assert not asked.is_set(), "not even begun before the first page has its list"
            first_page.mark()
            await _until(asked.is_set)
            page.send("load_session")
            await _until(lambda: "load_session" in handled)
        finally:
            known.set()
        await _until(lambda: "functions_list" in page.sent)
        assert page.sent[0] == "worker_capabilities"

    page_socket(scenario)


def test_what_a_page_asks_as_it_opens_needs_no_service():
    assert {"changes_since", "mark_session_read", "session_worktrees",
            "get_session_glance"} <= first_page.BEFORE_SERVICES


def test_a_process_that_never_begins_is_ready():
    assert services_ready.is_ready()
    assert asyncio.run(services_ready.ready(timeout=0.01)) is True


def test_the_first_frames_of_a_page_are_answered_without_the_programs():
    """``changes_since`` is sent before the conversation list and shares a module
    with the window's registration; importing it loaded every Program first."""
    import subprocess
    import sys

    from openprogram.interfaces.server.server_runtime.websocket_dispatch import _is_concurrent_command

    code = (
        "import openprogram.runtime.lower_layers\n"
        "from openprogram.host import runtime_facts\n"
        "def refuse():\n"
        "    raise SystemExit('the Programs were loaded')\n"
        "runtime_facts.register(load_programs=refuse)\n"
        "import openprogram.interfaces.server.websocket_actions.interface\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
    assert _is_concurrent_command("framework_interface_register", {}), "the list waits for what stands before it"
