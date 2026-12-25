"""What Rewind and Review say about the snapshots behind a list of changed files.

Why a turn had none, and which other conversations worked in the folder while
its files changed. A record of a change names those conversations
(``beside``), because nothing tells whose change it was.
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from openprogram.state.store.project import project_for_session
from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints
from openprogram.state.store.snapshot.checkpoint.workspace_scan import MAX_FILE_BYTES as SCANNED_BYTES
from openprogram.state.store.snapshot import project_snapshots
from openprogram.state.store.snapshot.project_snapshots.listing import MAX_BYTES, MAX_FILES


def snapshot_facts(
    store, session_dir: Path, records: Iterable[dict], *, user_ids: list[str] | None = None,
    turn_ids: list[str] | None = None,
) -> dict:
    """``no_snapshots``: the reasons (``NoSnapshot.reason``) of the listed prompts or turns.

    ``snapshot_limits``: the largest project that gets snapshots, and the
    largest file the scan keeps without them. ``snapshot_left_out``: the large
    folders of the project that no snapshot covers because its Git ignores them. ``beside``: ``session_id`` and
    ``title`` of each conversation named in ``records``; both are ``None`` for
    a private one, for one of another project, whose readers may be others, and for one that is deleted.
    """
    sessions = {str(name) for record in records for name in record.get("beside") or ()}
    return {
        "no_snapshots": PromptCheckpoints(session_dir).no_snapshots(user_ids, turn_ids),
        "snapshot_limits": {"files": MAX_FILES, "bytes": MAX_BYTES, "scanned_bytes": SCANNED_BYTES},
        "snapshot_left_out": _left_out(session_dir.name),
        "beside": _named(store, session_dir.name, sorted(sessions)),
    }


def _left_out(session_id: str) -> list[str]:
    from openprogram.state.store.project import project_for_session

    project = project_for_session(session_id)
    if project is None or not getattr(project, "path", "") or project_snapshots.mode() == project_snapshots.SCAN:
        return []
    try:
        return sorted(project_snapshots.open_store(os.path.expanduser(str(project.path))).left_out())
    except (project_snapshots.NoSnapshot, OSError):
        return []


def _named(store, own: str, others: list[str]) -> list[dict]:
    if not others:
        return []
    project = lambda session_id: getattr(project_for_session(session_id), "id", None)
    here = project(own)
    named = []
    for session_id in others:
        session = store.get_session(session_id) or {}
        shown = bool(session) and not session.get("private") and project(session_id) == here
        named.append({"session_id": session_id if shown else None,
                      "title": str(session.get("title") or "") if shown else None})
    return named


__all__ = ["snapshot_facts"]
