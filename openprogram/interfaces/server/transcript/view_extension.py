"""Carry a branch's turn index over what changed in the conversation since it was built.

Most changes move nothing: a running reply goes on, a card takes its result, a
call joins its reply. New messages join the last turn or open the next one, and
only that turn is worked out again, by the same steps a full build runs.
Anything that could reach further back is left to a full build.
"""
from __future__ import annotations

from bisect import bisect
from typing import Any

from openprogram.host import runtime_facts

from .legacy import resolve_folded_head
from .navigation import SINGLE
from .turn_index import (
    TranscriptView,
    TurnEntry,
    _fold_parent,
    card_rows,
    positions_of,
    shape_of,
    splice_attach_pointers,
    splice_runtime_placeholders,
    turn_entries,
)


def _is_summary(row: dict) -> bool:
    return dict.get(row, "covers_ids") is not None


def is_call(row: dict) -> bool:
    """A call of a reply, or of another call."""
    return row.get("role") in ("tool", "code") and bool(_fold_parent(row)) and not row.get("execution_control") and not _is_summary(row)


def _needs_full_build(row: dict) -> bool:
    """Rows that change more of the view than the turn they join."""
    is_top_level_run = row.get("role") in ("tool", "code") and not _fold_parent(row)
    return bool(
        is_top_level_run or row.get("execution_control") or _is_summary(row)
        or row.get("kind") in ("compaction", "snip", "event")
    )


def _new_rows(view: TranscriptView, since: Any) -> list[dict] | None:
    """The changed rows the index does not have; None when one it has stands elsewhere now, or is gone."""
    if any(row_id in view.shapes or row_id in view.numbers for row_id in since.gone):
        return None
    new = []
    for row in since.rows:
        row_id = row["id"]
        if row_id in view.shapes:
            # The rows of a summary are drawn from it.
            if _is_summary(row) or view.shapes[row_id] != shape_of(row):
                return None
        elif row_id in view.numbers:
            if view.positions.get(_fold_parent(row)) != view.positions[row_id]:
                return None
        elif row_id in view.elsewhere or row_id == view.tip_from:
            return None  # what was written under it before has a place now
        elif not is_call(row) and since.numbers[row_id] <= view.last:
            return None  # it was withdrawn and is back
        else:
            new.append(row)
    return new


def _parents(row: dict) -> set[str]:
    edges = {row.get("predecessor"), row.get("caller")}
    if row.get("role") == "tool":
        edges.add(_fold_parent(row))
    return {edge for edge in edges if edge and edge != "ROOT"}


def _rows_joining_last_turn(view: TranscriptView, new: list[dict], tail: TurnEntry) -> dict[str, dict] | None:
    """The new rows that belong to the last turn or after it, by id.

    A row with no link to this branch changes nothing here, except the leaf a
    version arrow leads to, or where a sub-agent branch's way back points.
    """
    known = {*tail.row_ids, *tail.raw_ids}
    joining: dict[str, dict] = {}
    unrelated = False
    for row in new:
        if _needs_full_build(row):
            return None
        parents = _parents(row)
        if not parents:
            return None  # another version of the first turn, or a new root
        inside = {parent for parent in parents if parent in known or parent in joining}
        if inside == parents:
            joining[row["id"]] = row
        elif inside or any(parent in view.positions for parent in parents):
            return None  # it hangs from an earlier turn
        elif not is_call(row):
            unrelated = True
    return None if unrelated and view.navigation else joining


def _branch_rows_after_head(view: TranscriptView, joining: dict[str, dict], head: str | None) -> list[str] | None:
    """The new branch rows, oldest first; None when ``head`` is not below the old head."""
    rows: list[str] = []
    current = head
    while current != view.head_id:
        row = joining.get(current)
        if row is None or len(rows) > len(joining):
            return None
        rows.append(current)
        current = row.get("predecessor")
    rows.reverse()
    return rows


def _is_placed_card(view: TranscriptView, row: dict) -> bool:
    """An attach row hanging from a row this branch draws: it joins that row's turn."""
    parent = row.get("predecessor")
    return row.get("function") == "attach" and parent in view.positions and (
        parent in view.turns[view.positions[parent]].row_ids
    )


def _place_card(db: Any, view: TranscriptView, row: dict, number: int) -> None:
    """Add an attach row to its parent's turn, after the side rows it already has."""
    parent, row_id = row["predecessor"], row["id"]
    at = view.positions[parent]
    entry = view.turns[at]
    place = entry.row_ids.index(parent) + 1
    following = {sibling["id"]: sibling for sibling in db.transcript_rows(view.session_id, entry.row_ids[place:], texts=False)}
    while place < len(entry.row_ids):
        sibling = following.get(entry.row_ids[place]) or {}
        is_side_row = sibling.get("function") == "attach" or (sibling.get("type") == "status" and sibling.get("display") == "runtime")
        if sibling.get("predecessor") != parent or not is_side_row:
            break
        place += 1
    view.turns[at] = TurnEntry(entry.id, (*entry.row_ids[:place], row_id, *entry.row_ids[place:]), entry.raw_ids)
    _place_stored(view, at, row_id, number)


def _place_stored(view: TranscriptView, at: int, row_id: str, number: int) -> None:
    """Add a stored row to turn ``at``, among the others by its number."""
    entry = view.turns[at]
    place = bisect(entry.raw_ids, number, key=view.numbers.__getitem__)
    view.turns[at] = TurnEntry(entry.id, entry.row_ids, (*entry.raw_ids[:place], row_id, *entry.raw_ids[place:]))
    view.numbers[row_id] = number
    view.positions[row_id] = at


def _place_calls(view: TranscriptView, new: list[dict], numbers: dict[str, int]) -> list[dict]:
    """Add each new call to the turn of what called it; the rows that are left."""
    named = {row["id"] for row in new if not is_call(row)}
    left = []
    for row in new:
        caller = _fold_parent(row) if is_call(row) else None
        if caller is None or caller in named:
            left.append(row)
            named.add(row["id"])
        elif caller in view.numbers and caller not in view.card_ids:
            _place_stored(view, view.positions[caller], row["id"], numbers[row["id"]])
        elif caller not in view.numbers and caller not in view.shapes:
            view.elsewhere.add(caller)
    return left


def _adds_version(db: Any, session_id: str, row: dict) -> bool:
    """Whether a new row is another version of something already there."""
    from openprogram.runtime.context.git import sibling_navigation_index

    if row.get("role") in ("tool", "code"):
        return False
    parent = row.get("predecessor") or row.get("caller")
    children = db.transcript_children(session_id, parent, texts=False)
    return sibling_navigation_index(children, target_ids={row["id"]}).get(row["id"], SINGLE) != SINGLE


def follow_view(db: Any, view: TranscriptView) -> bool:
    """Bring ``view`` up to what the conversation is now, in place. False means a full build is needed."""
    since = db.transcript_since(view.session_id, view.stamp)
    if since is None or since.token != view.token or since.stamp < view.stamp:
        return False  # there is no conversation, or another record stands in its place
    with view.lock:
        new = _new_rows(view, since)
        if new is None:
            return False
        left = _place_calls(view, new, since.numbers)
        for row in [row for row in left if _is_placed_card(view, row)]:
            _place_card(db, view, row, since.numbers[row["id"]])
            left.remove(row)
        if view.tip_from is not None:
            if any(parent in view.positions for row in left for parent in _parents(row)):
                return False
        elif (left or since.head_id != view.stored_head) and not _add_to_last_turn(db, view, left, since):
            return False
        view.shapes.update((row["id"], shape_of(row)) for row in new if not is_call(row) or row["id"] not in view.numbers)
        view.stamp, view.last, view.stored_head = since.stamp, since.last, since.head_id
    return True


def _add_to_last_turn(db: Any, view: TranscriptView, new: list[dict], since: Any) -> bool:
    """Work out the last turn again with the new messages. Runs under the view's lock."""
    from openprogram.interfaces.server.persistence import rows_beside_calls
    from openprogram.interfaces.server.websocket_actions.session.transcript import _rebuild_runtime_cards
    runtime_facts.load_programs()
    from openprogram.programs.tools.planning.goal.presentation import verification_executions

    tail = view.turns[-1] if view.turns else None
    if (
        not since.head_id or tail is None or view.spawned_branch is not None or view.head_id not in tail.row_ids
        or any(row_id in view.synthetic for row_id in tail.row_ids)
    ):
        return False
    session_id = view.session_id
    joining = _rows_joining_last_turn(view, new, tail)
    if joining is None or any(_adds_version(db, session_id, row) for row in joining.values()):
        return False
    if not joining and since.head_id == view.stored_head:
        return True
    raw_rows = [*db.transcript_rows(session_id, tail.raw_ids, texts=False), *joining.values()]
    order = {row_id: view.numbers[row_id] for row_id in tail.raw_ids} | {row_id: since.numbers[row_id] for row_id in joining}
    raw_rows.sort(key=lambda row: order[row["id"]])
    all_rows = rows_beside_calls(raw_rows)
    head = resolve_folded_head(since.head_id, raw_rows, all_rows)
    new_on_branch = _branch_rows_after_head(view, joining, head)
    if new_on_branch is None or any(joining[row_id].get("source") == "agent_spawn" for row_id in new_on_branch):
        return False
    by_id = {row.get("id"): row for row in all_rows}
    chain = [by_id[row_id] for row_id in (*tail.row_ids, *new_on_branch) if row_id in by_id]
    chain = splice_attach_pointers(chain, all_rows)
    chain = splice_runtime_placeholders(chain, all_rows)
    chain = _rebuild_runtime_cards(chain, all_rows, session_id, with_trees=False)
    tail_cards = card_rows(chain, {row.get("id"): row for row in raw_rows})
    entries = turn_entries(chain, raw_rows, tail_cards, order=order)
    if not entries or entries[0].id != tail.id or not (
        set(tail.row_ids) <= set(entries[0].row_ids) and set(tail.raw_ids) <= set(entries[0].raw_ids)
    ):
        return False
    replies = {row_id for row_id, row in joining.items() if row.get("role") == "assistant"}
    verifiers = verification_executions(session_id, replies) if replies else {}
    first = len(view.turns) - 1
    view.turns[first:] = entries
    view.positions.update(positions_of(entries, first))
    view.numbers.update((row_id, order[row_id]) for entry in entries for row_id in entry.raw_ids)
    view.goal_executions.update(verifiers)
    view.card_ids = (view.card_ids - set(tail.row_ids)) | tail_cards
    view.head_id = head
    return True
