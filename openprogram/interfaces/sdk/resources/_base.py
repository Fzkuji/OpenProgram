"""What every resource class shares: the client it belongs to and its connection."""
from __future__ import annotations

import urllib.parse
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openprogram.interfaces.sdk.connection import Connection


def _quote(name: str) -> str:
    """``name`` as one path segment."""
    return urllib.parse.quote(name, safe="")


class Resource:
    """One kind of the Worker's resources, reached through a client (``op.sandboxes``)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"

    async def _connected(self) -> "Connection":
        """The client's connection for an HTTP request (see ``AsyncOpenProgram(socket=)``)."""
        return await self._client._http_connection()
