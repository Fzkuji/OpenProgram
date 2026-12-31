"""A person's messages that wait for their branch: taken, shown, changed and started by the Worker.

A ``chat`` command with ``wait: true`` whose branch is busy is kept in the
conversation (``state/store/session/waiting_messages.py``) and answered
``chat_waiting``. The Worker starts it when the branch is free, with no client
connected and after a restart, through the same phases as a message sent then
(``turn.start_message``). One with ``now: true`` goes into the running turn at
its next step; when the turn ends before it read the message, it starts the next
turn.

Each change is told to every client as ``waiting_messages``: the whole list under
a ``revision`` that only grows. ``waiting_message`` changes one entry.

The execution store decides whether a message has run: its receipt names the
send. An entry goes from ``waiting`` to ``starting`` in one transaction and leaves
the list after its turn was admitted; an entry left ``starting`` by a Worker that
ended is settled by that receipt. A message for the running turn has its command
id written on its entry before the command is.

docs/reference/design/ui/turn-lifecycle/send-queue-reliability.html
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import threading
import time
from pathlib import Path
from typing import Any

from openprogram.host._platform import changes
from openprogram.host._platform.language import Both, said, tr
from openprogram.interfaces.server.caller import authority_of
from openprogram.state.store.session import waiting_messages as waiting
from openprogram.state.store.session.conversation_work import run_for_conversation
from openprogram.state.store.session.waiting_messages import HELD, STARTING, WAITING

from .attachments import (
    _attachments_for_dispatch,
    _persist_attachments_with_audio_async,
    _save_steer_images,
    client_surface,
    files_of_this_computer,
)
from .message_input import MessageRefused
from .turn_skill import _is_skill_command
from .turn_repeat import SESSION_DELETED, SessionDeleted, one_attempt_at_a_time, send_refusal
from .turn_request import (
    TURN_OVERRIDES,
    _ChatRequest,
    _client_request_id,
    _parse_chat_command,
    _send_chat_error,
    _with_client_request_id,
    client_request_id_of,
)

_log = logging.getLogger(__name__)

#: What of a ``chat`` command is not kept with the message: what the entry has itself, and what belongs to one delivery.
_NOT_KEPT = frozenset({"action", "session_id", "request_id", "client_request_id", "text", "attachments", "wait", "now",
                       "branch_id", "expected_branch_id"})
#: Refusals of a start that end by themselves: the message goes on waiting.
_LATER = frozenset({"run_active", "conversation_locked", "request_pending", "branch_config_conflict"})
#: How soon a start that found the branch taken after all is tried again.
_AGAIN_SECONDS = 1.0
#: How soon to look again while a restart decides about an interrupted turn: the end of that is not announced.
_RESTART_LOOK_SECONDS = 2.0
#: How soon to look again while another process has the branch: what it does is not announced here.
_ELSEWHERE_LOOK_SECONDS = 2.0
#: How soon to look again at a conversation whose list or state could not be read.
_BROKEN_LOOK_SECONDS = 60.0

_STARTED_AT = time.time()
#: Conversations with a message to look after; ``None`` until the first look has read the catalog.
_due: set[str] | None = None
#: The starts under way in this process. An entry that is ``starting`` and not here was left by another.
_running: set[tuple[str, str]] = set()
#: What the clients were told last, to tell them when a wait has another reason.
_told: dict[str, list[dict]] = {}
_lock = threading.Lock()
_steer_lock = threading.Lock()
_revision = 0


class Refused(Exception):
    """A change of a waiting message that is not made: a ``code`` and what the person is told."""

    def __init__(self, code: str, text: str) -> None:
        self.code, self.text = code, text
        super().__init__(code)


def _gone() -> Refused:
    return Refused("waiting_message_gone", tr("This message no longer waits: it was sent or withdrawn.",
                                              "这条消息已不在等待：它已发出或已撤回。"))


# -- what a client is told -------------------------------------------------------


def _next_revision() -> int:
    global _revision
    with _lock:
        _revision = max(int(time.time() * 1000), _revision + 1)
        return _revision


def _session(session_id: str) -> dict[str, Any]:
    from openprogram.runtime.context.session_database import default_db

    return default_db().get_session(session_id) or {}


def _is_created(session_id: str) -> bool:
    from openprogram.runtime.context.session_database import default_db

    return default_db().is_created(session_id)


class _Look:
    """What a message of one conversation may wait for, read once for a look at its list."""

    def __init__(self, session_id: str) -> None:
        from openprogram.runtime.execution import branch_holder, default_store
        from openprogram.runtime.execution.recovery.restart import conversation_settling, recovery_to_come

        store = default_store()
        self.session_id, self.now, self.row = session_id, time.time(), _session(session_id)
        self.places = branch_holder.holders(store, session_id)
        self.restart = recovery_to_come(store, session_id) or conversation_settling(store, session_id)

    def place(self, branch_id: str):
        return next((place for place in self.places if place.has(branch_id)), None)

    def reason(self, entry: dict[str, Any]) -> str | None:
        """What the entry waits for, the messages before it left out."""
        from openprogram.runtime.execution import branch_holder

        if self.row.get("archived"):
            return "archived"
        if (entry.get("until") or 0) > self.now:
            return "limit"
        if self.restart:
            return "restart"
        place = self.place(entry["branch_id"])
        if place is None:
            return None
        return "answer" if place.state == branch_holder.WAITING else "turn"


def _files(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The files the text attaches; ``path`` names one when the message is edited."""
    from openprogram.state.messages.attachment_markers import find_markers

    kept = {path: file for file in entry["files"] for path in (file["path"], file["named"])}
    return [{"name": name, "path": path, **{key: kept[path][key] for key in ("media_type", "size") if path in kept}}
            for _whole, name, path in find_markers(entry["text"])]


def _shown(session_id: str) -> list[dict[str, Any]]:
    entries = waiting.read(session_id)["entries"]
    if not entries:
        return []
    look = _Look(session_id)
    shown, before = [], set()
    for entry in entries:
        message = {"id": entry["id"], "branch_id": entry["branch_id"], "text": entry["text"], "files": _files(entry),
                   "queued_at": entry["queued_at"], "state": "waiting"}
        if compare := entry["frame"].get("compare"):
            message["compare"] = compare
        if entry["state"] == HELD:
            message.update(state="held")
        elif entry.get("steer"):
            message.update(state="into_turn")
        elif entry["state"] == WAITING:
            reason = look.reason(entry) or ("turn" if entry["branch_id"] in before else None)
            message.update({"waits_for": reason} if reason else {},
                           **({"until": entry["until"]} if reason == "limit" else {}))
        if waiting.startable(session_id, entry, look.now):
            before.add(entry["branch_id"])
        message.update({name: entry[name] for name in ("code", "note") if entry.get(name)})
        if waiting.is_edited(session_id, entry["id"]):
            message["editing"] = True
        shown.append(message)
    return shown


def listed(session_id: str) -> dict[str, Any]:
    """The ``waiting_messages`` of a ``session_loaded`` frame. The revision is taken before the list is read, so
    that a later one never has an older list."""
    return {"revision": _next_revision(), "messages": _shown(session_id)}


def _frame(session_id: str, **fields: Any) -> str:
    return json.dumps({"type": "waiting_messages", "data": {"session_id": session_id, **listed(session_id), **fields}},
                      ensure_ascii=False, default=str)


def _tell(session_id: str) -> None:
    """Send every client the list."""
    from openprogram.interfaces.server import server as _s

    try:
        data = {"session_id": session_id, **listed(session_id)}
        with _lock:
            if data["messages"]:
                _told[session_id] = data["messages"]
            else:
                _told.pop(session_id, None)
        _s._broadcast(json.dumps({"type": "waiting_messages", "data": data}, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001 - the list itself is saved; a client reads it when it loads the conversation
        _log.warning("waiting messages of %s not told", session_id, exc_info=True)


def _changed(session_ids: tuple[str, ...]) -> None:
    """A list changed, here or by a stop or an archiving: tell the clients, and look at it again."""
    from openprogram.runtime.execution.run_control.tokens import turn_ended
    from openprogram.runtime.jobs.notices import announce_due

    for session_id in session_ids:
        with _lock:
            if _due is not None:
                _due.add(session_id)
        _tell(session_id)
        # A Goal's next turn, a notice or a reminder may have given way to one that is gone or held now.
        turn_ended(session_id)
    announce_due()


def _commands_written(tables: tuple[str, ...]) -> None:
    """A turn read a message, or refused it."""
    from openprogram.runtime.jobs.notices import announce_due

    with _lock:
        told = [message for messages in _told.values() for message in messages]
    if "commands" in tables and any(message["state"] == "into_turn" for message in told):
        announce_due()


changes.subscribe(waiting.TOPIC, _changed)
changes.subscribe("run_tables", _commands_written)


# -- taking a message ------------------------------------------------------------


def may_wait(cmd: dict) -> bool:
    return cmd.get("wait") is True and client_request_id_of(cmd) is not None and bool(cmd.get("session_id"))


def named_branch(session_id: str, cmd: dict) -> dict:
    """The command with the branch it goes to under ``branch_id``. ``expected_branch_id``, which refuses a message
    when another branch was selected since, names the branch of one that waits."""
    if not _is_created(session_id):
        return cmd
    selected = _session(session_id).get("active_branch_id")
    branch_id = cmd.get("branch_id") or cmd.get("expected_branch_id") or selected
    rest = {key: value for key, value in cmd.items() if key not in ("branch_id", "expected_branch_id")}
    if not branch_id:
        return rest
    return {**rest, "branch_id": branch_id, **({"expected_branch_id": branch_id} if branch_id == selected else {})}


async def answer_repeat(ws: Any, cmd: dict, fingerprint: str | None) -> bool:
    """Answer a send whose id is on the list, or was."""
    session_id, request_id = cmd.get("session_id"), client_request_id_of(cmd)
    if not session_id or not request_id:
        return False
    content = await run_for_conversation(session_id, waiting.read, session_id)
    entry = waiting.find(content, request_id)
    if entry is None:
        left = next((item for item in content["gone"] if item["id"] == request_id), None)
        if left is None:
            return False
        await send_refusal(ws, session_id, await run_for_conversation(session_id, _left, left))
    elif fingerprint != entry["fingerprint"]:
        await send_refusal(ws, session_id, {
            "code": "request_conflict",
            "error": tr("This request ID is already in use. Check the original message before sending again.",
                        "这个请求 ID 已被使用。再次发送之前，请先检查原来的消息。")})
    else:
        await _send_waiting(ws, session_id, request_id)
    return True


def _left(item: dict) -> dict:
    """The refusal of a repeat of a message that left the list without a turn of its own."""
    if item["code"] != "request_admitted":
        return {"code": "request_withdrawn", "error": tr("This message was withdrawn, so it is not sent.",
                                                         "这条消息已撤回，不会发送。")}
    from openprogram.runtime.execution import default_store

    execution = default_store().get_execution(item["execution_id"])
    return {**item, "error": tr("This message was already sent; it is not started twice.", "这条消息已经发送过，不会再次开始。"),
            **({"status": execution.status.value, "status_version": execution.status_version} if execution else {})}


async def _send_waiting(ws: Any, session_id: str, request_id: str) -> None:
    shown = await run_for_conversation(session_id, _shown, session_id)
    message = next((item for item in shown if item["id"] == request_id), None)
    if message is not None:
        await ws.send_text(json.dumps({"type": "chat_waiting", "data": {
            "session_id": session_id, "client_request_id": request_id, "message": message}}, ensure_ascii=False, default=str))


async def keep_if_busy(ws: Any, req: _ChatRequest) -> bool:
    """Keep a message whose branch is not free; whether it was. A command that starts no turn never waits."""
    if not may_wait(req.cmd):
        return False
    busy = await run_for_conversation(req.session_id, _is_busy, req)
    return busy and await keep(ws, req)


def _is_busy(req: _ChatRequest) -> bool:
    from openprogram.runtime.conversation.turn_admission import local_commands
    from openprogram.runtime.execution import branch_holder

    if not req.command_ran and req.text.startswith("/"):
        command = local_commands.resolve(req.text, req.session_id)
        if command is not None and not local_commands.starts_turn(command):
            return False
    look = _Look(req.session_id)
    branch_id = _branch_of(req, look.row)
    place = look.place(branch_id)
    # The last work of an ended turn takes a moment: the start waits for that itself.
    return (place is not None and place.state != branch_holder.ENDING or look.restart
            or waiting.in_line(req.session_id, branch_id))


def _branch_of(req: _ChatRequest, row: dict) -> str:
    return req.side_branch_id or row.get("active_branch_id") or ""


async def keep(ws: Any, req: _ChatRequest) -> bool:
    """Keep the message until its branch is free and tell its sender. False: it cannot wait, so its sender keeps it."""
    session_id = req.session_id
    if not may_wait(req.cmd) or not await run_for_conversation(session_id, _is_created, session_id):
        return False
    text = req.text if req.command_ran else str(req.cmd.get("text") or "").strip()
    files: list[dict] = []
    audio: list[dict] = []
    if attachments := req.cmd.get("attachments"):
        text, audio = await _persist_attachments_with_audio_async(
            session_id, attachments, text or "(see attachment)", named_here=req.from_owner,
            client_surface=client_surface(req.cmd), kept=files)
    elif req.from_owner:
        text = await asyncio.to_thread(files_of_this_computer, session_id, text)
    entry = {
        "id": client_request_id_of(req.cmd), "text": text, "files": files, "audio": audio, "state": WAITING,
        "queued_at": time.time(), "fingerprint": req.client_request_fingerprint,
        "frame": {key: value for key, value in req.cmd.items() if key not in _NOT_KEPT},
        "authority": authority_of(getattr(ws, "scope", None)),
        **({"bound_session": bound} if (bound := _bound_session(ws)) else {}),
        **({"command_ran": True, "starts_goal": req.starts_goal} if req.command_ran else {}),
    }
    try:
        await run_for_conversation(session_id, _put, ws, req, entry)
    except waiting.WaitingFull:
        await _send_chat_error(ws, session_id, "waiting_full", _full())
        return True
    await _send_waiting(ws, session_id, entry["id"])
    return True


def command_has_run(req: _ChatRequest) -> None:
    """Keep what the command of a waiting message sends to the model: its start, tried again, does not run it again."""
    _change_entry(req.session_id, client_request_id_of(req.cmd) or "", lambda entry: entry.update(
        text=req.text, command_ran=True, starts_goal=req.starts_goal))


def _choices(session_id: str, branch_id: str) -> dict[str, Any]:
    """What is chosen now for the settings a message can bring and change (the sticky ones of ``TURN_OVERRIDES``)."""
    from openprogram.runtime.conversation.session_settings.branch_config import branch_choices
    from openprogram.state.store.session.branch_config import config_for_branch

    row = _session(session_id)
    config = config_for_branch(row, branch_id) if branch_id in (row.get("branch_refs") or {}) else row
    return {**branch_choices(session_id, branch_id), "web_search": config.get("web_search"),
            "knowledge": config.get("knowledge"), "additional_working_dirs": row.get("additional_working_dirs")}


def _full() -> str:
    most = waiting.MAX_WAITING
    return tr(f"{most} messages already wait in this conversation. Withdraw one, or send this one later.",
              f"这个对话已有 {most} 条消息在等待。请撤回一条，或稍后再发送。")


def _bound_session(ws: Any) -> str | None:
    state = (getattr(ws, "scope", None) or {}).get("state")
    return state.get("session_id") if isinstance(state, dict) else None


def _may_steer(ws: Any) -> bool:
    from openprogram.runtime.execution.control.submission import trusted_runtime_actor

    return trusted_runtime_actor(getattr(ws, "scope", None)) is not None


def _put(ws: Any, req: _ChatRequest, entry: dict) -> None:
    from openprogram.runtime.conversation.run_control.priority import interrupt_wakes

    session_id, row = req.session_id, _session(req.session_id)
    if req.cmd.get("now") is True and _may_steer(ws):
        entry["now"] = {"execution_id": ""}
    entry["branch_id"] = _branch_of(req, row)
    entry["choices"] = _choices(session_id, entry["branch_id"])
    waiting.add(session_id, entry)
    if entry["branch_id"] == (row.get("active_branch_id") or ""):
        interrupt_wakes(session_id)
    if entry.get("now"):
        _settle_steer(session_id, entry)


# -- into the running turn -------------------------------------------------------


def _change_entry(session_id: str, entry_id: str, change: Any) -> dict | None:
    """Change one entry in place; the entry, ``None`` when it is not there."""
    def one(content: dict) -> dict | None:
        entry = waiting.find(content, entry_id)
        if entry is not None:
            change(entry)
        return entry
    return waiting.change(session_id, one)


def _next_turn(session_id: str, entry: dict, note: str = "") -> None:
    """The message goes out as the next turn after all."""
    def change(current: dict) -> None:
        for name in ("now", "steer"):
            current.pop(name, None)
        if note:
            current["note"] = note
    _change_entry(session_id, entry["id"], change)


def _settle_steer(session_id: str, entry: dict) -> None:
    """Hand a message to the running turn, or learn what became of one that was."""
    from openprogram.runtime.execution import branch_holder, default_store
    from openprogram.runtime.execution.model import CommandStatus, ExecutionStatus

    store = default_store()
    with _steer_lock:
        entry = waiting.find(waiting.read(session_id), entry["id"]) or {}
        if entry.get("state") != WAITING or not (entry.get("steer") or entry.get("now")):
            return
        if steer := entry.get("steer"):
            command = store.get_command(steer["command_id"])
            if command is None:
                execution = store.get_execution(steer["execution_id"])
                if execution is None or not _submit(store, session_id, entry, execution):
                    _next_turn(session_id, entry)
            elif command.status is CommandStatus.APPLIED:
                waiting.remove(session_id, entry["id"], "request_admitted", execution_id=steer["execution_id"],
                               original_msg_id=hashlib.sha256(
                                   f"{session_id}:{steer['command_id']}".encode()).hexdigest()[:24])
            elif command.status is CommandStatus.REJECTED:
                if command.rejection_code == "superseded_by_cancel":
                    _change_entry(session_id, entry["id"], lambda current: waiting.held(current, "stopped"))
                else:
                    _next_turn(session_id, entry)
            return
        place = branch_holder.holder(store, session_id, entry["branch_id"])
        execution = place.execution if place is not None else None
        if execution is None:
            if place is None:
                _next_turn(session_id, entry)
            return      # its turn is being admitted
        wished = entry["now"]["execution_id"]
        if wished and wished != execution.execution_id:
            _next_turn(session_id, entry)       # the turn it was meant for has ended
        elif execution.status is ExecutionStatus.QUEUED:
            if not wished:
                _change_entry(session_id, entry["id"], lambda current: current.update(
                    now={"execution_id": execution.execution_id}))
        elif (execution.status in (ExecutionStatus.RUNNING, ExecutionStatus.PAUSING, ExecutionStatus.PAUSED)
              and getattr(execution.capabilities, "steer", False)):
            _steer(store, session_id, entry, execution)
        else:
            _next_turn(session_id, entry)


def _is_plain(session_id: str, entry: dict) -> bool:
    """Whether a running turn can read the message: not a command, nor one for several models or with a recording."""
    from openprogram.runtime.conversation.turn_admission import chat_input, local_commands

    text = entry["text"]
    return not (entry["frame"].get("compare") or entry["frame"].get("recording") or _is_skill_command(text)
                or chat_input.parse_chat_input(text)["action"] != "query"
                or local_commands.resolve(text, session_id) is not None)


def _steer(store: Any, session_id: str, entry: dict, execution: Any) -> None:
    from openprogram.runtime.execution.control.command_schema import STEER_MESSAGE_LIMIT

    if not _is_plain(session_id, entry):
        _next_turn(session_id, entry)
        return
    if len(entry["text"]) > STEER_MESSAGE_LIMIT:
        _next_turn(session_id, entry, tr("It is too long for the running reply to read, so it goes out as the next message.",
                                         "它太长，正在运行的回复读不了，所以会作为下一条消息发出。"))
        return
    count = int(entry.get("steers") or 0) + 1
    command_id = "wait_" + hashlib.sha256(json.dumps([entry["id"], execution.execution_id, count]).encode()).hexdigest()[:32]
    # The entry names the command before there is one: after a crash its status says whether the turn has the message.
    entry = _change_entry(session_id, entry["id"], lambda current: current.update(
        steers=count, steer={"command_id": command_id, "execution_id": execution.execution_id}))
    if entry is not None and not _submit(store, session_id, entry, execution):
        _next_turn(session_id, entry)


def _submit(store: Any, session_id: str, entry: dict, execution: Any) -> bool:
    """Write the command the entry names. False: the turn takes no message any more."""
    from openprogram.runtime.execution import default_control_service
    from openprogram.runtime.execution.control.submission import authorize_execution_target, trusted_runtime_actor

    scope = _scope(entry)
    try:
        actor = trusted_runtime_actor(scope, surface="web")
        if actor is None:
            return False
        authorize_execution_target(scope["state"]["authority"], "execution.steer", execution,
                                   bound_session=entry.get("bound_session"))
        payload: dict[str, Any] = {"message": entry["text"], "client_request_id": entry["id"]}
        if images := _attachments_for_dispatch([_loaded(file) for file in entry["files"] if file["type"] == "image"]):
            payload["images"] = _save_steer_images(session_id, images)
        while True:
            version = execution.status_version
            try:
                default_control_service().request_steer(
                    command_id=entry["steer"]["command_id"], execution_id=execution.execution_id,
                    expected_version=version, actor=actor, payload=payload)
                return True
            except Exception:
                execution = store.get_execution(execution.execution_id)
                if execution is None or execution.status_version == version:
                    raise       # refused as it is, not because the turn moved on meanwhile
    except Exception:  # noqa: BLE001 - it goes out as the next turn
        _log.info("message %s not handed to the running turn of %s", entry["id"], session_id, exc_info=True)
        return False


def _take_back(session_id: str, entry: dict) -> None:
    """Withdraw the message from the running turn before it is changed."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import CommandStatus

    if not (steer := entry.get("steer")):
        return
    command, withdrawn = default_store().withdraw_steer(steer["command_id"])
    if command is not None and not withdrawn and command.status is not CommandStatus.REJECTED:
        raise Refused("waiting_message_taken", tr("The running reply has already read this message.",
                                                  "正在运行的回复已读取这条消息。"))


# -- starting --------------------------------------------------------------------


def sweep() -> float | None:
    """Start what can start in every conversation. When to look again without a signal: a time, infinity while
    messages wait for something that is announced, ``None`` when none does."""
    global _due
    if _due is None:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.record.documents import WAITING_MESSAGES

        sessions = default_db()
        found = sessions.catalog.with_document(WAITING_MESSAGES, open=True) if sessions.root_path.exists() else ()
        with _lock:
            _due = {*(_due or ()), *found, *_told}
    with _lock:
        due = list(_due)
    looks: list[float] = []
    for session_id in due:
        try:
            look = _look_after(session_id)
            with _lock:
                # A message taken since brings the conversation back.
                if look is None and all(entry["state"] == HELD for entry in waiting.read(session_id)["entries"]):
                    _due.discard(session_id)
        except Exception:  # noqa: BLE001 - one conversation never stops the others
            _log.warning("waiting messages of %s not looked at", session_id, exc_info=True)
            look = time.time() + _BROKEN_LOOK_SECONDS
        if look is not None:
            looks.append(look)
    return min(looks) if looks else None


def _look_after(session_id: str) -> float | None:
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.server_runtime import private_chats
    from openprogram.runtime.conversation.run_control import is_worker_stopping

    if _s._session_deleted(session_id):
        with _lock:
            _told.pop(session_id, None)
        return None
    for entry in waiting.read(session_id)["entries"]:
        with _lock:
            running = (session_id, entry["id"]) in _running
        if entry["state"] == STARTING and not running:
            _settle_start(session_id, entry)
        elif entry.get("steer") or entry.get("now"):
            _settle_steer(session_id, entry)
    entries = [entry for entry in waiting.read(session_id)["entries"] if entry["state"] != HELD]
    if not entries:
        return None
    if is_worker_stopping():
        return math.inf
    look, again, seen = _Look(session_id), math.inf, set()
    if any((place := look.place(entry["branch_id"])) is not None and place.elsewhere for entry in entries):
        again = look.now + _ELSEWHERE_LOOK_SECONDS
    for entry in entries:
        branch_id = entry["branch_id"]
        if branch_id in seen or entry.get("steer"):
            continue
        seen.add(branch_id)     # the messages of a branch go in their order
        if entry["state"] == STARTING or waiting.is_edited(session_id, entry["id"]):
            continue
        if not _branch_is_there(look.row, branch_id):
            _hold(session_id, entry, "branch_gone", tr("The branch of this message no longer exists.", "这条消息所在的分支已不存在。"))
            continue
        until = None if entry.get("asked") else _limited_until(session_id, branch_id, entry, look.now)
        if until:
            again = min(again, until)
            continue
        entry.pop("until", None)
        reason = look.reason(entry)
        if reason == "restart":
            again = min(again, look.now + _RESTART_LOOK_SECONDS)
        elif (entry.get("not_before") or 0) > look.now:
            again = min(again, entry["not_before"])
        elif reason is None and (failed := _failed_for_the_person(session_id, look.row, entry)):
            _hold_the_line(session_id, branch_id, failed)
        elif reason is None and not (
                # A private conversation ends unless a window says after a restart that it still shows it.
                look.row.get("private") and entry["queued_at"] < _STARTED_AT and not private_chats.is_open(session_id)):
            _begin(session_id, entry)
    with _lock:
        told = _told.get(session_id)
    if _shown(session_id) != (told or []):
        _tell(session_id)
    return again


def _branch_is_there(row: dict, branch_id: str) -> bool:
    if branch_id == (row.get("active_branch_id") or ""):
        return True
    ref = (row.get("branch_refs") or {}).get(branch_id)
    return isinstance(ref, dict) and ref.get("status") != "aborted" and bool(ref.get("head_id"))


def _limited_until(session_id: str, branch_id: str, entry: dict, now: float) -> float | None:
    """The time before which the messages of a branch do not start because a usage limit ended its last turn. It is
    written on them, since they do not go before other turns until then."""
    from openprogram.runtime.conversation.limit_continuation import messages_wait_until

    until = messages_wait_until(session_id, branch_id)
    known = entry.get("until")
    if until and known and now < known <= until:
        return known

    def write(content: dict) -> None:
        for current in content["entries"]:
            if current["branch_id"] == branch_id and current["state"] == WAITING:
                current.pop("until", None)
                if until and not current.get("asked"):
                    current["until"] = until
    if until or known:
        waiting.change(session_id, write)
    return until


def _failed_for_the_person(session_id: str, row: dict, entry: dict) -> dict | None:
    """The last reply of the entry's branch, when it failed for want of a key, credit or sign-in: this message would too.
    One the person let go after that reply starts."""
    from openprogram.models.providers.failures.limit_reset import is_for_the_person
    from openprogram.runtime.context.session_database import default_db

    branch_id = entry["branch_id"]
    head = row.get("head_id") if branch_id == row.get("active_branch_id") else None
    head = head or ((row.get("branch_refs") or {}).get(branch_id) or {}).get("head_id")
    if not head or entry.get("asked") or entry.get("held_after") == head:
        return None
    rows = default_db().get_messages_by_id(session_id, [head]) or []
    return rows[0] if rows and is_for_the_person(rows[0]) else None


def _hold_the_line(session_id: str, branch_id: str, failed: dict) -> None:
    """Hold every message that waits for the branch, and tell the person once."""
    from openprogram.interfaces.server import owner_notices
    from openprogram.state.messages.failure_text import headline_fields

    fields = headline_fields(failed)
    why = Both(fields.get("error_headline", ""), fields.get("error_headline_zh", ""))

    def hold(content: dict) -> int:
        found = [current for current in content["entries"]
                 if current["branch_id"] == branch_id and current["state"] == WAITING]
        for current in found:
            waiting.held(current, "model_unavailable", tr(why, why.zh))
            current["held_after"] = failed["id"]
        return len(found)
    count = waiting.change(session_id, hold)
    if count:
        owner_notices.tell("attention", f"waiting:{failed['id']}", Both(
            f"Waiting messages were not sent ({count}): {why}", f"{count} 条等待的消息没有发送：{why.zh}"), session_id=session_id)


def _hold(session_id: str, entry: dict, code: str, note: str) -> None:
    """A message that cannot start waits for the person, who is told also when no client shows the conversation."""
    from openprogram.interfaces.server import owner_notices

    if _change_entry(session_id, entry["id"], lambda current: waiting.held(current, code, note)) is None:
        return
    # One that is released and held again is told again.
    owner_notices.tell("attention", f"waiting:{entry['id']}:{_next_revision()}",
                       Both(f"A message was not sent: {note}", f"一条消息没有发送：{note}"), session_id=session_id)


def _begin(session_id: str, entry: dict) -> None:
    """Mark the entry ``starting`` and start it on a thread of its own."""
    def mark(content: dict) -> bool:
        current = waiting.find(content, entry["id"])
        if current is None or current["state"] != WAITING or waiting.is_edited(session_id, entry["id"]):
            return False        # changed since it was looked at
        for name in ("until", "not_before", "now", "note"):
            current.pop(name, None)
        current["state"] = STARTING
        entry.clear()
        entry.update(current)
        return True

    key = (session_id, entry["id"])
    with _lock:
        _running.add(key)
    try:
        started = waiting.change(session_id, mark)
        if started:
            threading.Thread(target=_run, args=(session_id, entry), name="waiting-message", daemon=True).start()
    except BaseException:
        started = False
        raise
    finally:
        if not started:
            with _lock:
                _running.discard(key)


class _Reply:
    """The sender of a message that starts by itself: whoever sent it, with no connection to answer to.

    ``window`` is the desktop window the message came from, while that is open."""

    def __init__(self, entry: dict) -> None:
        from openprogram.host.resources.desktop_link import registered_desktop_windows

        named = (entry["frame"].get("surface") or {}).get("window_id") if isinstance(
            entry["frame"].get("surface"), dict) else None
        self.scope = _scope(entry)
        self.window = next((owner for owner, window_id, _revision in registered_desktop_windows()
                            if window_id == named), None) if named else None
        self.frames: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))


def _scope(entry: dict) -> dict:
    return {"state": {"authority": dict(entry["authority"]),
                      **({"session_id": entry["bound_session"]} if entry.get("bound_session") else {})}}


def _loaded(file: dict) -> dict:
    """A kept picture or PDF as the client sent it."""
    from openprogram.host._platform.filesystem import filesystem_path

    try:
        data = base64.b64encode(Path(filesystem_path(file["path"])).read_bytes()).decode("ascii")
    except OSError as exc:
        name = file["name"]
        raise MessageRefused("attachment_refused", Both(f"Cannot read attachment: {name}", f"无法读取附件：{name}")) from exc
    return {"type": file["type"], "media_type": file["media_type"], "filename": file["name"], "data": data}


def _run(session_id: str, entry: dict) -> None:
    from openprogram.runtime.jobs.notices import announce_due

    from .turn import start_message

    reply = None
    try:
        reply = _Reply(entry)
        asyncio.run(_start(session_id, entry, reply, start_message))
        _settle(session_id, entry, reply.frames)
    except SessionDeleted:
        _log.debug("conversation %s was deleted", session_id)
    except Exception as exc:  # noqa: BLE001 - tried again, and held when it goes on
        if reply is None or not _settle_admitted(session_id, entry):
            _failed(session_id, entry, exc)
    finally:
        with _lock:
            _running.discard((session_id, entry["id"]))
        announce_due()


async def _start(session_id: str, entry: dict, reply: _Reply, start_message: Any) -> None:
    token = _client_request_id.set(entry["id"])
    try:
        async with one_attempt_at_a_time(session_id, entry["id"]) as owner:
            if not owner:
                await _send_chat_error(reply, session_id, "request_pending", "")
                return
            try:
                cmd = await run_for_conversation(session_id, _command, session_id, entry)
                req = await _parse_chat_command(reply, cmd)
                if req is None:
                    return
                req.client_request_fingerprint = entry["fingerprint"]
                req.kept_audio = list(entry["audio"])
                req.command_ran = bool(entry.get("command_ran"))
                req.starts_goal = bool(entry.get("starts_goal"))
                if reply.window is None:
                    req.surface_ref = None
                await start_message(reply, req, received=time.monotonic())
            except MessageRefused as refused:
                await _send_chat_error(reply, session_id, refused.code, said(refused))
    finally:
        _client_request_id.reset(token)


def _command(session_id: str, entry: dict) -> dict:
    """The ``chat`` command of the entry as of now. A setting it had from the branch and that was changed on the
    branch since is left out: the turn has the new one."""
    now = _choices(session_id, entry["branch_id"])
    changed = {key for key, value in (entry.get("choices") or {}).items() if key in now and now[key] != value}
    kept_on_branch = {override.key for override in TURN_OVERRIDES if override.sticky}
    files = [_loaded(file) for file in entry["files"]
             if file["type"] == "image" or file["media_type"] == "application/pdf"]
    return named_branch(session_id, {
        **{key: value for key, value in entry["frame"].items() if key not in changed or key not in kept_on_branch},
        "action": "chat", "session_id": session_id, "client_request_id": entry["id"], "text": entry["text"],
        **({"branch_id": entry["branch_id"]} if entry["branch_id"] else {}), **({"attachments": files} if files else {}),
    })


def _settle_admitted(session_id: str, entry: dict) -> bool:
    """Take a message that has its turn off the list; whether it has."""
    from openprogram.runtime.execution import default_store

    receipt = default_store().request_receipt(session_id, entry["id"], None)
    if receipt is None:
        return False
    waiting.remove(session_id, entry["id"], "request_admitted", execution_id=receipt.get("execution_id") or "",
                   original_msg_id=receipt.get("original_msg_id") or "")
    return True


def _settle_start(session_id: str, entry: dict) -> None:
    """A start another process began and did not finish: its turn was admitted, or the message waits again."""
    if not _settle_admitted(session_id, entry):
        _change_entry(session_id, entry["id"], lambda current: current.update(state=WAITING))


def _settle(session_id: str, entry: dict, frames: list[dict]) -> None:
    """What became of a start, by the answers its sender would have had."""
    from openprogram.interfaces.server import server as _s

    data = frames[-1]["data"] if frames else {}
    for frame in frames:
        if frame["data"].get("type") == "local_command" and not frame["data"].get("error"):
            # What the command says is shown wherever the conversation is.
            _s._broadcast(json.dumps(frame, ensure_ascii=False, default=str))
    if _settle_admitted(session_id, entry):
        return
    code = str(data.get("code") or "")
    if code == SESSION_DELETED:
        return
    if data.get("type") == "local_command" and not data.get("error"):
        # The command turned out to start no turn: nothing is left to send.
        waiting.remove(session_id, entry["id"], "request_withdrawn")
    elif code in _LATER:
        _change_entry(session_id, entry["id"], lambda current: current.update(
            state=WAITING, not_before=time.time() + _AGAIN_SECONDS))
    elif data:
        _hold(session_id, entry, code or "not_sent", str(data.get("content") or ""))
    else:
        raise RuntimeError("the start of a waiting message had no outcome")


def _failed(session_id: str, entry: dict, exc: Exception) -> None:
    """Something broke: the same start is tried again after a growing pause, then the person is told."""
    from openprogram.runtime.jobs.notices import ADMIT_ATTEMPTS, next_try

    attempts = int(entry.get("attempts") or 0) + 1
    _log.warning("waiting message %s in %s not started (attempt %d)", entry["id"], session_id, attempts, exc_info=exc)
    if attempts < ADMIT_ATTEMPTS:
        _change_entry(session_id, entry["id"], lambda current: current.update(
            state=WAITING, attempts=attempts, not_before=next_try(attempts)))
        return
    _hold(session_id, entry, "not_sent", tr("The turn could not be started: ", "这一轮无法开始：") + f"{type(exc).__name__}: {said(exc)}")


# -- changing the list -----------------------------------------------------------


async def handle_waiting_message(ws: Any, cmd: dict) -> None:
    """Change one waiting message (``do``) and answer with the list, or with the list and why it was not changed."""
    session_id, request_id = str(cmd.get("session_id") or ""), cmd.get("request_id")
    refusal: dict[str, str] = {}
    try:
        added = await _added(ws, cmd) if cmd.get("do") == "edit" and cmd.get("attachments") else None
        await run_for_conversation(session_id, _do, ws, session_id, cmd, added)
    except Refused as refused:
        refusal = {"code": refused.code, "error": refused.text}
    except MessageRefused as refused:
        refusal = {"code": refused.code, "error": said(refused)}
    await ws.send_text(await run_for_conversation(
        session_id, lambda: _frame(session_id, **({"request_id": request_id} if request_id else {}), **refusal)))


async def _added(ws: Any, cmd: dict) -> dict:
    """The files an edit adds, kept before the entry names them."""
    from openprogram.interfaces.server.rbac import limited_access

    session_id = str(cmd["session_id"])
    if waiting.find(await run_for_conversation(session_id, waiting.read, session_id), str(cmd.get("id"))) is None:
        raise _gone()
    files: list[dict] = []
    attachments = cmd["attachments"]
    if not isinstance(attachments, list) or len(attachments) > 20 or any(not isinstance(item, dict) for item in attachments):
        raise Refused("attachment_refused", tr("A message takes a list of at most 20 files", "一条消息最多带 20 个文件"))
    text, audio = await _persist_attachments_with_audio_async(
        session_id, attachments, "", named_here=not limited_access(getattr(ws, "scope", None)),
        client_surface=client_surface(cmd), kept=files)
    return {"text": text, "files": files, "audio": audio}


def _do(ws: Any, session_id: str, cmd: dict, added: dict | None) -> None:
    from openprogram.interfaces.server.rbac import limited_access

    entry_id, do, limited = str(cmd.get("id") or ""), cmd.get("do"), limited_access(getattr(ws, "scope", None))
    if do not in ("edit", "hold", "release", "withdraw", "move", "now", "start"):
        raise Refused("invalid_request", f"unknown change {do!r}")
    entry = waiting.find(waiting.read(session_id), entry_id)
    if entry is None or entry["state"] == STARTING:
        raise _gone()
    if limited and entry["authority"].get("principal_id") != authority_of(ws.scope).get("principal_id"):
        raise Refused("forbidden", tr("Only its sender or the owner of this computer may change this message.",
                                      "只有发送者或这台电脑的所有者可以更改这条消息。"))
    if do == "now" and not _may_steer(ws):
        raise Refused("forbidden", tr("Your access does not include sending into a running reply.",
                                      "你的访问权限不允许向正在运行的回复发送消息。"))
    opens_edit = do == "edit" and not {"text", "files", "attachments"} & cmd.keys()
    if do == "now" and entry.get("steer"):
        return
    if do == "edit" and isinstance(cmd.get("text"), str) and not limited and not limited_access(_scope(entry)):
        cmd = {**cmd, "text": files_of_this_computer(session_id, cmd["text"])}
    if do != "move":
        _take_back(session_id, entry)
    edited = waiting.is_edited(session_id, entry_id)

    def change(content: dict) -> None:
        current = _changeable(content, entry_id)
        if do == "withdraw":
            waiting.take_off(content, entry_id, "request_withdrawn")
            return
        if do == "move":
            content["entries"].remove(current)
            following = [entry["id"] for entry in content["entries"]]
            at = following.index(cmd["before"]) if cmd.get("before") in following else len(following)
            content["entries"].insert(at, current)
            return
        for name in ("now", "steer"):
            current.pop(name, None)
        if opens_edit:
            waiting.begin_edit(session_id, entry_id, ws)
            return
        if do == "hold":
            waiting.held(current, "held")
            return
        if do == "release" and edited and current["state"] == HELD:
            return      # the edit is given up; the message waits for the person as before
        if do == "edit":
            _edit(current, cmd, added)
        for name in ("code", "note", "attempts", "not_before"):
            current.pop(name, None)
        current["state"] = WAITING
        if do == "now":
            current["now"] = {"execution_id": ""}
        elif do == "start":
            current.pop("until", None)
            current["asked"] = True
            content["entries"].remove(current)
            content["entries"].insert(0, current)

    waiting.change(session_id, change)
    if do != "move" and not opens_edit:
        waiting.end_edit(session_id, entry_id)
    if do == "now":
        _settle_steer(session_id, entry)
    elif do == "start":
        from openprogram.interfaces.server.websocket_actions.session.batch import auto_unarchive_session

        auto_unarchive_session(session_id)
    if edited or opens_edit:
        # That an edit was opened or ended is not in the document.
        waiting.changed(session_id)


def _changeable(content: dict, entry_id: str) -> dict:
    entry = waiting.find(content, entry_id)
    if entry is None or entry["state"] == STARTING:
        raise _gone()
    return entry


def _edit(entry: dict, cmd: dict, added: dict | None) -> None:
    """Set the text, ``files`` (the paths of those that stay; all when left out) and what is added. A file's marker
    in the text is the Worker's to keep: a text without the marker of a file that stays gets it again."""
    from openprogram.runtime.conversation.turn_admission.turn_input import input_too_large
    from openprogram.state.messages.attachment_markers import find_markers

    old = {path: whole for whole, _name, path in find_markers(entry["text"])}
    stay = {path for path in old if not isinstance(cmd.get("files"), list) or path in cmd["files"]}
    text = str(cmd["text"]).strip() if isinstance(cmd.get("text"), str) else entry["text"]
    for whole, _name, path in find_markers(text):
        if path in old and path not in stay:
            text = text.replace(whole, "")
    there = {path for _whole, _name, path in find_markers(text)}
    text = "\n".join([text.strip(), *(whole for path, whole in old.items() if path in stay - there)]).strip()
    named = {(name, path) for _whole, name, path in find_markers(text)}
    files = [file for file in entry["files"] if named & {(file["name"], file["path"]), (file["name"], file["named"])}]
    audio = [item for item in entry["audio"] if any(item.get("stored_path") == file["path"] for file in files)]
    if added is not None:
        text = f"{text}\n{added['text']}".strip()
        files, audio = files + added["files"], audio + added["audio"]
    if not text and not entry["frame"].get("recording"):
        raise Refused("empty_message", tr("The message is empty. Withdraw it instead.", "消息为空。如果不想发送，请撤回它。"))
    if too_large := input_too_large(text):
        raise Refused("input_too_large", said(too_large))
    if text != entry["text"] and text.startswith("/"):
        # A command typed in place of what one has sent runs.
        entry.pop("command_ran", None)
        entry.pop("starts_goal", None)
    entry.update(text=text, files=files, audio=audio)
    # They mark places in the text that was sent.
    entry["frame"].pop("text_elements", None)


__all__ = ["Refused", "answer_repeat", "handle_waiting_message", "keep", "keep_if_busy", "listed", "may_wait",
           "named_branch", "sweep"]
