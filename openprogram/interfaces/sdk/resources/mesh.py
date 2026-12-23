"""The mesh of paired computers."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.sdk.resources._base import Resource, _quote


class AsyncMeshPeers(Resource):
    """Paired computers."""

    async def list(self) -> list[dict[str, Any]]:
        """List paired computers in the mesh with status & permissions."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/peers")
        return list(res["peers"]) if isinstance(res, dict) and isinstance(res.get("peers"), list) else []

    async def revoke(self, node_id: str, *, reason: str = "") -> dict[str, Any]:
        """Revoke a peer computer across the entire N-node mesh."""
        q = f"?reason={_quote(reason)}" if reason else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/mesh/peers/{_quote(node_id)}{q}")
        return res if isinstance(res, dict) else {}


class AsyncMeshNodes(Resource):
    """Files and commands on a paired computer."""

    async def file_op(
        self,
        node_id: str,
        action: str,
        *,
        project_id: str,
        path: str = "",
        content: str | None = None,
        pattern: str | None = None,
        max_bytes: int = 262_144,
    ) -> dict[str, Any]:
        """Execute a project-confined filesystem operation on any paired computer."""
        body: dict[str, Any] = {
            "project_id": project_id,
            "path": path,
            "max_bytes": int(max_bytes),
        }
        if content is not None:
            body["content"] = content
        if pattern is not None:
            body["pattern"] = pattern
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/nodes/{_quote(node_id)}/files/{_quote(action)}",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def exec(
        self,
        node_id: str,
        *,
        project_id: str,
        command: list[str],
        timeout_s: float = 30.0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute an audited command inside a registered project on any opt-in mesh node."""
        body: dict[str, Any] = {
            "project_id": project_id,
            "command": list(command),
            "timeout_s": float(timeout_s),
        }
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/nodes/{_quote(node_id)}/exec",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def get_exec_job(self, node_id: str, job_id: str) -> dict[str, Any]:
        """Fetch an audited remote execution job record from a mesh node."""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/mesh/nodes/{_quote(node_id)}/exec/{_quote(job_id)}",
        )
        return res.get("job") if isinstance(res, dict) and isinstance(res.get("job"), dict) else (res if isinstance(res, dict) else {})


class AsyncMeshHandoffs(Resource):
    """Conversations handed from one computer to another."""

    async def create(
        self,
        session_id: str,
        target_node_id: str,
        *,
        include_git_diff: bool = True,
        apply_patch: bool = False,
    ) -> dict[str, Any]:
        """Atomically transfer a session and optional git patch to another computer in the mesh."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/sessions/{_quote(session_id)}/handoff",
            body={
                "target_node_id": target_node_id,
                "include_git_diff": bool(include_git_diff),
                "apply_patch": bool(apply_patch),
            },
        )
        return res if isinstance(res, dict) else {}

    async def list(self, *, session_id: str | None = None) -> list[dict[str, Any]]:
        """List recorded session handoffs across the mesh."""
        q = f"?session_id={_quote(session_id)}" if session_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/handoffs{q}")
        return list(res["handoffs"]) if isinstance(res, dict) and isinstance(res.get("handoffs"), list) else []


class AsyncMeshTerminals(Resource):
    """Terminals on paired computers."""

    async def create(
        self,
        node_id: str,
        project_id: str,
        *,
        command: list[str] | tuple[str, ...] | None = None,
        cols: int = 120,
        rows: int = 32,
    ) -> dict[str, Any]:
        """Spawn a multiplayer live PTY session on local or paired peer *node_id*."""
        import urllib.parse

        body: dict[str, Any] = {"project_id": project_id, "cols": int(cols), "rows": int(rows)}
        if command is not None:
            body["command"] = list(command)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/nodes/{urllib.parse.quote(node_id, safe='')}/pty", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, node_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        """List active/recent multiplayer mesh PTY sessions."""
        import urllib.parse

        qs: dict[str, str] = {}
        if node_id:
            qs["node_id"] = node_id
        if status:
            qs["status"] = status
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/pty{suffix}")
        return list(res["ptys"]) if isinstance(res, dict) and isinstance(res.get("ptys"), list) else []

    async def close(self, pty_id: str) -> dict[str, Any]:
        """Terminate and close a mesh PTY session."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/mesh/pty/{urllib.parse.quote(pty_id, safe='')}")
        return res if isinstance(res, dict) else {}


class AsyncMeshSyncPairs(Resource):
    """Folders kept in sync between computers."""

    async def create(
        self,
        local_project_id: str,
        peer_node_id: str,
        *,
        repo_fingerprint: str = "",
        mode: str = "bidirectional",
        pair_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a continuous Merkle delta workspace sync pair."""
        body: dict[str, Any] = {
            "local_project_id": local_project_id,
            "peer_node_id": peer_node_id,
            "repo_fingerprint": repo_fingerprint,
            "mode": mode,
        }
        if pair_id is not None:
            body["pair_id"] = pair_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/sync/pairs", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, project_id: str | None = None, peer_node_id: str | None = None) -> list[dict[str, Any]]:
        """List configured workspace Merkle sync pairs.

        ``refused_files`` of a pair maps each file that one of its computers
        cannot hold to the reason; ``status`` is then ``incomplete``.
        """
        import urllib.parse

        qs: dict[str, str] = {}
        if project_id:
            qs["project_id"] = project_id
        if peer_node_id:
            qs["peer_node_id"] = peer_node_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/sync/pairs{suffix}")
        return list(res["pairs"]) if isinstance(res, dict) and isinstance(res.get("pairs"), list) else []

    async def reconcile(self, pair_id: str) -> dict[str, Any]:
        """Trigger bidirectional 3-way Merkle reconciliation for *pair_id*."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/sync/pairs/{urllib.parse.quote(pair_id, safe='')}/reconcile", body={})
        return res if isinstance(res, dict) else {}

    async def reconcile_all(self) -> dict[str, Any]:
        """Reconcile all active workspace sync pairs with online mesh peers."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/sync/pairs/reconcile-all", body={})
        return res if isinstance(res, dict) else {}


class AsyncMeshTunnels(Resource):
    """Port tunnels between computers."""

    async def open(
        self,
        target_port: int,
        *,
        target_node_id: str | None = None,
        ttl_s: float = 3600.0,
        protocol: str = "http",
    ) -> dict[str, Any]:
        """Open a signed cross-node loopback port tunnel."""
        body: dict[str, Any] = {
            "target_port": int(target_port),
            "ttl_s": float(ttl_s),
            "protocol": protocol,
        }
        if target_node_id is not None:
            body["target_node_id"] = target_node_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/tunnels", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        """List mesh loopback port tunnels."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/tunnels?active_only={'true' if active_only else 'false'}")
        return list(res["tunnels"]) if isinstance(res, dict) and isinstance(res.get("tunnels"), list) else []

    async def close(self, tunnel_id: str) -> dict[str, Any]:
        """Close an active mesh port tunnel."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/mesh/tunnels/{urllib.parse.quote(tunnel_id, safe='')}")
        return res if isinstance(res, dict) else {}


class AsyncMeshPresence(Resource):
    """Who is looking at a conversation, and who steers it."""

    async def update(
        self,
        session_id: str,
        *,
        node_id: str | None = None,
        device_name: str = "",
        active_file: str | None = None,
        active_pty_id: str | None = None,
        follow_mode: bool = False,
        cursor_line: int | None = None,
    ) -> dict[str, Any]:
        """Publish local device presence and viewport state for *session_id*."""
        import urllib.parse

        body: dict[str, Any] = {
            "device_name": device_name,
            "active_file": active_file,
            "active_pty_id": active_pty_id,
            "follow_mode": bool(follow_mode),
            "cursor_line": cursor_line,
        }
        if node_id is not None:
            body["node_id"] = node_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/presence/{urllib.parse.quote(session_id, safe='')}", body=body)
        return res if isinstance(res, dict) else {}

    async def get(self, session_id: str) -> list[dict[str, Any]]:
        """Fetch active devices following *session_id*."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/presence/{urllib.parse.quote(session_id, safe='')}")
        return list(res["devices"]) if isinstance(res, dict) and isinstance(res.get("devices"), list) else []

    async def lease(
        self,
        session_id: str,
        *,
        action: str = "acquire",
        node_id: str | None = None,
        ttl_s: float = 30.0,
    ) -> dict[str, Any]:
        """Acquire or release optimistic turn-steering lease for *session_id*."""
        import urllib.parse

        body: dict[str, Any] = {"action": action, "ttl_s": float(ttl_s)}
        if node_id is not None:
            body["node_id"] = node_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/mesh/presence/{urllib.parse.quote(session_id, safe='')}/lease", body=body)
        return res if isinstance(res, dict) else {}


class AsyncMeshCompute(Resource):
    """Compute across paired computers: inventory, scheduling and leases."""

    async def get_inventory(self, *, include_stale: bool = False) -> list[dict[str, Any]]:
        """List paired compute nodes, hardware telemetry, active leases & effective capacity."""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/mesh/compute/inventory?include_stale={'true' if include_stale else 'false'}",
        )
        return list(res["nodes"]) if isinstance(res, dict) and isinstance(res.get("nodes"), list) else []

    async def schedule(
        self,
        placement: dict[str, Any],
        *,
        job_id: str | None = None,
        workspace_id: str = "default",
        reserve: bool = True,
    ) -> dict[str, Any]:
        """Evaluate hardware constraints across mesh nodes and optionally reserve a lease."""
        body: dict[str, Any] = {
            "placement": dict(placement),
            "workspace_id": workspace_id,
            "reserve": bool(reserve),
        }
        if job_id is not None:
            body["job_id"] = job_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/compute/schedule", body=body)
        return res if isinstance(res, dict) else {}

    async def heartbeat(self, lease_id: str, *, ttl_s: float = 300.0) -> dict[str, Any]:
        """Extend the TTL of an active mesh compute lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/compute/leases/{urllib.parse.quote(lease_id, safe='')}/heartbeat",
            body={"ttl_s": float(ttl_s)},
        )
        return res if isinstance(res, dict) else {}

    async def release(self, lease_id: str, *, reason: str = "released") -> dict[str, Any]:
        """Release an active mesh compute lease."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mesh/compute/leases/{urllib.parse.quote(lease_id, safe='')}/release",
            body={"reason": reason},
        )
        return res if isinstance(res, dict) else {}

    async def list_leases(
        self,
        *,
        node_id: str | None = None,
        status: str | None = "active",
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List mesh compute leases filtered optionally by node, status, or workspace."""
        import urllib.parse

        params: dict[str, str] = {}
        if node_id is not None:
            params["node_id"] = node_id
        if status is not None:
            params["status"] = status
        if workspace_id is not None:
            params["workspace_id"] = workspace_id
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/compute/leases{qs}")
        return list(res["leases"]) if isinstance(res, dict) and isinstance(res.get("leases"), list) else []

    async def push_telemetry(self, telemetry: dict[str, Any]) -> dict[str, Any]:
        """Push hardware/GPU telemetry snapshot or trigger local probe on the daemon."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/compute/telemetry", body=dict(telemetry))
        return res if isinstance(res, dict) else {}


class AsyncMeshRelays(Resource):
    """Relays that reach computers behind NAT."""

    async def list(self) -> dict[str, Any]:
        """List registered mesh relay servers and connected peer tunnels."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/relays")
        return res if isinstance(res, dict) else {}

    async def register(
        self,
        relay_url: str,
        *,
        relay_id: str | None = None,
        pubkey_b64: str = "",
        region: str = "default",
        rtt_ms: float = 0.0,
        active: bool = True,
    ) -> dict[str, Any]:
        """Register or update a mesh relay server endpoint."""
        body: dict[str, Any] = {
            "relay_url": relay_url,
            "pubkey_b64": pubkey_b64,
            "region": region,
            "rtt_ms": float(rtt_ms),
            "active": bool(active),
        }
        if relay_id is not None:
            body["relay_id"] = relay_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/relays", body=body)
        return res if isinstance(res, dict) else {}


class AsyncMeshInference(Resource):
    """Model servers on paired computers."""

    async def list_nodes(self) -> list[dict[str, Any]]:
        """List eligible zero-cost peer GPU local-LLM inference nodes."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/inference/nodes")
        return list(res["nodes"]) if isinstance(res, dict) and isinstance(res.get("nodes"), list) else []

    async def sync(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
        priority: int = 10,
    ) -> dict[str, Any]:
        """Sync healthy mesh GPU local-LLM endpoints into TenantProviderPoolStore."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/mesh/inference/nodes",
            body={"scope_type": scope_type, "scope_id": scope_id, "priority": int(priority)},
        )
        return res if isinstance(res, dict) else {}


class AsyncMesh(Resource):
    """The mesh of paired computers."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.peers = AsyncMeshPeers(client)
        self.nodes = AsyncMeshNodes(client)
        self.handoffs = AsyncMeshHandoffs(client)
        self.pty = AsyncMeshTerminals(client)
        self.sync_pairs = AsyncMeshSyncPairs(client)
        self.tunnels = AsyncMeshTunnels(client)
        self.presence = AsyncMeshPresence(client)
        self.compute = AsyncMeshCompute(client)
        self.relays = AsyncMeshRelays(client)
        self.inference = AsyncMeshInference(client)

    async def get_status(self) -> dict[str, Any]:
        """Retrieve local node identity, mesh topology & outbox status."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mesh/status")
        return res if isinstance(res, dict) else {}

    async def create_pairing(
        self,
        *,
        label: str | None = None,
        permissions: list[str] | tuple[str, ...] | None = None,
        auto_mesh: bool = True,
    ) -> dict[str, Any]:
        """Mint a single-use mutual pairing code & multi-route link for another computer."""
        body: dict[str, Any] = {"auto_mesh": bool(auto_mesh)}
        if label is not None:
            body["label"] = label
        if permissions is not None:
            body["permissions"] = list(permissions)
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/pairings", body=body)
        return res if isinstance(res, dict) else {}

    async def join(
        self,
        remote_url: str,
        code: str | None = None,
        *,
        local_routes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Symmetrically pair with another computer and transitively join its N-node mesh."""
        body: dict[str, Any] = {"remote_url": remote_url}
        if code is not None:
            body["code"] = code
        if local_routes is not None:
            body["local_routes"] = list(local_routes)
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/join", body=body)
        return res if isinstance(res, dict) else {}

    async def list_projects(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        """List unified projects across all paired computers."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/projects?include_offline={'true' if include_offline else 'false'}")
        return list(res["projects"]) if isinstance(res, dict) and isinstance(res.get("projects"), list) else []

    async def list_sessions(
        self,
        *,
        mesh_project_id: str | None = None,
        include_offline: bool = True,
    ) -> list[dict[str, Any]]:
        """List unified conversations across all paired computers."""
        qs = [f"include_offline={'true' if include_offline else 'false'}"]
        if mesh_project_id is not None:
            qs.append(f"mesh_project_id={_quote(mesh_project_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mesh/sessions?{'&'.join(qs)}")
        return list(res["sessions"]) if isinstance(res, dict) and isinstance(res.get("sessions"), list) else []

    async def send_message(
        self,
        session_id: str,
        content: str,
        *,
        target_node_id: str | None = None,
        mesh_project_id: str | None = None,
        client_msg_id: str | None = None,
        queue_if_offline: bool = True,
    ) -> dict[str, Any]:
        """Send an idempotent message from any computer to any session in the mesh."""
        body: dict[str, Any] = {
            "session_id": session_id,
            "content": content,
            "queue_if_offline": bool(queue_if_offline),
        }
        if target_node_id is not None:
            body["target_node_id"] = target_node_id
        if mesh_project_id is not None:
            body["mesh_project_id"] = mesh_project_id
        if client_msg_id is not None:
            body["client_msg_id"] = client_msg_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/messages", body=body)
        return res if isinstance(res, dict) else {}

    async def put_state(self, namespace: str, key: str, value: Any) -> dict[str, Any]:
        """Write an LWW-CRDT shared state entry replicated across the mesh."""
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/mesh/state/{_quote(namespace)}/{_quote(key)}", body={"value": value})
        return res.get("entry") if isinstance(res, dict) and isinstance(res.get("entry"), dict) else (res if isinstance(res, dict) else {})

    async def search(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        """Search unified projects, sessions & shared memory across all paired computers."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/search", body={"query": query, "limit": int(limit)})
        return res if isinstance(res, dict) else {}

    async def push_clipboard(
        self,
        text: str,
        *,
        workspace_id: str = "default",
        mime_type: str = "text/plain",
    ) -> dict[str, Any]:
        """Broadcast DLP-scrubbed universal clipboard content across paired devices."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/mesh/clipboard",
            body={"text": text, "workspace_id": workspace_id, "mime_type": mime_type},
        )
        return res if isinstance(res, dict) else {}

    async def uri_op(
        self,
        uri: str,
        *,
        action: str,
        content: str | None = None,
        pattern: str | None = None,
        command: list[str] | str | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Run a file or exec operation transparently against a ``mesh://<node>/<project>`` URI."""
        body: dict[str, Any] = {
            "uri": uri,
            "action": action,
            "timeout_s": float(timeout_s),
        }
        if content is not None:
            body["content"] = content
        if pattern is not None:
            body["pattern"] = pattern
        if command is not None:
            body["command"] = command
        connection = await self._connected()
        res = await connection.http("POST", "/api/mesh/uri/op", body=body)
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncMesh", "AsyncMeshCompute", "AsyncMeshHandoffs", "AsyncMeshInference", "AsyncMeshNodes", "AsyncMeshPeers", "AsyncMeshPresence", "AsyncMeshRelays", "AsyncMeshSyncPairs", "AsyncMeshTerminals", "AsyncMeshTunnels"]
