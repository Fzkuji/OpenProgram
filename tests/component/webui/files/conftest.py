from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture(scope="module")
def web_app() -> Any:
    """The server's app with all its routes, made once for a file: that takes half a second of processor time.

    It keeps no path: every request looks up the state folder and the projects of its test."""
    from openprogram.interfaces.server.owner_auth import OwnerAuthState
    from openprogram.interfaces.server.server import create_app

    return create_app(owner_auth=OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef", bind_host="127.0.0.1", port=18100,
        allowed_origins=()))


@pytest.fixture(scope="module")
def as_owner(web_app: Any) -> dict[str, Any]:
    """How a ``TestClient`` of the app is the owner. Without ``with`` it does no startup work of a server."""
    return {"base_url": "http://127.0.0.1:18100", "headers": {"Authorization": f"Bearer {web_app.state.owner_auth.token}"}}
