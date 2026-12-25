"""The sidebar session list: build, broadcast and reply."""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import threading
import time
from typing import Callable, Iterable

from openprogram.host._platform import changes
from openprogram.state.store.catalog.catalog import Changed
from openprogram.state.store.session.session_store.index import ROWS_TOPIC, first_list_served

from .deletion import after_deletion

_log = logging.getLogger(__name__)

#: Signalled when the clients are told to read the projects again (``project._projects_changed``).
PROJECTS_TOPIC = "projects"


def _project_names() -> Callable[[str | None], str]:
    """``project id -> its name``: the home folder's for a conversation that names no project, or one that is
    gone, so grouping by project never leaves an "Ungrouped" bucket. Each project is looked up once."""
    from openprogram.state.store.project import project_store as _ps

    @functools.cache
    def name(project_id: str | None) -> str:
        return ((_ps.get_project(project_id) if project_id else None) or _ps.get_default_project()).name or "Home"
    return name


def _linked_rows(local_ids: set[str]) -> list[dict]:
    """The rows of the connected computers; a conversation of ``local_ids`` is one of this computer."""
    from openprogram.interfaces.server.remote_machines.links import remote_session_rows
    from openprogram.interfaces.server.remote_machines.mesh_bridge import mesh_remote_session_rows

    rows = remote_session_rows(local_ids)
    return [*rows, *mesh_remote_session_rows(local_ids.union(row["id"] for row in rows))]


def list_counts(projects: Iterable | None = None, *, local_only: bool = False) -> dict:
    """How many conversations the list has: ``active``, ``archived``, and in ``projects`` the active ones of each
    project. The one place that counts them; clients show what it says.

    A conversation that names no project, or one that is not there, counts for the home project. ``projects`` is what
    ``project_store.list_projects`` just gave, so that the file of each project is looked at once.
    """
    from openprogram.interfaces.server.websocket_actions.project import linked_projects
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project import project_store as _ps

    catalog = default_db().catalog
    active = {_ps.DEFAULT_PROJECT_ID: 0, **{p.id: 0 for p in (_ps.list_projects() if projects is None else projects)}}
    found = catalog.shown_by_project()
    if not local_only:
        active.update((project["id"], 0) for project in linked_projects(set()))
        if linked := _linked_rows(set()):
            here = catalog.shown()
            found += [(row["project_id"], bool(row.get("archived")), 1) for row in linked if row["id"] not in here]
    archived = 0
    for project_id, is_archived, count in found:
        if is_archived:
            archived += count
        else:
            active[project_id if project_id in active else _ps.DEFAULT_PROJECT_ID] += count
    return {"active": sum(active.values()), "archived": archived, "projects": active}


def _with_counts(counts: dict) -> dict:
    """``counts`` as a list carries them; a page of 1.16.1 that is still open reads the two totals."""
    return {"counts": counts, "archived_count": counts["archived"], "total_active": counts["active"]}


def _project_member_ids(project_id: str) -> set[str]:
    """The ids of a project's conversations, also of one on a linked computer; none when there is no such project."""
    from openprogram.interfaces.server.remote_machines.links import project_key, split_project_key
    from openprogram.state.store.project import project_store as _ps

    if (linked := split_project_key(project_id)) is not None:
        # Under the id its computer has now: the asked one may be from before two entries were merged.
        key = project_key(*linked)
        return {row["id"] for row in _linked_rows(set()) if row["project_id"] == key}
    # None of an unknown one, not all: a limited caller may name a project that does not exist (``rbac._WS_NAMED_BY``).
    return set() if _ps.get_project(project_id) is None else set(_ps.conversation_ids(project_id))


def _all_db_rows() -> list[dict]:
    from openprogram.runtime.context.session_database import default_db
    # The page limit applies after archive/project filtering and priority
    # selection. A truncated input would also hide rows from later cursors.
    return default_db().list_sessions(limit=None, include_archived=True)


def _format_session_row(
    row: dict,
    project_name: Callable[[str | None], str],
    app_activity_fn,
) -> dict | None:
    sid = row.get("id", "")
    if not sid:
        return None
    from openprogram.interfaces.server.server_runtime.waiting import waiting_session_ids

    title = (row.get("title") or "").strip()
    preview = (row.get("preview") or "").strip()
    if title in ("", "New conversation", "Untitled") and preview:
        title = preview
    if not title and not preview:
        return None
    # The registry keeps ``origin``; a conversation read from its own meta has ``imported_from``.
    imported = row.get("imported_from")
    origin = row["origin"] if "origin" in row else (
        (imported.get("agent") or None) if isinstance(imported, dict) else None)
    return {
        "id": sid,
        "title": title or sid,
        "created_at": row.get("created_at") or 0,
        "updated_at": row.get("updated_at") or row.get("created_at") or 0,
        "agent_id": row.get("agent_id"),
        "source": row.get("source"),
        # The agent a conversation was brought in from (``codex``), also when it was
        # imported by hand and its ``source`` says only ``import``.
        "origin": origin,
        "peer_display": row.get("peer_display"),
        "channel": row.get("channel"),
        "harness": row.get("harness") or None,
        "model": row.get("model_override") if row.get("harness") else None,
        "account_id": row.get("account_id"),
        "peer": row.get("peer_id"),
        "preview": preview or None,
        # The last message or finished reply, whoever wrote it: its ``role`` and its first words.
        "last": row.get("last"),
        "pinned": bool(row.get("pinned")),
        "archived": bool(row.get("archived")),
        "group": row.get("group") or "",
        "status": "needs_input" if sid in waiting_session_ids() else row.get("status") or "",
        "unread": bool(row.get("unread")),
        # What a client answers with as ``read_up_to`` (``read_marks``).
        **({"unread_at": row["unread_at"]} if row.get("unread") and row.get("unread_at") else {}),
        "sort_at": row.get("sort_at") or 0,
        "sort_since": row.get("sort_since") or 0,
        "project": project_name(row.get("project_id")),
        # The project it names. One that names none, or one that is gone, is the home folder's.
        "project_id": row.get("project_id") or None,
        # Being answered in its own app now (the Claude app, Codex): what it is doing.
        "app_activity": app_activity_fn(sid),
        **({"private": True} if row.get("private") else {}),
        # One of an earlier version that could not be brought into the present form: why.
        **({"not_converted": row.get("old_form_reason") or "unknown"} if row.get("old_form") == "refused" else {}),
    }


def _running_session_ids() -> set[str]:
    try:
        from openprogram.interfaces.server import server as _s
        return _s.running_session_ids()
    except Exception:
        return set()


def _is_priority_row(row: dict, running_ids: set[str]) -> bool:
    return bool(
        row.get("pinned")
        or row.get("unread")
        or row.get("status") == "needs_input"
        or row.get("app_activity")
        or row.get("id") in running_ids
    )


def build_session_row(session_id: str) -> dict | None:
    """One conversation's row of the sidebar list, as the list itself has it.
    Costs the same however many conversations there are. One this process's
    registry does not have yet (another process made it) is read from its
    own files."""
    if not session_id:
        return None
    from openprogram.runtime.context.session_database import default_db
    from openprogram.interfaces.server.server_runtime.app_activity import current as app_activity

    database = default_db()
    row = database.listed_session(session_id) or database.get_session(session_id)
    return _format_session_row(row, _project_names(), app_activity) if row else None


def _rows_of(session_ids: Iterable[str], *, local_only: bool = False) -> dict[str, dict]:
    """The rows the list has for these conversations, also of one that is on a linked computer now. None for a private
    one, one that is still arriving from another computer, and one without a title or a message: no list has it."""
    from openprogram.interfaces.server.remote_machines.links import remote_session_rows
    from openprogram.interfaces.server.server_runtime.app_activity import current as app_activity
    from openprogram.runtime.context.session_database import default_db

    database, project_name = default_db(), _project_names()
    rows: dict[str, dict] = {}
    not_here: list[str] = []
    for session_id in session_ids:
        held = database.listed_session(session_id)
        if held is None:
            not_here.append(session_id)
        elif not held.get("private") and not held.get("arriving") and (
                row := _format_session_row(held, project_name, app_activity)) is not None:
            rows[session_id] = row
    if not local_only:
        rows.update((row["id"], row) for row in remote_session_rows(set(), not_here))
    return rows


#: The rows of the list's first page. When more changed at once, that page goes to the clients in their place.
_PAGE_ROWS = 150
#: What changed within this long is told together.
_COLLECT_SECONDS = 0.1
#: How often the sender looks without a signal, for its own mistakes.
_RESYNC_SECONDS = 300.0


class ListSender:
    """Tells every client what changed in the list; nobody else sends one of its rows or deletions. What else belongs
    to a deleted conversation goes with it (``after_deletion``).

    The store signals ``session_rows`` after each write, and the change log of the catalog then names what any
    process changed. A signal with an id is for what the log cannot name: whether this process runs the
    conversation, whether it waits for the person, a change that was refused, and the row of one on a linked
    computer (``remote_machines.links``). That one is told in any case. ``projects`` says that there may be other
    projects, which the counts name.
    One thread sends, so the frames keep their order.
    """

    def __init__(self) -> None:
        self._signals = changes.listen(ROWS_TOPIC, PROJECTS_TOPIC)
        self._stopped = threading.Event()
        #: How far the log was told; what stood before the first look is in the list a client asks for.
        self._stamp: int | None = None
        self._asked: set[str] = set()
        #: The clients were told to read the projects again; the counts follow.
        self._other_projects = False
        #: The conversations this process runs, as they were last told.
        self._running: dict[str, dict] = {}
        #: The counts told last, and with them which projects there are.
        self._counts: dict = {}

    def start(self) -> None:
        threading.Thread(target=self._run, name="session-list-sender", daemon=True).start()

    def close(self) -> None:
        self._stopped.set()
        self._signals.close()

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                self.tell()
            except Exception:  # noqa: BLE001 - the stamp stays, so the next look tells all of it
                _log.warning("the changes of the conversation list were not told", exc_info=True)
            self._note(changes.wait_for(self._signals, resync=_RESYNC_SECONDS))
            self._stopped.wait(_COLLECT_SECONDS)

    def _note(self, signals: set[str]) -> None:
        self._other_projects |= PROJECTS_TOPIC in signals
        self._asked.update(id for signal in signals if (id := signal.partition(":")[2]))

    def tell(self) -> None:
        """Send what changed since the last look."""
        from openprogram.interfaces.server import server as _s
        from openprogram.interfaces.server.remote_machines.links import out_of_reach
        from openprogram.interfaces.server.websocket_actions.project import _projects_changed
        from openprogram.runtime.context.session_database import default_db

        self._note(self._signals.wait(0))
        asked, database = set(self._asked), default_db()
        if self._stamp is None:
            self._stamp, self._counts = database.catalog.latest(), list_counts()
        changed = database.catalog.changes(self._stamp)
        rows, gone, running, shorter = [], [], {}, False
        deleted = set(changed.gone)
        looked_at = dict.fromkeys([*(found.id for found in changed.rows), *changed.gone, *asked])
        listed = _rows_of(looked_at)
        for session_id in looked_at:
            row = listed.get(session_id)
            if row is None:
                if session_id not in deleted and out_of_reach(session_id):
                    shorter = True      # not deleted: the list goes out without it, and a client keeps its draft
                elif session_id in deleted or (session_id in asked and database.catalog.conversation(session_id) is None
                                               and not database.is_there(session_id)):
                    gone.append(session_id)
                continue
            if row["status"] == "running":
                # The steps of a turn change only its time and its last words: they go out with its end.
                running[session_id] = {**row, "updated_at": None, "last": None}
                if running[session_id] == self._running.get(session_id) and session_id not in asked:
                    continue
            rows.append(row)
        counts = list_counts() if rows or gone or shorter or self._other_projects else self._counts
        if not self._other_projects and counts["projects"].keys() != self._counts["projects"].keys():
            _projects_changed()     # a conversation can bring its project with it
        many = len(rows) > _PAGE_ROWS
        if many or shorter:
            broadcast_sessions_list()
        for row in () if many else rows:
            # By the machine another computer's Worker knows that the row is not one of this computer.
            machine = {"machine_id": row["machine_id"]} if row.get("machine_id") else {}
            _s._broadcast(json.dumps({"type": "session_updated", "data": row, **machine}, default=str))
        for session_id in gone:
            _s._broadcast(json.dumps({"type": "session_deleted", "session_id": session_id}))
        if changed.gone:
            threading.Thread(target=after_deletion, args=(changed.gone,), name="after-deletion", daemon=True).start()
        if counts != self._counts:
            _s._broadcast(json.dumps({"type": "session_counts", "data": counts}))
        self._running = {id: row for id, row in self._running.items() if id not in looked_at} | running
        self._asked -= asked
        self._other_projects = False
        self._stamp, self._counts = changed.stamp, counts


def broadcast_external_changes(session_ids: Iterable[str]) -> None:
    """A row of the list alone does not invalidate an open transcript."""
    from openprogram.interfaces.server import server as _s

    changed = {sid for sid in session_ids if sid}
    # Emit one scoped frame per conversation so workspace and replay filters
    # apply even when a single import batch spans multiple projects.
    for sid in changed:
        _s._broadcast(json.dumps({
            "type": "external_transcript_changed",
            "data": {"session_id": sid, "session_ids": [sid]},
        }))
    changes.signal(ROWS_TOPIC, *changed)


def _row_visible(row: dict) -> bool:
    """Fast eligibility check matching ``_format_session_row`` without allocating a dict."""
    if not row.get("id"):
        return False
    title = row.get("title")
    if title and title.strip():
        return True
    preview = row.get("preview")
    return bool(preview and preview.strip())


def _row_ts(row: dict) -> float:
    return row.get("updated_at") or row.get("created_at") or 0


def build_sessions_page(
    *,
    local_only: bool = False,
    include_archived: bool = True,
    limit: int | None = None,
    before_ts: float | None = None,
    exclude_ids: list[str] | set[str] | None = None,
    project_id: str | None = None,
) -> dict:
    """Build a full or Telegram-style cursor-paged session list payload.

    Returns ``rows``, ``has_more``, ``next_cursor`` and ``counts``, those of the
    whole list (``list_counts``). Selects eligible rows before formatting details
    so ordinary paged reads format only the rows actually returned.
    """
    import heapq
    from openprogram.interfaces.server.server_runtime.app_activity import current as app_activity

    rows = _all_db_rows()
    members = _project_member_ids(project_id) if project_id else None

    counts = list_counts(local_only=local_only)
    # Each candidate is ``(updated_at, -seq, row, is_local)`` so ``nlargest``
    # matches Python's stable descending sort on ``updated_at``.
    candidates: list[tuple[float, int, dict, bool]] = []
    seen_ids: set[str] | None = None if local_only else set()
    seq = 0
    for row in rows:
        if not _row_visible(row):
            continue
        sid = row["id"]
        if seen_ids is not None:
            seen_ids.add(sid)
        if row.get("archived") and not include_archived:
            continue
        if members is not None and sid not in members:
            continue
        candidates.append((_row_ts(row), -seq, row, True))
        seq += 1

    if not local_only:
        for row in _linked_rows(seen_ids):
            if row.get("archived") and not include_archived:
                continue
            if members is not None and row["id"] not in members:
                continue
            candidates.append((row.get("updated_at") or 0, -seq, row, False))
            seq += 1

    def _materialize(selected: list[tuple[float, int, dict, bool]]) -> list[dict]:
        if not selected:
            return []
        project_name = _project_names()
        out: list[dict] = []
        for _ts, _neg_seq, row, is_local in selected:
            if is_local:
                formatted = _format_session_row(row, project_name, app_activity)
                if formatted is not None:
                    out.append(formatted)
            else:
                out.append(row)
        return out

    if limit is None:
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return {
            "rows": _materialize(candidates),
            "has_more": False,
            "next_cursor": None,
            "counts": counts,
        }

    clamped_limit = max(1, min(int(limit), 10_000))
    excluded = set(exclude_ids or ())

    if before_ts is None:
        from openprogram.interfaces.server.server_runtime.waiting import waiting_session_ids

        running_ids = _running_session_ids() | waiting_session_ids()
        priority: list[tuple[float, int, dict, bool]] = []
        regular: list[tuple[float, int, dict, bool]] = []
        for item in candidates:
            row = item[2]
            sid = row["id"]
            is_prio = bool(
                row.get("pinned")
                or row.get("unread")
                or row.get("status") == "needs_input"
                or sid in running_ids
                or row.get("app_activity")
                or (item[3] and app_activity(sid))
            )
            if is_prio:
                priority.append(item)
            else:
                regular.append(item)
        take_regular = max(0, clamped_limit - len(priority))
        if take_regular == 0:
            has_more = bool(regular)
            taken_regular: list[tuple[float, int, dict, bool]] = []
            newest_regular_ts = max((item[0] for item in regular), default=0) if has_more else 0
        elif take_regular + 1 < len(regular) // 4:
            top_regular = heapq.nlargest(take_regular + 1, regular, key=lambda item: (item[0], item[1]))
            has_more = len(top_regular) > take_regular
            taken_regular = top_regular[:take_regular]
            newest_regular_ts = taken_regular[0][0] if taken_regular else 0
        else:
            regular.sort(key=lambda item: (item[0], item[1]), reverse=True)
            has_more = len(regular) > take_regular
            taken_regular = regular[:take_regular]
            newest_regular_ts = regular[0][0] if regular else 0

        selected = priority + taken_regular
        selected.sort(key=lambda item: (item[0], item[1]), reverse=True)

        if not has_more:
            next_cursor = None
        elif taken_regular:
            next_cursor = taken_regular[-1][0]
        else:
            # All slots were filled by priority rows; start next page at newest regular row.
            next_cursor = newest_regular_ts + 0.001
        return {
            "rows": _materialize(selected),
            "has_more": has_more,
            "next_cursor": next_cursor,
            "counts": counts,
        }

    older = [
        item for item in candidates
        if item[0] <= before_ts and item[2]["id"] not in excluded
    ]
    if clamped_limit + 1 < len(older) // 4:
        top_older = heapq.nlargest(clamped_limit + 1, older, key=lambda item: (item[0], item[1]))
        has_more = len(top_older) > clamped_limit
        selected = top_older[:clamped_limit]
    else:
        older.sort(key=lambda item: (item[0], item[1]), reverse=True)
        has_more = len(older) > clamped_limit
        selected = older[:clamped_limit]
    next_cursor = selected[-1][0] if (has_more and selected) else None
    return {
        "rows": _materialize(selected),
        "has_more": has_more,
        "next_cursor": next_cursor,
        "counts": counts,
    }


def _list_stamp(catalog) -> str:
    """Up to where a list says what this computer has: which list it is, and its last change."""
    return f"{catalog.compared}:{catalog.latest()}"


#: The catalog names a conversation that is gone for 30 days (``Catalog.changes``); a stamp is taken for less.
_STAMP_LASTS_MS = 29 * 86_400_000


def _changes_after(stamp: str) -> Changed | None:
    """What the catalog says changed after ``stamp``, or ``None`` when that cannot be told."""
    from openprogram.runtime.context.session_database import default_db

    catalog = default_db().catalog
    made, _, last = stamp.partition(":")
    if made != str(catalog.compared) or not last.isdigit() or int(last) < time.time() * 1000 - _STAMP_LASTS_MS:
        return None
    return catalog.changes(int(last))


def build_sessions_since(stamp: str, *, include_archived: bool = True) -> dict | None:
    """What changed in this computer's list after ``stamp``, or ``None`` when that cannot be told.

    ``rows`` as the list itself has them, ``removed`` the ids it has no longer
    (deleted, or archived where those are left out), and the ``stamp`` to ask
    with the next time. A change is one of the conversation itself: whether it
    runs or waits for the person (``status``) and what its own app does with
    it (``app_activity``) change without one, and ``get_running_sessions`` and
    ``session_updated`` tell those.
    """
    changed = _changes_after(stamp)
    if changed is None:
        return None
    ids = [found.id for found in changed.rows]
    rows = {id: row for id, row in _rows_of(ids, local_only=True).items() if include_archived or not row["archived"]}
    return {"rows": list(rows.values()), "removed": [*changed.gone, *(id for id in ids if id not in rows)],
            "stamp": f"{stamp.partition(':')[0]}:{changed.stamp}"}


def build_page_since(stamp: str, **page) -> dict:
    """The first page (``build_sessions_page``) for a client that holds more rows than the page has.

    ``changed`` has the other rows that changed after ``stamp``, archived ones too, and ``removed`` the ids of
    the conversations that were deleted. Both are left out when that cannot be told: the page is then all the client
    knows. The new ``stamp`` is the one to ask with the next time.
    """
    from openprogram.runtime.context.session_database import default_db

    # Read first: a change while the page is made is told again, not left out.
    beside: dict = {"stamp": _list_stamp(default_db().catalog)}
    found = _changes_after(stamp)
    rows = _rows_of([*(row.id for row in found.rows), *found.gone], local_only=page.get("local_only", False)) if found is not None else {}
    built = build_sessions_page(**page)
    if found is not None:
        shown = {row["id"] for row in built["rows"]}
        beside["changed"] = [row for id, row in rows.items() if id not in shown]
        beside["removed"] = [id for id in found.gone if id not in rows]
    return {**built, "beside": beside}


def _with_fields(rows: list[dict], fields: object) -> list[dict]:
    """The rows with only these fields, for a client that names the ones it reads."""
    if not isinstance(fields, list):
        return rows
    wanted = {"id", *(field for field in fields if isinstance(field, str))}
    return [{name: value for name, value in row.items() if name in wanted} for row in rows]


def build_sessions_list(*, local_only: bool = False) -> list[dict]:
    """Build the full sidebar session list payload from the registry.

    Shared by ``handle_list_sessions`` (per-client reply) and callers that
    still require a full snapshot. Each connected remote OpenProgram machine's
    conversations follow, marked with its ``machine_id``
    (``remote_machines.links``), unless ``local_only``: what another
    computer asks for, so two paired computers never list each other's
    lists back.
    """
    return build_sessions_page(local_only=local_only, include_archived=True)["rows"]


def broadcast_sessions_list() -> None:
    """Tell every client that the list changed in many places. Each asks again for what changed; the page is for
    those of 1.16.1, which take its rows."""
    from openprogram.interfaces.server import server as _s
    page = build_sessions_page(include_archived=False, limit=_PAGE_ROWS)
    _s._broadcast(json.dumps({
        "type": "sessions_list",
        "data": page["rows"],
        "has_more": page["has_more"],
        "next_cursor": page["next_cursor"],
        **_with_counts(page["counts"]),
        "include_archived": False,
        "broadcast": True,
    }, default=str))


def _whole_local_list(include_archived: bool) -> dict:
    from openprogram.runtime.context.session_database import default_db

    # Read first: a change while the list is made is told again, not left out.
    stamp = _list_stamp(default_db().catalog)
    return {**build_sessions_page(local_only=True, include_archived=include_archived), "stamp": stamp}


async def handle_list_sessions(ws, cmd: dict):
    """List sessions from the catalog.

    A client that keeps the list sends ``since``: the ``stamp`` of the list it
    has, or an empty text for none. It gets a ``stamp`` with the whole list,
    and from then on only what changed (``changes: true``). ``fields`` names
    the fields of a row the client reads. With ``limit`` the answer is the
    first page, and beside it what else changed (``build_page_since``).
    """
    local_only = cmd.get("local_only") is True
    include_archived = cmd.get("include_archived")
    if include_archived is None:
        include_archived = True
    else:
        include_archived = bool(include_archived)
    raw_limit = cmd.get("limit")
    limit = int(raw_limit) if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool) else None
    raw_before = cmd.get("before_ts")
    before_ts = float(raw_before) if isinstance(raw_before, (int, float)) and not isinstance(raw_before, bool) else None
    exclude_ids = cmd.get("exclude_ids") if isinstance(cmd.get("exclude_ids"), list) else None
    project_id = (cmd.get("project_id") or "").strip() or None

    from openprogram.interfaces.server.server_runtime.waiting import waiting_session_ids

    # The first call reads the open questions from the run tables, whose lock
    # the Job runner holds while it starts; later ones answer from memory.
    await asyncio.to_thread(waiting_session_ids)
    since = cmd.get("since")
    if isinstance(since, str) and local_only and limit is None and before_ts is None and project_id is None:
        request = {"request_id": cmd["request_id"]} if cmd.get("request_id") is not None else {}
        kept = {"type": "sessions_list", "include_archived": include_archived, "local_only": True, **request}
        changes = await asyncio.to_thread(build_sessions_since, since, include_archived=include_archived) if since else None
        if changes is not None:
            await ws.send_text(json.dumps({**kept, "data": _with_fields(changes["rows"], cmd.get("fields")),
                                           "changes": True, "removed": changes["removed"], "stamp": changes["stamp"]}, default=str))
        else:
            whole = await asyncio.to_thread(_whole_local_list, include_archived)
            await ws.send_text(json.dumps({**kept, "data": _with_fields(whole["rows"], cmd.get("fields")), "append": False,
                                           "has_more": False, "stamp": whole["stamp"]}, default=str))
        first_list_served.set()
        return
    is_first_page = limit is not None and before_ts is None and project_id is None
    page = await asyncio.to_thread(
        functools.partial(build_page_since, since) if isinstance(since, str) and is_first_page else build_sessions_page,
        local_only=local_only,
        include_archived=include_archived,
        limit=limit,
        before_ts=before_ts,
        exclude_ids=[str(x) for x in exclude_ids] if exclude_ids else None,
        project_id=project_id,
    )
    from openprogram.interfaces.server.rbac import limited_access

    if project_id is not None and limited_access(getattr(ws, "scope", None)):
        # Such a caller has to name a project and is told of that one alone, not of the archived ones either.
        active = page["counts"]["projects"].get(project_id, 0)
        page["counts"] = {"active": active, "archived": 0, "projects": {project_id: active}}
    payload: dict = {
        "type": "sessions_list",
        "data": _with_fields(page["rows"], cmd.get("fields")),
        "append": bool(before_ts is not None or project_id is not None),
        "has_more": page["has_more"],
        "next_cursor": page["next_cursor"],
        **_with_counts(page["counts"]),
        "include_archived": include_archived,
        "local_only": local_only,
        "project_id": project_id,
        **page.get("beside", {}),
    }
    if "changed" in payload:
        payload["changed"] = _with_fields(payload["changed"], cmd.get("fields"))
    if cmd.get("request_id") is not None:
        payload["request_id"] = cmd.get("request_id")
    await ws.send_text(json.dumps(payload, default=str))
    first_list_served.set()
