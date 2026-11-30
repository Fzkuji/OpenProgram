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
from typing import Any, AsyncIterator, Callable

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk.connection import Connection, Endpoint, client_identity, resolve_endpoint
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


class AsyncTurn(_Follower):
    """One message sent to a conversation and the turn the Worker runs for it.

    Iterate it for its events (``async for event in turn``); ``await
    turn.result()`` waits for its end; ``await turn.cancel()`` stops it.
    The turn runs on the Worker whether or not anyone iterates.
    """

    def __init__(self, connection: Connection, session_id: str, command: dict) -> None:
        self._connection = connection
        self.session_id = session_id
        self.request_id = command["client_request_id"]
        self.msg_id: str | None = None
        self.permission_mode: str | None = None
        self._command_frame = command
        self._text: list[str] = []
        self._tool_calls: dict[str, ev.ToolCall] = {}
        self._usage: ev.Usage | None = None
        self._setup()

    async def _start(self) -> None:
        self._listener = self._connection.listen(self._wants)
        await self._connection.send(self._command_frame)
        self._task = asyncio.create_task(self._pump(), name=f"openprogram-sdk-turn-{self.request_id}")

    def _wants(self, frame: dict) -> bool:
        kind = frame.get("type")
        if kind == "action_error":
            return not self.msg_id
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
                    self._finish(ConnectionLost(str(exc), execution_id=self.execution_id))
                    return
                self._frame(frame)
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
        if not self.msg_id and data.get("client_request_id") != self.request_id:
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
        if status == "cancelled":
            self._finish(self._result({}, "cancelled", "".join(self._text)))
        else:
            self._finish(TurnFailed(f"the turn failed on the Worker ({reason or status})",
                                    code=reason or status))

    def _result(self, data: dict, status: str, text: str, *, local_command: str | None = None) -> ev.TurnResult:
        return ev.TurnResult(
            session_id=self.session_id, text=text, status=status, execution_id=self.execution_id,
            msg_id=self.msg_id, reply_id=data.get("assistant_msg_id") or (
                f"{self.msg_id}_reply" if self.msg_id else None),
            structured_output=data.get("structured_output"),
            tool_calls=tuple(self._tool_calls.values()), usage=self._usage,
            local_command=local_command, raw=data,
        )

    async def result(self) -> ev.TurnResult:
        """Wait for the turn's end. A failed or refused turn raises."""
        return await self._wait()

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
                   no_web: bool = False) -> AsyncTurn:
        """Send ``text`` and return the turn the Worker runs for it.

        ``model`` (``provider/model``), ``effort`` and ``permission_mode``
        (``ask``, ``acceptEdits``, ``plan``, ``auto``, ``bypass``) apply to
        this turn only. ``interactive=False`` says no one answers: an
        operation that needs approval is refused at once and the agent is
        not offered its question tool. ``response_format`` is a JSON schema
        (``{"type": "json_schema", "schema": {...}}``); the reply's value is
        ``result.structured_output``.
        """
        connection = await self._client._connected()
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
        if response_format is not None:
            command["response_format"] = response_format
        if branch_id:
            command["branch_id"] = branch_id
        if no_web:
            command["turn_no_web"] = True
        turn = AsyncTurn(connection, self.id, command)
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
                 start: bool = True) -> None:
        self._url = url
        self._token = token
        self._start = start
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
                connection = Connection(endpoint)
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


__all__ = ["AsyncOpenProgram", "AsyncProgramRun", "AsyncSession", "AsyncTurn"]
