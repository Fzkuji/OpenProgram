"""Which conversation a command means: its id, a short id, or its title.

A short id is the start of the id's own part (after the last ``_``), at least
four characters and as many more as it takes to name one conversation, archived
ones included. Lists print it and every command that takes a conversation
resolves it, so what is on the screen can be typed back.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any, Iterable

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error

SHORT_MIN = 4


def _core(session_id: str) -> str:
    return (session_id.rpartition("_")[2] or session_id).lower()


def short_ids(session_ids: Iterable[str]) -> dict[str, str]:
    """Each id's shortest form that names it alone among ``session_ids``."""
    ordered = sorted((_core(sid), sid) for sid in set(session_ids))
    found = {}
    for index, (core, sid) in enumerate(ordered):
        size = SHORT_MIN
        for near in (index - 1, index + 1):
            if 0 <= near < len(ordered):
                other = ordered[near][0]
                same = next((i for i, (a, b) in enumerate(zip(core, other)) if a != b), min(len(core), len(other)))
                size = max(size, same + 1)
        # An own part another id begins with, or a very short one, has no short form.
        found[sid] = core[:size] if len(core) >= size else sid
    return found


def _rows() -> list[dict]:
    from openprogram.runtime.context.session_database import default_db

    return [row for row in default_db().list_sessions(limit=None, include_archived=True) if row.get("id")]


def short_id(session_id: str) -> str:
    """The short form of one stored conversation's id."""
    try:
        return short_ids([session_id, *(str(row["id"]) for row in _rows())])[session_id]
    except Exception:  # noqa: BLE001 - an unreadable list: the whole id always works
        return session_id


def title_of(row: dict) -> str:
    return " ".join(str(row.get("title") or row.get("preview") or tr("(untitled)", "（无标题）")).split())


@dataclass
class Found:
    """What a typed target matched: ``session_id``, or why there is none."""

    typed: str
    session_id: str | None = None
    rows: list[dict] = field(default_factory=list)  # more than one match
    known: list[dict] = field(default_factory=list)


def find(typed: str, *, titles: bool = True, partial: bool = False) -> Found:
    """Look ``typed`` up as an id, an exact title, a short id and, with
    ``partial``, a part of one title."""
    from openprogram.runtime.context.session_database import default_db

    wanted = (typed or "").strip()
    if not wanted:
        return Found(typed)
    db = default_db()
    meta = getattr(db, "get_session_meta", None) or db.get_session
    if meta(wanted) is not None:
        return Found(typed, wanted)
    from openprogram.runtime.conversation.peer_agents.addressing import literal_target

    if literal_target(wanted):
        # A missing generated ID must not be redirected to a matching conversation title.
        return Found(typed)
    rows, folded = _rows(), wanted.casefold()
    looks: list[Any] = []
    if titles:
        looks.append(lambda row: str(row.get("title") or "").strip().casefold() == folded)
    if len(wanted) >= SHORT_MIN:
        looks.append(lambda row: _core(str(row["id"])).startswith(folded))
    if partial and titles:
        looks.append(lambda row: not row.get("archived") and folded in title_of(row).casefold())
    for matches in looks:
        hits = [row for row in rows if matches(row)]
        if len(hits) == 1:
            return Found(typed, str(hits[0]["id"]))
        if hits:
            return Found(typed, rows=hits)
    return Found(typed, known=rows)


def full_id(typed: str) -> str:
    """``typed``, or the id its short form stands for."""
    if not isinstance(typed, str) or len(typed) < SHORT_MIN or " " in typed:
        return typed
    head, colon, tip = typed.partition(":")
    try:
        return (find(head, titles=False).session_id or head) + colon + tip
    except Exception:  # noqa: BLE001 - the command itself says what is wrong with the store
        return typed


def _closest(found: Found) -> list[dict]:
    """The conversations most like what was typed: one by id, two by title."""
    from difflib import get_close_matches

    typed = found.typed.strip().casefold()
    by_core = {_core(str(row["id"]))[:max(SHORT_MIN, len(typed))]: row for row in reversed(found.known)}
    by_title = {title_of(row).casefold(): row for row in reversed(found.known) if not row.get("archived")}
    near = [by_core[key] for key in get_close_matches(typed, list(by_core), n=1, cutoff=0.7)]
    near += [by_title[key] for key in get_close_matches(typed, list(by_title), n=2, cutoff=0.6)]
    return list({row["id"]: row for row in near}.values())[:2]


def refuse(found: Found, *, as_json: bool = False) -> int:
    """Say that ``found`` names no conversation (exit 1) or several (exit 2)."""
    from openprogram.state.store.project import project_store

    pen = terminal.style(sys.stderr)
    many = len(found.rows)
    message = (tr(f'"{found.typed}" matches {many} conversations. Use an id:', f"“{found.typed}”匹配 {many} 个对话。请使用 ID：") if many
               else tr(f'No conversation has the id or title "{found.typed}".', f"没有 ID 或标题为“{found.typed}”的对话。"))
    if as_json:
        ids = ", ".join(str(row["id"]) for row in found.rows[:8])
        return emit_error(message.removesuffix(" Use an id:") + (f" Use an id: {ids}" if ids else ""),
                          as_json=True, code=2 if many else 1)
    shown = sorted(found.rows, key=lambda row: -float(row.get("updated_at") or 0))[:8] or _closest(found)
    shorts = short_ids(str(row["id"]) for row in (_rows() if many else found.known))
    lines = [f"{pen.mark('needs_input' if many else 'failed')} {message}"]
    for index, row in enumerate(shown):
        sid = str(row["id"])
        project = project_store.project_for_session(sid)
        place = " · ".join(part for part in (
            project.name if project is not None else "",
            terminal.ago(float(row.get("updated_at") or 0), pen.now) if many and row.get("updated_at") else "") if part)
        near = tr("  Closest: ", "  相近的：  ")
        lead = "  " if many else near if index == 0 else " " * terminal.cells(near)
        title = terminal.clip(title_of(row), max(20, pen.width - 50), pen.ellipsis)
        lines.append(f"{lead}{pen.bold(shorts[sid])}  {title}   {pen.dim(pen.plain(place))}".rstrip())
    if many > len(shown):
        lines.append(pen.dim(tr(f"  {many - len(shown)} more", f"  还有 {many - len(shown)} 个")))
    if not many:
        lines.append(f"  {pen.dim(tr('All of them:', '所有对话：'))} {pen.bold('openprogram sessions list')}")
    print("\n".join(lines), file=sys.stderr)
    return 2 if many else 1


#: The verbs of ``sessions`` by what their target may be: a conversation alone,
#: found by part of its title too where the command only reads, or also a
#: branch, a run or an Agent, which the command itself looks up.
_CONVERSATION = {"show", "rename", "delete", "move", "settings", "archive", "unarchive", "attach", "export", "branches", "update"}
_WIDER = {"send", "read", "watch", "stop", "merge"}
_READS = {"show", "export", "read", "watch"}


def resolve_arguments(args: Any) -> int | None:
    """Put full ids where ``sessions`` arguments name conversations. An exit
    code when one names none, or several; ``None`` to go on."""
    verb = getattr(args, "sessions_verb", None)
    for name in ("from_session", *(("session_id",) if verb == "search" else ())):
        if isinstance(getattr(args, name, None), str):
            setattr(args, name, full_id(getattr(args, name)))
    if isinstance(getattr(args, "peers", None), list):
        args.peers = [full_id(peer) for peer in args.peers]
    name = "target" if hasattr(args, "target") else "session_id"
    typed = getattr(args, name, None)
    if not isinstance(typed, str) or not typed or verb not in _CONVERSATION | _WIDER:
        return None
    if ":" in typed and verb in _WIDER:
        setattr(args, name, full_id(typed))
        return None
    found = find(typed, partial=verb in _READS)
    if found.session_id:
        setattr(args, name, found.session_id)
    elif verb in _CONVERSATION:
        return refuse(found, as_json=bool(getattr(args, "json", False)))
    return None


#: How the Worker and the Agents' own tools say that a target names nothing, or several.
_NAMES_NONE_OR_MANY = ("not found", "no session", "multiple sessions", "no conversation is titled",
                       "several conversations are titled")


def missing(typed: str, error: str, *, as_json: bool = False, partial: bool = False) -> int:
    """The error of a command that looked ``typed`` up itself: the near
    conversations when nothing has that name, else ``error`` as it is."""
    if any(words in error.lower() for words in _NAMES_NONE_OR_MANY):
        found = find(typed, partial=partial)
        if not found.session_id:
            return refuse(found, as_json=as_json)
    return emit_error(said(error), as_json=as_json)
