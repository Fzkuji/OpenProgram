"""What was said and done with Live Control, written into the conversation it belongs to: the only record of it."""
from __future__ import annotations

import atexit
import base64
from collections import deque
import itertools
import json
import logging
import math
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Literal, NotRequired, TypedDict
import uuid

_log = logging.getLogger(__name__)

#: The name a step's call has in the conversation. No tool has it: the Agent must not take it for one of its own.
STEP_TOOL = "live_control"
#: A message that is about to be stored is waited for this long.
_MESSAGE_WAIT_S = 10.0

_changed = threading.Condition()
#: What is still to be written, by conversation or message; each has a thread for as long as it is here.
_waiting: dict[str, deque[Callable[[], None]]] = {}


class Entry(TypedDict):
    """A line said, or a step done, with what came of it and the screen after it. ``item`` names it within its session."""

    role: Literal["user", "assistant", "step"]
    text: str
    item: str
    result: NotRequired[str]
    ok: NotRequired[bool]
    jpeg: NotRequired[bytes]


def _store() -> Any:
    from openprogram.runtime.context.session_database import default_db

    return default_db()


def _open(store: Any, conversation: str) -> bool:
    return store.is_created(conversation) and not (store.get_session_meta(conversation) or {}).get("archived")


def ensure_conversation(conversation: str, first_words: str, *, draft_id: str = "", project_id: str = "",
                        private: bool = False) -> str:
    """The conversation to write in: ``conversation`` itself, or one made now with the draft's id. It reads and writes the disk."""
    from openprogram.runtime.agent_registry.manager import get_default
    from openprogram.runtime.conversation.session_settings.session_model import ensure_session_chat_model
    from openprogram.runtime.conversation.turn_runtime.titles import _title_from_text

    store = _store()
    if conversation and _open(store, conversation):
        return conversation
    default = get_default()
    # As the Server makes one from its first message (private_chats.session_fields).
    named = ({"title": "Private chat", "private": True, "_user_titled": True} if private else
             {"title": _title_from_text(first_words.strip()) or "New chat"})
    # A deleted draft gives its id to nothing, and a project can be gone since the draft was opened.
    for session_id, project in itertools.product((draft_id, f"local_{uuid.uuid4().hex[:16]}"), (project_id, "")):
        if not session_id:
            continue
        if _open(store, session_id):
            return session_id
        agent_id = (store.get_session_meta(session_id) or {}).get("agent_id") or (default.id if default else "main")
        try:
            store.create_session(session_id, agent_id, source="web", project_id=project or None, **named)
        except ValueError:
            continue
        if _open(store, session_id):
            try:
                # The first turn runs with a model of its own, which is not the conversation's.
                ensure_session_chat_model(session_id, agent_id)
            except Exception:  # noqa: BLE001 - the turn chooses the model again
                _log.debug("chat model not chosen for %s", session_id, exc_info=True)
            return session_id
    raise RuntimeError("no conversation could be made")


def _later(key: str, write: Callable[[], None]) -> None:
    """Run ``write`` on a thread, after what waits under the same ``key``."""
    with _changed:
        if key in _waiting:
            _waiting[key].append(write)
            return
        _waiting[key] = deque([write])
    threading.Thread(target=_write_all, args=(key,), name=f"live-control-history-{key}", daemon=True).start()


def _write_all(key: str) -> None:
    while True:
        with _changed:
            if not _waiting[key]:
                del _waiting[key]
                _changed.notify_all()
                return
            write = _waiting[key].popleft()
        try:
            write()
        except Exception:  # noqa: BLE001 - one that fails does not keep the others
            _log.warning("live control could not write to %s", key, exc_info=True)


def flush(timeout: float = 3.0) -> None:
    """Wait until everything is written, or ``timeout`` has passed: a turn that runs keeps the branch."""
    with _changed:
        _changed.wait_for(lambda: not _waiting, timeout)


# What was said just before the Worker stops is kept too, unless a turn still runs.
atexit.register(flush)


def write_exchange(conversation: str, entries: list[Entry], live_id: str) -> None:
    """Add an exchange to the conversation as soon as no turn runs there. It returns at once."""
    if conversation and entries:
        _later(conversation, lambda: _write_exchange(conversation, entries, live_id))


def _write_exchange(conversation: str, entries: list[Entry], live_id: str) -> None:
    store = _store()
    claim = _take_branch(store, conversation, f"{live_id}_{entries[0]['item']}")
    if claim is None:
        return
    try:
        agent_id = (store.get_session_meta(conversation) or {}).get("agent_id") or "main"
        for of_user, group in itertools.groupby(entries, key=lambda entry: entry["role"] == "user"):
            said = list(group)
            message = {"id": f"{live_id}_{said[0]['item']}{'' if of_user else '_reply'}", "timestamp": time.time(), "agent_id": agent_id,
                       "live_control": {"session": live_id}}
            if store.message_exists(conversation, message["id"]):
                continue
            if of_user:
                store.append_after_head(conversation, _user_message(message, said))
            else:
                _write_reply(store, conversation, message, said, live_id)
    finally:
        claim.release()


def _take_branch(store: Any, conversation: str, owner: str) -> Any:
    """The selected branch, once nobody else has it; None when the conversation is gone."""
    from openprogram.runtime.execution import branch_holder, default_store
    from openprogram.runtime.execution.recovery.restart import conversation_settling

    def gone() -> bool:
        return not store.is_created(conversation)

    while not gone():
        try:
            claim = branch_holder.take(conversation, owner=owner, wait=math.inf, give_up=gone)
        except branch_holder.BranchTaken:
            time.sleep(1)  # another worker was faster
            continue
        if not conversation_settling(default_store(), conversation):
            return claim
        # A message written now would end a turn that the restart may still go on with.
        claim.release()
        time.sleep(1)
    return None


def _user_message(message: dict[str, Any], said: list[Entry]) -> dict[str, Any]:
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.authority import stamp_schema

    return stamp_schema({**message, "role": "user", "content": "\n".join(entry["text"] for entry in said),
                         "source": "web", "origin": "person", **local_owner_authority()})


def _write_reply(store: Any, conversation: str, message: dict[str, Any], said: list[Entry], live_id: str) -> None:
    from openprogram.runtime.conversation.turn_runtime.call_records import record_call
    from openprogram.state.store.session.record_turns import end_response

    store.append_after_head(conversation, {
        **message, "role": "assistant", "status": "done",
        "content": "\n\n".join(entry["text"] for entry in said if entry["role"] != "step")})
    if not (steps := [entry for entry in said if entry["role"] == "step"]):
        return
    reply_id = message["id"]

    def write_parts(w: Any) -> None:
        reply = w.find(reply_id)
        parts: list[dict[str, Any]] = []
        for entry in said:
            if entry["role"] != "step":
                parts.append({"type": "text", "text": entry["text"]})
                continue
            # The model reads the result of a step before what was said after it.
            end_response(w, reply, reply_id, [*parts, _call_part(live_id, entry)], {})
            parts = []
        if parts:
            end_response(w, reply, reply_id, parts, {})

    store.write_turn(conversation, reply_id, write_parts)
    for entry in steps:
        ok = entry.get("ok", True)
        record_call(store, SimpleNamespace(session_id=conversation), reply_id, f"{live_id}_{entry['item']}", name=STEP_TOOL,
                    sent={"line": entry["text"]}, result=entry.get("result") or ("done" if ok else "failed"), programs={},
                    is_error=not ok, outcome=None, status="completed" if ok else "error",
                    media=_kept(store, conversation, entry.get("jpeg")))


def _call_part(live_id: str, entry: Entry) -> dict[str, Any]:
    return {"type": "tool", "tool": STEP_TOOL, "tool_call_id": f"{live_id}_{entry['item']}",
            "input": json.dumps({"line": entry["text"]}, ensure_ascii=False)}


def _kept(store: Any, conversation: str, jpeg: bytes | None) -> list[dict]:
    from openprogram.models.providers.types import ImageContent
    from openprogram.state.store.session.files.media import records_for_blocks

    if not jpeg:
        return []
    picture = ImageContent(data=base64.b64encode(jpeg).decode("ascii"), mime_type="image/jpeg")
    # The text of a result stands before its picture.
    return [{**record, "index": 1} for record in records_for_blocks(store._session_dir(conversation), [picture])]  # noqa: SLF001


def _mark(store: Any, conversation: str, msg_id: str, marks: dict[str, str]) -> bool:
    return store.merge_node(conversation, msg_id, lambda node: {"metadata": {
        "live_control": {**((node.metadata or {}).get("live_control") or {}), **marks}}})


def mark_spoken(conversation: str, msg_id: str, live_id: str) -> None:
    """Mark the message of a turn that was asked for here. It returns at once: the turn stores its message a moment later."""

    def mark() -> None:
        store, until = _store(), time.monotonic() + _MESSAGE_WAIT_S
        while not _mark(store, conversation, msg_id, {"session": live_id}) and time.monotonic() < until:
            time.sleep(0.05)

    _later(f"{conversation} {msg_id}", mark)
