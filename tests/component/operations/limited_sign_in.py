"""Sign in as a caller who is not the owner: a client of the MCP sign-in with a few scopes in one workspace.

A real token opens only the MCP and A2A paths. Here it opens the path under test, since the routes check the
scopes and the workspace of their caller themselves."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from openprogram.state.protocols import oauth21


@pytest.fixture
def limited_sign_in(monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict[str, str]]:
    """``limited_sign_in("chat:read", workspace_id="ws-a")`` gives the headers of a new client."""
    clients: dict[str, dict[str, Any]] = {}

    class Store:
        def verify_access_token(self, token: str, *, expected_resource: str | None = None) -> dict[str, Any] | None:
            return clients.get(token)

    def sign_in(*scopes: str, workspace_id: str = "default", **more: Any) -> dict[str, str]:
        name = f"client-{len(clients) + 1}"
        token = f"op_mcp_at_{name}"
        clients[token] = {
            "speaker_kind": "oauth_client", "speaker_id": name, "speaker_display": f"oauth:{name}",
            "principal_id": f"oauth/{name}", "authority_tier": "paired", "interaction": "api", "role": "paired",
            "scopes": scopes, "workspace_id": workspace_id, "org_id": None, "client_id": name, **more,
        }
        return {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(oauth21, "get_oauth21_store", lambda: Store())
    return sign_in
