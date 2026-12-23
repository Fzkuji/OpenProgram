"""Long MCP tool calls go on in the background of their conversation.

As in Claude Code, a call the server runs as a task (MCP ``tasks``) is handed
to the background after a few seconds and any other call after two minutes;
the agent keeps working and gets the result when the call ends.

A call in the background is a record among the conversation's managed processes
(``host/processes/store.py``), so everything that knows a background command
knows it as well: the Running panel lists it with its progress and a Stop
button, ``write_stdin`` waits for it, and its end starts a notice turn
(``runtime/conversation/process_notices.py``). This process is the supervisor
of these records: it answers their doorbell and carries out a stop.

A task of a remote server goes on when OpenProgram ends. Its record keeps the
task's id, and :func:`resume` follows it again at the next start. Any other
call ended with the connection, which its record then says.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import os
import selectors
import threading
import time
from typing import Any, Optional

from openprogram.host._platform.asyncio import worker_loop

from .progress import ProgressUpdates, progress_line

_log = logging.getLogger(__name__)

#: How long a turn waits for a call the server runs as a task.
TASK_WAIT_SECONDS = 5.0
#: How long it waits for any other call.
CALL_WAIT_SECONDS = 120.0
#: The least time between two progress lines written to a record.
_RECORD_PROGRESS_SECONDS = 2.0
_MAX_ARGUMENTS = 2000

#: ``kind`` of these records in the process store.
RECORD_KIND = "mcp"


class Moved:
    """The call goes on in the background as ``session_id``."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id


class _Call:
    """One tool call, carried out on the loop of its server's connection."""

    def __init__(self, client: Any, tool_name: str, loop: asyncio.AbstractEventLoop, *,
                 title: str = "", updates: ProgressUpdates | None = None) -> None:
        self.client = client
        self.tool_name = tool_name
        self.title = title
        self.loop = loop
        self.task_id: Optional[str] = None
        self.record_id: Optional[str] = None
        self.future: concurrent.futures.Future
        self._updates = updates
        self._caller = asyncio.get_running_loop()
        self._recorded_at = 0.0

    def start(self, arguments: dict | None, *, as_task: bool) -> None:
        async def carry_out():
            if as_task:
                return await self.client.call_tool_task(
                    self.tool_name, arguments, timeout_s=float("inf"),
                    on_created=self._created, on_status=self._status)
            return await self.client.call_tool(self.tool_name, arguments, on_progress=self._heard)

        self.future = asyncio.run_coroutine_threadsafe(carry_out(), self.loop)

    def follow(self, task_id: str) -> None:
        self.task_id = task_id
        self.future = asyncio.run_coroutine_threadsafe(
            self.client.follow_task(task_id, on_status=self._status), self.loop)

    def give_up(self) -> None:
        """Stop waiting, and tell the server to stop working."""
        self.future.cancel()
        if self.task_id is not None and self.loop.is_running():
            asyncio.run_coroutine_threadsafe(self._cancel_task(), self.loop)

    async def _cancel_task(self) -> None:
        try:
            await self.client.cancel_task(self.task_id)
        except Exception:  # noqa: BLE001 - it may have ended meanwhile, or cannot be cancelled
            _log.info("MCP task %s was not cancelled", self.task_id, exc_info=True)

    def _created(self, task_id: str) -> None:
        self.task_id = task_id
        if self.record_id is not None:
            # Moved before the server had answered: the record learns the id now.
            threading.Thread(target=_supervisor().note_task, args=(self,), daemon=True).start()

    async def _status(self, _status: str, message: str | None) -> None:
        if message:
            await self._heard(0, None, message)

    async def _heard(self, progress: float, total: float | None, message: str | None) -> None:
        if self.record_id is None:
            if self._updates is not None and self._caller.is_running():
                asyncio.run_coroutine_threadsafe(self._updates.heard(progress, total, message), self._caller)
            return
        now = time.monotonic()
        if now - self._recorded_at < _RECORD_PROGRESS_SECONDS:
            return
        self._recorded_at = now
        await asyncio.to_thread(_supervisor().progress, self.record_id, progress, total, message)


async def call(client: Any, tool: Any, arguments: dict | None, updates: ProgressUpdates | None) -> Any:
    """The result of the call, or :class:`Moved` when it outlasts the turn's wait."""
    loop = getattr(client, "_loop", None)
    if loop is None or loop is not worker_loop():
        # Outside the Worker nobody would deliver a later result.
        return await (client.call_tool(tool.name, arguments, on_progress=updates.heard) if updates
                      else client.call_tool(tool.name, arguments))
    as_task = bool(client.task_support(tool))
    running = _Call(client, tool.name, loop, title=str(getattr(tool, "title", None) or ""), updates=updates)
    running.start(arguments, as_task=as_task)
    answer = asyncio.wrap_future(running.future)
    # A call that fails once nobody waits here any more is told by its record.
    answer.add_done_callback(lambda done: done.cancelled() or done.exception())
    try:
        await asyncio.wait({answer}, timeout=TASK_WAIT_SECONDS if as_task else CALL_WAIT_SECONDS)
        if not answer.done() and await asyncio.to_thread(_in_a_chat):
            return Moved(await asyncio.to_thread(_supervisor().take, running, arguments))
        return await answer
    except asyncio.CancelledError:
        running.give_up()
        raise


def _in_a_chat() -> bool:
    """Whether this call belongs to a conversation's own turn. A sub-agent's
    run ends with its turn, so it waits for its calls."""
    from openprogram.runtime.execution import default_store
    from openprogram.state.facts import execution as execution_facts

    session_id, execution_id = execution_facts.current_session_id(), execution_facts.current_execution_id()
    if not session_id or not execution_id:
        return False
    payload = default_store().get_agent_turn_input(execution_id)
    return bool(payload) and payload.get("kind") == "chat"


class _Supervisor:
    """This process as the supervisor of the calls it runs in the background."""

    def __init__(self) -> None:
        from openprogram.host.processes import ProcessStore
        from openprogram.host.processes.channel import Doorbell

        self.store = ProcessStore()
        self._bell = Doorbell()
        self._calls: dict[str, _Call] = {}
        self._lock = threading.Lock()
        self._follows: set[concurrent.futures.Future] = set()
        threading.Thread(target=self._serve, daemon=True, name="mcp-background-calls").start()

    def _identity(self) -> dict[str, Any]:
        from openprogram.host.processes.store import process_identity

        pid = os.getpid()
        return {"supervisor_pid": pid, "supervisor_start": process_identity(pid),
                "notify_port": self._bell.port, "notify_token": self._bell.token}

    def take(self, running: _Call, arguments: dict | None) -> str:
        """Record ``running`` as background work of the conversation whose turn asks."""
        from openprogram.host.processes import current_owner

        from .adapter import namespace_tool_name

        session_id, execution_id, tool_call_id = current_owner()
        server = running.client.config.name
        shown = json.dumps(arguments or {}, ensure_ascii=False, default=str)
        record = self.store.create(
            session_id=session_id, execution_id=execution_id, tool_call_id=tool_call_id, cwd=None, backend_id="mcp",
            command=f"{namespace_tool_name(server, running.tool_name)} {shown[:_MAX_ARGUMENTS]}")
        self._follow(record["id"], running, title=f"{running.title or running.tool_name} ({server})"[:120],
                     kind=RECORD_KIND, mcp={"server": server, "tool": running.tool_name, "task_id": running.task_id})
        return record["id"]

    def take_over(self, record: dict, running: _Call) -> None:
        """Supervise a record a former process left."""
        self._follow(record["id"], running, lost_at=None)

    def _follow(self, record_id: str, running: _Call, **fields: Any) -> None:
        self.store.update(record_id, status="running", background=True, **self._identity(), **fields)
        with self._lock:
            self._calls[record_id] = running
        running.record_id = record_id
        follow = asyncio.run_coroutine_threadsafe(self._until_its_end(record_id, running), running.loop)
        self._follows.add(follow)
        follow.add_done_callback(self._follows.discard)

    async def _until_its_end(self, record_id: str, running: _Call) -> None:
        from .adapter import convert_call_result

        # A call no turn waits for leaves its place to the server's other calls.
        places = getattr(running.client, "_call_sem", None) if running.task_id is None else None
        if places is not None:
            places.release()
        status, code, text = "exited", 0, ""
        try:
            result = await asyncio.wrap_future(running.future)
            converted = convert_call_result(result, server=running.client.config.name, tool_name=running.tool_name)
            code = 1 if converted.is_error else 0
            text = "\n".join(_block_text(block) for block in converted.content)
        except asyncio.CancelledError:
            if not running.future.cancelled():
                raise  # this loop ends
            status, code = "stopped", None
        except Exception as exc:  # noqa: BLE001 - the failure is the call's answer
            code, text = 1, f"[mcp error] {type(exc).__name__}: {exc}"
        await asyncio.to_thread(self._end, record_id, status, code, text)
        if places is not None:
            await places.acquire()

    def note_task(self, running: _Call) -> None:
        try:
            record = self.store.get(running.record_id)
            if record is not None:
                self.store.update(running.record_id, mcp={**record["mcp"], "task_id": running.task_id})
        except Exception:  # noqa: BLE001 - only a restart would have used it
            _log.warning("the task of background call %s was not recorded", running.record_id, exc_info=True)

    def progress(self, record_id: str, progress: float, total: float | None, message: str | None) -> None:
        try:
            self.store.update(record_id, last_line=progress_line(progress, total, message), progress={
                "source": "counter", "state": "normal", "current": progress, "total": total,
                "updated_at": time.time()} if total else None)
        except Exception:  # noqa: BLE001 - the row is a view of the call
            _log.debug("progress of background call %s not recorded", record_id, exc_info=True)

    def _end(self, record_id: str, status: str, code: int | None, text: str) -> None:
        """Write how the call ended; whoever comes first does."""
        with self._lock:
            if self._calls.pop(record_id, None) is None:
                return
        try:
            end_record(self.store, record_id, status, code, text)
        except KeyError:
            pass  # the record was removed
        self._bell.ring()

    def _serve(self) -> None:
        """Answer the doorbell: a stop asked for in the App or by the agent."""
        with selectors.DefaultSelector() as selector:
            self._bell.register(selector)
            while True:
                try:
                    asked = [self._bell.handle(key.fileobj) for key, _ in selector.select()]
                    if any(asked):
                        self._carry_out_commands()
                except Exception:  # noqa: BLE001 - the next ring looks again
                    _log.warning("a command for a background MCP call was not carried out", exc_info=True)
                    time.sleep(0.2)

    def _carry_out_commands(self) -> None:
        with self._lock:
            calls = dict(self._calls)
        for record_id, running in calls.items():
            for command in self.store.commands(record_id):
                if command["kind"] in ("stop", "interrupt"):
                    self._end(record_id, "stopped", None, "")
                    running.give_up()
                    self.store.acknowledge(command["id"])
                else:
                    self.store.acknowledge(command["id"], "an MCP tool call takes no input")
        self._bell.ring()

    def leave_tasks(self) -> None:
        """Let go of the tasks that go on without this process; their records stay."""
        with self._lock:
            left = [key for key, running in self._calls.items()
                    if running.task_id is not None and running.client.config.is_remote]
            calls = [self._calls.pop(key) for key in left]
        for running in calls:
            running.future.cancel()


def end_record(store: Any, record_id: str, status: str, code: int | None, text: str) -> None:
    if text:
        store.append_output(record_id, text.encode("utf-8", "replace") + b"\n")
    store.update(record_id, status=status, exit_code=code, ended_at=time.time(), progress=None)


def _block_text(block: Any) -> str:
    text = getattr(block, "text", None)
    if isinstance(text, str):
        return text
    return f"[{getattr(block, 'type', 'content')}: {getattr(block, 'mime_type', '')}, not shown]"


_current: _Supervisor | None = None
_current_lock = threading.Lock()


def _supervisor() -> _Supervisor:
    global _current
    with _current_lock:
        if _current is None:
            _current = _Supervisor()
        return _current


def suspend() -> None:
    """OpenProgram ends: tasks of remote servers go on without it."""
    if _current is not None:
        _current.leave_tasks()


def _left_behind() -> list[dict]:
    """The records of calls whose process ended before them."""
    from openprogram.host.processes import ProcessStore
    from openprogram.host.processes.record_changes import supervisor_runs
    from openprogram.host.processes.store import ACTIVE, uses_postgres
    from openprogram.state.paths import get_state_dir

    if not uses_postgres() and not (get_state_dir() / "processes.db").exists():
        return []
    return [record for record in ProcessStore().list()
            if record.get("kind") == RECORD_KIND and record["status"] in ACTIVE and not supervisor_runs(record)]


async def resume(get_client: Any) -> None:
    """Follow the tasks a former process left on remote servers; its other calls ended with it."""
    from .client import available

    for record in await asyncio.to_thread(_left_behind):
        about = record.get("mcp") or {}
        client = get_client(about.get("server"))
        if about.get("task_id") and client is not None and client.config.is_remote and available(client):
            running = _Call(client, about["tool"], asyncio.get_running_loop())
            running.follow(about["task_id"])
            try:
                await asyncio.to_thread(_supervisor().take_over, record, running)
            except KeyError:  # its conversation was deleted meanwhile
                running.give_up()
            continue
        from openprogram.host.processes import ProcessStore
        with contextlib.suppress(KeyError):
            await asyncio.to_thread(
                end_record, ProcessStore(), record["id"], "exited", 1,
                "OpenProgram ended while this call ran. Whether the server finished it is not known.")


__all__ = ["CALL_WAIT_SECONDS", "Moved", "RECORD_KIND", "TASK_WAIT_SECONDS", "call", "resume", "suspend"]
