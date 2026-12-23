"""A synchronous tool runs in a thread, and a thread cannot be cancelled.

So it has to hear that nobody waits for it any more, whoever ended the wait:
the task that made the call was cancelled, or a time limit ran out. Work a
tool started and left behind when it returned is not part of the call.
"""
from __future__ import annotations

import asyncio
import contextvars
import sys
import threading

import pytest

from openprogram import Agent
from openprogram.host._platform import command_shell
from openprogram.host._platform.processes import process_alive
from openprogram.host.cancellation import Cancelled, _current_cancel, cancel_scope, check_cancelled, on_cancel
from openprogram.models.providers.types import ToolCall
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.files.bash import bash
from openprogram.runtime.agent import methods
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.ptc import PTCToolBroker, run_ptc_code
from openprogram.runtime.tool_calls.call import GuardedToolCall
from openprogram.state.store import SessionNodeWriter, _store
from tests.support.waiting import wait_until

_PATIENCE = 10.0


class _Body:
    """The body of a tool that works until it is told to stop."""

    def __init__(self) -> None:
        self.began, self.woken, self.over = threading.Event(), threading.Event(), threading.Event()
        self.ended_by: str | None = None

    def __call__(self) -> str:
        end = on_cancel(self.woken.set)
        self.began.set()
        try:
            self.woken.wait(_PATIENCE)
            check_cancelled()
            self.ended_by = "itself"
        except Cancelled:
            self.ended_by = "the stop"
            raise
        finally:
            end()
            self.over.set()
        return "done"


def _call(tool) -> GuardedToolCall:
    return GuardedToolCall(tool, ToolCall(id="c1", name=tool.name, arguments={}))


async def _cancelled_once_it_works(body: _Body, call: GuardedToolCall, **options) -> None:
    await call.admit()
    task = asyncio.create_task(call.execute(**options))
    await asyncio.to_thread(body.began.wait, _PATIENCE)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.to_thread(body.over.wait, _PATIENCE)


def test_a_tool_hears_that_its_call_was_cancelled():
    body = _Body()

    @function(name="works", description="Works", register_globally=False)
    def works() -> str:
        """Work."""
        return body()

    asyncio.run(_cancelled_once_it_works(body, _call(works)))

    assert body.ended_by == "the stop"


def _program(body: _Body, **options):
    """The tool of a Program that does ``body``."""
    class Works(Agent):
        method_options = {"works": {"tool": True, "name": "works", "register_globally": False, **options}}

        def works(self) -> str:
            """Work."""
            return body()

    return Works().works._agent_tool


def test_a_program_with_a_thread_of_its_own_hears_it_too():
    """Code and the ``program`` tool run a Program off their event loop."""
    body = _Body()

    asyncio.run(_cancelled_once_it_works(body, _call(_program(body)), off_loop=True))

    assert body.ended_by == "the stop"


@pytest.mark.parametrize("limit", ["of the call", "of the tool"])
def test_a_tool_hears_that_its_time_is_up(limit):
    body = _Body()

    @function(name="works", description="Works", register_globally=False,
              **({"timeout": 0.2} if limit == "of the tool" else {}))
    def works() -> str:
        """Work."""
        return body()

    async def drive():
        call = _call(works)
        await call.admit()
        try:
            return await call.execute(timeout=0.2 if limit == "of the call" else None)
        except TimeoutError:
            return None
        finally:
            await asyncio.to_thread(body.over.wait, _PATIENCE)

    asyncio.run(drive())

    assert body.ended_by == "the stop"


def _code(code: str, tool, **options):
    return run_ptc_code(code, broker=PTCToolBroker({tool.name: tool}, allow_unscoped=True), **options)


def test_the_limit_of_code_holds_while_a_program_it_called_works():
    """A Program without a process of its own would hold the event loop that has to end the code."""
    body = _Body()

    result = asyncio.run(_code("await tools.call('works')", _program(body), timeout_s=1.0))

    assert "timed out" in result.error and body.ended_by == "the stop"


def test_a_command_the_code_did_not_wait_for_is_stopped_with_the_code(tmp_path):
    script, noted = tmp_path / "wait.py", tmp_path / "pid"
    script.write_text(f"import os, time\nopen({str(noted)!r}, 'w').write(str(os.getpid()))\ntime.sleep(15)\n",
                      encoding="utf-8")
    command = command_shell.resolve_shell(sandboxed=False).program_line([sys.executable, str(script)])

    async def drive():
        result = await _code(
            "import asyncio, os\n"
            f"asyncio.create_task(tools.call('bash', command={command!r}))\n"
            "while not (os.path.exists('pid') and os.path.getsize('pid')):\n"
            "    await asyncio.sleep(0.02)\n"
            "return 'over'", bash, timeout_s=10, cwd=str(tmp_path))
        pid = int(noted.read_text())
        return result.return_value, await asyncio.to_thread(wait_until, lambda: not process_alive(pid), timeout=5)

    assert asyncio.run(drive()) == ("over", True)


def test_the_record_of_a_program_out_of_time_says_so_whoever_writes_it(tmp_path):
    """Two do: the body, which hears the deadline at once, and the caller that stopped waiting for it."""
    db = SessionDB(tmp_path / "sessions-git")
    db.create_session("s", "main", title="t")
    body, stop = _Body(), threading.Event()
    body.woken.set()
    stop.set()
    store = _store.set(SessionNodeWriter(db, "s"))
    signal = _current_cancel.set(methods._ToolCancellation(None, 0.0))
    try:
        with cancel_scope(stop), pytest.raises(TimeoutError):
            _program(body, timeout=30.0)._python_callable()
    finally:
        _current_cancel.reset(signal)
        _store.reset(store)

    record = next(node for node in db.get_nodes("s") if node.is_code())
    assert (record.metadata["status"], record.output) == ("error", {"error": "function works timed out after 0.0s"})


def test_what_a_tool_left_running_when_it_returned_is_not_stopped():
    left = _Body()

    @function(name="starts", description="Starts", register_globally=False)
    def starts() -> str:
        """Start."""
        threading.Thread(target=contextvars.copy_context().run, args=(left,), daemon=True).start()
        return "started"

    async def drive():
        call = _call(starts)
        await call.admit()
        answer = asyncio.create_task(call.execute())
        await answer
        answer.cancel()

    asyncio.run(drive())
    assert left.began.wait(_PATIENCE)
    left.woken.set()
    left.over.wait(_PATIENCE)

    assert left.ended_by == "itself"
