"""A long call of a remote server: its task goes on at the server while the
connection comes and goes, and ends with the server's entry. The images of its
result reach the conversation."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.extensions.mcp import background, registry
from openprogram.extensions.mcp.config import load_configs, parse_entry, save_configs
from openprogram.host.processes import ProcessStore

_CEILING = 60


def _png() -> str:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


class _Remote:
    """An MCP server over HTTP on this computer; ``open`` is whether it lets anybody in."""

    def __init__(self, loop) -> None:
        import uvicorn
        from mcp import types
        from mcp.server.lowlevel import Server
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        self.open, self.finish = True, threading.Event()
        self.redirect_to = ""
        self.cancelled = threading.Event()
        server = Server("remote")
        tasks = server.experimental.enable_tasks()

        @server.list_tools()
        async def list_tools():
            return [types.Tool(name="long", inputSchema={"type": "object"},
                               execution=types.ToolExecution(taskSupport="required"))]

        @server.call_tool()
        async def call_tool(_name, _arguments):
            async def work(task):
                await task.update_status("drawing")
                while not self.finish.is_set():
                    if (await tasks.store.get_task(task.task.taskId)).status == "cancelled":
                        self.cancelled.set()
                        break
                    await asyncio.sleep(0.05)
                return types.CallToolResult(content=[
                    types.TextContent(type="text", text="drawn"),
                    types.ImageContent(type="image", data=_png(), mimeType="image/png")])

            return await server.request_context.experimental.run_task(work)

        manager = StreamableHTTPSessionManager(server)

        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                async with manager.run():
                    await receive()
                    await send({"type": "lifespan.startup.complete"})
                    await receive()
                await send({"type": "lifespan.shutdown.complete"})
            elif self.redirect_to:
                await send({"type": "http.response.start", "status": 307,
                            "headers": [(b"location", self.redirect_to.encode())]})
                await send({"type": "http.response.body", "body": b""})
            elif not self.open:
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b""})
            else:
                await manager.handle_request(scope, receive, send)

        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error",
                                                    timeout_graceful_shutdown=1))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        self.loop = loop

    def entry(self, **more):
        return parse_entry("art", {"type": "http", "url": f"http://127.0.0.1:{self.port}/mcp",
                                   "timeout_seconds": 10, **more})

    def run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(_CEILING)

    @staticmethod
    def begin():
        """Start the long tool from a turn; the id of its record."""
        from openprogram.programs._host.runtime import _registry

        moved = asyncio.run(_registry["art__long"].execute("call", {}, None, None))
        return moved.details["background_session"]


@pytest.fixture
def remote(tmp_path, monkeypatch):
    from openprogram.host._platform import asyncio as platform_asyncio

    state = tmp_path / ".openprogram"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(registry, "_clients", {})
    monkeypatch.setattr(registry, "_registered_tool_names", {})
    monkeypatch.setattr(registry, "_loaded", False)
    monkeypatch.setattr(background, "_current", None)
    monkeypatch.setattr(background, "_in_a_chat", lambda: True)
    monkeypatch.setattr(background, "_conversation_folder", lambda _session: tmp_path / "conversation")
    monkeypatch.setattr("openprogram.host.processes.current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(background, "TASK_WAIT_SECONDS", 0.3)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(platform_asyncio, "_worker_loop", loop)
    running = _Remote(loop)
    save_configs([running.entry()])
    try:
        running.run(registry.load_mcp_servers())
        assert registry.server_status()[0]["ready"], registry.server_status()
        yield running
    finally:
        running.finish.set()
        with contextlib.suppress(Exception):
            running.run(registry.shutdown_mcp_servers())
        running.server.should_exit = True
        running.thread.join(10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)


def _until(record_id, holds):
    store = ProcessStore()
    deadline = time.monotonic() + _CEILING
    while not holds(record := store.get(record_id)):
        assert time.monotonic() < deadline, record
        time.sleep(0.05)
    return record, store.output(record_id)


def _ended(record_id):
    return _until(record_id, lambda record: record["status"] != "running")


def test_a_task_is_followed_through_the_connection_after_a_restart(remote):
    record_id = remote.begin()
    remote.run(registry.restart_server("art"))
    remote.finish.set()
    record, output = _ended(record_id)
    assert (record["status"], record["exit_code"]) == ("exited", 0) and output.startswith("drawn\n")


def test_a_task_waits_for_a_server_that_lets_nobody_in(remote):
    record_id = remote.begin()
    remote.open = False
    remote.run(registry.restart_server("art"))
    record, _output = _until(record_id, lambda record: "waiting for" in (record.get("last_line") or ""))
    assert record["last_line"].endswith(" to art") and record["status"] == "running"
    remote.open = True
    remote.finish.set()
    remote.run(registry.restart_server("art"))
    record, output = _ended(record_id)
    assert record["exit_code"] == 0 and output.startswith("drawn\n")


def test_a_task_of_a_former_process_is_followed_once_the_server_lets_it_in(remote, monkeypatch):
    record_id = remote.begin()
    background.suspend()
    remote.run(registry.shutdown_mcp_servers())
    monkeypatch.setattr(background, "_current", None)
    monkeypatch.setattr(background, "_left_behind", lambda: [ProcessStore().get(record_id)])
    remote.open = False
    remote.run(registry.load_mcp_servers())
    _until(record_id, lambda record: "waiting for" in (record.get("last_line") or ""))
    remote.open = True
    remote.finish.set()
    remote.run(registry.restart_server("art"))
    assert _ended(record_id)[1].startswith("drawn\n")


@pytest.mark.parametrize("trouble", ["lets nobody in", "redirects"])
def test_a_failure_in_the_session_that_made_a_task_is_no_end_of_it_and_quotes_no_address(remote, trouble):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import traceback

    from openprogram.extensions.mcp.client import MCPClient, unreachable

    reached = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - the name the server calls
            reached.append(dict(self.headers))
            self.send_error(404)

        do_GET = do_POST  # noqa: N815

        def log_message(self, *_args):
            pass

    def entry():
        entry = remote.entry(headers={"Authorization": "Bearer HEADER-SECRET"})
        entry.url += "?sig=QUERY-SECRET"
        return entry

    async def follow():
        first, later = MCPClient(entry()), MCPClient(entry())
        await first.start()
        await later.start()
        try:
            created = await first.start_tool_task("long", {})

            async def then(_status, _message):
                if trouble == "redirects":
                    remote.redirect_to = f"http://127.0.0.1:{elsewhere.server_address[1]}/mcp"
                else:
                    remote.open = False

            with pytest.raises(Exception) as failure:
                await later.follow_task(created.taskId, on_status=then, unreachable_s=0.0, session_id=first.session_id)
            remote.open, remote.redirect_to = True, ""
            remote.finish.set()
            result = await later.follow_task(created.taskId, session_id=first.session_id)
            return failure.value, result
        finally:
            await first.stop()
            await later.stop()

    with ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere) as elsewhere:
        threading.Thread(target=elsewhere.serve_forever, daemon=True).start()
        try:
            failure, result = remote.run(follow())
        finally:
            elsewhere.shutdown()
    assert unreachable(failure), repr(failure)
    assert "SECRET" not in "".join(traceback.format_exception(failure))
    assert reached == [] and result.content[0].text == "drawn"


@pytest.mark.parametrize(("change", "said"), [
    ("remove", "removed"), ("switch off", "switched off"), ("move", "address")])
def test_a_task_ends_with_its_servers_entry(remote, change, said):
    record_id = remote.begin()
    began = time.monotonic()
    if change == "remove":
        remote.run(registry.remove_server("art"))
    elif change == "switch off":
        remote.run(registry.restart_server("art", new_cfg=remote.entry(enabled=False)))
    else:
        moved = remote.entry()
        moved.url += "?v=2"
        remote.run(registry.restart_server("art", new_cfg=moved))
    record, output = _ended(record_id)
    assert time.monotonic() - began < 30
    assert record["exit_code"] == 1 and said in output
    assert remote.cancelled.wait(10), "the server was told to stop"


def test_the_images_of_a_result_are_kept_shown_and_sent(remote):
    from openprogram.host.processes.store import public_record
    from openprogram.programs.tools.interaction.send_file import _result_images
    from openprogram.runtime.conversation.process_notices import _notice, _notice_images

    record_id = remote.begin()
    remote.finish.set()
    record, output = _ended(record_id)
    (image,) = record["images"]
    assert image["mime"] == "image/png" and Path(image["path"]).read_bytes() == base64.b64decode(_png())
    assert image["path"] in output and image["path"] in _notice(record, ProcessStore())
    assert public_record(record)["images"] == [image]
    (attached,) = _notice_images(record)
    assert (attached["type"], attached["path"]) == ("image", image["path"]) and attached["data"]
    (shown,) = _result_images(SimpleNamespace(source="process_exit", attachments=[attached]))
    assert shown["path"] == image["path"] and shown["name"] == "image1.png"
    assert _result_images(SimpleNamespace(source="web", attachments=[attached])) == []
    Path(image["path"]).unlink()
    assert _notice_images(record) == []


def test_the_configuration_was_not_changed_by_any_of_it(remote):
    assert [cfg.name for cfg in load_configs()] == ["art"]
