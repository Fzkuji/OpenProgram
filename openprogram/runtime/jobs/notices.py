"""Tell an agent when work it handed off in the background ends.

As in Claude Code, a background agent (``agent(run_in_background=true)``,
``send_message``) that finishes starts a turn in the conversation that
sent it, saying so. Nothing is said when the sender already read the
result with ``read_conversation``. Each agent's part of the notice is the
result block of ``agent_result.render``: final reply, files changed and
usage, the same shape the ``agent`` tool returns when the caller waits.
A helper the person stopped, one a default limit stopped, and one that has
stalled (``delegation_watch``) are told the same way. A conversation that is
mid-turn gets the notice once the turn on its branch ends, and every agent
that finished meanwhile arrives in that one notice. The notice is an
automated event, never a message from the user.

``send_message(to=…, notify_when_idle=true)`` with no message rides the
same queue: a watch entry that turns into one notice, carrying the
target's latest reply, once the target branch or session goes idle.

A message passed on is answered at the end of the chain (``hold``): when
A asks B and B, in that turn, asks C, A's notice waits until C's reply
has reached B and B's turn on it has ended, and then carries B's answer
from that turn, not B's "I asked C" (the always-on hand-off's
``owed_after`` chain). Each conversation's notices file records which
results its notice turns have answered (``answered``).

Pending notices live in ``<caller-session-dir>/notices.json`` so a worker
restart does not lose them; the worker loop (``run_job_notices``) delivers
them. The entries one notice turn carries are taken as a batch
(``in_flight``) and count as told only once that turn is durably admitted.
A batch whose turn was never admitted goes back to the pending entries and
is tried again after a growing wait; after ``ADMIT_ATTEMPTS`` tries the
conversation gets an error row naming the results instead.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Optional

from openprogram.host._platform import background_passes
from openprogram.runtime.jobs.agent_result import NOT_DELIVERED, agent_name, clip_reply, not_delivered
from openprogram.runtime.jobs.types import Job, JobStatus
from openprogram.state.store.session.reading.parts import attach_of
from openprogram.state.store.session.reading.text_clip import shorten

#: The loop looks on its own only this often; otherwise it waits to be told.
RESYNC_SECONDS = 300.0
#: A delivery that failed is tried again this soon; nothing announces
#: that it may work now.
RETRY_SECONDS = 2.0
_retry = threading.Event()
#: Signalled when a notice or a queued message becomes due.
NOTICES_TOPIC = "agent_notices"
#: How often a turn nobody typed that cannot be admitted is tried, a notice's or
#: a queued message's (``inbox.drain``), and the longest wait between two tries.
ADMIT_ATTEMPTS = 8
_ADMIT_WAIT_MAX_SECONDS = 60.0
_REPLY_CHARS = 20_000
# Jobs already told or read, remembered so a second terminal projection
# of the same job cannot notify twice. Only recent ids matter: the
# projections of one job's end happen within seconds of each other.
_DONE_KEPT = 500
_log = logging.getLogger(__name__)

_lock = threading.Lock()
# Sessions that may hold a pending notice. Seeded from disk on the first
# sweep, then kept by queue()/consume().
_due: set[str] = set()
# Job ids whose notice followup turn was dispatched and has not yet called answered().
_inflight_followups: set[str] = set()
# Batches a thread of this process is still admitting. Any other batch in a
# notices file was left by a failed try or a Worker that ended.
_admitting: set[str] = set()
_seeded = False


#: ``(caller_session_id, caller_msg_id)`` of a message that no conversation here sent.
OUTSIDE_SENDER = ("cli", "headless")


def is_outside_sender(session_id: Optional[str], msg_id: Optional[str] = None) -> bool:
    """Whether ``(session_id, msg_id)`` names an external/synthetic sender rather than a conversation here."""
    sid = str(session_id or "").strip()
    if not sid:
        return True
    if (sid, msg_id) == OUTSIDE_SENDER or sid == OUTSIDE_SENDER[0]:
        return True
    return sid.startswith("bus:")


def deliver_session_of(job: Job) -> str:
    return job.caller_session_id or job.parent_session_id


def _path(session_id: str):
    if is_outside_sender(session_id):
        return None
    from openprogram.runtime.context.session_database import default_db
    sessions = default_db()
    if not sessions._session_dir(session_id).exists():  # noqa: SLF001 — same as inbox
        return None
    return sessions.state_file(session_id, "notices.json")


def _blob(path) -> dict[str, Any]:
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return blob if isinstance(blob, dict) else {}


def _list(blob: dict[str, Any], key: str) -> list:
    value = blob.get(key)
    return value if isinstance(value, list) else []


def _load(path) -> tuple[list[dict[str, Any]], list[str]]:
    blob = _blob(path)
    return _list(blob, "entries"), _list(blob, "done")


def _answered(path) -> list[str]:
    return _list(_blob(path), "answered")


def _in_flight(path) -> list[dict[str, Any]]:
    """The batches taken for a notice turn that is not known to be admitted."""
    return _list(_blob(path), "in_flight")


def _undelivered(path) -> list[dict[str, Any]]:
    """Every entry not told yet: the pending ones and those in flight."""
    blob = _blob(path)
    return [*_list(blob, "entries"),
            *(entry for batch in _list(blob, "in_flight") for entry in batch["entries"])]


def _write(path, entries: list[dict[str, Any]], done: list[str],
           answered: Optional[list[str]] = None,
           in_flight: Optional[list[dict[str, Any]]] = None) -> None:
    if answered is None:
        answered = _answered(path)
    if in_flight is None:
        in_flight = _in_flight(path)
    blob: dict[str, Any] = {"version": 1, "entries": entries, "done": done[-_DONE_KEPT:]}
    if answered:
        blob["answered"] = answered[-_DONE_KEPT:]
    if in_flight:
        blob["in_flight"] = in_flight
    path.write_text(json.dumps(blob), encoding="utf-8")


def answered(session_id: str, job_ids: list[str]) -> None:
    """A notice turn in ``session_id`` about these jobs has ended: a reply
    held for them (``hold``) can go on now."""
    if not job_ids:
        return
    path = _path(session_id)
    with _lock:
        _inflight_followups.difference_update(job_ids)
        if path is not None:
            entries, done = _load(path) if path.exists() else ([], [])
            seen = _answered(path) if path.exists() else []
            _write(path, entries, done, seen + [j for j in job_ids if j not in seen])
    if path is None:
        return
    # A reply held for these jobs (``hold``) may go on now.
    announce_due()


def hold(passing_on: Job, *, waits_on: Job) -> bool:
    """Hold the answer ``passing_on``'s sender gets until ``waits_on`` (a
    message ``passing_on``'s turn sent on) has been answered and the
    conversation that sent it has replied in turn. Stands in for the
    ordinary notice of ``passing_on``."""
    session_id = deliver_session_of(passing_on)
    path = _path(session_id) if session_id else None
    if path is None:
        return False
    entry_id = f"relay:{passing_on.id}"
    wait = [deliver_session_of(waits_on), waits_on.id, waits_on.parent_session_id]
    with _lock:
        entries, done = _load(path) if path.exists() else ([], [])
        if passing_on.id in done or any(
                e.get("job_id") == passing_on.id for b in _in_flight(path) for e in b["entries"]):
            return False
        for e in entries:
            if e.get("id") == entry_id:
                if wait not in e.setdefault("waits_on", []):
                    e["waits_on"].append(wait)
                break
            if e.get("job_id") == passing_on.id:
                # Queued already (it ended first): wait on this send too.
                e.update(kind="relay", id=entry_id, waits_on=[*e.get("waits_on", []), wait])
                break
        else:
            entries.append({"kind": "relay", "id": entry_id, "job_id": passing_on.id,
                            "job_session_id": passing_on.parent_session_id,
                            "waits_on": [wait], "queued_at": time.time()})
        _write(path, entries, done)
        _due.add(session_id)
        announce_due()
    from openprogram.host._platform import changes
    changes.signal("roster", session_id)
    return True


def next_try(attempts: int) -> float:
    """When a turn that failed to start ``attempts`` times is tried again."""
    return time.time() + min(2.0 ** attempts, _ADMIT_WAIT_MAX_SECONDS)


def _entry_ids(entry: dict[str, Any]) -> set[str]:
    return {str(entry[key]) for key in ("id", "job_id") if entry.get(key)}


def followup_key(batch_id: str) -> str:
    """The admission key of the notice turn that carries this batch."""
    return f"job-followup:{batch_id}"


def _take(path, ids: set[str], job_ids: list[str]) -> str:
    """Move these entries into a batch for one notice turn; its id. Caller
    holds _lock."""
    import uuid
    entries, done = _load(path)
    taken = [e for e in entries if (e.get("job_id") or e.get("id")) in ids]
    for entry in taken:
        entry.pop("not_before", None)
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
    batch = {"id": uuid.uuid4().hex, "job_ids": job_ids, "entries": taken}
    _write(path, [e for e in entries if e not in taken], done, in_flight=[*_in_flight(path), batch])
    _admitting.add(batch["id"])
    return batch["id"]


def admitted(session_id: str, batch_id: str) -> None:
    """The notice turn carrying this batch is durably admitted: its entries
    are told."""
    path = _path(session_id)
    if path is None:
        return
    with _lock:
        batches = _in_flight(path)
        told = [e for b in batches if b["id"] == batch_id for e in b["entries"]]
        pending, done = _load(path)
        ids = {i for e in told for i in _entry_ids(e)}
        _write(path, pending, done + sorted(ids - set(done)),
               in_flight=[b for b in batches if b["id"] != batch_id])
        _admitting.discard(batch_id)
    if any(e.get("kind") == "relay" for e in told):
        from openprogram.host._platform import changes
        changes.signal("roster", session_id)


def not_admitted(session_id: str, batch_id: str, job_ids: list[str]) -> None:
    """The notice turn carrying this batch did not start, or its admission was
    not recorded here: the next look at the conversation decides which, and
    puts back the entries of one that did not (``_return_batches``)."""
    with _lock:
        _admitting.discard(batch_id)
        _inflight_followups.difference_update(job_ids)
        _due.add(session_id)
    announce_due()


def _return_batches(session_id: str, path) -> bool:
    """Decide the batches nobody is admitting any more; False when one must
    wait for the conversation to go quiet.

    A turn that was admitted after all (the Worker ended before it recorded
    that) has told its entries and is over or belongs to the restart's
    recovery. The others go back to the pending entries, and the ones out of
    tries are reported in the conversation.
    """
    with _lock:
        left = [b for b in _in_flight(path) if b["id"] not in _admitting]
    if not left:
        return True
    from openprogram.runtime.execution import default_store
    store = default_store()
    settled = True
    for batch in left:
        if store.get_execution(store.admission_execution_id(session_id, followup_key(batch["id"]))) is not None:
            admitted(session_id, batch["id"])
            answered(session_id, batch["job_ids"])
            continue
        with _lock:
            done = set(_load(path)[1])
        # The sender may have read a result meanwhile (``consume``).
        untold = [e for e in batch["entries"] if not _entry_ids(e) & done]
        given_up = [e for e in untold if int(e.get("attempts") or 0) >= ADMIT_ATTEMPTS]
        if given_up:
            jobs = _pending_jobs(session_id, given_up)[0]
            if _busy(session_id, jobs):
                settled = False
                continue
            report_undelivered(session_id, batch["id"], jobs)
        with _lock:
            entries, told = _load(path)
            told = told + sorted({i for e in given_up for i in _entry_ids(e)} - set(told))
            for entry in untold:
                if not _entry_ids(entry) & set(told):
                    entries.append({**entry, "not_before": next_try(int(entry.get("attempts") or 0))})
            _write(path, entries, told, in_flight=[b for b in _in_flight(path) if b["id"] != batch["id"]])
        if given_up:
            answered(session_id, [j.id for j in jobs])
    return settled


def report_undelivered(session_id: str, batch_id: str, jobs: list[Job]) -> None:
    """Say in the conversation that no turn could be started for these jobs."""
    from openprogram.runtime.context.session_database import default_db
    if not jobs:
        return
    # A watched branch has no job behind it; its first line names the branch.
    lines = [_first_line(job) + ("" if _kind(job) == "idle" else f" Its result: read_conversation(\"{job.id}\").")
             for job in jobs]
    default_db().append_after_head(session_id, {
        "id": f"notice_{batch_id[:12]}", "role": "system", "status": "error", "source": "job_followup",
        "content": "\n".join(["[error] The turn that reports background agents could not start.", *lines]),
        "timestamp": time.time(),
    })
    _log.error("no notice turn could be started in %s for jobs %s", session_id, [job.id for job in jobs])


def _settle(path, ids: set[str]) -> None:
    """Drop these entries (job ids or watch ids) and remember them as
    done. Caller holds _lock."""
    entries, done = _load(path)
    _write(path, [e for e in entries if (e.get("job_id") or e.get("id")) not in ids],
           done + sorted(ids - set(done)))


def queue(job: Job) -> bool:
    """Record that ``job``'s sender should hear it ended. Background jobs
    that completed or failed qualify, and one the person stopped on its own
    (``cancel.user``): its sender would otherwise wait for a result that
    never comes (Claude Code tells the model "was stopped by the user"). A
    waited-on job returned its result to the caller, and a job stopped with
    the turn that started it (``cancel.parent``) has nobody left waiting.
    A waited-on job whose waiter died with its process (a Worker crash)
    returned nothing, so it is told like a background one."""
    if not qualifies(job):
        return False
    session_id = deliver_session_of(job)
    path = _path(session_id) if session_id else None
    if path is None:
        return False
    with _lock:
        entries, done = _load(path) if path.exists() else ([], [])
        if job.id in done or any(e.get("job_id") == job.id for e in _undelivered(path)):
            return False
        entries.append({"job_id": job.id, "job_session_id": job.parent_session_id,
                        "queued_at": time.time(),
                        **({"stopped_by_user": True} if stopped_by_user(job) else {})})
        _write(path, entries, done)
        _due.add(session_id)
        announce_due()
    from openprogram.host._platform import changes
    changes.signal("roster", session_id)
    return True


def qualifies(job: Job) -> bool:
    """Whether ``job``'s end is told to its sender by a notice (``queue``)."""
    from openprogram.runtime.jobs.handoff import waiter_gone
    # A command line, an unbound bus/room wakeup (``bus:...``), and a paired computer
    # (``/api/sessions/cross/send``, ``/api/bus/deliver``) have no caller conversation here,
    # and a notice would start an unprompted turn in a phantom conversation nobody opened.
    target_sender = deliver_session_of(job)
    if job.source == "mcp_bridge" or is_outside_sender(target_sender, job.caller_msg_id):
        return False
    if job.wait and not waiter_gone(job):
        return False
    return (job.status in (JobStatus.COMPLETED, JobStatus.ERRORED)
            or stopped_by_user(job) or stopped_by_limit(job))


def stopped_by_user(job: Job) -> bool:
    """Whether the person stopped this job itself, not with its caller."""
    return job.status == JobStatus.CANCELLED and job.reason_code == "cancel.user"


def stopped_by_limit(job: Job) -> bool:
    """Whether a limit stopped this job (spend, runtime): its caller is
    still waiting for a result that is not coming."""
    from openprogram.runtime.jobs.agent_result import LIMIT_STOPS
    return job.status == JobStatus.CANCELLED and job.reason_code in LIMIT_STOPS


def queue_stalled(job: Job, *, minutes: int) -> bool:
    """Tell the sender once that ``job`` has had no activity for ``minutes``.
    The job keeps running; its final notice still comes when it ends."""
    session_id = deliver_session_of(job)
    path = _path(session_id) if session_id else None
    if path is None:
        return False
    entry_id = f"stalled:{job.id}"
    with _lock:
        entries, done = _load(path) if path.exists() else ([], [])
        if entry_id in done or any(e.get("id") == entry_id for e in _undelivered(path)):
            return False
        entries.append({"kind": "stalled", "id": entry_id, "stalled_job_id": job.id,
                        "job_session_id": job.parent_session_id, "minutes": int(minutes),
                        "queued_at": time.time()})
        _write(path, entries, done)
        _due.add(session_id)
        announce_due()
    # The roster shows a helper as stalled from this entry.
    from openprogram.host._platform import changes
    changes.signal("roster", *(sid for sid in (job.parent_session_id, session_id) if sid))
    return True


def stalled_told(job: Job) -> bool:
    """Whether ``job``'s sender was told it stalled (``queue_stalled``)."""
    session_id = deliver_session_of(job)
    path = _path(session_id) if session_id else None
    if path is None or not path.exists():
        return False
    entry_id = f"stalled:{job.id}"
    with _lock:
        return entry_id in _load(path)[1] or any(e.get("id") == entry_id for e in _undelivered(path))


def watch(
    *, sender_session_id: str, target_session_id: str, target_head_id: str,
    label: str, agent_id: str, chain_messages: int, chain_generations: int,
    authority: dict[str, Any], caller_msg_id: str = "",
    parent_job_id: Optional[str] = None,
    chain_ancestors: Optional[list[str]] = None,
) -> bool:
    """Tell the sender once when ``target_session_id:target_head_id`` goes
    idle. False when the sender's session cannot hold the watch."""
    import uuid
    from openprogram.state.authority import normalize_authority
    path = _path(sender_session_id)
    if path is None:
        return False
    if not caller_msg_id:
        try:
            from openprogram.state.store import _current_turn_id
            raw_turn = _current_turn_id.get() or ""
            if "|node:" in raw_turn:
                raw_turn = raw_turn.rsplit("|node:", 1)[-1]
            if raw_turn and raw_turn != "ROOT":
                caller_msg_id = raw_turn
        except Exception:
            caller_msg_id = ""
    if parent_job_id is None:
        try:
            from openprogram.runtime.jobs.runner import _current_job_id
            parent_job_id = _current_job_id.get()
        except Exception:
            parent_job_id = None
    if chain_ancestors is None:
        try:
            from openprogram.runtime.jobs.chain_budgets import current_chain_ancestors
            chain_ancestors = list(current_chain_ancestors()) or None
        except Exception:
            chain_ancestors = None
    with _lock:
        entries, done = _load(path) if path.exists() else ([], [])
        for existing in entries:
            if (existing.get("kind") == "watch"
                    and existing.get("target_session_id") == target_session_id
                    and existing.get("target_head_id") == target_head_id):
                if caller_msg_id and not existing.get("caller_msg_id"):
                    existing["caller_msg_id"] = caller_msg_id
                    _write(path, entries, done)
                return True
        record: dict[str, Any] = {
            "kind": "watch", "id": f"watch_{uuid.uuid4().hex[:12]}",
            "target_session_id": target_session_id, "target_head_id": target_head_id,
            "label": label, "agent_id": agent_id,
            "chain_messages": int(chain_messages), "chain_generations": int(chain_generations),
            "queued_at": time.time(), **normalize_authority(authority),
        }
        if caller_msg_id:
            record["caller_msg_id"] = caller_msg_id
        if parent_job_id:
            record["parent_job_id"] = parent_job_id
        if chain_ancestors:
            record["chain_ancestors"] = list(chain_ancestors)
        entries.append(record)
        _write(path, entries, done)
        _due.add(sender_session_id)
        announce_due()
    return True


def queue_returned(target_session_id: str, message: dict[str, Any], reason_code: str, *, detail: str = "") -> None:
    """Tell the sender of an inbox ``message`` that has no Job (``peer_agents/inbox.py``) why it was
    not delivered. One with a Job is told by the end of it (``queue``)."""
    from openprogram.state.authority import normalize_authority
    sender = str(message.get("sender_session_id") or "")
    path = _path(sender) if sender else None
    if path is None:
        return
    kept = ("message", "label", "agent_id", "chain_messages", "chain_generations", "chain_ancestors")
    with _lock:
        entries, done = _load(path) if path.exists() else ([], [])
        entries.append({
            "kind": "returned", "id": f"returned_{message['id']}", "target_session_id": target_session_id,
            "caller_msg_id": message.get("sender_msg_id"), "reason_code": reason_code, "detail": detail,
            "queued_at": time.time(), **{key: message.get(key) for key in kept}, **normalize_authority(message)})
        _write(path, entries, done)
        _due.add(sender)
        announce_due()


def _job_of(session_id: str, entry: dict[str, Any], **fields: Any) -> Job:
    """An entry of ``session_id`` with no Job behind it, as the ended Job it is told like."""
    from openprogram.state.authority import normalize_authority
    target = str(entry.get("target_session_id") or "")
    return Job(
        id=str(entry["id"]), parent_session_id=target,
        caller_session_id=session_id if target != session_id else None,
        caller_msg_id=str(entry.get("caller_msg_id") or "") or None,
        parent_job_id=str(entry.get("parent_job_id") or "") or None,
        chain_ancestors=list(entry.get("chain_ancestors") or []) or None,
        agent_id=str(entry.get("agent_id") or "main"), label=str(entry.get("label") or "") or None,
        chain_messages=int(entry.get("chain_messages") or 0),
        caller_chain_generations=int(entry.get("chain_generations") or 0),
        **fields, **normalize_authority(entry),
    )


def _returned_job(session_id: str, entry: dict[str, Any]) -> Job:
    """The message as the Job of one that was given back (``JobRunner.give_back``)."""
    job = _job_of(session_id, entry, prompt=str(entry.get("message") or ""), status=JobStatus.ERRORED,
                  reason_code=str(entry["reason_code"]), source="inbox")
    job.error = f"{not_delivered(agent_name(job), str(entry['reason_code']))[0]} {entry.get('detail') or ''}".strip()
    return job


def tip_reply(session_id: str, tip_id: str) -> str:
    """The text of a branch's tip, for an idle notice."""
    from openprogram.runtime.context.session_database import default_db
    for msg in default_db().get_messages_by_id(session_id, [tip_id]):
        content = msg.get("content")
        return content.strip() if isinstance(content, str) else ""
    return ""


def _idle_watch_job(session_id: str, entry: dict[str, Any]) -> Optional[Job]:
    """The watch as a finished Job once its target is idle, else None."""
    from openprogram.runtime import conversation_link
    inbox = conversation_link.inbox()
    target = str(entry.get("target_session_id") or "")
    if not target:
        return None
    raw_head = str(entry.get("target_head_id") or "")
    tip = inbox._branch_tip(target, raw_head) or (_session_head(target) if not raw_head else None)  # noqa: SLF001
    if tip and not raw_head:
        tip = inbox._branch_tip(target, tip) or tip  # noqa: SLF001
    if inbox.target_busy(target, tip, session_id):
        return None
    if raw_head and not tip:
        return None
    head_id = tip or ""
    reply = (tip_reply(target, head_id) if head_id else "") or "(no text)"
    return _job_of(session_id, entry, prompt="", status=JobStatus.COMPLETED, head_id=head_id,
                   result_text=reply, source="idle_watch")


def _relayed_job(session_id: str, entry: dict[str, Any]) -> tuple[bool, Optional[Job]]:
    """``(ready, job)`` for a held answer: ready once the job and every
    message it passed on ended and each reply was answered by a turn of the
    conversation that passed it on; the job then carries that
    conversation's latest reply. ``job`` is None when nothing is told."""
    from openprogram.runtime import conversation_link
    from openprogram.runtime.jobs.store import load_job
    from openprogram.runtime.jobs.types import is_terminal
    from openprogram.state.authority import normalize_authority
    inbox = conversation_link.inbox()
    if entry.get("job_id"):
        job = load_job(str(entry.get("job_session_id") or session_id), str(entry["job_id"]))
        if job is None:
            return True, None
        if not is_terminal(job.status):
            return False, None
    else:
        # A held reply with no Job of its own (a migrated hand-off): it
        # reads the conversation's latest reply once the wait is over.
        target = str(entry.get("target_session_id") or "")
        job = Job(id=str(entry["id"]), parent_session_id=target,
                  caller_session_id=session_id if target != session_id else None,
                  prompt="", agent_id=str(entry.get("agent_id") or "main"),
                  status=JobStatus.COMPLETED, wait=False,
                  head_id=_session_head(target), label=str(entry.get("label") or "") or None,
                  source="relay", message_origin="agent_delivery", **normalize_authority(entry))
    relayed = False
    for item in entry.get("waits_on") or []:
        try:
            passer, wait_id, run_session = (str(v or "") for v in item)
        except (TypeError, ValueError):
            continue
        if run_session:
            waited = load_job(run_session, wait_id)
            if waited is None:
                continue
            if not is_terminal(waited.status):
                return False, None
            if not qualifies(waited):
                continue  # no notice reaches the passer; nothing to wait for
        path = _path(passer)
        if path is None or not path.exists():
            return False, None
        with _lock:
            passer_entries, passer_done = _load(path)
            answered_set = set(_answered(path))
            inflight = set(_inflight_followups)
        if wait_id not in answered_set:
            settled_without_followup = (
                wait_id in passer_done
                and wait_id not in inflight
                and not any((e.get("job_id") or e.get("id")) == wait_id for e in passer_entries)
                and not inbox.target_busy(passer, None, session_id)
            )
            if not settled_without_followup:
                return False, None
        relayed = True
    if not qualifies(job):
        return True, None
    if (relayed or not entry.get("job_id")) and job.status == JobStatus.COMPLETED:
        tip = inbox._branch_tip(job.parent_session_id, job.head_id)  # noqa: SLF001
        if tip and inbox.target_busy(job.parent_session_id, tip, session_id):
            return False, None
        if tip:
            job.head_id = tip
            job.result_text = tip_reply(job.parent_session_id, tip) or job.result_text
    return True, job


def _session_head(session_id: str) -> Optional[str]:
    try:
        from openprogram.runtime.context.session_database import default_db
        return (default_db().get_session(session_id) or {}).get("head_id")
    except Exception:  # noqa: BLE001
        return None


def consume(job: Job) -> None:
    """The sender read ``job``'s result itself; drop its notice and mark it answered."""
    session_id = deliver_session_of(job)
    path = _path(session_id) if session_id else None
    if path is None:
        return
    with _lock:
        entries, done = _load(path) if path.exists() else ([], [])
        seen = _answered(path) if path.exists() else []
        _write(
            path,
            [e for e in entries if (e.get("job_id") or e.get("id")) != job.id],
            done + ([job.id] if job.id not in done else []),
            seen + ([job.id] if job.id not in seen else []),
        )
    announce_due()


def consume_reply(session_id: str, target_session_id: str, head_id: str) -> None:
    """The sender read the reply at ``target_session_id:head_id`` itself
    (an idle watch answers with it); drop notices of finished jobs that
    ended on that node, which would only repeat it, and mark them answered."""
    from openprogram.runtime.jobs.store import load_job
    path = _path(session_id)
    if path is None or not path.exists():
        return
    settled_any = False
    with _lock:
        entries, done = _load(path)
        ids = set()
        for e in _undelivered(path):
            if e.get("kind") == "watch" or str(e.get("job_session_id") or session_id) != target_session_id:
                continue
            job = load_job(target_session_id, str(e.get("job_id") or ""))
            if job is not None and job.head_id == head_id:
                ids.add(job.id)
        if ids:
            seen = _answered(path)
            _write(
                path,
                [e for e in entries if (e.get("job_id") or e.get("id")) not in ids],
                done + sorted(ids - set(done)),
                seen + [jid for jid in sorted(ids) if jid not in seen],
            )
            settled_any = True
    if settled_any:
        announce_due()


def _pending_jobs(session_id: str, entries: list[dict[str, Any]]) -> tuple[list[Job], set[str]]:
    """The jobs these entries stand for, and the entry ids that are
    settled by delivering them. A watch whose target is still busy stays."""
    from openprogram.runtime.jobs.store import load_job
    from openprogram.runtime.jobs.types import is_terminal
    jobs, settled = [], set()
    for e in entries:
        if e.get("kind") == "stalled":
            settled.add(str(e.get("id")))
            job = load_job(str(e.get("job_session_id") or session_id), str(e.get("stalled_job_id") or ""))
            # One that ended meanwhile is told by its own notice.
            if job is not None and not is_terminal(job.status):
                job.notice_stalled_minutes = int(e.get("minutes") or 0)  # type: ignore[attr-defined]
                jobs.append(job)
            continue
        if e.get("kind") == "watch":
            job = _idle_watch_job(session_id, e)
            if job is not None:
                jobs.append(job)
                settled.add(job.id)
            continue
        if e.get("kind") == "returned":
            jobs.append(_returned_job(session_id, e))
            settled.add(jobs[-1].id)
            continue
        if e.get("kind") == "relay":
            ready, job = _relayed_job(session_id, e)
            if ready:
                settled.add(str(e.get("id")))
                if job is not None:
                    settled.add(job.id)
                    jobs.append(job)
            continue
        settled.add(str(e.get("job_id")))
        # The conversation it ran in may be deleted; the copy beside the notices says the same.
        job = (load_job(str(e.get("job_session_id") or session_id), str(e.get("job_id") or ""))
               or load_job(session_id, str(e.get("job_id") or "")))
        if job is not None:
            jobs.append(job)
    return jobs, settled


def return_branch(session_id: str, job: Job) -> Optional[str]:
    """The branch of the turn that started ``job``, where its result goes even when
    the person selected another one meanwhile; ``None`` for the selected branch."""
    from openprogram.runtime import conversation_link
    return conversation_link.branch_holding(session_id, job.caller_msg_id or job.parent_msg_id)


def _busy(session_id: str, jobs: list[Job]) -> bool:
    """True while a turn has the branch the notice goes to, or while an agent
    that dispatched one of these jobs still runs and may read it itself.
    Agents running beside it do not count: a conversation waiting on three
    agents hears from each as it ends."""
    from openprogram.host.runtime_facts import worker_stopping
    from openprogram.runtime.execution import branch_holder, default_store
    from openprogram.runtime.jobs.store import load_job
    from openprogram.runtime.jobs.types import is_terminal

    if worker_stopping() or branch_holder.taken(default_store(), session_id, return_branch(session_id, jobs[0])):
        return True
    for job in jobs:
        if job.parent_job_id:
            parent = (
                load_job(session_id, job.parent_job_id)
                or load_job(job.parent_session_id, job.parent_job_id)
            )
            if parent is not None and not is_terminal(parent.status):
                return True
    return False


def deliver(session_id: str) -> bool:
    """Start the notice turn for ``session_id``; False while it must wait."""
    path = _path(session_id)
    if path is None or not path.exists():
        return True
    returned = _return_batches(session_id, path)
    with _lock:
        waiting, _ = _load(path)
    if not waiting:
        return returned
    now = time.time()
    entries = [e for e in waiting if float(e.get("not_before") or 0) <= now]
    if len(entries) < len(waiting):
        retry_soon()
    if not entries:
        return False
    jobs, ids = _pending_jobs(session_id, entries)
    if jobs and _busy(session_id, jobs):
        return False
    if not jobs:
        with _lock:
            _settle(path, ids)
        if any(e.get("kind") == "relay" and _entry_ids(e) & ids for e in entries):
            from openprogram.host._platform import changes
            changes.signal("roster", session_id)
        return returned and len(ids) == len(waiting)
    job_ids = [j.id for j in jobs]
    with _lock:
        batch_id = _take(path, ids, job_ids)
        _inflight_followups.update(job_ids)
    from openprogram.runtime.jobs import get_runner
    try:
        get_runner()._dispatch_followup(*jobs, batch_id=batch_id)
    except Exception:
        not_admitted(session_id, batch_id, job_ids)
        raise
    return returned


def _stalled(job: Job) -> bool:
    return getattr(job, "notice_stalled_minutes", None) is not None


def _kind(job: Job) -> str:
    if job.source == "idle_watch":
        return "idle"
    if _stalled(job):
        return "stalled"
    if job.reason_code in NOT_DELIVERED:
        return "returned"
    # A spawn's attach pointer puts its report in context; a delivery to
    # an existing branch has no pointer, so its reply travels inline. So does
    # a waited-on spawn's: its card stays out of context, kept for the tool
    # result its dead waiter never returned.
    return "report" if job.attach_pointer_id and not job.wait else "reply"


def _card_leaves_result_to_notice(job: Job) -> bool:
    """Whether ``job``'s attach card is one whose prompt text never carries
    the result (``attach.result_in == "notice"``, render._attach_report).
    A card that cannot be read counts as one: the result then travels in
    the notice rather than nowhere."""
    try:
        from openprogram.runtime.context.session_database import default_db
        node = default_db().read_index(
            deliver_session_of(job), lambda index: index.nodes_by_id.get(job.attach_pointer_id))
    except Exception:  # noqa: BLE001
        return True
    if node is None:
        return True
    attach = attach_of(node)
    return attach is None or attach.get("result_in") == "notice"


def _address(job: Job) -> str:
    return f"{job.parent_session_id}:{job.head_id or '?'}"


def _session_harness_tag(session_id: str) -> str:
    """Short `` [harness]`` badge for cross-session notices, else ``""``."""
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.branch_config import config_for_branch
        row = default_db().get_session(session_id) or {}
        cfg = config_for_branch(row, row.get("active_branch_id"))
        harness = cfg.get("harness") or row.get("harness")
        if not harness:
            provider = str(cfg.get("provider_override") or row.get("provider_override") or "")
            if provider.endswith("-harness"):
                harness = provider.removesuffix("-harness")
        if not harness and isinstance(row.get("imported_from"), dict):
            harness = row["imported_from"].get("agent")
        text = str(harness or "").strip().replace("_", "-")
        return f" [{text}]" if text and text != "openprogram" else ""
    except Exception:  # noqa: BLE001
        return ""


def _first_line(job: Job) -> str:
    label = job.label or job.subject or job.id[:8]
    cross_session = bool(job.caller_session_id and job.caller_session_id != job.parent_session_id)
    if _kind(job) == "idle":
        return f"Branch {_address(job)} (\"{label}\") you asked to watch is idle now."
    if _stalled(job):
        return (f"Agent \"{label}\" has had no activity for "
                f"{job.notice_stalled_minutes} minutes and is marked stalled; it is "  # type: ignore[attr-defined]
                f"still running (job {job.id}).")
    if _kind(job) == "returned":
        said = not_delivered(agent_name(job), job.reason_code or "")[0]
        return said if job.source == "inbox" else f"{said} (job {job.id})"     # one from an entry has no Job to read
    if stopped_by_user(job):
        return f"Background agent \"{label}\" was stopped by the user (job {job.id})."
    if stopped_by_limit(job):
        from openprogram.runtime.jobs.agent_result import LIMIT_STOPS
        why = {"timeout": "it ran past the time limit",
               "spend cap": "its delegation reached the spend limit"}.get(
            LIMIT_STOPS[job.reason_code or ""], "it reached a limit")
        return f"Agent \"{label}\" was stopped because {why} (job {job.id})."
    outcome = "failed" if job.status == JobStatus.ERRORED else "finished"
    if cross_session:
        tag = _session_harness_tag(job.parent_session_id)
        return f"Agent \"{label}\"{tag} {outcome} (session {job.parent_session_id}, job {job.id})."
    return f"Agent \"{label}\" {outcome} (job {job.id})."


def notice_items(jobs: list[Job]) -> list[dict[str, Any]]:
    """What the notice says, per job, for the chat to draw one row each:
    ``kind`` (report / reply / idle / stalled / returned), the agent or branch ``name``
    (empty when it has none), whether it ``failed``, its ``status`` and
    ``reason``, its ``address``, and the ``line`` that starts its part of
    the notice text. A message that was not delivered has its sentence in
    ``message`` and ``message_zh``."""
    from openprogram.runtime.jobs.agent_result import status_of
    items: list[dict[str, Any]] = []
    for job in jobs:
        status, reason = status_of(job, stalled=_stalled(job))
        items.append({
            "kind": _kind(job),
            "name": job.label or "",
            "failed": job.status == JobStatus.ERRORED,
            "status": status,
            "reason": reason or "",
            "address": _address(job),
            "line": _first_line(job),
        })
        if items[-1]["kind"] == "returned":
            items[-1]["message"], items[-1]["message_zh"] = not_delivered(agent_name(job), job.reason_code or "")
    return items


def _recipient_uses_external_harness(session_id: Optional[str]) -> bool:
    """Whether ``session_id`` runs on an external harness (without importing ``runtime.conversation``)."""
    if not session_id:
        return False
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.harness_link import is_harness_provider
        from openprogram.state.store.session.branch_config import config_for_branch

        row = default_db().get_session(session_id)
        if not isinstance(row, dict) or not row:
            return False
        cfg = config_for_branch(row, row.get("active_branch_id"))
        harness = str(cfg.get("harness") or row.get("harness") or "").strip().lower().replace("_", "-")
        if harness and harness not in {"openprogram", "native", "default"}:
            return True
        provider = str(cfg.get("provider_override") or row.get("provider_override") or "").strip()
        if provider:
            return bool(provider.endswith("-harness") or is_harness_provider(provider))
        model = str(cfg.get("model_override") or row.get("model_override") or "").strip()
        if "/" in model:
            model_prov = model.partition("/")[0]
            return bool(model_prov.endswith("-harness") or is_harness_provider(model_prov))
        if isinstance(row.get("imported_from"), dict):
            return False
        source = str(row.get("source") or "").strip().lower().replace("_", "-")
        return source in {
            "codex", "claude-code", "antigravity", "cursor",
            "gemini-cli", "deepseek-harness", "hermes",
        }
    except Exception:  # noqa: BLE001
        return False


def notice_text(jobs: list[Job], *, deliver_session: Optional[str] = None) -> str:
    """The automated notice for one or more finished jobs."""
    from openprogram.runtime.jobs.agent_result import render
    recipient_sid = deliver_session or (deliver_session_of(jobs[0]) if jobs else None)
    external_recipient = _recipient_uses_external_harness(recipient_sid)
    from_arg = f', from_session="{recipient_sid}"' if recipient_sid else ""
    many = len(jobs) > 1
    returned = all(_kind(j) == "returned" for j in jobs)
    if returned:
        head = "Messages you sent were not delivered." if many else "A message you sent was not delivered."
    elif all(j.source == "idle_watch" for j in jobs):
        head = "Agents you are watching are idle." if many else "An agent you are watching is idle."
    elif all(_stalled(j) for j in jobs):
        head = ("Agents you started have stalled." if many
                else "An agent you started has stalled.")
    elif all(stopped_by_user(j) for j in jobs):
        head = ("Background agents you started were stopped." if many
                else "A background agent you started was stopped.")
    else:
        head = ("Background agents you started have finished." if many
                else "A background agent you started has finished.")
    first = head + " This is an automated notice, not a message from the user."
    if external_recipient and recipient_sid:
        first += f" [OpenProgram session_id={recipient_sid}]"
    lines = [first]
    for job in jobs:
        kind, address = _kind(job), _address(job)
        lines.append("")
        lines.append(_first_line(job))
        if kind == "returned":
            if external_recipient:
                lines.append(
                    "It was not read and waits no longer. When the reason no longer holds, "
                    f"send it again with send_message (or openprogram-sessions MCP send_message(to=\"{address}\"{from_arg}))."
                )
            else:
                lines.append("It was not read and waits no longer. When the reason no longer holds, send it again with send_message.")
            if detail := (job.error or "").removeprefix(not_delivered(agent_name(job), job.reason_code or "")[0]).strip():
                lines.append(f"Details: {detail}")
            lines.append("The message:")
            message = str((job.deferred_inbox or {}).get("message") or job.prompt)
            # One from an entry has no Job that could be read for the rest.
            lines.append(message.strip() if job.source == "inbox" else clip_reply(message, job.id))
            continue
        if kind == "idle":
            lines.append("Its latest reply:")
            lines.append(shorten(job.result_text, _REPLY_CHARS + 1, fold_whitespace=False) or "(no text)")
            if external_recipient:
                lines.append(
                    f"To continue with it, use send_message(to=\"{address}\") "
                    f"(or openprogram-sessions MCP send_message(to=\"{address}\"{from_arg}))."
                )
            else:
                lines.append(f"To continue with it, use send_message(to=\"{address}\").")
            continue
        task = (job.prompt or job.description or "").strip()
        if task:
            lines.append(f"Task: {task[:500]}")
        if kind == "stalled":
            if external_recipient:
                stalled_hint = (
                    f"(no reply yet) Wait for it, steer it with send_message(to=\"{address}\", steer=True) "
                    f"(or openprogram-sessions MCP send_message(to=\"{address}\"{from_arg}, steer=True)), "
                    f"or stop it with close_agent(\"{job.id}\") / stop_session."
                )
            else:
                stalled_hint = (
                    "(no reply yet) Wait for it, steer it with send_message, or stop it "
                    f"with close_agent(\"{job.id}\")."
                )
            lines.append(render(job, stalled=True, body=stalled_hint))
            continue
        if stopped_by_user(job) or stopped_by_limit(job):
            # No result is coming; whatever it wrote stays on its branch.
            read_hint = (
                f"(no reply) Its work so far: read_conversation(\"{job.id}\") "
                f"(or openprogram-sessions MCP read_session(session=\"{job.parent_session_id}\"))."
                if external_recipient
                else f"(no reply) Its work so far: read_conversation(\"{job.id}\")."
            )
            lines.append(render(job, body=read_hint))
            continue
        if kind == "report" and not _card_leaves_result_to_notice(job):
            # A card written before results moved into the notice renders
            # the report itself.
            lines.append(render(job, body="(its report is attached above)"))
        elif kind == "report":
            # Its card stays as it was written (the caller's prompt only
            # grows by appending), so the result travels here.
            lines.append(render(job))
            if external_recipient:
                lines.append(
                    f"Its steps: read_conversation(\"{job.id}\") "
                    f"(or openprogram-sessions MCP read_session(session=\"{job.parent_session_id}\"))."
                )
            else:
                lines.append(f"Its steps: read_conversation(\"{job.id}\").")
        else:
            lines.append(f"Reply from branch {address}:")
            lines.append(render(job))
            if external_recipient:
                lines.append(
                    f"To continue with it, use send_message(to=\"{address}\") "
                    f"(or openprogram-sessions MCP send_message(to=\"{address}\"{from_arg}))."
                )
            else:
                lines.append(f"To continue with it, use send_message(to=\"{address}\").")
    lines.append("")
    lines.append(
        "Carry on with the user's request from here: send it again, reach the agent another way, or tell the user "
        "that it was not delivered."
        if returned else
        "Carry on with the user's request from here: tell the user what "
        + ("they" if many else "it")
        + " found in your own words, or decide the next step. If you have "
        "already used this result, reply briefly. If an agent failed, retry "
        "narrower with send_message to the same agent or tell the user; do "
        "not silently redo its work."
    )
    return "\n".join(lines)


def _seed() -> None:
    global _seeded
    from openprogram.state.store import default_store
    sessions = default_store()
    if sessions.root_path.exists():
        found = set()
        for sid in sessions.catalog.with_document("notices.json", open=True):
            path = sessions.state_file(sid, "notices.json")
            with _lock:
                _answer_interrupted(path)
            if _undelivered(path):
                found.add(sid)
        with _lock:
            _due.update(found)
    _seeded = True


def _answer_interrupted(path) -> None:
    """At this process's first sweep no notice turn runs yet, so a notice
    taken for delivery (``done``) whose turn never recorded its end
    (``answered``) was cut off by a restart. Its turn is over: count it
    answered, so a reply held on it (``hold``) is not held for ever. The
    held reply then carries the conversation's latest reply. Caller holds
    ``_lock``."""
    if not path.exists():
        return
    entries, done = _load(path)
    seen = _answered(path)
    missing = [i for i in done if i not in seen]
    if missing:
        _write(path, entries, done, seen + missing)


def sweep() -> None:
    if not _seeded:
        _seed()
    with _lock:
        due = list(_due)
    for session_id in due:
        try:
            done = deliver(session_id)
        except Exception:
            _log.warning("agent notice for %s deferred", session_id, exc_info=True)
            retry_soon()
            continue
        if done:
            with _lock:
                path = _path(session_id)
                if path is None or not path.exists() or not (
                        _load(path)[0] or any(b["id"] not in _admitting for b in _in_flight(path))):
                    _due.discard(session_id)


def _sweep_all() -> bool:
    """Deliver what can be; whether anything is still waiting."""
    global _look_at
    from openprogram.runtime import interface_link
    # A person's messages first: what nobody typed gives way to them.
    _look_at = interface_link.start_waiting_messages()
    sweep()
    # Messages queued for busy agents ride the same loop (agent/inbox.py).
    from openprogram.runtime import conversation_link
    inbox = conversation_link.inbox()
    inbox.sweep()
    with _lock:
        waiting = bool(_due)
    return waiting or inbox.has_due() or _look_at is not None


#: When the messages of a person are looked at again without a signal: a usage limit resets, a start is tried again.
#: Infinity: they wait for a signal. ``None``: none waits.
_look_at: float | None = None


def _seconds_to_next_look() -> float:
    usual = RETRY_SECONDS if _retry.is_set() else RESYNC_SECONDS
    return usual if _look_at is None else min(usual, max(0.0, _look_at - time.time()))


def retry_soon() -> None:
    """A delivery failed: the worker loop tries again in ``RETRY_SECONDS``."""
    _retry.set()


def announce_due() -> None:
    """A notice or a queued message became due: wake the worker loop."""
    from openprogram.host._platform import changes
    changes.signal(NOTICES_TOPIC)


async def run_job_notices(stop: asyncio.Event) -> None:
    """Worker loop: start the messages of a person that waited for their turn,
    and deliver due notices and queued messages, until ``stop`` is set.

    It wakes when a notice or a message is queued (``NOTICES_TOPIC``) and,
    while one waits for a busy conversation, when a conversation may have
    gone quiet (``run_control/idle.py``: a turn ended, a branch was given
    back, an execution or a Job changed). Otherwise it looks on its own only
    every ``RESYNC_SECONDS``."""
    from openprogram.host._platform import changes
    from openprogram.runtime.conversation_link import subscribe_idle

    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    waiting = False
    sweeping = threading.local()

    def poke(_keys: tuple[str, ...] = ()) -> None:
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:  # the loop is closing
            pass

    def maybe_idle() -> None:
        # Only while something waits, and not for the sweep's own writes
        # (a notice turn it starts writes executions).
        if waiting and not getattr(sweeping, "on", False):
            poke()

    def sweep_once() -> bool:
        sweeping.on = True
        try:
            return _sweep_all()
        finally:
            sweeping.on = False

    unsubscribes = [changes.subscribe(NOTICES_TOPIC, poke), subscribe_idle(maybe_idle)]
    try:
        while not stop.is_set():
            wake.clear()
            # Listening while the sweep looks: a turn that ends meanwhile
            # brings another look.
            waiting = True
            _retry.clear()
            waiting = await asyncio.to_thread(sweep_once)
            stopped = asyncio.ensure_future(stop.wait())
            woken = asyncio.ensure_future(wake.wait())
            try:
                await asyncio.wait({stopped, woken},
                                   timeout=_seconds_to_next_look(),
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (stopped, woken):
                    task.cancel()
            background_passes.because("signal" if wake.is_set() else "interval")
    finally:
        for unsubscribe in unsubscribes:
            unsubscribe()
