"""The protected form: values the person types into a page or a command, not into the conversation.

A tool names the fields and the page or command they belong to, and calls
:func:`ask`. The form is a live wait of kind ``secure_input``
(``approvals/live.py``): its request says who asks and which fields there are,
and the clients draw it like any other question. What is typed takes another
way than an answer:

* the client sends it with ``POST /api/execution/wait/secure-input``;
* :func:`submit` hands it to the ``deliver`` function of the tool that waits,
  in this process's memory, and that function puts it into the field or the
  terminal;
* only then is the wait answered, with ``{"status": "filled"}``.

So the value is in no wait, command, event, log or conversation record. A
form is open only while its tool waits: after a restart of the Worker no
process holds the page or the run, the wait is cancelled with the run's other
live waits, and the resumed run asks again.

A Program that runs in a process of its own opens its form in the Worker,
which gives the value back to that process over their queues
(:class:`ChildForms`, :func:`from_parent`). When the value reaches another
process than the one with the form, such as a second Worker on the same
stores, it goes on from there sealed (``approvals/secure_relay.py``).
"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from openprogram.runtime.execution.store import ExecutionConflict

_log = logging.getLogger(__name__)

KIND = "secure_input"
#: How long the form stays open. A one-time code is worthless by then.
TIMEOUT_SECONDS = 600.0
#: The longest value in bytes; ``host.processes.channel.PRIVATE_BYTES`` is the same.
MAX_VALUE_BYTES = 500
MAX_FIELDS = 6
#: How often the waiting tool looks whether the page or the command is still the one asked about.
_LOOK_SECONDS = 2.0
#: How long the process of a Program may take to fill the form in.
_CHILD_SECONDS = 45.0
#: The key of this module's messages between the Worker and a Program's process.
ENVELOPE = "__op_secure_input__"


_PIN = re.compile(r"\bpin\b", re.IGNORECASE)
_CODE = re.compile(r"\bcode\b|\botp\b|\btoken\b|verification|2fa|验证码|驗證碼", re.IGNORECASE)
_SECRET = re.compile(r"pass|secret|口令|密码|密碼", re.IGNORECASE)


def secret_kind(words: str) -> str:
    """What kind of secret ``words`` ask for: ``pin``, ``code``, ``password``, or ``""`` for none."""
    return ("pin" if _PIN.search(words) else "code" if _CODE.search(words)
            else "password" if _SECRET.search(words) else "")


class NotFilled(Exception):
    """A value did not reach its field. ``closes``: asking again needs a new form.

    The text of the exception that caused it may contain the value, so raise
    this one ``from None`` and never log the cause."""

    def __init__(self, code: str, message: str, *, closes: bool = False) -> None:
        super().__init__(message)
        self.code, self.closes = code, closes


@dataclass(frozen=True)
class Outcome:
    """``filled``, ``declined`` (``note`` is what the person wrote), ``timeout``, ``cancelled``
    (Stop), or ``closed``: the page or command went on; ``note`` says how."""

    status: str
    note: str = ""


@dataclass
class _Form:
    names: tuple[str, ...]
    deliver: Callable[[dict[str, str]], None]
    lock: threading.Lock = field(default_factory=threading.Lock)
    filled_at: float = 0.0
    closed: str = ""


_forms: dict[str, _Form] = {}


@dataclass(frozen=True)
class ParentLink:
    """In a Program's process: how a question reaches the Worker and its answer comes back."""

    owner: Callable[[], tuple | None]
    send: Callable[[dict], None]
    registry: Callable[[], Any]


#: Set in a Program's process by ``runtime/agent/questions.py``; None in the Worker.
to_parent: ParentLink | None = None


def checked_values(names: tuple[str, ...], values: Any) -> dict[str, str]:
    """The typed values, one for each field; ``ExecutionConflict`` for anything else.
    No message contains a value."""
    if not isinstance(values, Mapping) or set(values) != set(names):
        raise ExecutionConflict("secure_input_incomplete", "the form needs one value for each of its fields")
    for value in values.values():
        if not isinstance(value, str) or not value:
            raise ExecutionConflict("secure_input_incomplete", "the form needs one value for each of its fields")
        if len(value.encode("utf-8", "surrogatepass")) > MAX_VALUE_BYTES:
            raise ExecutionConflict("secure_input_too_long", f"a value is at most {MAX_VALUE_BYTES} bytes long")
        if any(ord(sign) < 32 or ord(sign) == 127 or 0xD800 <= ord(sign) < 0xE000 for sign in value):
            raise ExecutionConflict("secure_input_not_text", "a value is one line of text")
    return dict(values)


def submit(store: Any, *, execution_id: str, wait_id: str, generation: Any, values: Any) -> None:
    """Put the typed values where the form's tool said. Blocks while they are filled in.

    Raises ``ExecutionConflict`` when they were not. The caller has authorized
    the person for this execution and answers the wait afterwards."""
    from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus

    wait = DurableWaitStore(store).get_wait(wait_id)
    if wait is None or wait.kind != KIND or wait.execution_id != execution_id:
        raise ExecutionConflict("not_found", "this form does not exist")
    if (wait.status is not WaitStatus.OPEN or wait.claim_generation != generation
            or 0 < wait.expires_at <= time.time()):
        raise ExecutionConflict("wait_not_open", "this form is closed")
    form = _forms.get(wait_id)
    if form is not None:
        _fill_in(form, values)
        return
    from . import secure_relay

    refused = secure_relay.send(wait_id, values)
    if refused is None:
        raise ExecutionConflict("secure_input_unavailable", "the run that asked has ended")
    if refused:
        raise ExecutionConflict(refused["code"], refused["message"])


def _fill_in(form: _Form, values: Any) -> None:
    checked = checked_values(form.names, values)
    with form.lock:
        if form.filled_at or form.closed:
            raise ExecutionConflict("wait_not_open", "this form is closed")
        try:
            form.deliver(checked)
        except NotFilled as refused:
            if refused.closes:
                form.closed = str(refused)
            raise ExecutionConflict(refused.code, str(refused)) from None
        except Exception as exc:  # noqa: BLE001 - its text may contain the value
            _log.warning("a protected form was not filled in: %s", type(exc).__name__)
            form.closed = "the value could not be put into its field"
            raise ExecutionConflict("secure_input_failed", form.closed) from None
        form.filled_at = time.monotonic()


def _hold(wait_id: str, form: _Form) -> Callable[[], None]:
    """Keep the form open for what is typed, here or in another process; the end of it is returned."""
    _forms[wait_id] = form
    from . import secure_relay

    def fill(values: Any) -> dict[str, str]:
        try:
            _fill_in(form, values)
            return {}
        except ExecutionConflict as refused:
            return {"code": refused.code, "message": str(refused)}

    receiver = secure_relay.Receiver(wait_id, fill) if to_parent is None and secure_relay.is_needed() else None

    def end() -> None:
        _forms.pop(wait_id, None)
        if receiver is not None:
            receiver.close()
    return end


def ask(request: Mapping[str, Any], names: tuple[str, ...], deliver: Callable[[dict[str, str]], None], *,
        look: Callable[[], str], cancelled: Callable[[], bool],
        timeout: float = TIMEOUT_SECONDS) -> Outcome:
    """Show the form and block until it is filled in, declined, or cannot be any more.

    ``request`` is the wait's request (``prompt``, ``secure_form``), ``look``
    says why the form no longer fits ("" while it does)."""
    wait_id = f"wait_{uuid.uuid4().hex}"
    form = _Form(tuple(names), deliver)
    end = _hold(wait_id, form)
    looked = [time.monotonic()]
    ends_at = time.time() + timeout

    def ended() -> bool:
        """Whether the wait is over though nobody answered it."""
        if form.closed or (form.filled_at and time.monotonic() - form.filled_at > _LOOK_SECONDS):
            return True
        if time.monotonic() - looked[0] < _LOOK_SECONDS or not form.lock.acquire(blocking=False):
            return False
        try:
            if not form.filled_at:
                form.closed = look()
        except Exception as exc:  # noqa: BLE001 - an error here must not leave an open form nobody waits for
            _log.warning("a protected form could not be checked: %s", type(exc).__name__)
            form.closed = "the page or command could not be read any more"
        finally:
            form.lock.release()
        looked[0] = time.monotonic()
        return bool(form.closed)

    note = ""
    try:
        wait = _ask_parent if to_parent is not None else _ask_here
        outcome, note = wait(wait_id, dict(request), ends_at, ended, cancelled)
    finally:
        # A value being filled in now decides the outcome.
        with form.lock:
            end()
    if form.filled_at:
        return Outcome("filled")
    if form.closed:
        return Outcome("closed", form.closed)
    if outcome == "declined":
        return Outcome("declined", note)
    if cancelled():
        return Outcome("cancelled")
    return Outcome("timeout" if time.time() >= ends_at - 1 else "closed", "the form was closed")


class _Stopped:
    """A cancel event read from ``cancelled``."""

    def __init__(self, cancelled: Callable[[], bool]) -> None:
        self.is_set = cancelled


def _ask_here(wait_id: str, request: dict, ends_at: float, ended: Callable[[], bool],
              cancelled: Callable[[], bool]) -> tuple[str, str]:
    from openprogram.runtime.events import emit_ws_frame
    from openprogram.runtime.execution.waits import WaitStatus

    from .live import _live_wait

    status, answer = _live_wait(_owner(request), KIND, request, {}, publish=emit_ws_frame,
                                cancel_event=_Stopped(cancelled), timeout=max(1.0, ends_at - time.time()),
                                ended=ended, wait_id=wait_id)
    if status is WaitStatus.DECLINED:
        return "declined", answer.strip() if isinstance(answer, str) else ""
    return "over", ""


def _owner(request: Mapping[str, Any]):
    """The attempt this tool call runs in."""
    from openprogram.runtime.execution import default_store
    from openprogram.state.facts import execution as facts

    from .live import LiveOwner

    execution_id = facts.current_execution_id()
    store = default_store()
    execution = store.get_execution(execution_id) if execution_id else None
    if execution is None or not execution.current_attempt_id:
        raise NoForm("this run has no conversation the form could be shown in")
    return LiveOwner(
        session_id=str(request.get("asked_in_session") or execution.session_id), execution_id=execution_id,
        attempt_id=execution.current_attempt_id, generation=int(execution.owner_lease.get("generation") or 0),
        producer_id=f"{KIND}:{uuid.uuid4().hex}", store=store,
    )


class NoForm(RuntimeError):
    """Nothing can show the form to the person here."""


# -- a Program's own process ------------------------------------------------------


def _ask_parent(wait_id: str, request: dict, ends_at: float, ended: Callable[[], bool],
                cancelled: Callable[[], bool]) -> tuple[str, str]:
    """In a Program's process: the Worker holds the wait and brings back the value."""
    from openprogram.state.facts import execution as facts

    owner = to_parent.owner() if to_parent is not None else None
    if owner is None:
        raise NoForm("this run has no conversation the form could be shown in")
    execution_id, attempt_id, generation, producer_id = owner
    send, registry = to_parent.send, to_parent.registry()
    changed = registry.expect_delivery(wait_id)
    send({
        "id": wait_id, "kind": KIND, "session_id": facts.current_session_id(), "producer_id": producer_id,
        "execution_id": execution_id, "attempt_id": attempt_id, "generation": generation,
        "expires_at": ends_at, "names": list(_forms[wait_id].names), "request": request,
    })
    while True:
        changed.wait(0.2)
        changed.clear()
        settled = registry.consume(wait_id)
        if settled is not None:
            outcome, answer = settled
            return ("declined", answer.strip() if isinstance(answer, str) else "") if outcome == "declined" else ("over", "")
        if cancelled() or ended() or time.time() >= ends_at + 5:
            send({"id": wait_id, "kind": KIND, "taken_back": True})
            return "over", ""


def from_parent(message: Any, send: Callable[[dict], None]) -> bool:
    """In a Program's process: whether ``message`` brings values for a form of it; they are
    filled in on a thread of their own and ``send`` reports how that went."""
    if not isinstance(message, dict) or not message.get(ENVELOPE):
        return False
    form = _forms.get(str(message.get("id")))
    values = dict(message.get("values") or {})

    def fill() -> None:
        refused = {"code": "secure_input_unavailable", "message": "the run that asked is over", "closes": True}
        if form is not None:
            with form.lock:
                try:
                    form.deliver(values)
                    form.filled_at, refused = time.monotonic(), {}
                except NotFilled as exc:
                    refused = {"code": exc.code, "message": str(exc), "closes": exc.closes}
                except Exception as exc:  # noqa: BLE001 - its text may contain the value
                    refused = {"code": "secure_input_failed", "closes": True,
                               "message": "the value could not be put into its field"}
                    _log.warning("a protected form was not filled in: %s", type(exc).__name__)
                if refused.get("closes"):
                    form.closed = refused["message"]
        send({ENVELOPE: True, "call": message.get("call"), "refused": refused})

    threading.Thread(target=fill, name="secure-input", daemon=True).start()
    return True


class ChildForms:
    """In the Worker: the open forms of one Program's process."""

    def __init__(self, put: Callable[[dict], None]) -> None:
        self._put = put
        self._answers: dict[str, tuple[threading.Event, dict]] = {}
        self._ends: dict[str, Callable[[], None]] = {}

    def open(self, wait_id: str, names: list[str]) -> None:
        self._ends[wait_id] = _hold(wait_id, _Form(tuple(str(name) for name in names), lambda values: self._fill(wait_id, values)))

    def close(self, wait_id: str) -> None:
        end = self._ends.pop(wait_id, None)
        if end is not None:
            end()

    def _fill(self, wait_id: str, values: dict[str, str]) -> None:
        call = uuid.uuid4().hex
        answered, answer = self._answers[call] = (threading.Event(), {})
        try:
            self._put({ENVELOPE: True, "id": wait_id, "call": call, "values": values})
            if not answered.wait(_CHILD_SECONDS):
                raise NotFilled("secure_input_unavailable", "the Program that asked does not answer", closes=True)
        finally:
            self._answers.pop(call, None)
        refused = answer.get("refused") or {}
        if refused:
            raise NotFilled(str(refused.get("code")), str(refused.get("message")), closes=bool(refused.get("closes")))

    def answered(self, message: Any) -> bool:
        """Whether ``message`` says how filling in one of the forms went."""
        if not isinstance(message, dict) or not message.get(ENVELOPE):
            return False
        waiting = self._answers.get(str(message.get("call")))
        if waiting is not None:
            waiting[1]["refused"] = message.get("refused")
            waiting[0].set()
        return True


__all__ = ["ChildForms", "ENVELOPE", "KIND", "MAX_FIELDS", "MAX_VALUE_BYTES", "NoForm", "NotFilled", "Outcome",
           "TIMEOUT_SECONDS", "ask", "from_parent", "secret_kind", "submit"]
