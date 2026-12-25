"""Whose authority a request acts with.

A route or a WebSocket action that starts a turn, a job or a tool call takes
the authority of its connection here and hands it down; the layers below know
no connection. A caller inside the process (the scheduler, always-on, the CLI,
ACP) has none and keeps ``local_owner_authority``.
"""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.server.ws_errors import OperationError
from openprogram.runtime.permissions.authority import local_owner_authority, restricted_mesh_peer_authority


def authority_of(scope: Any) -> dict[str, Any]:
    """The authority of the caller behind an ASGI ``scope``, a copy.

    A paired computer without the owner's authority here has its own. One that
    holds it (``serve_mesh_peer(as_owner=True)``) acts as the owner. A
    connection nobody authenticated is refused.
    """
    peer = restricted_mesh_peer_authority()
    if peer is not None:
        return peer
    state = scope.get("state") if isinstance(scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    if not isinstance(authority, dict) or not authority:
        raise OperationError("unauthorized", scope="transport")
    if authority.get("speaker_kind") == "mesh_peer":
        return local_owner_authority()
    return dict(authority)


__all__ = ["authority_of"]
