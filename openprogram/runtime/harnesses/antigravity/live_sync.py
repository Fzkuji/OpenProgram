"""Live bidirectional state sync with a running Antigravity App.

Polls only documented, read-only localhost Connect RPCs while Antigravity App is
already running (never launches a closed app):

1. ``LanguageServerService/GetPermissionSettings`` via :func:`client.permission_preset`
   so permission-mode changes made in Antigravity (e.g. ``Turbo`` <-> ``Auto``) broadcast
   ``agent_settings_changed`` to OpenProgram live.
2. ``ConversationService/ListConversations`` via :func:`client.list_annotations` so
   ``pinned`` toggles made in Antigravity App sync inbound into OpenProgram with
   ``synced_pinned`` anti-clobber protection.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from openprogram.runtime.harnesses.antigravity import client
from openprogram.state.store.session.external_import import bring, live
from openprogram.state.store.session.external_import.followed import SPACE, Followed, key as source_key
from openprogram.state.store.session.external_import.model import ANTIGRAVITY

_log = logging.getLogger(__name__)

#: How often a running Antigravity App is polled for live permission and annotation changes.
POLL_SECONDS = 15.0


def sync_once(
    *,
    store: Any = None,
    app_home: Any = None,
    on_session_updated: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> set[str]:
    """Run one non-launching live sync pass against a running Antigravity App.

    Returns the set of OpenProgram ``session_id``s whose row metadata (e.g. ``pinned``)
    changed during this pass.
    """
    if client.hub(app_home) is None:
        return set()

    # 1. Refresh Antigravity's global permission preset (broadcasts agent_settings_changed on change).
    try:
        client.permission_preset(app_home=app_home, refresh=True)
    except Exception:  # noqa: BLE001 - best-effort live sync
        _log.debug("Antigravity live permission preset poll failed", exc_info=True)

    # 2. Reconcile pinned annotations for synced Antigravity App conversations.
    if not live.sync_enabled():
        return set()
    try:
        annotations = client.list_annotations(app_home=app_home)
    except Exception:  # noqa: BLE001 - best-effort live sync
        _log.debug("Antigravity live annotations poll failed", exc_info=True)
        return set()
    if not annotations:
        return set()

    if store is None:
        from openprogram.runtime.context.session_database import default_db
        store = default_db()
    if store is None:
        return set()

    followed = Followed(store)
    changed_sessions: set[str] = set()
    for cid, ann in annotations.items():
        entry = followed.listed(ANTIGRAVITY, cid)
        session_id = str(entry.get("session_id") or "")
        if not session_id or entry.get("gone") or entry.get("deleted"):
            continue
        ext_pinned = bool(ann.get("pinned"))
        if "synced_pinned" in entry and bool(entry.get("synced_pinned")) == ext_pinned:
            continue
        pair = store._open(session_id)
        if pair is None:
            continue
        conv_rec = pair[0]
        updated = False
        try:
            with store._head_file_lock(conv_rec), conv_rec.writing() as w:
                row = store.get_session_meta(session_id)
                if row is None:
                    continue
                now_entry = w.get(SPACE, source_key(ANTIGRAVITY, cid)) or {}
                before_entry = dict(now_entry)
                updated = bring.sync_external_pinned(
                    store, session_id, row, ANTIGRAVITY, cid, ext_pinned, now_entry,
                )
                if now_entry != before_entry:
                    w.put(SPACE, source_key(ANTIGRAVITY, cid), now_entry)
            if updated:
                followed.catalog.update(conv_rec.record)
                changed_sessions.add(session_id)
                if on_session_updated is not None:
                    try:
                        on_session_updated(session_id, {"pinned": ext_pinned})
                    except Exception:  # noqa: BLE001
                        _log.debug("on_session_updated failed for %s", session_id, exc_info=True)
            elif entry.get("synced_pinned") != ext_pinned:
                followed.catalog.update(conv_rec.record)
        except Exception:  # noqa: BLE001
            _log.debug("Antigravity pin sync skipped for %s (%s)", session_id, cid, exc_info=True)
    return changed_sessions
