"""Working together: team messages, shared conversations, approvals and visual sessions."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.sdk.resources._base import Resource


class AsyncTeam(Resource):
    """A project's team messages."""

    async def post(
        self,
        project_id: str,
        *,
        sender_id: str,
        body: str,
        recipient_id: str | None = None,
        kind: str = "note",
    ) -> dict:
        """Post a message to a project team coordinator inbox."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(project_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/projects/{encoded}/team/messages",
            body={
                "sender_id": sender_id,
                "body": body,
                "recipient_id": recipient_id,
                "kind": kind,
            },
        )
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        project_id: str,
        *,
        recipient_id: str | None = None,
        after_seq: int = 0,
    ) -> list[dict[str, Any]]:
        """List persistent messages from a project team coordinator."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(project_id, safe="")
        qs = f"?after_seq={max(0, int(after_seq))}"
        if recipient_id is not None:
            qs += f"&recipient_id={urllib.parse.quote(recipient_id, safe='')}"
        res = await connection.http("GET", f"/api/projects/{encoded}/team/messages{qs}")
        return list(res.get("messages") or ()) if isinstance(res, dict) else []


class AsyncCollaborators(Resource):
    """The people a conversation is shared with."""

    async def add(
        self,
        session_id: str,
        *,
        principal_id: str = "",
        role: str = "viewer",
        workspace_id: str | None = None,
        create_invite: bool = False,
        max_uses: int = 1,
        ttl_s: float = 3600.0,
    ) -> dict[str, Any]:
        """Add a session collaborator or mint a share invite."""
        import urllib.parse

        body: dict[str, Any] = {
            "role": role,
            "create_invite": bool(create_invite),
            "max_uses": int(max_uses),
            "ttl_s": float(ttl_s),
        }
        if principal_id:
            body["principal_id"] = principal_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/collaborators",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list(self, session_id: str) -> list[dict[str, Any]]:
        """List active collaborators on a session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/collaborators",
        )
        return list(res["collaborators"]) if isinstance(res, dict) and isinstance(res.get("collaborators"), list) else []

    async def remove(self, session_id: str, principal_id: str) -> dict[str, Any]:
        """Revoke collaborator access and clear any held steering lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/collaborators/{urllib.parse.quote(principal_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}


class AsyncSteering(Resource):
    """Who steers a shared conversation."""

    async def acquire(
        self,
        session_id: str,
        *,
        node_id: str = "local",
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Acquire or renew the session turn-steering fencing lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/steering/acquire",
            body={"node_id": node_id, "ttl_s": float(ttl_s), "force": bool(force)},
        )
        return res if isinstance(res, dict) else {}

    async def release(
        self,
        session_id: str,
        *,
        fencing_token: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Release the session turn-steering lease."""
        import urllib.parse

        body: dict[str, Any] = {"force": bool(force)}
        if fencing_token is not None:
            body["fencing_token"] = int(fencing_token)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/steering/release",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def hand_off(
        self,
        session_id: str,
        to_principal_id: str,
        *,
        to_node_id: str = "local",
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically transfer turn-steering lease to another collaborator/device."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sessions/{urllib.parse.quote(session_id, safe='')}/steering/handoff",
            body={
                "to_principal_id": to_principal_id,
                "to_node_id": to_node_id,
                "ttl_s": float(ttl_s),
                "force": bool(force),
            },
        )
        return res if isinstance(res, dict) else {}


class AsyncApprovals(Resource):
    """Approvals waiting for a decision, and quorums over them."""

    async def list_pending(self, *, session_id: str | None = None, execution_id: str | None = None) -> list[dict[str, Any]]:
        """List open approval waits and escalation state."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if session_id is not None:
            qs["session_id"] = session_id
        if execution_id is not None:
            qs["execution_id"] = execution_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/approvals/pending{suffix}")
        return list(res.get("approvals") or []) if isinstance(res, dict) else []

    async def decide(self, wait_id: str, *, decision: str, scope: str = "once", reason: str = "") -> dict[str, Any]:
        """Approve or deny a pending durable wait."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(wait_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/approvals/{encoded}/decide",
            body={"decision": decision, "scope": scope, "reason": reason},
        )
        return res if isinstance(res, dict) else {}

    async def issue_tokens(self, wait_id: str, *, scope: str = "once", ttl_seconds: float = 600.0) -> dict[str, Any]:
        """Issue single-use signed HMAC callback URLs for an approval wait."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(wait_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/approvals/{encoded}/tokens",
            body={"scope": scope, "ttl_seconds": float(ttl_seconds)},
        )
        return res if isinstance(res, dict) else {}

    async def open_quorum(
        self,
        approval_id: str,
        *,
        session_id: str | None = None,
        execution_id: str | None = None,
        action_summary: str = "",
        required_approvals: int = 2,
        distinct_principals_only: bool = True,
        eligible_roles: list[str] | tuple[str, ...] = ("approver", "owner"),
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Create an M-of-N approval quorum for four-eyes review."""
        import urllib.parse

        body: dict[str, Any] = {
            "action_summary": action_summary,
            "required_approvals": int(required_approvals),
            "distinct_principals_only": bool(distinct_principals_only),
            "eligible_roles": list(eligible_roles),
        }
        if session_id is not None:
            body["session_id"] = session_id
        if execution_id is not None:
            body["execution_id"] = execution_id
        if ttl_s is not None:
            body["ttl_s"] = float(ttl_s)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/approvals/{urllib.parse.quote(approval_id, safe='')}/quorum",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def vote(
        self,
        approval_id: str,
        decision: str,
        *,
        role: str | None = None,
        comment: str = "",
    ) -> dict[str, Any]:
        """Cast an approve or reject vote on a four-eyes approval quorum."""
        import urllib.parse

        body: dict[str, Any] = {"decision": decision, "comment": comment}
        if role is not None:
            body["role"] = role
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/approvals/{urllib.parse.quote(approval_id, safe='')}/vote",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def get_quorum(self, approval_id: str) -> dict[str, Any]:
        """Retrieve current status and votes for an approval quorum."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/approvals/{urllib.parse.quote(approval_id, safe='')}/quorum",
        )
        return res if isinstance(res, dict) else {}


class AsyncVisualSessions(Resource):
    """Browser and desktop sessions an Agent drives and a person can take over."""

    async def create(
        self,
        *,
        host_kind: str = "sandbox",
        sandbox_id: str | None = None,
        node_id: str | None = None,
        mode: str = "cdp_browser",
        profile_volume_id: str | None = None,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a sandbox or mesh-peer visual browser/desktop session."""
        body: dict[str, Any] = {
            "host_kind": host_kind,
            "mode": mode,
            "viewport_width": int(viewport_width),
            "viewport_height": int(viewport_height),
        }
        if sandbox_id is not None:
            body["sandbox_id"] = sandbox_id
        if node_id is not None:
            body["node_id"] = node_id
        if profile_volume_id is not None:
            body["profile_volume_id"] = profile_volume_id
        if initial_url is not None:
            body["initial_url"] = initial_url
        if session_id is not None:
            body["session_id"] = session_id
        if execution_id is not None:
            body["execution_id"] = execution_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/visual-sessions", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        status: str | None = None,
        host_kind: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List workspace visual browser/desktop sessions."""
        import urllib.parse

        params = [f"limit={max(1, int(limit))}"]
        if status:
            params.append(f"status={urllib.parse.quote(status, safe='')}")
        if host_kind:
            params.append(f"host_kind={urllib.parse.quote(host_kind, safe='')}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/visual-sessions?{'&'.join(params)}")
        return list(res["sessions"]) if isinstance(res, dict) and isinstance(res.get("sessions"), list) else []

    async def get(self, visual_id: str) -> dict[str, Any]:
        """Fetch metadata and status for a visual session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}

    async def close(self, visual_id: str) -> dict[str, Any]:
        """Close a visual session and flush any attached encrypted profile volume."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}

    async def act(
        self,
        visual_id: str,
        action: str,
        *,
        args: dict[str, Any] | None = None,
        actor: str = "agent",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a DOM-ref or coordinate action in a visual session."""
        import urllib.parse

        body: dict[str, Any] = {
            "action": action,
            "args": dict(args or {}),
            "actor": actor,
        }
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/action",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def snapshot(
        self,
        visual_id: str,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Capture a taint-classified DOM/a11y snapshot and frame."""
        import urllib.parse

        body: dict[str, Any] = {}
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/snapshot",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def take_over(
        self,
        visual_id: str,
        *,
        action: str = "request",
        reason: str = "Human verification required",
        ttl_s: float = 900.0,
        note: str = "",
        save_profile: bool = True,
        base_url: str = "",
    ) -> dict[str, Any]:
        """Request, claim, complete/handback, or cancel a visual human takeover."""
        import urllib.parse

        body: dict[str, Any] = {
            "action": action,
            "reason": reason,
            "ttl_s": float(ttl_s),
            "note": note,
            "save_profile": bool(save_profile),
            "base_url": base_url,
        }
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/takeover",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_audit(
        self,
        visual_id: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List DLP-scrubbed action & taint audit records for a visual session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/visual-sessions/{urllib.parse.quote(visual_id, safe='')}/audit?limit={max(1, int(limit))}",
        )
        return list(res["audit"]) if isinstance(res, dict) and isinstance(res.get("audit"), list) else []


__all__ = ["AsyncApprovals", "AsyncCollaborators", "AsyncSteering", "AsyncTeam", "AsyncVisualSessions"]
