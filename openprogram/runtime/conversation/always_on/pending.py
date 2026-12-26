"""Reports still waiting for the user, across every always-on conversation
and every conversation a scheduled task reports into.

The inbox (the Inbox tab of the Tasks page, the count on the sidebar's Tasks
row and the top of the Activity panel) lists them in two groups:

- **approval** reports wait for a decision: one stays until a person writes
  after it in that conversation or in a channel conversation the report was
  copied to. A turn nobody typed (a Goal's continuation, a job notice, a
  handoff, a reminder) answers nothing, and a report stays listed after its
  Agent's always-on is turned off.
- **finding** and **done** reports are news: one stays until the user looks
  at the conversation after it arrived (``seen_at``, set by
  ``mark_seen`` when a client opens the conversation, or at once when the
  conversation was on screen as the report came in).

A scheduled task's result (a report with ``task_id``) is news like a
finding: it is also a message in the chat, and it stays in the inbox until
the user opens that conversation. Its item carries the task's id and title,
so the inbox shows it came from a scheduled task, not from an Agent.

Reports older than ``MAX_AGE_DAYS`` drop out either way, so a question
answered somewhere else does not wait forever.

The windows read the inbox again when :data:`store.INBOX_TOPIC` is
signalled: a report is written or marked seen (``store``), or a person wrote
in a conversation (:func:`person_wrote`), which can answer a decision.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping
from typing import Any

from openprogram.runtime.conversation.always_on import delivery, store
from openprogram.state.store.session.session_store.facts import last_person_at
from openprogram.state.store.session.session_store.facts import written_by_a_person as _written_by_a_person

_log = logging.getLogger(__name__)

MAX_AGE_DAYS = 7
REPORTS_PER_CONVERSATION = 20
SESSIONS_PER_AGENT = 500

#: When a person last wrote in a conversation, as this process was told. Used
#: only while the conversation's facts are not known.
_wrote_at: dict[str, float] = {}

#: Only a conversation with a decision (or a copy) can answer one. Remember
#: those seen in this process, including reports kept before a restart. Never
#: forget one on a partial read: the next message might still answer it.
_decision_sessions: set[str] = set()


def _db():
    from openprogram.runtime.context.session_database import default_db
    return default_db()


def person_wrote(session_id: str, message: dict[str, Any]) -> None:
    """A message was added to ``session_id``: if a person wrote it, a
    decision waiting there (or in a conversation it was copied from) may be
    answered."""
    if _written_by_a_person(message):
        # The windows ask again at once, before the facts of a conversation
        # that has just changed are there.
        _wrote_at[session_id] = last_person_at([message])
        if session_id in _decision_sessions:
            from openprogram.host._platform import changes
            changes.signal(store.INBOX_TOPIC, session_id)


def _last_written(session_ids: Iterable[str]) -> dict[str, float]:
    """When a person last wrote on each conversation's selected branch; 0 if
    never, or if that is not known in time: a decision then stays listed."""
    return {
        session_id: _wrote_at.get(session_id, 0.0) if known is None else known["last_person_at"] or 0.0
        for session_id, known in _db().facts_for(session_ids).items()
    }


def _answered_in(session_id: str, row: dict[str, Any]) -> tuple[str, ...]:
    """The conversations a decision can be answered in: its own and those it was copied to."""
    return session_id, *delivery.mirror_sessions(row)


def note_decisions(session_id: str, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        if row.get("kind") == "approval":
            _decision_sessions.update(_answered_in(session_id, row))


def _waiting(session_id: str, rows: list[dict[str, Any]], written: Mapping[str, float]) -> list[dict[str, Any]]:
    waiting = []
    for row in rows:
        if row.get("kind") == "approval":
            if max(written[sid] for sid in _answered_in(session_id, row)) < (row.get("at") or 0):
                waiting.append(row)
        elif not row.get("seen_at"):
            waiting.append(row)
    return waiting


def items(now: float | None = None) -> list[dict[str, Any]]:
    """Every report still waiting for the user, newest first."""
    from openprogram.runtime.agent_registry import manager
    from openprogram.runtime import scheduler_link
    from openprogram.runtime.conversation.always_on.runtime import owner_conversation

    now = time.time() if now is None else now
    oldest = now - MAX_AGE_DAYS * 86400
    found: list[dict[str, Any]] = []
    done: set[str] = set()
    reported: list[tuple[dict[str, Any], str, str, list[dict[str, Any]]]] = []
    try:
        tasks = {str(task.get("id")): task for task in scheduler_link.scheduled_tasks()}
    except Exception:
        _log.warning("scheduled tasks not read for the inbox", exc_info=True)
        tasks = {}

    def collect(session: dict[str, Any], agent_id: str, agent_name: str) -> None:
        sid = str(session["id"])
        done.add(sid)
        rows = [row for row in store.load_reports(sid, REPORTS_PER_CONVERSATION) if (row.get("at") or 0) >= oldest]
        if rows:
            reported.append((session, agent_id, agent_name, rows))

    def show(session: dict[str, Any], agent_id: str, agent_name: str, rows: list[dict[str, Any]]) -> None:
        sid = str(session["id"])
        for row in rows:
            task_id = row.get("task_id")
            task = tasks.get(str(task_id)) if task_id else None
            found.append({
                "session_id": sid,
                "session_title": session.get("title") or "",
                "agent_id": agent_id,
                "agent_name": agent_name,
                "report_id": row.get("id"),
                "kind": row.get("kind") or "finding",
                "title": row.get("title") or "",
                "body": row.get("body") or "",
                "at": row.get("at") or 0,
                "task_id": str(task_id) if task_id else None,
                "task_title": ((task or {}).get("title") or row.get("title") or "") if task_id else None,
            })

    for spec in manager.list_all():
        # Turned off is not answered: an Agent that ever ran always-on keeps
        # its state document, and one that never did has nothing to scan.
        if not (spec.always_on or {}).get("enabled") and not store.load_agent_state(spec.id):
            continue
        try:
            sessions = _db().list_sessions(agent_id=spec.id, limit=SESSIONS_PER_AGENT, with_record=True)
        except Exception:
            continue
        for session in sessions:
            if owner_conversation(session):
                collect(session, spec.id, spec.name or spec.id)
    # A scheduled task reports into the conversation it was set in, of any Agent.
    for sid in sorted({str(task.get("session_id")) for task in tasks.values() if task.get("session_id")} - done):
        try:
            session = _db().get_session(sid)
        except Exception:
            continue
        if not owner_conversation(session):
            continue
        agent_id = str(session.get("agent_id") or "main")
        spec = manager.get(agent_id)
        collect(session, agent_id, (spec.name or spec.id) if spec is not None else agent_id)
    # Asked for together, so all of them share one wait.
    possible_answers = {
        sid for session, _, _, rows in reported for row in rows if row.get("kind") == "approval"
        for sid in _answered_in(str(session["id"]), row)}
    _decision_sessions.update(possible_answers)
    written = _last_written(possible_answers)
    for session, agent_id, agent_name, rows in reported:
        show(session, agent_id, agent_name, _waiting(str(session["id"]), rows, written))
    found.sort(key=lambda item: item["at"], reverse=True)
    return found


def mark_seen(session_id: str, now: float | None = None, *, up_to: float | None = None) -> bool:
    """The user looked at the conversation: its news reports are read, those
    after ``up_to`` excepted. True when a report changed."""
    rows = store.load_reports(session_id, REPORTS_PER_CONVERSATION)
    unseen = [row for row in rows if not row.get("seen_at") and row.get("kind") != "approval"
              and (up_to is None or (row.get("at") or 0) <= up_to)]
    if not unseen:
        return False
    at = time.time() if now is None else now
    for row in unseen:
        store.update_report(session_id, row["id"], seen_at=at)
    return True
