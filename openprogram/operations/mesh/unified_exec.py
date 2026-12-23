"""Unified mesh:// URI resolver and cross-computer command/file orchestrator."""
from __future__ import annotations

import shlex
from typing import Any

from openprogram.host.backend.mesh import (
    MeshExecutionBackend,
    MeshTarget,
    format_mesh_uri,
    parse_mesh_uri,
)
from openprogram.operations.mesh.coordinator import MeshCoordinator, MeshCoordinatorError
from openprogram.operations.mesh.remote_ops import dispatch_node_exec, dispatch_node_file_op

_FILE_ACTIONS = frozenset({"read", "write", "list", "stat", "grep", "diff"})


def resolve_mesh_backend(
    uri_or_node: str,
    *,
    project_id: str | None = None,
    coordinator: MeshCoordinator | None = None,
) -> tuple[MeshExecutionBackend, MeshTarget]:
    """Resolve a ``mesh://`` URI or node_id into a configured ``MeshExecutionBackend``."""
    raw = str(uri_or_node or "").strip()
    if raw.startswith("mesh://"):
        target = parse_mesh_uri(raw)
    else:
        pid = str(project_id or "default").strip() or "default"
        target = parse_mesh_uri(format_mesh_uri(raw, pid))

    relay_rpc = coordinator.get_relay_rpc() if coordinator is not None else None
    rpc_hook = relay_rpc.as_sync_hook() if relay_rpc is not None else None
    backend = MeshExecutionBackend(
        target.node_id,
        project_id=target.project_id,
        store=coordinator.store() if coordinator is not None else None,
        rpc_fallback=rpc_hook,
    )
    return backend, target


async def execute_mesh_uri_op(
    coord: MeshCoordinator,
    uri: str,
    *,
    action: str,
    content: str | None = None,
    pattern: str | None = None,
    command: list[str] | str | None = None,
    timeout_s: float = 30.0,
    max_bytes: int = 262_144,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Execute a file or shell command uniformly against ``mesh://<node>/<project>[/<path>]``."""
    target = parse_mesh_uri(uri)
    act = str(action or "").strip().lower()
    if act in _FILE_ACTIONS:
        res = await dispatch_node_file_op(
            coord,
            node_id=target.node_id,
            action=act,
            project_id=target.project_id,
            path=target.rel_path,
            content=content,
            pattern=pattern,
            max_bytes=max_bytes,
        )
    elif act == "exec":
        if isinstance(command, str):
            cmd_str = command.strip()
            if not cmd_str:
                raise ValueError("command must be non-empty")
            if target.rel_path:
                cmd_str = f"cd -- {shlex.quote(target.rel_path)} && {cmd_str}"
            argv = ["/bin/sh", "-lc", cmd_str]
        elif isinstance(command, list) and command:
            raw_argv = [str(c) for c in command]
            if target.rel_path:
                # A Windows computer with only PowerShell reads the folder and
                # the arguments back from this form (``remote_ops._local_argv``).
                argv = ["/bin/sh", "-lc", f"cd -- {shlex.quote(target.rel_path)} && exec {shlex.join(raw_argv)}"]
            else:
                argv = raw_argv
        else:
            raise ValueError("command must be a non-empty string or argv list")
        res = await dispatch_node_exec(
            coord,
            node_id=target.node_id,
            project_id=target.project_id,
            command=argv,
            timeout_s=timeout_s,
            session_id=session_id,
        )
    else:
        raise MeshCoordinatorError(f"unsupported mesh URI action: {action!r}")

    return {
        **res,
        "uri": format_mesh_uri(target.node_id, target.project_id, target.rel_path),
        "node_id": target.node_id,
        "project_id": target.project_id,
        "rel_path": target.rel_path,
    }


__all__ = [
    "execute_mesh_uri_op",
    "resolve_mesh_backend",
]
