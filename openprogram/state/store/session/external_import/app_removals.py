"""A conversation archived or deleted in its app is archived here too.

On every full pass of the live loop (``live``) each synced conversation is
checked against what its app shows now. One its app archived, or no longer
has, is archived here: the person's turns here stay, and the conversation
can be taken out of the archive as any other. One the app shows again (taken
out of its archive there) comes back here too, if it was archived here
because of the app; one taken out of the archive here stays out.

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
from pathlib import Path
from typing import Callable, Optional

from .ledger import Ledger

_log = logging.getLogger(__name__)

#: A conversation, by its source id and ledger entry: True gone from its app, False
#: shown there, None not known.
Verdict = Callable[[str, dict], Optional[bool]]

#: The flag a conversation archived here because of its app carries in ``imported_from``.
FLAG = "archived_in_app"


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
        path = entry.get("path")
        if path and not Path(path).exists():
            return True
        return False if source_id in ids else None
    return verdict


def follow(store, ledger_root: Optional[Path], verdicts: dict[str, Optional[Verdict]]) -> bool:
    """Archive here what the apps archived or deleted, and bring back what they show again;
    whether a conversation here changed."""
    verdicts = {agent: v for agent, v in verdicts.items() if v is not None}
    if not verdicts:
        return False
    changed = False
    for key, entry in Ledger(ledger_root).load().entries.items():
        agent, _, source_id = key.partition(":")
        verdict = verdicts.get(agent)
        session_id = entry.get("session_id") if isinstance(entry, dict) else None
        if verdict is None or not session_id:
            continue
        gone = verdict(source_id, entry)
        if gone is None:
            continue
        row = store.get_session(session_id)
        if not row:
            continue
        imported = row.get("imported_from") if isinstance(row.get("imported_from"), dict) else {}
        try:
            if gone and not row.get("archived") and not imported.get(FLAG):
                # (Archived here before and taken out here since: the person's choice stands.)
                store.update_session(session_id, archived=True, imported_from={**imported, FLAG: True})
                changed = True
            elif not gone and row.get("archived") and imported.get(FLAG):
                rest = {k: v for k, v in imported.items() if k != FLAG}
                store.update_session(session_id, archived=False, imported_from=rest)
                changed = True
            elif not gone and imported.get(FLAG):
                # Taken out of the archive here: the app shows it, nothing to follow.
                store.update_session(session_id, imported_from={k: v for k, v in imported.items() if k != FLAG})
        except Exception:  # noqa: BLE001 - tried again on the next full pass
            _log.debug("archive of %s not followed", session_id, exc_info=True)
    return changed

