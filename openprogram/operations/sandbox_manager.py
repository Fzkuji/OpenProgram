"""Durable multi-driver tenant-scoped Sandbox control plane (CoW, Docker, E2B, Firecracker, Remote)."""
from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import hmac
import json
import logging
import math
import os

from openprogram.host._platform.filesystem import (
    PRIVATE_DIRECTORY_MODE,
    O_BINARY,
    directory_close,
    directory_handle,
    directory_read_file,
    filesystem_path,
    is_directory_link,
    is_link_metadata,
    remove_tree,
    replace_file,
    walk,
)
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, AsyncIterator, Callable, Sequence

from openprogram.host._platform.command_shell import host_shell
from openprogram.host._platform.process_ownership import ProcessTreeOwner
from openprogram.host.backend.sandbox_snapshots import (
    LocalCowSandboxDriver,
    PtySessionStream,
    get_sandbox_snapshot_registry,
)
from openprogram.host.sandbox.network_policy import EgressPolicyEvaluator, parse_domains
from openprogram.state import work
from openprogram.state.safeguards.dlp import get_dlp_engine
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_log = logging.getLogger(__name__)

SUPPORTED_DRIVERS = frozenset({"local_cow", "docker", "remote", "e2b", "firecracker"})
_BLOCKED_PREVIEW_PORTS = frozenset({22, 2375, 2376, 5432, 6379, 18100, 18200})

_PERSISTED_DRIVER_OPTION_KEYS = frozenset({
    "base_url",
    "control_url",
    "template",
    "hardened",
    "allow_private",
    "use_warm_pool",
    "internal_network",
    "strict_egress",
    "inject_vault_secrets",
    "zero_secret_credentials",
    "proxy_bind_host",
    "proxy_advertise_host",
    "read_only",
    "tmpfs_mb",
})


def _sanitize_driver_options(driver_options: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only safe non-secret scalar config fields for durable rehydration."""
    if not isinstance(driver_options, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _PERSISTED_DRIVER_OPTION_KEYS:
        if key not in driver_options:
            continue
        val = driver_options[key]
        if isinstance(val, (str, int, float, bool)) or val is None:
            out[key] = val
    return out


def _validate_rel_parts(rel_path: str, *, allow_root: bool = False) -> tuple[list[str], str]:
    """Validate and normalize a sandbox-relative path without touching the filesystem."""
    raw = str(rel_path or "").strip()
    if "\x00" in raw:
        raise ValueError("path must not contain NUL bytes")
    if not raw or raw == ".":
        if not allow_root:
            raise ValueError("path must not be empty")
        return [], "."
    if raw.startswith("/") or raw.startswith("\\") or "\\" in raw:
        raise PermissionError("absolute or backslash paths are forbidden inside sandbox")
    if os.name == "nt" and ":" in raw:
        # ``C:name`` leaves the sandbox and ``name:stream`` hides data beside a file.
        raise PermissionError("drive letters and alternate data streams are forbidden inside sandbox")
    candidate_rel = Path(raw)
    if candidate_rel.is_absolute():
        raise PermissionError("absolute paths are forbidden inside sandbox")
    parts: list[str] = []
    for part in candidate_rel.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise PermissionError("path traversal ('..') is forbidden inside sandbox")
        parts.append(part)
    if not parts:
        if not allow_root:
            raise ValueError("path must not be empty")
        return [], "."
    return parts, "/".join(parts)


def _open_sandbox_dir(workdir: str, dir_parts: Sequence[str], *, create_dirs: bool = False) -> int | str:
    """Walk ``dir_parts`` beneath ``workdir`` using ``O_NOFOLLOW | O_DIRECTORY`` to block symlink races.

    The result names the directory for :func:`_entry` and is closed with
    ``directory_close``. Windows opens no directory by descriptor: there it is
    the directory's path, every part of which is checked to be a directory and
    no link or junction (``filesystem.directory_handle``).
    """
    root = Path(workdir).resolve()
    if os.open not in os.supports_dir_fd:
        current = directory_handle(filesystem_path(root))
        for seg in dir_parts:
            path = filesystem_path(os.path.join(current, seg))
            if create_dirs:
                try:
                    os.mkdir(path)
                except FileExistsError:
                    pass
            try:
                current = directory_handle(path)
            except FileNotFoundError:
                raise
            except OSError as exc:
                raise PermissionError(f"path segment {seg!r} is a link or not a directory") from exc
        return current
    no_follow_dir = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(str(root), no_follow_dir)
    try:
        for seg in dir_parts:
            try:
                next_fd = os.open(seg, no_follow_dir, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create_dirs:
                    raise
                try:
                    os.mkdir(seg, 0o750, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(seg, no_follow_dir, dir_fd=cur_fd)
            except NotADirectoryError as exc:
                raise PermissionError(f"path segment {seg!r} is not a directory") from exc
            except OSError as exc:
                # ELOOP when O_NOFOLLOW hits a symlink
                raise PermissionError(f"symlink traversal rejected for {seg!r}") from exc
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _entry(directory: int | str, name: str) -> tuple[str, dict[str, int]]:
    """``(path, options)`` that name an entry of an open sandbox directory in an ``os`` call."""
    if isinstance(directory, str):
        return filesystem_path(os.path.join(directory, name)), {}
    return name, {"dir_fd": directory}


def _patch_target_beyond_link(workdir: str, names: Sequence[str]) -> str | None:
    """The first of a patch's file names that a link or junction below ``workdir`` leads to."""
    for name in names:
        parent = workdir
        for part in name.replace("\\", "/").split("/")[:-1]:
            parent = os.path.join(parent, part)
            if is_directory_link(filesystem_path(parent)):
                return name
    return None


def _resolve_sandbox_path(workdir: str, rel_path: str, *, allow_root: bool = False) -> tuple[Path, str]:
    """Validate and resolve a sandbox-relative path preventing traversal or symlink escapes."""
    parts, clean_rel = _validate_rel_parts(rel_path, allow_root=allow_root)
    root = Path(workdir).resolve()
    if not parts:
        return root, "."
    cur = root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise PermissionError(f"symlink inside sandbox rejected: {part!r}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise PermissionError("resolved path escapes sandbox workdir")
    return resolved, clean_rel


#: What a Windows program needs to start, load its libraries and open a
#: socket. None of it names the user.
_WINDOWS_SYSTEM_VARIABLES = (
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "OS",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)


def _interactive_shell() -> list[str]:
    """The shell an interactive session opens when the caller names no command."""
    if os.name != "nt":
        return [os.environ.get("SHELL") or "/bin/sh"]
    # SHELL is an MSYS path there (``/usr/bin/bash``) when it is set at all.
    return host_shell().interactive_argv()


def _os_sandbox_runnable() -> bool:
    """Best-effort cached check whether local OS network confinement can run."""
    if sys.platform == "darwin":
        if not os.path.exists("/usr/bin/sandbox-exec"):
            return False
        try:
            proc = subprocess.run(
                ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    if sys.platform.startswith("linux"):
        try:
            from openprogram.host.sandbox import is_available

            return is_available()
        except Exception:
            return False
    return False


_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create managed_sandboxes table",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS managed_sandboxes (
                sandbox_id TEXT PRIMARY KEY,
                driver TEXT NOT NULL,
                status TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                org_id TEXT,
                workdir TEXT,
                image TEXT,
                memory_mb INTEGER NOT NULL,
                cpus REAL NOT NULL,
                network_enabled INTEGER NOT NULL,
                allowed_domains_json TEXT,
                allowed_ports_json TEXT,
                parent_sandbox_id TEXT,
                parent_snapshot_id TEXT,
                backend_ref TEXT,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                deleted_at REAL,
                metadata_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_managed_sandboxes_ws_created
                ON managed_sandboxes(workspace_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_managed_sandboxes_status_exp
                ON managed_sandboxes(status, expires_at);
        """,
    ),
    SchemaMigration(
        version=2,
        description="add driver_options_json column for cross-restart driver rehydration",
        sql_sqlite="ALTER TABLE managed_sandboxes ADD COLUMN driver_options_json TEXT;",
    ),
    SchemaMigration(
        version=3,
        description="add volumes_json column for attached named volumes",
        sql_sqlite="ALTER TABLE managed_sandboxes ADD COLUMN volumes_json TEXT;",
        sql_postgres="ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS volumes_json TEXT;",
    ),
    SchemaMigration(
        version=4,
        description="add exposed_ports_json column for preview port proxy bindings",
        sql_sqlite="ALTER TABLE managed_sandboxes ADD COLUMN exposed_ports_json TEXT;",
        sql_postgres="ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS exposed_ports_json TEXT;",
    ),
    SchemaMigration(
        version=5,
        description="add gpu_spec_json column for GPU allocation metadata",
        sql_sqlite="ALTER TABLE managed_sandboxes ADD COLUMN gpu_spec_json TEXT;",
        sql_postgres="ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS gpu_spec_json TEXT;",
    ),
    SchemaMigration(
        version=6,
        description="add region column for multi-region & data residency placement",
        sql_sqlite="ALTER TABLE managed_sandboxes ADD COLUMN region TEXT;",
        sql_postgres="ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS region TEXT;",
    ),
    SchemaMigration(
        version=7,
        description="add Wave 21C idle hibernation, checkpoint & declarative image columns",
        sql_sqlite=(
            "ALTER TABLE managed_sandboxes ADD COLUMN idle_hibernate_s REAL;\n"
            "ALTER TABLE managed_sandboxes ADD COLUMN last_activity_at REAL;\n"
            "ALTER TABLE managed_sandboxes ADD COLUMN active_checkpoint_id TEXT;\n"
            "ALTER TABLE managed_sandboxes ADD COLUMN image_id TEXT;"
        ),
        sql_postgres=(
            "ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS idle_hibernate_s DOUBLE PRECISION;\n"
            "ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS last_activity_at DOUBLE PRECISION;\n"
            "ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS active_checkpoint_id TEXT;\n"
            "ALTER TABLE managed_sandboxes ADD COLUMN IF NOT EXISTS image_id TEXT;"
        ),
    ),
)


def _row_to_sandbox_dict(row: Any) -> dict[str, Any]:
    dom_raw = row["allowed_domains_json"]
    ports_raw = row["allowed_ports_json"]
    meta_raw = row["metadata_json"]
    drv_opts_raw = row.get("driver_options_json")
    vol_raw = row.get("volumes_json")
    exp_raw = row.get("exposed_ports_json")
    gpu_raw = row.get("gpu_spec_json")
    reg_raw = row.get("region")
    idle_raw = row.get("idle_hibernate_s")
    last_act_raw = row.get("last_activity_at")
    ckpt_raw = row.get("active_checkpoint_id")
    img_id_raw = row.get("image_id")
    out: dict[str, Any] = {
        "sandbox_id": str(row["sandbox_id"]),
        "driver": str(row["driver"]),
        "status": str(row["status"]),
        "workspace_id": str(row["workspace_id"]),
        "org_id": str(row["org_id"]) if row["org_id"] is not None else None,
        "workdir": str(row["workdir"]) if row["workdir"] else None,
        "image": str(row["image"]) if row["image"] else None,
        "memory_mb": int(row["memory_mb"]),
        "cpus": float(row["cpus"]),
        "network_enabled": bool(row["network_enabled"]),
        "allowed_domains": json.loads(str(dom_raw)) if dom_raw else None,
        "allowed_ports": json.loads(str(ports_raw)) if ports_raw is not None else [80, 443],
        "parent_sandbox_id": str(row["parent_sandbox_id"]) if row["parent_sandbox_id"] else None,
        "parent_snapshot_id": str(row["parent_snapshot_id"]) if row["parent_snapshot_id"] else None,
        "backend_ref": str(row["backend_ref"]) if row["backend_ref"] else None,
        "created_at": float(row["created_at"]),
        "expires_at": float(row["expires_at"]),
        "deleted_at": float(row["deleted_at"]) if row["deleted_at"] is not None else None,
        "metadata": json.loads(str(meta_raw)) if meta_raw else {},
        "driver_options": json.loads(str(drv_opts_raw)) if drv_opts_raw else {},
        "volumes": json.loads(str(vol_raw)) if vol_raw else [],
        "exposed_ports": json.loads(str(exp_raw)) if exp_raw else [],
        "gpu_spec": json.loads(str(gpu_raw)) if gpu_raw else None,
        "region": str(reg_raw) if reg_raw else None,
        "idle_hibernate_s": float(idle_raw) if idle_raw is not None else None,
        "last_activity_at": float(last_act_raw) if last_act_raw is not None else float(row["created_at"]),
        "active_checkpoint_id": str(ckpt_raw) if ckpt_raw else None,
        "image_id": str(img_id_raw) if img_id_raw else None,
    }
    return out


class SandboxManager:
    """Thread-safe durable lifecycle manager across local CoW, Docker, E2B, Firecracker, and Remote sandboxes."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        root_dir: Path | str | None = None,
        store: RelationalStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        from openprogram.state.paths import get_state_dir

        base = Path(root_dir) if root_dir is not None else (get_state_dir() / "sandboxes")
        self._root_dir = base
        self._workspaces_dir = base / "workspaces"
        self._snapshots_dir = base / "snapshots"
        self._workspaces_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        self._snapshots_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)

        resolved_db = Path(db_path) if db_path is not None else (base / "sandboxes.sqlite")
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._store = store or open_relational_store("sandbox_manager", resolved_db)
        self._store.apply_migrations("sandbox_manager", _MIGRATIONS)
        self._drivers: dict[str, Any] = {}
        self._evaluators: dict[str, EgressPolicyEvaluator] = {}
        self._proxies: dict[str, Any] = {}
        self._credential_tables: dict[str, Any] = {}
        self._lifecycle_locks: dict[str, threading.Lock] = {}
        self._preview_secret: bytes | None = None

    def _get_lifecycle_lock(self, sandbox_id: str) -> threading.Lock:
        with self._lock:
            lk = self._lifecycle_locks.get(sandbox_id)
            if lk is None:
                lk = threading.Lock()
                self._lifecycle_locks[sandbox_id] = lk
            return lk

    def _preview_signing_secret(self) -> bytes:
        env_sec = os.environ.get("OPENPROGRAM_PREVIEW_SIGNING_SECRET", "").strip()
        if env_sec:
            return hashlib.sha256(env_sec.encode("utf-8")).digest()
        with self._lock:
            if self._preview_secret is not None:
                return self._preview_secret
            key_path = self._root_dir / ".preview_hmac.key"
            if key_path.is_file():
                try:
                    raw = key_path.read_bytes()
                    if len(raw) >= 16:
                        self._preview_secret = raw[:32]
                        return self._preview_secret
                except OSError:
                    pass
            key_bytes = secrets.token_bytes(32)
            key_path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            o_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            try:
                fd = os.open(key_path, o_flags, 0o600)
                with os.fdopen(fd, "wb") as fobj:
                    fobj.write(key_bytes)
                self._preview_secret = key_bytes
                return key_bytes
            except FileExistsError:
                raw = key_path.read_bytes()
                if len(raw) >= 16:
                    self._preview_secret = raw[:32]
                    return self._preview_secret
                self._preview_secret = key_bytes
                return key_bytes

    @staticmethod
    def _resolve_region_for_tenant(
        req_region: str | None,
        *,
        org_id: str | None,
        workspace_id: str,
    ) -> str | None:
        clean_reg = str(req_region).strip().lower() if isinstance(req_region, str) and req_region.strip() else None
        if clean_reg is not None and not re.fullmatch(r"[a-z0-9._-]{1,64}", clean_reg):
            raise ValueError(f"invalid region: {req_region!r}")
        from openprogram.state import org_hierarchy
        from openprogram.state.paths import get_state_dir
        from openprogram.state.relational import configured_relational_dialect

        db_exists = (
            org_hierarchy._DEFAULT_HIERARCHY is not None
            or configured_relational_dialect() == "postgres"
            or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
        )
        if not db_exists:
            return clean_reg
        pol = org_hierarchy.get_org_hierarchy_store().resolve_policy(
            org_id=org_id,
            workspace_id=workspace_id,
        )
        if pol.allowed_regions is not None:
            allowed_low = tuple(str(r).strip().lower() for r in pol.allowed_regions)
            if not allowed_low:
                raise PermissionError("tenant residency policy permits no regions")
            if clean_reg is not None and clean_reg not in allowed_low:
                raise PermissionError(
                    f"data residency policy: requested region {clean_reg!r} is outside allowed_regions {list(allowed_low)}"
                )
        if pol.data_residency_region:
            pinned = pol.data_residency_region.strip().lower()
            if clean_reg is None:
                return pinned
            if clean_reg != pinned:
                raise PermissionError(
                    f"requested region {clean_reg!r} violates data residency policy {pinned!r}"
                )
            return clean_reg
        if pol.allowed_regions is not None and clean_reg is None:
            return str(pol.allowed_regions[0]).strip().lower()
        return clean_reg

    def _build_driver(
        self,
        *,
        driver: str,
        image: str | None,
        memory_mb: int,
        cpus: float,
        network_enabled: bool,
        allowed_domains: dict[str, str] | None,
        workspace_id: str,
        org_id: str | None,
        driver_options: dict[str, Any] | None,
        sandbox_id: str | None = None,
        allowed_ports: tuple[int, ...] = (80, 443),
        evaluator: EgressPolicyEvaluator | None = None,
        extra_mounts: tuple[str, ...] = (),
        volume_mounts: tuple[tuple[str, str, bool], ...] = (),
        gpu_count: int | str | None = None,
        gpu_type: str | None = None,
    ) -> Any:
        opts = dict(driver_options or {})
        if driver == "local_cow":
            return LocalCowSandboxDriver()
        if driver == "docker":
            from openprogram.host.backend.docker import DockerBackend

            container = str(
                opts.get("_internal_container")
                or (f"op-{sandbox_id}" if sandbox_id else f"op-sbx-{secrets.token_hex(6)}")
            )
            zero_secret = bool(opts.get("zero_secret_credentials", False))
            inject_vault = (not zero_secret) and bool(opts.get("inject_vault_secrets", True))
            return DockerBackend(
                image=str(image or opts.get("image") or "ubuntu:24.04"),
                container=container,
                mounts=tuple(extra_mounts or ()),
                volume_mounts=tuple(volume_mounts or ()),
                network=network_enabled,
                memory_mb=memory_mb,
                cpus=cpus,
                allowed_domains=allowed_domains,
                allowed_ports=allowed_ports,
                egress_evaluator=evaluator,
                internal_network=opts.get("internal_network"),
                strict_egress=bool(opts.get("strict_egress", False)),
                workspace_id=workspace_id,
                org_id=org_id,
                hardened=bool(opts.get("hardened", True)),
                use_warm_pool=bool(opts.get("use_warm_pool", True)),
                inject_vault_secrets=inject_vault,
                read_only=bool(opts.get("read_only", False)),
                tmpfs_mb=opts.get("tmpfs_mb"),
                proxy_bind_host=opts.get("proxy_bind_host"),
                proxy_advertise_host=str(opts.get("proxy_advertise_host") or "host.docker.internal"),
                credential_table=self._credential_tables.get(sandbox_id) if sandbox_id else None,
                gpu_count=gpu_count,
                gpu_type=gpu_type,
            )
        if driver == "remote":
            from openprogram.host.backend.remote_sandbox import RemoteSandboxBackend

            base_url = str(opts.get("base_url") or os.environ.get("OPENPROGRAM_REMOTE_SANDBOX_URL") or "").strip()
            if not base_url:
                raise ValueError("remote sandbox driver requires configured base_url")
            return RemoteSandboxBackend(
                base_url=base_url,
                api_key=opts.get("api_key") or os.environ.get("OPENPROGRAM_REMOTE_SANDBOX_API_KEY"),
                sandbox_id=opts.get("sandbox_id"),
                allow_private=bool(opts.get("allow_private", False)),
                transport=opts.get("transport"),
                workspace_id=workspace_id,
                org_id=org_id,
                inject_vault_secrets=bool(opts.get("inject_vault_secrets", False)),
            )
        if driver == "e2b":
            from openprogram.host.backend.cloud_sandboxes import E2BSandboxDriver

            return E2BSandboxDriver(
                base_url=str(opts.get("base_url") or os.environ.get("OPENPROGRAM_E2B_BASE_URL") or "https://api.e2b.dev"),
                api_key=opts.get("api_key") or os.environ.get("OPENPROGRAM_E2B_API_KEY"),
                template=str(image or opts.get("template") or "base"),
                sandbox_id=opts.get("sandbox_id"),
                allow_private=bool(opts.get("allow_private", False)),
                allowed_domains=allowed_domains,
                transport=opts.get("transport"),
            )
        if driver == "firecracker":
            from openprogram.host.backend.cloud_sandboxes import FirecrackerMicroVMDriver

            control_url = str(
                opts.get("control_url") or os.environ.get("OPENPROGRAM_FIRECRACKER_CONTROL_URL") or ""
            ).strip()
            if not control_url:
                raise ValueError("firecracker sandbox driver requires configured control_url")
            return FirecrackerMicroVMDriver(
                control_url=control_url,
                api_key=opts.get("api_key") or os.environ.get("OPENPROGRAM_FIRECRACKER_API_KEY"),
                vm_id=opts.get("vm_id"),
                vcpu_count=max(1, int(round(cpus))),
                mem_size_mib=max(128, int(memory_mb)),
                network_enabled=network_enabled,
                allowed_domains=allowed_domains,
                allow_private=bool(opts.get("allow_private", False)),
                transport=opts.get("transport"),
            )
        raise ValueError(f"unsupported sandbox driver: {driver!r}")

    def _get_or_rehydrate_driver(self, rec: dict[str, Any]) -> Any:
        sid = rec["sandbox_id"]
        with self._lock:
            drv = self._drivers.get(sid)
            if drv is not None:
                return drv
            opts = dict(rec.get("driver_options") or {})
            backend_ref = rec.get("backend_ref")
            driver = rec["driver"]
            if driver == "docker":
                opts["_internal_container"] = backend_ref or f"op-{sid}"
            elif driver in ("remote", "e2b") and backend_ref:
                opts["sandbox_id"] = backend_ref
            elif driver == "firecracker" and backend_ref:
                opts["vm_id"] = backend_ref
            evaluator = self._get_evaluator(rec)
            ports = tuple(int(p) for p in (rec.get("allowed_ports") or (80, 443)))
            gpu_spec = rec.get("gpu_spec") if isinstance(rec.get("gpu_spec"), dict) else {}
            re_vol_mounts: list[tuple[str, str, bool]] = []
            if driver == "docker" and rec.get("volumes"):
                from openprogram.state.sandbox.volumes import get_sandbox_volume_store

                vstore = get_sandbox_volume_store()
                for vatt in rec.get("volumes") or ():
                    if isinstance(vatt, dict) and vatt.get("volume_id") and vatt.get("mount_path"):
                        re_vol_mounts.append((
                            str(vstore.volume_dir(str(vatt["volume_id"]))),
                            str(vatt["mount_path"]),
                            bool(vatt.get("read_only", False)),
                        ))
            drv = self._build_driver(
                driver=driver,
                image=rec.get("image"),
                memory_mb=int(rec["memory_mb"]),
                cpus=float(rec["cpus"]),
                network_enabled=bool(rec["network_enabled"]),
                allowed_domains=rec.get("allowed_domains") if rec["network_enabled"] else {},
                workspace_id=str(rec["workspace_id"]),
                org_id=rec.get("org_id"),
                driver_options=opts,
                sandbox_id=sid,
                allowed_ports=ports,
                evaluator=evaluator,
                volume_mounts=tuple(re_vol_mounts),
                gpu_count=gpu_spec.get("count"),
                gpu_type=gpu_spec.get("type"),
            )
            self._drivers[sid] = drv
            return drv

    def _get_evaluator(self, rec: dict[str, Any]) -> EgressPolicyEvaluator:
        sid = rec["sandbox_id"]
        with self._lock:
            ev = self._evaluators.get(sid)
            if ev is not None:
                return ev
            raw_ports = rec.get("allowed_ports")
            ports = (
                tuple(int(p) for p in raw_ports)
                if raw_ports is not None
                else (80, 443)
            )
            net_on = bool(rec["network_enabled"])
            doms = rec.get("allowed_domains") if net_on else {}
            default_deny = (not net_on) or (doms is not None)
            ev = EgressPolicyEvaluator(
                doms,
                allowed_ports=ports,
                default_deny=default_deny,
                clock=self._clock,
            )
            self._evaluators[sid] = ev
            return ev

    @staticmethod
    def _scrubbed_local_env(workdir: str | None) -> dict[str, str]:
        safe_wd = str(workdir or "")
        env: dict[str, str] = {
            "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
            "LANG": os.environ.get("LANG") or "C.UTF-8",
            "LC_ALL": os.environ.get("LC_ALL") or "C.UTF-8",
            "TERM": os.environ.get("TERM") or "xterm-256color",
        }
        if safe_wd:
            env["HOME"] = safe_wd
            env["TMPDIR"] = safe_wd
            env["PWD"] = safe_wd
        if os.name == "nt":
            env.update((name, os.environ[name]) for name in _WINDOWS_SYSTEM_VARIABLES if os.environ.get(name))
            if safe_wd:
                env.update({"USERPROFILE": safe_wd, "TEMP": safe_wd, "TMP": safe_wd})
        return env

    def create_sandbox(
        self,
        *,
        driver: str = "local_cow",
        workspace_id: str = "default",
        org_id: str | None = None,
        image: str | None = None,
        image_id: str | None = None,
        idle_hibernate_s: float | None = None,
        memory_mb: int = 512,
        cpus: float = 1.0,
        network_enabled: bool = True,
        allowed_domains: dict[str, str] | None = None,
        allowed_ports: tuple[int, ...] | None = (80, 443),
        ttl_s: float = 3600.0,
        metadata: dict[str, Any] | None = None,
        driver_options: dict[str, Any] | None = None,
        backend_override: Any | None = None,
        volumes: Sequence[dict[str, Any]] | None = None,
        gpu_count: int | str | None = None,
        gpu_type: str | None = None,
        region: str | None = None,
        expose_ports: Sequence[int] | None = None,
        allow_local_loopback: bool = True,
    ) -> dict[str, Any]:
        """Provision a durable sandbox instance with strict egress policy, volumes, GPUs & residency."""
        clean_driver = str(driver or "local_cow").strip()
        if clean_driver not in SUPPORTED_DRIVERS:
            raise ValueError(f"unsupported sandbox driver: {clean_driver!r}")
        clean_ws = str(workspace_id or "default").strip() or "default"
        clean_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        eff_region = self._resolve_region_for_tenant(region, org_id=clean_org, workspace_id=clean_ws)
        eff_idle_hibernate_s: float | None = None
        if idle_hibernate_s is not None:
            if (
                isinstance(idle_hibernate_s, bool)
                or not isinstance(idle_hibernate_s, (int, float))
                or not math.isfinite(float(idle_hibernate_s))
                or float(idle_hibernate_s) < 1.0
                or float(idle_hibernate_s) > 86_400.0
            ):
                raise ValueError("idle_hibernate_s must be a finite number between 1.0 and 86400.0")
            eff_idle_hibernate_s = float(idle_hibernate_s)
        clean_image_id = str(image_id).strip() if isinstance(image_id, str) and image_id.strip() else None
        gpu_spec: dict[str, Any] | None = None
        if gpu_count is not None or gpu_type is not None:
            clean_gt = str(gpu_type).strip() if isinstance(gpu_type, str) and gpu_type.strip() else None
            if clean_gt is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", clean_gt):
                raise ValueError(f"invalid gpu_type: {gpu_type!r}")
            if isinstance(gpu_count, str) and gpu_count.strip().lower() == "all":
                eff_gc: int | str = "all"
            elif gpu_count is not None:
                if isinstance(gpu_count, bool) or not isinstance(gpu_count, int) or gpu_count < 0 or gpu_count > 64:
                    raise ValueError("gpu_count must be an integer 0..64 or 'all'")
                eff_gc = gpu_count
            else:
                eff_gc = 1
            gpu_spec = {"count": eff_gc, "type": clean_gt}

        eff_mem = max(128, int(memory_mb))
        eff_cpus = max(0.25, float(cpus))
        if allowed_ports is None:
            eff_ports: tuple[int, ...] = (80, 443)
        elif len(allowed_ports) == 0:
            eff_ports = ()
        else:
            eff_ports = tuple(int(p) for p in allowed_ports if 1 <= int(p) <= 65535)
        eff_domains = allowed_domains if network_enabled else {}
        default_deny = (not network_enabled) or (eff_domains is not None)
        evaluator = EgressPolicyEvaluator(
            eff_domains,
            allowed_ports=eff_ports,
            default_deny=default_deny,
            clock=self._clock,
        )

        sandbox_id = f"sbx-{secrets.token_hex(10)}"
        workdir: str | None = None
        if clean_driver == "local_cow":
            ws_dir = self._workspaces_dir / sandbox_id
            ws_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            workdir = str(ws_dir)

        eff_meta = dict(metadata or {})
        eff_image_name = image
        if clean_image_id is not None:
            from openprogram.host.backend.env_image_builder import get_env_image_builder

            img_builder = get_env_image_builder()
            if clean_driver == "local_cow" and workdir:
                img_rec = img_builder.materialize_image_to_workdir(
                    clean_image_id, workdir, workspace_id=clean_ws
                )
            else:
                img_rec = img_builder.store().get_image(clean_image_id, workspace_id=clean_ws)
                if img_rec is None:
                    raise FileNotFoundError(f"sandbox image {clean_image_id!r} not found")
                if img_rec.get("build_status") != "ready":
                    raise ValueError(f"sandbox image {clean_image_id!r} is not ready")
                img_builder.store().touch_image(clean_image_id)
            img_env = img_builder.store().get_image_runtime_env(clean_image_id, workspace_id=clean_ws)
            if isinstance(img_env, dict) and img_env:
                cur_env = eff_meta.get("restored_env_state") if isinstance(eff_meta.get("restored_env_state"), dict) else {}
                eff_meta["restored_env_state"] = {**img_env, **cur_env}
            if not eff_image_name:
                eff_image_name = str(img_rec.get("spec", {}).get("base") or img_rec.get("name") or "")

        attached_vols: list[dict[str, Any]] = []
        extra_mounts: list[str] = []
        docker_vol_mounts: list[tuple[str, str, bool]] = []
        if volumes:
            from openprogram.state.sandbox.volumes import get_sandbox_volume_store

            vol_store = get_sandbox_volume_store()
            o_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | O_BINARY
            try:
                for raw_v in volumes:
                    if not isinstance(raw_v, dict):
                        raise ValueError("each volume specification must be an object")
                    vid = str(raw_v.get("volume_id") or "").strip()
                    mpath = str(raw_v.get("mount_path") or "").strip()
                    ro = bool(raw_v.get("read_only", False))
                    vol = vol_store.get_volume(vid)
                    if vol is None:
                        raise ValueError(f"unknown volume_id: {vid!r}")
                    if vol.workspace_id != clean_ws:
                        raise PermissionError(f"volume {vid!r} belongs to another workspace")
                    if vol.region and eff_region and vol.region != eff_region:
                        raise ValueError(
                            f"volume {vid!r} region {vol.region!r} mismatches sandbox region {eff_region!r}"
                        )
                    att = vol_store.attach(vid, sandbox_id, mpath, read_only=ro)
                    attached_vols.append(att.to_dict())
                    vdir = vol_store.volume_dir(vid)
                    if clean_driver == "local_cow" and workdir:
                        dst_root, _ = _resolve_sandbox_path(workdir, att.mount_path, allow_root=True)
                        dst_root.mkdir(parents=True, exist_ok=True, mode=0o750)
                        vdir_resolved = vdir.resolve()
                        dst_resolved = dst_root.resolve()
                        for root_dir, _dirs, files in walk(vdir):
                            for fname in files:
                                sp = Path(root_dir) / fname
                                if sp.is_symlink():
                                    continue
                                try:
                                    fd = os.open(sp, o_flags)
                                except OSError:
                                    continue
                                try:
                                    st = os.fstat(fd)
                                    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                                        continue
                                    if not sp.resolve().is_relative_to(vdir_resolved):
                                        continue
                                    rel_sub = sp.relative_to(vdir)
                                    tp = (dst_root / rel_sub).resolve()
                                    if not tp.is_relative_to(dst_resolved):
                                        continue
                                    tp.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
                                    with os.fdopen(fd, "rb") as src_f, tp.open("wb") as dst_f:
                                        fd = -1
                                        shutil.copyfileobj(src_f, dst_f)
                                finally:
                                    if fd >= 0:
                                        os.close(fd)
                    elif clean_driver == "docker":
                        docker_vol_mounts.append((str(vdir), att.mount_path, ro))
            except Exception:
                vol_store.detach_all_for_sandbox(sandbox_id)
                if workdir:
                    remove_tree(workdir, ignore_errors=True)
                raise

        sanitized_opts = _sanitize_driver_options(driver_options)
        try:
            drv = backend_override or self._build_driver(
                driver=clean_driver,
                image=image,
                memory_mb=eff_mem,
                cpus=eff_cpus,
                network_enabled=network_enabled,
                allowed_domains=eff_domains,
                workspace_id=clean_ws,
                org_id=clean_org,
                driver_options=driver_options,
                sandbox_id=sandbox_id,
                allowed_ports=eff_ports,
                evaluator=evaluator,
                extra_mounts=tuple(extra_mounts),
                volume_mounts=tuple(docker_vol_mounts),
                gpu_count=gpu_spec["count"] if gpu_spec else None,
                gpu_type=gpu_spec["type"] if gpu_spec else None,
            )
        except Exception:
            if attached_vols:
                from openprogram.state.sandbox.volumes import get_sandbox_volume_store

                get_sandbox_volume_store().detach_all_for_sandbox(sandbox_id)
            if workdir:
                remove_tree(workdir, ignore_errors=True)
            raise
        backend_ref = str(
            getattr(drv, "sandbox_id", None)
            or getattr(drv, "vm_id", None)
            or getattr(drv, "container", None)
            or workdir
            or ""
        )
        now = float(self._clock())
        expires_at = now + max(10.0, float(ttl_s))

        with self._lock:
            self._drivers[sandbox_id] = drv
            self._evaluators[sandbox_id] = evaluator
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO managed_sandboxes (
                        sandbox_id, driver, status, workspace_id, org_id, workdir, image,
                        memory_mb, cpus, network_enabled, allowed_domains_json, allowed_ports_json,
                        backend_ref, created_at, expires_at, metadata_json, driver_options_json,
                        volumes_json, exposed_ports_json, gpu_spec_json, region,
                        idle_hibernate_s, last_activity_at, image_id
                    ) VALUES (?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sandbox_id,
                        clean_driver,
                        clean_ws,
                        clean_org,
                        workdir,
                        eff_image_name,
                        eff_mem,
                        eff_cpus,
                        1 if network_enabled else 0,
                        json.dumps(eff_domains) if eff_domains is not None else None,
                        json.dumps(list(eff_ports)),
                        backend_ref or None,
                        now,
                        expires_at,
                        json.dumps(eff_meta, ensure_ascii=False),
                        json.dumps(sanitized_opts, ensure_ascii=False),
                        json.dumps(attached_vols, ensure_ascii=False),
                        json.dumps([], ensure_ascii=False),
                        json.dumps(gpu_spec, ensure_ascii=False) if gpu_spec is not None else None,
                        eff_region,
                        eff_idle_hibernate_s,
                        now,
                        clean_image_id,
                    ),
                )
        if expose_ports:
            for ep in expose_ports:
                self.expose_port(
                    sandbox_id,
                    int(ep),
                    workspace_id=clean_ws,
                    allow_local_loopback=allow_local_loopback,
                )
        work.added(work.SANDBOXES)
        rec = self.get_sandbox(sandbox_id, workspace_id=clean_ws)
        assert rec is not None
        return rec

    def get_sandbox(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        row = self._store.fetchone(
            "SELECT * FROM managed_sandboxes WHERE sandbox_id = ?",
            (str(sandbox_id or ""),),
        )
        if row is None:
            return None
        if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
            return None
        return _row_to_sandbox_dict(row)

    def _require_active_sandbox(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        rec = self.get_sandbox(sandbox_id, workspace_id=workspace_id)
        if rec is None or rec["status"] == "deleted":
            raise FileNotFoundError(f"sandbox {sandbox_id!r} not found")
        if float(self._clock()) >= float(rec["expires_at"]):
            self.delete_sandbox(sandbox_id, workspace_id=workspace_id)
            raise ValueError(f"sandbox {sandbox_id!r} has expired")
        return rec

    def list_sandboxes(
        self,
        *,
        workspace_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(500, int(limit)))
        rows = self._store.fetchall(
            f"SELECT * FROM managed_sandboxes {where} ORDER BY created_at DESC LIMIT ?",
            (*params, lim),
        )
        return [_row_to_sandbox_dict(r) for r in rows]

    def next_hibernation(self) -> float | None:
        """When the next ready sandbox has been idle for its limit, if nobody uses it until then."""
        row = self._store.fetchone(
            """
            SELECT MIN(COALESCE(last_activity_at, created_at) + idle_hibernate_s) AS due
            FROM managed_sandboxes
            WHERE status = 'ready' AND idle_hibernate_s > 0 AND expires_at > ?
            """,
            (float(self._clock()),),
        )
        return float(row["due"]) if row is not None and row["due"] is not None else None

    def list_idle_hibernate_candidates(
        self,
        *,
        now: float | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Query only ready sandboxes whose idle_hibernate_s threshold has elapsed."""
        ts = float(self._clock()) if now is None else float(now)
        lim = max(1, min(500, int(limit)))
        rows = self._store.fetchall(
            """
            SELECT * FROM managed_sandboxes
            WHERE status = 'ready'
              AND idle_hibernate_s IS NOT NULL
              AND idle_hibernate_s > 0
              AND expires_at > ?
              AND (? - COALESCE(last_activity_at, created_at)) >= idle_hibernate_s
            ORDER BY last_activity_at ASC
            LIMIT ?
            """,
            (ts, ts, lim),
        )
        return [_row_to_sandbox_dict(r) for r in rows]

    def _resolve_local_cwd(self, rec: dict[str, Any], cwd: str | None) -> str:
        root = Path(str(rec["workdir"])).resolve()
        if not cwd:
            return str(root)
        target = (root / cwd).resolve() if not Path(cwd).is_absolute() else Path(cwd).resolve()
        if target != root and not target.is_relative_to(root):
            raise ValueError("cwd escapes sandbox workspace")
        return str(target)

    def _ensure_local_proxy(self, rec: dict[str, Any]) -> Any:
        sid = rec["sandbox_id"]
        with self._lock:
            existing = self._proxies.get(sid)
            if existing is not None and existing.running:
                return existing
            from openprogram.host.sandbox.network_runner import ManagedEgressProxy

            domains = parse_domains(rec.get("allowed_domains"))
            ports = tuple(int(p) for p in (rec.get("allowed_ports") or (80, 443)))
            proxy = ManagedEgressProxy(
                domains,
                bind_host="127.0.0.1",
                advertise_host="127.0.0.1",
                allowed_ports=ports,
                evaluator=self._get_evaluator(rec),
                credential_table=self._credential_tables.get(sid),
            )
            proxy.start()
            self._proxies[sid] = proxy
            return proxy

    def register_sandbox_credentials(
        self,
        sandbox_id: str,
        bindings: Sequence[dict[str, Any]],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, str]:
        """Bind host-held vault secrets to opaque sandbox placeholders authorized only for declared hosts."""
        from openprogram.host.sandbox.credential_proxy import (
            CredentialBinding,
            CredentialInjectionTable,
        )
        from openprogram.state.secrets.vault import get_secret_vault

        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        ws = str(rec["workspace_id"])

        def _on_exfil(binding: CredentialBinding, host: str) -> None:
            try:
                from openprogram.state.audit_chain import get_audit_chain_store

                get_audit_chain_store().append(
                    category="security",
                    action="credential_exfiltration_blocked",
                    outcome="blocked",
                    actor_principal=f"sandbox:{sandbox_id}",
                    workspace_id=ws,
                    resource=f"{binding.name}@{host}",
                    metadata={"secret_name": binding.name, "host": host},
                )
            except Exception:
                _log.debug("credential exfiltration audit append skipped", exc_info=True)
            try:
                from openprogram.state.safeguards.dlp import get_anomaly_detector

                get_anomaly_detector().record_event(
                    f"sandbox:{sandbox_id}",
                    dlp_hits=100,
                    cost_usd=0.0,
                )
            except Exception:
                _log.debug("credential exfiltration anomaly record skipped", exc_info=True)

        with self._lock:
            table = self._credential_tables.get(sandbox_id)
            if table is None:
                table = CredentialInjectionTable(on_exfiltration_blocked=_on_exfil)
                self._credential_tables[sandbox_id] = table
            vault = None
            for item in bindings:
                if not isinstance(item, dict):
                    continue
                env_name = str(item.get("name") or "").strip()
                allowed_hosts = item.get("allowed_hosts") or ()
                allowed_headers = item.get("allowed_headers") or ()
                explicit_val = item.get("value")
                secret_val: str | None = str(explicit_val) if explicit_val is not None else None
                if not secret_val:
                    sec_name = str(item.get("secret_name") or env_name).strip()
                    if vault is None:
                        vault = get_secret_vault()
                    secret_val = vault.get_secret_value("workspace", ws, sec_name)
                    if not secret_val and rec.get("org_id"):
                        secret_val = vault.get_secret_value("org", str(rec["org_id"]), sec_name)
                if not secret_val:
                    raise ValueError(f"missing secret value for credential binding {env_name!r}")
                table.register(
                    env_name,
                    secret_val,
                    allowed_hosts=list(allowed_hosts),
                    allowed_headers=list(allowed_headers),
                    workspace_id=ws,
                    upgrade_https=bool(item.get("upgrade_https", False)),
                )
            existing_proxy = self._proxies.get(sandbox_id)
            if existing_proxy is not None:
                existing_proxy.credential_table = table
                if getattr(existing_proxy, "_proxy", None) is not None:
                    existing_proxy._proxy.credential_table = table
            active_drv = self._drivers.get(sandbox_id)
            if active_drv is not None:
                if hasattr(active_drv, "credential_table"):
                    active_drv.credential_table = table
                drv_proxy = getattr(active_drv, "_managed_proxy", None)
                if drv_proxy is not None:
                    drv_proxy.credential_table = table
                    if getattr(drv_proxy, "_proxy", None) is not None:
                        drv_proxy._proxy.credential_table = table
            return table.placeholder_env()

    def get_credential_audit(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return bounded metadata audit log of credential proxy injections & blocked exfiltration attempts."""
        self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        with self._lock:
            table = self._credential_tables.get(sandbox_id)
        return table.audit_events() if table is not None else []

    def _prepare_local_exec(
        self,
        rec: dict[str, Any],
        command: str,
        eff_cwd: str,
    ) -> tuple[list[str] | str, bool, dict[str, str], str, list[str]]:
        from openprogram.host.backend.memory_checkpoint import _sanitize_env_state

        env = self._scrubbed_local_env(eff_cwd)
        restored_env = _sanitize_env_state((rec.get("metadata") or {}).get("restored_env_state"))
        if restored_env:
            env.update(restored_env)
        cred_table = self._credential_tables.get(rec["sandbox_id"])
        cred_secrets: list[str] = []
        if cred_table is not None:
            env.update(cred_table.placeholder_env())
            cred_secrets = cred_table.secret_values()
        strict = bool((rec.get("driver_options") or {}).get("strict_egress", False))
        net_on = bool(rec["network_enabled"])
        allowed = rec.get("allowed_domains")
        raw_ports = rec.get("allowed_ports")
        non_default_ports = raw_ports is not None and tuple(int(p) for p in raw_ports) != (80, 443)
        if not net_on:
            if _os_sandbox_runnable():
                from openprogram.host.sandbox import SandboxPolicy, wrap_command

                policy = SandboxPolicy(network=False, writable_roots=(eff_cwd,))
                args, _ = wrap_command(command, eff_cwd, policy)
                return args, False, env, "os_network_none", cred_secrets
            if strict:
                raise PermissionError("strict egress enforcement requires OS sandbox confinement")
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env[k] = "http://127.0.0.1:0"
            env["NO_PROXY"] = ""
            env["no_proxy"] = ""
            return command, True, env, "proxy_env_deny", cred_secrets

        if allowed is not None or strict or non_default_ports or cred_table is not None:
            proxy = self._ensure_local_proxy(rec)
            proxy_url = proxy.proxy_url
            assert proxy_url is not None
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env[k] = proxy_url
            env["NO_PROXY"] = ""
            env["no_proxy"] = ""
            redact = [tok for tok in (proxy.token, proxy_url, *cred_secrets) if tok]
            if sys.platform == "darwin" and _os_sandbox_runnable():
                from openprogram.host.sandbox import SandboxPolicy, _seatbelt_profile

                policy = SandboxPolicy(
                    network=True,
                    network_domains=parse_domains(allowed) if allowed is not None else (),
                    writable_roots=(eff_cwd,),
                )
                profile = _seatbelt_profile(eff_cwd, policy, proxy_port=proxy.port)
                args = ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-c", command]
                return args, False, env, "seatbelt_proxy", redact
            if strict:
                raise PermissionError(
                    "strict egress enforcement for local_cow requires macOS Seatbelt or Docker internal network"
                )
            return command, True, env, "managed_proxy", redact

        return command, True, env, "unrestricted", cred_secrets

    def exec_command(
        self,
        sandbox_id: str,
        command: str,
        *,
        timeout_s: float = 30.0,
        cwd: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Run a command inside the sandbox, auto-waking if hibernated & applying egress/DLP guards."""
        clean_cmd = str(command or "").strip()
        if not clean_cmd:
            raise ValueError("command must not be empty")
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        if rec.get("status") == "hibernated":
            self.resume_sandbox(sandbox_id, workspace_id=workspace_id)
            rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        eff_timeout = max(0.5, min(300.0, float(timeout_s)))

        drv = self._get_or_rehydrate_driver(rec)
        with self._lock:
            cred_table = self._credential_tables.get(sandbox_id)
        redact_tokens: list[str] = list(cred_table.secret_values()) if cred_table is not None else []
        egress_enforcement = "driver_managed"

        if rec["driver"] == "local_cow" and isinstance(drv, (LocalCowSandboxDriver, type(None))):
            eff_cwd = self._resolve_local_cwd(rec, cwd)
            cmd_arg, use_shell, exec_env, egress_enforcement, redact_tokens = self._prepare_local_exec(
                rec, clean_cmd, eff_cwd
            )
            try:
                if os.name == "nt":
                    # The host shell of ``command_shell``, never cmd.exe, and the
                    # whole process tree ends at the timeout.
                    from openprogram.host.backend.local import host_shell_invocation
                    from openprogram.host.backend.process import run_command

                    cmd_arg, use_shell, exec_env = host_shell_invocation(clean_cmd, exec_env)
                    proc = run_command(
                        cmd_arg,
                        tree=ProcessTreeOwner(),
                        shell=use_shell,
                        cwd=eff_cwd,
                        env=exec_env,
                        timeout=eff_timeout,
                    )
                else:
                    proc = subprocess.run(
                        cmd_arg,
                        shell=use_shell,
                        cwd=eff_cwd,
                        env=exec_env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8", errors="replace",
                        timeout=eff_timeout,
                    )
                exit_code = int(proc.returncode)
                stdout = proc.stdout
                stderr = proc.stderr
                timed_out = False
            except subprocess.TimeoutExpired as exc:
                exit_code = -1
                stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
                stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "command timed out")
                timed_out = True
        else:
            if drv is None:
                raise RuntimeError(f"driver instance for {rec['driver']} sandbox {sandbox_id} unavailable")
            if rec["driver"] == "docker":
                has_internal = bool(getattr(drv, "_resolved_internal_network", lambda: None)())
                egress_enforcement = "docker_internal_proxy" if has_internal else "docker_proxy_env"
            res = drv.run(clean_cmd, eff_timeout, cwd=cwd)
            exit_code = int(res.exit_code)
            stdout = str(res.stdout or "")
            stderr = str(res.stderr or "")
            timed_out = bool(res.timed_out)

        for secret_tok in redact_tokens:
            if secret_tok:
                stdout = stdout.replace(secret_tok, "[REDACTED]")
                stderr = stderr.replace(secret_tok, "[REDACTED]")

        dlp_redacted = False
        dlp = get_dlp_engine()
        if dlp.is_active(org_id=rec.get("org_id"), workspace_id=rec["workspace_id"]):
            dec_out = dlp.inspect_text(
                stdout,
                direction="sandbox_stdout",
                org_id=rec.get("org_id"),
                workspace_id=rec["workspace_id"],
                record_audit=True,
            )
            dec_err = dlp.inspect_text(
                stderr,
                direction="sandbox_stderr",
                org_id=rec.get("org_id"),
                workspace_id=rec["workspace_id"],
                record_audit=True,
            )
            if dec_out.matched or dec_err.matched:
                dlp_redacted = True
                stdout = dec_out.sanitized_text
                stderr = dec_err.sanitized_text

        self.touch_activity(sandbox_id)
        return {
            "sandbox_id": sandbox_id,
            "driver": rec["driver"],
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "timed_out": timed_out,
            "dlp_redacted": dlp_redacted,
            "egress_enforcement": egress_enforcement,
        }

    def apply_patch(
        self,
        sandbox_id: str,
        patch: str,
        check: bool,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        """``git apply`` a patch in a local sandbox on Windows; ``check`` only tests it.

        ``None`` where the patch is applied by a command inside the sandbox
        instead: on every other system and with every other driver.
        """
        if os.name != "nt":
            return None
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        if rec["driver"] != "local_cow" or not isinstance(
            self._get_or_rehydrate_driver(rec), (LocalCowSandboxDriver, type(None))
        ):
            return None
        if rec.get("status") == "hibernated":
            self.resume_sandbox(sandbox_id, workspace_id=workspace_id)
            rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        from openprogram.runtime.execution.speculative_agent_executor import git_apply, run_git_apply

        workdir = self._resolve_local_cwd(rec, None)
        # Names in the patch are relative to the sandbox, also below another repository.
        env = {**self._scrubbed_local_env(workdir), "GIT_CEILING_DIRECTORIES": os.path.dirname(workdir)}
        self.touch_activity(sandbox_id)
        # Git takes a junction for a plain directory. The reversed patch lists
        # the old name of a renamed file.
        for direction in ([], ["-R"]):
            listed = run_git_apply(workdir, patch, ["--numstat", "-z", *direction], env=env)
            if listed["exit_code"] != 0:
                return listed
            names = [entry.split("\t", 2)[-1] for entry in listed["stdout"].split("\0") if entry]
            beyond = _patch_target_beyond_link(workdir, names)
            if beyond is not None:
                return {"exit_code": 1, "stdout": "", "stderr": f"error: {beyond}: beyond a link or junction"}
        return git_apply(workdir, patch, check, env=env)

    def write_file(
        self,
        sandbox_id: str,
        rel_path: str,
        content: bytes,
        *,
        workspace_id: str | None = None,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> dict[str, Any]:
        """Write a file inside an active sandbox after strict dir_fd O_NOFOLLOW containment."""
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        data = bytes(content)
        if len(data) > max_bytes:
            raise ValueError(f"file payload exceeds max_bytes ({len(data)} > {max_bytes})")

        parts, clean_rel = _validate_rel_parts(rel_path, allow_root=False)
        drv = self._get_or_rehydrate_driver(rec)
        if rec["driver"] == "local_cow" and isinstance(drv, (LocalCowSandboxDriver, type(None))):
            workdir = str(rec.get("workdir") or "").strip()
            if not workdir:
                raise RuntimeError(f"sandbox {sandbox_id!r} missing workdir")
            parent = _open_sandbox_dir(workdir, parts[:-1], create_dirs=True)
            leaf, at = _entry(parent, parts[-1])
            tmp_name, _ = _entry(parent, f".{parts[-1]}.{secrets.token_hex(4)}.tmp")
            out_fd: int | None = None
            tmp_created = False
            try:
                try:
                    leaf_st = os.lstat(leaf, **at)
                    if is_link_metadata(leaf_st):
                        raise PermissionError("refusing to overwrite symlink in sandbox")
                    if stat.S_ISDIR(leaf_st.st_mode):
                        raise PermissionError("target path is a directory")
                except FileNotFoundError:
                    pass
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | O_BINARY
                out_fd = os.open(tmp_name, flags, 0o600, **at)
                tmp_created = True
                view = memoryview(data)
                written = 0
                while written < len(view):
                    written += os.write(out_fd, view[written:])
                os.close(out_fd)
                out_fd = None
                replace_file(tmp_name, leaf, src_dir_fd=at.get("dir_fd"), dst_dir_fd=at.get("dir_fd"))
                tmp_created = False
            finally:
                if out_fd is not None:
                    os.close(out_fd)
                if tmp_created:
                    try:
                        os.unlink(tmp_name, **at)
                    except OSError:
                        pass
                directory_close(parent)
        else:
            if drv is None or not hasattr(drv, "write_file"):
                raise NotImplementedError(f"driver {rec['driver']} does not support file writes")
            drv.write_file(clean_rel, data)

        return {
            "sandbox_id": sandbox_id,
            "path": clean_rel,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    def read_file(
        self,
        sandbox_id: str,
        rel_path: str,
        *,
        workspace_id: str | None = None,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> dict[str, Any]:
        """Read a sandbox file via dir_fd O_NOFOLLOW|O_NONBLOCK with zero-secret and binary-safe DLP."""
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        parts, clean_rel = _validate_rel_parts(rel_path, allow_root=False)
        drv = self._get_or_rehydrate_driver(rec)
        if rec["driver"] == "local_cow" and isinstance(drv, (LocalCowSandboxDriver, type(None))):
            workdir = str(rec.get("workdir") or "").strip()
            if not workdir:
                raise RuntimeError(f"sandbox {sandbox_id!r} missing workdir")
            parent = _open_sandbox_dir(workdir, parts[:-1], create_dirs=False)
            in_fd: int | None = None
            try:
                open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                try:
                    in_fd = (directory_read_file(parent, parts[-1]) if isinstance(parent, str)
                             else os.open(parts[-1], open_flags, dir_fd=parent))
                except FileNotFoundError as exc:
                    raise FileNotFoundError(f"file {clean_rel!r} not found in sandbox {sandbox_id!r}") from exc
                except OSError as exc:
                    raise PermissionError(f"symlink or non-regular file rejected: {clean_rel!r}") from exc
                st = os.fstat(in_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise PermissionError(f"refusing to read non-regular file (FIFO/device/dir): {clean_rel!r}")
                if st.st_size > max_bytes:
                    raise ValueError(f"file exceeds max_bytes ({st.st_size} > {max_bytes})")
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = os.read(in_fd, min(65536, max_bytes - total + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"file exceeds max_bytes (> {max_bytes})")
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
            finally:
                if in_fd is not None:
                    os.close(in_fd)
                directory_close(parent)
        else:
            if drv is None or not hasattr(drv, "read_file"):
                raise NotImplementedError(f"driver {rec['driver']} does not support file reads")
            raw_bytes = bytes(drv.read_file(clean_rel))
            if len(raw_bytes) > max_bytes:
                raise ValueError(f"file exceeds max_bytes ({len(raw_bytes)} > {max_bytes})")

        credential_redacted = False
        dlp_redacted = False
        with self._lock:
            cred_table = self._credential_tables.get(sandbox_id)
        if cred_table is not None:
            scrubbed_bytes, _carry = cred_table.scrub_response_chunk(raw_bytes, final=True)
            if scrubbed_bytes != raw_bytes:
                credential_redacted = True
                raw_bytes = scrubbed_bytes

        text_out: str | None = None
        try:
            text_out = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text_out = None

        dlp = get_dlp_engine()
        if dlp.is_active(org_id=rec.get("org_id"), workspace_id=rec["workspace_id"]):
            scan_text = text_out if text_out is not None else raw_bytes.decode("utf-8", errors="replace")
            dec = dlp.inspect_text(
                scan_text,
                direction="sandbox_file_read",
                org_id=rec.get("org_id"),
                workspace_id=rec["workspace_id"],
                record_audit=True,
            )
            if dec.blocked or (text_out is None and dec.matched):
                raise PermissionError(dec.reason or "file read blocked by DLP policy")
            if dec.matched:
                dlp_redacted = True
                text_out = dec.sanitized_text
                raw_bytes = text_out.encode("utf-8")

        return {
            "sandbox_id": sandbox_id,
            "path": clean_rel,
            "bytes": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
            "text": text_out,
            "dlp_redacted": dlp_redacted,
            "credential_redacted": credential_redacted,
        }

    def list_files(
        self,
        sandbox_id: str,
        rel_path: str = ".",
        *,
        workspace_id: str | None = None,
        max_entries: int = 500,
    ) -> list[dict[str, Any]]:
        """List files inside an active sandbox directory without following external symlinks."""
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        parts, _clean_rel = _validate_rel_parts(rel_path, allow_root=True)
        if rec["driver"] != "local_cow" or not rec.get("workdir"):
            drv = self._get_or_rehydrate_driver(rec)
            if drv is not None and hasattr(drv, "list_files"):
                return list(drv.list_files(rel_path))[: max(1, int(max_entries))]
            raise NotImplementedError(f"driver {rec['driver']} does not support directory listing")

        directory = _open_sandbox_dir(str(rec["workdir"]), parts, create_dirs=False)
        limit = max(1, min(2000, int(max_entries)))
        entries: list[dict[str, Any]] = []
        prefix = "/".join(parts)
        try:
            for name in sorted(os.listdir(directory)):
                if len(entries) >= limit:
                    break
                entry, at = _entry(directory, name)
                try:
                    st = os.lstat(entry, **at)
                except OSError:
                    continue
                if is_link_metadata(st):
                    continue
                rel = f"{prefix}/{name}" if prefix else name
                is_dir = stat.S_ISDIR(st.st_mode)
                entries.append({
                    "path": rel,
                    "is_dir": is_dir,
                    "bytes": 0 if is_dir else int(st.st_size),
                    "mtime": float(st.st_mtime),
                })
        finally:
            directory_close(directory)
        return entries

    def get_warm_pool_status(self) -> dict[str, Any]:
        """Return Docker warm-pool inventory, acquisition rates, and target counts."""
        from openprogram.host.backend.docker import get_docker_warm_pool

        return get_docker_warm_pool().pool_status()

    def configure_warm_pool(
        self,
        profile_key: str,
        *,
        min_warm: int = 0,
        max_warm: int = 4,
        idle_ttl_s: float = 900.0,
    ) -> dict[str, Any]:
        """Configure demand-driven Docker warm-pool scaling bounds for a profile."""
        from openprogram.host.backend.docker import get_docker_warm_pool

        return get_docker_warm_pool().configure_profile(
            profile_key,
            min_warm=min_warm,
            max_warm=max_warm,
            idle_ttl_s=idle_ttl_s,
        )

    def snapshot_sandbox(
        self,
        sandbox_id: str,
        *,
        label: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Capture an APFS/reflink CoW or cloud VM snapshot and record its lineage."""
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        drv = self._get_or_rehydrate_driver(rec)

        if rec["driver"] == "local_cow" and isinstance(drv, (LocalCowSandboxDriver, type(None))):
            snap_id = f"snap-{secrets.token_hex(8)}"
            snap_dest = self._snapshots_dir / sandbox_id / snap_id
            cow = drv if isinstance(drv, LocalCowSandboxDriver) else LocalCowSandboxDriver()
            return cow.snapshot(
                str(rec["workdir"]),
                snap_dest,
                execution_id=sandbox_id,
                checkpoint_id=label,
                snapshot_id=snap_id,
            )
        if drv is None or not hasattr(drv, "snapshot"):
            raise RuntimeError(f"driver {rec['driver']} does not support snapshots")
        return dict(drv.snapshot(label, execution_id=sandbox_id, checkpoint_id=label))

    def fork_sandbox(
        self,
        sandbox_id: str,
        *,
        snapshot_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Fork a child sandbox from an existing or newly captured snapshot."""
        parent = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        parent_drv = self._get_or_rehydrate_driver(parent)

        child_id = f"sbx-{secrets.token_hex(10)}"
        child_workdir: str | None = None
        child_drv: Any = None
        parent_snap_id = str(snapshot_id or "").strip() or None

        if parent["driver"] == "local_cow" and isinstance(parent_drv, (LocalCowSandboxDriver, type(None))):
            cow = parent_drv if isinstance(parent_drv, LocalCowSandboxDriver) else LocalCowSandboxDriver()
            reg = get_sandbox_snapshot_registry()
            if parent_snap_id is None:
                snap_res = self.snapshot_sandbox(sandbox_id, label="auto-fork", workspace_id=workspace_id)
                parent_snap_id = str(snap_res["snapshot_id"])
            snap_rec = reg.get(parent_snap_id)
            if snap_rec is None or snap_rec.execution_id != sandbox_id or not Path(snap_rec.artifact_ref).is_dir():
                raise FileNotFoundError(f"snapshot {parent_snap_id!r} not found for sandbox {sandbox_id!r}")
            dst = self._workspaces_dir / child_id
            cow.fork(
                snap_rec.artifact_ref,
                dst,
                parent_snapshot_id=parent_snap_id,
                execution_id=child_id,
            )
            child_workdir = str(dst)
            child_drv = cow
        else:
            if parent_drv is None or not hasattr(parent_drv, "fork"):
                raise RuntimeError(f"driver {parent['driver']} does not support forking")
            child_drv = parent_drv.fork(parent_snap_id, execution_id=child_id)
            parent_snap_id = parent_snap_id or getattr(child_drv, "forked_from_snapshot", None)

        backend_ref = str(
            getattr(child_drv, "sandbox_id", None)
            or getattr(child_drv, "vm_id", None)
            or getattr(child_drv, "container", None)
            or child_workdir
            or ""
        )
        now = float(self._clock())
        remaining = max(60.0, float(parent["expires_at"]) - now)
        evaluator = EgressPolicyEvaluator(
            parent.get("allowed_domains"),
            allowed_ports=tuple(int(p) for p in (parent.get("allowed_ports") or (80, 443))),
            default_deny=(not parent["network_enabled"]) or (parent.get("allowed_domains") is not None),
            clock=self._clock,
        )
        with self._lock:
            self._drivers[child_id] = child_drv
            self._evaluators[child_id] = evaluator
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO managed_sandboxes (
                        sandbox_id, driver, status, workspace_id, org_id, workdir, image,
                        memory_mb, cpus, network_enabled, allowed_domains_json, allowed_ports_json,
                        parent_sandbox_id,
                        parent_snapshot_id,
                        backend_ref,
                        created_at,
                        expires_at,
                        metadata_json,
                        driver_options_json,
                        gpu_spec_json,
                        region,
                        idle_hibernate_s,
                        last_activity_at,
                        image_id
                    ) VALUES (?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        child_id,
                        parent["driver"],
                        parent["workspace_id"],
                        parent.get("org_id"),
                        child_workdir,
                        parent.get("image"),
                        parent["memory_mb"],
                        parent["cpus"],
                        1 if parent["network_enabled"] else 0,
                        json.dumps(parent["allowed_domains"]) if parent.get("allowed_domains") is not None else None,
                        json.dumps(parent.get("allowed_ports") or [80, 443]),
                        sandbox_id,
                        parent_snap_id,
                        backend_ref or None,
                        now,
                        now + remaining,
                        json.dumps(parent.get("metadata") or {}, ensure_ascii=False),
                        json.dumps(parent.get("driver_options") or {}, ensure_ascii=False),
                        json.dumps(parent.get("gpu_spec"), ensure_ascii=False) if parent.get("gpu_spec") is not None else None,
                        parent.get("region"),
                        parent.get("idle_hibernate_s"),
                        now,
                        parent.get("image_id"),
                    ),
                )
        work.added(work.SANDBOXES)
        rec = self.get_sandbox(child_id, workspace_id=parent["workspace_id"])
        assert rec is not None
        return rec

    def list_snapshots(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rec = self.get_sandbox(sandbox_id, workspace_id=workspace_id)
        if rec is None:
            raise FileNotFoundError(f"sandbox {sandbox_id!r} not found")
        snaps = get_sandbox_snapshot_registry().list_for_execution(sandbox_id)
        return [
            {
                "snapshot_id": s.snapshot_id,
                "backend_id": s.backend_id,
                "source_ref": s.source_ref,
                "artifact_ref": s.artifact_ref,
                "parent_snapshot_id": s.parent_snapshot_id,
                "execution_id": s.execution_id,
                "checkpoint_id": s.checkpoint_id,
                "created_at": s.created_at,
                "metadata": s.metadata,
            }
            for s in snaps
        ]

    def check_egress(
        self,
        sandbox_id: str,
        host: str,
        *,
        port: int | None = 443,
        resolved_ips: list[str] | tuple[str, ...] | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        evaluator = self._get_evaluator(rec)
        decision = evaluator.evaluate(host, port=port, resolved_ips=resolved_ips)
        return {
            "decision": decision.to_dict(),
            "stats": evaluator.stats(),
        }

    def open_pty_stream(
        self,
        sandbox_id: str,
        *,
        argv: Sequence[str] | None = None,
        cols: int = 120,
        rows: int = 36,
        workspace_id: str | None = None,
    ) -> PtySessionStream:
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        if rec["driver"] != "local_cow" or not rec.get("workdir"):
            raise ValueError(f"interactive local PTY requires local_cow sandbox, got {rec['driver']}")
        cmd_argv = list(argv) if argv else _interactive_shell()
        try:
            _cmd_arg, _use_shell, pty_env, _enf, _red = self._prepare_local_exec(
                rec, "true", rec["workdir"]
            )
        except Exception:
            _log.debug("PTY proxy env preparation skipped for %s", sandbox_id, exc_info=True)
            pty_env = self._scrubbed_local_env(rec["workdir"])
        return PtySessionStream(
            cmd_argv,
            cwd=rec["workdir"],
            env=pty_env,
            inherit_host_env=False,
            cols=cols,
            rows=rows,
        )

    def delete_sandbox(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> bool:
        with self._lock:
            existing = self.get_sandbox(sandbox_id, workspace_id=workspace_id)
            if existing is None or existing["status"] == "deleted":
                return False
            drv = self._drivers.pop(sandbox_id, None)
            proxy = self._proxies.pop(sandbox_id, None)
            self._evaluators.pop(sandbox_id, None)
            self._credential_tables.pop(sandbox_id, None)

        if proxy is not None:
            try:
                proxy.stop()
            except Exception:
                _log.debug("sandbox proxy stop failed for %s", sandbox_id, exc_info=True)
        if drv is None and existing["driver"] in {"docker", "remote", "e2b", "firecracker"} and existing.get("backend_ref"):
            try:
                drv = self._get_or_rehydrate_driver(existing)
                self._drivers.pop(sandbox_id, None)
            except Exception:
                drv = None
        if drv is not None and hasattr(drv, "close"):
            try:
                drv.close()
            except Exception:
                _log.debug("sandbox driver close failed for %s", sandbox_id, exc_info=True)
        if existing.get("volumes"):
            try:
                self.sync_volumes(sandbox_id, workspace_id=workspace_id)
            except Exception:
                _log.warning("volume sync failed before sandbox delete %s", sandbox_id, exc_info=True)
            try:
                from openprogram.state.sandbox.volumes import get_sandbox_volume_store

                get_sandbox_volume_store().detach_all_for_sandbox(sandbox_id)
            except Exception:
                _log.debug("volume detach failed for %s", sandbox_id, exc_info=True)
        if existing.get("workdir"):
            ws_path = Path(str(existing["workdir"])).resolve()
            if ws_path.is_relative_to(self._workspaces_dir.resolve()):
                remove_tree(ws_path, ignore_errors=True)
        snap_dir = self._snapshots_dir / sandbox_id
        if snap_dir.is_dir():
            remove_tree(snap_dir, ignore_errors=True)

        now = float(self._clock())
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE managed_sandboxes SET status = 'deleted', deleted_at = ?, exposed_ports_json = '[]' WHERE sandbox_id = ?",
                (now, sandbox_id),
            )
        return True

    def sync_volumes(self, sandbox_id: str, *, workspace_id: str | None = None) -> int:
        """Persist writable mounted volume contents from local CoW sandbox back to volume store."""
        rec = self.get_sandbox(sandbox_id, workspace_id=workspace_id)
        if rec is None:
            raise FileNotFoundError(f"sandbox {sandbox_id!r} not found")
        vols = list(rec.get("volumes") or ())
        if not vols or rec.get("driver") != "local_cow" or not rec.get("workdir"):
            return 0
        from openprogram.state.sandbox.volumes import get_sandbox_volume_store

        vol_store = get_sandbox_volume_store()
        workdir = str(rec["workdir"])
        synced = 0
        o_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | O_BINARY
        for vatt in vols:
            if not isinstance(vatt, dict) or bool(vatt.get("read_only")):
                continue
            vid = str(vatt.get("volume_id") or "").strip()
            mpath = str(vatt.get("mount_path") or "").strip()
            vol = vol_store.get_volume(vid)
            if vol is None or not mpath:
                continue
            src_root, _ = _resolve_sandbox_path(workdir, mpath, allow_root=True)
            vdir = vol_store.volume_dir(vid)
            vdir.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            limit_bytes = int(vol.max_size_mb) * 1024 * 1024
            staging = vdir.parent / f".{vid}.sync.{secrets.token_hex(6)}"
            backup_dir = vdir.parent / f".{vid}.sync_old.{secrets.token_hex(6)}"
            staging.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            staging_resolved = staging.resolve()
            total_bytes = 0
            try:
                if src_root.is_dir():
                    src_resolved = src_root.resolve()
                    for root_dir, _dirs, files in walk(src_root):
                        for fname in files:
                            fp = Path(root_dir) / fname
                            if fp.is_symlink():
                                continue
                            try:
                                fd = os.open(fp, o_flags)
                            except OSError:
                                continue
                            try:
                                st = os.fstat(fd)
                                if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                                    continue
                                rfp = fp.resolve()
                                if not rfp.is_relative_to(src_resolved):
                                    continue
                                rel = fp.relative_to(src_root)
                                dst = (staging / rel).resolve()
                                if not dst.is_relative_to(staging_resolved):
                                    continue
                                dst.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
                                with os.fdopen(fd, "rb") as src_f, dst.open("wb") as dst_f:
                                    fd = -1
                                    while True:
                                        chunk = src_f.read(65536)
                                        if not chunk:
                                            break
                                        total_bytes += len(chunk)
                                        if total_bytes > limit_bytes:
                                            raise ValueError(
                                                f"volume {vid!r} exceeded max_size_mb={vol.max_size_mb}"
                                            )
                                        dst_f.write(chunk)
                            finally:
                                if fd >= 0:
                                    os.close(fd)
                if vdir.exists():
                    replace_file(vdir, backup_dir)
                replace_file(staging, vdir)
                if backup_dir.exists():
                    remove_tree(backup_dir, ignore_errors=True)
            except Exception:
                remove_tree(staging, ignore_errors=True)
                if not vdir.exists() and backup_dir.exists():
                    replace_file(backup_dir, vdir)
                raise
            synced += 1
        return synced

    @staticmethod
    def _validate_preview_target_host(host: str | None) -> str:
        raw = str(host or "127.0.0.1").strip().lower()
        if raw in {"127.0.0.1", "localhost", "::1"}:
            return "127.0.0.1"
        raise PermissionError("preview proxy target_host must be loopback (127.0.0.1)")

    def expose_port(
        self,
        sandbox_id: str,
        port: int,
        *,
        workspace_id: str | None = None,
        ttl_s: float = 3600.0,
        target_host: str = "127.0.0.1",
        target_port: int | None = None,
        label: str = "",
        allow_local_loopback: bool = True,
    ) -> dict[str, Any]:
        """Expose a loopback sandbox port and return a signed preview token & metadata."""
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        if isinstance(port, bool) or not isinstance(port, int) or port < 1 or port > 65535:
            raise ValueError("port must be an integer 1..65535")
        if (
            isinstance(ttl_s, bool)
            or not isinstance(ttl_s, (int, float))
            or not math.isfinite(float(ttl_s))
            or float(ttl_s) < 10.0
            or float(ttl_s) > 86400.0
        ):
            raise ValueError("ttl_s must be between 10 and 86400 seconds")
        clean_thost = self._validate_preview_target_host(target_host)
        driver_name = str(rec.get("driver") or "")
        if driver_name in {"remote", "e2b", "firecracker"}:
            raise PermissionError(
                f"loopback preview proxy is not supported for {driver_name!r} driver"
            )
        if driver_name == "local_cow" and not allow_local_loopback:
            raise PermissionError(
                "local_cow loopback preview port exposure requires unrestricted owner scope"
            )
        if target_port is not None:
            if not allow_local_loopback:
                raise PermissionError("explicit target_port requires unrestricted owner scope")
            if isinstance(target_port, bool) or not isinstance(target_port, int) or target_port < 1 or target_port > 65535:
                raise ValueError("target_port must be an integer 1..65535")
            if driver_name == "docker":
                raise PermissionError("docker preview target_port must resolve from published container ports")
            eff_tport = int(target_port)
        elif driver_name == "docker":
            mapped: int | None = None
            drv = self._drivers.get(sandbox_id)
            if drv is not None and hasattr(drv, "get_published_host_port"):
                mapped = drv.get_published_host_port(int(port))
            if mapped is None:
                raise PermissionError(
                    f"docker container port {int(port)} has no published host port mapping"
                )
            eff_tport = int(mapped)
        else:
            eff_tport = int(port)

        if eff_tport in _BLOCKED_PREVIEW_PORTS or int(port) in _BLOCKED_PREVIEW_PORTS:
            raise PermissionError(f"port {eff_tport} is reserved and cannot be exposed via preview proxy")

        now = float(self._clock())
        exp = min(now + float(ttl_s), float(rec["expires_at"]))
        clean_label = str(label or "").strip()[:80]
        entry = {
            "port": int(port),
            "target_host": clean_thost,
            "target_port": eff_tport,
            "label": clean_label,
            "expires_at": exp,
        }
        with self._lock:
            fresh = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
            ports_list = [p for p in (fresh.get("exposed_ports") or ()) if int(p.get("port", 0)) != int(port)]
            ports_list.append(entry)
            with self._store.transaction():
                self._store.execute(
                    "UPDATE managed_sandboxes SET exposed_ports_json = ? WHERE sandbox_id = ?",
                    (json.dumps(ports_list, ensure_ascii=False), sandbox_id),
                )
        claims = {
            "sid": sandbox_id,
            "port": int(port),
            "ws": rec["workspace_id"],
            "exp": exp,
            "nonce": secrets.token_hex(8),
        }
        b64 = base64.urlsafe_b64encode(
            json.dumps(claims, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        signing_input = f"opv1.{b64}"
        sig = hmac.new(self._preview_signing_secret(), signing_input.encode("ascii"), hashlib.sha256).hexdigest()
        return {
            **entry,
            "sandbox_id": sandbox_id,
            "preview_path": f"/api/sandboxes/{sandbox_id}/preview/{int(port)}",
            "token": f"{signing_input}.{sig}",
        }

    def list_exposed_ports(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        now = float(self._clock())
        return [
            dict(item)
            for item in (rec.get("exposed_ports") or ())
            if float(item.get("expires_at") or 0.0) > now
        ]

    def revoke_port(
        self,
        sandbox_id: str,
        port: int,
        *,
        workspace_id: str | None = None,
    ) -> bool:
        with self._lock:
            rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
            ports_list = list(rec.get("exposed_ports") or ())
            kept = [p for p in ports_list if int(p.get("port", 0)) != int(port)]
            if len(kept) == len(ports_list):
                return False
            with self._store.transaction():
                self._store.execute(
                    "UPDATE managed_sandboxes SET exposed_ports_json = ? WHERE sandbox_id = ?",
                    (json.dumps(kept, ensure_ascii=False), sandbox_id),
                )
            return True

    def verify_preview_token(
        self,
        token: str,
        *,
        sandbox_id: str,
        port: int,
    ) -> dict[str, Any] | None:
        raw = str(token or "").strip()
        if not raw.startswith("opv1."):
            return None
        parts = raw.split(".")
        if len(parts) != 3:
            return None
        signing_input = f"{parts[0]}.{parts[1]}"
        expected_sig = hmac.new(
            self._preview_signing_secret(),
            signing_input.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(parts[2], expected_sig):
            return None
        pad = "=" * (-len(parts[1]) % 4)
        try:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(claims, dict):
            return None
        now = float(self._clock())
        try:
            claim_port = int(claims.get("port") if claims.get("port") is not None else -1)
            claim_exp = float(claims.get("exp") if claims.get("exp") is not None else 0.0)
        except (TypeError, ValueError):
            return None
        if claims.get("sid") != sandbox_id or claim_port != int(port) or claim_exp <= now:
            return None
        rec = self.get_sandbox(sandbox_id)
        if (
            rec is None
            or rec["status"] not in {"ready", "hibernated"}
            or float(rec["expires_at"]) <= now
            or rec["workspace_id"] != claims.get("ws")
        ):
            return None
        for item in rec.get("exposed_ports") or ():
            if int(item.get("port", 0)) == int(port) and float(item.get("expires_at") or 0.0) > now:
                return {
                    "sandbox_id": sandbox_id,
                    "port": int(port),
                    "workspace_id": rec["workspace_id"],
                    "org_id": rec.get("org_id"),
                    "target_host": str(item.get("target_host") or "127.0.0.1"),
                    "target_port": int(item.get("target_port") or port),
                    "expires_at": claim_exp,
                }
        return None

    async def watch_files(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
        rel_path: str = ".",
        poll_interval_s: float = 0.05,
        max_events: int | None = None,
        once: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield file creation/modification/deletion events beneath a sandbox workdir."""
        rec = await asyncio.to_thread(self._require_active_sandbox, sandbox_id, workspace_id=workspace_id)
        if not rec.get("workdir"):
            raise ValueError(f"file watching requires a local workdir on sandbox {sandbox_id!r}")
        base_dir, _ = _resolve_sandbox_path(str(rec["workdir"]), rel_path, allow_root=True)
        root_resolved = base_dir.resolve()

        def _snapshot() -> dict[str, tuple[int, int]]:
            snap: dict[str, tuple[int, int]] = {}
            if not root_resolved.exists():
                return snap
            for root_dir, _dirs, files in walk(root_resolved):
                for fname in files:
                    fp = Path(root_dir) / fname
                    if fp.is_symlink():
                        continue
                    try:
                        rfp = fp.resolve()
                        if not rfp.is_relative_to(root_resolved):
                            continue
                        st = rfp.stat()
                        rel_key = str(rfp.relative_to(root_resolved)).replace("\\", "/")
                        snap[rel_key] = (int(st.st_size), int(st.st_mtime_ns))
                    except OSError:
                        continue
            return snap

        prev = await asyncio.to_thread(_snapshot)
        emitted = 0
        if once:
            ts = float(self._clock())
            for p, (sz, _mt) in sorted(prev.items()):
                yield {"type": "snapshot", "path": p, "size": sz, "ts": ts}
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    return
            return

        interval = max(0.0, float(poll_interval_s))
        while True:
            await asyncio.sleep(interval)
            live = await asyncio.to_thread(self.get_sandbox, sandbox_id, workspace_id=workspace_id)
            if live is None or live.get("status") != "ready" or float(live.get("expires_at") or 0.0) <= float(self._clock()):
                return
            cur = await asyncio.to_thread(_snapshot)
            ts = float(self._clock())
            for p, (sz, mt) in sorted(cur.items()):
                old = prev.get(p)
                if old is None:
                    yield {"type": "created", "path": p, "size": sz, "ts": ts}
                    emitted += 1
                elif old != (sz, mt):
                    yield {"type": "modified", "path": p, "size": sz, "ts": ts}
                    emitted += 1
                if max_events is not None and emitted >= max_events:
                    return
            for p in sorted(prev.keys()):
                if p not in cur:
                    yield {"type": "deleted", "path": p, "size": 0, "ts": ts}
                    emitted += 1
                    if max_events is not None and emitted >= max_events:
                        return
            prev = cur

    def reap_expired(self, *, now: float | None = None) -> list[str]:
        """Reap all non-deleted sandboxes whose TTL has elapsed."""
        ts = float(self._clock()) if now is None else float(now)
        rows = self._store.fetchall(
            "SELECT sandbox_id FROM managed_sandboxes WHERE status != 'deleted' AND expires_at <= ?",
            (ts,),
        )
        reaped: list[str] = []
        for row in rows:
            sid = str(row["sandbox_id"])
            if self.delete_sandbox(sid):
                reaped.append(sid)
        return reaped

    # ── Wave 21C: Live Memory + FS Hibernation, Auto-Wake & Fork-Live ─────

    def touch_activity(self, sandbox_id: str, *, now: float | None = None) -> None:
        ts = float(self._clock()) if now is None else float(now)
        with self._store.transaction():
            self._store.execute(
                "UPDATE managed_sandboxes SET last_activity_at = ? WHERE sandbox_id = ? AND status != 'deleted'",
                (ts, str(sandbox_id or "")),
            )

    def list_memory_checkpoints(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rec = self.get_sandbox(sandbox_id, workspace_id=workspace_id)
        if rec is None or rec["status"] == "deleted":
            raise FileNotFoundError(f"sandbox {sandbox_id!r} not found")
        from openprogram.state.sandbox.images import get_sandbox_image_store

        return get_sandbox_image_store().list_checkpoints(
            sandbox_id=sandbox_id,
            workspace_id=str(rec["workspace_id"]),
        )

    def hibernate_sandbox(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
        execution_id: str | None = None,
        step_index: int | None = None,
        process_manifest: dict[str, Any] | None = None,
        env_state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hibernate sandbox memory, process/env state & CoW FS into ObjectStore and free live driver."""
        from openprogram.host.backend.memory_checkpoint import hibernate_driver_state
        from openprogram.state.sandbox.images import get_sandbox_image_store

        lk = self._get_lifecycle_lock(sandbox_id)
        with lk:
            rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
            img_store = get_sandbox_image_store()
            if rec.get("status") == "hibernated" and rec.get("active_checkpoint_id"):
                existing_cp = img_store.get_checkpoint(
                    str(rec["active_checkpoint_id"]),
                    workspace_id=str(rec["workspace_id"]),
                )
                if existing_cp is not None:
                    return {"sandbox": rec, "checkpoint": existing_cp, "already_hibernated": True}

            drv = self._get_or_rehydrate_driver(rec)
            fs_snapshot_id: str | None = None
            if rec["driver"] == "local_cow" and rec.get("workdir") and Path(str(rec["workdir"])).is_dir():
                snap = self.snapshot_sandbox(
                    sandbox_id,
                    label="hibernate",
                    workspace_id=str(rec["workspace_id"]),
                )
                fs_snapshot_id = str(snap["snapshot_id"])
            elif drv is not None and hasattr(drv, "snapshot") and rec["driver"] != "firecracker":
                try:
                    snap = self.snapshot_sandbox(
                        sandbox_id,
                        label="hibernate",
                        workspace_id=str(rec["workspace_id"]),
                    )
                    fs_snapshot_id = str(snap.get("snapshot_id") or "") or None
                except Exception:
                    _log.debug("optional pre-hibernate FS snapshot skipped for %s", sandbox_id, exc_info=True)

            cur_meta = dict(rec.get("metadata") or {})
            merged_env = dict(cur_meta.get("restored_env_state") or {}) if isinstance(cur_meta.get("restored_env_state"), dict) else {}
            if isinstance(env_state, dict):
                merged_env.update(env_state)
            merged_proc = dict(cur_meta.get("restored_process_manifest") or {}) if isinstance(cur_meta.get("restored_process_manifest"), dict) else {}
            if isinstance(process_manifest, dict):
                merged_proc.update(process_manifest)

            cp_id = f"mcp_{secrets.token_hex(10)}"
            art = hibernate_driver_state(
                drv,
                sandbox_id=sandbox_id,
                driver_name=rec["driver"],
                workdir=rec.get("workdir"),
                fs_snapshot_id=fs_snapshot_id,
                process_manifest=merged_proc,
                env_state=merged_env,
                checkpoint_id=cp_id,
            )
            ckpt = img_store.create_checkpoint(
                checkpoint_id=cp_id,
                sandbox_id=sandbox_id,
                workspace_id=str(rec["workspace_id"]),
                driver=rec["driver"],
                fs_snapshot_id=art.fs_snapshot_id,
                mem_artifact_ref=art.mem_artifact_ref,
                mem_bytes=art.mem_bytes,
                state_digest=art.state_digest,
                process_manifest=art.process_manifest,
                env_state=art.env_state,
                execution_id=execution_id,
                step_index=step_index,
                status="ready",
                now=float(self._clock()),
            )

            # Release live driver & proxy resources for zero idle CPU/RAM burn
            with self._lock:
                proxy = self._proxies.pop(sandbox_id, None)
                live_drv = self._drivers.get(sandbox_id)
                if live_drv is not None and getattr(live_drv, "_transport", None) is None:
                    self._drivers.pop(sandbox_id, None)
                else:
                    live_drv = None
            if proxy is not None:
                try:
                    proxy.stop()
                except Exception:
                    _log.debug("proxy stop on hibernate failed", exc_info=True)
            if live_drv is not None and rec["driver"] not in {"firecracker", "docker"} and hasattr(live_drv, "close"):
                try:
                    live_drv.close()
                except Exception:
                    _log.debug("driver close on hibernate failed", exc_info=True)

            cur_meta["restored_env_state"] = art.env_state
            cur_meta["restored_process_manifest"] = art.process_manifest
            with self._store.transaction():
                self._store.execute(
                    """
                    UPDATE managed_sandboxes
                    SET status = 'hibernated', active_checkpoint_id = ?, metadata_json = ?
                    WHERE sandbox_id = ?
                    """,
                    (cp_id, json.dumps(cur_meta, ensure_ascii=False), sandbox_id),
                )
            fresh = self.get_sandbox(sandbox_id, workspace_id=str(rec["workspace_id"]))
            assert fresh is not None
            return {"sandbox": fresh, "checkpoint": ckpt, "already_hibernated": False}

    def resume_sandbox(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Single-flight resume of a hibernated sandbox restoring RAM/process/env + FS snapshot."""
        from openprogram.host.backend.memory_checkpoint import resume_driver_state
        from openprogram.state.sandbox.images import get_sandbox_image_store

        lk = self._get_lifecycle_lock(sandbox_id)
        with lk:
            rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
            if rec.get("status") != "hibernated" and not checkpoint_id:
                self.touch_activity(sandbox_id)
                return {"sandbox": rec, "woke": False, "checkpoint": None}

            img_store = get_sandbox_image_store()
            cp_id = str(checkpoint_id or rec.get("active_checkpoint_id") or "").strip()
            ckpt = img_store.get_checkpoint(cp_id, workspace_id=str(rec["workspace_id"])) if cp_id else None
            if cp_id and ckpt is None:
                raise FileNotFoundError(f"memory checkpoint {cp_id!r} not found")
            if ckpt is not None and str(ckpt.get("sandbox_id") or "") != sandbox_id:
                raise FileNotFoundError(
                    f"memory checkpoint {cp_id!r} does not belong to sandbox {sandbox_id!r}"
                )

            drv = self._get_or_rehydrate_driver(rec)
            restored_state: dict[str, Any] = {}
            if ckpt is not None and ckpt.get("mem_artifact_ref"):
                restored_state = resume_driver_state(
                    drv,
                    driver_name=rec["driver"],
                    artifact_ref=str(ckpt["mem_artifact_ref"]),
                    expected_digest=str(ckpt["state_digest"]),
                )

            if rec["driver"] == "local_cow" and ckpt and ckpt.get("fs_snapshot_id") and rec.get("workdir"):
                snap_rec = get_sandbox_snapshot_registry().get(str(ckpt["fs_snapshot_id"]))
                dst_dir = Path(str(rec["workdir"]))
                if snap_rec is not None and Path(snap_rec.artifact_ref).is_dir():
                    cow = drv if isinstance(drv, LocalCowSandboxDriver) else LocalCowSandboxDriver()
                    if not dst_dir.is_dir():
                        cow.fork(
                            snap_rec.artifact_ref,
                            dst_dir,
                            parent_snapshot_id=snap_rec.snapshot_id,
                            execution_id=sandbox_id,
                        )
                    elif checkpoint_id:
                        tmp_dir = dst_dir.parent / f".restore_{sandbox_id}_{secrets.token_hex(6)}"
                        backup_dir = dst_dir.parent / f".backup_{sandbox_id}_{secrets.token_hex(6)}"
                        try:
                            cow.fork(
                                snap_rec.artifact_ref,
                                tmp_dir,
                                parent_snapshot_id=snap_rec.snapshot_id,
                                execution_id=sandbox_id,
                            )
                            dst_dir.rename(backup_dir)
                            try:
                                tmp_dir.rename(dst_dir)
                            except Exception:
                                if not dst_dir.exists() and backup_dir.exists():
                                    backup_dir.rename(dst_dir)
                                raise
                            remove_tree(backup_dir, ignore_errors=True)
                        except Exception:
                            if tmp_dir.exists():
                                remove_tree(tmp_dir, ignore_errors=True)
                            raise

            cur_meta = dict(rec.get("metadata") or {})
            if isinstance(restored_state.get("env_state"), dict):
                cur_meta["restored_env_state"] = restored_state["env_state"]
            if isinstance(restored_state.get("process_manifest"), dict):
                cur_meta["restored_process_manifest"] = restored_state["process_manifest"]
            now = float(self._clock())
            new_backend_ref = str(
                getattr(drv, "vm_id", None)
                or getattr(drv, "sandbox_id", None)
                or getattr(drv, "container", None)
                or rec.get("backend_ref")
                or ""
            )
            with self._store.transaction():
                self._store.execute(
                    """
                    UPDATE managed_sandboxes
                    SET status = 'ready', last_activity_at = ?, metadata_json = ?, backend_ref = COALESCE(?, backend_ref)
                    WHERE sandbox_id = ?
                    """,
                    (
                        now,
                        json.dumps(cur_meta, ensure_ascii=False),
                        new_backend_ref or None,
                        sandbox_id,
                    ),
                )
            work.added(work.SANDBOXES)
            fresh = self.get_sandbox(sandbox_id, workspace_id=str(rec["workspace_id"]))
            assert fresh is not None
            return {"sandbox": fresh, "woke": True, "checkpoint": ckpt}

    def fork_live_sandbox(
        self,
        sandbox_id: str,
        *,
        checkpoint_id: str | None = None,
        workspace_id: str | None = None,
        execution_id: str | None = None,
        step_index: int | None = None,
    ) -> dict[str, Any]:
        """Fork a sandbox from a live memory+FS checkpoint preserving env and process state."""
        from openprogram.host.backend.memory_checkpoint import decompress_state_payload
        from openprogram.state.object_store import open_object_store
        from openprogram.state.sandbox.images import get_sandbox_image_store

        rec = self._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
        ws = str(rec["workspace_id"])
        img_store = get_sandbox_image_store()

        if checkpoint_id:
            ckpt = img_store.get_checkpoint(checkpoint_id, workspace_id=ws)
            if ckpt is None or ckpt.get("sandbox_id") != sandbox_id:
                raise FileNotFoundError(f"memory checkpoint {checkpoint_id!r} not found for sandbox {sandbox_id!r}")
        elif rec.get("status") == "hibernated" and rec.get("active_checkpoint_id"):
            ckpt = img_store.get_checkpoint(str(rec["active_checkpoint_id"]), workspace_id=ws)
            if ckpt is None:
                hib = self.hibernate_sandbox(sandbox_id, workspace_id=ws, execution_id=execution_id, step_index=step_index)
                ckpt = hib["checkpoint"]
        else:
            hib = self.hibernate_sandbox(sandbox_id, workspace_id=ws, execution_id=execution_id, step_index=step_index)
            ckpt = hib["checkpoint"]
            # Keep parent ready if it was originally active
            if rec.get("status") != "hibernated":
                self.resume_sandbox(sandbox_id, workspace_id=ws, checkpoint_id=str(ckpt["checkpoint_id"]))

        fs_snap_id = ckpt.get("fs_snapshot_id")
        child = self.fork_sandbox(sandbox_id, snapshot_id=fs_snap_id, workspace_id=ws)
        restored_env = dict(ckpt.get("env_state") or {})
        restored_proc = dict(ckpt.get("process_manifest") or {})

        if ckpt.get("mem_artifact_ref"):
            blob = open_object_store().get(str(ckpt["mem_artifact_ref"]))
            if blob is not None:
                parsed, _ = decompress_state_payload(blob, expected_digest=str(ckpt["state_digest"]))
                if isinstance(parsed.get("env_state"), dict):
                    restored_env = parsed["env_state"]
                if isinstance(parsed.get("process_manifest"), dict):
                    restored_proc = parsed["process_manifest"]

        child_meta = dict(child.get("metadata") or {})
        child_meta["forked_from_checkpoint_id"] = str(ckpt["checkpoint_id"])
        child_meta["restored_env_state"] = restored_env
        child_meta["restored_process_manifest"] = restored_proc
        with self._store.transaction():
            self._store.execute(
                "UPDATE managed_sandboxes SET metadata_json = ? WHERE sandbox_id = ?",
                (json.dumps(child_meta, ensure_ascii=False), str(child["sandbox_id"])),
            )
        fresh_child = self.get_sandbox(str(child["sandbox_id"]), workspace_id=ws)
        assert fresh_child is not None
        return {"sandbox": fresh_child, "checkpoint": ckpt}

    def close(self) -> None:
        with self._lock:
            drivers = list(self._drivers.values())
            proxies = list(self._proxies.values())
            self._drivers.clear()
            self._proxies.clear()
            self._evaluators.clear()
            self._credential_tables.clear()
        for proxy in proxies:
            try:
                proxy.stop()
            except Exception:
                _log.debug("proxy stop during shutdown failed", exc_info=True)
        for drv in drivers:
            if hasattr(drv, "close"):
                try:
                    drv.close()
                except Exception:
                    _log.debug("driver close during shutdown failed", exc_info=True)
        self._store.close()


_MANAGER_LOCK = threading.Lock()
_DEFAULT_MANAGER: SandboxManager | None = None


def get_sandbox_manager() -> SandboxManager:
    """Return the process-wide :class:`SandboxManager` singleton."""
    global _DEFAULT_MANAGER
    with _MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = SandboxManager()
        return _DEFAULT_MANAGER


def reset_sandbox_manager() -> None:
    """Close and reset the process-wide :class:`SandboxManager` singleton."""
    global _DEFAULT_MANAGER
    with _MANAGER_LOCK:
        inst = _DEFAULT_MANAGER
        _DEFAULT_MANAGER = None
    if inst is not None:
        inst.close()


__all__ = [
    "SUPPORTED_DRIVERS",
    "SandboxManager",
    "get_sandbox_manager",
    "reset_sandbox_manager",
]
