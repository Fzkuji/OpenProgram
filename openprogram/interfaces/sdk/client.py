"""The asynchronous client: conversations, turns and Program runs on a Worker.

Everything goes through the Worker's public protocol, the one the Web UI,
the TUI and ``openprogram --print`` use: the ``chat`` command and its
frames, ``execution.command`` for stops and answers, ``question.asked`` for
approvals and questions, ``list_sessions``, ``load_session`` and
``list_agents`` on the socket, ``/api/models/enabled``, ``/api/model`` and
``/api/function/<name>`` over HTTP. A turn runs on the Worker, lands in its
session store and shows live in every open window; this process only sends
and relays.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any, AsyncIterator, Callable, Sequence

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk.connection import Connection, Endpoint, client_identity, resolve_endpoint
from openprogram.interfaces.sdk.middleware import (
    MiddlewareChain,
    PartialObjectStreamParser,
    SDKMiddleware,
    normalize_response_format,
    parse_structured_output,
)
from openprogram.interfaces.sdk.errors import (
    CommandRejected,
    ConnectionLost,
    OpenProgramError,
    ProgramFailed,
    ProgramNotFound,
    RequestError,
    TurnFailed,
    TurnRefused,
)

_STOPPING = frozenset({"cancelling", "cancelled"})
_TERMINAL = frozenset({"completed", "failed", "cancelled"})
# A turn whose execution ended without its closing frame (a stop that cut
# it before the reply was written) ends this long after the status says so.
_END_GRACE_S = 1.0
_COMMAND_TIMEOUT_S = 30.0

#: The approval answer the Worker takes for "approve".
_APPROVE = "approve"


def _new_session_id() -> str:
    return "local_" + uuid.uuid4().hex[:10]


def _data(frame: dict) -> dict:
    data = frame.get("data")
    return data if isinstance(data, dict) else {}


class _Follower:
    """What a turn and a Program run share: following one execution's frames,
    turning them into events, answering its waits and stopping it."""

    _connection: Connection
    session_id: str

    def _setup(self) -> None:
        self.execution_id: str | None = None
        self.status: str | None = None
        self._version: int | None = None
        self._events: asyncio.Queue = asyncio.Queue()
        self._done = asyncio.get_running_loop().create_future()
        self._task: asyncio.Task | None = None
        self._end_timer: asyncio.TimerHandle | None = None

    # -- the event stream ----------------------------------------------------

    def _emit(self, event: ev.Event) -> None:
        self._events.put_nowait(event)

    def _finish(self, outcome: Any) -> None:
        """End with a result, or with the exception ``outcome`` is."""
        if self._done.done():
            return
        if self._end_timer is not None:
            self._end_timer.cancel()
        if isinstance(outcome, BaseException):
            self._done.set_exception(outcome)
        else:
            self._done.set_result(outcome)
        self._events.put_nowait(None)

    def __aiter__(self) -> AsyncIterator[ev.Event]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[ev.Event]:
        while True:
            item = await self._events.get()
            if item is None:
                self._events.put_nowait(None)
                return
            yield item

    async def _wait(self) -> Any:
        return await asyncio.shield(self._done)

    def _observe(self, frame: dict) -> None:
        execution = frame.get("execution") or _data(frame).get("execution")
        if not isinstance(execution, dict) or execution.get("execution_id") != self.execution_id:
            return
        version = execution.get("status_version")
        if type(version) is not int or (self._version is not None and version < self._version):
            return
        self._version = version
        status = str(execution.get("status") or "")
        if status and status != self.status:
            self.status = status
            self._emit(ev.StatusChanged(self.session_id, execution, status=status,
                                        reason=execution.get("reason_code")))
            if status in ("cancelled", "failed"):
                self._end_soon(status, execution.get("reason_code"))

    def _end_soon(self, status: str, reason: str | None) -> None:
        if self._end_timer is None:
            loop = asyncio.get_running_loop()
            self._end_timer = loop.call_later(_END_GRACE_S, self._ended_by_status, status, reason)

    def _ended_by_status(self, status: str, reason: str | None) -> None:
        raise NotImplementedError

    def _waiting(self, data: dict) -> bool:
        """Emit the approval or question a ``question.asked`` frame opens for this execution."""
        if not self.execution_id or data.get("execution_id") != self.execution_id:
            return False
        self._emit(ev.waiting_event(data, self._answer_wait))
        return True

    # -- commands ------------------------------------------------------------

    async def _command(self, action: str, payload: dict, *, expected_version: int | None = None) -> dict:
        """Send one ``execution.command`` and wait for the Worker's verdict on it.

        ``expected_version`` is the execution version the command was decided
        at: a wait's own (``question.asked``), else the last one seen.
        """
        if expected_version is None:
            expected_version = self._version if type(self._version) is int else 0
        command_id = f"sdk-{uuid.uuid4().hex}"

        def answers(frame: dict) -> bool:
            if frame.get("type") != "execution.command.updated":
                return False
            command = frame.get("command") or _data(frame).get("command") or {}
            return command.get("command_id") == command_id

        frame = await self._connection.ask({
            "type": "execution.command", "action": action, "command_id": command_id,
            "execution_id": self.execution_id,
            "expected_version": expected_version,
            "payload": payload,
        }, answers, timeout=_COMMAND_TIMEOUT_S)
        command = frame.get("command") or _data(frame).get("command") or {}
        if command.get("status") == "rejected":
            code = str(command.get("rejection_code") or "rejected")
            raise CommandRejected(f"the Worker refused {action} ({code})", code=code)
        self._observe(frame)
        return command

    async def _answer_wait(self, wait: ev.Event, how: str, value: Any) -> None:
        if isinstance(wait, ev.Question) and wait.kind == "follow_up":
            await self._connection.send({
                "action": "follow_up_answer", "session_id": self.session_id,
                "answer": value if how == "answer" else {"_cancelled": True},
            })
            return
        generation = wait.raw.get("wait_generation")
        generation = generation if type(generation) is int else 0
        version = wait.raw.get("expected_version")
        version = version if type(version) is int else None
        if how == "answer":
            await self._command("execution.wait.answer", {
                "wait_id": wait.id, "generation": generation, "answer": value},
                expected_version=version)
        else:
            payload: dict = {"wait_id": wait.id, "generation": generation}
            if value:
                payload["reason"] = str(value)
            await self._command("execution.wait.decline", payload, expected_version=version)

    async def _cancel(self) -> None:
        if self._done.done():
            return
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        if self.status in _STOPPING:
            return
        await self._command("execution.cancel", {})


_UNSET = object()


class AsyncTurn(_Follower):
    """One message sent to a conversation and the turn the Worker runs for it.

    Iterate it for its events (``async for event in turn``); ``await
    turn.result()`` waits for its end; ``await turn.cancel()`` stops it.
    The turn runs on the Worker whether or not anyone iterates.
    """

    def __init__(self, connection: Connection, session_id: str, command: dict, *,
                 middlewares: MiddlewareChain | None = None,
                 response_model: type | None = None,
                 timeout: float | None = None) -> None:
        self._connection = connection
        self.session_id = session_id
        self.request_id = command.get("client_request_id") or ""
        self.msg_id: str | None = None
        self.permission_mode: str | None = None
        self._command_frame = command
        self._middlewares = middlewares if middlewares else None
        self._response_model = response_model
        self._timeout = timeout
        self._text: list[str] = []
        self._tool_calls: dict[str, ev.ToolCall] = {}
        self._usage: ev.Usage | None = None
        self._in_pump = False
        self._hook_events: list[ev.Event] = []
        self._deferred_outcome: Any = _UNSET
        self._finalize_tasks: set[asyncio.Task[Any]] = set()
        self._setup()

    def _emit(self, event: ev.Event) -> None:
        if self._middlewares is not None and self._in_pump:
            self._hook_events.append(event)
            return
        super()._emit(event)

    def _finish(self, outcome: Any) -> None:
        if self._middlewares is not None and self._in_pump:
            if self._deferred_outcome is _UNSET and not self._done.done():
                self._deferred_outcome = outcome
            return
        super()._finish(outcome)

    async def _finalize_outcome(self, outcome: Any) -> None:
        final = outcome
        if self._middlewares is not None:
            if isinstance(final, BaseException):
                await self._middlewares.run_error(final)
            elif isinstance(final, ev.TurnResult):
                final = await self._middlewares.run_turn_end(final)
        super()._finish(final)

    async def _start(self) -> None:
        command = self._command_frame
        if self._middlewares is not None:
            command = await self._middlewares.run_turn_start(self.session_id, command)
            self._command_frame = command
        self._listener = self._connection.listen(self._wants)
        await self._connection.send(command)
        self._task = asyncio.create_task(self._pump(), name=f"openprogram-sdk-turn-{self.request_id}")

    async def _attach(
        self,
        execution_id: str,
        snapshot: dict | None = None,
        *,
        replay_events: list[dict] | None = None,
    ) -> None:
        self.execution_id = execution_id
        snap = dict(snapshot) if isinstance(snapshot, dict) else {}
        version = snap.get("status_version")
        if type(version) is int:
            self._version = version
        status = snap.get("status")
        if isinstance(status, str) and status:
            self.status = status
        msg_id = snap.get("user_msg_id") or snap.get("msg_id")
        if isinstance(msg_id, str) and msg_id:
            self.msg_id = msg_id
        started = ev.TurnStarted(self.session_id, snap, execution_id=execution_id, msg_id=self.msg_id)
        if self._middlewares is not None:
            filtered = await self._middlewares.run_event(started)
            if filtered is not None:
                self._emit(filtered)
        else:
            self._emit(started)
        for item in replay_events or ():
            if not isinstance(item, dict):
                continue
            self._frame({"type": "chat_response", "data": item} if "type" in item and item.get("type") == "stream_event" else item)
        if self.status in _TERMINAL:
            if self.status == "failed":
                err_msg = str(snap.get("error") or snap.get("reason_code") or "the turn failed on the Worker")
                await self._finalize_outcome(TurnFailed(err_msg, code=snap.get("reason_code")))
            else:
                text = str(snap.get("content") or snap.get("text") or "")
                await self._finalize_outcome(self._result(snap, self.status, text))
            return
        self._listener = self._connection.listen(self._wants)
        self._task = asyncio.create_task(self._pump(), name=f"openprogram-sdk-attach-{execution_id}")

    def _wants(self, frame: dict) -> bool:
        kind = frame.get("type")
        if kind == "action_error":
            return not self.msg_id and not self.execution_id
        if kind in ("execution.updated", "execution.command.updated"):
            return True
        data = _data(frame)
        return data.get("session_id") == self.session_id

    async def _pump(self) -> None:
        try:
            while not self._done.done():
                try:
                    frame = await self._connection.next(self._listener)
                except ConnectionLost as exc:
                    await self._finalize_outcome(ConnectionLost(str(exc), execution_id=self.execution_id))
                    return
                if self._middlewares is not None:
                    self._in_pump = True
                    try:
                        self._frame(frame)
                    finally:
                        self._in_pump = False
                    events = self._hook_events
                    self._hook_events = []
                    for event in events:
                        filtered = await self._middlewares.run_event(event)
                        if filtered is not None:
                            super()._emit(filtered)
                    if self._deferred_outcome is not _UNSET:
                        outcome = self._deferred_outcome
                        self._deferred_outcome = _UNSET
                        await self._finalize_outcome(outcome)
                else:
                    self._frame(frame)
        except Exception as exc:
            super()._finish(exc)
        finally:
            self._connection.unlisten(self._listener)

    def _frame(self, frame: dict) -> None:
        kind = frame.get("type")
        data = _data(frame)
        if kind == "chat_ack":
            if data.get("client_request_id") == self.request_id and not self.msg_id:
                self.msg_id = data.get("msg_id")
                self.execution_id = data.get("execution_id")
                version = data.get("status_version")
                self._version = version if type(version) is int else None
                self.permission_mode = data.get("permission_mode")
                self._emit(ev.TurnStarted(self.session_id, data, execution_id=self.execution_id,
                                          msg_id=self.msg_id, permission_mode=self.permission_mode))
            return
        if kind in ("execution.updated", "execution.command.updated"):
            self._observe(frame)
            return
        if kind == "action_error":
            self._finish(TurnRefused(str(data.get("message") or "the Worker refused the turn"),
                                     code=data.get("code")))
            return
        if kind == "operation_error":
            if not self.msg_id and data.get("action") == "chat":
                self._finish(TurnRefused(str(data.get("message") or "the Worker refused the turn"),
                                         code=data.get("code")))
            return
        if kind == "question.asked":
            self._waiting(data)
            return
        if kind != "chat_response":
            return
        if self.msg_id and data.get("msg_id") and data.get("msg_id") != self.msg_id:
            return  # a sub-agent's branch of the same conversation
        if not self.msg_id and self.request_id and data.get("client_request_id") != self.request_id:
            return
        if (
            not self.msg_id and not self.request_id and self.execution_id
            and "execution_id" in data and data.get("execution_id") != self.execution_id
        ):
            return
        what = data.get("type")
        if what == "stream_event":
            event = ev.stream_event(self.session_id, data)
            if isinstance(event, ev.TextDelta):
                self._text.append(event.text)
            elif isinstance(event, ev.ToolCall):
                if event.id in self._tool_calls:
                    return  # repeated when a wait resumes the call
                self._tool_calls[event.id] = event
            if event is not None:
                self._emit(event)
        elif what == "follow_up_question":
            self._emit(ev.Question(self.session_id, data, id=str(data.get("question_id") or ""),
                                   execution_id=self.execution_id or "", kind="follow_up",
                                   prompt=str(data.get("question") or ""), _answer=self._answer_wait))
        elif what == "result":
            self._usage = ev.usage_of(data)
            if self._usage is not None:
                self._emit(ev.UsageUpdate(self.session_id, data, usage=self._usage))
            status = "cancelled" if self.status in _STOPPING else "completed"
            self._finish(self._result(data, status, str(data.get("content") or "")))
        elif what == "local_command":
            self._finish(self._result(data, "completed", str(data.get("content") or ""),
                                      local_command=str(data.get("command") or "") or None))
        elif what == "cancelled":
            self._finish(self._result(data, "cancelled", "".join(self._text)))
        elif what == "error":
            message = str(data.get("content") or data.get("message") or "the turn failed")
            error_class = TurnFailed if self.msg_id else TurnRefused
            if error_class is TurnRefused:
                self._finish(TurnRefused(message, code=data.get("code")))
            else:
                self._finish(TurnFailed(message, code=data.get("code"), reason=data.get("reason"),
                                        retryable=data.get("retryable"), kind=data.get("kind"),
                                        issues=data.get("issues")))

    def _ended_by_status(self, status: str, reason: str | None) -> None:
        outcome: Any = (
            self._result({}, "cancelled", "".join(self._text))
            if status == "cancelled"
            else TurnFailed(f"the turn failed on the Worker ({reason or status})", code=reason or status)
        )
        if self._middlewares is not None:
            task = asyncio.create_task(self._finalize_outcome(outcome))
            self._finalize_tasks.add(task)
            task.add_done_callback(self._finalize_tasks.discard)
            return
        self._finish(outcome)

    def _result(self, data: dict, status: str, text: str, *, local_command: str | None = None) -> ev.TurnResult:
        structured = data.get("structured_output")
        parsed = parse_structured_output(self._response_model, structured, text)
        return ev.TurnResult(
            session_id=self.session_id, text=text, status=status, execution_id=self.execution_id,
            msg_id=self.msg_id, reply_id=data.get("assistant_msg_id") or (
                f"{self.msg_id}_reply" if self.msg_id else None),
            structured_output=structured, parsed=parsed,
            tool_calls=tuple(self._tool_calls.values()), usage=self._usage,
            local_command=local_command, raw=data,
        )

    async def result(self) -> ev.TurnResult:
        """Wait for the turn's end. A failed or refused turn raises."""
        if self._timeout is None:
            return await self._wait()
        try:
            return await asyncio.wait_for(self._wait(), timeout=self._timeout)
        except asyncio.TimeoutError:
            raise RequestError("turn timed out waiting for result", code="timeout") from None

    async def steer(self, text: str, *, attachments: list[dict] | None = None) -> dict:
        """Inject live steering instructions into this running turn."""
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        payload: dict[str, Any] = {"message": text}
        if attachments:
            payload["attachments"] = attachments
        return await self._command("execution.steer", payload)

    async def pause(self, *, reason: str | None = None) -> dict:
        """Request pause at the next safe point."""
        del reason  # Server execution.pause validator accepts an empty payload only.
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        return await self._command("execution.pause", {})

    async def continue_turn(self) -> dict:
        """Resume a paused turn execution."""
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        return await self._command("execution.continue", {})

    async def fork(self, *, manifest_id: str, checkpoint_id: str, proof_hash: str) -> dict:
        """Request an execution-level checkpoint fork from the current turn."""
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        return await self._command(
            "execution.fork",
            {
                "manifest_id": manifest_id,
                "checkpoint_id": checkpoint_id,
                "proof_hash": proof_hash,
            },
        )

    async def retry(self) -> dict:
        """Request an execution-level retry of the current turn."""
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        return await self._command("execution.retry", {})

    async def cancel(self) -> None:
        """Stop the turn; :meth:`result` then returns it with status ``cancelled``."""
        if self._done.done():
            return
        if self.execution_id or "cancel_by_request" not in self._connection.capabilities:
            await self._cancel()
            return
        # Before the ack names the execution: the stop names this send.
        await self._connection.send({
            "type": "execution.command", "action": "execution.cancel",
            "command_id": f"sdk-{uuid.uuid4().hex}", "session_id": self.session_id,
            "client_request_id": self.request_id, "payload": {},
        })


class AsyncProgramRun(_Follower):
    """One Program entry running on the Worker (``POST /api/function/<name>``)."""

    def __init__(self, connection: Connection, session_id: str, name: str) -> None:
        self._connection = connection
        self.session_id = session_id
        self.name = name
        self.node_id: str | None = None
        self._tree: dict | None = None
        self._buffer: list[dict] = []
        self._setup()

    def _wants(self, frame: dict) -> bool:
        if frame.get("type") in ("execution.updated", "execution.command.updated"):
            return True
        return _data(frame).get("session_id") == self.session_id

    async def _start(self, arguments: dict) -> None:
        # Frames can arrive before the response that names the run: kept.
        self._listener = self._connection.listen(self._wants)
        try:
            response = await self._connection.http(
                "POST", f"/api/function/{_quote(self.name)}",
                {"kwargs": arguments, "session_id": self.session_id,
                 "client_request_id": uuid.uuid4().hex})
        except RequestError as exc:
            self._connection.unlisten(self._listener)
            if exc.status == 404 or (exc.status == 400 and isinstance(exc.payload, dict)
                                     and exc.payload.get("is_agentic") is False):
                raise ProgramNotFound(str(exc), status=exc.status, code=exc.code or "not_found",
                                      payload=exc.payload) from None
            raise
        self.execution_id = response.get("execution_id")
        self.node_id = response.get("node_id")
        if not self.execution_id or not self.node_id:
            self._connection.unlisten(self._listener)
            raise OpenProgramError("the Worker did not name the run's execution and code node; "
                                   "it is older than this SDK")
        self._task = asyncio.create_task(self._pump(), name=f"openprogram-sdk-run-{self.node_id}")

    async def _pump(self) -> None:
        try:
            while not self._done.done():
                try:
                    frame = await self._connection.next(self._listener)
                except ConnectionLost as exc:
                    self._finish(ConnectionLost(str(exc), execution_id=self.execution_id))
                    return
                self._frame(frame)
        finally:
            self._connection.unlisten(self._listener)

    def _frame(self, frame: dict) -> None:
        kind = frame.get("type")
        data = _data(frame)
        if kind in ("execution.updated", "execution.command.updated"):
            self._observe(frame)
            if self.status == "completed":
                self._end_soon("completed", None)
            return
        if kind == "question.asked":
            self._waiting(data)
            return
        if kind != "chat_response":
            return
        if data.get("type") == "tree_update" and data.get("msg_id") == self.node_id:
            tree = data.get("tree") if isinstance(data.get("tree"), dict) else {}
            self._tree = tree
            if tree.get("status") in ("completed", "failed", "error", "cancelled"):
                self._settle()
        elif data.get("type") == "stream_event":
            event = ev.stream_event(self.session_id, data)
            if event is not None:
                self._emit(event)
        elif data.get("type") == "follow_up_question":
            self._emit(ev.Question(self.session_id, data, id=str(data.get("question_id") or ""),
                                   execution_id=self.execution_id or "", kind="follow_up",
                                   prompt=str(data.get("question") or ""), _answer=self._answer_wait))

    def _settle(self) -> None:
        tree = self._tree or {}
        status = str(tree.get("status") or self.status or "")
        if status == "completed":
            self._finish(ev.ProgramResult(session_id=self.session_id, name=self.name,
                                          output=tree.get("output"), status=status,
                                          execution_id=self.execution_id or "",
                                          node_id=self.node_id or ""))
        elif status == "cancelled":
            self._finish(ev.ProgramResult(session_id=self.session_id, name=self.name,
                                          output=tree.get("output"), status="cancelled",
                                          execution_id=self.execution_id or "",
                                          node_id=self.node_id or ""))
        else:
            self._finish(ProgramFailed(f"{self.name} failed: {tree.get('output') or status}",
                                       output=tree.get("output"), code=status or "failed"))

    def _ended_by_status(self, status: str, reason: str | None) -> None:
        if self._tree is None or self._tree.get("status") == "running":
            self._tree = {**(self._tree or {}), "status": status}
        self._settle()

    async def result(self) -> ev.ProgramResult:
        """Wait for the run's end; a failed run raises :class:`ProgramFailed`."""
        return await self._wait()

    async def cancel(self) -> None:
        """Stop the run."""
        await self._cancel()


def _quote(name: str) -> str:
    import urllib.parse

    return urllib.parse.quote(name, safe="")


class AsyncSession:
    """One conversation. Created on the Worker by its first message."""

    def __init__(self, client: "AsyncOpenProgram", session_id: str, *, agent: str | None = None,
                 project: str | None = None) -> None:
        self._client = client
        self.id = session_id
        self.agent = agent
        self.project = project

    def __repr__(self) -> str:
        return f"AsyncSession({self.id!r})"

    async def send(self, text: str, *, model: str | None = None, effort: str | None = None,
                   permission_mode: str | None = None, interactive: bool = True,
                   response_format: Any = None, branch_id: str | None = None,
                   no_web: bool = False, attachments: list[dict] | None = None,
                   max_iterations: int | None = None, idempotency_key: str | None = None,
                   timeout: float | None = None) -> AsyncTurn:
        """Send ``text`` and return the turn the Worker runs for it.

        ``model`` (``provider/model``), ``effort`` and ``permission_mode``
        (``ask``, ``acceptEdits``, ``plan``, ``auto``, ``bypass``) apply to
        this turn only. ``interactive=False`` says no one answers: an
        operation that needs approval is refused at once and the agent is
        not offered its question tool. ``response_format`` accepts either a
        JSON schema dict or a Pydantic ``BaseModel`` subclass (parsed into
        ``result.parsed``).
        """
        connection = await self._client._connected()
        wire_format, response_model = normalize_response_format(response_format)
        command: dict = {"action": "chat", "text": text, "session_id": self.id,
                         "client_request_id": uuid.uuid4().hex, "client": client_identity()}
        if self.agent:
            command["agent_id"] = self.agent
        if self.project:
            command["project_id"] = self.project
        if model:
            command["turn_model"] = model
        if effort:
            command["turn_effort"] = effort
        if permission_mode:
            command["turn_permission_mode"] = permission_mode
        if not interactive:
            command["interaction"] = "non-interactive"
        if wire_format is not None:
            command["response_format"] = wire_format
        if branch_id:
            command["branch_id"] = branch_id
        if no_web:
            command["turn_no_web"] = True
        if attachments:
            command["attachments"] = attachments
        if max_iterations is not None:
            command["max_iterations"] = int(max_iterations)
        if idempotency_key:
            command["idempotency_key"] = idempotency_key
        turn = AsyncTurn(
            connection,
            self.id,
            command,
            middlewares=self._client._middlewares,
            response_model=response_model,
            timeout=timeout,
        )
        await turn._start()
        return turn

    async def run(self, text: str, *, on_approval: Callable[[ev.ApprovalRequest], Any] | None = None,
                  on_question: Callable[[ev.Question], Any] | None = None,
                  on_text: Callable[[str], Any] | None = None, **options: Any) -> ev.TurnResult:
        """Send ``text`` and wait for the reply.

        ``on_approval`` decides each approval: return ``True`` (approve
        once), ``False`` (deny), or a scope string such as ``"always"``.
        ``on_question`` returns the answer to a question, ``None`` to
        decline it. Without either handler the turn runs non-interactively
        (``interactive=False``). ``on_text`` receives the reply's text as it
        streams. Other keywords are :meth:`send`'s.
        """
        if on_approval is None and on_question is None:
            options.setdefault("interactive", False)
        turn = await self.send(text, **options)
        async for event in turn:
            if isinstance(event, ev.TextDelta) and on_text is not None:
                await _maybe_await(on_text(event.text))
            elif isinstance(event, ev.ApprovalRequest):
                verdict = await _maybe_await(on_approval(event)) if on_approval is not None else False
                if verdict:
                    await event.approve(verdict if isinstance(verdict, str) else "once")
                else:
                    await event.deny()
            elif isinstance(event, ev.Question):
                answer = await _maybe_await(on_question(event)) if on_question is not None else None
                if answer is None:
                    await event.decline()
                else:
                    await event.answer(answer)
        return await turn.result()

    async def stream_object(
        self,
        text: str,
        schema: Any,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any] | Any]:
        """Stream progressive partial dicts and finish with the validated structured object."""
        _, model_cls = normalize_response_format(schema)
        parser = PartialObjectStreamParser()
        turn = await self.send(text, response_format=schema, **options)
        async for event in turn:
            if isinstance(event, ev.TextDelta):
                partial = parser.feed(event.text)
                if partial is not None:
                    yield partial
        result = await turn.result()
        final_obj = parser.finalize(
            model_cls,
            structured_output=getattr(result, "structured_output", None),
        )
        if final_obj is not None and (
            model_cls is not None or final_obj != parser.last_emitted
        ):
            yield final_obj

    async def set_model(self, model: str) -> None:
        """Keep ``model`` (``provider/model``) for this conversation's later turns."""
        provider, _, model_id = model.partition("/")
        if not model_id:
            raise OpenProgramError("a model is named provider/model")
        connection = await self._client._connected()
        await connection.http("POST", "/api/model",
                              {"model": model_id, "provider": provider, "session_id": self.id})

    async def messages(self) -> list[ev.Message]:
        """The messages of the conversation's current branch."""
        connection = await self._client._connected()
        try:
            frame = await connection.ask(
                {"action": "load_session", "session_id": self.id},
                lambda frame: frame.get("type") == "session_loaded" and _data(frame).get("id") == self.id)
        except RequestError as exc:
            if exc.code == "session_not_found":
                raise RequestError(f"no conversation {self.id!r} on this Worker",
                                   code=exc.code, payload=exc.payload) from None
            raise
        rows = _data(frame).get("messages") or []
        return [ev.Message(id=str(row.get("id") or ""), role=str(row.get("role") or ""),
                           text=ev.message_text(row.get("content")), raw=row)
                for row in rows if isinstance(row, dict) and row.get("role") in ("user", "assistant")]

    async def run_program(self, name: str, **arguments: Any) -> "AsyncProgramRun":
        """Start Program entry ``name`` with ``arguments`` in this conversation."""
        return await self._client.run_program(name, arguments, session_id=self.id)

    async def archive(self) -> dict:
        """Archive this conversation (reversible)."""
        connection = await self._client._connected()
        res = await connection.http("POST", "/api/sessions/archive", {"session_id": self.id})
        return res if isinstance(res, dict) else {"session_id": self.id, "archived": True}

    async def unarchive(self) -> dict:
        """Unarchive this conversation."""
        connection = await self._client._connected()
        res = await connection.http("POST", "/api/sessions/unarchive", {"session_id": self.id})
        return res if isinstance(res, dict) else {"session_id": self.id, "archived": False}

    async def delete(self) -> dict:
        """Permanently delete this conversation on the Worker."""
        connection = await self._client._connected()
        frame = await connection.ask(
            {"action": "delete_session", "session_id": self.id},
            lambda f: f.get("type") == "session_deleted"
            and (f.get("session_id") == self.id or _data(f).get("session_id") == self.id),
        )
        return frame

    async def fork_at(self, msg_id: str) -> dict:
        """Move conversation HEAD to ``msg_id`` so the next turn forks a sibling branch."""
        connection = await self._client._connected()
        res = await connection.http("POST", "/api/chat/branch", {"session_id": self.id, "msg_id": msg_id})
        return res if isinstance(res, dict) else {}

    async def retry_turn(self, msg_id: str) -> dict:
        """Retry user turn ``msg_id`` via sibling branch fork."""
        connection = await self._client._connected()
        res = await connection.http("POST", "/api/chat/retry", {"session_id": self.id, "msg_id": msg_id})
        return res if isinstance(res, dict) else {}


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


class AsyncOpenProgram:
    """A client of one Worker.

    ``AsyncOpenProgram()`` reaches this profile's Worker and starts one if
    none runs (``start=False`` to only connect). ``url`` and ``token`` name
    another Worker, such as another computer's with the device credential
    its pairing gave. Use it as ``async with AsyncOpenProgram() as op:``.
    """

    def __init__(self, *, url: str | None = None, token: str | None = None,
                 start: bool = True,
                 middlewares: Sequence[SDKMiddleware] = (),
                 auto_reconnect: bool = False,
                 max_reconnect_attempts: int = 5,
                 reconnect_base_delay_s: float = 0.25) -> None:
        self._url = url
        self._token = token
        self._start = start
        self._middlewares = MiddlewareChain(middlewares)
        self._auto_reconnect = bool(auto_reconnect)
        self._max_reconnect_attempts = int(max_reconnect_attempts)
        self._reconnect_base_delay_s = float(reconnect_base_delay_s)
        self._connection: Connection | None = None
        self._lock: asyncio.Lock | None = None

    async def __aenter__(self) -> "AsyncOpenProgram":
        await self._connected()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def _connected(self) -> Connection:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._connection is None:
                endpoint: Endpoint = await asyncio.to_thread(
                    resolve_endpoint, self._url, self._token, start=self._start)
                connection = Connection(
                    endpoint,
                    auto_reconnect=self._auto_reconnect,
                    max_reconnect_attempts=self._max_reconnect_attempts,
                    reconnect_base_delay_s=self._reconnect_base_delay_s,
                )
                await connection.connect()
                self._connection = connection
            return self._connection

    @property
    def server(self) -> dict:
        """Who the Worker says it is: ``name``, ``version``, ``protocol``, ``capabilities``."""
        return dict(self._connection.server) if self._connection else {}

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    def session(self, session_id: str | None = None, *, agent: str | None = None,
                project: str | None = None) -> AsyncSession:
        """A conversation: ``session_id`` resumes one, none starts a new one.

        ``agent`` binds a new conversation to that saved Agent and
        ``project`` to that project, on its first message.
        """
        return AsyncSession(self, session_id or _new_session_id(), agent=agent, project=project)

    async def sessions(self) -> list[ev.SessionInfo]:
        """Every conversation, most recently updated first."""
        connection = await self._connected()
        frame = await connection.ask({"action": "list_sessions"},
                                     lambda frame: frame.get("type") == "sessions_list")
        rows = frame.get("data") if isinstance(frame.get("data"), list) else []
        return [ev.SessionInfo(id=str(row.get("id") or ""), title=str(row.get("title") or ""),
                               agent_id=row.get("agent_id"), status=str(row.get("status") or ""),
                               created_at=float(row.get("created_at") or 0),
                               updated_at=float(row.get("updated_at") or 0),
                               project=row.get("project"), archived=bool(row.get("archived")),
                               raw=row)
                for row in rows if isinstance(row, dict)]

    async def agents(self) -> list[ev.AgentInfo]:
        """The saved Agents; ``session(agent=...)`` takes an ``id``."""
        connection = await self._connected()
        frame = await connection.ask({"action": "list_agents"},
                                     lambda frame: frame.get("type") == "agents_list")
        rows = frame.get("data") if isinstance(frame.get("data"), list) else []
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            model = row.get("model") if isinstance(row.get("model"), dict) else {}
            named = f"{model.get('provider')}/{model.get('id')}" if model.get("provider") and model.get("id") else None
            out.append(ev.AgentInfo(id=str(row.get("id") or ""), name=str(row.get("name") or ""),
                                    default=bool(row.get("default")), model=named, raw=row))
        return out

    async def models(self) -> list[ev.ModelInfo]:
        """The models enabled in Settings; ``model=`` takes an ``id``."""
        connection = await self._connected()
        payload = await connection.http("GET", "/api/models/enabled")
        rows = payload.get("models") if isinstance(payload, dict) else []
        return [ev.ModelInfo(id=f"{row.get('provider')}/{row.get('id')}", provider=str(row.get("provider")),
                             name=str(row.get("name") or row.get("id")), raw=row)
                for row in rows or () if isinstance(row, dict) and row.get("provider") and row.get("id")]

    async def run_program(self, name: str, arguments: dict | None = None, *,
                          session_id: str | None = None) -> AsyncProgramRun:
        """Start Program entry ``name`` (an Agent method) with ``arguments``.

        It runs as the Programs page runs it: a code node in the
        conversation ``session_id`` (a new one when omitted), in its own
        process on the Worker. ``await run.result()`` returns its output.
        """
        connection = await self._connected()
        run = AsyncProgramRun(connection, session_id or _new_session_id(), name)
        await run._start(dict(arguments or {}))
        return run

    async def stream_object(
        self,
        text: str,
        schema: Any,
        *,
        agent: str | None = None,
        project: str | None = None,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any] | Any]:
        """Start a conversation and stream progressive partial objects ending in a validated model."""
        session = self.session(agent=agent, project=project)
        async for item in session.stream_object(text, schema, **options):
            yield item

    async def health(self) -> dict:
        """Check Worker liveness and product version (``GET /healthz``)."""
        connection = await self._connected()
        res = await connection.http("GET", "/healthz")
        return res if isinstance(res, dict) else {}

    async def replay_execution(self, execution_id: str, *, after_sequence: int = 0) -> dict:
        """Fetch execution events and snapshot after ``after_sequence``."""
        connection = await self._connected()
        return await connection.replay_execution(execution_id, after_sequence=after_sequence)

    async def export_trajectory(
        self,
        execution_id: str,
        *,
        format: str = "json",
        include_audit: bool = False,
    ) -> Any:
        """Export redacted durable execution trajectory in ``json``, ``jsonl``, or ``openai_eval`` format."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        fmt = urllib.parse.quote(format, safe="")
        inc = "true" if include_audit else "false"
        return await connection.http("GET", f"/api/execution/{encoded}/trajectory?format={fmt}&include_audit={inc}")

    async def replay_counterfactual(
        self,
        execution_id: str,
        *,
        fork_at_step: int = 0,
        override_model: str | None = None,
        override_prompt: str | None = None,
        override_tool_results: dict[Any, Any] | None = None,
        override_params: dict[str, Any] | None = None,
    ) -> dict:
        """Run counterfactual replay from ``fork_at_step`` over a prior execution trajectory."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/execution/{encoded}/counterfactual",
            body={
                "fork_at_step": int(fork_at_step),
                "override_model": override_model,
                "override_prompt": override_prompt,
                "override_tool_results": dict(override_tool_results or {}),
                "override_params": dict(override_params or {}),
            },
        )
        return res if isinstance(res, dict) else {}

    async def send_workflow_signal(
        self,
        execution_id: str,
        signal_key: str,
        payload: Any = None,
    ) -> dict:
        """Deliver a durable workflow signal to ``execution_id``."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/execution/{encoded}/signal",
            body={"signal_key": signal_key, "payload": payload},
        )
        return res if isinstance(res, dict) else {}

    async def list_workflows(self) -> list[dict[str, Any]]:
        """List registered durable workflows."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/workflows")
        return list(res.get("workflows") or ()) if isinstance(res, dict) else []

    async def run_workflow(
        self,
        name: str,
        *,
        input_data: dict[str, Any] | None = None,
        execution_id: str | None = None,
        session_id: str | None = None,
        max_concurrency: int | None = None,
    ) -> dict:
        """Start a registered durable workflow by name."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(name, safe="")
        body: dict[str, Any] = {"input_data": dict(input_data or {})}
        if execution_id is not None:
            body["execution_id"] = execution_id
        if session_id is not None:
            body["session_id"] = session_id
        if max_concurrency is not None:
            body["max_concurrency"] = int(max_concurrency)
        res = await connection.http("POST", f"/api/workflows/{encoded}/run", body=body)
        return res if isinstance(res, dict) else {}

    async def list_workflow_dlq(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered workflow failures."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?limit={max(1, int(limit))}"
        if status is not None:
            qs += f"&status={urllib.parse.quote(status, safe='')}"
        res = await connection.http("GET", f"/api/workflows/dlq{qs}")
        return list(res.get("dlq") or ()) if isinstance(res, dict) else []

    async def replay_workflow_dlq(
        self,
        dlq_id: str,
        *,
        override_input: dict[str, Any] | None = None,
    ) -> dict:
        """Replay one dead-lettered workflow record with optional input overrides."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(dlq_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/workflows/dlq/{encoded}/replay",
            body={"override_input": dict(override_input or {})},
        )
        return res if isinstance(res, dict) else {}

    async def create_eval_suite(
        self,
        name: str,
        cases: list[dict[str, Any]],
        *,
        description: str = "",
        suite_id: str | None = None,
    ) -> dict:
        """Create an evaluation suite over execution trajectories."""
        connection = await self._connected()
        body: dict[str, Any] = {"name": name, "cases": list(cases), "description": description}
        if suite_id is not None:
            body["suite_id"] = suite_id
        res = await connection.http("POST", "/api/evals/suites", body=body)
        return res if isinstance(res, dict) else {}

    async def list_eval_suites(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List registered evaluation suites."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/suites?limit={max(1, int(limit))}")
        return list(res.get("suites") or ()) if isinstance(res, dict) else []

    async def run_eval(self, suite_id: str, *, version: int | None = None) -> dict:
        """Run evaluation suite ``suite_id`` and return the report envelope."""
        connection = await self._connected()
        body: dict[str, Any] = {"suite_id": suite_id}
        if version is not None:
            body["version"] = int(version)
        res = await connection.http("POST", "/api/evals/run", body=body)
        return res if isinstance(res, dict) else {}

    async def update_eval_suite(
        self,
        suite_id: str,
        *,
        cases: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Publish a new immutable version for evaluation suite ``suite_id``."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(suite_id, safe="")
        body: dict[str, Any] = {}
        if cases is not None:
            body["cases"] = list(cases)
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        res = await connection.http("POST", f"/api/evals/suites/{encoded}/versions", body=body)
        return res if isinstance(res, dict) else {}

    async def get_eval_run(self, run_id: str) -> dict:
        """Fetch an evaluation run report by ID."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(run_id, safe="")
        res = await connection.http("GET", f"/api/evals/runs/{encoded}")
        return res if isinstance(res, dict) else {}

    async def post_team_message(
        self,
        project_id: str,
        *,
        sender_id: str,
        body: str,
        recipient_id: str | None = None,
        kind: str = "note",
    ) -> dict:
        """Post a message to a project team coordinator inbox."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(project_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/projects/{encoded}/team/messages",
            body={
                "sender_id": sender_id,
                "body": body,
                "recipient_id": recipient_id,
                "kind": kind,
            },
        )
        return res if isinstance(res, dict) else {}

    async def list_team_messages(
        self,
        project_id: str,
        *,
        recipient_id: str | None = None,
        after_seq: int = 0,
    ) -> list[dict[str, Any]]:
        """List persistent messages from a project team coordinator."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(project_id, safe="")
        qs = f"?after_seq={max(0, int(after_seq))}"
        if recipient_id is not None:
            qs += f"&recipient_id={urllib.parse.quote(recipient_id, safe='')}"
        res = await connection.http("GET", f"/api/projects/{encoded}/team/messages{qs}")
        return list(res.get("messages") or ()) if isinstance(res, dict) else []

    async def attach_turn(self, session_id: str, execution_id: str, *,
                          after_sequence: int = 0) -> AsyncTurn:
        """Attach to an existing in-flight execution and stream its events."""
        connection = await self._connected()
        replay = await connection.replay_execution(execution_id, after_sequence=after_sequence)
        snapshot = replay.get("snapshot") if isinstance(replay.get("snapshot"), dict) else {}
        replay_events = replay.get("events") if isinstance(replay.get("events"), list) else []
        turn = AsyncTurn(
            connection,
            session_id,
            {"action": "attach", "session_id": session_id, "client_request_id": ""},
            middlewares=self._middlewares,
        )
        await turn._attach(execution_id, snapshot, replay_events=replay_events)
        return turn

    async def create_api_key(
        self,
        name: str,
        *,
        role: str = "member",
        scopes: list[str] | tuple[str, ...] | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        principal_id: str | None = None,
        ttl_seconds: float | None = None,
        expires_in_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Create a hashed scoped ``opk_`` API key."""
        connection = await self._connected()
        body: dict[str, Any] = {
            "name": name,
            "role": role,
            "workspace_id": workspace_id,
        }
        if scopes is not None:
            body["scopes"] = list(scopes)
        if org_id is not None:
            body["org_id"] = org_id
        if principal_id is not None:
            body["principal_id"] = principal_id
        eff_ttl = ttl_seconds if ttl_seconds is not None else expires_in_seconds
        if eff_ttl is not None:
            body["ttl_seconds"] = eff_ttl
        res = await connection.http("POST", "/api/auth/keys", body=body)
        return res if isinstance(res, dict) else {}

    async def list_api_keys(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List non-secret API key metadata records."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?workspace_id={urllib.parse.quote(workspace_id, safe='')}" if workspace_id else ""
        res = await connection.http("GET", f"/api/auth/keys{qs}")
        return list(res.get("keys") or ()) if isinstance(res, dict) else []

    async def revoke_api_key(self, key_id: str) -> dict[str, Any]:
        """Revoke an API key by ``key_id``."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(key_id, safe="")
        res = await connection.http("DELETE", f"/api/auth/keys/{encoded}")
        return res if isinstance(res, dict) else {}

    async def list_audit_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List tamper-evident hash-chained audit events."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/audit/events?limit={max(1, int(limit))}")
        return list(res.get("events") or ()) if isinstance(res, dict) else []

    async def verify_audit_chain(self) -> dict[str, Any]:
        """Verify cryptographic integrity of the audit hash chain."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/audit/verify")
        return res if isinstance(res, dict) else {}

    async def export_audit(self, *, fmt: str = "jsonl", limit: int = 1000) -> Any:
        """Export hash-chained audit entries as JSONL/CSV text (or JSON envelope)."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?format={urllib.parse.quote(fmt, safe='')}&limit={max(1, int(limit))}"
        return await connection.http("GET", f"/api/audit/export{qs}")

    async def usage_workspaces(self, *, since: float | None = None) -> dict[str, Any]:
        """Get token/cost usage aggregated by workspace/tenant/principal."""
        connection = await self._connected()
        qs = f"?since={float(since)}" if since is not None else ""
        res = await connection.http("GET", f"/api/usage/workspaces{qs}")
        return res if isinstance(res, dict) else {}

    async def export_usage(self, *, fmt: str = "ndjson", since: float | None = None) -> Any:
        """Export usage billing events in CSV or NDJSON format."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?format={urllib.parse.quote(fmt, safe='')}"
        if since is not None:
            qs += f"&since={float(since)}"
        return await connection.http("GET", f"/api/usage/export{qs}")

    async def create_webhook(
        self,
        url: str,
        *,
        event_types: list[str] | tuple[str, ...] | None = None,
        events: list[str] | tuple[str, ...] = ("*",),
        workspace_id: str = "default",
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an outbound signed webhook subscription."""
        connection = await self._connected()
        patterns = list(event_types if event_types is not None else events)
        body: dict[str, Any] = {
            "url": url,
            "event_types": patterns,
            "workspace_id": workspace_id,
        }
        if secret is not None:
            body["secret"] = secret
        res = await connection.http("POST", "/api/webhooks", body=body)
        return res if isinstance(res, dict) else {}

    async def list_webhooks(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered outbound webhook subscriptions."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?workspace_id={urllib.parse.quote(workspace_id, safe='')}" if workspace_id else ""
        res = await connection.http("GET", f"/api/webhooks{qs}")
        return list(res.get("webhooks") or ()) if isinstance(res, dict) else []

    async def delete_webhook(self, webhook_id: str) -> dict[str, Any]:
        """Delete an outbound webhook subscription by ID."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(webhook_id, safe="")
        res = await connection.http("DELETE", f"/api/webhooks/{encoded}")
        return res if isinstance(res, dict) else {}

    async def list_webhook_dlq(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered webhook deliveries."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/webhooks/dlq?limit={max(1, int(limit))}")
        return list(res.get("dlq") or ()) if isinstance(res, dict) else []

    async def replay_webhook_dlq(self, delivery_id: str) -> dict[str, Any]:
        """Replay a dead-lettered webhook delivery."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(delivery_id, safe="")
        res = await connection.http("POST", f"/api/webhooks/dlq/{encoded}/replay", body={})
        return res if isinstance(res, dict) else {}

    async def create_trigger(
        self,
        name: str,
        *,
        workflow_name: str = "",
        source: str = "generic",
        event_type: str = "*",
        workspace_id: str = "default",
        filter_expr: dict[str, Any] | None = None,
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an inbound signed webhook trigger."""
        connection = await self._connected()
        body: dict[str, Any] = {
            "name": name,
            "source": source,
            "event_type": event_type,
            "workflow_name": workflow_name,
            "workspace_id": workspace_id,
            "filter_expr": dict(filter_expr or {}),
        }
        if secret is not None:
            body["secret"] = secret
        res = await connection.http("POST", "/api/triggers", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_trigger(self, trigger_id: str) -> dict[str, Any]:
        """Delete an inbound trigger rule by ID."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(trigger_id, safe="")
        res = await connection.http("DELETE", f"/api/triggers/{encoded}")
        return res if isinstance(res, dict) else {}

    async def reload_config(self) -> dict[str, Any]:
        """Reload configuration and hot-updated limits on the server."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/system/reload", body={})
        return res if isinstance(res, dict) else {}

    async def diff_eval_runs(self, baseline_id: str, candidate_id: str) -> dict[str, Any]:
        """Compare two evaluation run reports and return regressions/improvements."""
        import urllib.parse

        connection = await self._connected()
        b = urllib.parse.quote(baseline_id, safe="")
        c = urllib.parse.quote(candidate_id, safe="")
        res = await connection.http("GET", f"/api/evals/runs/{b}/diff/{c}")
        return res if isinstance(res, dict) else {}

    async def run_eval_matrix(
        self,
        suite_id: str,
        variants: list[dict[str, Any]],
        *,
        version: int | None = None,
    ) -> dict[str, Any]:
        """Benchmark multiple counterfactual variants against an evaluation suite."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(suite_id, safe="")
        body: dict[str, Any] = {"variants": list(variants)}
        if version is not None:
            body["version"] = int(version)
        res = await connection.http("POST", f"/api/evals/suites/{encoded}/matrix", body=body)
        return res if isinstance(res, dict) else {}

    async def fork_execution_live(
        self,
        execution_id: str,
        *,
        fork_at_step: int = 0,
        override_model: str | None = None,
        override_prompt: str | None = None,
        override_tool_results: dict[str, Any] | None = None,
        override_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fork an execution at a checkpoint/step and run live counterfactual replay."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(execution_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/executions/{encoded}/fork-live",
            body={
                "fork_at_step": int(fork_at_step),
                "override_model": override_model,
                "override_prompt": override_prompt,
                "override_tool_results": dict(override_tool_results or {}),
                "override_params": dict(override_params or {}),
            },
        )
        return res if isinstance(res, dict) else {}

    async def resize_process_pty(self, process_id: str, rows: int, cols: int) -> dict[str, Any]:
        """Resize a running managed process PTY."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(process_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/process/{encoded}/resize",
            body={"rows": int(rows), "cols": int(cols)},
        )
        return res if isinstance(res, dict) else {}

    async def purge_workspace(
        self,
        workspace_id: str,
        *,
        delete_sessions: bool = True,
        anonymize_audit: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Purge or pseudonymize workspace tenant data (GDPR deletion)."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(workspace_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/workspaces/{encoded}/purge",
            body={
                "delete_sessions": bool(delete_sessions),
                "anonymize_audit": bool(anonymize_audit),
                "dry_run": bool(dry_run),
            },
        )
        return res if isinstance(res, dict) else {}

    async def usage_cache_health(
        self,
        *,
        since: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch prompt prefix-cache efficiency and break causes."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if since is not None:
            qs["since"] = str(since)
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/usage/cache-health{suffix}")
        return res if isinstance(res, dict) else {}

    async def usage_invoices(
        self,
        *,
        workspace_id: str | None = None,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Fetch workspace itemized usage invoice reconciliation."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        if period_start is not None:
            qs["period_start"] = str(period_start)
        if period_end is not None:
            qs["period_end"] = str(period_end)
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/usage/invoices{suffix}")
        return res if isinstance(res, dict) else {}

    async def reconcile_usage_invoice(
        self,
        workspace_id: str,
        *,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Reconcile itemized billing invoice for ``workspace_id``."""
        connection = await self._connected()
        body: dict[str, Any] = {"workspace_id": workspace_id}
        if period_start is not None:
            body["period_start"] = float(period_start)
        if period_end is not None:
            body["period_end"] = float(period_end)
        res = await connection.http("POST", "/api/usage/invoices/reconcile", body=body)
        return res if isinstance(res, dict) else {}

    # -- Enterprise Orgs, Workspaces, Secrets (Wave 11B/11E) -----------------

    async def list_orgs(self) -> list[dict[str, Any]]:
        """List organizations visible to the authenticated actor."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/orgs")
        return list(res.get("orgs") or []) if isinstance(res, dict) else []

    async def create_org(
        self,
        org_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create an organization."""
        connection = await self._connected()
        body: dict[str, Any] = {"org_id": org_id, "name": name, "policy": dict(policy or {})}
        res = await connection.http("POST", "/api/orgs", body=body)
        return res if isinstance(res, dict) else {}

    async def list_workspaces(self, org_id: str) -> list[dict[str, Any]]:
        """List workspaces inside ``org_id``."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(org_id, safe="")
        res = await connection.http("GET", f"/api/orgs/{encoded}/workspaces")
        return list(res.get("workspaces") or []) if isinstance(res, dict) else []

    async def create_workspace(
        self,
        org_id: str,
        workspace_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a workspace inside an organization."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(org_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/orgs/{encoded}/workspaces",
            body={"workspace_id": workspace_id, "name": name, "policy": dict(policy or {})},
        )
        return res if isinstance(res, dict) else {}

    async def list_secrets(self, *, scope_type: str = "workspace", scope_id: str = "default") -> list[dict[str, Any]]:
        """List encrypted runtime secret metadata (never values)."""
        import urllib.parse

        connection = await self._connected()
        qs = urllib.parse.urlencode({"scope_type": scope_type, "scope_id": scope_id})
        res = await connection.http("GET", f"/api/secrets?{qs}")
        return list(res.get("secrets") or []) if isinstance(res, dict) else []

    async def set_secret(
        self,
        name: str,
        value: str,
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> dict[str, Any]:
        """Store or rotate an encrypted runtime secret in the vault."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/secrets",
            body={"name": name, "value": value, "scope_type": scope_type, "scope_id": scope_id},
        )
        return res if isinstance(res, dict) else {}

    async def delete_secret(self, name: str, *, scope_type: str = "workspace", scope_id: str = "default") -> dict[str, Any]:
        """Delete a runtime secret by scope and name."""
        import urllib.parse

        connection = await self._connected()
        est = urllib.parse.quote(scope_type, safe="")
        esi = urllib.parse.quote(scope_id, safe="")
        ename = urllib.parse.quote(name, safe="")
        res = await connection.http("DELETE", f"/api/secrets/{est}/{esi}/{ename}")
        return res if isinstance(res, dict) else {}

    # -- Approvals & Escalation (Wave 11D/11E) -------------------------------

    async def list_pending_approvals(self, *, session_id: str | None = None, execution_id: str | None = None) -> list[dict[str, Any]]:
        """List open approval waits and escalation state."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if session_id is not None:
            qs["session_id"] = session_id
        if execution_id is not None:
            qs["execution_id"] = execution_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/approvals/pending{suffix}")
        return list(res.get("approvals") or []) if isinstance(res, dict) else []

    async def decide_approval(self, wait_id: str, *, decision: str, scope: str = "once", reason: str = "") -> dict[str, Any]:
        """Approve or deny a pending durable wait."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(wait_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/approvals/{encoded}/decide",
            body={"decision": decision, "scope": scope, "reason": reason},
        )
        return res if isinstance(res, dict) else {}

    async def issue_approval_tokens(self, wait_id: str, *, scope: str = "once", ttl_seconds: float = 600.0) -> dict[str, Any]:
        """Issue single-use signed HMAC callback URLs for an approval wait."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(wait_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/approvals/{encoded}/tokens",
            body={"scope": scope, "ttl_seconds": float(ttl_seconds)},
        )
        return res if isinstance(res, dict) else {}

    # -- Trace Analytics, Prompts & Model Router Health ----------------------

    async def query_traces(
        self,
        *,
        workspace_id: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Query persisted trace analytics records and latency/cost summary."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {"limit": str(int(limit))}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        if model is not None:
            qs["model"] = model
        if prompt_version is not None:
            qs["prompt_version"] = prompt_version
        if status is not None:
            qs["status"] = status
        res = await connection.http("GET", f"/api/analytics/traces?{urllib.parse.urlencode(qs)}")
        return res if isinstance(res, dict) else {}

    async def get_trace(self, trace_id: str) -> dict[str, Any]:
        """Fetch one trace record with its tool spans."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(trace_id, safe="")
        res = await connection.http("GET", f"/api/analytics/traces/{encoded}")
        return res if isinstance(res, dict) else {}

    async def list_prompts(self, *, name: str | None = None, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered versioned prompts."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if name is not None:
            qs["name"] = name
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/analytics/prompts{suffix}")
        return list(res.get("prompts") or []) if isinstance(res, dict) else []

    async def register_prompt(
        self,
        name: str,
        version: str,
        template: str,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Register a versioned prompt template for A/B trace attribution."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/analytics/prompts",
            body={"name": name, "version": version, "template": template, "workspace_id": workspace_id},
        )
        return res if isinstance(res, dict) else {}

    async def compare_prompts(
        self,
        baseline: str,
        candidate: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Compare trace latency, cost, TTFT, cache hit rate, and eval scores for two prompt versions."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {"baseline": baseline, "candidate": candidate}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        res = await connection.http("GET", f"/api/analytics/prompts/compare?{urllib.parse.urlencode(qs)}")
        return res if isinstance(res, dict) else {}

    async def model_router_health(self) -> list[dict[str, Any]]:
        """Return live EWMA model router latency/error/cooldown stats."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/analytics/models/health")
        return list(res.get("models") or []) if isinstance(res, dict) else []

    # -- Compliance, WORM Retention & Contracts ------------------------------

    async def compliance_evidence(self, *, framework: str = "all", workspace_id: str | None = None) -> dict[str, Any]:
        """Build a signed SOC2/ISO27001 compliance evidence bundle."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {"framework": framework}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        res = await connection.http("GET", f"/api/compliance/evidence?{urllib.parse.urlencode(qs)}")
        return res if isinstance(res, dict) else {}

    async def verify_compliance_evidence(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """Verify cryptographic SHA-256 and HMAC signature of a compliance evidence bundle."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/compliance/evidence/verify", body=bundle)
        return res if isinstance(res, dict) else {}

    async def list_retention_locks(self) -> list[dict[str, Any]]:
        """List workspace WORM audit retention locks and legal holds."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/compliance/retention")
        return list(res.get("retention_locks") or []) if isinstance(res, dict) else []

    async def set_retention_lock(
        self,
        workspace_id: str,
        *,
        retain_until: float,
        legal_hold: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Configure or extend a WORM audit retention lock on a workspace."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/compliance/retention",
            body={
                "workspace_id": workspace_id,
                "retain_until": float(retain_until),
                "legal_hold": bool(legal_hold),
                "reason": reason,
            },
        )
        return res if isinstance(res, dict) else {}

    async def event_catalog(self) -> dict[str, Any]:
        """Fetch canonical webhook/SSE JSON Schema event catalog."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/system/events/catalog")
        return res if isinstance(res, dict) else {}

    async def create_response(
        self,
        model: str,
        input_value: Any,
        *,
        instructions: str | None = None,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Call OpenAI Responses-compatible ``POST /v1/responses``."""
        connection = await self._connected()
        body: dict[str, Any] = {"model": model, "input": input_value}
        if instructions is not None:
            body["instructions"] = instructions
        if previous_response_id is not None:
            body["previous_response_id"] = previous_response_id
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        res = await connection.http("POST", "/v1/responses", body=body)
        return res if isinstance(res, dict) else {}

    async def create_anthropic_message(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Call Anthropic Messages-compatible ``POST /v1/messages``."""
        connection = await self._connected()
        body: dict[str, Any] = {"model": model, "messages": messages}
        if system is not None:
            body["system"] = system
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        res = await connection.http("POST", "/v1/messages", body=body)
        return res if isinstance(res, dict) else {}

    async def create_swarm(
        self,
        tasks: list[dict[str, Any]],
        *,
        project_id: str = "default",
        session_id: str | None = None,
        max_concurrency: int = 4,
        total_budget_usd: float | None = None,
        auto_merge: bool = False,
        source_repo: str | None = None,
        base_ref: str = "HEAD",
        integration_branch: str | None = None,
    ) -> dict[str, Any]:
        """Create and enqueue a distributed multi-agent DAG swarm."""
        connection = await self._connected()
        body: dict[str, Any] = {
            "project_id": project_id,
            "tasks": list(tasks),
            "max_concurrency": max_concurrency,
            "auto_merge": auto_merge,
            "base_ref": base_ref,
        }
        if session_id is not None:
            body["session_id"] = session_id
        if total_budget_usd is not None:
            body["total_budget_usd"] = total_budget_usd
        if source_repo is not None:
            body["source_repo"] = source_repo
        if integration_branch is not None:
            body["integration_branch"] = integration_branch
        res = await connection.http("POST", "/api/swarms", body=body)
        return res if isinstance(res, dict) else {}

    async def list_swarms(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List distributed swarm runs visible to the caller."""
        connection = await self._connected()
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        res = await connection.http("GET", f"/api/swarms{suffix}")
        return list(res.get("swarms") or []) if isinstance(res, dict) else []

    async def get_swarm(self, swarm_id: str) -> dict[str, Any]:
        """Fetch one distributed swarm run by ID."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/swarms/{_quote(swarm_id)}")
        return res if isinstance(res, dict) else {}

    async def cancel_swarm(self, swarm_id: str) -> dict[str, Any]:
        """Cancel a queued or running distributed swarm."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/swarms/{_quote(swarm_id)}/cancel", body={})
        return res if isinstance(res, dict) else {}

    async def list_workers(self) -> dict[str, Any]:
        """List registered backend workers and cluster queue summary."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/system/workers")
        return res if isinstance(res, dict) else {}

    async def drain_worker(self, worker_id: str) -> dict[str, Any]:
        """Mark a backend worker node as draining."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/system/workers/{_quote(worker_id)}/drain", body={})
        return res if isinstance(res, dict) else {}

    # -- Wave 13 enterprise APIs (Files, Batches, Sandboxes, Watchdog, Rollouts, Guardrails, SAML) --

    async def upload_file(
        self,
        filename: str,
        *,
        content: str | bytes | None = None,
        content_base64: str | None = None,
        purpose: str = "user_data",
        mime_type: str | None = None,
    ) -> dict[str, Any]:
        """Upload a tenant-scoped file via ``POST /v1/files``."""
        import base64 as _base64

        body: dict[str, Any] = {"filename": str(filename), "purpose": str(purpose)}
        if mime_type is not None:
            body["mime_type"] = mime_type
        if content_base64 is not None:
            body["content_base64"] = content_base64
        elif isinstance(content, (bytes, bytearray)):
            body["content_base64"] = _base64.b64encode(bytes(content)).decode("ascii")
        else:
            body["content"] = str(content or "")
        connection = await self._connected()
        res = await connection.http("POST", "/v1/files", body=body)
        return res if isinstance(res, dict) else {}

    async def list_files(
        self,
        *,
        purpose: str | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict[str, Any]:
        """List uploaded files via ``GET /v1/files``."""
        params = [f"limit={int(limit)}"]
        if purpose:
            params.append(f"purpose={_quote(purpose)}")
        if after:
            params.append(f"after={_quote(after)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/files?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def get_file(self, file_id: str) -> dict[str, Any]:
        """Retrieve file metadata via ``GET /v1/files/{file_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/files/{_quote(file_id)}")
        return res if isinstance(res, dict) else {}

    async def get_file_content(self, file_id: str) -> Any:
        """Download file content via ``GET /v1/files/{file_id}/content``."""
        connection = await self._connected()
        return await connection.http("GET", f"/v1/files/{_quote(file_id)}/content")

    async def delete_file(self, file_id: str) -> dict[str, Any]:
        """Delete a file via ``DELETE /v1/files/{file_id}``."""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/v1/files/{_quote(file_id)}")
        return res if isinstance(res, dict) else {}

    async def create_batch(
        self,
        input_file_id: str,
        endpoint: str,
        *,
        completion_window: str = "24h",
        metadata: dict[str, Any] | None = None,
        execute_immediately: bool = True,
    ) -> dict[str, Any]:
        """Create and optionally execute a batch job via ``POST /v1/batches``."""
        body: dict[str, Any] = {
            "input_file_id": input_file_id,
            "endpoint": endpoint,
            "completion_window": completion_window,
            "execute_immediately": bool(execute_immediately),
        }
        if metadata is not None:
            body["metadata"] = metadata
        connection = await self._connected()
        res = await connection.http("POST", "/v1/batches", body=body)
        return res if isinstance(res, dict) else {}

    async def list_batches(self, *, limit: int = 20, after: str | None = None) -> dict[str, Any]:
        """List batch jobs via ``GET /v1/batches``."""
        params = [f"limit={int(limit)}"]
        if after:
            params.append(f"after={_quote(after)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/batches?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def get_batch(self, batch_id: str) -> dict[str, Any]:
        """Retrieve a batch job via ``GET /v1/batches/{batch_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/batches/{_quote(batch_id)}")
        return res if isinstance(res, dict) else {}

    async def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        """Cancel a batch job via ``POST /v1/batches/{batch_id}/cancel``."""
        connection = await self._connected()
        res = await connection.http("POST", f"/v1/batches/{_quote(batch_id)}/cancel", body={})
        return res if isinstance(res, dict) else {}

    async def create_sandbox(
        self,
        *,
        driver: str = "local_cow",
        workspace_id: str | None = None,
        image: str | None = None,
        memory_mb: int = 512,
        cpus: float = 1.0,
        network_enabled: bool = True,
        allowed_domains: dict[str, str] | list[str] | None = None,
        allowed_ports: list[int] | None = None,
        ttl_s: float = 3600.0,
        metadata: dict[str, Any] | None = None,
        driver_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a managed sandbox via ``POST /api/sandboxes``."""
        body: dict[str, Any] = {
            "driver": driver,
            "memory_mb": int(memory_mb),
            "cpus": float(cpus),
            "network_enabled": bool(network_enabled),
            "ttl_s": float(ttl_s),
        }
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        if image is not None:
            body["image"] = image
        if allowed_domains is not None:
            body["allowed_domains"] = (
                dict(allowed_domains)
                if isinstance(allowed_domains, dict)
                else {str(host): "allow" for host in allowed_domains}
            )
        if allowed_ports is not None:
            body["allowed_ports"] = [int(p) for p in allowed_ports]
        if metadata is not None:
            body["metadata"] = metadata
        if driver_options is not None:
            body["driver_options"] = driver_options
        connection = await self._connected()
        res = await connection.http("POST", "/api/sandboxes", body=body)
        return res if isinstance(res, dict) else {}

    async def list_sandboxes(self, *, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        """List managed sandboxes via ``GET /api/sandboxes``."""
        params = [f"limit={int(limit)}"]
        if status:
            params.append(f"status={_quote(status)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def get_sandbox(self, sandbox_id: str) -> dict[str, Any]:
        """Retrieve sandbox metadata via ``GET /api/sandboxes/{sandbox_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/{_quote(sandbox_id)}")
        return res if isinstance(res, dict) else {}

    async def exec_sandbox(
        self,
        sandbox_id: str,
        command: str,
        *,
        timeout_s: float = 30.0,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command inside a sandbox via ``POST /api/sandboxes/{sandbox_id}/exec``."""
        body: dict[str, Any] = {"command": command, "timeout_s": float(timeout_s)}
        if cwd is not None:
            body["cwd"] = cwd
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/exec", body=body)
        return res if isinstance(res, dict) else {}

    async def snapshot_sandbox(self, sandbox_id: str, *, label: str | None = None) -> dict[str, Any]:
        """Create a CoW snapshot of a sandbox via ``POST /api/sandboxes/{sandbox_id}/snapshot``."""
        body: dict[str, Any] = {}
        if label is not None:
            body["label"] = label
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/snapshot", body=body)
        return res if isinstance(res, dict) else {}

    async def fork_sandbox(self, sandbox_id: str, *, snapshot_id: str | None = None) -> dict[str, Any]:
        """Fork a sandbox from current state or snapshot via ``POST /api/sandboxes/{sandbox_id}/fork``."""
        body: dict[str, Any] = {}
        if snapshot_id is not None:
            body["snapshot_id"] = snapshot_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/fork", body=body)
        return res if isinstance(res, dict) else {}

    async def list_sandbox_snapshots(self, sandbox_id: str) -> dict[str, Any]:
        """List CoW snapshots for a sandbox via ``GET /api/sandboxes/{sandbox_id}/snapshots``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/{_quote(sandbox_id)}/snapshots")
        return res if isinstance(res, dict) else {}

    async def check_sandbox_egress(
        self,
        sandbox_id: str,
        host: str,
        *,
        port: int = 443,
        resolved_ips: list[str] | None = None,
    ) -> dict[str, Any]:
        """Evaluate outbound egress policy for a sandbox via ``POST /api/sandboxes/{sandbox_id}/egress-check``."""
        body: dict[str, Any] = {"host": host, "port": int(port)}
        if resolved_ips is not None:
            body["resolved_ips"] = list(resolved_ips)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/egress-check", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_sandbox(self, sandbox_id: str) -> dict[str, Any]:
        """Delete a sandbox via ``DELETE /api/sandboxes/{sandbox_id}``."""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/sandboxes/{_quote(sandbox_id)}")
        return res if isinstance(res, dict) else {}

    async def create_pr_watchdog_run(
        self,
        repo_path: str,
        branch: str,
        *,
        base_branch: str = "main",
        pr_number: int | None = None,
        workspace_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Create an autonomous PR watchdog run via ``POST /api/pr-watchdog/runs``."""
        body: dict[str, Any] = {
            "repo_path": repo_path,
            "branch": branch,
            "base_branch": base_branch,
            "max_repair_attempts": int(max_repair_attempts),
            "max_cost_usd": float(max_cost_usd),
        }
        if pr_number is not None:
            body["pr_number"] = int(pr_number)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/pr-watchdog/runs", body=body)
        return res if isinstance(res, dict) else {}

    async def list_pr_watchdog_runs(self, *, limit: int = 50) -> dict[str, Any]:
        """List PR watchdog runs via ``GET /api/pr-watchdog/runs``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/pr-watchdog/runs?limit={int(limit)}")
        return res if isinstance(res, dict) else {}

    async def get_pr_watchdog_run(self, run_id: str) -> dict[str, Any]:
        """Retrieve one PR watchdog run via ``GET /api/pr-watchdog/runs/{run_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/pr-watchdog/runs/{_quote(run_id)}")
        return res if isinstance(res, dict) else {}

    async def evaluate_pr_watchdog_run(self, run_id: str) -> dict[str, Any]:
        """Evaluate and optionally trigger self-repair for a PR watchdog run."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/pr-watchdog/runs/{_quote(run_id)}/evaluate", body={})
        return res if isinstance(res, dict) else {}

    async def routing_health(self) -> dict[str, Any]:
        """Return cross-worker adaptive model router SLA health via ``GET /api/routing/health``."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/routing/health")
        return res if isinstance(res, dict) else {}

    async def set_prompt_rollout(
        self,
        prompt_name: str,
        *,
        baseline_version: int = 1,
        canary_version: int | None = None,
        canary_percent: int = 0,
        min_samples: int = 20,
        max_error_rate: float = 0.05,
        max_p95_latency_ms: float = 5000.0,
        auto_rollback: bool = True,
        workspace_id: str | None = None,
        clear_outcomes: bool = True,
    ) -> dict[str, Any]:
        """Configure prompt canary traffic splitting and SLA rollback rules."""
        body: dict[str, Any] = {
            "baseline_version": int(baseline_version),
            "canary_percent": int(canary_percent),
            "min_samples": int(min_samples),
            "max_error_rate": float(max_error_rate),
            "max_p95_latency_ms": float(max_p95_latency_ms),
            "auto_rollback": bool(auto_rollback),
            "clear_outcomes": bool(clear_outcomes),
        }
        if canary_version is not None:
            body["canary_version"] = int(canary_version)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/analytics/prompts/{_quote(prompt_name)}/rollout", body=body)
        return res if isinstance(res, dict) else {}

    async def get_prompt_rollout(self, prompt_name: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Retrieve prompt canary rollout configuration and live stats."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/analytics/prompts/{_quote(prompt_name)}/rollout{suffix}")
        return res if isinstance(res, dict) else {}

    async def resolve_prompt(
        self,
        prompt_name: str,
        *,
        sticky_key: str | None = None,
        default_version: int = 1,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve baseline vs. canary version for a prompt deterministically."""
        body: dict[str, Any] = {"default_version": int(default_version)}
        if sticky_key is not None:
            body["sticky_key"] = sticky_key
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/prompts/{_quote(prompt_name)}/resolve", body=body)
        return res if isinstance(res, dict) else {}

    async def evaluate_prompt_rollout(
        self,
        prompt_name: str,
        *,
        version: int | None = None,
        ok: bool | None = None,
        latency_ms: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an optional prompt outcome and evaluate canary SLA thresholds."""
        body: dict[str, Any] = {}
        if version is not None:
            body["version"] = int(version)
        if ok is not None:
            body["ok"] = bool(ok)
        if latency_ms is not None:
            body["latency_ms"] = float(latency_ms)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/prompts/{_quote(prompt_name)}/rollout/evaluate", body=body)
        return res if isinstance(res, dict) else {}

    async def evaluate_guardrails(
        self,
        text: str,
        *,
        mode: str = "enforce",
        rules: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        trace_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate text against the online guardrail & rubric judge pipeline."""
        body: dict[str, Any] = {"text": text, "mode": mode}
        if rules is not None:
            body["rules"] = rules
        if context is not None:
            body["context"] = context
        if trace_id is not None:
            body["trace_id"] = trace_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/guardrails/evaluate", body=body)
        return res if isinstance(res, dict) else {}

    async def guardrails_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Return rolling online guardrail evaluation summary metrics."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/guardrails/summary{suffix}")
        return res if isinstance(res, dict) else {}

    async def configure_saml(self, org_id: str, config: dict[str, Any]) -> dict[str, Any]:
        """Create or update SAML 2.0 Service Provider configuration for ``org_id``."""
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/auth/saml/{_quote(org_id)}/config", body=dict(config))
        return res if isinstance(res, dict) else {}

    async def get_saml_config(self, org_id: str) -> dict[str, Any]:
        """Retrieve SAML 2.0 SP configuration for ``org_id`` (secrets redacted)."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/auth/saml/{_quote(org_id)}/config")
        return res if isinstance(res, dict) else {}

    # ---- Wave 14-17B Gateway Routing, FinOps, Quotas, Policies, Sandboxes & Quality ----

    async def get_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def set_routing_policy(
        self,
        *,
        workspace_id: str = "default",
        fallback_chains: dict[str, list[str]] | None = None,
        hedged_models: dict[str, dict[str, Any]] | None = None,
        shadow_mirrors: dict[str, dict[str, Any]] | None = None,
        soft_budget_ratio: float = 0.80,
        downgrade_model_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "soft_budget_ratio": float(soft_budget_ratio),
        }
        if fallback_chains is not None:
            body["fallback_chains"] = dict(fallback_chains)
        if hedged_models is not None:
            body["hedged_models"] = dict(hedged_models)
        if shadow_mirrors is not None:
            body["shadow_mirrors"] = dict(shadow_mirrors)
        if downgrade_model_map is not None:
            body["downgrade_model_map"] = dict(downgrade_model_map)
        connection = await self._connected()
        res = await connection.http("PUT", "/api/routing/policy", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/routing/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def routing_shadow_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/shadow/summary{suffix}")
        return res if isinstance(res, dict) else {}

    async def routing_cache_stats(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/cache/stats{suffix}")
        return res if isinstance(res, dict) else {}

    async def invalidate_routing_cache(self, *, workspace_id: str = "default") -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("POST", "/api/routing/cache/invalidate", body={"workspace_id": workspace_id})
        return res if isinstance(res, dict) else {}

    async def get_cascade_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/cascade/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def set_cascade_routing_policy(
        self,
        *,
        workspace_id: str = "default",
        enabled: bool = True,
        algorithm: str = "linucb",
        alpha: float = 1.0,
        cost_weight: float = 0.35,
        latency_weight: float = 0.15,
        escalation_confidence_threshold: float = 0.65,
        max_cascades: int = 2,
        prefer_mesh_gpu: bool = True,
        tiers: list[dict[str, Any]] | None = None,
        frontier_baseline_model: str = "",
        frontier_baseline_cost_per_1k: float = 0.015,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "enabled": bool(enabled),
            "algorithm": algorithm,
            "alpha": float(alpha),
            "cost_weight": float(cost_weight),
            "latency_weight": float(latency_weight),
            "escalation_confidence_threshold": float(escalation_confidence_threshold),
            "max_cascades": int(max_cascades),
            "prefer_mesh_gpu": bool(prefer_mesh_gpu),
            "frontier_baseline_model": frontier_baseline_model,
            "frontier_baseline_cost_per_1k": float(frontier_baseline_cost_per_1k),
        }
        if tiers is not None:
            body["tiers"] = list(tiers)
        connection = await self._connected()
        res = await connection.http("PUT", "/api/routing/cascade/policy", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_cascade_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/routing/cascade/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def routing_cascade_savings(
        self,
        *,
        workspace_id: str | None = None,
        window_hours: float | None = None,
    ) -> dict[str, Any]:
        params: list[str] = []
        if workspace_id:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if window_hours is not None:
            params.append(f"window_hours={float(window_hours)}")
        suffix = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/cascade/savings{suffix}")
        return res if isinstance(res, dict) else {}

    async def submit_routing_cascade_feedback(
        self,
        decision_id: str,
        *,
        quality_score: float = 1.0,
        accepted: bool | None = None,
        feedback_note: str | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "decision_id": decision_id,
            "quality_score": float(quality_score),
        }
        if accepted is not None:
            body["accepted"] = bool(accepted)
        if feedback_note is not None:
            body["feedback_note"] = feedback_note
        connection = await self._connected()
        res = await connection.http("POST", "/api/routing/cascade/feedback", body=body)
        return res if isinstance(res, dict) else {}

    async def simulate_routing_cascade(
        self,
        prompts: list[Any],
        *,
        workspace_id: str = "default",
        policy: dict[str, Any] | None = None,
        available_models: list[str] | None = None,
        seed: int = 42,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "prompts": list(prompts),
            "seed": int(seed),
        }
        if policy is not None:
            body["policy"] = dict(policy)
        if available_models is not None:
            body["available_models"] = list(available_models)
        connection = await self._connected()
        res = await connection.http("POST", "/api/routing/cascade/simulate", body=body)
        return res if isinstance(res, dict) else {}

    async def replay_trace(
        self,
        trace_id: str,
        *,
        model: str | None = None,
        prompt_name: str | None = None,
        prompt_version: int | None = None,
        dry_run: bool = True,
        override_prompt: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"dry_run": bool(dry_run)}
        if model is not None:
            body["model"] = model
        if prompt_name is not None:
            body["prompt_name"] = prompt_name
        if prompt_version is not None:
            body["prompt_version"] = int(prompt_version)
        if override_prompt is not None:
            body["override_prompt"] = override_prompt
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/traces/{_quote(trace_id)}/replay", body=body)
        return res if isinstance(res, dict) else {}

    async def trace_tree(self, trace_id: str) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("GET", f"/api/analytics/traces/{_quote(trace_id)}/tree")
        return res if isinstance(res, dict) else {}

    async def add_trace_feedback(
        self,
        trace_id: str,
        *,
        rating: str,
        score: float | None = None,
        comment: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"rating": str(rating), "comment": comment}
        if score is not None:
            body["score"] = float(score)
        if tags is not None:
            body["tags"] = list(tags)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/traces/{_quote(trace_id)}/feedback", body=body)
        return res if isinstance(res, dict) else {}

    async def trace_failure_clusters(
        self,
        *,
        workspace_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        params = [f"limit={int(limit)}"]
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/analytics/traces/failure-clusters?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def put_prompt_template(
        self,
        prompt_name: str,
        version: int,
        template_body: str,
        *,
        workspace_id: str = "default",
        mode: str = "append",
    ) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            f"/api/analytics/prompts/{_quote(prompt_name)}/templates/{int(version)}",
            body={"workspace_id": workspace_id, "mode": mode, "template_body": template_body},
        )
        return res if isinstance(res, dict) else {}

    async def get_prompt_template(
        self,
        prompt_name: str,
        version: int,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/analytics/prompts/{_quote(prompt_name)}/templates/{int(version)}{suffix}",
        )
        return res if isinstance(res, dict) else {}

    async def list_quotas(self, *, workspace_id: str | None = None, org_id: str | None = None) -> dict[str, Any]:
        params: list[str] = []
        if workspace_id is not None:
            params.append(f"tenant_id={_quote(workspace_id)}")
        if org_id is not None:
            params.append(f"org_id={_quote(org_id)}")
        suffix = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/identity/quotas{suffix}")
        return res if isinstance(res, dict) else {}

    async def get_quota(self, tenant_id: str) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("GET", f"/api/identity/quotas/{_quote(tenant_id)}")
        return res if isinstance(res, dict) else {}

    async def set_quota(
        self,
        tenant_id: str,
        *,
        rpm: int = 120,
        burst: int = 30,
        max_concurrent: int = 16,
        tpm: int = 0,
        spend_cap_usd: float | None = None,
        soft_budget_ratio: float = 0.80,
        window_seconds: float | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "rpm": int(rpm),
            "burst": int(burst),
            "max_concurrent": int(max_concurrent),
            "tpm": int(tpm),
            "soft_budget_ratio": float(soft_budget_ratio),
        }
        if spend_cap_usd is not None:
            body["spend_cap_usd"] = float(spend_cap_usd)
        if window_seconds is not None:
            body["window_seconds"] = float(window_seconds)
        if org_id is not None:
            body["org_id"] = org_id
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/identity/quotas/{_quote(tenant_id)}", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_quota(self, tenant_id: str) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/identity/quotas/{_quote(tenant_id)}")
        return res if isinstance(res, dict) else {}

    async def rotate_api_key(
        self,
        key_id: str,
        *,
        grace_seconds: float = 3600.0,
        ttl_seconds: float | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"grace_seconds": float(grace_seconds)}
        if ttl_seconds is not None:
            body["ttl_seconds"] = float(ttl_seconds)
        if name is not None:
            body["name"] = name
        connection = await self._connected()
        res = await connection.http("POST", f"/api/auth/keys/{_quote(key_id)}/rotate", body=body)
        return res if isinstance(res, dict) else {}

    async def list_policies(
        self,
        *,
        workspace_id: str | None = None,
        include_global: bool = True,
    ) -> dict[str, Any]:
        params = [f"include_global={'true' if include_global else 'false'}"]
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/policies?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def upsert_policy(
        self,
        *,
        name: str,
        effect: str,
        conditions: dict[str, Any],
        workspace_id: str = "default",
        org_id: str | None = None,
        priority: int = 100,
        reason: str | None = None,
        policy_id: str | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "name": name,
            "effect": effect,
            "conditions": dict(conditions),
            "priority": int(priority),
            "enabled": bool(enabled),
        }
        if policy_id is not None:
            body["policy_id"] = policy_id
        if org_id is not None:
            body["org_id"] = org_id
        if reason is not None:
            body["reason"] = reason
        connection = await self._connected()
        res = await connection.http("POST", "/api/policies", body=body)
        return res if isinstance(res, dict) else {}

    async def evaluate_policy(
        self,
        *,
        action: str,
        actor: dict[str, Any] | None = None,
        resource: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "action": action,
            "resource": dict(resource or {}),
            "context": dict(context or {}),
        }
        if actor is not None:
            body["actor"] = dict(actor)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/policies/evaluate", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_policy(self, policy_id: str) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/policies/{_quote(policy_id)}")
        return res if isinstance(res, dict) else {}

    async def sandbox_write_file(
        self,
        sandbox_id: str,
        path: str,
        content: str,
    ) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            f"/api/sandboxes/{_quote(sandbox_id)}/files",
            body={"path": path, "content": content},
        )
        return res if isinstance(res, dict) else {}

    async def sandbox_read_file(self, sandbox_id: str, path: str) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandboxes/{_quote(sandbox_id)}/files?path={_quote(path)}",
        )
        return res if isinstance(res, dict) else {}

    async def sandbox_list_files(self, sandbox_id: str, *, path: str = ".") -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandboxes/{_quote(sandbox_id)}/files/list?path={_quote(path)}",
        )
        return res if isinstance(res, dict) else {}

    async def sandbox_warm_pool_status(self) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("GET", "/api/sandboxes/warm-pool/status")
        return res if isinstance(res, dict) else {}

    async def configure_sandbox_warm_pool(self, *, profile: str, **kwargs: Any) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            "/api/sandboxes/warm-pool/config",
            body={"profile_key": profile, **kwargs},
        )
        return res if isinstance(res, dict) else {}

    async def fork_workflow_run(
        self,
        execution_id: str,
        *,
        from_step: str,
        override_input: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"from_step": from_step}
        if override_input is not None:
            body["override_input"] = dict(override_input)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/fork", body=body)
        return res if isinstance(res, dict) else {}

    async def workflow_diagram(self, workflow_name: str, *, run_id: str | None = None) -> dict[str, Any]:
        suffix = f"?run_id={_quote(run_id)}" if run_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/workflows/{_quote(workflow_name)}/diagram{suffix}")
        return res if isinstance(res, dict) else {}

    async def list_trigger_dlq(self, *, workspace_id: str | None = None, status: str | None = None) -> dict[str, Any]:
        params: list[str] = []
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if status is not None:
            params.append(f"status={_quote(status)}")
        suffix = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/triggers/dlq{suffix}")
        return res if isinstance(res, dict) else {}

    async def replay_trigger_dlq(self, dlq_id: str) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("POST", f"/api/triggers/dlq/{_quote(dlq_id)}/replay", body={})
        return res if isinstance(res, dict) else {}

    async def test_impact(
        self,
        changed_files: list[str],
        *,
        repo_root: str | None = None,
        depth: int = 3,
        workspace_id: str | None = None,
        exclude_quarantined: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "changed_files": list(changed_files),
            "depth": int(depth),
            "exclude_quarantined": bool(exclude_quarantined),
        }
        if repo_root is not None:
            body["repo_root"] = repo_root
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/tests/impact", body=body)
        return res if isinstance(res, dict) else {}

    async def list_quarantined_tests(
        self,
        *,
        workspace_id: str | None = None,
        quarantined_only: bool = False,
    ) -> dict[str, Any]:
        params = [f"quarantined_only={'true' if quarantined_only else 'false'}"]
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/tests/quarantine?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def record_test_quarantine(
        self,
        test_id: str,
        *,
        passed: bool | None = None,
        quarantined: bool | None = None,
        reason: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"test_id": test_id}
        if passed is not None:
            body["passed"] = bool(passed)
        if quarantined is not None:
            body["quarantined"] = bool(quarantined)
        if reason is not None:
            body["reason"] = reason
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/tests/quarantine", body=body)
        return res if isinstance(res, dict) else {}

    async def healthz_live(self) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("GET", "/healthz/live")
        return res if isinstance(res, dict) else {}

    async def healthz_ready(self) -> dict[str, Any]:
        from .errors import RequestError

        connection = await self._connected()
        try:
            res = await connection.http("GET", "/healthz/ready")
            return res if isinstance(res, dict) else {}
        except RequestError as exc:
            if exc.status == 503 and isinstance(exc.payload, dict):
                return exc.payload
            raise

    async def list_provider_pools(
        self,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        params: list[str] = []
        if scope_type is not None:
            params.append(f"scope_type={_quote(scope_type)}")
        if scope_id is not None:
            params.append(f"scope_id={_quote(scope_id)}")
        if provider is not None:
            params.append(f"provider={_quote(provider)}")
        qs = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/identity/provider-pools{qs}")
        return res if isinstance(res, dict) else {}

    async def create_provider_pool_deployment(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str,
        provider: str,
        api_key: str | None = None,
        secret_name: str | None = None,
        deployment_id: str | None = None,
        label: str = "",
        base_url: str = "",
        region: str = "",
        model_alias: str = "",
        headers: dict[str, str] | None = None,
        weight: int = 100,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        billing_mode: str = "byok",
        markup_bps: int = 0,
        priority: int = 100,
        enabled: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "scope_type": scope_type,
            "scope_id": scope_id,
            "provider": provider,
            "label": label,
            "base_url": base_url,
            "region": region,
            "model_alias": model_alias,
            "headers": dict(headers or {}),
            "weight": int(weight),
            "rpm_limit": rpm_limit,
            "tpm_limit": tpm_limit,
            "billing_mode": billing_mode,
            "markup_bps": int(markup_bps),
            "priority": int(priority),
            "enabled": bool(enabled),
        }
        if api_key is not None:
            body["api_key"] = api_key
        if secret_name is not None:
            body["secret_name"] = secret_name
        if deployment_id is not None:
            body["deployment_id"] = deployment_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/identity/provider-pools", body=body)
        return res if isinstance(res, dict) else {}

    async def update_provider_pool_deployment(
        self,
        deployment_id: str,
        **fields: Any,
    ) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http(
            "PATCH",
            f"/api/identity/provider-pools/{_quote(deployment_id)}",
            body=fields,
        )
        return res if isinstance(res, dict) else {}

    async def delete_provider_pool_deployment(
        self,
        deployment_id: str,
        *,
        delete_secret: bool = False,
    ) -> dict[str, Any]:
        qs = "?delete_secret=true" if delete_secret else ""
        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/identity/provider-pools/{_quote(deployment_id)}{qs}",
        )
        return res if isinstance(res, dict) else {}

    async def set_provider_pool_policy(
        self,
        scope_type: str,
        scope_id: str,
        provider: str = "*",
        *,
        byok_only: bool = False,
    ) -> dict[str, Any]:
        body = {
            "scope_type": scope_type,
            "scope_id": scope_id,
            "provider": provider,
            "byok_only": bool(byok_only),
        }
        connection = await self._connected()
        res = await connection.http("PUT", "/api/identity/provider-pools/policy", body=body)
        return res if isinstance(res, dict) else {}

    async def test_provider_pool_deployment(self, deployment_id: str) -> dict[str, Any]:
        connection = await self._connected()
        res = await connection.http("POST", f"/api/identity/provider-pools/{_quote(deployment_id)}/test")
        return res if isinstance(res, dict) else {}

    async def get_usage_chargeback(
        self,
        *,
        group_by: str = "workspace",
        since: float | None = None,
        until: float | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        params = [f"group_by={_quote(group_by)}"]
        if since is not None:
            params.append(f"since={float(since)}")
        if until is not None:
            params.append(f"until={float(until)}")
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if org_id is not None:
            params.append(f"org_id={_quote(org_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/usage/chargeback?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def cancel_workflow_run(
        self,
        execution_id: str,
        *,
        reason: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if reason is not None:
            body["reason"] = reason
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/cancel", body=body)
        return res if isinstance(res, dict) else {}

    async def signal_workflow_run(
        self,
        execution_id: str,
        signal_key: str,
        *,
        payload: Any = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"signal_key": signal_key, "payload": payload}
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/signal", body=body)
        return res if isinstance(res, dict) else {}

    async def query_workflow_run(
        self,
        execution_id: str,
        query_name: str,
        *,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"query_name": query_name, "args": dict(args or {})}
        connection = await self._connected()
        res = await connection.http("POST", f"/api/workflows/runs/{_quote(execution_id)}/query", body=body)
        return res if isinstance(res, dict) else {}

    async def invalidate_workflow_cache(
        self,
        workflow_name: str,
        *,
        step_name: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        params: list[str] = []
        if step_name is not None:
            params.append(f"step_name={_quote(step_name)}")
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        qs = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/workflows/{_quote(workflow_name)}/cache{qs}")
        return res if isinstance(res, dict) else {}

    async def create_sandbox_volume(
        self,
        name: str,
        *,
        region: str | None = None,
        max_size_mb: int = 1024,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a persistent named sandbox volume."""
        body: dict[str, Any] = {"name": name, "max_size_mb": int(max_size_mb)}
        if region is not None:
            body["region"] = region
        if metadata is not None:
            body["metadata"] = metadata
        connection = await self._connected()
        res = await connection.http("POST", "/api/sandboxes/volumes", body=body)
        return res if isinstance(res, dict) else {}

    async def list_sandbox_volumes(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List persistent sandbox volumes visible to the caller."""
        params: list[str] = []
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if org_id is not None:
            params.append(f"org_id={_quote(org_id)}")
        qs = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/volumes{qs}")
        if isinstance(res, dict) and isinstance(res.get("volumes"), list):
            return [item for item in res["volumes"] if isinstance(item, dict)]
        return []

    async def delete_sandbox_volume(
        self,
        volume_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Delete a persistent sandbox volume."""
        qs = "?force=true" if force else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/sandboxes/volumes/{_quote(volume_id)}{qs}")
        return res if isinstance(res, dict) else {}

    async def snapshot_sandbox_volume(
        self,
        volume_id: str,
        *,
        label: str = "",
    ) -> dict[str, Any]:
        """Create a point-in-time tar.gz snapshot of a sandbox volume."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/volumes/{_quote(volume_id)}/snapshots",
            body={"label": label},
        )
        return res if isinstance(res, dict) else {}

    async def expose_sandbox_port(
        self,
        sandbox_id: str,
        port: int,
        *,
        ttl_s: float = 3600.0,
        target_host: str = "127.0.0.1",
        target_port: int | None = None,
        label: str = "",
    ) -> dict[str, Any]:
        """Expose a sandbox loopback port and return a signed preview token."""
        body: dict[str, Any] = {
            "port": int(port),
            "ttl_s": float(ttl_s),
            "target_host": target_host,
            "label": label,
        }
        if target_port is not None:
            body["target_port"] = int(target_port)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{_quote(sandbox_id)}/ports",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_sandbox_ports(self, sandbox_id: str) -> list[dict[str, Any]]:
        """List active exposed preview ports for a sandbox."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/{_quote(sandbox_id)}/ports")
        if isinstance(res, dict) and isinstance(res.get("ports"), list):
            return [item for item in res["ports"] if isinstance(item, dict)]
        return []

    async def revoke_sandbox_port(self, sandbox_id: str, port: int) -> dict[str, Any]:
        """Revoke an exposed preview port and invalidate its preview tokens."""
        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/sandboxes/{_quote(sandbox_id)}/ports/{int(port)}",
        )
        return res if isinstance(res, dict) else {}

    async def semantic_code_search(
        self,
        query: str,
        *,
        root: str | None = None,
        kind: str | None = None,
        limit: int = 20,
        focus_paths: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Search indexed symbols semantically with fused BM25 + PageRank + embedding RRF."""
        body: dict[str, Any] = {"query": query, "limit": int(limit)}
        if root is not None:
            body["root"] = root
        if kind is not None:
            body["kind"] = kind
        if focus_paths is not None:
            body["focus_paths"] = list(focus_paths)
        connection = await self._connected()
        res = await connection.http("POST", "/api/code/semantic-search", body=body)
        return res if isinstance(res, dict) else {}

    async def get_execution_envelope(self, execution_id: str) -> dict[str, Any]:
        """Retrieve budget envelope status and hierarchical usage counters for *execution_id*."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/executions/{_quote(execution_id)}/envelope")
        return res if isinstance(res, dict) else {}

    async def get_a2a_agent_card(self) -> dict[str, Any]:
        """Fetch this OpenProgram instance's public A2A v0.3/v1.0 AgentCard."""
        connection = await self._connected()
        res = await connection.http("GET", "/.well-known/agent-card.json")
        return res if isinstance(res, dict) else {}

    async def send_a2a_message(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send an A2A ``message/send`` RPC call to this instance's ``/a2a`` endpoint."""
        msg: dict[str, Any] = {
            "role": "user",
            "parts": [{"kind": "text", "text": str(text)}],
        }
        if context_id is not None:
            msg["contextId"] = context_id
        if task_id is not None:
            msg["taskId"] = task_id
        params: dict[str, Any] = {"message": msg}
        if metadata is not None:
            params["metadata"] = dict(metadata)
        res = await self._a2a_rpc("message/send", params)
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def _a2a_rpc(self, method: str, params: dict[str, Any]) -> Any:
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/a2a",
            body={
                "jsonrpc": "2.0",
                "id": f"sdk-{uuid.uuid4().hex[:8]}",
                "method": method,
                "params": params,
            },
        )
        if isinstance(res, dict) and res.get("error") is not None:
            err = res["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = str(err.get("code") or "a2a_rpc_error") if isinstance(err, dict) else "a2a_rpc_error"
            raise RequestError(str(msg or "A2A RPC error"), status=400, code=code, payload=res)
        return res

    async def _stream_a2a_sse(self, method: str, params: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        import json
        import time
        import httpx
        from openprogram.state.trace_context import current_traceparent

        connection = await self._connected()
        url = f"{connection.endpoint.origin.rstrip('/')}/a2a"
        hdrs = {
            "Authorization": f"Bearer {connection.endpoint.token}",
            "Accept": "text/event-stream",
        }
        if tp := current_traceparent():
            hdrs["traceparent"] = tp
        req = {
            "jsonrpc": "2.0",
            "id": f"sdk-{uuid.uuid4().hex[:8]}",
            "method": method,
            "params": params,
        }
        deadline = time.monotonic() + 120.0
        events_seen = 0
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(None, connect=10.0),
            follow_redirects=False,
        ) as client:
            async with client.stream("POST", url, headers=hdrs, json=req) as resp:
                if resp.status_code >= 400:
                    body = await resp.aread()
                    raise RequestError(
                        f"A2A stream HTTP {resp.status_code}: {body.decode('utf-8', errors='replace')[:256]}",
                        status=resp.status_code,
                        code="a2a_stream_http_error",
                    )
                async for line in resp.aiter_lines():
                    if time.monotonic() > deadline:
                        raise RequestError("A2A stream exceeded timeout", status=504, code="a2a_stream_timeout")
                    if len(line.encode("utf-8")) > 1_048_576:
                        raise RequestError("A2A SSE frame exceeded size limit", status=502, code="a2a_stream_frame_too_large")
                    clean = line.strip()
                    if not clean.startswith("data:"):
                        continue
                    data_str = clean[5:].strip()
                    if not data_str:
                        continue
                    events_seen += 1
                    if events_seen > 10_000:
                        raise RequestError("A2A stream exceeded event limit", status=502, code="a2a_stream_overflow")
                    try:
                        parsed = json.loads(data_str)
                    except ValueError as exc:
                        raise RequestError(f"invalid A2A SSE JSON frame: {exc}", status=502, code="a2a_stream_parse_error") from exc
                    if isinstance(parsed, dict):
                        if parsed.get("error") is not None:
                            err = parsed["error"]
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            code = str(err.get("code") or "a2a_rpc_error") if isinstance(err, dict) else "a2a_rpc_error"
                            raise RequestError(str(msg or "A2A stream error"), status=400, code=code, payload=parsed)
                        if "result" in parsed and isinstance(parsed["result"], dict):
                            yield parsed["result"]

    async def stream_a2a_message(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream A2A ``message/stream`` status/artifact events as async dicts."""
        msg: dict[str, Any] = {
            "role": "user",
            "parts": [{"kind": "text", "text": str(text)}],
        }
        if context_id is not None:
            msg["contextId"] = context_id
        if task_id is not None:
            msg["taskId"] = task_id
        params: dict[str, Any] = {"message": msg}
        if metadata is not None:
            params["metadata"] = dict(metadata)
        async for ev_item in self._stream_a2a_sse("message/stream", params):
            yield ev_item

    async def resubscribe_a2a_task(self, task_id: str) -> AsyncIterator[dict[str, Any]]:
        """Resubscribe to SSE events for an active A2A task (``tasks/resubscribe``)."""
        async for ev_item in self._stream_a2a_sse("tasks/resubscribe", {"id": task_id}):
            yield ev_item

    async def set_a2a_push_config(
        self,
        task_id: str,
        push_notification_config: dict[str, Any],
    ) -> dict[str, Any]:
        """Configure webhook push notifications for an A2A task."""
        res = await self._a2a_rpc(
            "tasks/pushNotificationConfig/set",
            {"id": task_id, "pushNotificationConfig": dict(push_notification_config)},
        )
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def get_a2a_push_config(
        self,
        task_id: str,
        *,
        config_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch an A2A task push notification configuration."""
        params: dict[str, Any] = {"id": task_id}
        if config_id is not None:
            params["pushNotificationConfigId"] = config_id
        res = await self._a2a_rpc("tasks/pushNotificationConfig/get", params)
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def list_a2a_push_configs(self, task_id: str) -> list[dict[str, Any]]:
        """List push notification configurations for an A2A task."""
        res = await self._a2a_rpc("tasks/pushNotificationConfig/list", {"id": task_id})
        if isinstance(res, dict):
            inner = res.get("result")
            if isinstance(inner, list):
                return list(inner)
            if isinstance(inner, dict) and isinstance(inner.get("configs"), list):
                return list(inner["configs"])
        return []

    async def delete_a2a_push_config(self, task_id: str, config_id: str) -> dict[str, Any]:
        """Delete an A2A task push notification configuration."""
        res = await self._a2a_rpc(
            "tasks/pushNotificationConfig/delete",
            {"id": task_id, "pushNotificationConfigId": config_id},
        )
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def get_a2a_task(self, task_id: str) -> dict[str, Any]:
        """Fetch one A2A task by ``task_id``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/a2a/tasks/{_quote(task_id)}")
        return res.get("task") if isinstance(res, dict) and isinstance(res.get("task"), dict) else (res if isinstance(res, dict) else {})

    async def list_a2a_tasks(
        self,
        *,
        context_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List workspace-scoped A2A tasks."""
        qs = [f"limit={int(limit)}"]
        if context_id is not None:
            qs.append(f"context_id={_quote(context_id)}")
        if status is not None:
            qs.append(f"status={_quote(status)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/a2a/tasks?{'&'.join(qs)}")
        if isinstance(res, dict) and isinstance(res.get("tasks"), list):
            return list(res["tasks"])
        return []

    async def cancel_a2a_task(self, task_id: str) -> dict[str, Any]:
        """Cancel an active A2A task."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/a2a/tasks/{_quote(task_id)}/cancel", body={})
        return res.get("task") if isinstance(res, dict) and isinstance(res.get("task"), dict) else (res if isinstance(res, dict) else {})

    async def discover_remote_a2a_agent(self, base_url: str) -> dict[str, Any]:
        """Discover an external A2A agent card via SSRF-checked server discovery."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/a2a/remote/discover", body={"base_url": base_url})
        return res.get("card") if isinstance(res, dict) and isinstance(res.get("card"), dict) else (res if isinstance(res, dict) else {})

    async def invoke_remote_a2a_agent(
        self,
        agent_url: str,
        text: str,
        *,
        context_id: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a remote A2A agent endpoint via SSRF-checked server proxy."""
        body: dict[str, Any] = {"agent_url": agent_url, "text": text}
        if context_id is not None:
            body["context_id"] = context_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/a2a/remote/send", body=body)
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def list_mcp_elicitations(self) -> list[dict[str, Any]]:
        """List pending client-side MCP elicitation prompts."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mcp/elicitations")
        if isinstance(res, dict) and isinstance(res.get("elicitations"), list):
            return list(res["elicitations"])
        return []

    async def respond_mcp_elicitation(
        self,
        elicitation_id: str,
        action: str,
        *,
        content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve a pending MCP elicitation prompt (accept / decline / cancel)."""
        body: dict[str, Any] = {"action": action}
        if content is not None:
            body["content"] = dict(content)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mcp/elicitations/{_quote(elicitation_id)}/respond",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def get_mesh_status(self) -> dict[str, Any]:
        """Retrieve local node identity, mesh topology & outbox status."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/status")
        return res if isinstance(res, dict) else {}

    async def create_mesh_pairing(
        self,
        *,
        label: str | None = None,
        permissions: list[str] | tuple[str, ...] | None = None,
        auto_mesh: bool = True,
    ) -> dict[str, Any]:
        """Mint a single-use mutual pairing code & multi-route link for another computer."""
        body: dict[str, Any] = {"auto_mesh": bool(auto_mesh)}
        if label is not None:
            body["label"] = label
        if permissions is not None:
            body["permissions"] = list(permissions)
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/pairings", body=body)
        return res if isinstance(res, dict) else {}

    async def join_mesh(
        self,
        remote_url: str,
        code: str | None = None,
        *,
        local_routes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Symmetrically pair with another computer and transitively join its N-node mesh."""
        body: dict[str, Any] = {"remote_url": remote_url}
        if code is not None:
            body["code"] = code
        if local_routes is not None:
            body["local_routes"] = list(local_routes)
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/join", body=body)
        return res if isinstance(res, dict) else {}

    async def list_mesh_peers(self) -> list[dict[str, Any]]:
        """List paired computers in the mesh with status & permissions."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/peers")
        return list(res["peers"]) if isinstance(res, dict) and isinstance(res.get("peers"), list) else []

    async def revoke_mesh_peer(self, node_id: str, *, reason: str = "") -> dict[str, Any]:
        """Revoke a peer computer across the entire N-node mesh."""
        q = f"?reason={_quote(reason)}" if reason else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/mesh/peers/{_quote(node_id)}{q}")
        return res if isinstance(res, dict) else {}

    async def list_mesh_projects(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        """List unified projects across all paired computers."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/projects?include_offline={'true' if include_offline else 'false'}")
        return list(res["projects"]) if isinstance(res, dict) and isinstance(res.get("projects"), list) else []

    async def list_mesh_sessions(
        self,
        *,
        mesh_project_id: str | None = None,
        include_offline: bool = True,
    ) -> list[dict[str, Any]]:
        """List unified conversations across all paired computers."""
        qs = [f"include_offline={'true' if include_offline else 'false'}"]
        if mesh_project_id is not None:
            qs.append(f"mesh_project_id={_quote(mesh_project_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/sessions?{'&'.join(qs)}")
        return list(res["sessions"]) if isinstance(res, dict) and isinstance(res.get("sessions"), list) else []

    async def send_mesh_message(
        self,
        session_id: str,
        content: str,
        *,
        target_node_id: str | None = None,
        mesh_project_id: str | None = None,
        client_msg_id: str | None = None,
        queue_if_offline: bool = True,
    ) -> dict[str, Any]:
        """Send an idempotent message from any computer to any session in the mesh."""
        body: dict[str, Any] = {
            "session_id": session_id,
            "content": content,
            "queue_if_offline": bool(queue_if_offline),
        }
        if target_node_id is not None:
            body["target_node_id"] = target_node_id
        if mesh_project_id is not None:
            body["mesh_project_id"] = mesh_project_id
        if client_msg_id is not None:
            body["client_msg_id"] = client_msg_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/messages", body=body)
        return res if isinstance(res, dict) else {}

    async def put_mesh_state(self, namespace: str, key: str, value: Any) -> dict[str, Any]:
        """Write an LWW-CRDT shared state entry replicated across the mesh."""
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/mesh/state/{_quote(namespace)}/{_quote(key)}", body={"value": value})
        return res.get("entry") if isinstance(res, dict) and isinstance(res.get("entry"), dict) else (res if isinstance(res, dict) else {})

    async def search_mesh(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        """Search unified projects, sessions & shared memory across all paired computers."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/search", body={"query": query, "limit": int(limit)})
        return res if isinstance(res, dict) else {}

    async def mesh_node_file_op(
        self,
        node_id: str,
        action: str,
        *,
        project_id: str,
        path: str = "",
        content: str | None = None,
        pattern: str | None = None,
        max_bytes: int = 262_144,
    ) -> dict[str, Any]:
        """Execute a project-confined filesystem operation on any paired computer."""
        body: dict[str, Any] = {
            "project_id": project_id,
            "path": path,
            "max_bytes": int(max_bytes),
        }
        if content is not None:
            body["content"] = content
        if pattern is not None:
            body["pattern"] = pattern
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/nodes/{_quote(node_id)}/files/{_quote(action)}",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def mesh_node_exec(
        self,
        node_id: str,
        *,
        project_id: str,
        command: list[str],
        timeout_s: float = 30.0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute an audited command inside a registered project on any opt-in mesh node."""
        body: dict[str, Any] = {
            "project_id": project_id,
            "command": list(command),
            "timeout_s": float(timeout_s),
        }
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/nodes/{_quote(node_id)}/exec",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def mesh_get_exec_job(self, node_id: str, job_id: str) -> dict[str, Any]:
        """Fetch an audited remote execution job record from a mesh node."""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/mesh/nodes/{_quote(node_id)}/exec/{_quote(job_id)}",
        )
        return res.get("job") if isinstance(res, dict) and isinstance(res.get("job"), dict) else (res if isinstance(res, dict) else {})

    async def mesh_handoff_session(
        self,
        session_id: str,
        target_node_id: str,
        *,
        include_git_diff: bool = True,
        apply_patch: bool = False,
    ) -> dict[str, Any]:
        """Atomically transfer a session and optional git patch to another computer in the mesh."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/sessions/{_quote(session_id)}/handoff",
            body={
                "target_node_id": target_node_id,
                "include_git_diff": bool(include_git_diff),
                "apply_patch": bool(apply_patch),
            },
        )
        return res if isinstance(res, dict) else {}

    async def mesh_list_handoffs(self, *, session_id: str | None = None) -> list[dict[str, Any]]:
        """List recorded session handoffs across the mesh."""
        q = f"?session_id={_quote(session_id)}" if session_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/handoffs{q}")
        return list(res["handoffs"]) if isinstance(res, dict) and isinstance(res.get("handoffs"), list) else []

    # -- Wave 20A: Dataflow-Taint Firewall & MCP Supply-Chain Pinning --------

    async def get_session_taint(self, session_id: str) -> dict[str, Any]:
        """Fetch persisted dataflow-taint provenance summary for *session_id*."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/security/taint/sessions/{_quote(session_id)}")
        if isinstance(res, dict) and isinstance(res.get("session"), dict):
            return dict(res["session"])
        return res if isinstance(res, dict) else {}

    async def get_taint_policy(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str = "",
    ) -> dict[str, Any]:
        """Fetch effective dataflow-taint sink policy."""
        import urllib.parse

        qs = urllib.parse.urlencode({"scope_type": scope_type, "scope_id": scope_id})
        connection = await self._connected()
        res = await connection.http("GET", f"/api/security/taint/policy?{qs}")
        return res if isinstance(res, dict) else {}

    async def set_taint_policy(
        self,
        policy: dict[str, Any],
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> dict[str, Any]:
        """Update workspace, org, or global dataflow-taint sink policy."""
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            "/api/security/taint/policy",
            body={"scope_type": scope_type, "scope_id": scope_id, "policy": dict(policy)},
        )
        return res if isinstance(res, dict) else {}

    async def list_mcp_pins(
        self,
        *,
        server_name: str | None = None,
        status: str | None = None,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List pinned, pending, or quarantined MCP tool manifests."""
        import urllib.parse

        params: dict[str, str] = {}
        if server_name:
            params["server_name"] = server_name
        if status:
            params["status"] = status
        if workspace_id:
            params["workspace_id"] = workspace_id
        suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mcp/pins{suffix}")
        return list(res["pins"]) if isinstance(res, dict) and isinstance(res.get("pins"), list) else []

    async def list_mcp_pin_drifts(
        self,
        *,
        server_name: str | None = None,
        event_kind: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List MCP supply-chain drift, rug-pull, and tool-poisoning audit events."""
        import urllib.parse

        params: dict[str, str] = {"limit": str(int(limit))}
        if server_name:
            params["server_name"] = server_name
        if event_kind:
            params["event_kind"] = event_kind
        if workspace_id:
            params["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mcp/pins/drifts?{urllib.parse.urlencode(params)}")
        return list(res["drifts"]) if isinstance(res, dict) and isinstance(res.get("drifts"), list) else []

    async def set_mcp_pin_policy(
        self,
        *,
        mode: str = "tofu",
        block_poisoned_descriptions: bool = True,
        quarantine_on_drift: bool = True,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Configure MCP supply-chain pinning mode (tofu | strict_lock | audit_only)."""
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            "/api/mcp/pins/policy",
            body={
                "mode": mode,
                "block_poisoned_descriptions": bool(block_poisoned_descriptions),
                "quarantine_on_drift": bool(quarantine_on_drift),
                "workspace_id": workspace_id,
            },
        )
        return res if isinstance(res, dict) else {}

    async def approve_mcp_pin(
        self,
        server_name: str,
        tool_name: str,
        *,
        expected_sha256: str | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Approve a pending or quarantined MCP tool pin and resync live server tools."""
        body: dict[str, Any] = {"workspace_id": workspace_id}
        if expected_sha256:
            body["expected_sha256"] = expected_sha256
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mcp/pins/{_quote(server_name)}/{_quote(tool_name)}/approve",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def quarantine_mcp_pin(
        self,
        server_name: str,
        tool_name: str,
        *,
        reason: str = "quarantined via SDK",
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Manually quarantine an MCP tool and unregister it from active tools."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mcp/pins/{_quote(server_name)}/{_quote(tool_name)}/quarantine",
            body={"reason": reason, "workspace_id": workspace_id},
        )
        return res if isinstance(res, dict) else {}

    # -- Wave 20B: Bi-Temporal Knowledge Graph & Memory-as-a-Service --------

    async def add_memory(
        self,
        content: str,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        memory_type: str = "semantic",
        tags: list[str] | tuple[str, ...] = (),
        metadata: dict[str, Any] | None = None,
        valid_at: float | None = None,
        supersedes_memory_id: str | None = None,
        triples: list[Any] | None = None,
        sync_mesh: bool = False,
    ) -> dict[str, Any]:
        """Add a bi-temporal memory and extract knowledge-graph facts."""
        body: dict[str, Any] = {
            "content": content,
            "workspace_id": workspace_id,
            "memory_type": memory_type,
            "tags": list(tags),
            "sync_mesh": bool(sync_mesh),
        }
        if user_id:
            body["user_id"] = user_id
        if agent_id:
            body["agent_id"] = agent_id
        if session_id:
            body["session_id"] = session_id
        if project_id:
            body["project_id"] = project_id
        if metadata is not None:
            body["metadata"] = dict(metadata)
        if valid_at is not None:
            body["valid_at"] = float(valid_at)
        if supersedes_memory_id:
            body["supersedes_memory_id"] = supersedes_memory_id
        if triples is not None:
            body["triples"] = list(triples)
        connection = await self._connected()
        res = await connection.http("POST", "/v1/memories", body=body)
        return res if isinstance(res, dict) else {}

    async def list_memories(
        self,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        memory_type: str | None = None,
        include_invalid: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List memories in the bi-temporal knowledge graph."""
        import urllib.parse

        params: dict[str, str] = {
            "workspace_id": workspace_id,
            "include_invalid": "true" if include_invalid else "false",
            "limit": str(int(limit)),
        }
        if user_id:
            params["user_id"] = user_id
        if memory_type:
            params["memory_type"] = memory_type
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/memories?{urllib.parse.urlencode(params)}")
        return list(res["memories"]) if isinstance(res, dict) and isinstance(res.get("memories"), list) else []

    async def get_memory(self, memory_id: str) -> dict[str, Any]:
        """Fetch a single memory with its entities, bi-temporal edges, and history."""
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/memories/{_quote(memory_id)}")
        return res if isinstance(res, dict) else {}

    async def update_memory(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        metadata: dict[str, Any] | None = None,
        invalid_at: float | None = None,
    ) -> dict[str, Any]:
        """Update a memory's content, tags, metadata, or bi-temporal validity window."""
        body: dict[str, Any] = {}
        if content is not None:
            body["content"] = content
        if tags is not None:
            body["tags"] = list(tags)
        if metadata is not None:
            body["metadata"] = dict(metadata)
        if invalid_at is not None:
            body["invalid_at"] = float(invalid_at)
        connection = await self._connected()
        res = await connection.http("PATCH", f"/v1/memories/{_quote(memory_id)}", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_memory(self, memory_id: str, *, hard: bool = False) -> dict[str, Any]:
        """Soft- or hard-delete a memory from the knowledge graph."""
        q = "?hard=true" if hard else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/v1/memories/{_quote(memory_id)}{q}")
        return res if isinstance(res, dict) else {}

    async def search_memories(
        self,
        query: str,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        top_k: int = 10,
        graph_hops: int = 2,
    ) -> list[dict[str, Any]]:
        """Execute 4-way RRF hybrid lexical + vector + graph + temporal memory search."""
        body: dict[str, Any] = {
            "query": query,
            "workspace_id": workspace_id,
            "top_k": int(top_k),
            "graph_hops": int(graph_hops),
        }
        if user_id:
            body["user_id"] = user_id
        if valid_at is not None:
            body["valid_at"] = float(valid_at)
        if as_of_recorded_at is not None:
            body["as_of_recorded_at"] = float(as_of_recorded_at)
        connection = await self._connected()
        res = await connection.http("POST", "/v1/memories/search", body=body)
        return list(res["hits"]) if isinstance(res, dict) and isinstance(res.get("hits"), list) else []

    async def query_memory_graph(
        self,
        *,
        workspace_id: str = "default",
        entity: str | None = None,
        relation: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        hops: int = 2,
        include_invalid: bool = False,
    ) -> dict[str, Any]:
        """Time-travel query across entities and bi-temporal knowledge graph edges."""
        import urllib.parse

        params: dict[str, str] = {
            "workspace_id": workspace_id,
            "hops": str(int(hops)),
            "include_invalid": "true" if include_invalid else "false",
        }
        if entity:
            params["entity"] = entity
        if relation:
            params["relation"] = relation
        if valid_at is not None:
            params["valid_at"] = str(float(valid_at))
        if as_of_recorded_at is not None:
            params["as_of_recorded_at"] = str(float(as_of_recorded_at))
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/memories/graph?{urllib.parse.urlencode(params)}")
        return res if isinstance(res, dict) else {}

    async def consolidate_memories(
        self,
        *,
        workspace_id: str = "default",
        similarity_threshold: float = 0.88,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Deduplicate and consolidate overlapping memories in a workspace."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/v1/memories/consolidate",
            body={
                "workspace_id": workspace_id,
                "similarity_threshold": float(similarity_threshold),
                "dry_run": bool(dry_run),
            },
        )
        return res if isinstance(res, dict) else {}

    # -- Wave 20C: Closed-Loop Evals, Multi-Turn Simulator & Optimizer -------

    async def eval_statistical_gate(
        self,
        baseline_passed: list[bool],
        candidate_passed: list[bool],
        *,
        baseline_scores: list[float] | None = None,
        candidate_scores: list[float] | None = None,
        k: int = 3,
        min_pass_rate: float | None = None,
        min_pass_power_k: float | None = None,
        require_improvement: bool = False,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run pass@k, pass^k, Bootstrap CI, and McNemar significance gate."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "baseline_passed": [bool(x) for x in baseline_passed],
            "candidate_passed": [bool(x) for x in candidate_passed],
            "k": int(k),
            "require_improvement": bool(require_improvement),
        }
        if baseline_scores is not None:
            body["baseline_scores"] = [float(x) for x in baseline_scores]
        if candidate_scores is not None:
            body["candidate_scores"] = [float(x) for x in candidate_scores]
        if min_pass_rate is not None:
            body["min_pass_rate"] = float(min_pass_rate)
        if min_pass_power_k is not None:
            body["min_pass_power_k"] = float(min_pass_power_k)
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/statistics/gate", body=body)
        return res if isinstance(res, dict) else {}

    async def eval_arena_compare(
        self,
        *,
        prompt: str = "",
        output_a: str = "",
        output_b: str = "",
        candidate_a: str = "A",
        candidate_b: str = "B",
        reference: str = "",
        matches: list[dict[str, Any]] | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run position-swapped pairwise comparison or Elo tournament ranking."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "prompt": prompt,
            "output_a": output_a,
            "output_b": output_b,
            "candidate_a": candidate_a,
            "candidate_b": candidate_b,
            "reference": reference,
        }
        if matches is not None:
            body["matches"] = list(matches)
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/arena/compare", body=body)
        return res if isinstance(res, dict) else {}

    async def run_eval_simulation(
        self,
        scenario: dict[str, Any],
        *,
        agent_replies: list[str] | None = None,
        agent_template: str = "",
        agent_tools: list[str] | None = None,
        n_trials: int = 1,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run a multi-turn user simulation scenario and persist its metrics."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "scenario": dict(scenario),
            "n_trials": int(n_trials),
            "agent_template": agent_template,
        }
        if agent_replies is not None:
            body["agent_replies"] = list(agent_replies)
        if agent_tools is not None:
            body["agent_tools"] = list(agent_tools)
        connection = await self._connected()
        res = await connection.http("POST", "/api/evals/simulate", body=body)
        return res if isinstance(res, dict) else {}

    async def list_eval_simulations(
        self,
        *,
        workspace_id: str = "default",
        scenario_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List persisted multi-turn simulation runs."""
        import urllib.parse

        params: dict[str, str] = {"workspace_id": workspace_id, "limit": str(int(limit))}
        if scenario_id:
            params["scenario_id"] = scenario_id
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/simulations?{urllib.parse.urlencode(params)}")
        return list(res["simulations"]) if isinstance(res, dict) and isinstance(res.get("simulations"), list) else []

    async def optimize_prompt_closed_loop(
        self,
        prompt_name: str,
        baseline_template: str,
        scenarios: list[dict[str, Any]],
        *,
        baseline_version: int = 1,
        n_trials: int = 2,
        rounds: int = 2,
        min_improvement: float = 0.05,
        auto_start_canary: bool = True,
        canary_percent: int = 10,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run closed-loop prompt optimization and auto-start canary if gate passes."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/evals/optimize",
            body={
                "workspace_id": workspace_id,
                "prompt_name": prompt_name,
                "baseline_template": baseline_template,
                "scenarios": list(scenarios),
                "baseline_version": int(baseline_version),
                "n_trials": int(n_trials),
                "rounds": int(rounds),
                "min_improvement": float(min_improvement),
                "auto_start_canary": bool(auto_start_canary),
                "canary_percent": int(canary_percent),
            },
        )
        return res if isinstance(res, dict) else {}

    async def list_eval_optimizations(
        self,
        *,
        workspace_id: str = "default",
        prompt_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List closed-loop prompt optimization runs."""
        import urllib.parse

        params: dict[str, str] = {"workspace_id": workspace_id, "limit": str(int(limit))}
        if prompt_name:
            params["prompt_name"] = prompt_name
        connection = await self._connected()
        res = await connection.http("GET", f"/api/evals/optimizations?{urllib.parse.urlencode(params)}")
        return list(res["optimizations"]) if isinstance(res, dict) and isinstance(res.get("optimizations"), list) else []

    # -- Wave 21A: Live Multi-Computer Unified OS Fabric ---------------------

    async def mesh_pty_create(
        self,
        node_id: str,
        project_id: str,
        *,
        command: list[str] | tuple[str, ...] | None = None,
        cols: int = 120,
        rows: int = 32,
    ) -> dict[str, Any]:
        """Spawn a multiplayer live PTY session on local or paired peer *node_id*."""
        import urllib.parse

        body: dict[str, Any] = {"project_id": project_id, "cols": int(cols), "rows": int(rows)}
        if command is not None:
            body["command"] = list(command)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/nodes/{urllib.parse.quote(node_id, safe='')}/pty", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_pty_list(self, *, node_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        """List active/recent multiplayer mesh PTY sessions."""
        import urllib.parse

        qs: dict[str, str] = {}
        if node_id:
            qs["node_id"] = node_id
        if status:
            qs["status"] = status
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/pty{suffix}")
        return list(res["ptys"]) if isinstance(res, dict) and isinstance(res.get("ptys"), list) else []

    async def mesh_pty_close(self, pty_id: str) -> dict[str, Any]:
        """Terminate and close a mesh PTY session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/mesh/pty/{urllib.parse.quote(pty_id, safe='')}")
        return res if isinstance(res, dict) else {}

    async def mesh_sync_pair_create(
        self,
        local_project_id: str,
        peer_node_id: str,
        *,
        repo_fingerprint: str = "",
        mode: str = "bidirectional",
        pair_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a continuous Merkle delta workspace sync pair."""
        body: dict[str, Any] = {
            "local_project_id": local_project_id,
            "peer_node_id": peer_node_id,
            "repo_fingerprint": repo_fingerprint,
            "mode": mode,
        }
        if pair_id is not None:
            body["pair_id"] = pair_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/sync/pairs", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_sync_pairs(self, *, project_id: str | None = None, peer_node_id: str | None = None) -> list[dict[str, Any]]:
        """List configured workspace Merkle sync pairs."""
        import urllib.parse

        qs: dict[str, str] = {}
        if project_id:
            qs["project_id"] = project_id
        if peer_node_id:
            qs["peer_node_id"] = peer_node_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/sync/pairs{suffix}")
        return list(res["pairs"]) if isinstance(res, dict) and isinstance(res.get("pairs"), list) else []

    async def mesh_sync_reconcile(self, pair_id: str) -> dict[str, Any]:
        """Trigger bidirectional 3-way Merkle reconciliation for *pair_id*."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/sync/pairs/{urllib.parse.quote(pair_id, safe='')}/reconcile", body={})
        return res if isinstance(res, dict) else {}

    async def mesh_tunnel_open(
        self,
        target_port: int,
        *,
        target_node_id: str | None = None,
        ttl_s: float = 3600.0,
        protocol: str = "http",
    ) -> dict[str, Any]:
        """Open a signed cross-node loopback port tunnel."""
        body: dict[str, Any] = {
            "target_port": int(target_port),
            "ttl_s": float(ttl_s),
            "protocol": protocol,
        }
        if target_node_id is not None:
            body["target_node_id"] = target_node_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/tunnels", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_tunnels(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        """List mesh loopback port tunnels."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/tunnels?active_only={'true' if active_only else 'false'}")
        return list(res["tunnels"]) if isinstance(res, dict) and isinstance(res.get("tunnels"), list) else []

    async def mesh_tunnel_close(self, tunnel_id: str) -> dict[str, Any]:
        """Close an active mesh port tunnel."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/mesh/tunnels/{urllib.parse.quote(tunnel_id, safe='')}")
        return res if isinstance(res, dict) else {}

    async def mesh_presence_update(
        self,
        session_id: str,
        *,
        node_id: str | None = None,
        device_name: str = "",
        active_file: str | None = None,
        active_pty_id: str | None = None,
        follow_mode: bool = False,
        cursor_line: int | None = None,
    ) -> dict[str, Any]:
        """Publish local device presence and viewport state for *session_id*."""
        import urllib.parse

        body: dict[str, Any] = {
            "device_name": device_name,
            "active_file": active_file,
            "active_pty_id": active_pty_id,
            "follow_mode": bool(follow_mode),
            "cursor_line": cursor_line,
        }
        if node_id is not None:
            body["node_id"] = node_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/presence/{urllib.parse.quote(session_id, safe='')}", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_presence_get(self, session_id: str) -> list[dict[str, Any]]:
        """Fetch active devices following *session_id*."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/presence/{urllib.parse.quote(session_id, safe='')}")
        return list(res["devices"]) if isinstance(res, dict) and isinstance(res.get("devices"), list) else []

    async def mesh_steering_lease(
        self,
        session_id: str,
        *,
        action: str = "acquire",
        node_id: str | None = None,
        ttl_s: float = 30.0,
    ) -> dict[str, Any]:
        """Acquire or release optimistic turn-steering lease for *session_id*."""
        import urllib.parse

        body: dict[str, Any] = {"action": action, "ttl_s": float(ttl_s)}
        if node_id is not None:
            body["node_id"] = node_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/presence/{urllib.parse.quote(session_id, safe='')}/lease", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_clipboard_push(
        self,
        text: str,
        *,
        workspace_id: str = "default",
        mime_type: str = "text/plain",
    ) -> dict[str, Any]:
        """Broadcast DLP-scrubbed universal clipboard content across paired devices."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/mesh/clipboard",
            body={"text": text, "workspace_id": workspace_id, "mime_type": mime_type},
        )
        return res if isinstance(res, dict) else {}

    async def mesh_compute_inventory(self, *, include_stale: bool = False) -> list[dict[str, Any]]:
        """List paired compute nodes, hardware telemetry, active leases & effective capacity."""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/mesh/compute/inventory?include_stale={'true' if include_stale else 'false'}",
        )
        return list(res["nodes"]) if isinstance(res, dict) and isinstance(res.get("nodes"), list) else []

    async def mesh_compute_schedule(
        self,
        placement: dict[str, Any],
        *,
        job_id: str | None = None,
        workspace_id: str = "default",
        reserve: bool = True,
    ) -> dict[str, Any]:
        """Evaluate hardware constraints across mesh nodes and optionally reserve a lease."""
        body: dict[str, Any] = {
            "placement": dict(placement),
            "workspace_id": workspace_id,
            "reserve": bool(reserve),
        }
        if job_id is not None:
            body["job_id"] = job_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/compute/schedule", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_compute_lease_heartbeat(self, lease_id: str, *, ttl_s: float = 300.0) -> dict[str, Any]:
        """Extend the TTL of an active mesh compute lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/compute/leases/{urllib.parse.quote(lease_id, safe='')}/heartbeat",
            body={"ttl_s": float(ttl_s)},
        )
        return res if isinstance(res, dict) else {}

    async def mesh_compute_lease_release(self, lease_id: str, *, reason: str = "released") -> dict[str, Any]:
        """Release an active mesh compute lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/compute/leases/{urllib.parse.quote(lease_id, safe='')}/release",
            body={"reason": reason},
        )
        return res if isinstance(res, dict) else {}

    async def mesh_compute_leases(
        self,
        *,
        node_id: str | None = None,
        status: str | None = "active",
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List mesh compute leases filtered optionally by node, status, or workspace."""
        import urllib.parse

        params: dict[str, str] = {}
        if node_id is not None:
            params["node_id"] = node_id
        if status is not None:
            params["status"] = status
        if workspace_id is not None:
            params["workspace_id"] = workspace_id
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/compute/leases{qs}")
        return list(res["leases"]) if isinstance(res, dict) and isinstance(res.get("leases"), list) else []

    async def mesh_compute_telemetry_push(self, telemetry: dict[str, Any]) -> dict[str, Any]:
        """Push hardware/GPU telemetry snapshot or trigger local probe on the daemon."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/compute/telemetry", body=dict(telemetry))
        return res if isinstance(res, dict) else {}

    async def mesh_relays(self) -> dict[str, Any]:
        """List registered mesh relay servers and connected peer tunnels."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/relays")
        return res if isinstance(res, dict) else {}

    async def mesh_relay_register(
        self,
        relay_url: str,
        *,
        relay_id: str | None = None,
        pubkey_b64: str = "",
        region: str = "default",
        rtt_ms: float = 0.0,
        active: bool = True,
    ) -> dict[str, Any]:
        """Register or update a mesh relay server endpoint."""
        body: dict[str, Any] = {
            "relay_url": relay_url,
            "pubkey_b64": pubkey_b64,
            "region": region,
            "rtt_ms": float(rtt_ms),
            "active": bool(active),
        }
        if relay_id is not None:
            body["relay_id"] = relay_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/relays", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_uri_op(
        self,
        uri: str,
        *,
        action: str,
        content: str | None = None,
        pattern: str | None = None,
        command: list[str] | str | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Run a file or exec operation transparently against a ``mesh://<node>/<project>`` URI."""
        body: dict[str, Any] = {
            "uri": uri,
            "action": action,
            "timeout_s": float(timeout_s),
        }
        if content is not None:
            body["content"] = content
        if pattern is not None:
            body["pattern"] = pattern
        if command is not None:
            body["command"] = command
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/uri/op", body=body)
        return res if isinstance(res, dict) else {}

    async def mesh_reconcile_all_sync_pairs(self) -> dict[str, Any]:
        """Reconcile all active workspace sync pairs with online mesh peers."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/sync/pairs/reconcile-all", body={})
        return res if isinstance(res, dict) else {}

    async def mesh_inference_nodes(self) -> list[dict[str, Any]]:
        """List eligible zero-cost peer GPU local-LLM inference nodes."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/inference/nodes")
        return list(res["nodes"]) if isinstance(res, dict) and isinstance(res.get("nodes"), list) else []

    async def mesh_inference_sync(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
        priority: int = 10,
    ) -> dict[str, Any]:
        """Sync healthy mesh GPU local-LLM endpoints into TenantProviderPoolStore."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/mesh/inference/nodes",
            body={"scope_type": scope_type, "scope_id": scope_id, "priority": int(priority)},
        )
        return res if isinstance(res, dict) else {}

    async def hibernate_sandbox(
        self,
        sandbox_id: str,
        *,
        execution_id: str | None = None,
        step_index: int | None = None,
        env_state: dict[str, Any] | None = None,
        process_manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hibernate a running sandbox capturing RAM, env, process & CoW FS checkpoint."""
        import urllib.parse

        body: dict[str, Any] = {}
        if execution_id is not None:
            body["execution_id"] = execution_id
        if step_index is not None:
            body["step_index"] = int(step_index)
        if env_state is not None:
            body["env_state"] = dict(env_state)
        if process_manifest is not None:
            body["process_manifest"] = dict(process_manifest)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/hibernate",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def resume_sandbox(
        self,
        sandbox_id: str,
        *,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Wake a hibernated sandbox restoring its memory & filesystem checkpoint."""
        import urllib.parse

        body: dict[str, Any] = {}
        if checkpoint_id is not None:
            body["checkpoint_id"] = checkpoint_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/resume",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_sandbox_checkpoints(self, sandbox_id: str) -> list[dict[str, Any]]:
        """List durable memory checkpoints captured for *sandbox_id*."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/checkpoints",
        )
        return list(res["checkpoints"]) if isinstance(res, dict) and isinstance(res.get("checkpoints"), list) else []

    async def fork_live_sandbox(
        self,
        sandbox_id: str,
        *,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Fork a sandbox from a live memory+FS checkpoint preserving env & process state."""
        import urllib.parse

        body: dict[str, Any] = {}
        if checkpoint_id is not None:
            body["checkpoint_id"] = checkpoint_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/fork-live",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def build_sandbox_image(
        self,
        name: str,
        spec: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Build or reuse a content-addressed declarative sandbox environment image."""
        body: dict[str, Any] = {"name": name, "spec": dict(spec)}
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/sandbox-images/build",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_sandbox_images(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List content-addressed sandbox environment images visible to the caller."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandbox-images?limit={max(1, int(limit))}")
        return list(res["images"]) if isinstance(res, dict) and isinstance(res.get("images"), list) else []

    async def get_sandbox_image(self, image_id: str) -> dict[str, Any]:
        """Fetch a content-addressed sandbox environment image by ID."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandbox-images/{urllib.parse.quote(image_id, safe='')}",
        )
        return dict(res["image"]) if isinstance(res, dict) and isinstance(res.get("image"), dict) else {}

    async def delete_sandbox_image(self, image_id: str) -> dict[str, Any]:
        """Delete a sandbox environment image by ID."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/sandbox-images/{urllib.parse.quote(image_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}

    async def run_speculative_search(
        self,
        prompt: str,
        *,
        strategy: str = "best_of_n",
        n_branches: int = 3,
        candidate_models: list[str] | tuple[str, ...] = (),
        max_budget_usd: float | None = None,
        first_verified_wins: bool = False,
        auto_apply_winner: bool = False,
        base_sandbox_id: str | None = None,
        placement: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Run a speculative Best-of-N / early-prune race / beam tree-search rollout."""
        body: dict[str, Any] = {
            "prompt": prompt,
            "strategy": strategy,
            "n_branches": int(n_branches),
            "candidate_models": list(candidate_models),
            "first_verified_wins": bool(first_verified_wins),
            "auto_apply_winner": bool(auto_apply_winner),
            **extra,
        }
        if max_budget_usd is not None:
            body["max_budget_usd"] = float(max_budget_usd)
        if base_sandbox_id is not None:
            body["base_sandbox_id"] = base_sandbox_id
        if placement is not None:
            body["placement"] = dict(placement)
        connection = await self._connected()
        res = await connection.http("POST", "/api/executions/speculative", body=body)
        return res if isinstance(res, dict) else {}

    async def list_speculative_searches(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List speculative search runs visible to the caller."""
        import urllib.parse

        qs = f"?limit={max(1, int(limit))}"
        if status:
            qs += f"&status={urllib.parse.quote(status, safe='')}"
        connection = await self._connected()
        res = await connection.http("GET", f"/api/executions/speculative{qs}")
        return list(res["runs"]) if isinstance(res, dict) and isinstance(res.get("runs"), list) else []

    async def get_speculative_search(self, search_id: str) -> dict[str, Any]:
        """Get a speculative search run, its branches & selection report."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("GET", f"/api/executions/speculative/{urllib.parse.quote(search_id, safe='')}")
        return res if isinstance(res, dict) else {}

    async def promote_speculative_branch(self, search_id: str, branch_id: str) -> dict[str, Any]:
        """Promote a clean surviving branch from a speculative search."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/executions/speculative/{urllib.parse.quote(search_id, safe='')}/promote/{urllib.parse.quote(branch_id, safe='')}",
            body={},
        )
        return res if isinstance(res, dict) else {}

    async def cancel_speculative_search(self, search_id: str) -> dict[str, Any]:
        """Cancel an active speculative search run."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/executions/speculative/{urllib.parse.quote(search_id, safe='')}/cancel",
            body={},
        )
        return res if isinstance(res, dict) else {}

    async def run_speculative_agent_search(
        self,
        prompt: str,
        *,
        strategy: str = "best_of_n",
        n_branches: int = 3,
        candidate_models: list[str] | tuple[str, ...] = (),
        max_budget_usd: float | None = None,
        base_sandbox_id: str | None = None,
        test_command: str | None = None,
        verify_paths: list[str] | tuple[str, ...] = (),
        execution_mode: str = "live",
        auto_apply_winner: bool = False,
        distill_playbook: bool = False,
        placement: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Run a live sandbox/model speculative search rollout with verifier gates & optional playbook distillation."""
        payload = {
            **extra,
            "execution_mode": execution_mode,
            "distill_playbook": bool(distill_playbook),
        }
        if test_command is not None:
            payload["test_command"] = test_command
        if verify_paths:
            payload["verify_paths"] = list(verify_paths)
        return await self.run_speculative_search(
            prompt,
            strategy=strategy,
            n_branches=n_branches,
            candidate_models=candidate_models,
            max_budget_usd=max_budget_usd,
            auto_apply_winner=auto_apply_winner,
            base_sandbox_id=base_sandbox_id,
            placement=placement,
            **payload,
        )

    async def distill_playbook(
        self,
        *,
        search_id: str | None = None,
        execution_id: str | None = None,
        title: str | None = None,
        prompt: str = "",
        steps: list[dict[str, Any]] | None = None,
        preconditions: list[str] | tuple[str, ...] = (),
        verification_contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Distill a reusable playbook from a speculative search, durable trajectory, or explicit steps."""
        body: dict[str, Any] = {}
        if search_id:
            body["search_id"] = search_id
        if execution_id:
            body["execution_id"] = execution_id
        if title:
            body["title"] = title
        if prompt:
            body["prompt"] = prompt
        if steps is not None:
            body["steps"] = list(steps)
        if preconditions:
            body["preconditions"] = list(preconditions)
        if verification_contract is not None:
            body["verification_contract"] = dict(verification_contract)
        connection = await self._connected()
        res = await connection.http("POST", "/api/playbooks/distill", body=body)
        return res if isinstance(res, dict) else {}

    async def list_playbooks(
        self,
        *,
        status: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List or semantically search distilled playbooks."""
        import urllib.parse

        params = [f"limit={max(1, int(limit))}"]
        if status:
            params.append(f"status={urllib.parse.quote(status, safe='')}")
        if query:
            params.append(f"query={urllib.parse.quote(query, safe='')}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/playbooks?{'&'.join(params)}")
        return list(res["playbooks"]) if isinstance(res, dict) and isinstance(res.get("playbooks"), list) else []

    async def get_playbook(self, playbook_id: str) -> dict[str, Any]:
        """Fetch a single distilled playbook and rendered skill markdown."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("GET", f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}")
        return res if isinstance(res, dict) else {}

    async def promote_playbook(
        self,
        playbook_id: str,
        *,
        baseline_passed: list[bool] | tuple[bool, ...] = (),
        candidate_passed: list[bool] | tuple[bool, ...] = (),
        baseline_scores: list[float] | None = None,
        candidate_scores: list[float] | None = None,
        min_pass_rate: float = 0.7,
        require_improvement: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Promote a distilled playbook through statistical evaluation gates."""
        import urllib.parse

        body: dict[str, Any] = {
            "baseline_passed": [bool(x) for x in baseline_passed],
            "candidate_passed": [bool(x) for x in candidate_passed],
            "min_pass_rate": float(min_pass_rate),
            "require_improvement": bool(require_improvement),
            "force": bool(force),
        }
        if baseline_scores is not None:
            body["baseline_scores"] = list(baseline_scores)
        if candidate_scores is not None:
            body["candidate_scores"] = list(candidate_scores)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}/promote",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def record_playbook_execution(
        self,
        playbook_id: str,
        *,
        outcome: str = "success",
        score: float = 1.0,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        session_id: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        """Record an empirical execution episode for a distilled playbook."""
        import urllib.parse

        body: dict[str, Any] = {
            "outcome": outcome,
            "score": float(score),
            "cost_usd": float(cost_usd),
            "latency_ms": float(latency_ms),
            "notes": notes,
        }
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}/executions",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def playbook_telemetry(self, playbook_id: str, *, limit: int = 50) -> dict[str, Any]:
        """Retrieve success rate, cost, latency & recent executions for a playbook."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}/telemetry?limit={max(1, int(limit))}",
        )
        return res if isinstance(res, dict) else {}

    async def delete_playbook(self, playbook_id: str) -> dict[str, Any]:
        """Delete a distilled playbook and its execution telemetry."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}")
        return res if isinstance(res, dict) else {}

    async def register_forge_installation(
        self,
        provider: str,
        *,
        external_account: str = "",
        api_base_url: str = "",
        secret_ref_id: str = "",
        webhook_secret_ref_id: str = "",
        secret_value: str | None = None,
        webhook_secret: str | None = None,
        repo_allowlist: list[str] | tuple[str, ...] = (),
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register a GitHub App, GitLab, Linear, or Jira forge installation backed by SecretVault."""
        body: dict[str, Any] = {
            "provider": provider,
            "external_account": external_account,
            "api_base_url": api_base_url,
            "secret_ref_id": secret_ref_id,
            "webhook_secret_ref_id": webhook_secret_ref_id,
            "repo_allowlist": list(repo_allowlist),
        }
        if secret_value is not None:
            body["secret_value"] = secret_value
        if webhook_secret is not None:
            body["webhook_secret"] = webhook_secret
        if policy is not None:
            body["policy"] = dict(policy)
        connection = await self._connected()
        res = await connection.http("POST", "/api/forge/installations", body=body)
        return res if isinstance(res, dict) else {}

    async def list_forge_installations(
        self,
        *,
        provider: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List workspace forge installations."""
        import urllib.parse

        qs = f"?limit={max(1, int(limit))}"
        if provider:
            qs += f"&provider={urllib.parse.quote(provider, safe='')}"
        connection = await self._connected()
        res = await connection.http("GET", f"/api/forge/installations{qs}")
        return (
            list(res["installations"])
            if isinstance(res, dict) and isinstance(res.get("installations"), list)
            else []
        )

    async def delete_forge_installation(self, installation_id: str) -> dict[str, Any]:
        """Delete a forge installation and its PR bindings."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/forge/installations/{urllib.parse.quote(installation_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}

    async def attach_pr_watchdog(
        self,
        installation_id: str,
        repo_full_name: str,
        pr_number: int,
        branch: str,
        *,
        base_branch: str = "main",
        head_sha: str = "",
        repo_path: str = "",
        sandbox_id: str | None = None,
        session_id: str | None = None,
        preview_url: str = "",
        parent_binding_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Attach a PR/MR on a forge installation to a durable PRWatchdog run."""
        body: dict[str, Any] = {
            "installation_id": installation_id,
            "repo_full_name": repo_full_name,
            "pr_number": int(pr_number),
            "branch": branch,
            "base_branch": base_branch,
            "head_sha": head_sha,
            "repo_path": repo_path,
            "preview_url": preview_url,
            "max_repair_attempts": int(max_repair_attempts),
            "max_cost_usd": float(max_cost_usd),
        }
        if sandbox_id is not None:
            body["sandbox_id"] = sandbox_id
        if session_id is not None:
            body["session_id"] = session_id
        if parent_binding_id is not None:
            body["parent_binding_id"] = parent_binding_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/forge/pr/attach", body=body)
        return res if isinstance(res, dict) else {}

    async def list_forge_pr_bindings(
        self,
        *,
        installation_id: str | None = None,
        status: str | None = None,
        parent_binding_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List attached PR/MR forge bindings."""
        import urllib.parse

        params = [f"limit={max(1, int(limit))}"]
        if installation_id:
            params.append(f"installation_id={urllib.parse.quote(installation_id, safe='')}")
        if status:
            params.append(f"status={urllib.parse.quote(status, safe='')}")
        if parent_binding_id:
            params.append(f"parent_binding_id={urllib.parse.quote(parent_binding_id, safe='')}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/forge/pr/bindings?{'&'.join(params)}")
        return list(res["bindings"]) if isinstance(res, dict) and isinstance(res.get("bindings"), list) else []

    async def trigger_pr_heal(
        self,
        binding_id: str,
        *,
        post_comment: bool = True,
        update_check_run: bool = True,
    ) -> dict[str, Any]:
        """Trigger live CI evaluation + repair + Check Run/comment posting on a bound PR."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/forge/pr/{urllib.parse.quote(binding_id, safe='')}/heal",
            body={"post_comment": bool(post_comment), "update_check_run": bool(update_check_run)},
        )
        return res if isinstance(res, dict) else {}

    async def rebase_pr_stack(self, binding_id: str) -> dict[str, Any]:
        """Rebase descendant stacked PR bindings onto updated parent branch commits."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/forge/pr/{urllib.parse.quote(binding_id, safe='')}/rebase-stack",
            body={},
        )
        return res if isinstance(res, dict) else {}

    async def sync_linear_issue_run(
        self,
        installation_id: str,
        issue_id: str,
        *,
        prompt: str = "",
        preview_url: str = "",
        update_state_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded solver run for a Linear issue & sync comment/state back."""
        import urllib.parse

        body: dict[str, Any] = {"prompt": prompt, "preview_url": preview_url}
        if update_state_id is not None:
            body["update_state_id"] = update_state_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/forge/linear/{urllib.parse.quote(installation_id, safe='')}/issues/{urllib.parse.quote(issue_id, safe='')}/sync",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    # -- Sandbox & Mesh Visual Browser/Desktop & Takeover (Wave 22D) ----------

    async def create_visual_session(
        self,
        *,
        host_kind: str = "sandbox",
        sandbox_id: str | None = None,
        node_id: str | None = None,
        mode: str = "cdp_browser",
        profile_volume_id: str | None = None,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a sandbox or mesh-peer visual browser/desktop session."""
        body: dict[str, Any] = {
            "host_kind": host_kind,
            "mode": mode,
            "viewport_width": int(viewport_width),
            "viewport_height": int(viewport_height),
        }
        if sandbox_id is not None:
            body["sandbox_id"] = sandbox_id
        if node_id is not None:
            body["node_id"] = node_id
        if profile_volume_id is not None:
            body["profile_volume_id"] = profile_volume_id
        if initial_url is not None:
            body["initial_url"] = initial_url
        if session_id is not None:
            body["session_id"] = session_id
        if execution_id is not None:
            body["execution_id"] = execution_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/visual-sessions", body=body)
        return res if isinstance(res, dict) else {}

    async def list_visual_sessions(
        self,
        *,
        status: str | None = None,
        host_kind: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List workspace visual browser/desktop sessions."""
        import urllib.parse

        params = [f"limit={max(1, int(limit))}"]
        if status:
            params.append(f"status={urllib.parse.quote(status, safe='')}")
        if host_kind:
            params.append(f"host_kind={urllib.parse.quote(host_kind, safe='')}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/visual-sessions?{'&'.join(params)}")
        return list(res["sessions"]) if isinstance(res, dict) and isinstance(res.get("sessions"), list) else []

    async def get_visual_session(self, visual_id: str) -> dict[str, Any]:
        """Fetch metadata and status for a visual session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}

    async def close_visual_session(self, visual_id: str) -> dict[str, Any]:
        """Close a visual session and flush any attached encrypted profile volume."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}

    async def visual_session_action(
        self,
        visual_id: str,
        action: str,
        *,
        args: dict[str, Any] | None = None,
        actor: str = "agent",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a DOM-ref or coordinate action in a visual session."""
        import urllib.parse

        body: dict[str, Any] = {
            "action": action,
            "args": dict(args or {}),
            "actor": actor,
        }
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/action",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def visual_session_snapshot(
        self,
        visual_id: str,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Capture a taint-classified DOM/a11y snapshot and frame."""
        import urllib.parse

        body: dict[str, Any] = {}
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/snapshot",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def visual_session_takeover(
        self,
        visual_id: str,
        *,
        action: str = "request",
        reason: str = "Human verification required",
        ttl_s: float = 900.0,
        note: str = "",
        save_profile: bool = True,
        base_url: str = "",
    ) -> dict[str, Any]:
        """Request, claim, complete/handback, or cancel a visual human takeover."""
        import urllib.parse

        body: dict[str, Any] = {
            "action": action,
            "reason": reason,
            "ttl_s": float(ttl_s),
            "note": note,
            "save_profile": bool(save_profile),
            "base_url": base_url,
        }
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/takeover",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_visual_session_audit(
        self,
        visual_id: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List DLP-scrubbed action & taint audit records for a visual session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/audit?limit={max(1, int(limit))}",
        )
        return list(res["audit"]) if isinstance(res, dict) and isinstance(res.get("audit"), list) else []

    # -- Collaborative Workspaces, Steering Leases & Quorums (Wave 22E) -------

    async def add_session_collaborator(
        self,
        session_id: str,
        *,
        principal_id: str = "",
        role: str = "viewer",
        workspace_id: str | None = None,
        create_invite: bool = False,
        max_uses: int = 1,
        ttl_s: float = 3600.0,
    ) -> dict[str, Any]:
        """Add a session collaborator or mint a share invite."""
        import urllib.parse

        body: dict[str, Any] = {
            "role": role,
            "create_invite": bool(create_invite),
            "max_uses": int(max_uses),
            "ttl_s": float(ttl_s),
        }
        if principal_id:
            body["principal_id"] = principal_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/collaborators",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_session_collaborators(self, session_id: str) -> list[dict[str, Any]]:
        """List active collaborators on a session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/collaborators",
        )
        return list(res["collaborators"]) if isinstance(res, dict) and isinstance(res.get("collaborators"), list) else []

    async def remove_session_collaborator(self, session_id: str, principal_id: str) -> dict[str, Any]:
        """Revoke collaborator access and clear any held steering lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/collaborators/{urllib.parse.quote(principal_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}

    async def acquire_steering_lease(
        self,
        session_id: str,
        *,
        node_id: str = "local",
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Acquire or renew the session turn-steering fencing lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/steering/acquire",
            body={"node_id": node_id, "ttl_s": float(ttl_s), "force": bool(force)},
        )
        return res if isinstance(res, dict) else {}

    async def release_steering_lease(
        self,
        session_id: str,
        *,
        fencing_token: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Release the session turn-steering lease."""
        import urllib.parse

        body: dict[str, Any] = {"force": bool(force)}
        if fencing_token is not None:
            body["fencing_token"] = int(fencing_token)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/steering/release",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def handoff_steering_lease(
        self,
        session_id: str,
        to_principal_id: str,
        *,
        to_node_id: str = "local",
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically transfer turn-steering lease to another collaborator/device."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/steering/handoff",
            body={
                "to_principal_id": to_principal_id,
                "to_node_id": to_node_id,
                "ttl_s": float(ttl_s),
                "force": bool(force),
            },
        )
        return res if isinstance(res, dict) else {}

    async def open_approval_quorum(
        self,
        approval_id: str,
        *,
        session_id: str | None = None,
        execution_id: str | None = None,
        action_summary: str = "",
        required_approvals: int = 2,
        distinct_principals_only: bool = True,
        eligible_roles: list[str] | tuple[str, ...] = ("approver", "owner"),
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Create an M-of-N approval quorum for four-eyes review."""
        import urllib.parse

        body: dict[str, Any] = {
            "action_summary": action_summary,
            "required_approvals": int(required_approvals),
            "distinct_principals_only": bool(distinct_principals_only),
            "eligible_roles": list(eligible_roles),
        }
        if session_id is not None:
            body["session_id"] = session_id
        if execution_id is not None:
            body["execution_id"] = execution_id
        if ttl_s is not None:
            body["ttl_s"] = float(ttl_s)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/approvals/{urllib.parse.quote(approval_id, safe='')}/quorum",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def vote_approval_quorum(
        self,
        approval_id: str,
        decision: str,
        *,
        role: str | None = None,
        comment: str = "",
    ) -> dict[str, Any]:
        """Cast an approve or reject vote on a four-eyes approval quorum."""
        import urllib.parse

        body: dict[str, Any] = {"decision": decision, "comment": comment}
        if role is not None:
            body["role"] = role
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/approvals/{urllib.parse.quote(approval_id, safe='')}/vote",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def get_approval_quorum(self, approval_id: str) -> dict[str, Any]:
        """Retrieve current status and votes for an approval quorum."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/approvals/{urllib.parse.quote(approval_id, safe='')}/quorum",
        )
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncOpenProgram", "AsyncProgramRun", "AsyncSession", "AsyncTurn"]
