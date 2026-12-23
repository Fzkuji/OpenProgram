"""Record a project relocation or a move as a DAG node (dag/overview.md §7).

A session's main working directory freezes on its first turn, so the two
things that may still change it are a **repair** (the bound project's
folder was moved or renamed on disk and the user points OpenProgram at
the new location) and a **move** (the user puts the conversation into
another project). Each is a change to where every later turn runs, so it
goes into the graph rather than mutating the registry silently.

Shape (§3), the same as ``context/system_prompt``: ``role=code``,
``caller="ROOT"``, ``predecessor=None``. The write invariant constrains
only conversational nodes (role user/llm), and because ``caller`` is set
the store does not advance head — recording a relocation never moves the
branch tip.

The name is ``project/relocate``, deliberately NOT under ``context/``:
context nodes are pipeline machinery hidden from the transcript, while a
relocation is a user action whose record is worth seeing.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Optional

NODE_NAME = "project/relocate"
MOVE_NODE_NAME = "project/move"


def record_relocate(store: Any, session_id: str, *, project_id: str,
                    old_path: str, new_path: str) -> Optional[str]:
    """Append a ``project/relocate`` node describing ``old → new``.

    Returns the new node id, or ``None`` on any failure — a bookkeeping
    write must never break the repair the user just performed.
    """
    if not session_id or not new_path:
        return None
    try:
        from openprogram.state.store.session.nodes import Call, ROLE_CODE
        from openprogram.state.store import SessionNodeWriter

        node = Call(
            id="reloc_" + uuid.uuid4().hex[:10],
            created_at=time.time(),
            role=ROLE_CODE,
            name=NODE_NAME,
            output=f"{old_path or '(unset)'} → {new_path}",
            caller="ROOT",
            predecessor=None,
            metadata={"display": "runtime",
                      "project_id": project_id,
                      "old_path": old_path,
                      "new_path": new_path},
        )
        SessionNodeWriter(store, session_id).append(node)
        return node.id
    except Exception:
        return None


def record_move(store: Any, session_id: str, *, old_project_id: str,
                new_project_id: str, old_name: str, new_name: str) -> Optional[str]:
    """Append a ``project/move`` node describing ``old → new`` project.

    Same shape and the same contract as :func:`record_relocate`: ``None``
    on any failure, never an error for the move the user just made.
    """
    if not session_id or not new_project_id:
        return None
    try:
        from openprogram.state.store.session.nodes import Call, ROLE_CODE
        from openprogram.state.store import SessionNodeWriter

        node = Call(
            id="move_" + uuid.uuid4().hex[:10],
            created_at=time.time(),
            role=ROLE_CODE,
            name=MOVE_NODE_NAME,
            output=f"{old_name or old_project_id or '(none)'} → {new_name or new_project_id}",
            caller="ROOT",
            predecessor=None,
            metadata={"display": "runtime",
                      "old_project_id": old_project_id,
                      "new_project_id": new_project_id},
        )
        SessionNodeWriter(store, session_id).append(node)
        return node.id
    except Exception:
        return None


def left_projects(session_id: str) -> list[str]:
    """The projects a conversation was moved out of, oldest first, from its ``project/move`` nodes."""
    from openprogram.state.store.record.database import StoreError
    from openprogram.state.store.record.reading import json_cell
    from openprogram.state.store.record.record import folder_name, visit

    from .project_store import _conversations
    try:
        found = visit(_conversations() / folder_name(session_id), lambda db: db.execute(
            "SELECT attrs FROM node WHERE name=? ORDER BY n", (MOVE_NODE_NAME,)).fetchall())
    except (OSError, StoreError, ValueError):
        return []
    left = ((json_cell(cell) or {}).get("old_project_id") for cell, in found)
    return [project_id for project_id in left if isinstance(project_id, str) and project_id]


__all__ = ["NODE_NAME", "MOVE_NODE_NAME", "left_projects", "record_relocate", "record_move"]
