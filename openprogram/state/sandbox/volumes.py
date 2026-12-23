"""Tenant-scoped persistent named sandbox volumes, RW/RO locking & tar.gz snapshots."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, replace_file
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import stat
import tarfile
import threading
import time
from typing import Any

from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_SAFE_VOLUME_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_SAFE_REGION_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_SQL_V1 = """
CREATE TABLE IF NOT EXISTS sandbox_volumes (
    volume_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    org_id TEXT,
    region TEXT,
    max_size_mb INTEGER NOT NULL DEFAULT 1024,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    metadata_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_sbx_vol_ws_name
    ON sandbox_volumes(workspace_id, name);

CREATE TABLE IF NOT EXISTS sandbox_volume_attachments (
    volume_id TEXT NOT NULL,
    sandbox_id TEXT NOT NULL,
    mount_path TEXT NOT NULL,
    read_only INTEGER NOT NULL DEFAULT 0,
    attached_at REAL NOT NULL,
    PRIMARY KEY (volume_id, sandbox_id)
);
CREATE INDEX IF NOT EXISTS idx_sbx_vol_att_sandbox
    ON sandbox_volume_attachments(sandbox_id);

CREATE TABLE IF NOT EXISTS sandbox_volume_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    volume_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    label TEXT,
    archive_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sbx_vol_snap_vol
    ON sandbox_volume_snapshots(volume_id, created_at DESC);
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create sandbox_volumes, attachments, and snapshots tables",
        sql_sqlite=_SQL_V1,
        sql_postgres=_SQL_V1,
    ),
)


def _normalize_mount_path(raw: str) -> str:
    val = str(raw or "").strip().replace("\\", "/")
    if not val or "\x00" in val:
        raise ValueError("mount_path must be non-empty")
    val = val.lstrip("/")
    if not val or val == ".":
        raise ValueError("mount_path must reference a subdirectory or path")
    parts: list[str] = []
    for seg in PurePosixPath(val).parts:
        if seg in ("", "."):
            continue
        if seg == "..":
            raise PermissionError("mount_path traversal ('..') is forbidden")
        parts.append(seg)
    if not parts:
        raise ValueError("mount_path must not be empty")
    return "/".join(parts)


@dataclass(frozen=True)
class SandboxVolume:
    volume_id: str
    name: str
    workspace_id: str
    org_id: str | None = None
    region: str | None = None
    max_size_mb: int = 1024
    created_at: float = 0.0
    updated_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "volume_id": self.volume_id,
            "name": self.name,
            "workspace_id": self.workspace_id,
            "org_id": self.org_id,
            "region": self.region,
            "max_size_mb": int(self.max_size_mb),
            "created_at": float(self.created_at),
            "updated_at": float(self.updated_at),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class VolumeAttachment:
    volume_id: str
    sandbox_id: str
    mount_path: str
    read_only: bool
    attached_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "volume_id": self.volume_id,
            "sandbox_id": self.sandbox_id,
            "mount_path": self.mount_path,
            "read_only": bool(self.read_only),
            "attached_at": float(self.attached_at),
        }


@dataclass(frozen=True)
class VolumeSnapshot:
    snapshot_id: str
    volume_id: str
    workspace_id: str
    label: str
    archive_path: str
    size_bytes: int
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "volume_id": self.volume_id,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "size_bytes": int(self.size_bytes),
            "created_at": float(self.created_at),
        }


class SandboxVolumeStore:
    """Thread-safe persistent volume registry with exclusive RW / shared RO attach locking."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        volumes_dir: Path | None = None,
        snapshots_dir: Path | None = None,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        root = get_state_dir() / "sandboxes"
        resolved = db_path or (root / "sandbox_volumes.sqlite")
        self.db_path = resolved
        self.volumes_dir = volumes_dir or (root / "volumes")
        self.snapshots_dir = snapshots_dir or (root / "volume_snapshots")
        self.volumes_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("sandbox_volumes", resolved)
        self._store.apply_migrations("sandbox_volumes", _MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_vol(row: Any) -> SandboxVolume:
        meta_raw = row["metadata_json"]
        try:
            meta = json.loads(str(meta_raw)) if meta_raw else {}
        except ValueError:
            meta = {}
        return SandboxVolume(
            volume_id=str(row["volume_id"]),
            name=str(row["name"]),
            workspace_id=str(row["workspace_id"]),
            org_id=str(row["org_id"]) if row["org_id"] is not None else None,
            region=str(row["region"]) if row["region"] is not None else None,
            max_size_mb=int(row["max_size_mb"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            metadata=meta if isinstance(meta, dict) else {},
        )

    @staticmethod
    def _row_to_att(row: Any) -> VolumeAttachment:
        return VolumeAttachment(
            volume_id=str(row["volume_id"]),
            sandbox_id=str(row["sandbox_id"]),
            mount_path=str(row["mount_path"]),
            read_only=bool(int(row["read_only"])),
            attached_at=float(row["attached_at"]),
        )

    @staticmethod
    def _row_to_snap(row: Any) -> VolumeSnapshot:
        return VolumeSnapshot(
            snapshot_id=str(row["snapshot_id"]),
            volume_id=str(row["volume_id"]),
            workspace_id=str(row["workspace_id"]),
            label=str(row["label"] or ""),
            archive_path=str(row["archive_path"]),
            size_bytes=int(row["size_bytes"]),
            created_at=float(row["created_at"]),
        )

    def volume_dir(self, volume_id: str) -> Path:
        vid = str(volume_id or "").strip()
        if not _SAFE_VOLUME_ID_RE.fullmatch(vid):
            raise ValueError(f"invalid volume_id: {volume_id!r}")
        p = (self.volumes_dir / vid).resolve()
        if not p.is_relative_to(self.volumes_dir.resolve()):
            raise PermissionError("volume path escapes volumes root")
        return p

    def usage_bytes(self, volume_id: str) -> int:
        vdir = self.volume_dir(volume_id)
        if not vdir.exists():
            return 0
        total = 0
        for root_dir, _dirs, files in os.walk(vdir, followlinks=False):
            for fname in files:
                fp = Path(root_dir) / fname
                try:
                    if not fp.is_symlink():
                        total += fp.stat().st_size
                except OSError:
                    pass
        return total

    def create_volume(
        self,
        name: str,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        region: str | None = None,
        max_size_mb: int = 1024,
        volume_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SandboxVolume:
        vname = str(name or "").strip()
        if not _SAFE_VOLUME_ID_RE.fullmatch(vname):
            raise ValueError(f"invalid volume name: {name!r}")
        ws = str(workspace_id or "default").strip() or "default"
        clean_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        clean_reg = str(region).strip().lower() if isinstance(region, str) and region.strip() else None
        if clean_reg is not None and not _SAFE_REGION_RE.fullmatch(clean_reg):
            raise ValueError(f"invalid region: {region!r}")
        if isinstance(max_size_mb, bool) or not isinstance(max_size_mb, int) or max_size_mb < 1 or max_size_mb > 102400:
            raise ValueError("max_size_mb must be an integer between 1 and 102400")
        vid = str(volume_id).strip() if volume_id is not None else f"vol-{secrets.token_hex(10)}"
        if not _SAFE_VOLUME_ID_RE.fullmatch(vid):
            raise ValueError(f"invalid volume_id: {volume_id!r}")
        now = time.time()
        meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False, separators=(",", ":"))
        vdir = self.volume_dir(vid)
        vdir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)

        with self._lock:
            with self._store.transaction():
                if self._store.fetchone("SELECT 1 FROM sandbox_volumes WHERE volume_id = ?", (vid,)) is not None:
                    raise ValueError(f"volume {vid!r} already exists")
                self._store.execute(
                    """
                    INSERT INTO sandbox_volumes (
                        volume_id, name, workspace_id, org_id, region,
                        max_size_mb, created_at, updated_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (vid, vname, ws, clean_org, clean_reg, int(max_size_mb), now, now, meta_json),
                )
            row = self._store.fetchone("SELECT * FROM sandbox_volumes WHERE volume_id = ?", (vid,))
            assert row is not None
            return self._row_to_vol(row)

    def get_volume(self, volume_id: str) -> SandboxVolume | None:
        vid = str(volume_id or "").strip()
        if not vid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM sandbox_volumes WHERE volume_id = ?", (vid,))
            return self._row_to_vol(row) if row is not None else None

    def list_volumes(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        region: str | None = None,
    ) -> list[SandboxVolume]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id).strip() or "default")
        if org_id is not None:
            clauses.append("org_id = ?")
            params.append(str(org_id).strip())
        if region is not None:
            clauses.append("region = ?")
            params.append(str(region).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM sandbox_volumes {where} ORDER BY created_at DESC",
                tuple(params),
            )
            return [self._row_to_vol(r) for r in rows]

    def list_attachments(
        self,
        *,
        volume_id: str | None = None,
        sandbox_id: str | None = None,
    ) -> list[VolumeAttachment]:
        clauses: list[str] = []
        params: list[Any] = []
        if volume_id is not None:
            clauses.append("volume_id = ?")
            params.append(str(volume_id).strip())
        if sandbox_id is not None:
            clauses.append("sandbox_id = ?")
            params.append(str(sandbox_id).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM sandbox_volume_attachments {where} ORDER BY attached_at ASC",
                tuple(params),
            )
            return [self._row_to_att(r) for r in rows]

    def attach(
        self,
        volume_id: str,
        sandbox_id: str,
        mount_path: str,
        *,
        read_only: bool = False,
    ) -> VolumeAttachment:
        vid = str(volume_id or "").strip()
        sid = str(sandbox_id or "").strip()
        if not vid or not sid:
            raise ValueError("volume_id and sandbox_id must be non-empty")
        clean_mount = _normalize_mount_path(mount_path)
        now = time.time()
        with self._lock:
            with self._store.transaction():
                if self._store.dialect == "postgres":
                    vol = self._store.fetchone(
                        "SELECT * FROM sandbox_volumes WHERE volume_id = ? FOR UPDATE",
                        (vid,),
                    )
                else:
                    vol = self._store.fetchone(
                        "SELECT * FROM sandbox_volumes WHERE volume_id = ?",
                        (vid,),
                    )
                if vol is None:
                    raise KeyError(f"unknown volume: {vid}")
                existing_atts = self._store.fetchall(
                    "SELECT * FROM sandbox_volume_attachments WHERE volume_id = ?",
                    (vid,),
                )
                for row in existing_atts:
                    if str(row["sandbox_id"]) == sid:
                        continue
                    if not read_only or not bool(int(row["read_only"])):
                        raise ValueError(
                            f"volume {vid!r} is already attached to {row['sandbox_id']!r} in conflicting mode"
                        )
                self._store.execute(
                    """
                    INSERT INTO sandbox_volume_attachments (
                        volume_id, sandbox_id, mount_path, read_only, attached_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(volume_id, sandbox_id) DO UPDATE SET
                        mount_path = excluded.mount_path,
                        read_only = excluded.read_only,
                        attached_at = excluded.attached_at
                    """,
                    (vid, sid, clean_mount, 1 if read_only else 0, now),
                )
                row = self._store.fetchone(
                    "SELECT * FROM sandbox_volume_attachments WHERE volume_id = ? AND sandbox_id = ?",
                    (vid, sid),
                )
                assert row is not None
                return self._row_to_att(row)

    def detach(self, volume_id: str, sandbox_id: str) -> bool:
        vid = str(volume_id or "").strip()
        sid = str(sandbox_id or "").strip()
        with self._lock:
            with self._store.transaction():
                if self._store.dialect == "postgres":
                    self._store.fetchone(
                        "SELECT volume_id FROM sandbox_volumes WHERE volume_id = ? FOR UPDATE",
                        (vid,),
                    )
                cur = self._store.execute(
                    "DELETE FROM sandbox_volume_attachments WHERE volume_id = ? AND sandbox_id = ?",
                    (vid, sid),
                )
                return int(getattr(cur, "rowcount", 0) or 0) > 0

    def detach_all_for_sandbox(self, sandbox_id: str) -> int:
        sid = str(sandbox_id or "").strip()
        if not sid:
            return 0
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute(
                    "DELETE FROM sandbox_volume_attachments WHERE sandbox_id = ?",
                    (sid,),
                )
                return int(getattr(cur, "rowcount", 0) or 0)

    def delete_volume(self, volume_id: str, *, force: bool = False) -> bool:
        vid = str(volume_id or "").strip()
        archive_paths: list[Path] = []
        with self._lock:
            with self._store.transaction():
                if self._store.dialect == "postgres":
                    row = self._store.fetchone(
                        "SELECT volume_id FROM sandbox_volumes WHERE volume_id = ? FOR UPDATE",
                        (vid,),
                    )
                else:
                    row = self._store.fetchone("SELECT volume_id FROM sandbox_volumes WHERE volume_id = ?", (vid,))
                if row is None:
                    return False
                if not force:
                    att = self._store.fetchone(
                        "SELECT sandbox_id FROM sandbox_volume_attachments WHERE volume_id = ?",
                        (vid,),
                    )
                    if att is not None:
                        raise ValueError(f"volume {vid!r} is currently attached to {att['sandbox_id']!r}")
                else:
                    self._store.execute("DELETE FROM sandbox_volume_attachments WHERE volume_id = ?", (vid,))
                snap_rows = self._store.fetchall(
                    "SELECT archive_path FROM sandbox_volume_snapshots WHERE volume_id = ?",
                    (vid,),
                )
                archive_paths = [
                    Path(str(r["archive_path"]))
                    for r in snap_rows
                    if str(r.get("archive_path") or "").strip()
                ]
                self._store.execute("DELETE FROM sandbox_volume_snapshots WHERE volume_id = ?", (vid,))
                self._store.execute("DELETE FROM sandbox_volumes WHERE volume_id = ?", (vid,))
            vdir = self.volume_dir(vid)
            if vdir.exists():
                shutil.rmtree(vdir, ignore_errors=True)
            for arch_p in archive_paths:
                try:
                    arch_resolved = arch_p.resolve()
                    if arch_resolved.is_relative_to(self.snapshots_dir.resolve()):
                        arch_resolved.unlink(missing_ok=True)
                except OSError:
                    pass
            return True

    def snapshot_volume(self, volume_id: str, *, label: str = "") -> VolumeSnapshot:
        vid = str(volume_id or "").strip()
        with self._lock:
            vol_row = self._store.fetchone("SELECT * FROM sandbox_volumes WHERE volume_id = ?", (vid,))
            if vol_row is None:
                raise KeyError(f"unknown volume: {vid}")
            vol = self._row_to_vol(vol_row)
            vdir = self.volume_dir(vid)
            vdir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            snap_id = f"vsnap-{secrets.token_hex(8)}"
            arch = self.snapshots_dir / f"{vid}_{snap_id}.tar.gz"
            vdir_resolved = vdir.resolve()
            o_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with tarfile.open(arch, "w:gz") as tf:
                for root_dir, _dirs, files in os.walk(vdir, followlinks=False):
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
                            if not fp.resolve().is_relative_to(vdir_resolved):
                                continue
                            rel = fp.relative_to(vdir).as_posix()
                            tinfo = tarfile.TarInfo(name=rel)
                            tinfo.size = int(st.st_size)
                            tinfo.mtime = int(st.st_mtime)
                            tinfo.mode = 0o600
                            with os.fdopen(fd, "rb") as fobj:
                                fd = -1
                                tf.addfile(tinfo, fobj)
                        finally:
                            if fd >= 0:
                                os.close(fd)
            size_b = arch.stat().st_size if arch.exists() else 0
            now = time.time()
            clean_label = str(label or "").strip()[:120]
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO sandbox_volume_snapshots (
                        snapshot_id, volume_id, workspace_id, label, archive_path, size_bytes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (snap_id, vid, vol.workspace_id, clean_label, str(arch), int(size_b), now),
                )
            return VolumeSnapshot(
                snapshot_id=snap_id,
                volume_id=vid,
                workspace_id=vol.workspace_id,
                label=clean_label,
                archive_path=str(arch),
                size_bytes=int(size_b),
                created_at=now,
            )

    def restore_snapshot(self, volume_id: str, snapshot_id: str) -> VolumeSnapshot:
        vid = str(volume_id or "").strip()
        sid = str(snapshot_id or "").strip()
        with self._lock:
            with self._store.transaction():
                if self._store.dialect == "postgres":
                    vol_row = self._store.fetchone(
                        "SELECT * FROM sandbox_volumes WHERE volume_id = ? FOR UPDATE",
                        (vid,),
                    )
                else:
                    vol_row = self._store.fetchone(
                        "SELECT * FROM sandbox_volumes WHERE volume_id = ?",
                        (vid,),
                    )
                if vol_row is None:
                    raise KeyError(f"unknown volume: {vid}")
                vol = self._row_to_vol(vol_row)
                snap_row = self._store.fetchone(
                    "SELECT * FROM sandbox_volume_snapshots WHERE snapshot_id = ? AND volume_id = ?",
                    (sid, vid),
                )
                if snap_row is None:
                    raise KeyError(f"unknown snapshot {sid!r} for volume {vid!r}")
                att = self._store.fetchone("SELECT sandbox_id FROM sandbox_volume_attachments WHERE volume_id = ?", (vid,))
                if att is not None:
                    raise ValueError(f"cannot restore snapshot while volume {vid!r} is attached")
                snap = self._row_to_snap(snap_row)
            arch = Path(snap.archive_path)
            if not arch.is_file():
                raise FileNotFoundError(f"snapshot archive missing: {snap.snapshot_id}")
            vdir = self.volume_dir(vid)
            vdir.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            limit_bytes = int(vol.max_size_mb) * 1024 * 1024
            staging = vdir.parent / f".{vid}.restore.{secrets.token_hex(6)}"
            backup_dir = vdir.parent / f".{vid}.old.{secrets.token_hex(6)}"
            staging.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            staging_resolved = staging.resolve()
            total_extracted = 0
            try:
                with tarfile.open(arch, "r:gz") as tf:
                    members = tf.getmembers()
                    for member in members:
                        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                            raise PermissionError("snapshot archive contains forbidden non-regular entry")
                        target = (staging / member.name).resolve()
                        if not target.is_relative_to(staging_resolved):
                            raise PermissionError("snapshot archive contains path traversal")
                    for member in members:
                        if not member.isfile():
                            continue
                        target = (staging / member.name).resolve()
                        target.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
                        src = tf.extractfile(member)
                        if src is None:
                            continue
                        with src, target.open("wb") as out_f:
                            while True:
                                chunk = src.read(65536)
                                if not chunk:
                                    break
                                total_extracted += len(chunk)
                                if total_extracted > limit_bytes:
                                    raise ValueError(
                                        f"snapshot restore exceeded volume max_size_mb={vol.max_size_mb}"
                                    )
                                out_f.write(chunk)
                if vdir.exists():
                    replace_file(vdir, backup_dir)
                replace_file(staging, vdir)
                if backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                if not vdir.exists() and backup_dir.exists():
                    replace_file(backup_dir, vdir)
                raise
            return snap


_VOL_LOCK = threading.Lock()
_DEFAULT_VOL_STORE: SandboxVolumeStore | None = None


def get_sandbox_volume_store() -> SandboxVolumeStore:
    global _DEFAULT_VOL_STORE
    with _VOL_LOCK:
        if _DEFAULT_VOL_STORE is None:
            _DEFAULT_VOL_STORE = SandboxVolumeStore()
        return _DEFAULT_VOL_STORE


def reset_sandbox_volume_store() -> None:
    global _DEFAULT_VOL_STORE
    with _VOL_LOCK:
        st = _DEFAULT_VOL_STORE
        _DEFAULT_VOL_STORE = None
    if st is not None:
        st.close()


__all__ = [
    "SandboxVolume",
    "SandboxVolumeStore",
    "VolumeAttachment",
    "VolumeSnapshot",
    "get_sandbox_volume_store",
    "reset_sandbox_volume_store",
]
