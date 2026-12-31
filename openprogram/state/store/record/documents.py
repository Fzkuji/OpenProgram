"""The small documents of a conversation a start looks into, and what in them says that something is left to do.

A conversation keeps what its sub-agents and its messages between agents left
behind in documents (the space ``document``) that ``runtime/jobs`` and
``runtime/conversation/peer_agents`` own, and older reports of an always-on
conversation in one ``runtime/conversation/always_on`` reads. The catalog names the conversations
that have one, so that nobody opens every record to look for it. Here stands
only what the catalog has to know of their content.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

DOCUMENT = "document"
JOBS, NOTICES, INBOX = "jobs.json", "notices.json", "inbox.json"
#: The messages of a person that wait for their turn (``state/store/session/waiting_messages.py``).
WAITING_MESSAGES = "waiting.json"
REPORTS = "always_on_reports.jsonl"
#: The states of a Job that is over; ``TERMINAL_STATUSES`` of the Jobs.
ENDED_JOBS = frozenset({"completed", "cancelled", "errored"})


def _open_job(content: Mapping[str, Any]) -> bool:
    return any(job.get("status") not in ENDED_JOBS or job.get("notice_pending") for job in content["jobs"].values())


def _open_notice(content: Mapping[str, Any]) -> bool:
    return bool(content.get("entries") or content.get("in_flight")
                or set(content.get("done") or ()) - set(content.get("answered") or ()))


#: Which documents the catalog knows of, and which content is not over. ``RULE`` of the catalog is raised with a
#: change: the rows that are there say nothing of a document that is added.
NAMED: dict[str, Callable[[Mapping[str, Any]], bool]] = {
    JOBS: _open_job, NOTICES: _open_notice, INBOX: lambda content: bool(content.get("entries")),
    WAITING_MESSAGES: lambda content: any(entry["state"] != "held" for entry in content["entries"]),
    REPORTS: lambda _content: True}


def is_open(name: str, text: str) -> bool:
    try:
        return NAMED[name](json.loads(text))
    except (ValueError, TypeError, KeyError, AttributeError):
        return True     # whoever owns it decides about what cannot be read


__all__ = ["DOCUMENT", "ENDED_JOBS", "INBOX", "JOBS", "NAMED", "NOTICES", "REPORTS", "WAITING_MESSAGES", "is_open"]
