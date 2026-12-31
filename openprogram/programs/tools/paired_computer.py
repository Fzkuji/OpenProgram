"""``device`` of ``bash`` and ``agent``: a command or a subtask on another computer that is paired in Settings, Devices.

The parameter is offered only while such a computer is there and switched on;
its description names them. Pairing lets either computer run commands on the
other, so nothing more is asked than for the same call here.

A command goes to that computer's ``POST /api/devices/command``
(``interfaces/server/remote_machines/commands.py``) and is followed there in
short requests: a stop here ends it there, and one that runs on has a session
id, ``<computer>/<id>``, that ``write_stdin`` takes. A subtask is a
conversation there, made and sent its message like one that the command line
starts (``/api/sessions/cross/…``), with that computer's sign-ins, files and
rules. It is in the conversation list of both computers.
"""
from __future__ import annotations

import contextlib
import copy
import threading
import time
from typing import Any

from openprogram.host.cancellation import Cancelled, check_cancelled, on_cancel
from openprogram.host.machines import Machine, list_machines, peer, status
from openprogram.operations.own_computers.computer import Away, PairedComputer
from openprogram.programs.tools.files.bash import session

COMMAND = "/api/devices/command"
_CONVERSATIONS = "/api/sessions/cross"
#: One request waits this long, so a stop is heard; the next one waits on.
STEP_SECONDS = 5
#: How long a computer that does not answer is asked again for the end of a subtask.
AWAY_SECONDS = 600.0


def offered() -> list[Machine]:
    return [machine for machine in list_machines() if peer.is_paired(machine) and machine.enabled]


def names() -> str:
    return ", ".join(f"{machine.name} ({machine.id})" for machine in offered())


def parameters_without(tool: str, *left_out: str) -> dict[str, Any]:
    """The parameters of a tool without the ones that nothing here answers to."""
    from openprogram.programs._host.runtime import get

    kept = copy.deepcopy(get(tool).parameters)
    for name in left_out:
        kept["properties"].pop(name, None)
    return kept


def _caller() -> str | None:
    """The permission mode of the turn that calls; refused when the turn is not the owner's."""
    from openprogram.programs.tools.agents.send_message.manage_session.manage_session import caller_security_context
    from openprogram.runtime.context.session_database import default_db

    is_owner, mode = caller_security_context(default_db())
    if not is_owner:
        raise Away("refused", "Only the owner's own turns reach another computer.")
    return mode


def _computer(device: str) -> PairedComputer:
    wanted = device.strip()
    found = [machine for machine in offered() if wanted in (machine.id, *machine.also)] or [
        machine for machine in offered() if machine.name.casefold() == wanted.casefold()]
    if len(found) != 1:
        raise Away("unpaired", f"{'More than one' if found else 'No'} paired computer is named {device!r}. "
                   f"There are: {names() or 'none'}.")
    why = status.unreachable(found[0])
    if why is not None:
        status.state_of(found[0], max_age=STEP_SECONDS)     # looked for again, so that its return is noticed
        raise Away("offline", f"{found[0].name} is offline ({why}). Nothing was sent.", name=found[0].name)
    return PairedComputer(found[0].id)


# -- commands ----------------------------------------------------------------

def run_command(device: str, command: str, *, workdir: str | None, tty: bool, title: str | None,
                yield_time_ms: int | None, on_update=None) -> session.Reply:
    started = time.monotonic()
    _caller()
    computer = _computer(device)
    return _follow(computer, {"command": command, "workdir": workdir or "", "tty": tty, "title": title or ""},
                   started, session.clamp_exec_yield(yield_time_ms), stop_on_cancel=True, on_update=on_update)


def write(session_id: str, chars: str, yield_time_ms: int | None) -> session.Reply:
    machine_id, _, process_id = session_id.partition("/")
    started = time.monotonic()
    return _follow(_computer(machine_id), {"session_id": process_id, "chars": chars}, started,
                   session.clamp_write_yield(yield_time_ms, chars), stop_on_cancel=False)


def _follow(computer: PairedComputer, first: dict[str, Any], started: float, yield_ms: int, *,
            stop_on_cancel: bool, on_update=None) -> session.Reply:
    """``session.collect`` over there: what is written until the command ends or the yield time passes."""
    from openprogram.state.facts.execution import current_session_id

    ends = started + yield_ms / 1000
    output, notes, call = session.HeadTailBuffer(), [], first
    said: dict[str, Any] = {}
    while True:
        try:
            check_cancelled()
        except Cancelled:
            process_id = said.get("id")
            if not stop_on_cancel or not process_id:
                raise
            stop_on_cancel, call = False, {"session_id": process_id, "stop": True}
            ends = time.monotonic() + STEP_SECONDS
            notes.append("Cancelled; the command was stopped")
        left = max(ends - time.monotonic(), session.MIN_YIELD_TIME_MS / 1000)
        try:
            said = computer.ask("POST", COMMAND, {
                **call, "conversation": current_session_id() or "",
                "yield_time_ms": int(min(left, STEP_SECONDS) * 1000)})
        except Away as exc:
            if not said:
                raise
            # It was started, and goes on there whether it is heard or not.
            notes.append(f"{exc.message} The command may still run there; ask for it again with its session ID.")
            break
        text = str(said.get("output") or "")
        output.push(text.encode("utf-8"))
        if text and on_update is not None:
            on_update(text)
        if said.get("note") and said["note"] not in notes:
            notes.append(said["note"])
        if not said["running"] or time.monotonic() >= ends:
            break
        call = {"session_id": said["id"]}
    return session.Reply({**said, "id": f"{computer.id}/{said['id']}", "backend_id": computer.name},
                         output.text(), time.monotonic() - started, "\n".join(notes))


# -- subtasks ----------------------------------------------------------------

def run_subtask(device: str, prompt: str, *, title: str, agent: str, harness: str, folder: str, conversation: str,
                generations: int) -> str:
    """Give the work to an agent there and wait for its answer; the tool's result text."""
    permission_mode = _caller()
    computer = _computer(device)
    if not conversation:
        made = computer.ask("POST", f"{_CONVERSATIONS}/new", {
            "title": title, "agent": agent or "main", "harness": harness or None, "cwd": folder or None,
            "permission_mode": permission_mode, "source": "web"})
        conversation = str(made["id"])
    where = f"[agent on {computer.name} conversation={conversation}]"
    try:
        sent = computer.ask("POST", f"{_CONVERSATIONS}/send", {
            "to": conversation, "message": prompt, "wait": False, "generations": generations})
        ended = _ended(computer, str(sent["execution_id"]))
    except Away as exc:
        return f"[agent error] {where} {exc.message}"
    if ended is None:
        return (f"[agent error] {where} {computer.name} has not answered for {AWAY_SECONDS / 60:.0f} minutes. The agent may "
                f"still work there; continue it later with device and start_from={conversation!r}.")
    if ended.get("failed"):
        return f"[agent error] {where} it ended without an answer: {ended.get('error') or ended.get('reason') or 'it failed'}"
    return f"{where}\n\n{ended.get('reply') or '(the agent returned no text)'}"


def _ended(computer: PairedComputer, execution: str) -> dict[str, Any] | None:
    """How the work there ended; ``None`` when the computer stayed away."""
    stopped = threading.Event()
    forget = on_cancel(stopped.set)
    heard = time.monotonic()
    try:
        while True:
            try:
                check_cancelled()
            except Cancelled:
                with contextlib.suppress(Away):     # the turn here ends in any case
                    computer.ask("POST", f"{_CONVERSATIONS}/stop", {"target": execution})
                raise
            stopped.clear()
            try:
                now = computer.ask("POST", f"{_CONVERSATIONS}/watch", {"target": execution, "timeout": STEP_SECONDS})
            except Away as exc:
                if exc.code not in ("offline", "no_answer"):
                    raise
                if time.monotonic() - heard > AWAY_SECONDS:
                    return None
                stopped.wait(STEP_SECONDS)
                continue
            heard = time.monotonic()
            if now.get("status") == "idle":
                return now
    finally:
        forget()


__all__ = ["names", "offered", "parameters_without", "run_command", "run_subtask", "write"]
