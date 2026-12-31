"""Callers with less than the owner's access, for tests of what they may do."""
from __future__ import annotations

from typing import Any


def limited_authority(role: str = "member", *, workspace_id: str | None = "default", name: str = "",
                      scopes: tuple[str, ...] | None = None) -> dict[str, Any]:
    """The authority of a limited caller with the scopes of ``role``, or with ``scopes``."""
    from openprogram.state.authority import ROLE_DEFAULT_SCOPES

    name = name or role
    return {
        "speaker_kind": "oauth_client",
        "speaker_id": name,
        "speaker_display": name,
        "principal_id": f"user/{name}",
        "authority_tier": "paired",
        "interaction": "api",
        "role": role,
        "scopes": sorted(ROLE_DEFAULT_SCOPES[role]) if scopes is None else list(scopes),
        "workspace_id": workspace_id,
        "org_id": None,
    }


class LimitedCallers:
    """``app`` behind ``guarded`` (its owner middleware), with bearer tokens for limited callers.

    A request with a token of ``callers`` reaches ``app`` with that authority,
    as one the middleware let through; every other request goes to ``guarded``.
    """

    def __init__(self, app: Any, guarded: Any, callers: dict[str, dict[str, Any]]) -> None:
        self.app = app
        self.guarded = guarded
        self.callers = callers

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        bearer = dict(scope.get("headers") or ()).get(b"authorization", b"").decode("latin-1")
        authority = self.callers.get(bearer.removeprefix("Bearer "))
        if authority is None:
            await self.guarded(scope, receive, send)
            return
        from openprogram.interfaces.server.rbac import request_usage_scope

        scope.setdefault("state", {})["authority"] = authority
        with request_usage_scope(scope):
            await self.app(scope, receive, send)


class CallerTokens:
    """Issues and revokes bearer tokens of limited callers for as long as ``monkeypatch`` lasts.

    The owner middleware takes them where it takes those of the clients that
    signed in over OAuth, so every later check runs as it does in the server.
    """

    def __init__(self, monkeypatch: Any) -> None:
        from openprogram.state.protocols import oauth21

        self._callers: dict[str, dict[str, Any] | None] = {}
        monkeypatch.setattr(oauth21, "get_oauth21_store", lambda: self)

    def verify_access_token(self, token: str, *, expected_resource: str | None = None) -> dict[str, Any] | None:
        """What the middleware asks the store of the OAuth clients."""
        return self._callers.get(token)

    def issue(self, name: str = "caller", *, role: str = "member", scopes: tuple[str, ...] | None = None,
              workspace_id: str | None = "default") -> str:
        """A token of ``name`` with the scopes of ``role``, or with ``scopes``."""
        token = f"op_mcp_at_{name}{len(self._callers)}"
        self._callers[token] = limited_authority(role, name=name, scopes=scopes, workspace_id=workspace_id)
        return token

    def authority(self, token: str) -> dict[str, Any] | None:
        """What the middleware records of the caller with ``token``."""
        return self._callers[token]

    def revoke(self, token: str) -> None:
        self._callers[token] = None
