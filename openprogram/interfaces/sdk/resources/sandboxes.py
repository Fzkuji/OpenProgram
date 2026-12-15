"""Sandboxes, their warm pool, volumes and images."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.sdk.resources._base import Resource, _quote


class AsyncSandboxWarmPool(Resource):
    """Sandboxes kept started for quick use."""

    async def get_status(self) -> dict[str, Any]:
        """How many sandboxes the warm pool holds started, per profile."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/sandboxes/warm-pool/status")
        return res if isinstance(res, dict) else {}

    async def configure(self, *, profile: str, **kwargs: Any) -> dict[str, Any]:
        """Set how many sandboxes of ``profile`` the warm pool keeps started."""
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            "/api/sandboxes/warm-pool/config",
            body={"profile_key": profile, **kwargs},
        )
        return res if isinstance(res, dict) else {}


class AsyncSandboxVolumes(Resource):
    """Volumes sandboxes mount."""

    async def create(
        self,
        name: str,
        *,
        region: str | None = None,
        max_size_mb: int = 1024,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a persistent named sandbox volume."""
        body: dict[str, Any] = {"name": name, "max_size_mb": int(max_size_mb)}
        if region is not None:
            body["region"] = region
        if metadata is not None:
            body["metadata"] = metadata
        connection = await self._connected()
        res = await connection.http("POST", "/api/sandboxes/volumes", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List persistent sandbox volumes visible to the caller."""
        params: list[str] = []
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if org_id is not None:
            params.append(f"org_id={_quote(org_id)}")
        qs = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/volumes{qs}")
        if isinstance(res, dict) and isinstance(res.get("volumes"), list):
            return [item for item in res["volumes"] if isinstance(item, dict)]
        return []

    async def delete(
        self,
        volume_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Delete a persistent sandbox volume."""
        qs = "?force=true" if force else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/sandboxes/volumes/{_quote(volume_id)}{qs}")
        return res if isinstance(res, dict) else {}

    async def snapshot(
        self,
        volume_id: str,
        *,
        label: str = "",
    ) -> dict[str, Any]:
        """Create a point-in-time tar.gz snapshot of a sandbox volume."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/volumes/{_quote(volume_id)}/snapshots",
            body={"label": label},
        )
        return res if isinstance(res, dict) else {}


class AsyncSandboxImages(Resource):
    """Images sandboxes start from."""

    async def build(
        self,
        name: str,
        spec: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Build or reuse a content-addressed declarative sandbox environment image."""
        body: dict[str, Any] = {"name": name, "spec": dict(spec)}
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/sandbox-images/build",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List content-addressed sandbox environment images visible to the caller."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandbox-images?limit={max(1, int(limit))}")
        return list(res["images"]) if isinstance(res, dict) and isinstance(res.get("images"), list) else []

    async def get(self, image_id: str) -> dict[str, Any]:
        """Fetch a content-addressed sandbox environment image by ID."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandbox-images/{urllib.parse.quote(image_id, safe='')}",
        )
        return dict(res["image"]) if isinstance(res, dict) and isinstance(res.get("image"), dict) else {}

    async def delete(self, image_id: str) -> dict[str, Any]:
        """Delete a sandbox environment image by ID."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/sandbox-images/{urllib.parse.quote(image_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}


class AsyncSandboxes(Resource):
    """Sandboxes: isolated machines that run code."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.warm_pool = AsyncSandboxWarmPool(client)
        self.volumes = AsyncSandboxVolumes(client)
        self.images = AsyncSandboxImages(client)

    async def create(
        self,
        *,
        driver: str = "local_cow",
        workspace_id: str | None = None,
        image: str | None = None,
        memory_mb: int = 512,
        cpus: float = 1.0,
        network_enabled: bool = True,
        allowed_domains: dict[str, str] | list[str] | None = None,
        allowed_ports: list[int] | None = None,
        ttl_s: float = 3600.0,
        metadata: dict[str, Any] | None = None,
        driver_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a managed sandbox via ``POST /api/sandboxes``."""
        body: dict[str, Any] = {
            "driver": driver,
            "memory_mb": int(memory_mb),
            "cpus": float(cpus),
            "network_enabled": bool(network_enabled),
            "ttl_s": float(ttl_s),
        }
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        if image is not None:
            body["image"] = image
        if allowed_domains is not None:
            body["allowed_domains"] = (
                dict(allowed_domains)
                if isinstance(allowed_domains, dict)
                else {str(host): "allow" for host in allowed_domains}
            )
        if allowed_ports is not None:
            body["allowed_ports"] = [int(p) for p in allowed_ports]
        if metadata is not None:
            body["metadata"] = metadata
        if driver_options is not None:
            body["driver_options"] = driver_options
        connection = await self._connected()
        res = await connection.http("POST", "/api/sandboxes", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        """List managed sandboxes via ``GET /api/sandboxes``."""
        params = [f"limit={int(limit)}"]
        if status:
            params.append(f"status={_quote(status)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def get(self, sandbox_id: str) -> dict[str, Any]:
        """Retrieve sandbox metadata via ``GET /api/sandboxes/{sandbox_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/{_quote(sandbox_id)}")
        return res if isinstance(res, dict) else {}

    async def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        timeout_s: float = 30.0,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command inside a sandbox via ``POST /api/sandboxes/{sandbox_id}/exec``."""
        body: dict[str, Any] = {"command": command, "timeout_s": float(timeout_s)}
        if cwd is not None:
            body["cwd"] = cwd
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/exec", body=body)
        return res if isinstance(res, dict) else {}

    async def snapshot(self, sandbox_id: str, *, label: str | None = None) -> dict[str, Any]:
        """Create a CoW snapshot of a sandbox via ``POST /api/sandboxes/{sandbox_id}/snapshot``."""
        body: dict[str, Any] = {}
        if label is not None:
            body["label"] = label
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/snapshot", body=body)
        return res if isinstance(res, dict) else {}

    async def fork(self, sandbox_id: str, *, snapshot_id: str | None = None) -> dict[str, Any]:
        """Fork a sandbox from current state or snapshot via ``POST /api/sandboxes/{sandbox_id}/fork``."""
        body: dict[str, Any] = {}
        if snapshot_id is not None:
            body["snapshot_id"] = snapshot_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/fork", body=body)
        return res if isinstance(res, dict) else {}

    async def list_snapshots(self, sandbox_id: str) -> dict[str, Any]:
        """List CoW snapshots for a sandbox via ``GET /api/sandboxes/{sandbox_id}/snapshots``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/{_quote(sandbox_id)}/snapshots")
        return res if isinstance(res, dict) else {}

    async def check_egress(
        self,
        sandbox_id: str,
        host: str,
        *,
        port: int = 443,
        resolved_ips: list[str] | None = None,
    ) -> dict[str, Any]:
        """Evaluate outbound egress policy for a sandbox via ``POST /api/sandboxes/{sandbox_id}/egress-check``."""
        body: dict[str, Any] = {"host": host, "port": int(port)}
        if resolved_ips is not None:
            body["resolved_ips"] = list(resolved_ips)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/sandboxes/{_quote(sandbox_id)}/egress-check", body=body)
        return res if isinstance(res, dict) else {}

    async def delete(self, sandbox_id: str) -> dict[str, Any]:
        """Delete a sandbox via ``DELETE /api/sandboxes/{sandbox_id}``."""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/sandboxes/{_quote(sandbox_id)}")
        return res if isinstance(res, dict) else {}

    async def write_file(
        self,
        sandbox_id: str,
        path: str,
        content: str,
    ) -> dict[str, Any]:
        """Write ``content`` to ``path`` in sandbox ``sandbox_id``."""
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            f"/api/sandboxes/{_quote(sandbox_id)}/files",
            body={"path": path, "content": content},
        )
        return res if isinstance(res, dict) else {}

    async def read_file(self, sandbox_id: str, path: str) -> dict[str, Any]:
        """The content of ``path`` in sandbox ``sandbox_id``."""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandboxes/{_quote(sandbox_id)}/files?path={_quote(path)}",
        )
        return res if isinstance(res, dict) else {}

    async def list_files(self, sandbox_id: str, *, path: str = ".") -> dict[str, Any]:
        """The entries of folder ``path`` in sandbox ``sandbox_id``."""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandboxes/{_quote(sandbox_id)}/files/list?path={_quote(path)}",
        )
        return res if isinstance(res, dict) else {}

    async def expose_port(
        self,
        sandbox_id: str,
        port: int,
        *,
        ttl_s: float = 3600.0,
        target_host: str = "127.0.0.1",
        target_port: int | None = None,
        label: str = "",
    ) -> dict[str, Any]:
        """Expose a sandbox loopback port and return a signed preview token."""
        body: dict[str, Any] = {
            "port": int(port),
            "ttl_s": float(ttl_s),
            "target_host": target_host,
            "label": label,
        }
        if target_port is not None:
            body["target_port"] = int(target_port)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{_quote(sandbox_id)}/ports",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_ports(self, sandbox_id: str) -> list[dict[str, Any]]:
        """List active exposed preview ports for a sandbox."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/sandboxes/{_quote(sandbox_id)}/ports")
        if isinstance(res, dict) and isinstance(res.get("ports"), list):
            return [item for item in res["ports"] if isinstance(item, dict)]
        return []

    async def revoke_port(self, sandbox_id: str, port: int) -> dict[str, Any]:
        """Revoke an exposed preview port and invalidate its preview tokens."""
        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/sandboxes/{_quote(sandbox_id)}/ports/{int(port)}",
        )
        return res if isinstance(res, dict) else {}

    async def hibernate(
        self,
        sandbox_id: str,
        *,
        execution_id: str | None = None,
        step_index: int | None = None,
        env_state: dict[str, Any] | None = None,
        process_manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hibernate a running sandbox capturing RAM, env, process & CoW FS checkpoint."""
        import urllib.parse

        body: dict[str, Any] = {}
        if execution_id is not None:
            body["execution_id"] = execution_id
        if step_index is not None:
            body["step_index"] = int(step_index)
        if env_state is not None:
            body["env_state"] = dict(env_state)
        if process_manifest is not None:
            body["process_manifest"] = dict(process_manifest)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/hibernate",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def resume(
        self,
        sandbox_id: str,
        *,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Wake a hibernated sandbox restoring its memory & filesystem checkpoint."""
        import urllib.parse

        body: dict[str, Any] = {}
        if checkpoint_id is not None:
            body["checkpoint_id"] = checkpoint_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/resume",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def list_checkpoints(self, sandbox_id: str) -> list[dict[str, Any]]:
        """List durable memory checkpoints captured for *sandbox_id*."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/checkpoints",
        )
        return list(res["checkpoints"]) if isinstance(res, dict) and isinstance(res.get("checkpoints"), list) else []

    async def fork_live(
        self,
        sandbox_id: str,
        *,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Fork a sandbox from a live memory+FS checkpoint preserving env & process state."""
        import urllib.parse

        body: dict[str, Any] = {}
        if checkpoint_id is not None:
            body["checkpoint_id"] = checkpoint_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/fork-live",
            body=body,
        )
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncSandboxImages", "AsyncSandboxVolumes", "AsyncSandboxWarmPool", "AsyncSandboxes"]
