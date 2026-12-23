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

The continuation is a turn of the same branch admitted from the failed
turn's own request, so it has exactly the model, tools and permissions that
turn had. A Goal goes on through its own next turn instead (the
``limit_reset`` turn moment). Before it starts, the continuation is dropped
when the conversation went on without it: a newer turn on the branch, the
message sent again, or a rewind past the reply.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from openprogram.host._platform import background_passes, changes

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

PROMPT = (
    "The usage limit that ended the previous turn has reset. Continue from where it stopped, using the saved "
    "conversation; if the last request has no answer yet, answer it now. Inspect the actual state before you repeat "
    "an action. This note comes from the runtime, not from the user."
)

_lock = threading.RLock()


def _path() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "limit_continuations.json"


def _read() -> dict[str, dict]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    records = data.get("records") if isinstance(data, dict) else None
    return {key: value for key, value in records.items() if isinstance(value, dict)} if isinstance(records, dict) else {}


def _change(reply_id: str, change) -> dict | None:
    """Replace one record by ``change(record or None)`` (None removes it) and tell the windows."""
    from openprogram.host._platform.filesystem import write_json_atomic
    from openprogram.host._platform.locking import advisory_lock

    with _lock, advisory_lock(_path().with_suffix(".lock")):
        records = _read()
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
    """A turn of a conversation someone reads: not a check-in, a scheduled run or a sub-agent."""
    from openprogram.runtime.execution.projections.foreground import FOREGROUND_SOURCES
    return not request.get("background") and request.get("source") in FOREGROUND_SOURCES | {"process_exit"}


def reset_time(row: dict, now: float) -> tuple[float, dict] | None:
    """``(reset, cause)`` when a failed reply's row names a limit that resets, else None."""
    cause = row.get("error_cause") if isinstance(row.get("error_cause"), dict) else {}
    if cause.get("cause") == "quota_exhausted":
        reset = cause.get("resets_at")
    elif not cause and row.get("error_reason") == "rate_limit":
        after = row.get("error_retry_after_s")
        reset = now + after if isinstance(after, (int, float)) and not isinstance(after, bool) else None
    else:
        return None
    if not isinstance(reset, (int, float)) or isinstance(reset, bool) or reset <= 0:
        return None
    return float(reset), cause


def _count_so_far(request: dict) -> int:
    """How many continuations in a row led to this turn. A continuation a
    Worker restart cut off goes on under another message with the same count."""
    mark = request.get("limit_continuation")
    if not isinstance(mark, dict):
        return 0
    if mark.get("message_id") != request.get("user_msg_id") and not request.get("restart_resume"):
        return 0
    return int(mark.get("count") or 0)


def _goal(name: str, session_id: str, execution_id: str) -> Any:
    from openprogram.runtime.conversation import turn_hooks
    provider = turn_hooks.provider("limit_reset")
    return getattr(provider, name)(session_id, execution_id) if provider is not None else None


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
    if not payload or payload.get("kind") != "chat":
        return
    request = payload.get("request") or {}
    source = store.get_execution_input(execution.execution_id)
    reply_id = getattr(source, "assistant_message_id", None)
    if not reply_id or not _own_turn(request):
        return
    rows = default_db().get_messages_by_id(execution.session_id, [reply_id]) or []
    now = time.time()
    found = reset_time(rows[0], now) if rows else None
    if found is None:
        return
    reset, cause = found
    if reset - now > MAX_WAIT_SECONDS:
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
        "goal": attempts is not None,
        "limit": cause.get("limit"), "provider": cause.get("provider"), "created_at": now,
    }
    # A repeated notice of the same end changes nothing, a cancel included.
    _change(reply_id, lambda before: before or record)


# ── what the person sees and does ──────────────────────────────────────

def view(session_id: str, reply_id: str) -> dict | None:
    """The continuation of one failed reply, as the chat shows it."""
    record = _read().get(reply_id)
    if record is None or record.get("session_id") != session_id:
        return None
    state = record["state"]
    if state == WAITING and not record.get("asked") and not enabled():
        state = OFF
    return {"reply_id": reply_id, "state": state, "resets_at": record.get("resets_at"),
            "continues_at": record.get("continues_at"), "count": int(record.get("count") or 0),
            "max_in_a_row": MAX_IN_A_ROW}


def cancel(session_id: str, reply_id: str) -> dict | None:
    """The person does not want this continuation."""
    def change(record):
        if record and record.get("session_id") == session_id:
            record.update(state=CANCELLED)
            record.pop("asked", None)
        return record
    _change(reply_id, change)
    return view(session_id, reply_id)


def ask(session_id: str, reply_id: str) -> dict | None:
    """The person asks for the continuation: at the reset, or now when it has
    passed. It holds with the setting off and starts the count over."""
    def change(record):
        if record and record.get("session_id") == session_id:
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
    newer = []
    for execution in store.list_for_session(session_id):  # newest first
        if execution.execution_id == failed_id:
            break
        payload = store.get_agent_turn_input(execution.execution_id)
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

    The turn takes its branch's run slot before it is admitted and holds it
    until it ends, like a message the person types."""
    from openprogram.runtime.conversation.process_notices import _branch_of_last_reply
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.conversation.run_control import run_slot
    from openprogram.runtime.events import emit_ws_frame
    from openprogram.runtime.execution.projections.foreground import CHANNEL_SOURCES
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout

    session_id = record["session_id"]
    payload = store.get_agent_turn_input(record["execution_id"])
    source = store.get_execution_input(record["execution_id"])
    key = f"limit_reset:{record['execution_id']}"
    message_id = store.admission_execution_id(session_id, key) + "_user"
    request = dict(payload["request"])
    request.update(
        user_text=PROMPT, user_msg_id=message_id, user_already_persisted=False, history_override=None,
        attachments=None, spawn_caller=None, surface_context=None, goal_context=None, goal_trigger=False,
        goal_verification=None, goal_previous_execution=None, notice=None, starts_goal=False, restart_resume=False,
        limit_continuation={"message_id": message_id, "count": int(record.get("count") or 0) + 1},
    )
    if request.get("source") in CHANNEL_SOURCES:
        # The receiving thread of that message has ended: the chat's bound
        # channel gets the reply (``bound_reply.delivered_here``).
        request["source"] = "web"
    request.pop("branch_from", None)
    branch_id = _branch_of_last_reply(session_id, request.get("branch_id"), source)
    if branch_id:
        request["branch_id"] = branch_id
    try:
        if not run_slot.reserve(session_id, message_id, lock_wait=0, branch_id=branch_id):
            return False
    except SessionLockTimeout:
        return False
    adapter = CanonicalAgentAdapter(store=store, event_sink=emit_ws_frame)
    try:
        admission = adapter.admit_payload(
            session_id=session_id, payload=dict(payload, request=request), trusted_actor=source.trusted_actor,
            user_message_id=message_id, assistant_message_id=f"{message_id}_reply",
            config_snapshot_ref=source.config_snapshot_ref, admission_key=key,
        )
    except BaseException:
        run_slot.release(session_id, message_id)
        raise

    def activate() -> None:
        try:
            asyncio.run(adapter.activate(admission))
        except Exception:  # noqa: BLE001 - the turn's own failure is on its reply
            adapter.fail_admission(admission, reason_code="limit_continuation_activation_failed")
        finally:
            run_slot.finish(session_id, message_id, execution_id=admission.execution_id)

    thread = threading.Thread(target=activate, daemon=True, name="limit-continuation")
    if not run_slot.activate(session_id, message_id, execution_id=admission.execution_id,
                             status_version=getattr(admission, "status_version", 0), runner=thread):
        adapter.fail_admission(admission, reason_code="limit_continuation_activation_failed")
        run_slot.release(session_id, message_id)
        return True
    thread.start()
    return True


def _continue(record: dict, reply_id: str, now: float) -> dict | None:
    """What the due record becomes: None once it started or was dropped."""
    from openprogram.runtime.conversation.run_control import is_turn_running, is_worker_stopping
    from openprogram.runtime.execution import default_store

    if not record.get("asked"):
        if not enabled():
            return {**record, "state": OFF}
        if now - float(record["continues_at"]) > MAX_OVERDUE_SECONDS:
            return {**record, "state": EXPIRED}
    store = default_store()
    session_id = record["session_id"]
    if superseded(store, record, reply_id):
        return None
    if is_worker_stopping():
        return record
    later = {**record, "continues_at": now + BUSY_RETRY_SECONDS}
    if is_turn_running(session_id) or store.list_nonterminal(session_id=session_id):
        return later
    if record.get("goal"):
        # A Goal that cannot go on (paused, ended or spent meanwhile) says so itself.
        _goal("resume", session_id, record["execution_id"])
        return None
    return None if _start_turn(store, record, reply_id) else later


def sweep(now: float | None = None) -> float | None:
    """Start what is due; the time of the next one, or None when nothing waits."""
    now = time.time() if now is None else now
    upcoming: list[float] = []
    for reply_id, record in _read().items():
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
        _change(reply_id, lambda current, seen=record, then=after: then if current == seen else current)
        if after is not None and after["state"] == WAITING:
            upcoming.append(max(float(after["continues_at"]), now + 1.0))
    return min(upcoming) if upcoming else None


async def run_limit_continuations(stop: asyncio.Event) -> None:
    """Worker loop: start each continuation when its limit has reset, until ``stop`` is set."""
    from openprogram.runtime.conversation.process_notices import _first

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
            await _first(stop, (changed,), wait)
            background_passes.because("signal" if changed.is_set() else "interval")
    finally:
        unsubscribe()


__all__ = ["MAX_IN_A_ROW", "PROMPT", "TOPIC", "ask", "cancel", "enabled", "forget", "reset_time", "run_limit_continuations",
           "superseded", "sweep", "turn_finished", "view"]
