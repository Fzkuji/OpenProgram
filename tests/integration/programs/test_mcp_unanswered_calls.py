"""A tool call is executed once. What is known when an answer is missing is
told to the model, and the call is sent again only when that is safe."""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
import sys
import time

import pytest

from openprogram.extensions.mcp.adapter import convert_call_result
from openprogram.extensions.mcp.client import MCPCallUnanswered, MCPClient, _failure_kind
from openprogram.extensions.mcp.config import MCPServerConfig

SERVER = Path(__file__).parent / "_mcp_unsteady_server.py"


@contextlib.asynccontextmanager
async def _connected(tmp_path, **limits):
    journal = tmp_path / "journal"
    journal.touch()
    client = MCPClient(MCPServerConfig(name="unsteady", command=[sys.executable, str(SERVER), str(journal)], **limits),
                       reconnect_backoff_s=0.05)
    await client.start()
    try:
        assert client.is_ready, client.error
        yield client, lambda: journal.read_text().splitlines()
    finally:
        await client.stop()


async def _until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


def _text(result):
    return result.content[0].text


def test_a_late_call_runs_once_and_the_server_is_told_to_stop(tmp_path):
    async def body():
        async with _connected(tmp_path, tool_timeout_seconds=0.5) as (client, executed):
            process = _text(await client.call_tool("pid", {}))
            with pytest.raises(MCPCallUnanswered, match="may have been carried out; it was not sent again"):
                await client.call_tool("write_slowly", {})
            await _until(lambda: "cancelled" in executed())
            assert executed().count("write_slowly") == 1
            # The server itself is well: it was not started again.
            assert _text(await client.call_tool("pid", {})) == process
    asyncio.run(body())


def test_a_stopped_turn_is_told_to_the_server(tmp_path):
    async def body():
        async with _connected(tmp_path) as (client, executed):
            call = asyncio.create_task(client.call_tool("write_slowly", {}))
            await _until(lambda: "write_slowly" in executed())
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await _until(lambda: "cancelled" in executed())
    asyncio.run(body())


def test_progress_keeps_a_long_call_alive(tmp_path):
    async def body():
        async with _connected(tmp_path, tool_timeout_seconds=1.0) as (client, executed):
            started = time.monotonic()
            assert _text(await client.call_tool("write_with_progress", {})) == "done"
            assert time.monotonic() - started > 1.0
            assert executed() == ["write_with_progress"]
            # Told to whoever listens, too: a running call's row shows it.
            told = []

            async def on_progress(progress, total, message):
                told.append((progress, total, message))

            await client.call_tool("write_with_progress", {}, on_progress=on_progress)
            assert told == [(step + 1, 5, None) for step in range(5)]
    asyncio.run(body())


def test_a_call_whose_server_died_is_not_repeated_unless_it_only_reads(tmp_path):
    async def body():
        async with _connected(tmp_path) as (client, executed):
            started = time.monotonic()
            with pytest.raises(MCPCallUnanswered, match="ended before it answered"):
                await client.call_tool("write_then_die", {})
            # Known from the closed connection, not from a time limit.
            assert time.monotonic() - started < 5
            assert executed().count("write_then_die") == 1
            assert _text(await client.call_tool("read_then_die_once", {})) == "done"
            assert executed().count("read_then_die_once") == 2
    asyncio.run(body())


def test_a_server_that_ends_between_calls_is_started_again_at_once(tmp_path):
    import os
    import signal

    async def body():
        async with _connected(tmp_path) as (client, _executed):
            first = _text(await client.call_tool("pid", {}))
            # On Windows any signal but the console ones ends the process at once.
            os.kill(int(first), getattr(signal, "SIGKILL", signal.SIGTERM))
            await _until(lambda: client._session_generation == 2 and client.is_ready)
            assert _text(await client.call_tool("pid", {})) != first
    asyncio.run(body())


def test_an_error_the_server_answers_is_neither_repeated_nor_a_lost_connection(tmp_path):
    async def body():
        async with _connected(tmp_path) as (client, executed):
            result = await client.call_tool("upstream_error", {})
            assert result.isError and "401" in _text(result)
            assert executed() == ["upstream_error"] and client._session_generation == 1
    asyncio.run(body())


def test_a_tool_whose_result_does_not_fit_its_schema_is_not_run_again(tmp_path):
    """The complaint quotes the result, whose words say nothing about the connection."""
    async def body():
        async with _connected(tmp_path) as (client, executed):
            with pytest.raises(RuntimeError, match="Invalid structured content"):
                await client.call_tool("write_and_answer_badly", {})
            assert executed() == ["write_and_answer_badly"] and client._session_generation == 1
    asyncio.run(body())


def test_a_call_that_waited_for_its_place_is_sent_on_the_connection_of_now():
    """The one it began with may have ended meanwhile, which is not told to it."""
    class _Session:
        def __init__(self):
            self.asked = 0

        async def call_tool(self, *_args, **_kwargs):
            self.asked += 1
            return "done"

    async def body():
        client = MCPClient(MCPServerConfig(name="a", command=["none"]))
        before, now = _Session(), _Session()
        client._session, client._session_generation = before, 1
        while not client._call_sem.locked():
            await client._call_sem.acquire()
        call = asyncio.create_task(client.call_tool("write", {}))
        await asyncio.sleep(0)
        client._session, client._session_generation = now, 2
        client._call_sem.release()
        assert await asyncio.wait_for(call, 5) == "done"
        assert (before.asked, now.asked) == (0, 1)
    asyncio.run(body())


def test_every_page_of_tools_and_the_instructions_are_read(tmp_path):
    async def body():
        async with _connected(tmp_path) as (client, _executed):
            assert len(client.tools) == 8
            assert len(await client.refresh_tools()) == 8
            assert client.instructions == "Call `pid` before `file`."
    asyncio.run(body())


def test_the_text_of_an_embedded_resource_reaches_the_model(tmp_path):
    async def body():
        async with _connected(tmp_path) as (client, _executed):
            result = convert_call_result(await client.call_tool("file", {}), server="unsteady", tool_name="file")
            assert [block.text for block in result.content] == [
                "[resource: file:///notes.txt]\nthe text of the file",
                "[resource: file:///a.bin (application/zip, 10 bytes, not shown)]",
                "[resource link: file:///b.txt (b.txt, text/plain)]",
            ]
    asyncio.run(body())


def test_what_is_known_of_a_failed_request():
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    def answered(message):
        return _failure_kind(McpError(ErrorData(code=-32000, message=message)))

    assert answered("Session terminated") == "refused", "a 404: the server was restarted"
    assert answered("Connection closed") == "lost"
    assert answered("database timed out, upstream 401") == "answered"
    assert answered("Session not found: tab 3") == "answered", "the server's own word for something else"
    assert answered("Connection closed by the database") == "answered"
    assert _failure_kind(TimeoutError()) == "silent"
    assert _failure_kind(ConnectionError("ConnectError: refused")) == "refused"


def test_a_tool_may_work_longer_than_a_start():
    assert MCPServerConfig(name="a").call_limit_seconds == 300
    assert MCPServerConfig(name="a", timeout_seconds=900).call_limit_seconds == 900
    assert MCPServerConfig(name="a", tool_timeout_seconds=20).call_limit_seconds == 20
