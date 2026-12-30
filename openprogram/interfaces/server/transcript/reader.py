"""Transcript reads: which turns a request gets, projected fresh from the store."""
from __future__ import annotations

from typing import Any, Iterable

from openprogram.host._platform import json_codec

from .schema import Turn, Window
from .turn_index import TranscriptView, TurnEntry, _is_call_row, stamp_of
from .turns import TurnReader

SNIPPET_CONTEXT = 40
PAGE_TURNS = 25
PAGE_BYTES = 512 * 1024
ADJACENT_PAGE_BYTES = 128 * 1024
INITIAL_PAGE_TURNS = 6
INITIAL_PAGE_BYTES = 128 * 1024
SEARCH_LIMIT = 1000


class CursorNotOnBranch(ValueError):
    """The row a read was anchored on is not on this branch."""


def size_of(value: Turn | list[Turn]) -> int:
    return len(json_codec.dumps(value))


def window_of(view: TranscriptView, turns: list[Turn], start: int) -> Window:
    end = start + len(turns)
    total = len(view.turns)
    return {
        "head_id": view.head_id, "revision": view.revision, "stamp": stamp_of(view),
        "before": turns[0]["id"] if turns and start > 0 else None,
        "after": turns[-1]["id"] if turns and end < total else None,
        "start": start, "end": end, "total": total,
    }


def _take(db: Any, view: TranscriptView, order: Iterable[int], byte_limit: int, empty_at: int) -> tuple[list[Turn], Window]:
    """Project turns in ``order`` until the byte limit; one whole turn always fits."""
    order = list(order)
    reader = TurnReader(db, view, [view.turns[at] for at in order])
    chosen: dict[int, Turn] = {}
    size = 0
    for at in order:
        turn = reader.project(view.turns[at])
        cost = size_of(turn)
        if chosen and size + cost > byte_limit:
            break
        chosen[at] = turn
        size += cost
        if size >= byte_limit:
            break
    positions = sorted(chosen)
    turns = [chosen[at] for at in positions]
    return turns, window_of(view, turns, positions[0] if positions else empty_at)


def first_read(db: Any, view: TranscriptView) -> tuple[list[Turn], Window]:
    """The newest turns of a branch, as a first open gets them."""
    with view.lock:
        total = len(view.turns)
        order = range(total - 1, max(total - INITIAL_PAGE_TURNS, 0) - 1, -1)
        return _take(db, view, order, INITIAL_PAGE_BYTES, total)


def _position(view: TranscriptView, cursor: str) -> int:
    position = view.positions.get(cursor)
    if position is None:
        raise CursorNotOnBranch(cursor)
    return position


def _around(position: int, total: int, limit: int) -> list[int]:
    """The anchor, then its neighbours outward, within one page's reach."""
    start = max(0, position - limit // 2)
    stop = min(total, start + limit)
    order = [position]
    for distance in range(1, limit):
        order.extend(at for at in (position - distance, position + distance) if start <= at < stop)
    return order


def page(
    db: Any, view: TranscriptView, *, before: str | None = None, after: str | None = None, around: str | None = None,
    fast_continuation: bool = False,
) -> tuple[list[Turn], Window]:
    """A page beside any row of the branch, or the newest page with no cursor."""
    limit = PAGE_TURNS
    adjacent = PAGE_BYTES if fast_continuation else min(PAGE_BYTES, ADJACENT_PAGE_BYTES)
    with view.lock:
        total = len(view.turns)
        if after is not None:
            position = _position(view, after)
            order = range(position + 1, min(position + 1 + limit, total))
            return _take(db, view, order, adjacent, position + 1)
        if around is not None:
            order = _around(_position(view, around), total, limit)
            return _take(db, view, order, PAGE_BYTES, 0)
        stop = total if before is None else _position(view, before)
        order = range(stop - 1, max(stop - limit, 0) - 1, -1)
        return _take(db, view, order, adjacent if before is not None else PAGE_BYTES, 0)


def one_turn(db: Any, view: TranscriptView, row_id: str) -> tuple[list[Turn], Window]:
    """The one turn holding a row."""
    with view.lock:
        position = _position(view, row_id)
        return _take(db, view, [position], PAGE_BYTES, position)


def whole_read(db: Any, view: TranscriptView) -> tuple[list[Turn], Window]:
    """Every turn of the branch, unpaged."""
    with view.lock:
        reader = TurnReader(db, view, view.turns)
        turns = [reader.project(entry) for entry in view.turns]
        return turns, window_of(view, turns, 0)


def _snippet(text: str, start: int, length: int, context: int = SNIPPET_CONTEXT) -> str:
    """One line of text around a match. Case folding can shift offsets, so
    the window is approximate on scripts whose folded form changes length."""
    left = max(0, start - context)
    right = min(len(text), start + length + context)
    snippet = " ".join(text[left:right].split())
    return ("…" if left else "") + snippet + ("…" if right < len(text) else "")


def _turn_matches(rows: list[dict], entry: TurnEntry, needle: str) -> list[dict]:
    by_id = {row.get("id"): row for row in rows}
    matches: list[dict] = []
    for row_id in entry.row_ids:
        row = by_id.get(row_id)
        if row is None or row.get("role") not in ("user", "assistant") or _is_call_row(row, by_id):
            continue
        if row.get("display") == "runtime" or row.get("type") == "status" or not isinstance(row.get("content"), str):
            continue
        folded = row["content"].casefold()
        count = folded.count(needle)
        if count:
            matches.append({
                "id": row_id, "message_id": row_id, "role": row.get("role"), "count": count,
                "snippet": _snippet(row["content"], folded.find(needle), len(needle)),
            })
    return matches


def _resolved_role(db_role: str, attrs: dict[str, Any], form: dict[str, Any]) -> str:
    """The message-dict role produced by ``call_of_row`` + ``_node_to_msg``."""
    node_role = form.get("role", db_role)
    if node_role == "user":
        return attrs.get("role", "user")
    if node_role == "llm":
        return attrs.get("role") or "assistant"
    if node_role == "code":
        return attrs.get("role", "tool")
    return node_role or "unknown"


def _is_hidden_node(status: Any, hidden: Any, form: dict[str, Any]) -> bool:
    return status == "purged" or hidden is not None or "announced" in form or "deleted" in form


_FALLBACK = object()


def _search_conversation(
    conversation: Any,
    view: TranscriptView,
    needle: str,
    limit: int,
) -> list[dict] | object:
    """Search ``view.turns`` in O(1) SQLite queries against ``record.sqlite``.

    Reads only the branch's shown ``row_ids`` (skipping tool rows and call
    bodies) in a single read transaction, then decodes text lazily in branch
    order so external text files past ``limit`` are never touched.
    """
    record = getattr(conversation, "record", None)
    files = getattr(record, "files", None)
    ask = getattr(conversation, "ask", None)
    if files is None or not callable(ask):
        return _FALLBACK

    from openprogram.state.messages.reply_text import ReplyText
    from openprogram.state.store.record.packing import unpack, whole_pairs
    from openprogram.state.store.record.schema import OUTPUT, SIDES
    from openprogram.state.store.session.record_form import UNSEEN, attachment_markers

    synthetic = view.synthetic
    wanted_ids = list(dict.fromkeys(
        row_id
        for entry in view.turns
        for row_id in entry.row_ids
        if row_id not in synthetic
    ))
    if not wanted_ids:
        return []

    unseen_sql = ",".join(f"'{name}'" for name in UNSEEN)
    wanted_json = json_codec.dumps(wanted_ids)

    def _read_raw(conn: Any):
        node_rows = conn.execute(
            "SELECT n.n, n.id, n.role, n.ended, n.status, n.hidden, n.attrs, "
            "c.id, c.role, c.status, c.hidden, c.attrs "
            "FROM json_each(?) AS want "
            "JOIN node n ON n.id = want.value "
            "LEFT JOIN node c ON c.n = n.caller",
            (wanted_json,),
        ).fetchall()

        # Candidate metadata keyed by row_id:
        # (n_num, db_role, row_role, open_node, form, has_explicit_content, explicit_content)
        candidates: dict[str, tuple[int, str, str, bool, dict[str, Any], bool, Any]] = {}
        call_parent: dict[str, str] = {}
        unresolved_callers: dict[str, str] = {}
        need_text_ns: list[int] = []
        db_role_by_n: dict[int, str] = {}

        for (n_num, row_id, db_role, ended, status, hidden, raw_attrs,
             c_id, c_role, c_status, c_hidden, c_attrs) in node_rows:
            if status == "purged" or hidden is not None:
                continue
            attrs = files.facts(raw_attrs) or {}
            form = attrs.get("form") or {}
            if "announced" in form or "deleted" in form:
                continue
            row_role = _resolved_role(db_role, attrs, form)
            if row_role not in ("user", "assistant"):
                continue
            if attrs.get("display") == "runtime" or attrs.get("type") == "status":
                continue

            if row_role == "assistant":
                raw_caller = (form.get("to") or {}).get("caller") or c_id or attrs.get("caller") or ""
                caller_id = raw_caller if isinstance(raw_caller, str) else ""
                if caller_id:
                    if caller_id == c_id:
                        if c_status != "purged" and c_hidden is None:
                            parent_attrs = files.facts(c_attrs) or {}
                            parent_form = parent_attrs.get("form") or {}
                            if not _is_hidden_node(c_status, c_hidden, parent_form):
                                parent_role = _resolved_role(c_role, parent_attrs, parent_form)
                                if parent_role in ("tool", "code"):
                                    call_parent[row_id] = caller_id
                    else:
                        unresolved_callers[row_id] = caller_id

            has_explicit = "content" in attrs
            candidates[row_id] = (
                n_num, db_role, row_role, ended is None, form,
                has_explicit, attrs.get("content") if has_explicit else None,
            )
            if not has_explicit:
                need_text_ns.append(n_num)
                db_role_by_n[n_num] = db_role

        if unresolved_callers:
            extra_ids = list(dict.fromkeys(unresolved_callers.values()))
            parent_rows = conn.execute(
                "SELECT n.id, n.role, n.status, n.hidden, n.attrs "
                "FROM json_each(?) AS want JOIN node n ON n.id = want.value",
                (json_codec.dumps(extra_ids),),
            ).fetchall()
            tool_parents: set[str] = set()
            for p_id, p_role, p_status, p_hidden, p_raw_attrs in parent_rows:
                if p_status == "purged" or p_hidden is not None:
                    continue
                p_attrs = files.facts(p_raw_attrs) or {}
                p_form = p_attrs.get("form") or {}
                if _is_hidden_node(p_status, p_hidden, p_form):
                    continue
                if _resolved_role(p_role, p_attrs, p_form) in ("tool", "code"):
                    tool_parents.add(p_id)
            for row_id, caller_id in unresolved_callers.items():
                if caller_id in tool_parents:
                    call_parent[row_id] = caller_id

        output_bodies: dict[int, tuple[str, Any]] = {}
        parts_by_node: dict[int, list[tuple[int, str, str | None, Any]]] = {}
        live_streams: dict[tuple[int, int], str] = {}

        if need_text_ns:
            body_rows = conn.execute(
                "SELECT b.id, b.form, b.data "
                "FROM json_each(?) AS want "
                "JOIN body b ON b.id = want.value * ? + ?",
                (json_codec.dumps(need_text_ns), SIDES, OUTPUT),
            ).fetchall()
            for body_id, form, data in body_rows:
                output_bodies[body_id // SIDES] = (form, data)

            need_parts_ns = [
                n_num for n_num in need_text_ns
                if n_num not in output_bodies and db_role_by_n.get(n_num) != "code"
            ]
            if need_parts_ns:
                part_rows = conn.execute(
                    "SELECT p.node, p.idx, p.type, p.form, "
                    "CASE WHEN p.type IN ('text', 'thinking') THEN p.text ELSE NULL END "
                    "FROM json_each(?) AS want "
                    "JOIN part p ON p.node = want.value "
                    f"WHERE p.type NOT IN ({unseen_sql}) "
                    "ORDER BY p.node, p.idx",
                    (json_codec.dumps(need_parts_ns),),
                ).fetchall()
                open_part_ns: list[int] = []
                seen_open: set[int] = set()
                for p_node, p_idx, p_type, p_form, p_text in part_rows:
                    parts_by_node.setdefault(p_node, []).append((p_idx, p_type, p_form, p_text))
                    if p_form == "open" and p_node not in seen_open:
                        seen_open.add(p_node)
                        open_part_ns.append(p_node)

                if open_part_ns:
                    stream_rows = conn.execute(
                        "SELECT s.node, s.idx, s.text "
                        "FROM json_each(?) AS want "
                        "JOIN stream s ON s.node = want.value "
                        "ORDER BY s.node, s.idx, s.frame",
                        (json_codec.dumps(open_part_ns),),
                    ).fetchall()
                    pieces: dict[tuple[int, int], list[str]] = {}
                    for s_node, s_idx, s_text in stream_rows:
                        pieces.setdefault((s_node, s_idx), []).append(unpack(s_text))
                    for key, texts in pieces.items():
                        live_streams[key] = whole_pairs("".join(texts))

        return candidates, call_parent, output_bodies, parts_by_node, live_streams

    candidates, call_parent, output_bodies, parts_by_node, live_streams = ask(_read_raw)
    if not candidates:
        return []

    def _decode_content(info: tuple[int, str, str, bool, dict[str, Any], bool, Any]) -> Any:
        n_num, db_role, _row_role, open_node, form, has_explicit, explicit_val = info
        if has_explicit:
            return explicit_val
        if n_num in output_bodies:
            b_form, b_data = output_bodies[n_num]
            raw = files.value(b_form, b_data)
            if db_role == "code":
                return raw if isinstance(raw, str) else json_codec.dumps(raw)
            return raw or ""
        if db_role == "code":
            return ""
        parts = parts_by_node.get(n_num, ())
        if db_role == "llm":
            builder = ReplyText()
            for p_idx, p_type, p_form, p_text in parts:
                if p_type in ("text", "thinking"):
                    if p_form == "open":
                        text = live_streams.get((n_num, p_idx), "")
                    elif p_form is None:
                        text = ""
                    else:
                        text = files.value(p_form, p_text)
                    builder.add({"type": p_type, "text": text})
                else:
                    builder.add({"type": p_type, "text": ""})
            said = builder.text
            if open_node:
                said = attachment_markers.markers_as_names(said)
        else:
            chunks: list[str] = []
            for p_idx, p_type, p_form, p_text in parts:
                if p_type != "text":
                    continue
                if p_form == "open":
                    text = live_streams.get((n_num, p_idx), "")
                elif p_form is None:
                    text = ""
                else:
                    text = files.value(p_form, p_text)
                if text:
                    chunks.append(text)
            said = "".join(chunks)
        return "" if (not said and "unsaid" in form) else (said or "")

    decoded_cache: dict[str, Any] = {}
    matches: list[dict] = []
    for entry in view.turns:
        entry_raw: frozenset[str] | None = None
        for row_id in entry.row_ids:
            info = candidates.get(row_id)
            if info is None:
                continue
            parent_id = call_parent.get(row_id)
            if parent_id is not None:
                if entry_raw is None:
                    entry_raw = frozenset(entry.raw_ids)
                if parent_id in entry_raw:
                    continue
            if row_id in decoded_cache:
                content = decoded_cache[row_id]
            else:
                content = decoded_cache[row_id] = _decode_content(info)
            if not isinstance(content, str):
                continue
            folded = content.casefold()
            count = folded.count(needle)
            if count:
                matches.append({
                    "id": row_id, "message_id": row_id, "role": info[2], "count": count,
                    "snippet": _snippet(content, folded.find(needle), len(needle)),
                })
                if len(matches) >= limit:
                    return matches
    return matches


def search(db: Any, view: TranscriptView, query: str, limit: int | None = None) -> list[dict]:
    """Find ``query`` in the text the chat shows, in order.

    Only user and assistant rows are searched; tool rows and execution children
    nested under them are not part of the readable conversation. ``id`` is the
    matching row's id, which a page read accepts as ``around``.
    """
    needle = query.casefold()
    if not needle:
        return []
    limit = SEARCH_LIMIT if limit is None else limit
    if limit <= 0:
        return []
    with view.lock:
        if not view.turns:
            return []
        read_index = getattr(db, "read_index", None)
        if callable(read_index):
            fast = read_index(
                view.session_id,
                lambda conversation: _search_conversation(conversation, view, needle, limit),
            )
            if fast is not _FALLBACK:
                return fast or []

        # Fallback for test doubles / non-record stores: one batched fetch.
        from openprogram.state.store.session.reading.one_look import one_reading

        all_raw_ids = list(dict.fromkeys(
            row_id for entry in view.turns for row_id in entry.raw_ids
        ))
        if not all_raw_ids:
            return []
        with one_reading():
            rows = db.get_messages_by_id(view.session_id, all_raw_ids)
        by_id = {row.get("id"): row for row in rows}
        matches: list[dict] = []
        for entry in view.turns:
            entry_rows = [by_id[row_id] for row_id in entry.raw_ids if row_id in by_id]
            matches.extend(_turn_matches(entry_rows, entry, needle))
            if len(matches) >= limit:
                return matches[:limit]
    return matches
