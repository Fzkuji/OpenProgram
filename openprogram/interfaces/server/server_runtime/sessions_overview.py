"""The conversations of this and every connected computer, as they are now."""
from __future__ import annotations

import hashlib
import json


def sessions_overview(*, group: str, show: str, limit: int, known: str = "") -> dict:
    """``runtime.conversation.overview`` of the live list, with a ``digest``
    and the ``machines``, each with its connection ``state``.

    A client that repeats the digest it has gets ``{"digest", "unchanged"}``
    while nothing it shows changed, so following the list costs no transfer.
    """
    from openprogram.host import machines
    from openprogram.host.machines.status import state_of
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.project import _projects_snapshot
    from openprogram.interfaces.server.websocket_actions.session.listing import build_sessions_page
    from openprogram.interfaces.server.websocket_actions.session.run_state import running_session_ids
    from openprogram.runtime.conversation.overview import overview

    known_machines = [(m, state_of(m)) for m in machines.list_machines()]
    data = overview(
        build_sessions_page(include_archived=False)["rows"],
        _projects_snapshot(None)["projects"] or [],
        [{"id": m.id, "name": m.name, "also": m.also, "status": status} for m, status in known_machines],
        set(running_session_ids(_s)),
        group=group, show=show, limit=limit,
    )
    data["machines"] = [{"id": m.id, **status} for m, status in known_machines]
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return {"digest": digest, "unchanged": True} if known == digest else {"digest": digest, **data}
