"""A conversation archived or deleted in its app is archived here too.

Once an app's list is read with other conversations or another archive than
before, and on every full pass of the live loop (``live``), each synced
conversation is checked against what its app shows now. One its app archived,
or no longer has, is archived here: the person's turns here stay, and the
conversation can be taken out of the archive as any other. One the app shows
again (taken out of its archive there) comes back here too, if every app of it
had it archived (:data:`FLAG`); one archived here that an app of it still shows
stays archived, and one taken out of the archive here stays out.

What counts as gone differs by app. DeepSeek Harness, Antigravity, Cursor
and Hermes come in only by the sync, so one their app no longer lists is
gone. Claude Code and Codex conversations can also be imported by hand
(``openprogram sessions import``) from transcripts their apps never listed,
so only what the app says counts: archived in it (the Claude app's
``isArchived``, Codex's ``archived`` column), or its transcript deleted. An
app whose listing came back empty is not read as having deleted everything.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional

from .followed import Followed
from .model import ANTIGRAVITY, CLAUDE_CODE, CODEX

_log = logging.getLogger(__name__)

#: A conversation, by its source id and entry (``followed``): True gone from its app, False
#: shown there, None not known.
Verdict = Callable[[str, dict], Optional[bool]]

#: The flag in ``imported_from`` of a conversation that its app has in its archive, or no longer has. One
#: taken out of the archive here has it until its app shows it: the person's choice stands.
FLAG = "archived_in_app"

#: The harnesses whose sessions Settings → Third-Party Harnesses moves to OpenProgram's trash
#: (``models/usage/harnesses/manage``), each with the agent its conversations sync under.
TRASHED_AGENTS = {"claude_code": CLAUDE_CODE, "codex": CODEX, "agy": ANTIGRAVITY}


def trash_root() -> Path:
    """OpenProgram's session trash: ``<state>/trash/sessions/<harness>/<UTC time>-<id>/``."""
    from openprogram.state.paths import get_state_dir
    # The name is ``SESSIONS_DIR`` of ``host.sandbox.recoverable_delete``, which the trash's
    # retention leaves alone.
    return get_state_dir() / "trash" / "sessions"


def in_trash() -> set[str]:
    """The keys (``<agent>:<source id>``) of the sessions in OpenProgram's trash, from
    the folders' names alone."""
    found: set[str] = set()
    root = os.fspath(trash_root())
    try:
        harnesses = os.listdir(root)
    except OSError:
        return found        # asked at every step of a followed reply, and mostly there is none
    for harness in harnesses:
        agent = TRASHED_AGENTS.get(harness)
        try:
            names = os.listdir(os.path.join(root, harness)) if agent else ()
        except OSError:
            continue
        for name in names:
            _stamp, sep, source_id = name.partition("-")
            if sep and source_id:
                found.add(f"{agent}:{source_id}")
    return found


def listed(ids: set[str]) -> Optional[Verdict]:
    """For an app whose conversations come in only by the sync: gone once it lists it no more."""
    if not ids:
        return None
    return lambda source_id, _entry: source_id not in ids


def marked(ids: set[str], archived: set[str]) -> Verdict:
    """For an app whose conversations can be imported by hand: gone when it archived the
    conversation or its transcript is deleted."""
    def verdict(source_id: str, entry: dict) -> Optional[bool]:
        if source_id in archived:
            return True
        # A live listing resolves the current file. The entry can still name
        # yesterday's path, for example after Codex compressed a rollout.
        if source_id in ids:
            return False
        path = entry.get("path")
        if path and not Path(path).exists():
            return True
        return None
    return verdict


#: What the apps a conversation belongs to have still to be told of it: ``archived``, ``title`` and
#: ``pinned`` as they are here, each until every app has it (``runtime/harnesses/archive_sync``).
#: ``updated_at`` stays after that.
TELLS = "external_archive_sync"
CHANGES = ("archived", "title", "pinned")


def untold(row: dict) -> dict[str, Any]:
    """The changes made here that an app of the conversation ``row`` does not have yet."""
    kept = row.get(TELLS)
    if not isinstance(kept, dict):
        return {}
    if "status" in kept:    # as an earlier version kept it, one it gave up on included
        waits = kept["status"] in ("pending", "deferred") and isinstance(kept.get("desired"), bool)
        return {"archived": kept["desired"]} if waits else {}
    return {name: kept[name] for name in CHANGES if name in kept}


def told_since(row: dict, read_at: float) -> bool:
    """Whether an app was told something of the conversation after ``read_at``: what was read of
    the app then can be older than that."""
    kept = row.get(TELLS)
    return isinstance(kept, dict) and float(kept.get("updated_at") or 0) >= read_at


def follow(store, verdicts: dict[str, Optional[Verdict]], read_at: Optional[dict[str, float]] = None) -> set[str]:
    """Archive here what the apps archived or deleted, and bring back what they show again;
    the conversations here that changed. ``read_at``: when each app's list was read."""
    changed: set[str] = set()
    held = in_trash()
    followed = Followed(store)
    # A conversation can hold several of its apps' threads (a branch run in another thread,
    # a turn on another engine). It is gone once every one of them is: judged thread by
    # thread, one archived and one still shown would archive and restore it on every pass.
    shown: dict[str, bool] = {}
    undecided_codex: set[str] = set()
    # Whether a thread of the conversation came in from the app. One whose every thread
    # an engine started here (a turn of OpenProgram's own conversation run on Hermes) is
    # OpenProgram's: that thread going from the app's list archives nothing here.
    from_app: set[str] = set()
    read: dict[str, float] = {}
    for agent, verdict, source_id, entry in (
            (agent, verdict, *known) for agent, verdict in verdicts.items() if verdict is not None for known in followed.all(agent).items()):
        if f"{agent}:{source_id}" in held:
            continue  # archived by its move to the trash, taken out by its restore
        session_id = entry.get("session_id")
        if not session_id or entry.get("deleted"):
            continue
        gone = verdict(source_id, entry)
        if gone is None:
            if agent == CODEX:
                undecided_codex.add(session_id)
            continue
        shown[session_id] = shown.get(session_id, False) or not gone
        read[session_id] = min((read_at or {}).get(agent, float("inf")), read.get(session_id, float("inf")))
        if not entry.get("engine"):
            from_app.add(session_id)
    archived_here = {row["id"] for row in store.list_sessions(limit=None, archived=True)} if shown else set()
    for session_id, still_shown in shown.items():
        gone = not still_shown
        if gone and session_id in undecided_codex:
            continue
        if gone and session_id in archived_here:
            continue    # as it is here: not opened for it
        row = store.get_session_meta(session_id)
        if not row or "archived" in untold(row) or told_since(row, read[session_id]):
            continue
        imported = row.get("imported_from") if isinstance(row.get("imported_from"), dict) else {}
        if gone and session_id not in from_app and not imported.get("agent"):
            continue
        try:
            if gone and not row.get("archived") and not imported.get(FLAG):
                # (Archived here before and taken out here since: the person's choice stands.)
                store.update_session(session_id, archived=True, imported_from={**imported, FLAG: True})
                changed.add(session_id)
            elif not gone and row.get("archived") and imported.get(FLAG):
                rest = {k: v for k, v in imported.items() if k != FLAG}
                store.update_session(session_id, archived=False, imported_from=rest)
                changed.add(session_id)
            elif not gone and imported.get(FLAG):
                # Taken out of the archive here: the app shows it, nothing to follow.
                store.update_session(session_id, imported_from={k: v for k, v in imported.items() if k != FLAG})
        except Exception:  # noqa: BLE001 - tried again on the next full pass
            _log.debug("archive of %s not followed", session_id, exc_info=True)
    return changed

