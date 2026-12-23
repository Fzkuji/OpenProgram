"""CoW sandbox snapshot registry, APFS/reflink local snapshots, and async PTY streaming."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass, field
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import queue
import selectors
import signal
import struct
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any
import uuid

from openprogram.host._platform.filesystem import copy_tree, remove_tree, replace_file
from openprogram.host._platform.process_ownership import ProcessTreeOwner, no_window_creation_flags
from openprogram.host._platform.terminal import interactive_pty_available
from openprogram.state.object_store import (
    ObjectStore,
    open_object_store,
    pack_directory_tar_gz,
    unpack_directory_tar_gz,
)
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

if TYPE_CHECKING:
    from openprogram.host._platform.terminal_process import TerminalProcess

_SNAPSHOT_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create sandbox_snapshots table and indexes",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS sandbox_snapshots ("
            "snapshot_id TEXT PRIMARY KEY, "
            "backend_id TEXT NOT NULL, "
            "source_ref TEXT NOT NULL, "
            "artifact_ref TEXT NOT NULL, "
            "parent_snapshot_id TEXT, "
            "execution_id TEXT, "
            "checkpoint_id TEXT, "
            "created_at REAL NOT NULL, "
            "metadata_json TEXT NOT NULL DEFAULT '{}');"
            "CREATE INDEX IF NOT EXISTS idx_sandbox_snap_exec ON sandbox_snapshots(execution_id, created_at DESC);"
            "CREATE INDEX IF NOT EXISTS idx_sandbox_snap_ckpt ON sandbox_snapshots(execution_id, checkpoint_id, created_at DESC);"
        ),
        sql_postgres=(
            "CREATE TABLE IF NOT EXISTS sandbox_snapshots ("
            "snapshot_id TEXT PRIMARY KEY, "
            "backend_id TEXT NOT NULL, "
            "source_ref TEXT NOT NULL, "
            "artifact_ref TEXT NOT NULL, "
            "parent_snapshot_id TEXT, "
            "execution_id TEXT, "
            "checkpoint_id TEXT, "
            "created_at DOUBLE PRECISION NOT NULL, "
            "metadata_json TEXT NOT NULL DEFAULT '{}');"
            "CREATE INDEX IF NOT EXISTS idx_sandbox_snap_exec ON sandbox_snapshots(execution_id, created_at DESC);"
            "CREATE INDEX IF NOT EXISTS idx_sandbox_snap_ckpt ON sandbox_snapshots(execution_id, checkpoint_id, created_at DESC);"
        ),
    ),
)

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SandboxSnapshot:
    """Immutable snapshot lineage record across local CoW, Docker, and remote sandboxes."""

    snapshot_id: str
    backend_id: str
    source_ref: str
    artifact_ref: str
    parent_snapshot_id: str | None = None
    execution_id: str | None = None
    checkpoint_id: str | None = None
    created_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SandboxSnapshotRegistry:
    """WAL SQLite / PostgreSQL registry linking sandbox filesystem snapshots to execution checkpoints."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        if db_path is None:
            from openprogram.state.paths import get_state_dir

            self.db_path = get_state_dir() / "sandbox_snapshots.sqlite"
        else:
            self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._closed = False
        self._store = store or open_relational_store("sandbox_snapshots", self.db_path)
        self._store.apply_migrations("sandbox_snapshots", _SNAPSHOT_MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._store.close()

    @staticmethod
    def _row_to_snapshot(row: Any) -> SandboxSnapshot:
        raw_meta = str(row["metadata_json"] or "{}")
        try:
            parsed = json.loads(raw_meta)
            meta = dict(parsed) if isinstance(parsed, dict) else {}
        except ValueError:
            meta = {}
        return SandboxSnapshot(
            snapshot_id=str(row["snapshot_id"]),
            backend_id=str(row["backend_id"]),
            source_ref=str(row["source_ref"]),
            artifact_ref=str(row["artifact_ref"]),
            parent_snapshot_id=str(row["parent_snapshot_id"]) if row["parent_snapshot_id"] else None,
            execution_id=str(row["execution_id"]) if row["execution_id"] else None,
            checkpoint_id=str(row["checkpoint_id"]) if row["checkpoint_id"] else None,
            created_at=float(row["created_at"]),
            metadata=meta,
        )

    def record(
        self,
        *,
        backend_id: str,
        source_ref: str,
        artifact_ref: str,
        snapshot_id: str | None = None,
        parent_snapshot_id: str | None = None,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: float | None = None,
    ) -> SandboxSnapshot:
        snap_id = str(snapshot_id or f"snap_{uuid.uuid4().hex[:12]}").strip()
        ts = float(created_at if created_at is not None else time.time())
        meta = dict(metadata or {})
        meta_json = json.dumps(meta, ensure_ascii=False, sort_keys=True, default=str)
        with self._lock:
            self._store.execute(
                """
                INSERT INTO sandbox_snapshots (
                    snapshot_id, backend_id, source_ref, artifact_ref,
                    parent_snapshot_id, execution_id, checkpoint_id, created_at, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(snapshot_id) DO UPDATE SET
                    backend_id = excluded.backend_id,
                    source_ref = excluded.source_ref,
                    artifact_ref = excluded.artifact_ref,
                    parent_snapshot_id = excluded.parent_snapshot_id,
                    execution_id = excluded.execution_id,
                    checkpoint_id = excluded.checkpoint_id,
                    created_at = excluded.created_at,
                    metadata_json = excluded.metadata_json
                """,
                (
                    snap_id,
                    str(backend_id),
                    str(source_ref),
                    str(artifact_ref),
                    str(parent_snapshot_id) if parent_snapshot_id else None,
                    str(execution_id) if execution_id else None,
                    str(checkpoint_id) if checkpoint_id else None,
                    ts,
                    meta_json,
                ),
            )
        return SandboxSnapshot(
            snapshot_id=snap_id,
            backend_id=str(backend_id),
            source_ref=str(source_ref),
            artifact_ref=str(artifact_ref),
            parent_snapshot_id=str(parent_snapshot_id) if parent_snapshot_id else None,
            execution_id=str(execution_id) if execution_id else None,
            checkpoint_id=str(checkpoint_id) if checkpoint_id else None,
            created_at=ts,
            metadata=meta,
        )

    def get(self, snapshot_id: str) -> SandboxSnapshot | None:
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM sandbox_snapshots WHERE snapshot_id = ? LIMIT 1",
                (str(snapshot_id),),
            )
        return self._row_to_snapshot(row) if row is not None else None

    def latest_for_execution(
        self,
        execution_id: str,
        *,
        checkpoint_id: str | None = None,
    ) -> SandboxSnapshot | None:
        with self._lock:
            if checkpoint_id:
                row = self._store.fetchone(
                    """
                    SELECT * FROM sandbox_snapshots
                    WHERE execution_id = ? AND checkpoint_id = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (str(execution_id), str(checkpoint_id)),
                )
                if row is not None:
                    return self._row_to_snapshot(row)
            row = self._store.fetchone(
                """
                SELECT * FROM sandbox_snapshots
                WHERE execution_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (str(execution_id),),
            )
        return self._row_to_snapshot(row) if row is not None else None

    def list_for_execution(self, execution_id: str) -> list[SandboxSnapshot]:
        with self._lock:
            rows = self._store.fetchall(
                """
                SELECT * FROM sandbox_snapshots
                WHERE execution_id = ?
                ORDER BY created_at ASC
                """,
                (str(execution_id),),
            )
        return [self._row_to_snapshot(r) for r in rows]

    def delete(self, snapshot_id: str) -> bool:
        with self._lock:
            cur = self._store.execute(
                "DELETE FROM sandbox_snapshots WHERE snapshot_id = ?",
                (str(snapshot_id),),
            )
            return int(cur.rowcount or 0) > 0

    def archive_snapshot_to_object_store(
        self,
        snapshot_id: str,
        *,
        object_store: ObjectStore | None = None,
        key_prefix: str = "sandbox_snapshots",
    ) -> dict[str, Any]:
        """Pack a local snapshot directory into a deterministic ``tar.gz`` and upload to :class:`ObjectStore`."""
        rec = self.get(snapshot_id)
        if rec is None:
            raise FileNotFoundError(f"snapshot not found: {snapshot_id}")
        raw, digest = pack_directory_tar_gz(rec.artifact_ref)
        store = object_store or open_object_store("sandbox_snapshots")
        clean_prefix = key_prefix.strip().strip("/")
        key = f"{clean_prefix}/{rec.snapshot_id}.tar.gz" if clean_prefix else f"{rec.snapshot_id}.tar.gz"
        meta = store.put(
            key,
            raw,
            content_type="application/gzip",
            metadata={"snapshot_id": rec.snapshot_id, "sha256": digest},
        )
        updated_meta = dict(rec.metadata)
        updated_meta.update({
            "object_store_key": meta.key,
            "object_store_backend": store.backend_name,
            "archive_sha256": digest,
            "archive_bytes": len(raw),
        })
        self.record(
            backend_id=rec.backend_id,
            source_ref=rec.source_ref,
            artifact_ref=rec.artifact_ref,
            snapshot_id=rec.snapshot_id,
            parent_snapshot_id=rec.parent_snapshot_id,
            execution_id=rec.execution_id,
            checkpoint_id=rec.checkpoint_id,
            created_at=rec.created_at,
            metadata=updated_meta,
        )
        return {
            "snapshot_id": rec.snapshot_id,
            "object_store_key": meta.key,
            "object_store_backend": store.backend_name,
            "archive_sha256": digest,
            "archive_bytes": len(raw),
        }

    def restore_snapshot_from_object_store(
        self,
        snapshot_id: str,
        target_dir: str | Path,
        *,
        object_store: ObjectStore | None = None,
    ) -> Path:
        """Fetch an archived snapshot ``tar.gz`` from :class:`ObjectStore`, verify integrity, and extract safely."""
        rec = self.get(snapshot_id)
        if rec is None:
            raise FileNotFoundError(f"snapshot not found: {snapshot_id}")
        store = object_store or open_object_store("sandbox_snapshots")
        key = str(rec.metadata.get("object_store_key") or f"sandbox_snapshots/{rec.snapshot_id}.tar.gz")
        raw = store.get(key)
        if raw is None:
            raise FileNotFoundError(f"snapshot archive missing in object store: {key}")
        expected_sha = rec.metadata.get("archive_sha256")
        if isinstance(expected_sha, str) and expected_sha:
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != expected_sha:
                raise ValueError(
                    f"snapshot archive checksum mismatch for {snapshot_id}: expected {expected_sha}, got {actual_sha}"
                )
        return unpack_directory_tar_gz(raw, target_dir)


_REGISTRY_LOCK = threading.Lock()
_REGISTRY: SandboxSnapshotRegistry | None = None


def get_sandbox_snapshot_registry() -> SandboxSnapshotRegistry:
    global _REGISTRY
    with _REGISTRY_LOCK:
        if _REGISTRY is None or _REGISTRY._closed:
            _REGISTRY = SandboxSnapshotRegistry()
        return _REGISTRY


def reset_sandbox_snapshot_registry() -> None:
    global _REGISTRY
    with _REGISTRY_LOCK:
        reg = _REGISTRY
        _REGISTRY = None
    if reg is not None:
        reg.close()


class LocalCowSandboxDriver:
    """Copy-on-Write workspace snapshot/fork driver (APFS clonefile, Btrfs/XFS reflink, copytree fallback)."""

    def __init__(self, *, system_name: str | None = None) -> None:
        self._system = (system_name or platform.system()).lower()

    @staticmethod
    def _clone_tree(src: Path, dst: Path, *, system_name: str, moved_to: Path | None = None) -> str:
        """Copy ``src`` to ``dst``, which the caller may rename to ``moved_to`` afterwards."""
        resolved_src = src.resolve()
        resolved_dst = dst.resolve()
        if not resolved_src.is_dir():
            raise ValueError(f"source directory does not exist: {str(src)!r}")
        if resolved_dst == resolved_src or resolved_dst.is_relative_to(resolved_src):
            raise ValueError("destination directory cannot be equal to or inside source directory")
        if dst.exists():
            raise FileExistsError(f"destination already exists: {str(dst)!r}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        flags = no_window_creation_flags()
        if system_name == "darwin":
            proc = subprocess.run(
                ["cp", "-cR", str(resolved_src), str(dst)],
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=flags,
            )
            if proc.returncode == 0:
                return "apfs_clone"
            if dst.exists():
                remove_tree(dst, ignore_errors=True)
        elif system_name == "linux":
            proc = subprocess.run(
                ["cp", "--reflink=auto", "-a", str(resolved_src), str(dst)],
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=flags,
            )
            if proc.returncode == 0:
                return "reflink"
            if dst.exists():
                remove_tree(dst, ignore_errors=True)
        # A command in the sandbox can write through a junction, so none leads out of the copy.
        copy_tree(resolved_src, dst, moved_to=moved_to, independent=True)
        return "copytree"

    def snapshot(
        self,
        source_dir: str | Path,
        dest_dir: str | Path,
        *,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
        snapshot_id: str | None = None,
        registry: SandboxSnapshotRegistry | None = None,
    ) -> dict[str, Any]:
        src = Path(source_dir).resolve()
        dst = Path(dest_dir).resolve()
        cow_mode = self._clone_tree(src, dst, system_name=self._system)
        reg = registry or get_sandbox_snapshot_registry()
        rec = reg.record(
            backend_id="local",
            source_ref=str(src),
            artifact_ref=str(dst),
            snapshot_id=snapshot_id,
            execution_id=execution_id,
            checkpoint_id=checkpoint_id,
            metadata={"cow_mode": cow_mode},
        )
        return {
            "snapshot_id": rec.snapshot_id,
            "backend_id": "local",
            "source_dir": str(src),
            "snapshot_dir": str(dst),
            "cow_mode": cow_mode,
        }

    def restore(self, snapshot_dir: str | Path, target_dir: str | Path) -> str:
        """Restore ``target_dir`` contents safely from ``snapshot_dir`` via atomic CoW stage-and-swap."""
        src = Path(snapshot_dir).resolve()
        dst = Path(target_dir).resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"snapshot directory not found: {src}")
        if src == dst or src.is_relative_to(dst) or dst.is_relative_to(src):
            raise ValueError(f"refusing destructive nested snapshot restore ({src} -> {dst})")
        dst.parent.mkdir(parents=True, exist_ok=True)
        suffix = uuid.uuid4().hex[:8]
        staging = dst.parent / f".restore_tmp_{dst.name}_{suffix}"
        backup = dst.parent / f".restore_bak_{dst.name}_{suffix}"
        try:
            mode = self._clone_tree(src, staging, system_name=self._system, moved_to=dst)
        except Exception:
            remove_tree(staging, ignore_errors=True)
            raise
        had_dst = dst.exists()
        try:
            if had_dst:
                replace_file(dst, backup)
            replace_file(staging, dst)
        except Exception:
            if had_dst and backup.exists() and not dst.exists():
                try:
                    replace_file(backup, dst)
                except OSError:
                    pass
            remove_tree(staging, ignore_errors=True)
            raise
        if had_dst and backup.exists():
            remove_tree(backup, ignore_errors=True)
        return mode

    def fork(
        self,
        snapshot_dir: str | Path,
        target_dir: str | Path,
        *,
        parent_snapshot_id: str | None = None,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
        registry: SandboxSnapshotRegistry | None = None,
    ) -> dict[str, Any]:
        src = Path(snapshot_dir).resolve()
        dst = Path(target_dir).resolve()
        cow_mode = self._clone_tree(src, dst, system_name=self._system)
        fork_snap_id = f"fork_{uuid.uuid4().hex[:12]}"
        reg = registry or get_sandbox_snapshot_registry()
        rec = reg.record(
            backend_id="local",
            source_ref=str(src),
            artifact_ref=str(dst),
            snapshot_id=fork_snap_id,
            parent_snapshot_id=parent_snapshot_id,
            execution_id=execution_id,
            checkpoint_id=checkpoint_id,
            metadata={"cow_mode": cow_mode, "forked": True},
        )
        return {
            "snapshot_id": rec.snapshot_id,
            "parent_snapshot_id": parent_snapshot_id,
            "snapshot_dir": str(src),
            "target_dir": str(dst),
            "cow_mode": cow_mode,
        }


class CowWarmForkPool:
    """Pre-forked APFS/reflink CoW worktree pool for sub-millisecond speculative branching."""

    def __init__(
        self,
        base_dir: str | Path,
        *,
        pool_size: int = 2,
        staging_root: str | Path | None = None,
        driver: LocalCowSandboxDriver | None = None,
    ) -> None:
        self.base_dir = Path(base_dir).resolve()
        if not self.base_dir.is_dir():
            raise FileNotFoundError(f"base directory not found: {self.base_dir}")
        self.pool_size = max(1, min(8, int(pool_size)))
        self._driver = driver or LocalCowSandboxDriver()
        if staging_root is not None:
            self.staging_root = Path(staging_root).resolve()
            self.staging_root.mkdir(parents=True, exist_ok=True)
            self._owns_root = False
        else:
            import tempfile

            self.staging_root = Path(tempfile.mkdtemp(prefix="op_cow_pool_")).resolve()
            self._owns_root = True
        if (
            self.staging_root == self.base_dir
            or self.staging_root.is_relative_to(self.base_dir)
            or self.base_dir.is_relative_to(self.staging_root)
        ):
            raise ValueError("staging_root and base_dir cannot be identical or nested")
        self._lock = threading.Lock()
        self._ready: list[Path] = []
        self._checked_out: set[Path] = set()
        self._closed = False

    def _spawn_fork(self) -> Path:
        target = self.staging_root / f"fork_{uuid.uuid4().hex[:12]}"
        self._driver.clone_directory(self.base_dir, target)
        return target

    def warm(self) -> int:
        created = 0
        with self._lock:
            if self._closed:
                return 0
            needed = max(0, self.pool_size - len(self._ready))
        for _ in range(needed):
            fork_dir = self._spawn_fork()
            keep = False
            with self._lock:
                if not self._closed and len(self._ready) < self.pool_size:
                    self._ready.append(fork_dir)
                    created += 1
                    keep = True
            if not keep:
                remove_tree(fork_dir, ignore_errors=True)
        return created

    def acquire(self) -> Path:
        fork_dir: Path | None = None
        with self._lock:
            if self._closed:
                raise RuntimeError("CowWarmForkPool is closed")
            if self._ready:
                fork_dir = self._ready.pop(0)
        if fork_dir is None:
            fork_dir = self._spawn_fork()
        with self._lock:
            self._checked_out.add(fork_dir)
        return fork_dir

    def release(self, fork_dir: str | Path, *, refill: bool = False) -> None:
        resolved = Path(fork_dir).resolve()
        with self._lock:
            self._checked_out.discard(resolved)
        if resolved != self.staging_root and resolved.is_relative_to(self.staging_root):
            remove_tree(resolved, ignore_errors=True)
        if refill:
            with self._lock:
                is_closed = self._closed
            if not is_closed:
                self.warm()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pending = list(self._ready) + list(self._checked_out)
            self._ready.clear()
            self._checked_out.clear()
        for p in pending:
            if p != self.staging_root and p.is_relative_to(self.staging_root):
                remove_tree(p, ignore_errors=True)
        if self._owns_root:
            remove_tree(self.staging_root, ignore_errors=True)

    async def awarm(self) -> int:
        return await asyncio.to_thread(self.warm)

    async def aacquire(self) -> Path:
        return await asyncio.to_thread(self.acquire)

    async def arelease(self, fork_dir: str | Path, *, refill: bool = False) -> None:
        await asyncio.to_thread(self.release, fork_dir, refill=refill)

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)


class PtySessionStream:
    """Async-safe interactive PTY stream wrapper (all blocking I/O runs via ``asyncio.to_thread``)."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        inherit_host_env: bool = True,
        cols: int = 120,
        rows: int = 36,
    ) -> None:
        self.argv = tuple(str(a) for a in argv)
        if not self.argv:
            raise ValueError("argv must not be empty")
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.inherit_host_env = bool(inherit_host_env)
        self.cols = max(10, int(cols))
        self.rows = max(4, int(rows))
        self._master_fd: int | None = None
        self._proc: subprocess.Popen[bytes] | TerminalProcess | None = None
        #: ``_proc`` in a Windows pseudo console.
        self._terminal: TerminalProcess | None = None
        self._tree: ProcessTreeOwner | None = None
        self._pipe_queue: queue.Queue[bytes | None] | None = None
        self._pipe_buf = bytearray()
        self._pipe_reader_thread: threading.Thread | None = None
        self._io_lock = threading.Lock()
        self._reader_done = threading.Condition(self._io_lock)
        self._active_readers = 0
        self._closed = False

    def _apply_winsize(self, fd: int, cols: int, rows: int) -> bool:
        try:
            import fcntl
            import termios

            winsize = struct.pack("HHHH", max(4, int(rows)), max(10, int(cols)), 0, 0)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
            return True
        except Exception:
            _log.debug("PTY winsize ioctl unsupported", exc_info=True)
            return False

    def _start_sync(self) -> None:
        if self._proc is not None:
            return
        if self.inherit_host_env:
            sub_env = {**os.environ, **self.env} if self.env else None
        else:
            sub_env = dict(self.env or {})
        try:
            import pty

            master_fd, slave_fd = pty.openpty()
            self._apply_winsize(slave_fd, self.cols, self.rows)
            try:
                self._proc = subprocess.Popen(
                    list(self.argv),
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    cwd=self.cwd,
                    env=sub_env,
                    start_new_session=True,
                    close_fds=True,
                    creationflags=no_window_creation_flags(),
                )
            except Exception:
                os.close(master_fd)
                os.close(slave_fd)
                raise
            os.close(slave_fd)
            self._master_fd = master_fd
        except (ImportError, OSError):
            popen = subprocess.Popen
            if os.name == "nt":
                # Git's bash.exe starts the real shell as a child, and every
                # process of the session holds the output pipe.
                self._tree = ProcessTreeOwner()
                popen = self._tree.popen
            if self._tree is not None and interactive_pty_available():
                from openprogram.host._platform.terminal_process import TerminalProcess

                self._proc = self._terminal = TerminalProcess(
                    self.argv, sub_env, cwd=self.cwd, cols=self.cols, rows=self.rows, tree=self._tree)
            else:
                self._proc = popen(
                    list(self.argv),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    cwd=self.cwd,
                    env=sub_env,
                    close_fds=True,
                    creationflags=no_window_creation_flags(),
                )
            terminal = self._terminal
            self._master_fd = None
            pq: queue.Queue[bytes | None] = queue.Queue(maxsize=128)
            self._pipe_queue = pq

            def _pump_pipe_stdout() -> None:
                proc = self._proc
                stdout = proc.stdout if proc is not None else None
                if stdout is None and terminal is None:
                    pq.put(None)
                    return
                try:
                    while not self._closed:
                        chunk = terminal.read() if terminal is not None else os.read(stdout.fileno(), 4096)
                        if not chunk:
                            break
                        while not self._closed:
                            try:
                                pq.put(chunk, timeout=0.1)
                                break
                            except queue.Full:
                                continue
                    while terminal is not None and terminal.read():
                        pass  # The console ends once its output is taken.
                except (OSError, ValueError):
                    _log.debug("PTY pipe reader stopped", exc_info=True)
                finally:
                    with self._io_lock:
                        try:
                            pq.put(None, timeout=0.1)
                        except queue.Full:
                            _log.debug("PTY pipe queue full on EOF")

            t = threading.Thread(target=_pump_pipe_stdout, name="pty-pipe-reader", daemon=True)
            t.start()
            self._pipe_reader_thread = t

    async def start(self) -> None:
        await asyncio.to_thread(self._start_sync)

    def _resize_sync(self, cols: int, rows: int) -> bool:
        self.cols = max(10, int(cols))
        self.rows = max(4, int(rows))
        if self._terminal is not None and not self._closed:
            self._terminal.resize(self.cols, self.rows)
            return True
        if self._master_fd is None or self._closed:
            return False
        return self._apply_winsize(self._master_fd, self.cols, self.rows)

    async def resize(self, cols: int, rows: int) -> bool:
        return await asyncio.to_thread(self._resize_sync, cols, rows)

    def _write_sync(self, raw: bytes) -> int:
        with self._io_lock:
            if self._closed or self._proc is None:
                return 0
            if self._master_fd is not None:
                return os.write(self._master_fd, raw)
            if self._terminal is not None:
                self._terminal.write(raw)
                return len(raw)
            if self._proc.stdin is not None:
                written = self._proc.stdin.write(raw)
                self._proc.stdin.flush()
                return int(written or 0)
            return 0

    async def write(self, data: bytes | str) -> int:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        return await asyncio.to_thread(self._write_sync, raw)

    def _read_chunk_sync(self, max_bytes: int, timeout_s: float) -> bytes:
        with self._io_lock:
            if self._closed:
                return b""
            limit = max(1, int(max_bytes))
            if self._master_fd is None and self._pipe_queue is not None:
                if self._pipe_buf:
                    out = bytes(self._pipe_buf[:limit])
                    del self._pipe_buf[:limit]
                    return out
                pq = self._pipe_queue
                fd = None
            else:
                pq = None
                fd = self._master_fd
                if fd is None:
                    return b""
            self._active_readers += 1
        try:
            if pq is not None:
                try:
                    item = pq.get(timeout=max(0.0, float(timeout_s)))
                except queue.Empty:
                    return b""
                if item is None:
                    with self._io_lock:
                        try:
                            pq.put_nowait(None)
                        except queue.Full:
                            _log.debug("PTY pipe queue already full at EOF")
                    return b""
                if len(item) <= limit:
                    return item
                with self._io_lock:
                    self._pipe_buf.extend(item[limit:])
                return item[:limit]
            assert fd is not None
            selector = selectors.DefaultSelector()
            try:
                selector.register(fd, selectors.EVENT_READ)
                events = selector.select(timeout=max(0.0, float(timeout_s)))
            except (OSError, ValueError):
                return b""
            finally:
                selector.close()
            if not events or self._closed:
                return b""
            try:
                return os.read(fd, limit)
            except OSError as exc:
                if exc.errno in {errno.EIO, errno.EBADF}:
                    return b""
                raise
        finally:
            with self._io_lock:
                self._active_readers = max(0, self._active_readers - 1)
                if self._active_readers == 0:
                    self._reader_done.notify_all()

    async def read_chunk(self, max_bytes: int = 4096, timeout_s: float = 0.2) -> bytes:
        return await asyncio.to_thread(self._read_chunk_sync, max_bytes, timeout_s)

    def _is_running_sync(self) -> bool:
        if self._terminal is not None:
            # The console writes out its last output after the program ended.
            return self._pipe_reader_thread is not None and self._pipe_reader_thread.is_alive()
        return self._proc is not None and self._proc.poll() is None

    async def stream_chunks(self, *, max_bytes: int = 4096, poll_timeout_s: float = 0.1) -> AsyncIterator[bytes]:
        while not self._closed:
            chunk = await self.read_chunk(max_bytes=max_bytes, timeout_s=poll_timeout_s)
            if chunk:
                yield chunk
                continue
            running = await asyncio.to_thread(self._is_running_sync)
            if not running:
                while tail := await self.read_chunk(max_bytes=max_bytes, timeout_s=0.01):
                    yield tail
                break

    def _terminate_proc_group(self, proc: subprocess.Popen[bytes]) -> None:
        if self._tree is not None:
            self._tree.terminate()
        if os.name == "posix" and hasattr(os, "killpg"):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=2.0)
                return
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=2.0)
                    return
                except Exception:
                    _log.debug("PTY process group kill failed; falling back", exc_info=True)
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                _log.debug("PTY process termination failed", exc_info=True)

    def _close_sync(self) -> int | None:
        with self._io_lock:
            self._closed = True
            proc = self._proc
        # On Windows a background process of a shell that already exited still
        # holds the output pipe, so its tree is ended as well.
        if proc is not None and (proc.poll() is None or self._tree is not None):
            self._terminate_proc_group(proc)
        with self._io_lock:
            deadline = time.monotonic() + 2.0
            while self._active_readers > 0:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    break
                self._reader_done.wait(timeout=rem)
            master_fd = self._master_fd
            self._master_fd = None
        if master_fd is not None:
            try:
                os.close(master_fd)
            except OSError:
                _log.debug("PTY master fd close failed", exc_info=True)
        elif self._terminal is not None:
            self._terminal.close()
        elif proc is not None:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        _log.debug("PTY pipe close failed", exc_info=True)
        return proc.returncode if proc is not None else None

    async def close(self) -> int | None:
        return await asyncio.to_thread(self._close_sync)


__all__ = [
    "CowWarmForkPool",
    "LocalCowSandboxDriver",
    "PtySessionStream",
    "SandboxSnapshot",
    "SandboxSnapshotRegistry",
    "get_sandbox_snapshot_registry",
    "reset_sandbox_snapshot_registry",
]
