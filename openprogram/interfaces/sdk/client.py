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
import hashlib
import json
import uuid
from collections import deque
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Sequence

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk.connection import Connection, Endpoint, client_identity, resolve_endpoint
from openprogram.interfaces.sdk._flat_names import install_flat_aliases
from openprogram.interfaces.sdk.resources import ResourceNamespaces
from openprogram.interfaces.sdk.turn_admission import ActiveRequests, TurnAdmission
from openprogram.interfaces.send_refusal import SendAnswer, send_answer
from openprogram.interfaces.sdk.resources._base import _quote
from openprogram.interfaces.sdk.middleware import (
    MiddlewareChain,
    PartialObjectStreamParser,
    SDKMiddleware,
    response_format_payload,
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

if TYPE_CHECKING:
    from openprogram.interfaces.server.wire_schema import ChatCommand

_STOPPING = frozenset({"cancelling", "cancelled"})
_TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted"})
# A turn whose execution ended without its closing frame (a stop that cut
# it before the reply was written) ends this long after the status says so.
_END_GRACE_S = 1.0
_COMMAND_TIMEOUT_S = 30.0

#: The approval answer the Worker takes for "approve".
_APPROVE = "approve"


def _new_session_id() -> str:
    return "local_" + uuid.uuid4().hex[:10]


def _replay_frame(item: dict) -> dict:
    return {"type": "chat_response", "data": item} if item.get("type") == "stream_event" else item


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
        self._seen_waits: dict[bytes, dict[str, object]] = {}
        self._done = asyncio.get_running_loop().create_future()
        self._task: asyncio.Task | None = None
        self._end_by: float | None = None
        self._end_reason: str | None = None

    # -- the event stream ----------------------------------------------------

    def _emit(self, event: ev.Event) -> None:
        self._events.put_nowait(event)

    def _finish(self, outcome: Any) -> None:
        """End with a result, or with the exception ``outcome`` is."""
        if self._done.done():
            return
        if isinstance(outcome, BaseException):
            if isinstance(outcome, TurnFailed) and self.status not in _TERMINAL:
                self.status = "failed"
            self._done.set_exception(outcome)
        else:
            self.status = outcome.status
            self._done.set_result(outcome)
        self._seen_waits.clear()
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
        if not self.execution_id or not isinstance(execution, dict) or execution.get("execution_id") != self.execution_id:
            return
        if self._done.done() or execution.get("session_id", self.session_id) != self.session_id or self.status in _TERMINAL:
            return
        version = execution.get("status_version")
        if type(version) is not int or (self._version is not None and version < self._version):
            return
        status = str(execution.get("status") or "")
        if not status or (version == self._version and self.status):
            return
        self._version = version
        if status != self.status:
            self.status = status
            self._emit(ev.StatusChanged(self.session_id, execution, status=status,
                                        reason=execution.get("reason_code")))
            if status in _TERMINAL:
                self._end_reason = execution.get("reason_code")
                self._end_by = asyncio.get_running_loop().time() + _END_GRACE_S

    def _waiting(self, data: dict) -> bool:
        """Emit the approval or question a ``question.asked`` frame opens for this execution."""
        if not self.execution_id or data.get("execution_id") != self.execution_id:
            return False
        if not data.get("id") or not isinstance(data.get("branch_id", ""), (str, type(None))):
            self._emit(ev.waiting_event(data, self._answer_wait))
            return True

        # A session load replays an open wait. Keep the whole reviewed request,
        # including its version and generation, distinct without retaining arguments.
        request = data.copy()
        branch = request.pop("branch_id", None) or ""
        for key in ("allowed_scopes", "tool", "args", "risk_level"):
            request.setdefault(key, None)  # Absent on a live Program question, null on replay.
        digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).digest()
        branches = self._seen_waits.setdefault(digest, {})
        if branches and (not branch or branch in branches):
            return False
        if "" in branches:
            # Replay arrived first. Bind it to one named branch, never to a second.
            branches[branch] = branches.pop("")
            return False
        delivery = branches[branch] = object()

        async def answer(wait: ev.Event, how: str, value: Any) -> None:
            try:
                await self._answer_wait(wait, how, value)
            except BaseException:
                # A later replay can present the request again. Never retry a decision.
                for name, owner in branches.items():
                    if owner is delivery:
                        del branches[name]
                        break
                raise

        self._emit(ev.waiting_event(data, answer))
        return True

    # -- commands ------------------------------------------------------------

    async def _command(self, operation: str, payload: dict, *, expected_version: int | None = None,
                       by_request: str | None = None) -> dict:
        """Send one ``execution.command`` and wait for the Worker's verdict on it.

        ``expected_version`` is the execution version the command was decided
        at: a wait's own (``question.asked``), else the last one seen.
        """
        # Read at the first command: importing the package takes a tenth of a second.
        from openprogram.runtime.execution.control.command_schema import COMMANDS, CancelRequestCommand, command_frame

        if expected_version is None:
            expected_version = self._version if type(self._version) is int else 0
        command_id = f"sdk-{uuid.uuid4().hex}"
        target = ({"session_id": self.session_id, "client_request_id": by_request} if by_request else
                  {"execution_id": self.execution_id, "expected_version": expected_version})

        def answers(frame: dict) -> bool:
            if frame.get("type") != "execution.command.updated":
                return False
            command = frame.get("command") or _data(frame).get("command") or {}
            if command.get("command_id") != command_id:
                return False
            for field in ("session_id", "client_request_id", "execution_id"):
                if field in target and field in command and command[field] != target[field]:
                    return False
            return True

        request = command_frame(
            CancelRequestCommand if by_request else COMMANDS[operation],
            command_id=command_id, **target, payload=payload,
        )
        frame = await self._connection.ask(request, answers, timeout=_COMMAND_TIMEOUT_S)
        command = frame.get("command") or _data(frame).get("command") or {}
        if command.get("status") == "rejected":
            code = str(command.get("rejection_code") or "rejected")
            raise CommandRejected(f"the Worker refused {request['action']} ({code})", code=code)
        if command.get("status") not in {"marked", "accepted", "applying", "applied", "already_terminal"}:
            raise RequestError("the Worker did not confirm the command", code="command_unconfirmed")
        # The turn listener receives this same frame. Its pump owns execution order.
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
            await self._command("wait_answer", {
                "wait_id": wait.id, "generation": generation, "answer": value},
                expected_version=version)
        else:
            payload: dict = {"wait_id": wait.id, "generation": generation}
            if value:
                payload["reason"] = str(value)
            await self._command("wait_decline", payload, expected_version=version)

    async def _cancel(self) -> None:
        if self._done.done():
            return
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        if self.status in _STOPPING:
            return
        await self._command("cancel", {})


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
        self._reply_id: str | None = None
        self.permission_mode: str | None = None
        self._command_frame = command
        self._listener = None
        self._middlewares = middlewares if middlewares else None
        self._response_model = response_model
        self._admission = TurnAdmission(session_id, self.request_id, timeout)
        self._stop_task: asyncio.Task | None = None
        self._early: deque[dict] = deque(maxlen=16)
        self._text: list[str] = []
        self._tool_calls: dict[str, ev.ToolCall] = {}
        self._usage: ev.Usage | None = None
        self._in_pump = False
        self._hook_events: list[ev.Event] = []
        self._deferred_outcome: Any = _UNSET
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

    async def _start(self, active: ActiveRequests | None = None) -> None:
        command = self._command_frame
        if self._middlewares is not None:
            command = await self._middlewares.run_turn_start(self.session_id, command)
        self._admission.claim(command, active)
        try:
            self._listener = self._connection.listen(self._wants, bound=True)
            await self._admission.send(self._connection, command)
            self._command_frame = {}
            self._task = asyncio.create_task(self._pump(), name=f"openprogram-sdk-turn-{self.request_id}")
        except BaseException:
            self._release()
            raise

    def _release(self) -> None:
        self._admission.release()
        self._early.clear()
        if self._listener is not None:
            self._connection.unlisten(self._listener)
            self._listener = None

    async def _attach(self, execution_id: str, after_sequence: int) -> None:
        # Subscribe before the read so a final chat frame cannot fall between
        # fetching the snapshot and following the live execution.
        self.execution_id = execution_id
        self._listener = self._connection.listen(self._wants, bound=True)
        try:
            replay = await self._connection.replay_execution(execution_id, after_sequence=after_sequence)
            snap = replay.get("snapshot") or {}
            if (replay.get("execution_id", execution_id) != execution_id
                    or snap.get("execution_id", execution_id) != execution_id
                    or snap.get("session_id", self.session_id) != self.session_id):
                raise RequestError("the snapshot belongs to a different turn", code="execution_mismatch")
            display = snap.get("display") or {}
            self.msg_id = display.get("user_message_id") or snap.get("user_msg_id") or snap.get("msg_id")
            self._reply_id = display.get("assistant_message_id") or snap.get("reply_id")
            started = ev.TurnStarted(self.session_id, snap, execution_id=execution_id, msg_id=self.msg_id)
            if self._middlewares is not None:
                started = await self._middlewares.run_event(started)
            if started is not None:
                self._emit(started)
            self._observe({"execution": {**snap, "execution_id": execution_id}})
            for item in replay.get("events") or ():
                if isinstance(item, dict):
                    await self._consume(_replay_frame(item))
                    if self._done.done():
                        return
            if self.status in _TERMINAL and (self.status != "completed" or "content" in snap or "text" in snap):
                if self.status == "completed":
                    outcome = self._result(snap, "completed", str(snap.get("content") or snap.get("text") or ""))
                else:
                    outcome = self._status_outcome()
                await self._finalize_outcome(outcome)
                return
            self._task = asyncio.create_task(self._pump(), name=f"openprogram-sdk-attach-{execution_id}")
        finally:
            if self._task is None:
                self._release()

    def _wants(self, frame: dict) -> bool:
        kind = frame.get("type")
        data = _data(frame)
        if kind in ("execution.updated", "execution.command.updated"):
            execution = frame.get("execution") or data.get("execution") or {}
            return bool(execution) and execution.get("session_id", self.session_id) == self.session_id and (
                not self.execution_id or execution.get("execution_id") == self.execution_id
            )
        if kind in ("error", "action_error", "operation_error"):
            return self._gateway_answer(frame) is not None
        if kind == "chat_ack":
            return (bool(self.request_id) and data.get("client_request_id") == self.request_id
                    and data.get("session_id") == self.session_id)
        return kind in ("question.asked", "chat_response") and data.get("session_id") == self.session_id

    async def _consume(self, frame: dict) -> None:
        if self._middlewares is None:
            self._frame(frame)
            return
        self._in_pump = True
        try:
            self._frame(frame)
        finally:
            self._in_pump = False
        events, self._hook_events = self._hook_events, []
        for event in events:
            filtered = await self._middlewares.run_event(event)
            if filtered is not None:
                super()._emit(filtered)
        if self._deferred_outcome is not _UNSET:
            outcome, self._deferred_outcome = self._deferred_outcome, _UNSET
            await self._finalize_outcome(outcome)

    async def _pump(self) -> None:
        try:
            while not self._done.done():
                try:
                    frame = await self._admission.next(self._connection, self._listener, self._end_by)
                except ConnectionLost as exc:
                    await self._finalize_outcome(ConnectionLost(str(exc), execution_id=self.execution_id))
                    return
                except RequestError as exc:
                    await self._finalize_outcome(exc)
                    return
                if frame is None:
                    await self._finalize_outcome(self._status_outcome())
                    return
                await self._consume(frame)
        except Exception as exc:
            super()._finish(exc)
        finally:
            self._release()

    def _bind(self, data: dict, msg_id: str | None) -> None:
        execution_id = data.get("execution_id")
        if not isinstance(msg_id, str) or not msg_id or not isinstance(execution_id, str) or not execution_id:
            self._finish(RequestError("the Worker did not identify the admitted turn", code="admission_unknown"))
            return
        self._admission.admitted()
        self.msg_id, self.execution_id = msg_id, execution_id
        self._reply_id = data.get("reply_id")
        version = data.get("status_version")
        self._version = version if type(version) is int else None
        self.permission_mode = data.get("permission_mode")
        self._emit(ev.TurnStarted(self.session_id, data, execution_id=execution_id,
                                  msg_id=msg_id, permission_mode=self.permission_mode))
        # A partial result may precede its terminal status on another dispatch
        # lane. Apply the newest known snapshot before any buffered output.
        states = [data] if data.get("status") else []
        for frame in self._early:
            if frame.get("type") in ("execution.updated", "execution.command.updated"):
                states.append(frame.get("execution") or _data(frame).get("execution"))
        versioned = (state for state in states if isinstance(state, dict) and type(state.get("status_version")) is int)
        for state in sorted(versioned, key=lambda item: item["status_version"], reverse=True):
            self._observe({"execution": state})
        while self._early and not self._done.done() and self._deferred_outcome is _UNSET:
            frame = self._early.popleft()
            if frame.get("type") == "chat_response":
                self._frame(frame)

    def _gateway_answer(self, frame: dict) -> SendAnswer | None:
        """An answer to this transmission that is no acknowledgement; none once the turn is known."""
        if self.execution_id or not self.request_id:
            return None
        return send_answer(frame, session_id=self.session_id, request_id=self._admission.transport_id,
                           client_request_id=self.request_id, repeated=self._admission.repeated)

    def _owns(self, data: dict) -> bool:
        if data.get("session_id") != self.session_id:
            return False
        version = data.get("status_version")
        if type(version) is int and self._version is not None and version < self._version:
            return False
        if not self.execution_id:
            return bool(self.request_id) and data.get("client_request_id") == self.request_id
        if self.request_id and data.get("client_request_id", self.request_id) != self.request_id:
            return False
        if data.get("execution_id", self.execution_id) != self.execution_id:
            return False
        if self.msg_id and data.get("msg_id", self.msg_id) != self.msg_id:
            return False
        if self._reply_id and data.get("assistant_msg_id", self._reply_id) != self._reply_id:
            return False
        return data.get("execution_id") == self.execution_id or bool(self.msg_id and data.get("msg_id") == self.msg_id)

    def _frame(self, frame: dict) -> None:
        kind = frame.get("type")
        data = _data(frame)
        if kind == "chat_ack":
            if not self.execution_id and self._owns(data):
                self._bind(data, data.get("msg_id"))
            return
        if kind in ("execution.updated", "execution.command.updated"):
            if not self.execution_id:
                self._early.append(frame)
            else:
                self._observe(frame)
            return
        if kind in ("error", "action_error", "operation_error"):
            answer = self._gateway_answer(frame)
            if answer is not None and answer.refused:
                self._finish(TurnRefused(answer.message, code=answer.code))
            elif answer is not None:
                self._finish(RequestError(
                    "the Worker failed while taking the message, and the turn may have started",
                    code="admission_unknown",
                    payload={"session_id": self.session_id, "client_request_id": self.request_id}))
            return
        if kind == "question.asked":
            self._waiting(data)
            return
        if kind != "chat_response":
            return
        what = data.get("type")
        if what == "error" and data.get("code") == "send_not_saved" and self.execution_id:
            # A queued execution can be cancelled before recovery stores the
            # message. A late receipt must identify all of the original send.
            if (self.request_id and data.get("client_request_id") == self.request_id
                    and data.get("execution_id") == self.execution_id
                    and data.get("original_msg_id") == self.msg_id
                    and data.get("status") in ("cancelled", "failed", "interrupted")
                    and type(data.get("status_version")) is int and data["status_version"] > 0
                    and self.status not in _TERMINAL
                    and self._owns({**data, "msg_id": data["original_msg_id"]})):
                self._finish(TurnFailed(str(data.get("content") or "Message not saved"), code="send_not_saved"))
            return
        if what == "error" and data.get("code") == "request_admitted":
            # The receipt has a fresh envelope ID. A delayed receipt can advance
            # the status of the original send even after its private ACK.
            if not self.request_id or data.get("client_request_id") != self.request_id:
                return
            if (type(data.get("status_version")) is not int or data["status_version"] <= 0
                    or not isinstance(data.get("status"), str) or not data["status"]):
                if not self.execution_id:
                    self._finish(RequestError("the Worker returned an incomplete receipt", code="admission_unknown"))
                return
            original = {**data, "msg_id": data.get("original_msg_id")}
            if self._owns(original):
                if self.execution_id:
                    self._observe({"execution": original})
                else:
                    self._bind(data, original["msg_id"])
            return
        if not self.execution_id and (data.get("msg_id") or data.get("execution_id")) and (
            what == "result" or (what in ("cancelled", "error") and not data.get("client_request_id"))
        ):
            # Broadcasts can beat the sender's private ACK on another dispatch lane.
            # Recheck the original frame against all identifiers once the ACK arrives.
            self._early.append(frame)
            return
        if not self._owns(data):
            return
        if not self.execution_id:
            if what == "error" and data.get("code") == "request_pending":
                self._admission.pending(data.get("retry_after_ms"))
                return
            if what not in ("error", "local_command", "cancelled"):
                return
        elif what == "error" and data.get("code") in {"request_pending", "request_conflict"}:
            return
        if self.status in _TERMINAL:
            # An unversioned late reply cannot contradict the stored terminal outcome.
            if self.status in {"failed", "interrupted"} and what != "error":
                return
            if self.status == "completed" and what in {"cancelled", "error"}:
                return
            if self.status == "cancelled" and what == "error":
                return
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
            if not self.execution_id:
                self._finish(TurnRefused(message, code=data.get("code")))
            else:
                self._finish(TurnFailed(message, code=data.get("code"), reason=data.get("reason"),
                                        retryable=data.get("retryable"), kind=data.get("kind"),
                                        issues=data.get("issues")))

    def _status_outcome(self) -> ev.TurnResult | OpenProgramError:
        if self.status == "cancelled":
            return self._result({}, "cancelled", "".join(self._text))
        if self.status == "completed":
            return RequestError(
                "the execution completed without a result frame; inspect the stored conversation",
                code="result_unavailable",
                payload={"session_id": self.session_id, "execution_id": self.execution_id,
                         "msg_id": self.msg_id, "client_request_id": self.request_id},
            )
        code = self._end_reason or self.status
        return TurnFailed(f"the turn failed on the Worker ({code})", code=code)

    def _result(self, data: dict, status: str, text: str, *, local_command: str | None = None) -> ev.TurnResult:
        structured = data.get("structured_output")
        parsed = parse_structured_output(self._response_model, structured, text)
        return ev.TurnResult(
            session_id=self.session_id, text=text, status=status, execution_id=self.execution_id,
            msg_id=self.msg_id, reply_id=data.get("assistant_msg_id") or self._reply_id or (
                f"{self.msg_id}_reply" if self.msg_id else None),
            structured_output=structured, parsed=parsed,
            tool_calls=tuple(self._tool_calls.values()), usage=self._usage,
            local_command=local_command, raw=data,
        )

    async def result(self) -> ev.TurnResult:
        """Wait for the turn's end. A failed or refused turn raises."""
        return await self._wait()

    async def steer(self, text: str, *, attachments: list[dict] | None = None) -> dict:
        """Inject live steering instructions into this running turn."""
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        payload: dict[str, Any] = {"message": text}
        if attachments:
            payload["attachments"] = attachments
        return await self._command("steer", payload)

    async def pause(self, *, reason: str | None = None) -> dict:
        """Request pause at the next safe point."""
        del reason  # Server execution.pause validator accepts an empty payload only.
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        return await self._command("pause", {})

    async def continue_turn(self) -> dict:
        """Resume a paused turn execution."""
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        return await self._command("continue", {})

    async def fork(self, *, manifest_id: str, checkpoint_id: str, proof_hash: str) -> dict:
        """Request an execution-level checkpoint fork from the current turn."""
        if not self.execution_id:
            raise OpenProgramError("the Worker has not named the execution yet")
        return await self._command(
            "fork",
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
        return await self._command("retry", {})

    async def cancel(self) -> None:
        """Request a stop once. The matching terminal result establishes how the turn ended."""
        if self._done.done() or self.status in _TERMINAL:
            return
        if self._stop_task is None:
            self._admission.stop()
            self._stop_task = asyncio.create_task(self._send_stop())
        await asyncio.shield(self._stop_task)

    async def _send_stop(self) -> None:
        if self._done.done():
            return
        if self.execution_id or "cancel_by_request" not in self._connection.capabilities:
            await self._cancel()
            return
        await self._command("cancel", {}, by_request=self.request_id)


class AsyncProgramRun(_Follower):
    """One Program entry running on the Worker (``POST /api/function/<name>``)."""

    def __init__(self, connection: Connection, session_id: str, name: str) -> None:
        self._connection = connection
        self.session_id = session_id
        self.name = name
        self.node_id: str | None = None
        self._tree: dict | None = None
        self._setup()

    def _wants(self, frame: dict) -> bool:
        if frame.get("type") in ("execution.updated", "execution.command.updated"):
            return True
        return _data(frame).get("session_id") == self.session_id

    async def _start(self, arguments: dict) -> None:
        # Frames can arrive before the response that names the run: kept.
        self._listener = self._connection.listen(self._wants, bound=True)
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
        except BaseException:
            self._connection.unlisten(self._listener)
            raise
        if isinstance(response, dict):
            self.execution_id = response.get("execution_id")
            self.node_id = response.get("node_id")
        if not self.execution_id or not self.node_id:
            self._connection.unlisten(self._listener)
            raise RequestError("the Worker did not identify the run's execution and code node",
                               code="admission_unknown")
        self._task = asyncio.create_task(self._pump(), name=f"openprogram-sdk-run-{self.node_id}")

    async def _pump(self) -> None:
        try:
            while not self._done.done():
                try:
                    if self._end_by is None:
                        frame = await self._connection.next(self._listener)
                    else:
                        async with asyncio.timeout_at(self._end_by):
                            frame = await self._connection.next(self._listener)
                except TimeoutError:
                    if self.status == "completed":
                        self._finish(RequestError("the execution completed without a Program result",
                                                  code="result_unavailable",
                                                  payload={"execution_id": self.execution_id, "node_id": self.node_id}))
                    else:
                        self._tree = {**(self._tree or {}), "status": self.status}
                        self._settle()
                    return
                except ConnectionLost as exc:
                    self._finish(ConnectionLost(str(exc), execution_id=self.execution_id))
                    return
                self._frame(frame)
        except Exception as exc:
            self._finish(exc)
        finally:
            self._connection.unlisten(self._listener)

    def _frame(self, frame: dict) -> None:
        kind = frame.get("type")
        data = _data(frame)
        if kind in ("execution.updated", "execution.command.updated"):
            self._observe(frame)
            return
        if kind == "question.asked":
            self._waiting(data)
            return
        if kind != "chat_response" or data.get("execution_id", self.execution_id) != self.execution_id:
            return
        if data.get("type") == "tree_update" and data.get("msg_id") == self.node_id:
            tree = data.get("tree") if isinstance(data.get("tree"), dict) else {}
            status = tree.get("status")
            if self.status in _TERMINAL and self.status != status:
                return
            self._tree = tree
            if status in _TERMINAL or status == "error":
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

    async def result(self) -> ev.ProgramResult:
        """Wait for the run's end; a failed run raises :class:`ProgramFailed`."""
        return await self._wait()

    async def cancel(self) -> None:
        """Stop the run."""
        await self._cancel()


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
                   client_request_id: str | None = None, timeout: float | None = None) -> AsyncTurn:
        """Send ``text`` and return the turn the Worker runs for it.

        ``model`` (``provider/model``), ``effort`` and ``permission_mode``
        (``ask``, ``acceptEdits``, ``plan``, ``auto``, ``bypass``) apply to
        this turn only; ``permission_mode`` needs the owner's login or a key
        that may change settings, else the message is refused.
        ``interactive=False`` says no one answers: an
        operation that needs approval is refused at once and the agent is
        not offered its question tool. ``response_format`` accepts either a
        JSON schema dict or a Pydantic ``BaseModel`` subclass (parsed into
        ``result.parsed``). ``client_request_id`` and its alias ``idempotency_key``
        identify one send in this session. ``timeout`` bounds the whole turn,
        including event iteration. A timeout leaves the outcome unknown.
        """
        if client_request_id is not None and idempotency_key is not None and client_request_id != idempotency_key:
            raise ValueError("client_request_id and idempotency_key must identify the same request")
        request_id = client_request_id if client_request_id is not None else idempotency_key
        if request_id is not None and (not isinstance(request_id, str) or not 0 < len(request_id) <= 128):
            raise ValueError("client_request_id must contain 1 to 128 characters")
        connection = await self._client._connected()
        wire_format, response_model = response_format_payload(response_format)
        command: ChatCommand = {"action": "chat", "text": text, "session_id": self.id,
                                "client_request_id": request_id or uuid.uuid4().hex, "client": client_identity()}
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
        turn = AsyncTurn(
            connection,
            self.id,
            command,
            middlewares=self._client._middlewares,
            response_model=response_model,
            timeout=timeout,
        )
        await turn._start(self._client._active_requests)
        return turn

    async def run(self, text: str, *, on_approval: Callable[[ev.ApprovalRequest], Any] | None = None,
                  on_question: Callable[[ev.Question], Any] | None = None,
                  on_text: Callable[[str], Any] | None = None, **options: Any) -> ev.TurnResult:
        """Send ``text`` and wait for the reply.

        ``on_approval`` decides each approval: return ``True`` (approve
        once), ``False`` (deny), or a scope string such as ``"always"``.
        ``on_question`` returns the answer to a question, ``None`` to
        decline it; the protected form for a password is declined without
        asking it. Without either handler the turn runs non-interactively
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
                asks = on_question is not None and event.kind != ev.PROTECTED_FORM
                answer = await _maybe_await(on_question(event)) if asks else None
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
        _, model_cls = response_format_payload(schema)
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


class AsyncOpenProgram(ResourceNamespaces):
    """A client of one Worker.

    ``AsyncOpenProgram()`` reaches this profile's Worker and starts one if
    none runs (``start=False`` to only connect). ``url`` and ``token`` name
    another Worker, such as another computer's with the device credential
    its pairing gave. Use it as ``async with AsyncOpenProgram() as op:``.

    Conversations (:meth:`session`, :meth:`run_program`) go over the
    Worker's socket. Everything else is a resource namespace over HTTP:
    ``op.sandboxes.create()``, ``op.workflows.runs.signal()``,
    ``op.mesh.tunnels.open()`` (see :class:`ResourceNamespaces`).
    ``socket=False`` leaves the socket closed until a conversation needs
    it, for a script that only uses resources: entering the client then
    only finds the Worker.
    """

    def __init__(self, *, url: str | None = None, token: str | None = None,
                 start: bool = True,
                 socket: bool = True,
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
        self._socket = bool(socket)
        self._connection: Connection | None = None
        self._active_requests: ActiveRequests = {}
        self._http_only: Connection | None = None
        self._lock: asyncio.Lock | None = None
        self._attach_resources()

    async def __aenter__(self) -> "AsyncOpenProgram":
        if self._socket:
            await self._connected()
        else:
            await self._http_connection()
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

    async def _http_connection(self) -> Connection:
        """The connection an HTTP request goes through.

        The socket's once it is open; without ``socket=False`` the socket
        opens for it. With ``socket=False`` and no socket yet, one that only
        makes HTTP requests.
        """
        if self._connection is not None or self._socket:
            return await self._connected()
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._http_only is None:
                endpoint: Endpoint = await asyncio.to_thread(
                    resolve_endpoint, self._url, self._token, start=self._start)
                self._http_only = Connection(endpoint)
            return self._http_only

    @property
    def server(self) -> dict:
        """Who the Worker says it is: ``name``, ``version``, ``protocol``, ``capabilities``."""
        return dict(self._connection.server) if self._connection else {}

    async def close(self) -> None:
        """Close the socket; the client may be used again and reconnects."""
        self._http_only = None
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

    async def attach_turn(self, session_id: str, execution_id: str, *,
                          after_sequence: int = 0) -> AsyncTurn:
        """Attach to an existing in-flight execution and stream its events."""
        connection = await self._connected()
        turn = AsyncTurn(
            connection,
            session_id,
            {"action": "attach", "session_id": session_id, "client_request_id": ""},
            middlewares=self._middlewares,
        )
        await turn._attach(execution_id, after_sequence)
        return turn


install_flat_aliases(AsyncOpenProgram, ResourceNamespaces, blocking=False)

__all__ = ["AsyncOpenProgram", "AsyncProgramRun", "AsyncSession", "AsyncTurn"]
