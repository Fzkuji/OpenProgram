"""Create, list, and restore snapshots of the profile state dir.

Scope is an explicit allowlist of top-level entries under the state dir
(``~/.openprogram/`` or ``~/.openprogram-<profile>/``) — the things that
represent *what the user built*: memory workspace, sessions, config,
programs metadata, channel bindings, agents, skills, plugins.

Everything else is excluded by construction, because an allowlist can't
silently start capturing a new cache directory the way a denylist would.
Caches, trash, logs, locks/pids/ports, the web token, ``node_modules``,
and browser profiles are all regenerated on next start and would only
bloat the archive.

Credentials are the one deliberate opt-out: ``auth/`` and ``mcp_tokens/``
hold live secrets in file form and are skipped unless the user passes
``--include-credentials``, which prints a plaintext-credential warning.

Archives land in ``<state>/backups/`` as ``<profile>-<timestamp>.tar.gz``
with mode 0600. ``openprogram backup`` creates its snapshots here.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os

from openprogram.host._platform.filesystem import (
    O_BINARY, PRIVATE_DIRECTORY_MODE, deep_directory, is_directory_link, replace_file,
)
import secrets
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
from collections.abc import Iterable, Sequence
from contextlib import ExitStack, contextmanager
from datetime import date, datetime
from decimal import Decimal
import gzip
from pathlib import Path, PurePath
import re
from typing import Any

from openprogram.state.files.last_good import BACKUP_SUFFIX, UNREADABLE_SUFFIX
from openprogram.state.object_store import (
    ObjectMeta,
    ObjectStore,
    open_object_store,
    pack_directory_tar_gz,
    unpack_directory_tar_gz,
)

_log = logging.getLogger(__name__)

# Top-level entries worth preserving. Anything not listed is skipped.
# Keep this list in sync with docs/server/backup.html when it changes.
INCLUDED: tuple[str, ...] = (
    "memory",  # memory workspace (core.md, topics, timeline, ...)
    "session_aliases.json",
    "config.json",  # main configuration
    "cli-config.json",
    "keybindings.json",  # terminal UI key overrides
    "agents",  # per-agent definitions
    "agents.json",
    "programs_meta.json",
    "functions_meta.json",
    "program-sources.json",
    "channels",  # channel account state
    "bindings.json",  # channel <-> session bindings
    "skills",
    "skills.json",
    "plugins",
    "marketplaces.json",
    "mcp_servers.json",
    "models",
    "commands",
    "owner.json",
    "projects",
    "worktrees.json",
    "usage.db",  # usage/accounting history
    "harnesses.db",  # Claude Code and Codex calls, kept after their files are deleted
    "run_index.jsonl",  # which session each run belongs to
    "revisions.jsonl",  # Workflow versions and approvals
    "programs",  # installed programs and the user's own
    "workflows",  # the layout programs/ replaced, until it is migrated
    "applications",  # the layout programs/ replaced, until it is migrated
    "workflow_archives",  # archived versions of the user's Workflows
    "recordings",  # recorded Workflow demonstrations and provider recordings
    "scheduler",  # scheduled jobs
    "evals",  # evaluation suites and run reports
    "eval_cassettes",  # recorded deterministic eval cassettes
    "audit",  # tamper-evident audit chain database
    "security",  # dataflow taint ledger and security provenance policies
    "webhooks",  # outbound webhook subscriptions, DLQ, and inbound trigger rules
    "identity",  # org/workspace/project hierarchy and SCIM provisioning
    "always_on",  # always-on agents
    "memory-spaces",  # memory kept per agent
    "output-styles",
    "plugin-trust.json",
    "plugins-enabled.json",
    "conversations",  # one record (SQLite) and its files for each conversation
    "project-file-history",  # earlier versions of project documents
    "imports",  # which external sessions were imported, so none is imported twice
    "AGENTS.md",  # the user's instructions for every project
    "billing_periods.sqlite",  # metering/billing ledger database
    "sandbox_snapshots.sqlite",  # sandbox snapshot metadata store
    "workflows.sqlite",  # durable workflow engine store
    "api_files",  # tenant-scoped /v1/files uploads, batch results, and file metadata
    "api_batches",  # /v1/batches async job queue and status records
    "collab",  # multi-user session collaborators, steering leases & approval quorums
    "forge",  # GitHub App / GitLab / Linear forge connections and PR watchdog bindings
    "sandboxes",  # durable sandbox metadata, CoW workspaces, snapshots, and PR watchdog state
    "sandboxes.sqlite",  # durable managed sandbox lease registry
    "object_store",  # local filesystem object storage blobs when local backend is active
    "extension-pins.json",  # extension supply-chain SHA-256 trust pins
    "audit_siem_outbox.db",  # durable SIEM audit delivery outbox
)

# Whole top-level credential trees included only with --include-credentials.
# plugin-options holds each plugin's settings, which can be its API keys;
# web_push holds the key phones' notifications are signed with; gateway holds
# the model gateway's key, which harness configs written for the terminal
# carry, and the original harness settings it puts back.
CREDENTIAL_ENTRIES: tuple[str, ...] = (
    "auth",
    "mcp_tokens",
    "plugin-options",
    "web_push",
    "gateway",
    "api_keys.json",
    "api_keys.db",
    "secrets",
    "master.key",
    "master.keyring.json",
)

# Everything else the code writes at the top level: rebuilt on demand, only
# meaningful to the running process, or a secret that is never archived.
# A contract test fails when a new name is in none of the three tuples.
REGENERATED: tuple[str, ...] = (
    # downloads and caches
    "cache", "programs-cache", "program-dependencies", "extras", "voice", "node_modules", "repo_index",
    "folder-sizes.json", "skills_discovery.json", "latest-release.json", "update.last_check",
    "mcp",  # the download caches of MCP servers started with npx or uvx
    # results and history that only serve the current machine
    "tool_results", "browser-states", "chrome-profile", "computer-use", "cli-questions",
    "trash", "shadow-git", "logs", "telemetry", "user_errors.jsonl", "run-state", "mutation-locks",
    "file_operations.jsonl", "file_operations.lock",  # retry receipts, seven days
    "processes.db", "session-resources.db", "session-resources.changed", "active",  # what is running now
    "state_adapter.db",  # pluggable local KV/lock/counter state cache
    "catalog.sqlite", "catalog.lock", "search.sqlite", "search.lock",  # made from conversations/ again
    "release-source", "artifacts",
    "references",  # directory references' clones, cloned again from config.json
    # the installation itself
    "backups", "pitr", "runtime", "self-updates", "source-repo", "upgrade-state.json",
    "worktrees", "system-access-grant.json", "ssh", "source",
    "runtime-bytecode.json",  # left by versions that kept this record here; it is in the base now
    "desktop-shell",  # the development App's shell, built again when it is missing
    "deploy-checks",  # which checks this machine's development deploys leave out
    "deploy.json", ".refresh.lock",  # what the last development deploy did, and the one that runs
    # live process files and secrets that are issued again
    "web", "web.lock", "web.bootstrap.lock", "mcp_server_token", "browser-cdp-port", "browser-cdp.lock",
    "sandbox_hook_cwd",
    "worker.lock", "worker.log", "worker.pid", "worker.port", "worker.stop",
    "worker.handover", "worker.successor", "worker.successor.plist",  # one worker replacing another
    "worker-service.cmd",
    "web-port",  # the free port this machine had at the first start; chosen again
    "web-dev-upstream.json", "web-dev-live.log",  # local HMR live UI proxy state and log
    "tailnet",  # this computer's Tailscale node key; another computer signs in as itself
    "standalone",  # only in an exported application's own data folder (interfaces/standalone)
    ".restore.lock", ".restore-journal.d", ".restore-journal.json", ".write-test",
    ".master.key.lock", ".master.keyring.lock",
)

_MANIFEST_NAME = "backup-manifest.json"

# Never archived, even if nested inside an included entry.
# ``.trash`` holds deleted conversations that are being emptied, and
# ``topics.sqlite`` the words of the Topic files beside it.
_SKIP_NAMES = frozenset({"node_modules", "__pycache__", ".DS_Store", ".trash", "topics.sqlite"})
_SKIP_SUFFIXES = (".lock", ".pid", ".port", ".log", ".sock", "-wal", "-shm", "-journal")
_SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_RECORD_NAME = "record.sqlite"  # a conversation, see openprogram.state.store.record
_RUN_STATE_PRESERVED = ("approval_escalations.db", "workflows.sqlite")

# Hardened restore traversal uses POSIX ``dir_fd`` operations when the host
# exposes the complete set. Windows CPython does not, so it takes the explicit
# path-validation fallback below. This is a capability decision rather than a
# platform-name decision: a future runtime that adds the APIs automatically
# receives the stronger descriptor-relative implementation.
_RESTORE_DIR_FD_CAPABLE = all(
    function in os.supports_dir_fd
    # CPython records rename's capability; replace shares that implementation
    # but is not itself included in supports_dir_fd on POSIX.
    for function in (os.open, os.stat, os.unlink, os.rename)
)
_OWNER_FD_CAPABLE = hasattr(os, "geteuid") and hasattr(os, "fchmod")


def _credential_tree_member(relative: str) -> bool:
    parts = PurePath(relative).parts
    return bool(parts) and parts[0] in CREDENTIAL_ENTRIES


def _state_dir() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir()


def _profile_name() -> str:
    from openprogram.state.paths import get_active_profile

    return get_active_profile() or "default"


def backups_dir() -> Path:
    state = _state_dir()
    state.mkdir(parents=True, exist_ok=True)
    from openprogram.state.files.private import _ensure_private_directory

    directory = _ensure_private_directory(state / "backups", root=state)
    from openprogram.host._platform.filesystem import restrict_directory_to_user

    restrict_directory_to_user(directory)
    return directory


def _excluded(path: Path) -> bool:
    """True if this member should be left out of the archive."""
    if path.name in _SKIP_NAMES:
        return True
    if path.name.endswith(_SKIP_SUFFIXES):
        return True
    # A state file's recovery copies (<file>.bak, <file>.bad-<time>) are not
    # state, and a credential file's would carry its secrets past the
    # inventory's redaction (openprogram.state.files.last_good).
    if path.name.endswith(BACKUP_SUFFIX) or UNREADABLE_SUFFIX in path.name:
        return True
    # Symlinks and junctions are skipped rather than followed: a link out of the state
    # dir would silently pull unrelated (possibly huge, possibly secret)
    # trees into the archive.
    return is_directory_link(path)


def _entries_to_archive(state: Path, include_credentials: bool) -> list[str]:
    names = list(INCLUDED)
    if include_credentials:
        names += list(CREDENTIAL_ENTRIES)
    return [n for n in names if (state / n).exists()]


def _snapshot_sqlite_bytes(source: Path) -> bytes | None:
    """Safely snapshot a SQLite DB (including active WAL pages) via ``sqlite3.Connection.backup``."""
    if not source.is_file() or source.suffix.lower() not in _SQLITE_SUFFIXES:
        return None
    try:
        size = source.stat().st_size
    except OSError:
        return None
    if size == 0:
        return b""
    try:
        with source.open("rb") as handle:
            header = handle.read(16)
    except OSError:
        return None
    if header != b"SQLite format 3\x00":
        return None
    with tempfile.TemporaryDirectory(prefix="op-sqlite-snap-") as tmp_dir:
        snap_path = Path(tmp_dir) / "snapshot.db"
        if source.name == _RECORD_NAME:
            # An ordinary connection would fold its journal on closing, outside the lock of the record.
            from openprogram.state.store.record import Damaged, NeedsNewer, Record, copy

            try:
                copy(Record(source.parent), snap_path)
                return snap_path.read_bytes()
            except Damaged:
                return None  # archived as it is: a repair can still read most of it
            except NeedsNewer:
                pass
        src_conn = sqlite3.connect(str(source), timeout=10.0)
        dst_conn = sqlite3.connect(str(snap_path), timeout=10.0)
        try:
            src_conn.execute("PRAGMA busy_timeout=10000")
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return snap_path.read_bytes()


# Most of an archive is conversation logs. At this level they come out
# 1% larger than at the strongest one and take half the time to write.
COMPRESS_LEVEL = 6


def create_backup(
    include_credentials: bool = False,
    label: str | None = None,
    *,
    _lock_held: bool = False,
    object_store: ObjectStore | None = None,
    upload_remote: bool = False,
) -> Path:
    """Write a tar.gz of the in-scope state and return its path.

    Raises OSError if the archive can't be written or read back, or
    RestoreBusyError while a restore owns the profile state lock.
    """
    state = _state_dir()
    if not _lock_held:
        state.mkdir(parents=True, exist_ok=True)
        with _restore_state_lock(state):
            return create_backup(
                include_credentials=include_credentials,
                label=label,
                _lock_held=True,
                object_store=object_store,
                upload_remote=upload_remote,
            )
    out_dir = backups_dir()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    suffix = f"-{label}" if label else ""
    target = out_dir / f"{_profile_name()}{suffix}-{stamp}.tar.gz"

    from openprogram.models.auth.credentials import (
        SECRET_INVENTORY,
        backup_bytes,
        inventory_for_path,
    )
    from openprogram.state.files.private import _private_atomic_write

    included_secret_kinds: set[str] = set()
    redacted_secret_kinds: set[str] = set()
    excluded_secret_kinds: set[str] = set()

    def _selector_has_secret(node: object, parts: list[str]) -> bool:
        if not isinstance(node, dict) or not parts:
            return False
        head, *tail = parts
        if head == "*":
            return any(_selector_has_secret(value, tail) for value in node.values())
        if head not in node:
            return False
        if tail:
            return _selector_has_secret(node[head], tail)
        value = node[head]
        return (
            bool(value)
            if isinstance(value, (str, bytes, dict, list))
            else value is not None
        )

    def _entry_has_secret(entry, raw: bytes) -> bool:
        if entry.whole_file:
            return True
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return True
        return any(
            _selector_has_secret(payload, selector.split("."))
            for selector in entry.secret_fields
        )

    def _is_secret_writer_temporary(arcname: str) -> bool:
        if not arcname.endswith(".tmp"):
            return False
        if inventory_for_path(arcname[: -len(".tmp")]):
            return True
        parts = Path(arcname).parts
        if parts and parts[0] in {"auth", "mcp_tokens"}:
            return True
        return (
            len(parts) >= 5
            and parts[0] == "channels"
            and parts[-1].startswith("access-")
            and parts[-1].endswith(".json.tmp")
        )

    if not include_credentials:
        for top_name in CREDENTIAL_ENTRIES:
            credential_root = state / top_name
            if credential_root.is_file():
                arcname = credential_root.relative_to(state).as_posix()
                if not _excluded(credential_root) and not _is_secret_writer_temporary(arcname):
                    excluded_secret_kinds.update(
                        entry.kind
                        for entry in inventory_for_path(arcname)
                        if entry.backup_policy == "include_on_opt_in"
                    )
                continue
            if not credential_root.is_dir():
                continue
            for source in credential_root.rglob("*"):
                arcname = source.relative_to(state).as_posix()
                if (
                    not source.is_file()
                    or _excluded(source)
                    or _is_secret_writer_temporary(arcname)
                ):
                    continue
                excluded_secret_kinds.update(
                    entry.kind
                    for entry in inventory_for_path(arcname)
                    if entry.backup_policy == "include_on_opt_in"
                )

    def _add_path(tar: tarfile.TarFile, source: Path, arcname: str) -> None:
        if (
            _excluded(source)
            or _is_secret_writer_temporary(arcname)
            or (
                source.is_file()
                and _credential_tree_member(arcname)
                and not inventory_for_path(arcname)
            )
        ):
            return
        info = tar.gettarinfo(str(source), arcname=arcname)
        if info.issym() or info.islnk():
            return
        if info.isdir():
            tar.addfile(info)
            # A record comes before its files/, so that every file it names is archived too.
            for child in sorted(source.iterdir(), key=lambda item: (item.name != _RECORD_NAME, item.name)):
                _add_path(tar, child, f"{arcname}/{child.name}")
            return
        if not info.isfile():
            return

        inventory = inventory_for_path(arcname)
        if inventory:
            raw = source.read_bytes()
            archived = backup_bytes(
                arcname,
                raw,
                include_credentials=include_credentials,
            )
            if archived is None:
                excluded_secret_kinds.update(entry.kind for entry in inventory)
                return
            for entry in inventory:
                if not _entry_has_secret(entry, raw):
                    continue
                if entry.backup_policy == "never_backup":
                    redacted_secret_kinds.add(entry.kind)
                elif include_credentials:
                    included_secret_kinds.add(entry.kind)
                elif entry.backup_policy == "redact_default":
                    redacted_secret_kinds.add(entry.kind)
                else:
                    excluded_secret_kinds.add(entry.kind)
            if archived != raw:
                info.size = len(archived)
                tar.addfile(info, io.BytesIO(archived))
                return
        snap_bytes = _snapshot_sqlite_bytes(source)
        if snap_bytes is not None:
            info.size = len(snap_bytes)
            tar.addfile(info, io.BytesIO(snap_bytes))
            return
        tar.add(str(source), arcname=arcname, recursive=False)

    def _write_archive(handle) -> None:
        with tarfile.open(fileobj=handle, mode="w:gz", compresslevel=COMPRESS_LEVEL) as tar:
            for name in _entries_to_archive(state, include_credentials):
                _add_path(tar, deep_directory(state / name), name)
            run_state_dir = state / "run-state"
            if run_state_dir.is_dir():
                preserved = [
                    rel for rel in _RUN_STATE_PRESERVED if (run_state_dir / rel).is_file()
                ]
                if preserved:
                    dir_info = tar.gettarinfo(str(run_state_dir), arcname="run-state")
                    if dir_info.isdir():
                        tar.addfile(dir_info)
                        for rel in preserved:
                            _add_path(tar, run_state_dir / rel, f"run-state/{rel}")
            manifest = {
                "format_version": 1,
                "credential_opt_in": include_credentials,
                "credentials_included": bool(included_secret_kinds),
                "included_secret_kinds": sorted(included_secret_kinds),
                "redacted_secret_kinds": sorted(redacted_secret_kinds),
                "excluded_secret_kinds": sorted(excluded_secret_kinds),
                "credential_policy": {
                    "never_backed_up_secret_kinds": sorted(
                        {
                            entry.kind
                            for entry in SECRET_INVENTORY
                            if entry.backup_policy == "never_backup"
                        }
                    )
                },
            }
            payload = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
            info = tarfile.TarInfo(_MANIFEST_NAME)
            info.size = len(payload)
            info.mode = 0o600
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(payload))

    _private_atomic_write(target, _write_archive, root=state)
    from openprogram.host._platform.filesystem import restrict_to_user

    restrict_to_user(target)
    if object_store is not None or upload_remote:
        upload_backup_to_object_store(target, object_store=object_store)
    return target


def _archive_summary(path: Path) -> tuple[int, list[str]]:
    """Return (member count, sorted top-level names). Raises on unreadable."""
    with tarfile.open(path, "r:gz") as tar:
        names = [name for name in tar.getnames() if name != _MANIFEST_NAME]
    tops = sorted({n.split("/", 1)[0] for n in names})
    return len(names), tops


def _archive_carries_credentials(path: Path) -> bool:
    """Whether an archive was created with the explicit credential opt-in."""

    try:
        with tarfile.open(path, "r:gz") as tar:
            member = tar.extractfile(_MANIFEST_NAME)
            if member is None:
                return False
            manifest = json.loads(member.read())
    except (OSError, tarfile.TarError, json.JSONDecodeError):
        return False
    return bool(manifest.get("credential_opt_in"))


_JOURNAL_NAME = ".restore-journal.json"
_JOURNAL_DIR = ".restore-journal.d"
_RESTORE_LOCK = ".restore.lock"

# Bound at import so the journal keeps working when a test — or a fault
# injector — replaces these on the shared ``os`` module to exercise a
# credential-writer failure. The journal must record that failure, not
# inherit it.
_journal_write = os.write
_journal_fsync = os.fsync
_journal_replace = os.replace
_journal_unlink = os.unlink
_staging_open = os.open
_staging_write = os.write
_staging_fsync = os.fsync


def restore_journal_path(state: Path) -> Path:
    """Where the durable restore journal lives for one state root."""

    return Path(state) / _JOURNAL_NAME


class RestoreBusyError(RuntimeError):
    pass


class RestoreRollbackCompletedError(OSError):
    pass


@contextmanager
def _restore_state_lock(state: Path):
    from openprogram.host._platform import locking

    state = Path(state)
    lock = state / _RESTORE_LOCK
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(lock, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("restore lock failed validation")
        if not _OWNER_FD_CAPABLE:
            from openprogram.host._platform.filesystem import restrict_to_user

            restrict_to_user(lock)
        else:
            if info.st_uid != os.geteuid():
                raise OSError("restore lock failed validation")
            os.fchmod(descriptor, 0o600)
        try:
            locking.flock(descriptor, locking.LOCK_EX | locking.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            raise RestoreBusyError("another restore owns the state lock") from exc
        try:
            yield
        finally:
            locking.flock(descriptor, locking.LOCK_UN)
    finally:
        os.close(descriptor)


@contextmanager
def _restore_target_locks(state: Path, relative_paths: Iterable[str]):
    """Hold target writer locks in one stable order for a restore transaction."""

    from openprogram.state.files.private import _private_file_lock

    with ExitStack() as stack:
        for relative in sorted(set(relative_paths)):
            stack.enter_context(_private_file_lock(state / relative, root=state))
        yield


class _RestoreJournal:
    """Durable record of what a restore replaced, for reversal.

    Written before the first publish and fsynced after every entry, so a
    process killed at any point leaves enough on disk to put the old
    state back. Old copies live beside it under the same state root, so
    reversal is a same-filesystem rename.
    """

    def __init__(self, state: Path) -> None:
        self.state = Path(state)
        self.path = restore_journal_path(self.state)
        self.backup_dir = self.state / _JOURNAL_DIR
        self.entries: list[dict] = []
        self._backup_fd: int | None = None

    def start(self) -> None:
        try:
            os.mkdir(self.backup_dir, PRIVATE_DIRECTORY_MODE)
        except FileExistsError as exc:
            raise OSError("restore journal directory already exists") from exc
        if not _RESTORE_DIR_FD_CAPABLE:
            from openprogram.host._platform.filesystem import restrict_directory_to_user

            _validate_fallback_path(self.state, self.backup_dir, directory=True)
            restrict_directory_to_user(self.backup_dir)
            self._flush(complete=False)
            return
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        self._backup_fd = os.open(self.backup_dir, flags)
        try:
            info = os.fstat(self._backup_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise OSError("restore journal directory failed validation")
            os.fchmod(self._backup_fd, 0o700)
            self._flush(complete=False)
        except BaseException:
            self._close_backup_fd()
            raise

    def record(self, relative: str, previous: Path | None) -> None:
        self.entries.append(
            {
                "relative_path": relative,
                "previous": (
                    previous.relative_to(self.state).as_posix() if previous else None
                ),
                "existed": previous is not None,
            }
        )
        self._flush(complete=False)

    def preserve(self, relative: str, target: Path) -> Path | None:
        """Copy the current bytes aside so the publish can be reversed."""

        if not _RESTORE_DIR_FD_CAPABLE:
            return self._preserve_without_dir_fd(relative, target)
        if self._backup_fd is None:
            raise OSError("restore journal has not started")
        target_parts = PurePath(relative).parts
        root_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        root_flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        root = os.open(self.state, root_flags)
        parent = -1
        try:
            _verify_recovery_directory(root)
            parent = _open_recovery_directory(root, target_parts[:-1])
            try:
                before = os.stat(
                    target_parts[-1], dir_fd=parent, follow_symlinks=False
                )
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
                raise OSError("restore target is not a regular file")
            source_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            source_flags |= getattr(os, "O_CLOEXEC", 0)
            source = os.open(target_parts[-1], source_flags, dir_fd=parent)
        finally:
            os.close(root)
            if parent >= 0:
                os.close(parent)
        name = f"{len(self.entries):08d}.previous"
        destination_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        destination_flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        destination = -1
        try:
            opened = os.fstat(source)
            if (
                (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                or not stat.S_ISREG(opened.st_mode)
                or opened.st_uid != os.geteuid()
            ):
                raise OSError("restore source failed validation")
            destination = os.open(
                name, destination_flags, 0o600, dir_fd=self._backup_fd
            )
            while payload := os.read(source, 1024 * 1024):
                written = 0
                while written < len(payload):
                    count = _journal_write(destination, payload[written:])
                    if count <= 0:
                        raise OSError("restore preserve write made no progress")
                    written += count
            _journal_fsync(destination)
        finally:
            os.close(source)
            if destination >= 0:
                os.close(destination)
        return self.backup_dir / name

    def _preserve_without_dir_fd(self, relative: str, target: Path) -> Path | None:
        """Path-based preserve with reparse-point validation.

        CPython does not expose ``dir_fd`` traversal on Windows.  Validate
        every existing component before opening the file, then keep the
        rollback copy inside the private journal directory and open it with
        ``O_EXCL`` so an existing path is never followed or overwritten.
        """

        del relative
        try:
            _validate_fallback_path(self.state, target, regular=True)
        except FileNotFoundError:
            return None
        source = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        name = f"{len(self.entries):08d}.previous"
        previous = self.backup_dir / name
        destination = -1
        try:
            destination = os.open(
                previous,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o600,
            )
            while payload := os.read(source, 1024 * 1024):
                written = 0
                while written < len(payload):
                    count = _journal_write(destination, payload[written:])
                    if count <= 0:
                        raise OSError("restore preserve write made no progress")
                    written += count
            _journal_fsync(destination)
        finally:
            os.close(source)
            if destination >= 0:
                os.close(destination)
        from openprogram.host._platform.filesystem import restrict_to_user

        restrict_to_user(previous)
        return previous

    def finish(self) -> None:
        from openprogram.models.auth.credentials import inventory_for_path
        from openprogram.state.files.private import _read_private_bytes

        for entry in self.entries:
            relative = entry["relative_path"]
            if inventory_for_path(relative):
                _read_private_bytes(self.state / relative, root=self.state)
        self._flush(complete=True)
        self.discard()

    def discard(self) -> None:
        self._close_backup_fd()
        shutil.rmtree(self.backup_dir, ignore_errors=True)
        self.path.unlink(missing_ok=True)

    def _close_backup_fd(self) -> None:
        if self._backup_fd is not None:
            os.close(self._backup_fd)
            self._backup_fd = None

    def _flush(self, *, complete: bool) -> None:
        payload = json.dumps(
            {
                "format_version": 1,
                "complete": complete,
                "entries": self.entries,
            },
            indent=2,
        ).encode()
        # Deliberately not the credential writer: the journal is the thing
        # that must survive a failing credential publish, so it cannot share
        # the code path whose failure it exists to record.
        try:
            live = os.lstat(self.path)
        except FileNotFoundError:
            live = None
        if live is not None and (
            stat.S_ISLNK(live.st_mode) or not stat.S_ISREG(live.st_mode)
        ):
            raise OSError("restore journal is not a regular file")
        temporary = self.state / f".{_JOURNAL_NAME}.{secrets.token_hex(12)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(temporary, flags, 0o600)
        try:
            try:
                written = 0
                while written < len(payload):
                    count = _journal_write(descriptor, payload[written:])
                    if count <= 0:
                        raise OSError("restore journal write made no progress")
                    written += count
                _journal_fsync(descriptor)
            finally:
                os.close(descriptor)
            try:
                live = os.lstat(self.path)
            except FileNotFoundError:
                live = None
            if live is not None and (
                stat.S_ISLNK(live.st_mode) or not stat.S_ISREG(live.st_mode)
            ):
                raise OSError("restore journal is not a regular file")
            _journal_replace(temporary, self.path)
            if _RESTORE_DIR_FD_CAPABLE:
                directory = os.open(
                    self.state,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
                )
                try:
                    _journal_fsync(directory)
                finally:
                    os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


class UnrecoverableRestoreJournalError(OSError):
    pass


def recover_interrupted_restore(state: Path, *, _lock_held: bool = False) -> bool:
    """Reverse a restore that died mid-flight. Returns whether it acted.

    Safe to call repeatedly: a journal marked complete, or none at all,
    means the last restore either finished or never published, so there
    is nothing to undo.
    """

    state = Path(state)
    if not _lock_held:
        with _restore_state_lock(state):
            return recover_interrupted_restore(state, _lock_held=True)
    journal_file = restore_journal_path(state)
    try:
        before = os.lstat(journal_file)
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            raise UnrecoverableRestoreJournalError("restore journal is unsafe")
        descriptor = os.open(
            journal_file,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            opened = os.fstat(descriptor)
            if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise UnrecoverableRestoreJournalError("restore journal changed")
            chunks = []
            while chunk := os.read(descriptor, 1024 * 1024):
                chunks.append(chunk)
        finally:
            os.close(descriptor)
        record = json.loads(b"".join(chunks))
    except FileNotFoundError:
        return False
    except UnrecoverableRestoreJournalError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise UnrecoverableRestoreJournalError(
            "restore journal cannot be safely read"
        ) from exc

    # What it puts back can lie past Windows' 260 characters, as below.
    state = deep_directory(state)
    validated = _validate_restore_journal(record)
    if validated is None:
        raise UnrecoverableRestoreJournalError("restore journal schema is invalid")
    complete, entries = validated
    if complete:
        shutil.rmtree(state / _JOURNAL_DIR, ignore_errors=True)
        journal_file.unlink(missing_ok=True)
        return False

    from openprogram.state.files.private import PrivateAtomicWriteError

    try:
        with _restore_target_locks(
            state, (entry["relative_path"] for entry in entries)
        ):
            _reverse(state, entries)
    except PrivateAtomicWriteError as exc:
        if exc.code == "lock_timeout":
            raise
        raise UnrecoverableRestoreJournalError(
            "restore journal paths are unsafe"
        ) from None
    except _UnsafeRecoveryPath as exc:
        raise UnrecoverableRestoreJournalError(
            "restore journal paths are unsafe"
        ) from exc
    shutil.rmtree(state / _JOURNAL_DIR, ignore_errors=True)
    journal_file.unlink(missing_ok=True)
    return True


def _validate_restore_journal(record: object) -> tuple[bool, list[dict]] | None:
    if not isinstance(record, dict) or record.get("format_version") != 1:
        return None
    if isinstance(record.get("format_version"), bool):
        return None
    complete = record.get("complete")
    entries = record.get("entries")
    if not isinstance(complete, bool) or not isinstance(entries, list):
        return None
    validated: list[dict] = []
    relative_paths: set[str] = set()
    previous_paths: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {
            "relative_path",
            "previous",
            "existed",
        }:
            return None
        relative = entry["relative_path"]
        existed = entry["existed"]
        previous = entry["previous"]
        if not _safe_relative_path(relative) or not isinstance(existed, bool):
            return None
        if relative in relative_paths:
            return None
        relative_paths.add(relative)
        if existed:
            if not isinstance(previous, str) or not _safe_relative_path(previous):
                return None
            if PurePath(previous).parts[0] != _JOURNAL_DIR:
                return None
            expected_previous = f"{_JOURNAL_DIR}/{index:08d}.previous"
            if previous != expected_previous or previous in previous_paths:
                return None
            previous_paths.add(previous)
        elif previous is not None:
            return None
        validated.append(entry)
    return complete, validated


def _safe_relative_path(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    path = PurePath(value)
    return not path.is_absolute() and all(part not in ("", ".", "..") for part in path.parts)


class _UnsafeRecoveryPath(Exception):
    pass


def _reverse(state: Path, entries: list[dict]) -> None:
    if not _RESTORE_DIR_FD_CAPABLE:
        _reverse_without_dir_fd(state, entries)
        return
    prepared = _prepare_recovery_entries(state, entries)
    try:
        for target_parent, target_name, existed, source in reversed(prepared):
            if existed:
                assert source is not None
                _restore_opened_source(source, target_parent, target_name)
            else:
                try:
                    os.unlink(target_name, dir_fd=target_parent)
                except FileNotFoundError:
                    pass
                _journal_fsync(target_parent)
    finally:
        for target_parent, _target_name, _existed, source in prepared:
            os.close(target_parent)
            if source is not None:
                os.close(source)


def _reparse_point(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    marker = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & marker)


def _validate_fallback_path(
    root: Path,
    path: Path,
    *,
    regular: bool = False,
    directory: bool = False,
) -> os.stat_result:
    """Validate an existing path below ``root`` without following
    symlinks, junctions, or other reparse points.

    Windows has no Python ``dir_fd`` API, so this is the platform-specific
    containment contract used by restore journalling and rollback.
    """

    root = Path(root).resolve()
    candidate = Path(path).absolute()
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise _UnsafeRecoveryPath from exc
    current = root
    root_info = os.lstat(current)
    if _reparse_point(root_info) or not stat.S_ISDIR(root_info.st_mode):
        raise _UnsafeRecoveryPath
    for index, part in enumerate(relative.parts):
        current = current / part
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or _reparse_point(info):
            raise _UnsafeRecoveryPath
        if index < len(relative.parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise _UnsafeRecoveryPath
    info = os.lstat(candidate)
    if regular and not stat.S_ISREG(info.st_mode):
        raise _UnsafeRecoveryPath
    if directory and not stat.S_ISDIR(info.st_mode):
        raise _UnsafeRecoveryPath
    return info


def _reverse_without_dir_fd(state: Path, entries: list[dict]) -> None:
    """Reverse a restore using validated path operations.

    All paths come from the already schema-validated journal.  Existing
    components are revalidated immediately before each operation so a
    junction or symlink cannot redirect recovery outside the state root.
    """

    state = Path(state).resolve()
    prepared: list[tuple[Path, bool, Path | None]] = []
    try:
        for entry in entries:
            target = state / Path(entry["relative_path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            _validate_fallback_path(state, target.parent, directory=True)
            if target.exists() or target.is_symlink():
                _validate_fallback_path(state, target, regular=True)
            previous = None
            if entry["existed"]:
                previous = state / Path(entry["previous"])
                _validate_fallback_path(state, previous, regular=True)
            prepared.append((target, entry["existed"], previous))
    except (OSError, _UnsafeRecoveryPath) as exc:
        raise _UnsafeRecoveryPath from exc

    for target, existed, previous in reversed(prepared):
        if existed:
            assert previous is not None
            _restore_path_source(previous, target, root=state)
        else:
            try:
                _validate_fallback_path(state, target, regular=True)
                _journal_unlink(target)
            except FileNotFoundError:
                pass


def _restore_path_source(source: Path, target: Path, *, root: Path) -> None:
    """Restore one fallback rollback copy without the public credential writer.

    The journal primitives are bound at import time so rollback still works
    when a writer fault injector (or a real broken writer dependency) replaces
    ``os.write``, ``os.fsync``, or ``os.replace`` on the shared module.
    """

    _validate_fallback_path(root, source, regular=True)
    _validate_fallback_path(root, target.parent, directory=True)
    temporary = target.parent / f".{target.name}.{secrets.token_hex(12)}.rollback"
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    target_fd = -1
    published = False
    try:
        target_fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        while payload := os.read(source_fd, 1024 * 1024):
            written = 0
            while written < len(payload):
                count = _journal_write(target_fd, payload[written:])
                if count <= 0:
                    raise OSError("restore rollback write made no progress")
                written += count
        _journal_fsync(target_fd)
        os.close(target_fd)
        target_fd = -1
        _journal_replace(temporary, target)
        published = True
        from openprogram.host._platform.filesystem import restrict_to_user

        restrict_to_user(target)
    finally:
        os.close(source_fd)
        if target_fd >= 0:
            os.close(target_fd)
        if not published:
            try:
                _journal_unlink(temporary)
            except FileNotFoundError:
                pass


def _prepare_recovery_entries(
    state: Path, entries: list[dict]
) -> list[tuple[int, str, bool, int | None]]:
    prepared: list[tuple[int, str, bool, int | None]] = []
    root_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    root_flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        root = os.open(state, root_flags)
        _verify_recovery_directory(root)
        for entry in entries:
            target_parts = PurePath(entry["relative_path"]).parts
            target_parent = _open_recovery_directory(root, target_parts[:-1])
            source = None
            try:
                _verify_recovery_target_at(
                    target_parent, target_parts[-1], entry["existed"]
                )
                if entry["existed"]:
                    source_parts = PurePath(entry["previous"]).parts
                    source_parent = _open_recovery_directory(root, source_parts[:-1])
                    try:
                        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                        flags |= getattr(os, "O_CLOEXEC", 0)
                        source = os.open(
                            source_parts[-1], flags, dir_fd=source_parent
                        )
                        info = os.fstat(source)
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_uid != os.geteuid()
                            or stat.S_IMODE(info.st_mode) != 0o600
                        ):
                            raise _UnsafeRecoveryPath
                    finally:
                        os.close(source_parent)
                prepared.append(
                    (target_parent, target_parts[-1], entry["existed"], source)
                )
            except BaseException:
                os.close(target_parent)
                if source is not None:
                    os.close(source)
                raise
    except (OSError, _UnsafeRecoveryPath) as exc:
        for target_parent, _target_name, _existed, source in prepared:
            os.close(target_parent)
            if source is not None:
                os.close(source)
        raise _UnsafeRecoveryPath from exc
    finally:
        if "root" in locals():
            os.close(root)
    return prepared


def _open_recovery_directory(root: int, parts: tuple[str, ...]) -> int:
    current = os.dup(root)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        for part in parts:
            following = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = following
            _verify_recovery_directory(current)
        return current
    except BaseException:
        os.close(current)
        raise


def _verify_recovery_directory(descriptor: int) -> None:
    info = os.fstat(descriptor)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise _UnsafeRecoveryPath


def _verify_recovery_target_at(parent: int, name: str, existed: bool) -> None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if existed:
            raise _UnsafeRecoveryPath
        return
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
    ):
        raise _UnsafeRecoveryPath


def _restore_opened_source(source: int, parent: int, target_name: str) -> None:
    temporary = f".{target_name}.{secrets.token_hex(12)}.rollback"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(temporary, flags, 0o600, dir_fd=parent)
    published = False
    try:
        os.lseek(source, 0, os.SEEK_SET)
        while payload := os.read(source, 1024 * 1024):
            written = 0
            while written < len(payload):
                count = _journal_write(descriptor, payload[written:])
                if count <= 0:
                    raise OSError("restore rollback write made no progress")
                written += count
        _journal_fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        _journal_replace(
            temporary,
            target_name,
            src_dir_fd=parent,
            dst_dir_fd=parent,
        )
        published = True
        _journal_fsync(parent)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if not published:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def _publish_restored(target: Path, payload: bytes, *, root: Path) -> None:
    """Publish one validated member through the shared private writer."""

    from openprogram.state.files.private import _private_atomic_write

    _private_atomic_write(target, lambda handle: handle.write(payload), root=root)


def restore_archive(
    archive: Path, state: Path, *, _lock_held: bool = False
) -> list[str]:
    """Validate an archive completely, then publish it or change nothing.

    Every member is extracted into a staging directory beside the state
    root — same filesystem, so publication is a rename — and validated
    there: containment, member type, registered-secret JSON shape, and
    manifest presence. Only once the whole archive passes does anything
    become visible, and each publish is journalled so a mid-restore
    failure reverses the targets already written.
    """

    from openprogram.models.auth.credentials import (
        backup_bytes,
        inventory_for_path,
        preserve_local_secret_bytes,
    )
    from openprogram.state.files.private import _read_private_bytes

    state = Path(state).resolve()
    if not _lock_held:
        with _restore_state_lock(state):
            return restore_archive(archive, state, _lock_held=True)
    recover_interrupted_restore(state, _lock_held=True)
    # Document history and file recovery are archived from below 260
    # characters on Windows, and the writers add to a name.
    state = deep_directory(state)

    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        member_names = [member.name for member in members]
        if len(member_names) != len(set(member_names)):
            raise tarfile.TarError("duplicate member name in archive")
        names = set(member_names)
        if _MANIFEST_NAME not in names:
            raise tarfile.TarError("archive has no manifest; refusing to restore")
        manifest_source = tar.extractfile(_MANIFEST_NAME)
        if manifest_source is None:
            raise tarfile.TarError("archive manifest cannot be read")
        try:
            manifest = json.loads(manifest_source.read())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise tarfile.TarError("archive manifest is not valid JSON") from exc
        if (
            not isinstance(manifest, dict)
            or type(manifest.get("format_version")) is not int
            or manifest.get("format_version") != 1
            or not isinstance(manifest.get("credential_opt_in"), bool)
        ):
            raise tarfile.TarError("archive manifest has an unsupported schema")
        credential_opt_in = manifest["credential_opt_in"]

        staged: list[tuple[str, bytes, tuple]] = []
        for member in members:
            if member.name == _MANIFEST_NAME:
                continue
            if member.issym() or member.islnk():
                raise tarfile.TarError(f"link member in archive: {member.name}")
            target = (state / member.name).resolve()
            if not str(target).startswith(str(state) + os.sep):
                raise tarfile.TarError(f"unsafe path in archive: {member.name}")
            if member.isdir():
                continue
            if not member.isfile():
                raise tarfile.TarError(
                    f"unsupported member type in archive: {member.name}"
                )

            inventory = inventory_for_path(member.name)
            if _credential_tree_member(member.name) and not inventory:
                raise tarfile.TarError(
                    f"credential inventory does not recognize: {member.name}"
                )
            if any(
                entry.whole_file and entry.backup_policy == "never_backup"
                for entry in inventory
            ):
                continue
            source = tar.extractfile(member)
            if source is None:
                raise tarfile.TarError(f"cannot read archive member: {member.name}")
            payload = source.read()
            if inventory:
                if not credential_opt_in:
                    safe_payload = backup_bytes(member.name, payload, include_credentials=False)
                    if safe_payload is None:
                        raise tarfile.TarError(
                            "credential_opt_in does not authorize secret member: "
                            f"{member.name}"
                        )
                    try:
                        original_value = json.loads(payload)
                        safe_value = json.loads(safe_payload)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        original_value = payload
                        safe_value = safe_payload
                    if original_value != safe_value and _has_secret_material(
                        original_value, safe_value
                    ):
                        raise tarfile.TarError(
                            "credential_opt_in does not authorize secret fields: "
                            f"{member.name}"
                        )
                # A registered JSON secret file must parse before
                # publication: publishing unparseable bytes over a live
                # credential turns a corrupt archive into a lost one.
                # Line-oriented members (a profile ``.env``) have no JSON
                # shape to check, so only their containment and type gate.
                if member.name.endswith(".json"):
                    try:
                        json.loads(payload)
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise tarfile.TarError(
                            f"registered secret member is not valid JSON: "
                            f"{member.name}"
                        ) from exc
            staged.append((member.name, payload, inventory))

    staging = Path(tempfile.mkdtemp(prefix=".restore-staging-", dir=state.parent))
    try:
        from openprogram.host._platform.filesystem import restrict_directory_to_user

        restrict_directory_to_user(staging)
        if os.stat(staging).st_dev != os.stat(state).st_dev:
            raise OSError("restore staging is not on the state filesystem")
        staged_files: list[tuple[str, Path, tuple]] = []
        for index, (relative, payload, inventory) in enumerate(staged):
            staged_file = staging / f"{index:08d}.payload"
            descriptor = _staging_open(
                staged_file,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | O_BINARY,
                0o600,
            )
            try:
                written = 0
                while written < len(payload):
                    count = _staging_write(descriptor, payload[written:])
                    if count <= 0:
                        raise OSError("restore staging write made no progress")
                    written += count
                _staging_fsync(descriptor)
            finally:
                os.close(descriptor)
            staged_files.append((relative, staged_file, inventory))
        if _RESTORE_DIR_FD_CAPABLE:
            directory = _staging_open(
                staging, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                _staging_fsync(directory)
            finally:
                os.close(directory)

        with _restore_target_locks(
            state, (relative for relative, _path, _inventory in staged_files)
        ):
            journal = _RestoreJournal(state)
            journal.start()
            published: list[str] = []
            try:
                for relative, staged_file, inventory in staged_files:
                    payload = staged_file.read_bytes()
                    target = state / relative
                    from openprogram.state.files.private import _ensure_private_directory

                    _ensure_private_directory(target.parent, root=state)
                    if inventory and all(not entry.whole_file for entry in inventory):
                        payload = preserve_local_secret_bytes(
                            relative,
                            payload,
                            _read_private_bytes(target, root=state),
                        )
                    journal.record(relative, journal.preserve(relative, target))
                    _publish_restored(target, payload, root=state)
                    if target.suffix.lower() in _SQLITE_SUFFIXES:
                        for sidecar in ("-wal", "-shm"):
                            target.with_name(target.name + sidecar).unlink(missing_ok=True)
                    published.append(relative)
                for relative, _staged_file, expected_inventory in staged_files:
                    if not expected_inventory:
                        continue
                    if inventory_for_path(relative) != expected_inventory:
                        raise OSError(
                            f"credential inventory changed during restore: {relative}"
                        )
                    _read_private_bytes(state / relative, root=state)
                journal.finish()
            except BaseException as exc:
                _reverse(state, journal.entries)
                journal.discard()
                if not isinstance(exc, Exception):
                    raise
                raise RestoreRollbackCompletedError(
                    "publication failed; rollback complete"
                ) from exc
        return published
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _has_secret_material(original: object, redacted: object) -> bool:
    """Whether redaction removed a non-empty value from a mixed file."""

    if isinstance(original, dict) and isinstance(redacted, dict):
        for key, value in original.items():
            if key not in redacted:
                if _nonempty_secret_value(value):
                    return True
            elif _has_secret_material(value, redacted[key]):
                return True
        return False
    return False


def _nonempty_secret_value(value: object) -> bool:
    if isinstance(value, dict):
        return any(_nonempty_secret_value(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_nonempty_secret_value(item) for item in value)
    return value not in (None, "", False)


def pitr_dir(state_dir: Path | str | None = None) -> Path:
    """Return the Point-In-Time Recovery (PITR) checkpoint directory under state."""
    state = Path(state_dir) if state_dir is not None else _state_dir()
    state.mkdir(parents=True, exist_ok=True)
    from openprogram.state.files.private import _ensure_private_directory

    directory = _ensure_private_directory(state / "pitr", root=state)
    from openprogram.host._platform.filesystem import restrict_directory_to_user

    restrict_directory_to_user(directory)
    return directory


def _collect_live_sqlite_targets(state: Path) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for name in INCLUDED:
        entry = state / name
        if entry.is_file() and entry.suffix.lower() in _SQLITE_SUFFIXES:
            rel = entry.relative_to(state).as_posix()
            if rel not in seen:
                seen.add(rel)
                targets.append((rel, entry))
        elif entry.is_dir():
            for candidate in sorted(entry.rglob("*")):
                if candidate.is_file() and candidate.suffix.lower() in _SQLITE_SUFFIXES:
                    rel = candidate.relative_to(state).as_posix()
                    if rel not in seen:
                        seen.add(rel)
                        targets.append((rel, candidate))
    run_state = state / "run-state"
    for rel_db in _RUN_STATE_PRESERVED:
        candidate = run_state / rel_db
        if candidate.is_file():
            rel = f"run-state/{rel_db}"
            if rel not in seen:
                seen.add(rel)
                targets.append((rel, candidate))
    return targets


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CKPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,127}$")


def _quote_sql_ident(name: str) -> str:
    clean = str(name or "").strip()
    if not _IDENT_RE.fullmatch(clean):
        raise ValueError(f"unsafe SQL identifier: {name!r}")
    return f'"{clean}"'


def _encode_pg_value(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {"__op_bytes_b64__": base64.b64encode(bytes(val)).decode("ascii")}
    if isinstance(val, datetime):
        return {"__op_datetime__": val.isoformat()}
    if isinstance(val, date):
        return {"__op_date__": val.isoformat()}
    if isinstance(val, Decimal):
        return {"__op_decimal__": str(val)}
    if isinstance(val, dict):
        return {str(k): _encode_pg_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_encode_pg_value(v) for v in val]
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    return str(val)


def _decode_pg_value(val: Any) -> Any:
    if isinstance(val, dict):
        if len(val) == 1:
            if "__op_bytes_b64__" in val and isinstance(val["__op_bytes_b64__"], str):
                return base64.b64decode(val["__op_bytes_b64__"].encode("ascii"))
            if "__op_datetime__" in val and isinstance(val["__op_datetime__"], str):
                return datetime.fromisoformat(val["__op_datetime__"])
            if "__op_date__" in val and isinstance(val["__op_date__"], str):
                return date.fromisoformat(val["__op_date__"])
            if "__op_decimal__" in val and isinstance(val["__op_decimal__"], str):
                return Decimal(val["__op_decimal__"])
        return {k: _decode_pg_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_decode_pg_value(v) for v in val]
    return val


def _snapshot_postgres_logical(
    store: Any,
    *,
    tables: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Capture an ordered, type-preserving logical snapshot of relational tables."""
    dialect = str(getattr(store, "dialect", "sqlite"))
    if tables is not None:
        table_names = [str(t) for t in tables]
    elif dialect == "postgres":
        trows = store.fetchall(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' "
            "ORDER BY table_name ASC"
        )
        table_names = [str(r["table_name"]) for r in trows]
    else:
        trows = store.fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name ASC"
        )
        table_names = [str(r["name"]) for r in trows]

    wal_lsn: str | None = None
    table_dump: dict[str, dict[str, Any]] = {}

    def _capture_tables() -> None:
        nonlocal wal_lsn
        if dialect == "postgres":
            try:
                lsn_row = store.fetchone("SELECT pg_current_wal_lsn()::text AS lsn")
                if lsn_row is not None and lsn_row["lsn"]:
                    wal_lsn = str(lsn_row["lsn"])
            except Exception:
                wal_lsn = None

        for tbl in table_names:
            q_tbl = _quote_sql_ident(tbl)
            rows = store.fetchall(f"SELECT * FROM {q_tbl}")
            if rows:
                cols = [str(c) for c in rows[0].keys()]
                for col in cols:
                    _quote_sql_ident(col)
                encoded_rows = [
                    {col: _encode_pg_value(row[col]) for col in cols}
                    for row in rows
                ]
            else:
                cols = []
                encoded_rows = []
            table_dump[tbl] = {
                "columns": cols,
                "row_count": len(encoded_rows),
                "rows": encoded_rows,
            }

    if dialect == "postgres":
        with store.transaction():
            store.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            _capture_tables()
    else:
        _capture_tables()

    return {
        "format_version": 1,
        "dialect": dialect,
        "wal_lsn": wal_lsn,
        "tables": table_dump,
    }


def _adapt_pg_jsonb_param(val: Any) -> Any:
    try:
        from psycopg.types.json import Jsonb  # type: ignore[import-not-found]

        return Jsonb(val)
    except ImportError:
        return json.dumps(val, ensure_ascii=False, sort_keys=True, default=str)


def _decompress_gzip_bounded(raw_gz: bytes, *, max_bytes: int = 256 * 1024 * 1024) -> bytes:
    buf = io.BytesIO(raw_gz)
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=buf, mode="rb") as gz:
        while True:
            part = gz.read(65536)
            if not part:
                break
            total += len(part)
            if total > max_bytes:
                raise ValueError(f"compressed PITR payload exceeds uncompressed limit of {max_bytes} bytes")
            chunks.append(part)
    return b"".join(chunks)


def _restore_postgres_logical(payload: dict[str, Any], store: Any) -> list[str]:
    """Restore logical relational table snapshots inside a single atomic transaction."""
    tables = payload.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("corrupt postgres logical PITR payload: missing tables")
    dialect = str(getattr(store, "dialect", "sqlite"))
    restored: list[str] = []
    sorted_names = sorted(tables)

    with store.transaction():
        if dialect == "postgres":
            store.execute("SET CONSTRAINTS ALL DEFERRED")
            if sorted_names:
                q_all = ", ".join(_quote_sql_ident(str(t)) for t in sorted_names)
                store.execute(f"TRUNCATE TABLE {q_all} CASCADE")
        for tbl_name in sorted_names:
            q_tbl = _quote_sql_ident(str(tbl_name))
            spec = tables[tbl_name]
            if not isinstance(spec, dict):
                raise ValueError(f"corrupt table snapshot entry for {tbl_name!r}")
            if dialect != "postgres":
                store.execute(f"DELETE FROM {q_tbl}")
            raw_rows = spec.get("rows") or []
            if not isinstance(raw_rows, list):
                raise ValueError(f"corrupt rows list for {tbl_name!r}")
            spec_cols = spec.get("columns")
            inserted_cols: list[str] = [str(c) for c in spec_cols] if isinstance(spec_cols, list) and spec_cols else []
            for raw_row in raw_rows:
                if not isinstance(raw_row, dict):
                    raise ValueError(f"corrupt row dict for {tbl_name!r}")
                cols = (
                    [str(c) for c in spec_cols]
                    if isinstance(spec_cols, list) and spec_cols
                    else [str(c) for c in raw_row.keys()]
                )
                if not cols:
                    continue
                if not inserted_cols:
                    inserted_cols = list(cols)
                col_sql = ", ".join(_quote_sql_ident(c) for c in cols)
                placeholders = ", ".join("?" for _ in cols)
                vals: list[Any] = []
                for col in cols:
                    dec = _decode_pg_value(raw_row.get(col))
                    if dialect == "postgres" and isinstance(dec, (dict, list)):
                        vals.append(_adapt_pg_jsonb_param(dec))
                    else:
                        vals.append(dec)
                store.execute(
                    f"INSERT INTO {q_tbl} ({col_sql}) VALUES ({placeholders})",
                    tuple(vals),
                )
            if dialect == "postgres":
                for col in inserted_cols:
                    q_col = _quote_sql_ident(col)
                    try:
                        seq_row = store.fetchone(
                            "SELECT pg_get_serial_sequence(?, ?) AS seq",
                            (str(tbl_name), col),
                        )
                        if seq_row is not None and seq_row["seq"]:
                            store.execute(
                                f"SELECT setval(?, COALESCE((SELECT MAX({q_col}) FROM {q_tbl}), 1), (SELECT MAX({q_col}) IS NOT NULL FROM {q_tbl}))",
                                (str(seq_row["seq"]),),
                            )
                    except Exception:
                        _log.debug("serial sequence reset skipped for %s.%s", tbl_name, col, exc_info=True)
            restored.append(f"postgres:{tbl_name}")
    return restored


def create_pitr_checkpoint(
    label: str | None = None,
    *,
    state_dir: Path | str | None = None,
    postgres_store: Any | None = None,
    postgres_tables: Sequence[str] | None = None,
) -> dict[str, object]:
    """Capture an atomic online WAL-consistent PITR checkpoint of SQLite DBs and Postgres state."""
    from openprogram.state.relational import RelationalStore, configured_relational_dialect

    state = Path(state_dir).resolve() if state_dir is not None else _state_dir().resolve()
    root = pitr_dir(state)
    with _restore_state_lock(state):
        created_at = time.time()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(created_at))
        clean_label = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in (label or "")).strip("_")
        suffix = f"-{clean_label}" if clean_label else ""
        ckpt_id = f"ckpt-{stamp}-{secrets.token_hex(4)}{suffix}"
        ckpt_path = root / ckpt_id
        ckpt_path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)

        db_records: dict[str, dict[str, object]] = {}
        for rel, source in _collect_live_sqlite_targets(state):
            snap = _snapshot_sqlite_bytes(source)
            if snap is None:
                continue
            dest = ckpt_path / rel
            dest.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            dest.write_bytes(snap)
            os.chmod(dest, 0o600)
            db_records[rel] = {
                "sha256": hashlib.sha256(snap).hexdigest(),
                "size": len(snap),
            }

        postgres_meta: dict[str, object] | None = None
        eff_dialect = configured_relational_dialect()
        if postgres_store is not None or eff_dialect == "postgres":
            owns_pg = postgres_store is None
            pg_store = postgres_store or RelationalStore(dialect="postgres", store_name="pitr")
            try:
                pg_payload = _snapshot_postgres_logical(pg_store, tables=postgres_tables)
                pg_json = json.dumps(pg_payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
                pg_gz = gzip.compress(pg_json, compresslevel=COMPRESS_LEVEL)
                pg_rel = "postgres_logical.json.gz"
                pg_dest = ckpt_path / pg_rel
                pg_dest.write_bytes(pg_gz)
                os.chmod(pg_dest, 0o600)
                pg_tables = pg_payload.get("tables") or {}
                total_rows = sum(
                    int(spec.get("row_count") or 0)
                    for spec in pg_tables.values()
                    if isinstance(spec, dict)
                )
                postgres_meta = {
                    "file": pg_rel,
                    "sha256": hashlib.sha256(pg_gz).hexdigest(),
                    "size": len(pg_gz),
                    "dialect": pg_payload.get("dialect", "postgres"),
                    "wal_lsn": pg_payload.get("wal_lsn"),
                    "table_count": len(pg_tables),
                    "row_count": total_rows,
                    "tables": sorted(pg_tables),
                }
            finally:
                if owns_pg:
                    pg_store.close()

        manifest: dict[str, object] = {
            "checkpoint_id": ckpt_id,
            "created_at": created_at,
            "label": clean_label or None,
            "dialect": postgres_meta["dialect"] if postgres_meta is not None else "sqlite",
            "databases": db_records,
        }
        if postgres_meta is not None:
            manifest["postgres"] = postgres_meta
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        manifest_file = ckpt_path / "checkpoint.json"
        tmp_manifest = ckpt_path / f".checkpoint.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp_manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(manifest_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            replace_file(tmp_manifest, manifest_file)
            os.chmod(manifest_file, 0o600)
        except BaseException:
            tmp_manifest.unlink(missing_ok=True)
            raise
        return manifest


def list_pitr_checkpoints(*, state_dir: Path | str | None = None) -> list[dict[str, object]]:
    """List valid PITR checkpoints sorted oldest-to-newest by timestamp."""
    state = Path(state_dir).resolve() if state_dir is not None else _state_dir().resolve()
    root = state / "pitr"
    if not root.is_dir():
        return []
    out: list[dict[str, object]] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        manifest_path = child / "checkpoint.json"
        if not manifest_path.is_file():
            continue
        try:
            doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("checkpoint_id"), str):
            out.append(doc)
    out.sort(key=lambda item: float(item.get("created_at") or 0.0))  # type: ignore[arg-type]
    return out


def find_pitr_checkpoint_at(
    target_timestamp: float,
    *,
    state_dir: Path | str | None = None,
) -> dict[str, object] | None:
    """Return the newest PITR checkpoint created at or before ``target_timestamp``."""
    eligible = [
        ckpt
        for ckpt in list_pitr_checkpoints(state_dir=state_dir)
        if float(ckpt.get("created_at") or 0.0) <= float(target_timestamp)  # type: ignore[arg-type]
    ]
    return eligible[-1] if eligible else None


def restore_pitr_checkpoint(
    checkpoint_id: str,
    *,
    state_dir: Path | str | None = None,
    postgres_store: Any | None = None,
) -> list[str]:
    """Verify checksums and atomically restore SQLite and Postgres state from a PITR checkpoint."""
    from openprogram.state.relational import RelationalStore

    state = Path(state_dir).resolve() if state_dir is not None else _state_dir().resolve()
    ckpt_path = (state / "pitr" / checkpoint_id).resolve()
    if not str(ckpt_path).startswith(str((state / "pitr").resolve()) + os.sep) or not ckpt_path.is_dir():
        raise FileNotFoundError(f"PITR checkpoint not found: {checkpoint_id}")
    manifest = json.loads((ckpt_path / "checkpoint.json").read_text(encoding="utf-8"))
    databases = manifest.get("databases")
    if not isinstance(databases, dict):
        raise ValueError("corrupt PITR checkpoint manifest")

    verified: list[tuple[str, bytes]] = []
    for rel, meta in databases.items():
        if not isinstance(meta, dict):
            raise ValueError(f"corrupt PITR metadata for {rel}")
        snap_file = (ckpt_path / str(rel)).resolve()
        if not str(snap_file).startswith(str(ckpt_path) + os.sep) or not snap_file.is_file():
            raise FileNotFoundError(f"PITR database snapshot missing: {rel}")
        raw = snap_file.read_bytes()
        expected_hash = str(meta.get("sha256") or "")
        if hashlib.sha256(raw).hexdigest() != expected_hash:
            raise ValueError(f"PITR checksum mismatch for {rel}")
        verified.append((str(rel), raw))

    pg_payload: dict[str, Any] | None = None
    pg_meta = manifest.get("postgres")
    if pg_meta is not None:
        if not isinstance(pg_meta, dict):
            raise ValueError("corrupt postgres metadata in PITR manifest")
        pg_rel = str(pg_meta.get("file") or "postgres_logical.json.gz")
        pg_file = (ckpt_path / pg_rel).resolve()
        if not str(pg_file).startswith(str(ckpt_path) + os.sep) or not pg_file.is_file():
            raise FileNotFoundError(f"PITR postgres snapshot missing: {pg_rel}")
        pg_raw_gz = pg_file.read_bytes()
        expected_pg_hash = str(pg_meta.get("sha256") or "")
        if hashlib.sha256(pg_raw_gz).hexdigest() != expected_pg_hash:
            raise ValueError(f"PITR checksum mismatch for {pg_rel}")
        pg_payload = json.loads(_decompress_gzip_bounded(pg_raw_gz).decode("utf-8"))

    restored: list[str] = []
    with _restore_state_lock(state):
        for rel, raw in verified:
            target = (state / rel).resolve()
            if not str(target).startswith(str(state) + os.sep):
                raise ValueError(f"unsafe restore path in PITR manifest: {rel}")
            target.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            tmp.write_bytes(raw)
            os.chmod(tmp, 0o600)
            if target.is_file():
                # Restore via SQLite online backup() so live open connections on the target
                # file keep coherent handles instead of hitting broken WAL/inode errors.
                src_conn = sqlite3.connect(str(tmp), timeout=10.0)
                dst_conn = sqlite3.connect(str(target), timeout=10.0)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                    tmp.unlink(missing_ok=True)
            else:
                replace_file(tmp, target)
            restored.append(rel)

        if pg_payload is not None:
            owns_pg = postgres_store is None
            pg_store = postgres_store or RelationalStore(dialect="postgres", store_name="pitr")
            try:
                restored.extend(_restore_postgres_logical(pg_payload, pg_store))
            finally:
                if owns_pg:
                    pg_store.close()
    return restored


def upload_pitr_checkpoint_to_object_store(
    checkpoint_id: str,
    *,
    state_dir: Path | str | None = None,
    object_store: ObjectStore | None = None,
    key_prefix: str = "pitr",
) -> dict[str, Any]:
    """Archive a local PITR checkpoint directory and upload it to :class:`ObjectStore`."""
    if not _CKPT_ID_RE.fullmatch(str(checkpoint_id or "")):
        raise ValueError(f"invalid PITR checkpoint id: {checkpoint_id!r}")
    state = Path(state_dir).resolve() if state_dir is not None else _state_dir().resolve()
    ckpt_path = (state / "pitr" / checkpoint_id).resolve()
    if not ckpt_path.is_relative_to((state / "pitr").resolve()) or not ckpt_path.is_dir():
        raise FileNotFoundError(f"PITR checkpoint not found: {checkpoint_id}")
    store = object_store or open_object_store("pitr")

    raw, digest = pack_directory_tar_gz(ckpt_path, exclude=_excluded, compresslevel=COMPRESS_LEVEL)
    clean_prefix = key_prefix.strip().strip("/")
    key = f"{clean_prefix}/{checkpoint_id}.tar.gz" if clean_prefix else f"{checkpoint_id}.tar.gz"
    meta = store.put(
        key,
        raw,
        content_type="application/gzip",
        metadata={"checkpoint_id": checkpoint_id, "sha256": digest},
    )
    return {
        "checkpoint_id": checkpoint_id,
        "object_store_key": meta.key,
        "object_store_backend": store.backend_name,
        "sha256": digest,
        "size": len(raw),
    }


def download_pitr_checkpoint_from_object_store(
    checkpoint_id: str,
    *,
    state_dir: Path | str | None = None,
    object_store: ObjectStore | None = None,
    key_prefix: str = "pitr",
) -> Path:
    """Download and verify a PITR checkpoint archive from :class:`ObjectStore` into ``state/pitr``."""
    if not _CKPT_ID_RE.fullmatch(str(checkpoint_id or "")):
        raise ValueError(f"invalid PITR checkpoint id: {checkpoint_id!r}")
    store = object_store or open_object_store("pitr")
    clean_prefix = key_prefix.strip().strip("/")
    key = f"{clean_prefix}/{checkpoint_id}.tar.gz" if clean_prefix else f"{checkpoint_id}.tar.gz"
    raw = store.get(key)
    if raw is None:
        raise FileNotFoundError(f"PITR checkpoint archive not found in object store: {key}")
    head_meta = store.head(key)
    if head_meta is not None and head_meta.sha256:
        actual = hashlib.sha256(raw).hexdigest()
        if actual != head_meta.sha256:
            raise ValueError(f"PITR object checksum mismatch for {key}")

    state = Path(state_dir).resolve() if state_dir is not None else _state_dir().resolve()
    root = pitr_dir(state).resolve()
    ckpt_dir = (root / checkpoint_id).resolve()
    if not ckpt_dir.is_relative_to(root):
        raise ValueError(f"unsafe checkpoint id: {checkpoint_id!r}")
    return unpack_directory_tar_gz(raw, ckpt_dir, file_mode=0o600)


def upload_backup_to_object_store(
    archive_path: Path | str,
    *,
    object_store: ObjectStore | None = None,
    key_prefix: str = "backups",
) -> ObjectMeta:
    """Upload a ``.tar.gz`` backup archive to the configured :class:`ObjectStore`."""
    src = Path(archive_path)
    if not src.is_file():
        raise FileNotFoundError(f"backup archive not found: {archive_path}")
    raw = src.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    store = object_store or open_object_store("backups")
    clean_prefix = key_prefix.strip().strip("/")
    key = f"{clean_prefix}/{src.name}" if clean_prefix else src.name
    return store.put(
        key,
        raw,
        content_type="application/gzip",
        metadata={"filename": src.name, "sha256": digest, "profile": _profile_name()},
    )


def download_backup_from_object_store(
    object_key: str,
    dest_dir: Path | str | None = None,
    *,
    object_store: ObjectStore | None = None,
) -> Path:
    """Download a backup archive from :class:`ObjectStore` into ``dest_dir`` safely with 0600 mode."""
    store = object_store or open_object_store("backups")
    raw = store.get(object_key)
    if raw is None:
        raise FileNotFoundError(f"backup object not found: {object_key}")
    head_meta = store.head(object_key)
    if head_meta is not None and head_meta.sha256:
        actual = hashlib.sha256(raw).hexdigest()
        if actual != head_meta.sha256:
            raise ValueError(f"backup checksum mismatch for {object_key}")
    target_dir = Path(dest_dir) if dest_dir is not None else backups_dir()
    target_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    filename = Path(object_key).name
    if not filename or filename in (".", ".."):
        raise ValueError(f"invalid backup object key: {object_key!r}")
    target = (target_dir.resolve() / filename).resolve()
    if not target.is_relative_to(target_dir.resolve()):
        raise ValueError(f"unsafe destination filename for {object_key!r}")
    tmp = target.with_name(f".{filename}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp, target)
        os.chmod(target, 0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


__all__ = [
    "INCLUDED",
    "CREDENTIAL_ENTRIES",
    "REGENERATED",
    "UnrecoverableRestoreJournalError",
    "RestoreBusyError",
    "RestoreRollbackCompletedError",
    "backups_dir",
    "create_backup",
    "create_pitr_checkpoint",
    "download_backup_from_object_store",
    "download_pitr_checkpoint_from_object_store",
    "find_pitr_checkpoint_at",
    "list_pitr_checkpoints",
    "pitr_dir",
    "recover_interrupted_restore",
    "restore_archive",
    "restore_journal_path",
    "restore_pitr_checkpoint",
    "upload_backup_to_object_store",
    "upload_pitr_checkpoint_to_object_store",
]
