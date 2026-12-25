"""A test client that reaches an app as the installation's owner.

Most server routes answer only an authenticated owner, so a bare FastAPI app
answers a plain ``TestClient`` with 401. The app is put behind the owner
middleware, as the server does, and the client sends the owner's token.
"""
from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

ORIGIN = "http://127.0.0.1:18100"
OWNER_PRINCIPAL = "owner/install/0123456789abcdef"
#: The ASGI scope of a socket or request the server takes for the owner's.
OWNER_SCOPE = {"state": {"authority": {
    "speaker_kind": "owner", "speaker_id": "owner/local", "speaker_display": "Owner",
    "principal_id": OWNER_PRINCIPAL, "authority_tier": "owner", "interaction": "interactive",
}}}


def owner_client(app: Any, **kwargs: Any) -> TestClient:
    """``TestClient(app, **kwargs)`` that the server takes for the owner."""
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState

    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id=OWNER_PRINCIPAL,
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({ORIGIN}),
    )
    headers = {"Authorization": f"Bearer {state.token}", "Origin": ORIGIN, **kwargs.pop("headers", {})}
    return TestClient(OwnerAuthMiddleware(app, state), base_url=ORIGIN, headers=headers, **kwargs)
