"""Which messages a rewind shows and withdraws, and switching between branches.

A rewind retracts the tail of the branch it runs on, in place: the branch
keeps its record, id, name and settings, and its tip moves back. Nothing is
deleted. The withdrawn nodes carry the stamp of the rewind in ``node.hidden``
(``Conversation.hidden``), and every reader of the conversation skips them:
messages, branch lists, version counts, search, the request's context and
which compaction summary is in effect. Undo of the rewind shows them again.

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from openprogram.state.store.record import reading

if TYPE_CHECKING:
    from .conversation import Conversation

#: A line is read back in steps of this many messages until it meets the other one.
_STEP = 256


def _line(db: sqlite3.Connection, n: int | None, depth: int) -> list[int]:
    """The numbers of the messages that lead to node ``n``, newest first, down to ``depth``."""
    return [] if n is None else [m for m, in db.execute(
        "WITH RECURSIVE up(n, before, depth) AS (SELECT n, predecessor, depth FROM node WHERE n=?1 UNION ALL "
        "SELECT node.n, node.predecessor, node.depth FROM up JOIN node ON node.n=up.before WHERE up.depth>?2) "
        "SELECT n FROM up", (n, depth))]


def _apart(db: sqlite3.Connection, a: int | None, b: int | None) -> tuple[list[int], list[int]]:
    """The messages that lead to ``a`` and not to ``b``, and those that lead to ``b`` and not to ``a``, newest first.

    Reads back only until the two lines meet.
    """
    depths = [db.execute("SELECT depth FROM node WHERE n=?", (n,)).fetchone()[0] for n in (a, b) if n is not None]
    depth = min(depths, default=1) if None not in (a, b) else 1
    while True:
        lines = _line(db, a, depth), _line(db, b, depth)
        shared = set(lines[0]).intersection(lines[1])
        if shared or depth <= 1:
            return tuple([n for n in line if n not in shared] for line in lines)  # type: ignore[return-value]
        depth = max(1, depth - _STEP)


def _called(db: sqlite3.Connection, numbers: list[int]) -> list[int]:
    """What these nodes called, and what that called."""
    found: set[int] = set()
    level = numbers
    while level:
        level = [n for piece in reading.in_pieces(level, 500) for n, in db.execute(
            f"SELECT n FROM node INDEXED BY node_calls WHERE caller IN ({','.join('?' * len(piece))})", piece) if n not in found]
        found.update(level)
    return list(found)


def _goes_on(db: sqlite3.Connection, numbers: set[int]) -> bool:
    """Whether another message that is shown follows one of these."""
    return any(after not in numbers for piece in reading.in_pieces(sorted(numbers), 500) for after, in db.execute(
        "SELECT n FROM node INDEXED BY node_next WHERE hidden IS NULL AND kind IS NULL "
        f"AND predecessor IN ({','.join('?' * len(piece))})", piece))


def _summaries_over(db: sqlite3.Connection, numbers: set[int], shown: bool) -> list[int]:
    """The summaries, withdrawn or not, that stand for one of these messages."""
    return [n for n in reading.summaries_of(db, numbers)
            if (db.execute("SELECT hidden FROM node WHERE n=?", (n,)).fetchone()[0] is None) == shown]


def move_line(index: "Conversation", source: str | None, target: str | None, merged: set[str]) -> None:
    """Withdraw what only led to ``source`` and show what leads to ``target``, inside the write that moves the head.

    A message another branch goes on from stays: the line that is taken back
    ends where that branch leaves it. What the messages called goes with
    them, and so does a summary of one of them: no chain can read it any
    more. It comes back when every message it stands for is shown again.
    """
    numbers = index.ask(lambda db: [None if id is None else (db.execute(
        "SELECT n FROM node WHERE id=?", (id,)).fetchone() or (None,))[0] for id in (source, target)])
    leaving, arriving = index.ask(lambda db: _apart(db, *numbers))
    gone = {*leaving, *index.ask(lambda db: _called(db, leaving))}
    if gone and (_recorded_elsewhere(index, leaving) or index.ask(lambda db: _goes_on(db, gone))):
        kept = _kept_by_others(index, source, merged)
        gone = {n for n in leaving if n not in kept}
        gone.update(n for n in index.ask(lambda db: _called(db, sorted(gone))) if n not in kept)
    if gone:
        gone.update(index.ask(lambda db: _summaries_over(db, gone, True)))
        index.show_line(sorted(gone), False)
    back = {*arriving, *index.ask(lambda db: _called(db, arriving))}
    if back:
        index.show_line(sorted(back), True)
        index.show_line([n for n in index.ask(lambda db: _summaries_over(db, back, False))
                         if not index.hidden.intersection(index.covered_by(n))], True)


def _recorded_elsewhere(index: "Conversation", leaving: list[int]) -> bool:
    """Whether another recorded branch ends at one of these messages."""
    active = index.meta.get("active_branch_id")
    tips = {ref.get("head_id") for key, ref in (index.meta.get("branch_refs") or {}).items()
            if key != active and ref.get("status") != "aborted"}
    return any(node.id in tips for node in index.nodes_at(leaving)) if tips else False


def _kept_by_others(index: "Conversation", source: str | None, merged: set[str]) -> set[int]:
    """The messages that lead to another branch than the one that ends at ``source``."""
    from .session_store.branches import branch_rows

    active = index.meta.get("active_branch_id")
    kept: set[int] = set()
    for row in branch_rows(index, merged):
        tip = index.nodes_by_id.get(row["head_msg_id"])
        if tip is None or (tip.id == source and row.get("branch_id") in (None, active)):
            continue
        kept.update(index.ask(lambda db, n=tip.seq: _line(db, n, 0)))
    return kept


def checkout_meta(store, session_id: str, target: str | None, branch_id: str | None = None) -> dict:
    """Metadata for an explicit branch switch, committed with its HEAD CAS.

    Returns ``{}`` when the switch changes nothing. Otherwise the update
    names the switch (``BRANCH_CHECKOUT``) instead of carrying copies of
    the branch maps: ``compare_and_set_head`` applies it with
    ``apply_checkout`` to the session record as it is on disk inside the
    session lock, so a name, an archive or another branch's record written
    meanwhile is kept. Raises ``ValueError`` for a withdrawn target or a
    branch that moved.
    """
    session = store.get_session(session_id) or {}
    if target in store.withdrawn(session_id):
        raise ValueError("This version was withdrawn by Rewind; use Undo rewind to recover it.")
    _check_checkout(session, target, branch_id)
    if session.get("head_id") == target and (not branch_id or branch_id == session.get("active_branch_id")):
        return {}
    return {BRANCH_CHECKOUT: {"target": target, "branch_id": branch_id},
            "workspace_alignment": {"status": "aligned", "decision": "shared_workspace"},
            "pending_rewind_note": {"kind": "branch_kept_files"}}


def _check_checkout(meta: dict, target: str | None, branch_id: str | None) -> None:
    refs = meta.get("branch_refs") or {}
    if branch_id and branch_id != meta.get("active_branch_id") and (
            branch_id not in refs or refs[branch_id].get("head_id") != target):
        raise ValueError("The branch changed; refresh the branch list and try again.")


def apply_checkout(meta: dict, session_id: str, target: str | None, branch_id: str | None,
                   nodes: dict) -> None:
    """Switch ``meta`` (the record read inside the session lock) to ``target``.

    The branch being left keeps its record at its tip with the settings it
    has now; the branch switched to is the record at the target, or the one
    on the target's own line that fell behind its tip (it moves down, and
    its name record with it). Each branch's name stays in its record at
    its tip in ``meta["branches"]``; a parked copy is put back only for a
    tip shared with another branch or one with no record
    (``branch_config.branch_record``).
    """
    from .branch_config import (branch_identity, move_branch_record, own_line,
                                park_record, record_on_line, snapshot, unpark_record)

    _check_checkout(meta, target, branch_id)
    source = meta.get("head_id")
    refs = {key: dict(value) for key, value in (meta.get("branch_refs") or {}).items()}
    source_id = meta.get("active_branch_id") or branch_identity(session_id, source)
    refs[source_id] = {**refs.get(source_id, {}), "branch_id": source_id, "head_id": source,
                       "config": snapshot(meta)}
    if branch_id and (branch_id not in refs or refs[branch_id].get("head_id") != target):
        raise ValueError("The branch changed; refresh the branch list and try again.")
    target_id = branch_id or record_on_line(
        {key: value for key, value in refs.items() if key != source_id}, target, own_line(nodes, target, source))
    target_id = target_id or branch_identity(session_id, target)
    # The branch left parks its record (fresh, read inside the lock) in
    # case the branch switched to shares its tip.
    park_record(meta, refs, source_id)
    behind = refs.get(target_id, {}).get("head_id")
    refs[target_id] = {**refs.get(target_id, {}), "branch_id": target_id, "head_id": target,
                       "status": "active"}
    config = snapshot(refs[target_id].get("config", snapshot(meta)))
    refs[target_id]["config"] = config
    unpark_record(meta, refs, target_id)
    meta.update(config)
    meta.update(branch_refs=refs, active_branch_id=target_id)
    # A record that fell behind its tip takes its name down with it.
    move_branch_record(meta, behind, target)


#: The key of ``compare_and_set_head``'s ``meta_update`` that switches branches. It describes the change; the CAS applies
#: it to the records as they are inside the write.
BRANCH_CHECKOUT = "branch_checkout"
