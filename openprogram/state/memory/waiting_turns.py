"""Which chat turns memory may still have to write, and how many wait.

A turn waits when its words may become memory and the workspace that writes them
has not marked it. Part of that is fixed by the stored message; the rest is
decided by settings that change without a write to the conversation: the
Agent's memory setting, whether imported conversations are written, and which
workspace asks. So the turns of a conversation are kept as groups that differ in
nothing but those inputs (:func:`waiting_groups`, stored by
``session_store/facts.py``), and the settings are applied when a number is asked
for (:func:`waiting_counts`).

The memory writer reads its turns through the same rule (:func:`turn_source`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .chat_references import is_runtime_turn
from .policy import MemoryPolicyError, node_policy, source_matches_execution

# Persisted in session-node metadata. The value is historical — it dates
# from when the subsystem carried a code name — and it stays as written:
# changing it would orphan every node already marked.
WRITTEN_NODE_MARKER = "memory_written_scriptorium"
WRITTEN_SOURCE_VERSION = "memory_written_source_version"
# Tracks individual workspaces completed during a partial dual-layer write
# (project + personal) so a retry finishes only the remaining partition.
WRITTEN_WORKSPACES_MARKER = "memory_written_workspaces"

#: ``source`` of a turn imported from another tool's conversation history.
IMPORTED_SOURCE = "import"


@dataclass(frozen=True)
class TurnSource:
    """A message whose words may become memory, whatever the settings say."""

    message_id: str
    text: str
    authority: dict[str, Any] = field(default_factory=dict)


def text_of(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part)
    return ""


def turn_source(message: dict[str, Any]) -> TurnSource | None:
    """The part of ``chat_references.citable`` that no setting changes.

    Only what a person said and what the assistant replied, from speakers
    whose words may become memory. Tool calls and their results are the
    machinery of a turn, not its content, and so are the runtime's own
    scheduling turns. What a speaker's tier may do is a fixed table.
    """
    from openprogram.state.authority import has_capability, is_legacy_message, normalize_authority

    if message.get("role") not in ("user", "assistant") or is_runtime_turn(message):
        return None
    text = text_of(message)
    if not text.strip():
        return None
    message_id = str(message.get("id") or "").strip()
    if not message_id:
        raise ValueError("memory source message requires a stable id")
    authority = normalize_authority(message)
    if not authority and not is_legacy_message(message):
        # A node this build wrote always carries authority. Missing it
        # means the turn reached here by a path that never attributed
        # it, so it is refused rather than written and believed.
        raise ValueError("memory source message requires authority: " + message_id)
    if authority and not has_capability(authority, "memory.source.append"):
        return None
    return TurnSource(message_id, text, authority)


def scheduled_branch(rows: list[dict[str, Any]]) -> bool:
    """Whether a branch ends in a run the scheduler started.

    Routine runs are not memory sources, whether they finished or were
    cut off. A branch the owner went on to reply on ends in their own row
    and stays eligible.
    """
    last_user = next(
        (row for row in reversed(rows) if row.get("role") == "user"), None
    )
    return last_user is not None and last_user.get("source") == "scheduler"


def _policy_key(message: dict[str, Any]) -> dict[str, Any]:
    """The fields ``policy.source_matches_execution`` reads, and no others."""
    stamped = node_policy(message)
    if stamped is not None:
        return {"memory_policy": stamped}
    if message.get("always_on_report"):
        return {"always_on_report": True}
    return {"agent_id": message.get("agent_id") or None}


def source_version(row: dict[str, Any]) -> str:
    # Only source fields. Later tool metadata, cost and usage updates must
    # not re-enqueue the turn. Only the digest, never text, is persisted.
    data = [row.get(key) for key in (
        "session_id", "id", "role", "content", "timestamp", "source", "display",
        "automation", "origin", "message_origin", "always_on_report",
        "speaker_kind", "speaker_id", "speaker_display",
        "authority_tier", "interaction", "principal_id", "agent_id",
    )]
    data.append(node_policy(row))
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def current_marker(row: dict[str, Any]) -> str | None:
    """The workspace that wrote this version. Older receipts name only a workspace."""
    marker = row.get(WRITTEN_NODE_MARKER)
    if not isinstance(marker, str):
        return None
    if WRITTEN_SOURCE_VERSION in row and row[WRITTEN_SOURCE_VERSION] != source_version(row):
        return None
    return marker


def current_workspace_marks(row: dict[str, Any]) -> frozenset[str]:
    """Workspace IDs recorded as partially completed for this version of ``row``."""
    raw = row.get(WRITTEN_WORKSPACES_MARKER)
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    if WRITTEN_SOURCE_VERSION in row and row[WRITTEN_SOURCE_VERSION] != source_version(row):
        return frozenset()
    return frozenset(str(item) for item in raw if isinstance(item, str) and item)


def waiting_groups(branches: Iterable[list[dict[str, Any]]]) -> list[list]:
    """The turns of these branches as ``[workspace marker, imported, policy, count]``.

    ``policy`` is the part of the messages that is checked against the live Agent
    setting, ``marker`` the workspace that has written them. A turn on several
    branches counts once. A turn that names no speaker makes a group whose count is
    None: the writer refuses the conversation because of it.
    """
    groups: dict[str, list] = {}
    counted: set[str] = set()
    for rows in branches:
        if scheduled_branch(rows):
            continue
        for message in rows:
            if message.get("id") in counted:
                continue
            counted.add(message.get("id"))
            imported = message.get("source") == IMPORTED_SOURCE
            try:
                if turn_source(message) is None:
                    continue
                group = [current_marker(message), imported, _policy_key(message), 0]
            except ValueError:
                group = [None, imported, {}, None]
            key = json.dumps([*group[:3], group[3] is None], sort_keys=True, default=str)
            group = groups.setdefault(key, group)
            if group[3] is not None:
                group[3] += 1
    return list(groups.values())


def waiting_counts(
    conversations: Mapping[str, list[list] | None], workspace_id: str | None,
) -> dict[str, int | None]:
    """How many turns of each conversation the workspace has not written, by its groups.

    None where that is not known: no groups were given, a turn names no speaker,
    or its Agent's setting cannot be read. The settings are read now, and once for
    each distinct policy in all of the conversations. As in ``policy.check``, the
    execution policy in force decides which stamped turns are asked about: outside
    any execution those are none, so a zero here does not say that no execution has
    a turn to write.
    """
    from .management.config import load_memory_config

    imported_too = load_memory_config().writer_imported_sessions
    answers: dict[str, bool | None] = {}

    def written_here(policy: dict[str, Any]) -> bool | None:
        key = json.dumps(policy, sort_keys=True, default=str)
        if key not in answers:
            try:
                answers[key] = source_matches_execution(policy)
            except MemoryPolicyError:
                answers[key] = None
        return answers[key]

    def count(groups: list[list]) -> int | None:
        total = 0
        for marker, imported, policy, turns in groups:
            if imported and not imported_too:
                continue
            if turns is None:
                return None
            if workspace_id and marker == workspace_id:
                continue
            matches = written_here(policy)
            if matches is None:
                return None
            total += turns if matches else 0
        return total

    return {session_id: None if groups is None else count(groups)
            for session_id, groups in conversations.items()}


__all__ = [
    "IMPORTED_SOURCE", "WRITTEN_NODE_MARKER", "WRITTEN_SOURCE_VERSION",
    "WRITTEN_WORKSPACES_MARKER", "TurnSource",
    "current_marker", "current_workspace_marks", "source_version",
    "scheduled_branch", "text_of", "turn_source", "waiting_counts", "waiting_groups",
]
