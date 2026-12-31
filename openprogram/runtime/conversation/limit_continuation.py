"""Go on by itself with a turn that a usage limit ended, once the limit resets.

As in Claude Code: when a plan or rate limit ends a reply and the failure
says when it resets, the conversation continues at that time, at most
:data:`MAX_IN_A_ROW` times in a row. A completed turn or a message of the
person's starts the count over. It holds for OpenProgram's own models and
for the agents that run inside it, because both leave the same failure
fields on the reply (``errors.failure_cause``).

The waiting continuations are in ``<state dir>/limit_continuations.json``,
keyed by the failed reply, so a Worker that starts again goes on with them.
The person can cancel one, ask for one that is not waiting, and turn all of
them off (setting ``limits.auto_continue``).

The continuation is a turn of the same branch that continues the failed
turn (``following_request``), so it has the model, tools and permissions that turn had,
except for a model, effort, Fast, Sandbox or permission mode the person chose
for the branch meanwhile (``branch_config.changed_choices``). A Goal goes on
through its own next turn instead (the ``limit_reset`` turn moment): its
completion check is a completion check again. Before it starts, the
continuation is dropped when the conversation went on without it: a newer
turn on the branch, the message sent again, or a rewind past the reply.

A run of a scheduled task is run again the same way, on the task's branch,
unless the task was run, switched off or deleted meanwhile. A sub-agent, an
always-on Agent's check-in and a single answer asked for by a program (the
command line, the API, MCP, A2A) or by a paired computer are not continued (:data:`NOT_CONTINUED`):
the reply says who goes on instead.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from openprogram.host._platform import background_passes, changes
from openprogram.models.providers.failures.limit_reset import reset_time

_log = logging.getLogger(__name__)

SETTING = "limits.auto_continue"
MAX_IN_A_ROW = 3
#: Added to the reset: the provider's clock and this computer's differ a little.
RESET_MARGIN_SECONDS = 10.0
#: A reset the failure names as already past is tried again this much later.
PASSED_RESET_SECONDS = 60.0
#: A reset further away than a weekly window is only shown.
MAX_WAIT_SECONDS = 8 * 86400.0
#: A continuation overdue by more than this (the Worker was off) waits for the person.
MAX_OVERDUE_SECONDS = 86400.0
#: A busy conversation, or a start that failed, is looked at again this much later.
BUSY_RETRY_SECONDS = 15.0
START_ATTEMPTS = 5
#: The loop looks on its own at least this often; a computer that slept is seen within it.
RESYNC_SECONDS = 300.0
KEEP_SECONDS = 30 * 86400.0
#: Signalled when a record changes.
TOPIC = "limit_continuations"

WAITING, CANCELLED, OFF, STOPPED, EXPIRED, FAILED = (
    "waiting", "cancelled", "off", "stopped", "expired", "failed")
#: Something else goes on with it; the record's ``why`` says what: the agent
#: that started a sub-agent (``helper``), the next check-in (``check_in``), or
#: whoever asked for this one answer (``one_shot``).
NOT_CONTINUED = "not_continued"
#: Callers that wait for one answer and are gone when the limit resets.
_ONE_ANSWER = frozenset({"cli", "api", "mcp", "a2a"})

PROMPT = (
    "The usage limit that ended the previous turn has reset. Continue from where it stopped, using the saved "
    "conversation; if the last request has no answer yet, answer it now. Inspect the actual state before you repeat "
    "an action. This note comes from the runtime, not from the user."
)

#: Added to a scheduled run's notes: it starts clean, without what the cut-off run did in its conversation.
TASK_NOTE = (
    "A usage limit ended an earlier run of this task before it was done. Inspect the actual state before you repeat "
    "an action it may have made."
)

_lock = threading.RLock()


def _path() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "limit_continuations.json"


def _read() -> dict[str, dict]:
    """The records, to show; none while the file cannot be read."""
    try:
        return _stored(seconds=0.25)
    except OSError:
        return {}


def _stored(*, seconds: float | None = None) -> dict[str, dict]:
    """The records. Raises ``OSError`` when the file is there and cannot be read: whoever writes it from
    what was read would otherwise drop the continuations of all other conversations."""
    from openprogram.host._platform.filesystem import retry_sharing_violation
    try:
        # On Windows another program, such as a virus scanner, can hold the file for a moment.
        data = json.loads(retry_sharing_violation(_path().read_bytes, seconds=seconds))
    except (FileNotFoundError, ValueError):
        return {}
    records = data.get("records") if isinstance(data, dict) else None
    return {key: value for key, value in records.items() if isinstance(value, dict)} if isinstance(records, dict) else {}


def _change(reply_id: str, change) -> dict | None:
    """Replace one record by ``change(record or None)`` (None removes it) and tell the windows."""
    from openprogram.host._platform.filesystem import write_json_atomic
    from openprogram.host._platform.locking import advisory_lock

    with _lock, advisory_lock(_path().with_suffix(".lock")):
        records = _stored()
        before = records.get(reply_id)
        after = change(dict(before) if before else None)
        if after == before:
            return after
        if after is None:
            records.pop(reply_id, None)
        else:
            records[reply_id] = after
        oldest = time.time() - KEEP_SECONDS
        records = {key: value for key, value in records.items() if float(value.get("created_at") or 0) >= oldest}
        write_json_atomic(_path(), {"records": records})
    changes.signal(TOPIC)
    _broadcast(str((after or before or {}).get("session_id") or ""), reply_id)
    return after


def _broadcast(session_id: str, reply_id: str) -> None:
    try:
        from openprogram.runtime import interface_link
        interface_link.broadcast({"type": "limit_continuation",
                                  "data": {"session_id": session_id, "reply_id": reply_id}})
    except Exception:  # noqa: BLE001 - live refresh only; a window reads the record when it opens
        _log.debug("limit continuation frame not sent", exc_info=True)


def enabled() -> bool:
    from openprogram.state.settings import setting_value
    return setting_value(SETTING) is not False


# ── a turn ended ───────────────────────────────────────────────────────

def _own_turn(request: dict) -> bool:
    """A turn of a conversation someone reads: not a check-in, a scheduled run, a sub-agent, an
    answer to a program or one model of a comparison, which says that it could not answer."""
    return bool(request) and not (request.get("background") or request.get("compare") or _left_to(request)
                                  or request.get("source") == "scheduler")


def _task(request: dict) -> str | None:
    """The scheduled task this turn is a run of."""
    task = request.get("scheduled_task")
    return str(task["id"]) if isinstance(task, dict) and task.get("id") else None


def _left_to(request: dict) -> str | None:
    """Who goes on with a turn that is not continued; None for any other turn."""
    if request.get("source") == "agent_spawn":
        return "helper"
    if request.get("speaker_id") == "runtime/always_on":
        return "check_in"
    return "one_shot" if request.get("source") in _ONE_ANSWER else None


def _count_so_far(request: dict) -> int:
    """How many continuations in a row led to this turn. A continuation a
    Worker restart cut off goes on under another message with the same count."""
    mark = request.get("limit_continuation")
    if not isinstance(mark, dict):
        return 0
    if mark.get("message_id") != request.get("user_msg_id") and not request.get("restart_resume"):
        return 0
    return int(mark.get("count") or 0)


def _goal(name: str, session_id: str, execution_id: str, *changed: dict) -> Any:
    from openprogram.runtime.conversation import turn_hooks
    provider = turn_hooks.provider("limit_reset")
    return getattr(provider, name)(session_id, execution_id, *changed) if provider is not None else None


def turn_finished(store: Any, execution: Any) -> None:
    """Record the continuation of a turn that a limit ended. Never raises."""
    try:
        _record_failure(store, execution)
    except Exception:  # noqa: BLE001 - the turn's end does not depend on it
        _log.warning("limit continuation of %s not recorded", getattr(execution, "execution_id", ""), exc_info=True)


def _record_failure(store: Any, execution: Any) -> None:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.execution.model import ExecutionStatus

    if execution.status is not ExecutionStatus.FAILED:
        return
    payload = store.get_agent_turn_input(execution.execution_id)
    if payload:
        request = (payload.get("request") or {}) if payload.get("kind") == "chat" else {}
    else:
        job = getattr(store, "get_job_agent_input", lambda _id: None)(execution.execution_id) or {}
        request = {**(job.get("turn_request") or {}), "source": "agent_spawn"} if job else {}
    source = store.get_execution_input(execution.execution_id)
    reply_id = getattr(source, "assistant_message_id", None)
    left_to, task = _left_to(request), _task(request)
    if not reply_id or not (_own_turn(request) or left_to or task):
        return
    rows = default_db().get_messages_by_id(execution.session_id, [reply_id]) or []
    now = time.time()
    found = reset_time(rows[0], now) if rows else None
    if found is None or found[0] - now > MAX_WAIT_SECONDS:
        if _count_so_far(request):
            _tell_channel(execution.session_id, {"state": "ended"})
        return
    reset, cause = found
    if left_to:
        _change(reply_id, lambda before: before or {
            "session_id": execution.session_id, "execution_id": execution.execution_id,
            "state": NOT_CONTINUED, "why": left_to, "resets_at": reset, "created_at": now})
        return
    attempts = _goal("attempts", execution.session_id, execution.execution_id)
    if attempts is None and request.get("goal_trigger"):
        return  # a Goal that does not wait for the limit: ended, or restarted by its Agent's wake
    count = _count_so_far(request) if attempts is None else int(attempts)
    due = reset + RESET_MARGIN_SECONDS if reset > now else now + PASSED_RESET_SECONDS
    record = {
        "session_id": execution.session_id, "execution_id": execution.execution_id,
        "state": STOPPED if count >= MAX_IN_A_ROW else WAITING,
        "resets_at": reset, "continues_at": due, "count": count,
        "goal": attempts is not None, **({"task": task} if task else {}),
        "choices": _choices(execution.session_id, reply_id, request, source),
        "limit": cause.get("limit"), "provider": cause.get("provider"), "created_at": now,
    }
    # A repeated notice of the same end changes nothing, a cancel included.
    if _change(reply_id, lambda before: before or record) is record and _count_so_far(request):
        _tell_channel(execution.session_id, _shown(reply_id, record))


def _tell_channel(session_id: str, shown: dict) -> None:
    """Tell the chat channel the conversation is bound to that it does not go on as it was told."""
    try:
        from openprogram.runtime import channel_link
        from openprogram.runtime.conversation import bound_reply
        target = bound_reply.reply_target(session_id)
        line = channel_link.limit_line(shown, (target.channel, target.account_id, target.peer_id)) if target is not None else ""
        if line:
            bound_reply.run_for_recipient(
                target.channel, target.account_id, target.peer_id,
                lambda: channel_link.post_message(target.channel, target.account_id, target.peer_id, line,
                                                  thread_id=target.thread_id))
    except Exception:  # noqa: BLE001 - the App shows the same on the reply
        _log.warning("chat channel of %s not told about a limit", session_id, exc_info=True)


def _branch(session_id: str, request: dict, source: Any) -> str | None:
    from openprogram.runtime.conversation.process_notices import _branch_of_last_reply
    return _branch_of_last_reply(session_id, request.get("branch_id"), source)


def _choices(session_id: str, reply_id: str, request: dict, source: Any) -> dict | None:
    """What is chosen for the branch as the turn ends; a later change is taken over."""
    from openprogram.runtime.conversation.session_settings.branch_config import branch_choices
    try:
        return branch_choices(session_id, _branch(session_id, request, source))
    except Exception:  # noqa: BLE001 - the continuation then keeps the turn's own settings
        _log.warning("settings of the branch of %s not read", reply_id, exc_info=True)
        return None


def _changed(record: dict, request: dict, source: Any) -> dict:
    from openprogram.runtime.conversation.session_settings.branch_config import changed_choices
    session_id = record["session_id"]
    return changed_choices(session_id, _branch(session_id, request, source), record.get("choices"))


# ── what the person sees and does ──────────────────────────────────────

def view(session_id: str, reply_id: str) -> dict | None:
    """The continuation of one failed reply, as the chat shows it."""
    record = _read().get(reply_id)
    return _shown(reply_id, record) if record and record.get("session_id") == session_id else None


def _shown(reply_id: str, record: dict) -> dict:
    state = record["state"]
    if state == WAITING and not record.get("asked") and not enabled():
        state = OFF
    return {"reply_id": reply_id, "state": state, "resets_at": record.get("resets_at"),
            "continues_at": record.get("continues_at"), "count": int(record.get("count") or 0),
            "max_in_a_row": MAX_IN_A_ROW, **({"why": record["why"]} if record.get("why") else {})}


def of_conversation(session_id: str) -> dict[str, dict]:
    """What :func:`view` says, by the execution whose reply it is, for one conversation."""
    return {str(record.get("execution_id")): _shown(reply_id, record) for reply_id, record in _read().items()
            if record.get("session_id") == session_id}


def latest(session_id: str) -> dict | None:
    """What :func:`view` says of the conversation's newest limited reply; None once the conversation went on
    without it. For a surface that names no reply (a chat channel's ``/continue``)."""
    from openprogram.runtime.execution import default_store
    mine = [(float(record.get("created_at") or 0), reply_id, record) for reply_id, record in _read().items()
            if record.get("session_id") == session_id]
    if not mine:
        return None
    _at, reply_id, record = max(mine, key=lambda item: item[:2])
    return None if superseded(default_store(), record, reply_id) else _shown(reply_id, record)


def messages_wait_until(session_id: str, branch_id: str) -> float | None:
    """When a message that waits for ``branch_id`` may start, if a limit ended the last turn there: the
    continuation goes first, and without one the message waits for the reset. None: nothing holds it back."""
    from openprogram.runtime.execution import default_store

    now, store = time.time(), default_store()
    for reply_id, record in _read().items():
        if record.get("session_id") != session_id:
            continue
        waits = _shown(reply_id, record)["state"] == WAITING
        until = float(record.get("continues_at" if waits else "resets_at") or 0)
        if until <= now and not waits:
            continue
        request = (store.get_agent_turn_input(record["execution_id"]) or {}).get("request") or {}
        branch = _branch(session_id, request, store.get_execution_input(record["execution_id"]))
        if branch in (None, branch_id) and not superseded(store, record, reply_id):
            # One that is due starts in a moment; what waits for it is looked at again then.
            return max(until, now + BUSY_RETRY_SECONDS)
    return None


def cancel(session_id: str, reply_id: str) -> dict | None:
    """The person does not want this continuation."""
    def change(record):
        if record and record.get("session_id") == session_id and record["state"] != NOT_CONTINUED:
            record.update(state=CANCELLED)
            record.pop("asked", None)
        return record
    _change(reply_id, change)
    return view(session_id, reply_id)


def ask(session_id: str, reply_id: str) -> dict | None:
    """The person asks for the continuation: at the reset, or now when it has
    passed. It holds with the setting off and starts the count over."""
    def change(record):
        if record and record.get("session_id") == session_id and record["state"] != NOT_CONTINUED:
            now = time.time()
            reset = float(record.get("resets_at") or 0)
            record.update(state=WAITING, asked=True, count=0, start_attempts=0, created_at=now,
                          continues_at=reset + RESET_MARGIN_SECONDS if reset > now else now)
        return record
    _change(reply_id, change)
    return view(session_id, reply_id)


def forget(session_id: str) -> None:
    """Drop what is kept of a conversation that was deleted."""
    for reply_id, record in _read().items():
        if record.get("session_id") == session_id:
            _change(reply_id, lambda _before: None)


# ── starting it ────────────────────────────────────────────────────────

def _user_message(store: Any, execution_id: str) -> str | None:
    return getattr(store.get_execution_input(execution_id), "user_message_id", None)


def _task_due(task_id: str) -> bool:
    """Whether the scheduled task is still there and switched on."""
    from openprogram.runtime import scheduler_link
    return any(str(task.get("id")) == task_id and task.get("enabled", True) is not False
               for task in scheduler_link.scheduled_tasks())


def superseded(store: Any, record: dict, reply_id: str) -> bool:
    """Whether the conversation went on without this continuation."""
    from openprogram.runtime.context.session_database import default_db

    session_id, failed_id = record["session_id"], record["execution_id"]
    db = default_db()
    session = db.get_session(session_id)
    failed = store.get_agent_turn_input(failed_id)
    if not session or session.get("archived") or not failed:
        return True
    if session.get("branch_refs"):
        if db.branch_holding(session_id, reply_id) is None:
            return True  # a rewind took the reply off every branch
    elif not any(row.get("id") == reply_id for row in db.get_branch(session_id) or []):
        return True
    branch_id = (failed.get("request") or {}).get("branch_id")
    task = _task(failed.get("request") or {})
    if task and not _task_due(task):
        return True
    newer = []
    for execution in store.list_for_session(session_id):  # newest first
        if execution.execution_id == failed_id:
            break
        payload = store.get_agent_turn_input(execution.execution_id)
        if task and payload and _task(payload.get("request") or {}) == task:
            return True  # the task's next firing came first
        if payload and payload.get("kind") == "chat" and _own_turn(payload.get("request") or {}):
            if (payload.get("request") or {}).get("branch_id") == branch_id:
                return True
            newer.append(_user_message(store, execution.execution_id))
    message = _user_message(store, failed_id)
    if not newer or not message:
        return False
    # The message sent again (a retry, an edit) is a sibling on a branch of its own.
    rows = {row.get("id"): row for row in db.get_messages_by_id(
        session_id, [message, *(other for other in newer if other)]) or []}
    asked = rows.pop(message, None)
    return asked is not None and any(row.get("predecessor") == asked.get("predecessor") for row in rows.values())


def _start_turn(store: Any, record: dict, reply_id: str) -> bool:
    """Admit the continuation and run it on a thread; False while the conversation is busy.

    The turn takes its branch before it is admitted and has it until it
    ends, like a message the person types."""
    from openprogram.runtime.agent.turns.request import following_request
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.conversation.session_settings.branch_config import with_choices
    from openprogram.runtime.conversation.turn_admission.start_turn import start_turn
    from openprogram.runtime.events import emit_ws_frame
    from openprogram.runtime.execution.branch_holder import BranchTaken, take
    from openprogram.runtime.execution.projections.foreground import CHANNEL_SOURCES
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout

    session_id = record["session_id"]
    payload = store.get_agent_turn_input(record["execution_id"])
    source = store.get_execution_input(record["execution_id"])
    key = f"limit_reset:{record['execution_id']}"
    message_id = store.admission_execution_id(session_id, key) + "_user"
    failed = payload["request"]
    asked: dict[str, Any] = {"user_text": PROMPT}
    if _task(failed):
        # A run starts clean, so it is the whole task again and not "continue".
        asked = {name: failed[name] for name in ("user_text", "history_override", "quiet_finish") if name in failed}
        # Once, however often the run is made again.
        asked["run_note"] = "\n\n".join(dict.fromkeys(note for note in (failed.get("run_note"), TASK_NOTE) if note))
    if failed.get("source") in CHANNEL_SOURCES:
        # The receiving thread of that message has ended: the chat's bound
        # channel gets the reply (``bound_reply.delivered_here``).
        asked["source"] = "web"
    branch_id = _branch(session_id, failed, source)
    request = following_request(
        with_choices(failed, _changed(record, failed, source)), **asked, user_msg_id=message_id, branch_id=branch_id,
        limit_continuation={"message_id": message_id, "count": int(record.get("count") or 0) + 1},
    )
    try:
        claim = take(session_id, branch_id, owner=message_id, at_once=True)
    except (BranchTaken, SessionLockTimeout):
        return False
    adapter = CanonicalAgentAdapter(store=store, event_sink=emit_ws_frame)
    try:
        admission = adapter.admit_payload(
            session_id=session_id, payload=dict(payload, request=request), trusted_actor=source.trusted_actor,
            user_message_id=message_id, assistant_message_id=f"{message_id}_reply",
            config_snapshot_ref=source.config_snapshot_ref, admission_key=key,
        )
    except BaseException:
        claim.release()
        raise
    start_turn(adapter, admission, claim, name="limit-continuation")
    return True


def _continue(record: dict, reply_id: str, now: float) -> dict | None:
    """What the due record becomes: None once it started or was dropped."""
    from openprogram.runtime.conversation.run_control import is_worker_stopping
    from openprogram.runtime.execution import branch_holder, default_store

    store = default_store()
    session_id = record["session_id"]
    if superseded(store, record, reply_id):
        return None
    if not record.get("asked"):
        if not enabled():
            return {**record, "state": OFF}
        if now - float(record["continues_at"]) > MAX_OVERDUE_SECONDS:
            return {**record, "state": EXPIRED}
    if is_worker_stopping():
        return record
    later = {**record, "continues_at": now + BUSY_RETRY_SECONDS}
    failed = record["execution_id"]
    request = (store.get_agent_turn_input(failed) or {}).get("request") or {}
    source = store.get_execution_input(failed)
    if branch_holder.taken(store, session_id, _branch(session_id, request, source)):
        return later
    if record.get("goal"):
        # A Goal that cannot go on (paused, ended or spent meanwhile) says so itself.
        _goal("resume", session_id, failed, _changed(record, request, source))
        return None
    return None if _start_turn(store, record, reply_id) else later


def sweep(now: float | None = None) -> float | None:
    """Start what is due; the time of the next one, or None when nothing waits."""
    now = time.time() if now is None else now
    upcoming: list[float] = []
    for reply_id, record in _stored().items():
        if record.get("state") != WAITING:
            continue
        if float(record.get("continues_at") or 0) > now:
            upcoming.append(float(record["continues_at"]))
            continue
        try:
            after = _continue(record, reply_id, now)
        except Exception:  # noqa: BLE001 - one conversation never stops the others
            attempts = int(record.get("start_attempts") or 0) + 1
            _log.warning("limit continuation in %s not started (attempt %d)", record.get("session_id"), attempts,
                         exc_info=True)
            after = {**record, "start_attempts": attempts, "continues_at": now + BUSY_RETRY_SECONDS * attempts,
                     "state": FAILED if attempts >= START_ATTEMPTS else WAITING}
        # A cancel that came while this one was looked at stays.
        kept = _change(reply_id, lambda current, seen=record, then=after: then if current == seen else current)
        if after is not None and after["state"] != WAITING and kept is after:
            # The chat was told when it would go on; now it does not.
            _tell_channel(record["session_id"], _shown(reply_id, after))
        if after is not None and after["state"] == WAITING:
            upcoming.append(max(float(after["continues_at"]), now + 1.0))
    return min(upcoming) if upcoming else None


async def run_limit_continuations(stop: asyncio.Event) -> None:
    """Worker loop: start each continuation when its limit has reset, until ``stop`` is set."""
    notices = await asyncio.to_thread(importlib.import_module, "openprogram.runtime.conversation.process_notices")
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()

    def poke(_keys) -> None:
        try:
            loop.call_soon_threadsafe(changed.set)
        except RuntimeError:  # the loop is closing
            pass

    unsubscribe = changes.subscribe(TOPIC, poke)
    try:
        while not stop.is_set():
            changed.clear()
            try:
                upcoming = await asyncio.to_thread(sweep)
            except Exception:  # noqa: BLE001 - the next look reads the records again
                _log.warning("limit continuations not read", exc_info=True)
                upcoming = None
            wait = RESYNC_SECONDS if upcoming is None else min(RESYNC_SECONDS, max(0.0, upcoming - time.time()))
            await notices._first(stop, (changed,), wait)
            background_passes.because("signal" if changed.is_set() else "interval")
    finally:
        unsubscribe()


__all__ = ["MAX_IN_A_ROW", "NOT_CONTINUED", "PROMPT", "TOPIC", "ask", "cancel", "enabled", "forget", "latest",
           "messages_wait_until", "of_conversation", "run_limit_continuations", "superseded", "sweep", "turn_finished", "view"]
